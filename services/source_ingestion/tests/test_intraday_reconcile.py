"""K3: minute vs official daily reconciliation — positive and negative outcomes (SD §5)."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.source_ingestion.intraday_reconcile import (
    OfficialDaily,
    OfficialRow,
    ReconcileError,
    load_config,
    pass_rate_summary,
    read_reconciled_rows,
    readmit_after_refetch,
    reconcile_day,
    reconcile_symbol_day,
    record_waiver,
)
from services.source_ingestion.intraday_store import IntradayStore

DAY = "2026-11-10"
CFG = load_config()
FETCHED = "2026-11-10T08:00:00Z"
NOW = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[3]


def _bars(symbol="2330", day=DAY, *, skip=(), close=104.0, vol=100, fetched=FETCHED, extra=()):
    rows = []
    for i in range(271):
        if i in skip:
            continue
        h, m = divmod(9 * 60 + i, 60)
        s = f"{day}T{h:02d}:{m:02d}:00+08:00"
        e = (datetime.fromisoformat(s) + timedelta(minutes=1)).isoformat()
        rows.append({"symbol": symbol, "session_date": day, "bar_start": s, "bar_end": e,
                     "open": 100.0, "high": 110.0 if i == 5 else 105.0, "low": 95.0 if i == 7 else 99.0,
                     "close": close if i == 270 else 100.5, "volume": vol, "fetched_at": fetched})
    for s in extra:
        rows.append({**rows[0], "bar_start": s})
    return rows


def _official(symbol="2330", day=DAY, *, o=100.0, h=110.0, l=95.0, c=104.0, v=271 * 100 * 1000, avail="2026-11-10T06:30:00Z"):
    ref = {"path": "p.jsonl", "line": 1, "line_sha256": f"sha-{symbol}-{day}-{c}-{v}"}
    return OfficialRow(symbol, day, *(Decimal(str(x)) for x in (o, h, l, c, v)),
                       datetime.fromisoformat(avail.replace("Z", "+00:00")), ref)


def _store(tmp_path):
    return IntradayStore(tmp_path, usage_fn=lambda p: SimpleNamespace(free=10**13), clock=lambda: NOW)


def _run(store, official, symbol="2330", **kw):
    return reconcile_symbol_day(store, official, symbol, DAY, CFG, clock=lambda: NOW, **kw)


def test_pass_records_real_reconciled_at_and_availability(tmp_path):
    store = _store(tmp_path)
    store.put_symbol_day("2330", DAY, _bars())
    res = _run(store, OfficialDaily([_official()], [DAY]))
    assert res.outcome == "pass" and not res.violations
    assert res.reconciled_at == "2026-11-10T09:00:00Z"
    # availability = max(bar_end 09:00+08 = ..., fetched, reconciled): never the 13:31 bar_end
    assert res.bar_availability_ts == "2026-11-10T09:00:00Z"
    rows = read_reconciled_rows(store, "2330", DAY)
    assert len(rows) == 271 and all(r["bar_availability_ts"] == "2026-11-10T09:00:00Z" for r in rows)
    assert all(r["replication_eligible"] and not r["waived"] for r in rows)
    # unchanged rerun keeps the original reconciled_at
    later = reconcile_symbol_day(store, OfficialDaily([_official()], [DAY]), "2330", DAY, CFG,
                                 clock=lambda: NOW + timedelta(hours=5))
    assert later.unchanged and later.reconciled_at == res.reconciled_at


def test_bar_end_after_reconcile_is_not_backdated(tmp_path):
    """A bar can never be available before its own bar_end."""
    store = _store(tmp_path)
    store.put_symbol_day("2330", DAY, _bars(fetched="2026-11-10T01:00:00Z"))
    early = datetime(2026, 11, 10, 2, 0, tzinfo=timezone.utc)
    res = reconcile_symbol_day(store, OfficialDaily([_official(avail="2026-11-10T01:30:00Z")], [DAY]),
                               "2330", DAY, CFG, clock=lambda: early)
    assert res.outcome == "pass"
    last_end = datetime.fromisoformat(_bars()[-1]["bar_end"]).astimezone(timezone.utc)
    assert res.bar_availability_ts == last_end.isoformat().replace("+00:00", "Z")
    assert res.bar_availability_ts >= res.reconciled_at


@pytest.mark.parametrize("kwargs,field", [
    ({"c": 106.0}, "close"), ({"h": 112.0}, "high"), ({"o": 98.0}, "open"), ({"l": 93.0}, "low"),
    ({"v": 271 * 100 * 1000 * 1.05}, "volume"),
])
def test_field_outside_tolerance_quarantines(tmp_path, kwargs, field):
    store = _store(tmp_path)
    store.put_symbol_day("2330", DAY, _bars())
    res = _run(store, OfficialDaily([_official(**kwargs)], [DAY]))
    assert res.outcome == "fail" and field in {v["field"] for v in res.violations}
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert store.read_rows("2330", DAY) == [] and read_reconciled_rows(store, "2330", DAY) == []
    rec = json.loads(store.quarantine_path("2330", DAY).read_text())
    d = rec["detail"]
    assert d["violations"][0]["observed"] is not None and d["source_refs"]["official"]["path"] == "p.jsonl"
    assert store.shard_path("2330", DAY).exists()  # bars untouched, not deleted


def test_price_tolerance_is_max_of_tick_and_pct(tmp_path):
    # close 104 official: tick 0.5, 0.1% = 0.104 -> tolerance 0.5; 0.5 off passes, 0.6 fails.
    for official_close, outcome in ((104.5, "pass"), (104.6, "fail")):
        store = _store(tmp_path / outcome)
        store.put_symbol_day("2330", DAY, _bars())
        assert _run(store, OfficialDaily([_official(c=official_close)], [DAY])).outcome == outcome
    # high-price: 0.1% beats the tick. close 1000 -> tick 5, 0.1% = 1 -> tolerance 5.
    assert CFG.tick_size(Decimal("1000")) == 5 and CFG.tick_size(Decimal("99.9")) == Decimal("0.1")


def test_volume_boundary_two_percent(tmp_path):
    ok = _store(tmp_path / "a"); ok.put_symbol_day("2330", DAY, _bars())
    assert _run(ok, OfficialDaily([_official(v=27_100_000 * 1.019)], [DAY])).outcome == "pass"
    bad = _store(tmp_path / "b"); bad.put_symbol_day("2330", DAY, _bars())
    assert _run(bad, OfficialDaily([_official(v=27_100_000 * 1.03)], [DAY])).outcome == "fail"


def test_coverage_and_gap_rules(tmp_path):
    cov = _store(tmp_path / "c")  # 12 scattered missing minutes = 95.57% coverage, gaps of 1: pass
    cov.put_symbol_day("2330", DAY, _bars(skip=range(10, 130, 10)))
    sparse = OfficialDaily([_official(v=259 * 100 * 1000)], [DAY])
    assert _run(cov, sparse).outcome == "pass"
    low = _store(tmp_path / "l"); low.put_symbol_day("2330", DAY, _bars(skip=range(0, 271, 12)))  # 23 missing
    res = _run(low, OfficialDaily([_official(v=248 * 100 * 1000)], [DAY]))
    assert res.outcome == "fail" and "coverage" in {v["field"] for v in res.violations}
    gap = _store(tmp_path / "g"); gap.put_symbol_day("2330", DAY, _bars(skip=range(100, 111)))  # 11-min gap, 95.9%
    res = _run(gap, OfficialDaily([_official(v=260 * 100 * 1000)], [DAY]))
    assert res.outcome == "fail" and [v["field"] for v in res.violations] == ["gap"]
    ten = _store(tmp_path / "t"); ten.put_symbol_day("2330", DAY, _bars(skip=range(100, 110)))  # exactly 10: allowed
    assert _run(ten, OfficialDaily([_official(v=261 * 100 * 1000)], [DAY])).outcome == "pass"


def test_missing_official_row_quarantines_but_absent_partition_is_pending(tmp_path):
    store = _store(tmp_path)
    store.put_symbol_day("2330", DAY, _bars())
    pending = _run(store, OfficialDaily([], []))
    assert pending.outcome == "pending_official" and store.symbol_day_status("2330", DAY) == "accepted"
    assert read_reconciled_rows(store, "2330", DAY) == []  # accepted but unreconciled: not loader-visible
    res = _run(store, OfficialDaily([_official(symbol="2317")], [DAY]))
    assert res.outcome == "no_official_row" and store.symbol_day_status("2330", DAY) == "quarantined"


def test_official_not_yet_available_stays_pending(tmp_path):
    store = _store(tmp_path)
    store.put_symbol_day("2330", DAY, _bars())
    res = _run(store, OfficialDaily([_official(avail="2026-11-10T10:00:00Z")], [DAY]))
    assert res.outcome == "pending_official" and store.symbol_day_status("2330", DAY) == "accepted"


def test_conflicting_official_rows_quarantine(tmp_path):
    store = _store(tmp_path)
    store.put_symbol_day("2330", DAY, _bars())
    res = _run(store, OfficialDaily([_official(c=104.0), _official(c=105.0)], [DAY]))
    assert res.outcome == "official_row_conflict" and store.symbol_day_status("2330", DAY) == "quarantined"
    same = _store(tmp_path / "s"); same.put_symbol_day("2330", DAY, _bars())
    assert _run(same, OfficialDaily([_official(), _official()], [DAY])).outcome == "pass"  # identical dup ok


def test_minute_missing_is_reported_not_quarantined(tmp_path):
    store = _store(tmp_path)
    res = _run(store, OfficialDaily([_official()], [DAY]))
    assert res.outcome == "minute_missing"
    store.put_symbol_day("2330", DAY, [])  # provider_empty
    assert _run(store, OfficialDaily([_official()], [DAY])).outcome == "minute_missing"
    assert store.symbol_day_status("2330", DAY) == "provider_empty"
    assert _run(store, OfficialDaily([], [DAY])).outcome == "not_applicable"


def test_bars_outside_regular_session_fail(tmp_path):
    store = _store(tmp_path)
    store.put_symbol_day("2330", DAY, _bars(extra=[f"{DAY}T13:33:00+08:00"]))
    res = _run(store, OfficialDaily([_official()], [DAY]))
    assert res.outcome == "fail" and "session_shape" in {v["field"] for v in res.violations}


def test_already_quarantined_by_store_is_reported(tmp_path):
    store = _store(tmp_path)
    store.quarantine_symbol_day("2330", DAY, reason="unsupported_session_shape")
    res = _run(store, OfficialDaily([_official()], [DAY]))
    assert res.outcome == "already_quarantined" and res.reason == "unsupported_session_shape"


def test_no_minute_edit_and_no_daily_write(tmp_path):
    store = _store(tmp_path)
    store.put_symbol_day("2330", DAY, _bars())
    before = store.shard_path("2330", DAY).read_bytes()
    _run(store, OfficialDaily([_official(c=120.0)], [DAY]))
    assert store.shard_path("2330", DAY).read_bytes() == before
    assert not (tmp_path / "normalized" / "tw_price_daily").exists()


def test_dry_run_writes_nothing(tmp_path):
    store = _store(tmp_path)
    store.put_symbol_day("2330", DAY, _bars())
    store.put_symbol_day("2317", DAY, _bars("2317"))
    snapshot = sorted(p.relative_to(tmp_path).as_posix() + str(p.stat().st_mtime_ns) for p in tmp_path.rglob("*") if p.is_file())
    off = OfficialDaily([_official(), _official("2317", c=130.0)], [DAY])
    results = reconcile_day(store, off, DAY, CFG, clock=lambda: NOW, write=False)
    assert {r.symbol: r.outcome for r in results} == {"2317": "fail", "2330": "pass"}
    assert snapshot == sorted(p.relative_to(tmp_path).as_posix() + str(p.stat().st_mtime_ns) for p in tmp_path.rglob("*") if p.is_file())


def test_tampered_shard_or_stale_pass_is_not_visible(tmp_path):
    store = _store(tmp_path)
    store.put_symbol_day("2330", DAY, _bars())
    _run(store, OfficialDaily([_official()], [DAY]))
    assert read_reconciled_rows(store, "2330", DAY)
    store.shard_path("2330", DAY).write_bytes(store.shard_path("2330", DAY).read_bytes() + b"x")
    assert read_reconciled_rows(store, "2330", DAY) == []
    # a day that later fails loses its old pass record
    store2 = _store(tmp_path / "2"); store2.put_symbol_day("2330", DAY, _bars())
    _run(store2, OfficialDaily([_official()], [DAY]))
    _run(store2, OfficialDaily([_official(c=130.0)], [DAY]))
    assert read_reconciled_rows(store2, "2330", DAY) == []


def test_readmission_only_after_later_passing_refetch(tmp_path):
    store = _store(tmp_path)
    store.put_symbol_day("2330", DAY, _bars(close=120.0))
    off = OfficialDaily([_official()], [DAY])
    assert _run(store, off).outcome == "fail"
    later = NOW + timedelta(hours=1)
    stale = readmit_after_refetch(store, off, "2330", DAY, _bars(fetched="2026-11-10T08:00:00Z"), CFG, clock=lambda: later)
    assert stale.outcome == "fail" and stale.reason == "refetch_not_after_quarantine"
    still_bad = readmit_after_refetch(store, off, "2330", DAY, _bars(close=120.0, fetched="2026-11-10T09:30:00Z"), CFG, clock=lambda: later)
    assert still_bad.outcome == "fail" and read_reconciled_rows(store, "2330", DAY) == []
    ok = readmit_after_refetch(store, off, "2330", DAY, _bars(fetched="2026-11-10T09:30:00Z"), CFG,
                               raw_envelope={"raw_rows": [{"a": 1}], "response_content_hash": "rh"}, clock=lambda: later)
    assert ok.outcome == "pass"
    rows = read_reconciled_rows(store, "2330", DAY)
    assert len(rows) == 271 and rows[0]["replication_eligible"] is True
    assert rows[-1]["close"] == 104.0
    assert store.read_rows("2330", DAY) == []  # the store view stays closed; the original shard is intact
    assert json.loads(store.quarantine_path("2330", DAY).read_text())["resolution"] == "refetch_reconciled_pass"
    with pytest.raises(ReconcileError):
        readmit_after_refetch(store, off, "2330", DAY, _bars(fetched="2026-11-10T09:31:00Z"), CFG, clock=lambda: later)


def test_waiver_is_flagged_and_never_replication_evidence(tmp_path):
    store = _store(tmp_path)
    store.put_symbol_day("2330", DAY, _bars(close=120.0))
    _run(store, OfficialDaily([_official()], [DAY]))
    with pytest.raises(ReconcileError):
        record_waiver(store, "2330", DAY, operator="op", reason=" ")
    record_waiver(store, "2330", DAY, operator="op", reason="vendor confirmed odd-lot print", clock=lambda: NOW)
    assert read_reconciled_rows(store, "2330", DAY) == []
    rows = read_reconciled_rows(store, "2330", DAY, include_waived=True)
    assert rows and all(r["waived"] and not r["replication_eligible"] and r["bar_availability_ts"] is None for r in rows)
    assert json.loads(store.quarantine_path("2330", DAY).read_text())["waived"] is True


def test_pass_rate_below_threshold_reports_without_widening(tmp_path):
    store = _store(tmp_path)
    syms = [f"{1000 + i}" for i in range(10)]
    for i, s in enumerate(syms):
        store.put_symbol_day(s, DAY, _bars(s))
    off = OfficialDaily([_official(s, c=104.0 if i < 8 else 130.0) for i, s in enumerate(syms)], [DAY])
    summary = pass_rate_summary(reconcile_day(store, off, DAY, CFG, clock=lambda: NOW), CFG)
    assert summary["pass_rate"] == "0.8" and summary["operator_review_required"] is True
    assert summary["tolerance_widened"] is False and CFG.volume_tolerance_pct == Decimal("0.02")
    assert pass_rate_summary([], CFG)["pass_rate"] is None


def test_config_rejects_auto_widen(tmp_path):
    raw = json.loads((ROOT / "config/intraday_reconciliation.json").read_text())
    raw["auto_widen_tolerance"] = True
    p = tmp_path / "c.json"; p.write_text(json.dumps(raw))
    with pytest.raises(ReconcileError):
        load_config(p)
    assert CFG.price_tolerance_ticks == 1 and CFG.min_coverage == Decimal("0.95") and CFG.max_gap_minutes == 10


def test_official_snapshot_reader_and_report_script_are_read_only(tmp_path):
    store = _store(tmp_path / "store")
    store.put_symbol_day("2330", DAY, _bars())
    snap = tmp_path / "off" / "normalized" / "tw_price_daily" / DAY
    snap.mkdir(parents=True)
    body = {"symbol": "2330", "date": DAY, "open": 100, "high": 110, "low": 95, "close": 104,
            "volume": 27_100_000, "available_time": "2026-11-10T06:30:00Z"}
    (snap / "a.jsonl").write_text(json.dumps({"metadata": {"body": json.dumps(body)}}) + "\n"
                                  + json.dumps({"metadata": {"body": json.dumps({**body, "symbol": "9999", "open": None, "high": None, "low": None, "close": None, "volume": None})}}) + "\n")
    off = OfficialDaily.from_snapshot(tmp_path / "off")
    assert len(off.rows_for("2330", DAY)) == 1 and off.rows_for("9999", DAY) == []
    before = sorted(str(p) for p in tmp_path.rglob("*"))
    out = subprocess.run([sys.executable, str(ROOT / "scripts/report_intraday_reconciliation.py"),
                          "--store-root", str(tmp_path / "store"), "--official-root", str(tmp_path / "off")],
                         capture_output=True, text=True, check=True, cwd=tmp_path)
    report = json.loads(out.stdout)
    assert report["read_only"] and report["summary"]["outcome_counts"] == {"pass": 1}
    assert sorted(str(p) for p in tmp_path.rglob("*")) == before


def _report(tmp_path, official_rows, official_dates, **kw):
    import importlib.util
    spec = importlib.util.spec_from_file_location("rep", ROOT / "scripts/report_intraday_reconciliation.py")
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    snap = tmp_path / "off" / "normalized" / "tw_price_daily"
    for d in official_dates:
        (snap / d).mkdir(parents=True, exist_ok=True)
    for r in official_rows:
        body = {"symbol": r.symbol, "date": r.date, "open": 100, "high": 110, "low": 95, "close": 104,
                "volume": 27_100_000, "available_time": "2026-11-10T06:30:00Z"}
        with (snap / r.date / "a.jsonl").open("a") as fh:
            fh.write(json.dumps({"metadata": {"body": json.dumps(body)}}) + "\n")
    return mod.build_report(tmp_path / "store", tmp_path / "off", None, None, **kw)


def test_report_surfaces_absent_symbol_entry_and_absent_day_manifest(tmp_path):
    d1, d2, d3 = "2026-11-09", "2026-11-10", "2026-11-11"
    store = _store(tmp_path / "store")
    store.put_symbol_day("2317", d1, _bars("2317", d1, fetched=f"{d1}T08:00:00Z"))
    store.put_symbol_day("2330", d2, _bars("2330", d2, fetched=f"{d2}T08:00:00Z"))
    rows = [_official(s, d) for s, d in
            [("2317", d1), ("2330", d2), ("2317", d2), ("2317", d3), ("2330", d3), ("9999", d2)]]
    before = sorted(str(p) for p in (tmp_path / "store").rglob("*"))
    rep = _report(tmp_path, rows, [d1, d2, d3])
    assert rep["symbol_universe"] == ["2317", "2330"]
    assert rep["per_day_outcomes"][d2].get("minute_missing") == 1   # 2317 entry absent
    assert rep["per_day_outcomes"][d3] == {"minute_missing": 2}     # whole day manifest absent
    assert not any(r["symbol"] == "9999" for r in rep["non_pass"])  # unrelated official symbol ignored
    assert sorted(str(p) for p in (tmp_path / "store").rglob("*")) == before


def test_report_empty_store_with_explicit_symbols_reports_minute_missing_read_only(tmp_path):
    rep = _report(tmp_path, [_official("2330", DAY)], [DAY], symbols=["2330"])
    assert rep["symbol_universe"] == ["2330"]
    assert rep["window_trading_days"] == [DAY]
    assert rep["summary"]["outcome_counts"] == {"minute_missing": 1}
    assert not (tmp_path / "store").exists()  # store neither created nor mutated
    assert _report(tmp_path, [], [DAY])["window_trading_days"] == []  # no universe -> nothing intended


def _recovered(tmp_path):
    store = _store(tmp_path)
    store.put_symbol_day("2330", DAY, _bars(close=120.0))
    off = OfficialDaily([_official()], [DAY])
    _run(store, off)
    later = NOW + timedelta(hours=1)
    ok = readmit_after_refetch(store, off, "2330", DAY, _bars(fetched="2026-11-10T09:30:00Z"), CFG, clock=lambda: later)
    assert ok.outcome == "pass"
    return store, off, later


def test_requarantine_after_readmit_closes_loader(tmp_path):
    store, _, _ = _recovered(tmp_path)
    assert len(read_reconciled_rows(store, "2330", DAY)) == 271
    store.quarantine_symbol_day("2330", DAY, reason="new_conflicting_provider_rows")
    assert read_reconciled_rows(store, "2330", DAY) == []


def test_interrupted_resolution_fails_closed(tmp_path):
    store, _, _ = _recovered(tmp_path)
    q = store.quarantine_path("2330", DAY)
    rec = json.loads(q.read_text())
    rec.update(resolved_at=None, resolution=None)
    q.write_text(json.dumps(rec))
    assert read_reconciled_rows(store, "2330", DAY) == []


def test_waiver_sidecar_bound_to_quarantine_generation(tmp_path):
    store = _store(tmp_path)
    store.put_symbol_day("2330", DAY, _bars(close=120.0))
    _run(store, OfficialDaily([_official()], [DAY]))
    record_waiver(store, "2330", DAY, operator="op", reason="r", clock=lambda: NOW)
    assert read_reconciled_rows(store, "2330", DAY, include_waived=True)
    store.quarantine_symbol_day("2330", DAY, reason="again")
    assert read_reconciled_rows(store, "2330", DAY, include_waived=True) == []


def test_pass_then_pending_withdraws_pass_but_dry_run_is_read_only(tmp_path):
    store = _store(tmp_path)
    store.put_symbol_day("2330", DAY, _bars())
    assert _run(store, OfficialDaily([_official()], [DAY])).outcome == "pass"
    assert len(read_reconciled_rows(store, "2330", DAY)) == 271
    assert _run(store, OfficialDaily([], []), write=False).outcome == "pending_official"
    assert len(read_reconciled_rows(store, "2330", DAY)) == 271
    assert _run(store, OfficialDaily([], [])).outcome == "pending_official"
    assert read_reconciled_rows(store, "2330", DAY) == []
    store2 = _store(tmp_path / "b")
    store2.put_symbol_day("2330", DAY, _bars())
    _run(store2, OfficialDaily([_official()], [DAY]))
    late = _official(avail="2026-11-10T10:00:00Z")
    assert _run(store2, OfficialDaily([late], [DAY])).outcome == "pending_official"
    assert read_reconciled_rows(store2, "2330", DAY) == []


def test_recovered_day_reconciles_as_pass_with_real_timestamps(tmp_path):
    store, off, later = _recovered(tmp_path)
    before = read_reconciled_rows(store, "2330", DAY)[0]["reconciled_at"]
    ro = _run(store, off, write=False)
    assert ro.outcome == "pass" and ro.unchanged and ro.reconciled_at == before
    assert pass_rate_summary([ro], CFG)["pass_rate"] == "1"
    # official change is revalidated: a now-conflicting official value fails and re-quarantines
    bad = OfficialDaily([_official(c=130.0)], [DAY])
    assert _run(store, bad, write=False).outcome == "fail"
    assert read_reconciled_rows(store, "2330", DAY)
    assert _run(store, bad).outcome == "fail"
    assert read_reconciled_rows(store, "2330", DAY) == []


def test_readmitted_pending_absent_partition_then_official_restored_recovers(tmp_path):
    store, off, later = _recovered(tmp_path)
    assert _run(store, OfficialDaily([], [])).outcome == "pending_official"
    assert read_reconciled_rows(store, "2330", DAY) == []  # loader closed while pending
    res = reconcile_symbol_day(store, off, "2330", DAY, CFG, clock=lambda: later)
    assert res.outcome == "pass" and not res.unchanged
    assert len(read_reconciled_rows(store, "2330", DAY)) == 271


def test_readmitted_future_official_then_restored_recovers(tmp_path):
    store, off, later = _recovered(tmp_path)
    late = OfficialDaily([_official(avail="2999-01-01T00:00:00Z")], [DAY])
    assert _run(store, late).outcome == "pending_official"
    assert read_reconciled_rows(store, "2330", DAY) == []
    assert reconcile_symbol_day(store, off, "2330", DAY, CFG, clock=lambda: later).outcome == "pass"
    assert len(read_reconciled_rows(store, "2330", DAY)) == 271


def test_readmitted_pending_then_failing_official_requarantines_and_refetch_recovers(tmp_path):
    store, off, later = _recovered(tmp_path)
    assert _run(store, OfficialDaily([], [])).outcome == "pending_official"
    bad = OfficialDaily([_official(c=999.0)], [DAY])
    assert reconcile_symbol_day(store, bad, "2330", DAY, CFG, clock=lambda: later).outcome == "fail"
    assert read_reconciled_rows(store, "2330", DAY) == []
    much_later = later + timedelta(hours=2)
    ok = readmit_after_refetch(store, off, "2330", DAY, _bars(fetched="2026-11-10T12:00:00Z"), CFG,
                               clock=lambda: much_later)
    assert ok.outcome == "pass"
    assert len(read_reconciled_rows(store, "2330", DAY)) == 271


def _adapter_snapshot(tmp_path, records):
    snap = tmp_path / "off" / "normalized" / "tw_price_daily" / "m"
    snap.mkdir(parents=True)
    with (snap / "a.jsonl").open("w") as fh:
        for r in records:
            fh.write(json.dumps({"source_id": r.source_id, "metadata": r.metadata}, default=str) + "\n")
    return OfficialDaily.from_snapshot(tmp_path / "off")


def test_adapter_produced_tpex_lots_and_twse_shares_rows_are_read(tmp_path):
    from services.source_ingestion.connectors.taiwan_official import TaiwanOfficialMarketDatasetAdapter
    from services.source_ingestion.tests.test_taiwan_official_connectors import (
        TPEX_PRICE_HISTORY_PAYLOAD, TWSE_PRICE_HISTORY_PAYLOAD)
    ad = TaiwanOfficialMarketDatasetAdapter(max_records=10)
    recs = ad.records_from_price_history_payload("3105.TPEX", "TPEx", TPEX_PRICE_HISTORY_PAYLOAD,
                                                 api_endpoint="bundle://t?date=20260601&symbol=3105", trace_id="t1")
    recs += ad.records_from_price_history_payload("2330.TWSE", "TWSE", TWSE_PRICE_HISTORY_PAYLOAD,
                                                  api_endpoint="bundle://t?date=20260601&symbol=2330", trace_id="t2")
    off = _adapter_snapshot(tmp_path, recs)
    tp = off.rows_for("3105", "2026-06-10")
    assert len(tp) == 1 and tp[0].volume == Decimal(3200 * 1000)
    assert off.rows_for("3105", "2026-06-09")[0].volume == Decimal(2900 * 1000)
    tw = off.rows_for("2330", "2026-06-10")
    assert len(tw) == 1 and tw[0].volume == Decimal(30_000_000)


def test_true_null_volume_is_no_trade_not_official_row():
    from services.source_ingestion.intraday_reconcile import _official_volume_shares
    assert _official_volume_shares({"volume": None, "volume_lots": None}) is None
    assert _official_volume_shares({"volume": 0, "volume_lots": None}) == Decimal(0)


# ---- comparable regular-session volume basis (official total minus evidence-bound categories)
CATS = {"intraday_odd": 2_016_133, "afterhours_odd": 84_152, "afterhours_fixed": 130_000, "block": 3_138_000}
REGULAR = 27_100_000  # == 271 minute bars * 100 lots * 1000
AVAIL = "2026-11-10T06:30:00Z"


def _write_snapshot(root, *, total=REGULAR + sum(CATS.values()), comps=None, symbol="2330"):
    daily = root / "normalized" / "tw_price_daily" / DAY
    daily.mkdir(parents=True, exist_ok=True)
    body = {"symbol": symbol, "date": DAY, "market": "TWSE", "open": 100, "high": 110, "low": 95, "close": 104,
            "volume": total, "available_time": AVAIL}
    (daily / "a.jsonl").write_text(json.dumps({"metadata": {"body": json.dumps(body)}}) + "\n")
    comps = [dict(symbol=symbol, date=DAY, market="TWSE", category=k, volume=v, unit="shares",
                  available_time=AVAIL) for k, v in CATS.items()] if comps is None else comps
    if comps:
        cdir = root / "normalized" / "tw_price_daily_volume_components" / DAY
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "c.jsonl").write_text("".join(json.dumps(c) + "\n" for c in comps))
    return root


def _named_day(tmp_path, **kw):
    store = _store(tmp_path / "store")
    store.put_symbol_day("2330", DAY, _bars())
    off = OfficialDaily.from_snapshot(_write_snapshot(tmp_path / "off", **kw))
    before = sorted(str(p) for p in (tmp_path / "store").rglob("*"))
    res = _run(store, off, write=False)
    assert sorted(str(p) for p in (tmp_path / "store").rglob("*")) == before  # write=False
    return res


def test_comparable_regular_volume_passes_with_bound_refs_and_raw_total_preserved(tmp_path):
    res = _named_day(tmp_path)
    assert res.outcome == "pass" and not res.violations
    assert res.official["volume"] == str(REGULAR + sum(CATS.values()))  # raw official total kept
    basis = res.source_refs["volume_basis"]
    assert basis["comparable_volume"] == str(REGULAR) and basis["non_regular_total"] == str(sum(CATS.values()))
    assert {c["category"] for c in basis["components"]} == set(CATS)
    assert all(c["ref"]["line_sha256"] and c["market"] == "TWSE" for c in basis["components"])
    assert res.observed["raw_volume"] is not None


def test_real_volume_error_still_fails_on_comparable_basis(tmp_path):
    res = _named_day(tmp_path, total=int(REGULAR * 1.05) + sum(CATS.values()))
    assert res.outcome == "fail"
    vol = [v for v in res.violations if v["field"] == "volume"][0]
    assert vol["reason"] == "volume_outside_tolerance" and vol["basis"].startswith("official_total_minus")


def test_no_component_evidence_keeps_legacy_total_comparison(tmp_path):
    res = _named_day(tmp_path, comps=[])  # total includes categories, no evidence -> not normalised
    assert res.outcome == "fail" and res.source_refs["volume_basis"]["basis"] == "official_total"


def _comp(cat, **kw):
    return {**dict(symbol="2330", date=DAY, market="TWSE", category=cat, volume=CATS[cat], unit="shares",
                   available_time=AVAIL), **kw}


@pytest.mark.parametrize("mutate,reason", [
    (lambda c: [x for x in c if x["category"] != "block"], "component_category_missing:block"),
    (lambda c: [{**x, "volume": -1} if x["category"] == "block" else x for x in c], "component_negative"),
    (lambda c: [{**x, "market": "TPEX"} if x["category"] == "block" else x for x in c], "component_market_unbound_or_mismatch"),
    (lambda c: [{**x, "symbol": "2317"} if x["category"] == "block" else x for x in c], "component_category_missing:block"),
    (lambda c: [{**x, "unit": "board"} if x["category"] == "block" else x for x in c], "component_unit_or_amount_unsupported"),
    (lambda c: [*c, c[0]], "component_category_duplicate"),
    (lambda c: [{**x, "available_time": None} if x["category"] == "block" else x for x in c], "component_availability_unknown"),
])
def test_bad_component_evidence_is_unavailable_and_quarantines(tmp_path, mutate, reason):
    comps = mutate([_comp(k) for k in CATS])
    res = _named_day(tmp_path, comps=comps)
    assert res.outcome == "fail"
    vol = [v for v in res.violations if v["reason"] == "volume_basis_unavailable"]
    assert vol and reason in vol[0]["basis_reason"]


def test_components_exceeding_total_and_unparseable_line_are_unavailable(tmp_path):
    res = _named_day(tmp_path / "a", total=sum(CATS.values()) - 1)
    assert res.outcome == "fail" and "components_exceed_official_total" in res.violations[0]["basis_reason"]
    root = _write_snapshot(tmp_path / "b" / "off")
    (root / "normalized" / "tw_price_daily_volume_components" / DAY / "bad.jsonl").write_text("{not json\n")
    off = OfficialDaily.from_snapshot(root)
    store = _store(tmp_path / "b" / "store"); store.put_symbol_day("2330", DAY, _bars())
    res = _run(store, off, write=False)
    assert res.outcome == "fail" and any(v["reason"] == "volume_basis_unavailable" for v in res.violations)


def test_component_not_yet_available_is_pending(tmp_path):
    late = [_comp(k, available_time="2026-11-10T10:00:00Z") if k == "block" else _comp(k) for k in CATS]
    res = _named_day(tmp_path, comps=late)
    assert res.outcome == "pending_official" and res.reason == "official_volume_component_not_yet_available"


def test_report_script_uses_component_basis_read_only(tmp_path):
    store = _store(tmp_path / "store"); store.put_symbol_day("2330", DAY, _bars())
    _write_snapshot(tmp_path / "off")
    before = sorted(str(p) for p in tmp_path.rglob("*"))
    out = subprocess.run([sys.executable, str(ROOT / "scripts/report_intraday_reconciliation.py"),
                          "--store-root", str(tmp_path / "store"), "--official-root", str(tmp_path / "off")],
                         capture_output=True, text=True, check=True, cwd=tmp_path)
    assert json.loads(out.stdout)["summary"]["outcome_counts"] == {"pass": 1}
    assert sorted(str(p) for p in tmp_path.rglob("*")) == before


def test_component_basis_write_path_pass_record_and_loader(tmp_path):
    store = _store(tmp_path / "store"); store.put_symbol_day("2330", DAY, _bars())
    off = OfficialDaily.from_snapshot(_write_snapshot(tmp_path / "off"))
    res = _run(store, off)
    assert res.outcome == "pass" and len(read_reconciled_rows(store, "2330", DAY)) == 271
    assert _run(store, off).unchanged


def test_only_malformed_component_evidence_fails_closed_and_loader_empty(tmp_path):
    """P1: unreadable component evidence with NO parseable component must not be treated as absent."""
    root = _write_snapshot(tmp_path / "off", comps=[])  # total == REGULAR, would pass legacy basis
    cdir = root / "normalized" / "tw_price_daily_volume_components" / DAY
    cdir.mkdir(parents=True)
    (cdir / "bad.jsonl").write_text("{not json\n")
    off = OfficialDaily.from_snapshot(root)
    assert off.components_for("2330", DAY)  # marker preserved
    store = _store(tmp_path / "store"); store.put_symbol_day("2330", DAY, _bars())
    before = sorted(str(p) for p in (tmp_path / "store").rglob("*"))
    ro = _run(store, off, write=False)  # read-only: verdict only, no writes
    assert ro.outcome == "fail" and sorted(str(p) for p in (tmp_path / "store").rglob("*")) == before
    res = _run(store, off)
    assert res.outcome == "fail"
    assert any(v["reason"] == "volume_basis_unavailable" for v in res.violations)
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(store, "2330", DAY) == []


@pytest.mark.parametrize("ident", [{"symbol": None}, {"date": None}, {"date": "garbage"}, {"symbol": "  "}, {"date": "2026-13-45"}])
def test_invalid_component_identity_fails_closed_not_legacy_fallback(tmp_path, ident):
    """P1: null/blank/invalid symbol or date must stay an unattributable marker, never legacy total."""
    root = _write_snapshot(tmp_path / "off", total=REGULAR, comps=[_comp("block", **ident)])
    off = OfficialDaily.from_snapshot(root)
    assert off.components_for("2330", DAY)
    store = _store(tmp_path / "store"); store.put_symbol_day("2330", DAY, _bars())
    before = sorted(str(p) for p in (tmp_path / "store").rglob("*"))
    ro = _run(store, off, write=False)
    assert ro.outcome == "fail" and sorted(str(p) for p in (tmp_path / "store").rglob("*")) == before
    res = _run(store, off)
    assert res.outcome == "fail" and store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(store, "2330", DAY) == []


def test_direct_dataset_dir_root_uses_canonical_component_root(tmp_path):
    bad = [_comp(k, volume=-1) if k == "block" else _comp(k) for k in CATS]
    root = _write_snapshot(tmp_path / "off", comps=bad)
    store = _store(tmp_path / "store"); store.put_symbol_day("2330", DAY, _bars())
    for form in (root, root / "normalized" / "tw_price_daily"):
        off = OfficialDaily.from_snapshot(form)
        assert _run(store, off, write=False).outcome == "fail"
    res = _run(store, OfficialDaily.from_snapshot(root / "normalized" / "tw_price_daily"))
    assert res.outcome == "fail" and read_reconciled_rows(store, "2330", DAY) == []
    out = subprocess.run([sys.executable, str(ROOT / "scripts/report_intraday_reconciliation.py"),
                          "--store-root", str(tmp_path / "store"),
                          "--official-root", str(root / "normalized" / "tw_price_daily")],
                         capture_output=True, text=True, check=True, cwd=tmp_path)
    assert json.loads(out.stdout)["summary"]["outcome_counts"] == {"already_quarantined": 1}


# --- SOURCE-DAILY-BARS-READERS-COMPLETE-20261118: OfficialDaily.from_snapshot through DailyBarsReader -------------
def _hosted_official(root, days=5, codes=("2330", "2317", "6488")):
    """Run files in the hosted shape (body.symbol bare, normalized_row.symbol_canonical venue qualified), their
    daily bars through the real backfill, and a fixed seed for the values. Returns the sorted days."""
    pytest.importorskip("pyarrow")
    import random

    from scripts import backfill_daily_bars as bf
    from services.source_ingestion.security_listing import ListingState

    rng = random.Random(20261118)
    day0 = datetime(2026, 11, 2)
    out = []
    for i in range(days):
        day = (day0 + timedelta(days=i)).date().isoformat()
        out.append(day)
        d = root / "normalized" / "tw_price_daily" / f"date={day}"
        d.mkdir(parents=True, exist_ok=True)
        lines = []
        for code in codes:
            close = round(10 + rng.random() * 900, 2)
            body = {"symbol": code, "date": day, "market": "TWSE", "open": close, "high": round(close * 1.01, 2),
                    "low": round(close * 0.99, 2), "close": close, "volume": rng.randrange(1000, 90_000_000),
                    "available_time": f"{day}T14:30:00+08:00"}
            lines.append(json.dumps({"source_id": f"s-{code}-{day}", "metadata": {
                "body": json.dumps(body), "normalized_row": {**body, "symbol_canonical": f"{code}.TWSE", "trade_date": day}}}))
        (d / "a.jsonl").write_text("\n".join(lines) + "\n")
    state = ListingState(last_success_date="2026-11-17")
    for code in codes:
        state.allowlist[code] = {"venue": "TWSE", "category": "x", "cfi": "ESVUFR", "is_warrant": False,
                                 "first_seen": "2026-01-01", "last_seen": "2026-11-17"}
    bf.backfill(root, state, today="2026-11-17", apply=True)
    return out


def _view(off):
    return {(r.symbol, r.date): (r.open, r.high, r.low, r.close, r.volume, r.available_at)
            for rows in off._rows.values() for r in rows}


def test_official_daily_from_daily_bars_equals_the_run_file_read(tmp_path):
    days = _hosted_official(tmp_path)
    old = OfficialDaily.from_snapshot(tmp_path, reader="run_files")
    new = OfficialDaily.from_snapshot(tmp_path, reader="daily_bars")
    assert len(_view(old)) == 15 and _view(new) == _view(old)  # zero mismatches: values and available_time
    assert new.dates_present == old.dates_present == frozenset(days)
    for sym in ("2330", "2317", "6488"):
        for day in days:
            assert [r.ohlcv() for r in new.rows_for(sym, day)] == [r.ohlcv() for r in old.rows_for(sym, day)]
    assert new.skipped_without_volume == 0
    assert {r.market for rows in new._rows.values() for r in rows} == {r.market for rows in old._rows.values() for r in rows} == {"TWSE"}


def test_official_daily_symbol_forms_find_the_same_rows(tmp_path):
    days = _hosted_official(tmp_path)
    for reader in ("run_files", "daily_bars"):
        off = OfficialDaily.from_snapshot(tmp_path, reader=reader)
        assert off.rows_for("2330.TWSE", days[0]) == off.rows_for("2330", days[0]) != []
        assert off.rows_for("2330.TW", days[0]) == off.rows_for("2330", days[0])


def test_official_daily_provenance_is_the_named_replacement_and_tracks_the_stored_bar(tmp_path):
    days = _hosted_official(tmp_path)
    old = OfficialDaily.from_snapshot(tmp_path, reader="run_files").rows_for("2330", days[0])[0]
    new = OfficialDaily.from_snapshot(tmp_path, reader="daily_bars").rows_for("2330", days[0])[0]
    assert set(old.ref) == {"path", "line", "line_sha256", "source_id"}
    assert new.ref["reader"] == "daily_bars" and new.ref["line"] is None and new.ref["source_id"] is None
    assert new.ref["path"] == f"daily_bars/_manifest/date={days[0]}.json"
    assert len(new.ref["line_sha256"]) == 64 and new.ref["content_digest"]
    again = OfficialDaily.from_snapshot(tmp_path, reader="daily_bars").rows_for("2330", days[0])[0]
    assert again.ref == new.ref  # stable: the idempotence check compares it
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    stored = DailyBarsStore(tmp_path)
    rows = stored._read_day_rows(stored.read_manifest(days[0]))
    bumped = [dict(r, close=r["close"] + 1.0, high=r["high"] + 1.0, content_hash="changed") for r in rows.values()]
    stored.write_day(days[0], bumped, ingest_run_id="bump")
    changed = OfficialDaily.from_snapshot(tmp_path, reader="daily_bars").rows_for("2330", days[0])[0]
    assert changed.ref["line_sha256"] != new.ref["line_sha256"] and changed.close == new.close + 1


def test_official_daily_from_daily_bars_survives_run_file_deletion_and_reports_a_missing_store(tmp_path):
    import shutil

    days = _hosted_official(tmp_path)
    shutil.rmtree(tmp_path / "normalized")
    off = OfficialDaily.from_snapshot(tmp_path, reader="daily_bars")
    assert len(off.rows_for("2330", days[0])) == 1
    shutil.rmtree(tmp_path / "daily_bars")
    with pytest.raises(ReconcileError, match="governed daily bars directory missing"):
        OfficialDaily.from_snapshot(tmp_path, reader="daily_bars")
    with pytest.raises(ReconcileError, match="not one of run_files, daily_bars"):
        OfficialDaily.from_snapshot(tmp_path, reader="typo")


def test_official_daily_reads_the_named_setting_and_defaults_to_run_files(tmp_path, monkeypatch):
    days = _hosted_official(tmp_path)
    monkeypatch.delenv("PANTHEON_DAILY_PRICE_READER", raising=False)
    default = OfficialDaily.from_snapshot(tmp_path)
    assert default.rows_for("2330", days[0])[0].ref.get("reader") is None  # run files
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    assert OfficialDaily.from_snapshot(tmp_path).rows_for("2330", days[0])[0].ref["reader"] == "daily_bars"
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "typo")
    with pytest.raises(ValueError, match="PANTHEON_DAILY_PRICE_READER"):
        OfficialDaily.from_snapshot(tmp_path)


def test_a_volume_lots_only_row_is_not_an_official_bar_in_daily_bars_mode_and_is_counted(tmp_path):
    """Named difference: TPEx monthly history carries only ``volume_lots``; daily bars hold no such column."""
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    day = "2026-11-10"
    d = tmp_path / "normalized" / "tw_price_daily" / f"date={day}"
    d.mkdir(parents=True)
    body = {"symbol": "6488", "date": day, "market": "TPEX", "open": 10, "high": 11, "low": 9, "close": 10,
            "volume": None, "volume_lots": 5, "available_time": AVAIL}
    (d / "a.jsonl").write_text(json.dumps({"metadata": {"body": json.dumps(body)}}) + "\n")
    assert OfficialDaily.from_snapshot(tmp_path, reader="run_files").rows_for("6488", day)[0].volume == Decimal(5000)
    from scripts.backfill_daily_bars import effective_metadata

    rec = SimpleNamespace(metadata={**effective_metadata({"metadata": {"body": json.dumps(body)}}), "symbol_canonical": "6488.TWO"},
                          source_id="s", is_rejected=False)
    DailyBarsStore(tmp_path).write_records([rec], ingest_run_id="x", default_market="TW")
    new = OfficialDaily.from_snapshot(tmp_path, reader="daily_bars")
    assert new.rows_for("6488", day) == [] and new.skipped_without_volume == 1


def _backfilled_named_day(tmp_path, **kw):
    pytest.importorskip("pyarrow")
    from scripts import backfill_daily_bars as bf
    from services.source_ingestion.security_listing import ListingState

    off = _write_snapshot(tmp_path / "off", **kw)
    path = next((off / "normalized" / "tw_price_daily" / DAY).glob("a.jsonl"))
    rec = json.loads(path.read_text())
    body = json.loads(rec["metadata"]["body"])
    rec["metadata"]["normalized_row"] = {**body, "symbol_canonical": "2330.TWSE", "trade_date": DAY}
    path.write_text(json.dumps(rec) + "\n")
    # the backfill reads write-date partitions (date=*); this fixture's snapshot dir is named by the day
    partition = off / "normalized" / "tw_price_daily" / f"date={DAY}"
    partition.mkdir()
    (partition / "a.jsonl").write_text(path.read_text())
    state = ListingState(last_success_date="2026-11-17")
    state.allowlist["2330"] = {"venue": "TWSE", "category": "x", "cfi": "ESVUFR", "is_warrant": False,
                               "first_seen": "2026-01-01", "last_seen": "2026-11-17"}
    bf.backfill(off, state, today="2026-11-17", apply=True)
    return off


def test_reconcile_outcome_and_volume_basis_are_the_same_from_daily_bars(tmp_path):
    off = _backfilled_named_day(tmp_path)
    store = _store(tmp_path / "store")
    store.put_symbol_day("2330", DAY, _bars())
    results = {}
    for reader in ("run_files", "daily_bars"):
        results[reader] = _run(store, OfficialDaily.from_snapshot(off, reader=reader), write=False)
    old, new = results["run_files"], results["daily_bars"]
    assert old.outcome == new.outcome == "pass"
    assert old.official == new.official and old.observed == new.observed
    assert old.official_available_at == new.official_available_at
    ob, nb = old.source_refs["volume_basis"], new.source_refs["volume_basis"]
    assert ob["comparable_volume"] == nb["comparable_volume"] == str(REGULAR)
    assert {c["market"] for c in nb["components"]} == {"TWSE"}
    # the named provenance difference: the official ref is the manifest and row hash instead of file and line
    assert old.source_refs["official"]["path"] != new.source_refs["official"]["path"]
    assert new.source_refs["official"]["reader"] == "daily_bars"


# ---------------------------------------------------------------------------
# INTRADAY-EXISTING-OWNER-WRITER-20261204: end-to-end scheduled HTTP intake
# ---------------------------------------------------------------------------


def _kbar_raw_rows(symbol: str = "2330", day: str = DAY, *, close: float = 104.0, vol: int = 100, extra_minutes: tuple[str, ...] = ()):
    start = datetime.fromisoformat(f"{day}T09:00:00")
    rows = [
        {
            "date": day,
            "minute": (start + timedelta(minutes=i)).strftime("%H:%M:%S"),
            "stock_id": symbol,
            "open": 100.0,
            "high": 110.0 if i == 5 else 105.0,
            "low": 95.0 if i == 7 else 99.0,
            "close": close if i == 270 else 100.5,
            "volume": vol,
        }
        for i in range(271)
    ]
    for minute in extra_minutes:
        rows.append({**rows[-1], "minute": minute})
    return rows


def _write_official_daily_partition(market_root: Path, rows: list[dict[str, object]], day: str = DAY) -> None:
    part = market_root / "normalized" / "tw_price_daily" / f"date={day}"
    part.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({"source_id": f"twse:{day}:{row['symbol']}", "metadata": {"body": json.dumps(row)}})
        for row in rows
    ]
    (part / "official-run.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _setup_scheduled_intraday_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    disk_free_bytes: int = 150 * 1024**3,
    token: str | None = "offline-test-token",
    fetch_overrides: dict[str, object] | None = None,
    set_intraday_root: bool = True,
):
    import shutil
    from fastapi.testclient import TestClient
    from services.source_ingestion.connectors import finmind_taiwan as fm
    from services.source_ingestion.connectors.base import SourceRecord
    from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanKBarAdapter, KBarHourlyBudget
    from services.source_ingestion.main import create_app
    from services.source_ingestion.runtime import SourceIngestionRuntime

    data_dir = tmp_path / "data"
    market_root = tmp_path / "market"
    intraday_root = tmp_path / "intraday"
    monkeypatch.setenv("SOURCE_INGEST_STARTUP_STAGE_LOG", "0")
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(market_root))
    if set_intraday_root:
        monkeypatch.setenv("INTRADAY_STORE_ROOT", str(intraday_root))
    else:
        monkeypatch.delenv("INTRADAY_STORE_ROOT", raising=False)
    if token is None:
        monkeypatch.delenv("FINMIND_API_TOKEN", raising=False)
    else:
        monkeypatch.setenv("FINMIND_API_TOKEN", token)
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=200 * 1024**3, used=max(0, 200 * 1024**3 - disk_free_bytes), free=disk_free_bytes),
    )
    budget = KBarHourlyBudget(4500, clock=lambda: 0)
    monkeypatch.setattr(fm, "_SHARED_KBAR_BUDGET", budget)

    rt = SourceIngestionRuntime(data_dir=data_dir)
    app = create_app(rt)
    client = TestClient(app)

    # Seed daily latest close for 2330 to assert byte-for-byte isolation across every minute run
    daily_rec = SourceRecord(
        source_id=f"daily-{DAY}-2330",
        connector_id="tw-twse-tpex-official-market",
        source_type="market",
        title="2330 daily",
        content_ref=f"ref://daily/{DAY}/2330",
        metadata={"dataset": "tw_price_daily", "symbol": "2330", "close": 104.0, "event_time": f"{DAY}T06:30:00Z", "market": "TW"},
    )
    rt.latest_market_snapshot_store.append_normalized_records(
        [daily_rec], ingest_run_id="run-daily-seed", observed_at=f"{DAY}T06:30:00Z"
    )

    adapter = FinMindTaiwanKBarAdapter()
    raw_fetch = dict(adapter.fetch_config())
    fetch_cfg = {k: raw_fetch[k] for k in ("mode", "adapter", "max_records", "adapter_config", "request") if k in raw_fetch}
    if fetch_overrides:
        fetch_cfg.update(fetch_overrides)
    rt.connector_store.upsert_config(adapter.connector(), fetch_cfg)
    return rt, client, intraday_root, market_root, budget


def test_scheduled_active_universe_post_close_connects_k1_k2_k3_and_projection_idempotently(tmp_path, monkeypatch):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindLiveFetcher
    from services.source_ingestion.intraday_reconcile import read_record

    rt, client, intraday_root, market_root, _budget = _setup_scheduled_intraday_app(tmp_path, monkeypatch)
    _write_official_daily_partition(
        market_root,
        [
            {
                "symbol": "2330", "symbol_canonical": "2330.TWSE", "date": DAY, "market": "TWSE",
                "open": 100.0, "high": 110.0, "low": 95.0, "close": 104.0,
                "volume": 271 * 100 * 1000, "available_time": f"{DAY}T06:30:00Z",
            }
        ],
    )
    daily_before = client.get("/api/source-ingest/snapshots/latest?symbol=2330").content
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330&frequency=1m").status_code == 404

    calls: list[tuple[str, str]] = []

    def fake_fetch_kbar(self, symbol: str, day: str):
        calls.append((symbol, day))
        return (
            {"status": 200, "data": _kbar_raw_rows(symbol, day)},
            {"fetched_at": f"{day}T08:00:00Z", "request_url": "https://api.finmindtrade.com/x?token=SECRET"},
        )

    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", fake_fetch_kbar)

    sched = client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY, "members": [{"symbol": "2330.TWSE", "tier": "core_universe"}], "enqueue": True},
    )
    assert sched.status_code == 200 and sched.json()["summary"]["enqueued_count"] == 1

    run1 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run1.status_code == 200, run1.text
    body1 = run1.json()
    assert len(body1["ran"]) == 1 and body1["failed"] == []
    assert calls == [("2330", DAY)]

    istore = IntradayStore(intraday_root)
    assert istore.symbol_day_status("2330", DAY) == "accepted"
    raw_bytes_before = istore.raw_path("2330", DAY).read_bytes()
    shard_bytes_before = istore.shard_path("2330", DAY).read_bytes()
    manifest_bytes_before = istore.manifest_path(DAY).read_bytes()
    assert b"SECRET" not in raw_bytes_before

    rec1 = read_record(istore, "2330", DAY)
    assert rec1 is not None and rec1["outcome"] == "pass" and rec1["config_hash"] == CFG.config_hash
    assert rec1["bar_availability_ts"] >= rec1["reconciled_at"]
    assert rec1["bar_availability_ts"] > f"{DAY}T05:31:00Z"  # never backdated to 13:31 bar_end
    reconciled_rows = read_reconciled_rows(istore, "2330", DAY)
    assert len(reconciled_rows) == 271 and all(r["session_date"] == DAY for r in reconciled_rows)

    snap_1m = client.get("/api/source-ingest/snapshots/latest?symbol=2330&frequency=1m")
    assert snap_1m.status_code == 200, snap_1m.text
    snap_body = snap_1m.json()
    assert snap_body["dataset"] == "tw_price_1m"
    assert snap_body["closes"][-1] == 104.0
    assert snap_body["event_time"] == f"{DAY}T05:31:00Z"
    assert (
        datetime.fromisoformat(snap_body["observed_at"].replace("Z", "+00:00"))
        == datetime.fromisoformat(rec1["bar_availability_ts"].replace("Z", "+00:00"))
    )
    assert snap_body["lineage"]["connector_ids"] == ["tw-finmind-kbar-1m"]

    # Daily close snapshot untouched; no second raw/normalized store under market_data_store
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330").content == daily_before
    assert list(market_root.rglob("*tw_price_1m*")) == []
    assert list(market_root.rglob("*kbar*")) == []

    # Idempotent rerun: 0 provider calls, immutable raw/shard/manifest, preserved reconciled_at
    sched2 = client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY, "members": [{"symbol": "2330.TWSE", "tier": "core_universe"}], "enqueue": True},
    )
    assert sched2.status_code == 200 and sched2.json()["summary"]["enqueued_count"] == 1
    run2 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run2.status_code == 200 and len(run2.json()["ran"]) == 1 and run2.json()["failed"] == []
    assert calls == [("2330", DAY)]  # zero new provider requests
    assert istore.raw_path("2330", DAY).read_bytes() == raw_bytes_before
    assert istore.shard_path("2330", DAY).read_bytes() == shard_bytes_before
    assert istore.manifest_path(DAY).read_bytes() == manifest_bytes_before
    assert read_record(istore, "2330", DAY)["reconciled_at"] == rec1["reconciled_at"]
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330").content == daily_before


def test_scheduled_intraday_unavailable_official_stays_pending_then_reconciles_on_arrival(tmp_path, monkeypatch):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindLiveFetcher

    rt, client, intraday_root, market_root, _budget = _setup_scheduled_intraday_app(tmp_path, monkeypatch)
    daily_before = client.get("/api/source-ingest/snapshots/latest?symbol=2330").content

    calls: list[tuple[str, str]] = []

    def fake_fetch_kbar(self, symbol: str, day: str):
        calls.append((symbol, day))
        return {"status": 200, "data": _kbar_raw_rows(symbol, day)}, {"fetched_at": f"{day}T08:00:00Z"}

    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", fake_fetch_kbar)

    # Pass 1: official daily snapshot directory absent -> pending_official, NOT quarantined, NOT projected
    client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY, "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True},
    )
    run1 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run1.status_code == 200 and len(run1.json()["ran"]) == 1 and run1.json()["failed"] == []
    istore = IntradayStore(intraday_root)
    assert istore.symbol_day_status("2330", DAY) == "accepted"
    assert not istore.quarantine_path("2330", DAY).exists()
    assert read_reconciled_rows(istore, "2330", DAY) == []
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330&frequency=1m").status_code == 404
    outcome1 = rt.connector_store.get_fetch_state("tw-finmind-kbar-1m")["intraday_outcome"]
    assert outcome1["status"] == "pending_official"
    assert outcome1["official_daily_status"] == "unavailable"
    assert outcome1["reconciliation"]["outcome_counts"] == {"pending_official": 1}
    assert outcome1["projection"]["projected_symbol_days"] == 0
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value is None

    # Pass 2: official daily exists but available_time is in the future -> still pending_official (PIT)
    _write_official_daily_partition(
        market_root,
        [
            {
                "symbol": "2330", "date": DAY, "open": 100.0, "high": 110.0, "low": 95.0,
                "close": 104.0, "volume": 271 * 100 * 1000, "available_time": "2099-01-01T06:30:00Z",
            }
        ],
    )
    client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY, "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True},
    )
    run2 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run2.status_code == 200 and len(run2.json()["ran"]) == 1
    assert calls == [("2330", DAY)]  # idempotent: 0 extra provider calls
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330&frequency=1m").status_code == 404
    assert rt.connector_store.get_fetch_state("tw-finmind-kbar-1m")["intraday_outcome"]["status"] == "pending_official"

    # Pass 3: official daily becomes available -> 0 provider calls, reconciles to pass, projects 1m snapshot
    _write_official_daily_partition(
        market_root,
        [
            {
                "symbol": "2330", "venue": "TWSE", "date": DAY, "open": 100.0, "high": 110.0, "low": 95.0,
                "close": 104.0, "volume": 271 * 100 * 1000, "available_time": f"{DAY}T06:30:00Z",
            }
        ],
    )
    client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY, "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True},
    )
    run3 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run3.status_code == 200 and len(run3.json()["ran"]) == 1
    assert calls == [("2330", DAY)]  # still 0 extra provider calls
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330&frequency=1m").status_code == 200
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value == DAY
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330").content == daily_before


def test_scheduled_intraday_quarantines_mismatch_and_preserves_quarantine_on_retry(tmp_path, monkeypatch):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindLiveFetcher

    rt, client, intraday_root, market_root, _budget = _setup_scheduled_intraday_app(tmp_path, monkeypatch)
    _write_official_daily_partition(
        market_root,
        [
            {
                "symbol": "2317", "venue": "TWSE", "date": DAY, "open": 100.0, "high": 110.0, "low": 95.0,
                "close": 104.0, "volume": 271 * 100 * 1000, "available_time": f"{DAY}T06:30:00Z",
            },
            {
                "symbol": "2330", "date": DAY, "open": 100.0, "high": 110.0, "low": 95.0,
                "close": 150.0, "volume": 271 * 100 * 1000, "available_time": f"{DAY}T06:30:00Z",
            },
            {
                "symbol": "2454", "date": DAY, "open": 100.0, "high": 110.0, "low": 95.0,
                "close": 104.0, "volume": 271 * 100 * 1000, "available_time": f"{DAY}T06:30:00Z",
            },
        ],
    )
    daily_before = client.get("/api/source-ingest/snapshots/latest?symbol=2330").content

    calls: list[tuple[str, str]] = []

    def fake_fetch_kbar(self, symbol: str, day: str):
        calls.append((symbol, day))
        extra = ("13:33:00",) if symbol == "2454" else ()
        return {"status": 200, "data": _kbar_raw_rows(symbol, day, extra_minutes=extra)}, {"fetched_at": f"{day}T08:00:00Z"}

    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", fake_fetch_kbar)

    members = [
        {"symbol": "2317", "tier": "core_universe"},
        {"symbol": "2330", "tier": "core_universe"},
        {"symbol": "2454", "tier": "candidate_universe"},
    ]
    client.post("/api/source-ingest/active-universe/schedule", json={"run_date": DAY, "members": members, "enqueue": True})
    run1 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run1.status_code == 200 and len(run1.json()["ran"]) == 1 and run1.json()["failed"] == []
    assert calls == [("2317", DAY), ("2330", DAY), ("2454", DAY)]

    istore = IntradayStore(intraday_root)
    assert istore.symbol_day_status("2317", DAY) == "accepted"
    assert istore.symbol_day_status("2330", DAY) == "quarantined"
    assert istore.symbol_day_status("2454", DAY) == "quarantined"
    assert istore.quarantine_path("2330", DAY).exists()
    assert istore.quarantine_path("2454", DAY).exists()
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2317&frequency=1m").status_code == 200
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330&frequency=1m").status_code == 404
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2454&frequency=1m").status_code == 404
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330").content == daily_before

    # Retry preserves both quarantines with 0 provider calls
    q2330_before = istore.quarantine_path("2330", DAY).read_bytes()
    q2454_before = istore.quarantine_path("2454", DAY).read_bytes()
    client.post("/api/source-ingest/active-universe/schedule", json={"run_date": DAY, "members": members, "enqueue": True})
    run2 = client.post("/api/source-ingest/run-scheduled", json={})
    assert run2.status_code == 200 and len(run2.json()["ran"]) == 1
    assert calls == [("2317", DAY), ("2330", DAY), ("2454", DAY)]
    assert istore.quarantine_path("2330", DAY).read_bytes() == q2330_before
    assert istore.quarantine_path("2454", DAY).read_bytes() == q2454_before
    outcome2 = rt.connector_store.get_fetch_state("tw-finmind-kbar-1m")["intraday_outcome"]
    assert outcome2["reconciliation"]["outcome_counts"] == {"already_quarantined": 2, "pass": 1}
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330&frequency=1m").status_code == 404


def test_scheduled_intraday_typed_failures_for_credential_quota_disk_root_and_cap(tmp_path, monkeypatch):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindLiveFetcher, FinMindQuotaError

    # 1. Missing FINMIND_API_TOKEN -> typed credential_unavailable, 0 calls, 0 requests, 0 budget, 0 manifests
    rt1, c1, root1, _m1, b1 = _setup_scheduled_intraday_app(tmp_path / "c1", monkeypatch, token=None)
    calls1: list[tuple[str, str]] = []
    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", lambda self, s, d: calls1.append((s, d)))
    c1.post("/api/source-ingest/active-universe/schedule", json={"run_date": DAY, "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True})
    r1 = c1.post("/api/source-ingest/run-scheduled", json={}).json()
    assert calls1 == [] and len(r1["failed"]) == 1
    tf1 = r1["failed"][0]["receipt"]["typed_failure"]
    assert tf1["category"] == "credential" and tf1["code"] == "credential_unavailable" and tf1["retryable"] is False
    assert b1.snapshot()["used_this_hour"] == 0
    fs1 = rt1.connector_store.get_fetch_state("tw-finmind-kbar-1m")
    assert fs1["attempts"] == 1 and fs1["failed_attempts"] == 1 and fs1["successful_attempts"] == 0
    assert fs1["intraday_outcome"]["request_sent"] is False
    assert fs1["intraday_outcome"]["backfill"]["status"] == "credential_error"
    assert fs1["intraday_outcome"]["backfill"]["requests"] == 0
    assert fs1["intraday_outcome"]["budget"]["used_this_hour"] == 0
    assert not (root1 / "normalized").exists()

    # 2. HTTP 402 quota -> typed provider_quota_or_rate_limit, same-hour retry makes 0 network calls
    rt2, c2, root2, _m2, budget2 = _setup_scheduled_intraday_app(tmp_path / "c2", monkeypatch)
    calls2: list[tuple[str, str]] = []

    def boom_402(self, s, d):
        calls2.append((s, d))
        raise FinMindQuotaError("HTTP 402 quota")

    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", boom_402)
    c2.post("/api/source-ingest/active-universe/schedule", json={"run_date": DAY, "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True})
    r2 = c2.post("/api/source-ingest/run-scheduled", json={}).json()
    assert len(calls2) == 1 and len(r2["failed"]) == 1
    tf2 = r2["failed"][0]["receipt"]["typed_failure"]
    assert tf2["code"] == "provider_quota_or_rate_limit" and tf2["error_type"] == "FinMindQuotaError"
    assert budget2.snapshot()["blocked_by_402"] is True
    # Another scheduled attempt in the same hour makes zero calls
    c2.post("/api/source-ingest/active-universe/schedule", json={"run_date": DAY, "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True})
    c2.post("/api/source-ingest/run-scheduled", json={})
    assert len(calls2) == 1

    # 3. Low disk (< 20 GB floor) -> DiskBudgetExhausted, 0 calls, 0 writes
    rt3, c3, root3, _m3, _b3 = _setup_scheduled_intraday_app(tmp_path / "c3", monkeypatch, disk_free_bytes=1 * 1024**3)
    calls3: list[tuple[str, str]] = []
    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", lambda self, s, d: calls3.append((s, d)))
    c3.post("/api/source-ingest/active-universe/schedule", json={"run_date": DAY, "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True})
    r3 = c3.post("/api/source-ingest/run-scheduled", json={}).json()
    assert calls3 == [] and len(r3["failed"]) == 1
    assert r3["failed"][0]["receipt"]["typed_failure"]["error_type"] == "DiskBudgetExhausted"
    assert "disk_budget_exhausted" in r3["failed"][0]["error"]
    assert not (root3 / "normalized").exists()

    # 4. Missing INTRADAY_STORE_ROOT -> IntradayStoreError, 0 calls
    rt4, c4, _root4, _m4, _b4 = _setup_scheduled_intraday_app(tmp_path / "c4", monkeypatch, set_intraday_root=False)
    calls4: list[tuple[str, str]] = []
    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", lambda self, s, d: calls4.append((s, d)))
    c4.post("/api/source-ingest/active-universe/schedule", json={"run_date": DAY, "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True})
    r4 = c4.post("/api/source-ingest/run-scheduled", json={}).json()
    assert calls4 == [] and len(r4["failed"]) == 1
    assert r4["failed"][0]["receipt"]["typed_failure"]["error_type"] == "IntradayStoreError"

    # 5. Configured fetch.max_records=100 (< 271) -> fails closed without truncation, writes, or inner retry
    rt5, c5, root5, _m5, _b5 = _setup_scheduled_intraday_app(
        tmp_path / "c5", monkeypatch, fetch_overrides={"max_records": 100}
    )
    calls5: list[tuple[str, str]] = []

    def cap_fetch(self, s, d):
        calls5.append((s, d))
        return {"status": 200, "data": _kbar_raw_rows(s, d)}, {"fetched_at": f"{d}T08:00:00Z"}

    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", cap_fetch)
    c5.post("/api/source-ingest/active-universe/schedule", json={"run_date": DAY, "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True})
    r5 = c5.post("/api/source-ingest/run-scheduled", json={}).json()
    assert len(calls5) == 1 and len(r5["failed"]) == 1
    fs5 = rt5.connector_store.get_fetch_state("tw-finmind-kbar-1m")
    assert fs5["attempts"] == 1 and fs5["intraday_outcome"]["backfill"]["requests"] == 1
    assert r5["failed"][0]["receipt"]["typed_failure"]["category"] == "validation"
    assert IntradayStore(root5).read_manifest(DAY) is None


def test_scheduled_intraday_single_attempt_blocks_inner_retry_without_affecting_other_connectors(tmp_path, monkeypatch):
    from services.source_ingestion.connectors.base import SourceConnector
    from services.source_ingestion.connectors.finmind_taiwan import FinMindFetchError, FinMindLiveFetcher

    # 1. Single 2330 provider FinMindFetchError (e.g. HTTP 502) -> exactly 1 provider call, 1 fetch attempt, 1 DLQ attempt
    rt1, c1, root1, _m1, budget1 = _setup_scheduled_intraday_app(tmp_path / "err502", monkeypatch)
    calls1: list[tuple[str, str]] = []

    def fail_502(self, symbol: str, day: str):
        calls1.append((symbol, day))
        raise FinMindFetchError("HTTP 502 bad gateway")

    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", fail_502)
    s1 = c1.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY, "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True},
    ).json()
    assert s1["summary"]["enqueued_count"] == 1 and s1["enqueued"][0]["max_attempts"] == 1
    r1 = c1.post("/api/source-ingest/run-scheduled", json={}).json()
    assert r1["ran"] == [] and len(r1["failed"]) == 1
    assert calls1 == [("2330", DAY)]
    assert budget1.snapshot()["used_this_hour"] == 1
    fs1 = rt1.connector_store.get_fetch_state("tw-finmind-kbar-1m")
    assert fs1["attempts"] == 1 and fs1["failed_attempts"] == 1 and fs1["successful_attempts"] == 0
    assert fs1["intraday_outcome"]["status"] == "failed"
    assert fs1["intraday_outcome"]["backfill"]["requests"] == 1
    assert fs1["intraday_outcome"]["backfill"]["fetch_error_count"] == 1
    assert r1["failed"][0]["frontier"]["status"] == "failed"
    assert r1["failed"][0]["frontier"]["attempts"] == 1
    assert r1["failed"][0]["frontier"]["max_attempts"] == 1
    dlq1 = rt1.dead_letter_queue.entries()
    assert len(dlq1) == 1 and dlq1[0].event.payload["attempts"] == 1
    assert IntradayStore(root1).read_manifest(DAY) is None

    # 2. 2317 + 2330 with fetch.request.max_requests=1 -> exactly 1 provider call, ran=0/failed=1, truthful usage
    rt2, c2, root2, m2, budget2 = _setup_scheduled_intraday_app(
        tmp_path / "maxreq", monkeypatch, fetch_overrides={"request": {"max_requests": 1}}
    )
    _write_official_daily_partition(
        m2,
        [
            {
                "symbol": sym, "venue": "TWSE", "date": DAY, "open": 100.0, "high": 110.0, "low": 95.0,
                "close": 104.0, "volume": 271 * 100 * 1000, "available_time": f"{DAY}T06:30:00Z",
            }
            for sym in ("2317", "2330")
        ],
    )
    calls2: list[tuple[str, str]] = []

    def ok_fetch(self, symbol: str, day: str):
        calls2.append((symbol, day))
        return {"status": 200, "data": _kbar_raw_rows(symbol, day)}, {"fetched_at": f"{day}T08:00:00Z"}

    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", ok_fetch)
    members = [{"symbol": "2317", "tier": "core_universe"}, {"symbol": "2330", "tier": "core_universe"}]
    c2.post("/api/source-ingest/active-universe/schedule", json={"run_date": DAY, "members": members, "enqueue": True})
    r2 = c2.post("/api/source-ingest/run-scheduled", json={}).json()
    assert r2["ran"] == [] and len(r2["failed"]) == 1
    assert calls2 == [("2317", DAY)]
    assert budget2.snapshot()["used_this_hour"] == 1
    fs2 = rt2.connector_store.get_fetch_state("tw-finmind-kbar-1m")
    assert fs2["attempts"] == 1 and fs2["failed_attempts"] == 1 and fs2["successful_attempts"] == 0
    assert fs2["intraday_outcome"]["status"] == "failed"
    assert fs2["intraday_outcome"]["error_type"] == "SourceEvidenceError"
    assert fs2["intraday_outcome"]["backfill"]["status"] == "max_requests_reached"
    assert fs2["intraday_outcome"]["backfill"]["requests"] == 1
    assert fs2["intraday_outcome"]["backfill"]["written"] == 1
    istore2 = IntradayStore(root2)
    assert istore2.symbol_day_status("2317", DAY) == "accepted"
    assert istore2.symbol_day_status("2330", DAY) is None
    assert rt2.dead_letter_queue.entries()[0].event.payload["attempts"] == 1

    # Subsequent explicit scheduled run resumes cleanly for the remaining symbol and reconciles both
    c2.post("/api/source-ingest/active-universe/schedule", json={"run_date": DAY, "members": members, "enqueue": True})
    r2_next = c2.post("/api/source-ingest/run-scheduled", json={}).json()
    assert len(r2_next["ran"]) == 1 and r2_next["failed"] == []
    assert calls2 == [("2317", DAY), ("2330", DAY)]
    assert c2.get("/api/source-ingest/snapshots/latest?symbol=2317&frequency=1m").status_code == 200
    assert c2.get("/api/source-ingest/snapshots/latest?symbol=2330&frequency=1m").status_code == 200

    # 3. Unrelated connector in the SAME runtime keeps its inner max_attempts=2 retry behavior
    other_conn = SourceConnector(
        connector_id="other-retry-connector",
        source_type="market",
        provider="OfflineTest",
        license_scope="public",
    )
    rt2.connector_store.upsert_config(
        other_conn,
        {
            "mode": "static_records",
            "fail_until_attempt": 1,
            "failure_reason": "transient attempt 1 error",
            "records": [
                {
                    "source_id": "other-rec-1",
                    "title": "Retryable record",
                    "content_ref": "https://example.com/retry-1",
                    "metadata": {"body": "ok"},
                }
            ],
        },
    )
    rt2.schedule_config_store.upsert_schedule("other-retry-connector", interval_seconds=60, enabled=True)
    r_other = c2.post(
        "/api/source-ingest/run-scheduled",
        json={"exclusive_connector_ids": ["other-retry-connector"]},
    ).json()
    assert len(r_other["ran"]) == 1 and r_other["failed"] == []
    other_fs = rt2.connector_store.get_fetch_state("other-retry-connector")
    assert other_fs["attempts"] == 2 and other_fs["failed_attempts"] == 1 and other_fs["successful_attempts"] == 1


def test_scheduled_intraday_prepublication_and_early_empty_preserve_later_run_eligibility(tmp_path, monkeypatch):
    from zoneinfo import ZoneInfo
    from services.source_ingestion import intraday_backfill as ib
    from services.source_ingestion.connectors.finmind_taiwan import FinMindLiveFetcher
    from services.source_ingestion.intraday_reconcile import read_record

    taipei = ZoneInfo("Asia/Taipei")
    rt, client, intraday_root, market_root, _budget = _setup_scheduled_intraday_app(tmp_path, monkeypatch)
    _write_official_daily_partition(
        market_root,
        [
            {
                "symbol": "2330", "symbol_canonical": "2330.TWSE", "date": DAY, "market": "TWSE",
                "open": 100.0, "high": 110.0, "low": 95.0, "close": 104.0,
                "volume": 271 * 100 * 1000, "available_time": f"{DAY}T06:30:00Z",
            }
        ],
    )
    daily_before = client.get("/api/source-ingest/snapshots/latest?symbol=2330").content

    state = {"now": datetime(2026, 11, 10, 10, 0, tzinfo=taipei), "rows": []}
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(ib, "_utc_now", lambda: state["now"])

    def fake_fetch_kbar(self, symbol: str, day: str):
        calls.append((symbol, day))
        fetched = state["now"].astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        return {"status": 200, "data": list(state["rows"])}, {"fetched_at": fetched}

    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", fake_fetch_kbar)

    # 1. 10:00 Taipei (pre-publication): 0 provider calls, 0 writes, not_yet_published
    client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY, "members": [{"symbol": "2330.TWSE", "tier": "core_universe"}], "enqueue": True},
    )
    run_10 = client.post("/api/source-ingest/run-scheduled", json={}).json()
    assert len(run_10["ran"]) == 1 and run_10["failed"] == []
    assert calls == []
    istore = IntradayStore(intraday_root)
    assert istore.read_manifest(DAY) is None
    assert not istore.is_symbol_day_complete("2330", DAY)
    assert rt.connector_store.get_fetch_state("tw-finmind-kbar-1m")["intraday_outcome"]["status"] == "not_yet_published"
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value is None
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330&frequency=1m").status_code == 404

    # 2. 15:55 Taipei (after 15:50, delayed empty): 1 call, NOT persisted terminal provider_empty
    state["now"] = datetime(2026, 11, 10, 15, 55, tzinfo=taipei)
    client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY, "members": [{"symbol": "2330.TWSE", "tier": "core_universe"}], "enqueue": True},
    )
    run_1555 = client.post("/api/source-ingest/run-scheduled", json={}).json()
    assert len(run_1555["ran"]) == 1 and run_1555["failed"] == []
    assert calls == [("2330", DAY)]
    assert istore.read_manifest(DAY) is None
    assert not istore.is_symbol_day_complete("2330", DAY)
    assert rt.connector_store.get_fetch_state("tw-finmind-kbar-1m")["intraday_outcome"]["status"] == "provider_empty"
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value is None
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330&frequency=1m").status_code == 404

    # 3. 17:00 Taipei (271-bar fixture now published): SAME store fetches, reconciles pass, projects 1m snapshot
    state["now"] = datetime(2026, 11, 10, 17, 0, tzinfo=taipei)
    state["rows"] = _kbar_raw_rows("2330", DAY)
    client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY, "members": [{"symbol": "2330.TWSE", "tier": "core_universe"}], "enqueue": True},
    )
    run_1700 = client.post("/api/source-ingest/run-scheduled", json={}).json()
    assert len(run_1700["ran"]) == 1 and run_1700["failed"] == []
    assert calls == [("2330", DAY), ("2330", DAY)]
    assert istore.symbol_day_status("2330", DAY) == "accepted"
    rec = read_record(istore, "2330", DAY)
    assert rec is not None and rec["outcome"] == "pass"
    snap_1m = client.get("/api/source-ingest/snapshots/latest?symbol=2330&frequency=1m")
    assert snap_1m.status_code == 200 and snap_1m.json()["closes"][-1] == 104.0
    assert rt.store.get_watermark("tw-finmind-kbar-1m").value == DAY
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330").content == daily_before


def test_scheduled_intraday_works_with_daily_bars_reader_and_refuses_invalid_reader(tmp_path, monkeypatch):
    from services.source_ingestion.connectors.finmind_taiwan import FinMindLiveFetcher

    off = _backfilled_named_day(tmp_path / "dailybars_src")
    rt, client, intraday_root, market_root, _budget = _setup_scheduled_intraday_app(tmp_path / "svc", monkeypatch)
    # Copy the backfilled daily_bars + volume components into this runtime's market_data_store
    import shutil
    shutil.copytree(off / "daily_bars", market_root / "daily_bars")
    if (off / "normalized" / "tw_price_daily_volume_components").is_dir():
        shutil.copytree(
            off / "normalized" / "tw_price_daily_volume_components",
            market_root / "normalized" / "tw_price_daily_volume_components",
        )
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")

    # Minute bar volume matches REGULAR (271 bars * 100 lots * 1000 = 27_100_000 shares)
    def fake_fetch_kbar(self, symbol: str, day: str):
        return {"status": 200, "data": _kbar_raw_rows(symbol, day, vol=100)}, {"fetched_at": f"{day}T08:00:00Z"}

    monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", fake_fetch_kbar)

    client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY, "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True},
    )
    run_ok = client.post("/api/source-ingest/run-scheduled", json={}).json()
    assert len(run_ok["ran"]) == 1 and run_ok["failed"] == []
    assert client.get("/api/source-ingest/snapshots/latest?symbol=2330&frequency=1m").status_code == 200

    # Invalid reader name must fail closed (never silently treated as pending_official)
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "bogus_reader")
    client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY, "members": [{"symbol": "2330", "tier": "core_universe"}], "enqueue": True},
    )
    run_bad = client.post("/api/source-ingest/run-scheduled", json={}).json()
    assert len(run_bad["failed"]) == 1
    assert run_bad["failed"][0]["receipt"]["typed_failure"]["error_type"] == "ValueError"


@pytest.mark.parametrize(
    "mode,status_code,provider_msg",
    [
        ("app_json", 403, "Your level is not permitted"),
        ("app_json", 401, "Token invalid or expired"),
        ("http_error", 401, "Invalid API token"),
        ("http_error", 403, "Your level is not permitted"),
    ],
)
def test_scheduled_intraday_real_shaped_401_and_403_credential_refusals_account_once_with_no_retries(
    tmp_path, monkeypatch, mode, status_code, provider_msg
):
    import io
    import urllib.error
    from email.message import Message
    from services.source_ingestion.connectors import finmind_taiwan as fm
    from services.source_ingestion.connectors.finmind_taiwan import FinMindLiveFetcher

    secret_token = f"finmind-live-secret-{mode}-{status_code}"
    rt, client, intraday_root, _market_root, budget = _setup_scheduled_intraday_app(
        tmp_path / f"{mode}_{status_code}", monkeypatch, token=secret_token
    )
    calls: list[str] = []

    if mode == "app_json":
        def fake_fetch_kbar(self, symbol: str, day: str):
            calls.append(f"{symbol}:{day}")
            raw = json.dumps(
                {"status": status_code, "msg": f"{provider_msg} token_tail=tail{status_code}"}
            ).encode("utf-8")
            return self.parse_json_payload(
                raw,
                {
                    "http_status": 200,
                    "ratelimit_remaining": 4499,
                    "request_url": f"https://api.finmindtrade.com/api/v4/data?token={secret_token}",
                },
            )

        monkeypatch.setattr(FinMindLiveFetcher, "fetch_kbar", fake_fetch_kbar)
        expected_http_status = 200
        expected_remaining = 4499
    else:
        def fake_open_external_url(request, *, caller, timeout):
            calls.append(request.full_url)
            headers = Message()
            headers["X-RateLimit-Remaining"] = "5999"
            body = json.dumps(
                {"status": status_code, "msg": f"{provider_msg} {secret_token} token_tail=tail{status_code}"}
            ).encode("utf-8")
            raise urllib.error.HTTPError(
                request.full_url, status_code, "Unauthorized" if status_code == 401 else "Forbidden", headers, io.BytesIO(body)
            )

        monkeypatch.setattr(fm, "open_external_url", fake_open_external_url)
        expected_http_status = status_code
        expected_remaining = 5999

    members = [
        {"symbol": "2317.TWSE", "tier": "core_universe"},
        {"symbol": "2330.TWSE", "tier": "core_universe"},
    ]
    sched = client.post(
        "/api/source-ingest/active-universe/schedule",
        json={"run_date": DAY, "members": members, "enqueue": True},
    )
    assert sched.status_code == 200 and sched.json()["summary"]["enqueued_count"] == 1
    assert sched.json()["enqueued"][0]["max_attempts"] == 1

    res = client.post("/api/source-ingest/run-scheduled", json={})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ran"] == [] and len(body["failed"]) == 1
    # Exactly 1 provider/fixture call: stopped immediately on first symbol, no second symbol, no inner retry
    assert len(calls) == 1
    assert budget.snapshot()["used_this_hour"] == 1

    failed_row = body["failed"][0]
    tf = failed_row["receipt"]["typed_failure"]
    assert tf["category"] == "credential"
    assert tf["code"] == "credential_unavailable"
    assert tf["error_type"] == "FinMindCredentialError"
    assert tf["retryable"] is False
    assert failed_row["frontier"]["status"] == "failed"
    assert failed_row["frontier"]["attempts"] == 1
    assert failed_row["frontier"]["max_attempts"] == 1

    dlq = rt.dead_letter_queue.entries()
    assert len(dlq) == 1 and dlq[0].event.payload["attempts"] == 1

    fs = rt.connector_store.get_fetch_state("tw-finmind-kbar-1m")
    assert fs["attempts"] == 1 and fs["failed_attempts"] == 1 and fs["successful_attempts"] == 0
    outcome = fs["intraday_outcome"]
    assert outcome["status"] == "failed"
    assert outcome["error_type"] == "FinMindCredentialError"
    assert outcome["request_sent"] is True
    assert provider_msg in outcome["provider_msg"]
    assert outcome["quota_meta"]["http_status"] == expected_http_status
    assert outcome["quota_meta"]["ratelimit_remaining"] == expected_remaining
    assert "request_url" not in outcome["quota_meta"]
    assert outcome["backfill"]["status"] == "credential_error"
    assert outcome["backfill"]["requests"] == 1
    assert outcome["budget"]["used_this_hour"] == 1
    assert IntradayStore(intraday_root).read_manifest(DAY) is None

    # No secret token or token_tail leaked in persisted fetch state, receipt, or DLQ
    persisted_text = rt.connector_store.path.read_text(encoding="utf-8")
    assert secret_token not in persisted_text and f"tail{status_code}" not in persisted_text
    assert secret_token not in json.dumps(failed_row) and f"tail{status_code}" not in json.dumps(failed_row)
    assert "request_url" not in json.dumps(outcome)


# ---- read diagnostics: why a target symbol-day has no official row
def _quote(symbol, *, day=DAY, **kw):
    return {
        "symbol": symbol,
        "date": day,
        "open": 100,
        "high": 110,
        "low": 95,
        "close": 104,
        "volume": 27_100_000,
        "available_time": f"{day}T06:30:00Z",
        **kw,
    }


def _line(body, source_id="s", **meta):
    metadata = {**meta}
    if body is not None:
        metadata["body"] = body
    return json.dumps({"source_id": source_id, "metadata": metadata})


def _diagnosed(tmp_path, lines, symbols, *, day=DAY, days_arg=None):
    snap = tmp_path / "off" / "normalized" / "tw_price_daily" / day
    snap.mkdir(parents=True)
    (snap / "a.jsonl").write_text("".join(f"{x}\n" for x in lines), encoding="utf-8")
    store = _store(tmp_path / "store")
    for s in symbols:
        store.put_symbol_day(s, day, _bars(s, day=day, fetched=f"{day}T08:00:00Z"))
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    cmd = [
        sys.executable,
        str(ROOT / "scripts/report_intraday_reconciliation.py"),
        "--store-root",
        str(tmp_path / "store"),
        "--official-root",
        str(tmp_path / "off"),
    ]
    if days_arg is not None:
        cmd.extend(["--days", str(days_arg)])
    out = subprocess.run(cmd, capture_output=True, text=True, check=True, cwd=tmp_path)
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    return out.stdout, json.loads(out.stdout)


def test_report_explains_text_body_beside_normalized_row_and_other_market_valid_row(tmp_path):
    held = ["1101", "2317", "2330"]
    day = "2026-12-15"
    lines = [
        _line(
            f"RAW-TEXT {s},100,110",
            source_id=f"collector:collector-tw-twse-price-history:{s}:abc",
            normalized_row={
                "symbol": s,
                "symbol_canonical": f"{s}.TWSE",
                "trade_date": day,
                "exchange": "TWSE",
                "market": "TW",
                "open": 100,
                "high": 110,
                "low": 95,
                "close": 104,
                "volume_shares": 27_100_000,
            },
            collector_close={
                "provisional": True,
                "official": False,
                "collector_source_id": "collector-tw-twse-price-history",
                "exchange_endpoint": "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX",
                "bundle_sha256": "0" * 64,
                "trade_date": day,
            },
        )
        for s in held
    ]
    lines.append(_line(json.dumps(_quote("3105", day=day, market="TPEX")), source_id="tw-official:3105"))
    lines.append(_line(
        json.dumps(_quote("3105", day=day, market="TPEX")),
        source_id="collector:collector-tw-tpex-price-history:3105:abc",
        collector_close={
            "provisional": True,
            "official": False,
            "collector_source_id": "collector-tw-tpex-price-history",
            "exchange_endpoint": "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes",
            "bundle_sha256": "1" * 64,
            "bundle_run_id": f"close-{day}-1440",
            "trade_date": day,
        },
        collector_capture_time=f"{day}T06:49:00Z",
    ))
    text, report = _diagnosed(tmp_path, lines, [*held, "3105"], day=day)
    assert report["summary"]["outcome_counts"] == {"no_official_row": 3, "pass": 1}
    assert report["summary"]["decided_symbol_days"] == 4
    assert report["summary"]["pass_rate"] == "0.25"
    diag = report["official_read_diagnostics"]
    assert diag["measured"] is True
    assert diag["lines"] == {
        "lines_read": 5,
        "official_rows": 1,
        "parse_failed": 3,
        "missing_required_field": 0,
        "no_trade_quote": 0,
        "provisional_non_official": 1,
    }
    assert diag["unattributed_skipped_lines"] == 0
    assert diag["target_missing_rows"]["by_cause"] == {"parse_failed": 3}
    assert diag["target_missing_rows"]["count"] == 3
    assert diag["target_missing_rows"]["examples_truncated"] is False
    assert [e["symbol"] for e in diag["target_missing_rows"]["examples"]] == held
    assert "RAW-TEXT" not in text


def test_report_never_admits_provisional_collector_close_even_with_json_body_or_missing_body(tmp_path):
    cc_meta = {
        "provisional": True,
        "official": False,
        "collector_source_id": "collector-tw-twse-price-history",
        "exchange_endpoint": "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX",
        "bundle_sha256": "1" * 64,
        "trade_date": DAY,
    }
    # Case A: provisional JSON body with complete OHLCV alone on a day -> pending_official, never official truth
    _, report_a = _diagnosed(
        tmp_path / "a",
        [_line(json.dumps(_quote("2330", market="TWSE")), collector_close=cc_meta)],
        ["2330"],
    )
    assert report_a["summary"]["outcome_counts"] == {"pending_official": 1}
    assert report_a["summary"]["decided_symbol_days"] == 0
    assert report_a["official_read_diagnostics"]["lines"]["provisional_non_official"] == 1
    assert report_a["official_read_diagnostics"]["lines"]["official_rows"] == 0
    assert report_a["official_read_diagnostics"]["target_missing_rows"]["by_cause"] == {"provisional_non_official": 1}

    # Case B: provisional JSON body alongside valid TPEx official row -> no_official_row + pass, never provisional truth
    _, report_b = _diagnosed(
        tmp_path / "b",
        [
            _line(json.dumps(_quote("2330", market="TWSE")), collector_close=cc_meta),
            _line(json.dumps(_quote("3105", market="TPEX"))),
        ],
        ["2330", "3105"],
    )
    assert report_b["summary"]["outcome_counts"] == {"no_official_row": 1, "pass": 1}
    assert report_b["official_read_diagnostics"]["target_missing_rows"]["by_cause"] == {"provisional_non_official": 1}

    # Case C: collector record with NO body, falling back to normalized_row carrying trade_date/volume_shares only
    _, report_c = _diagnosed(
        tmp_path / "c",
        [
            _line(
                None,
                normalized_row={"symbol": "2317", "trade_date": DAY, "close": 104, "volume_shares": 1000},
                collector_close=cc_meta,
            )
        ],
        ["2317"],
    )
    assert report_c["summary"]["outcome_counts"] == {"pending_official": 1}
    assert report_c["official_read_diagnostics"]["lines"]["missing_required_field"] == 1
    assert report_c["official_read_diagnostics"]["target_missing_rows"]["by_cause"] == {"missing_required_field": 1}


def test_report_separates_skip_categories_and_counts_reconcile(tmp_path):
    lacking = _quote("1102")
    del lacking["close"]
    nothing = dict.fromkeys(("open", "high", "low", "close", "volume"))
    all_null_with_vol = dict.fromkeys(("open", "high", "low", "close"))
    all_null_with_vol["volume"] = 10_000
    no_trade_zero_vol = dict.fromkeys(("open", "high", "low", "close"))
    no_trade_zero_vol["volume"] = 0

    lines = [
        "{broken",
        "[1]",
        "",
        _line(json.dumps(_quote("1101", open="abc"))),          # parse_failed (bad number)
        _line(json.dumps(_quote("1107", open=True))),           # parse_failed (bool price)
        _line(json.dumps(lacking)),                             # missing_required_field (missing close)
        _line(json.dumps(_quote("1103", volume=None))),         # missing_required_field (valid prices, null vol)
        _line(json.dumps(_quote("1108", **all_null_with_vol))), # missing_required_field (null prices, vol > 0)
        _line(json.dumps(_quote("1104", **nothing))),           # no_trade_quote (all null)
        _line(json.dumps(_quote("1109", **no_trade_zero_vol))), # no_trade_quote (null prices, vol == 0)
        _line(json.dumps({"date": DAY}), normalized_row={"symbol": "1105", "date": DAY}),  # missing_required_field
        _line("RAW-TEXT 2330", normalized_row={"symbol": "2330", "date": DAY}),            # parse_failed alongside valid 2330
        _line(json.dumps(_quote("2330"))),                      # valid official row
    ]
    universe = ["1101", "1102", "1103", "1104", "1105", "1106", "1107", "1108", "1109", "2330"]
    _, report = _diagnosed(tmp_path, lines, universe)
    diag = report["official_read_diagnostics"]
    counts = diag["lines"]
    assert counts == {
        "lines_read": 12,
        "official_rows": 1,
        "parse_failed": 5,
        "missing_required_field": 4,
        "no_trade_quote": 2,
        "provisional_non_official": 0,
    }
    assert counts["lines_read"] == sum(v for k, v in counts.items() if k != "lines_read")
    assert diag["unattributed_skipped_lines"] == 2
    missing = diag["target_missing_rows"]
    assert missing["by_cause"] == {
        "missing_required_field": 4,
        "no_source_line": 1,
        "no_trade_quote": 2,
        "parse_failed": 2,
    }
    assert missing["count"] == sum(missing["by_cause"].values()) == 9
    assert missing["examples_truncated"] is False
    # 2330 had a valid official row so it passed and does not appear in target_missing_rows
    assert report["summary"]["outcome_counts"] == {"no_official_row": 9, "pass": 1}
    assert report["summary"]["pass_rate"] == "0.1"


def test_report_diagnostics_on_empty_sample_absent_date_and_bounded_examples(tmp_path):
    _, empty = _diagnosed(tmp_path / "e", [], [])
    diag = empty["official_read_diagnostics"]
    assert set(diag["lines"].values()) == {0}
    assert diag["target_missing_rows"]["count"] == 0
    assert empty["summary"]["pass_rate"] is None

    _, absent = _diagnosed(tmp_path / "a", ["{broken"], ["2330"])
    diag_absent = absent["official_read_diagnostics"]
    assert diag_absent["target_missing_rows"]["by_cause"] == {"official_date_absent": 1}
    assert absent["summary"]["outcome_counts"] == {"pending_official": 1}

    many_syms = [f"{1000 + i}" for i in range(105)]
    _, bounded = _diagnosed(tmp_path / "b", ["{broken"], many_syms)
    missing_b = bounded["official_read_diagnostics"]["target_missing_rows"]
    assert missing_b["count"] == 105
    assert len(missing_b["examples"]) == 100
    assert missing_b["examples_truncated"] is True

    # diagnose_since excludes earlier-date target skip attribution while still counting line_counts
    off_root = tmp_path / "since"
    (off_root / "normalized" / "tw_price_daily" / "2026-11-09").mkdir(parents=True)
    (off_root / "normalized" / "tw_price_daily" / "2026-11-09" / "a.jsonl").write_text(
        _line("BAD-DAY-1", normalized_row={"symbol": "2330", "date": "2026-11-09"}) + "\n",
        encoding="utf-8",
    )
    (off_root / "normalized" / "tw_price_daily" / DAY).mkdir(parents=True)
    (off_root / "normalized" / "tw_price_daily" / DAY / "a.jsonl").write_text(
        _line("BAD-DAY-2", normalized_row={"symbol": "2330", "date": DAY}) + "\n",
        encoding="utf-8",
    )
    off = OfficialDaily.from_snapshot(off_root, diagnose_symbols=["2330"], diagnose_since=DAY)
    assert off.line_counts["parse_failed"] == 2
    assert off.skip_cause("2330", "2026-11-09") is None
    assert off.skip_cause("2330", DAY) == "parse_failed"


def test_diagnostics_are_unmeasured_without_run_files(tmp_path, monkeypatch):
    import importlib.util

    off = OfficialDaily([], [])
    assert off.line_counts is None
    assert off.skip_cause("2330", DAY) is None

    spec = importlib.util.spec_from_file_location("rep_diag", ROOT / "scripts/report_intraday_reconciliation.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    diag_direct = mod._official_diagnostics(OfficialDaily([], [DAY]), ["2330"], [DAY])
    assert diag_direct == {
        "measured": False,
        "lines": None,
        "unattributed_skipped_lines": None,
        "target_missing_rows": {
            "count": 1,
            "by_cause": {"not_measured": 1},
            "examples": [{"symbol": "2330", "session_date": DAY, "cause": "not_measured"}],
            "examples_truncated": False,
        },
    }

    days = _hosted_official(tmp_path / "off", days=1, codes=("2330",))
    store = _store(tmp_path / "store")
    store.put_symbol_day("2317", days[0], _bars("2317", day=days[0], fetched=f"{days[0]}T08:00:00Z"))
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    rep = mod.build_report(tmp_path / "store", tmp_path / "off", None, None)
    diag = rep["official_read_diagnostics"]
    assert diag["measured"] is False
    assert diag["lines"] is None
    assert diag["unattributed_skipped_lines"] is None
    assert diag["target_missing_rows"]["by_cause"] == {"not_measured": 1}


def test_existing_valid_official_rows_ohlcv_ref_and_pass_rate_unchanged(tmp_path):
    valid_line = _line(json.dumps(_quote("2330", market="TWSE")), source_id="tw-official:tw_price_daily:TWSE:2330")
    clean_root = tmp_path / "clean"
    mixed_root = tmp_path / "mixed"
    for root in (clean_root, mixed_root):
        (root / "normalized" / "tw_price_daily" / DAY).mkdir(parents=True)
    (clean_root / "normalized" / "tw_price_daily" / DAY / "a.jsonl").write_text(valid_line + "\n", encoding="utf-8")
    (mixed_root / "normalized" / "tw_price_daily" / DAY / "a.jsonl").write_text(
        valid_line + "\n" + "{broken\n" + _line("TEXT", normalized_row={"symbol": "2317", "date": DAY}) + "\n",
        encoding="utf-8",
    )

    clean_off = OfficialDaily.from_snapshot(clean_root)
    mixed_off = OfficialDaily.from_snapshot(mixed_root, diagnose_symbols=["2330", "2317"])
    c_row = clean_off.rows_for("2330", DAY)[0]
    m_row = mixed_off.rows_for("2330", DAY)[0]
    assert m_row.ohlcv() == c_row.ohlcv()
    assert m_row.market == c_row.market == "TWSE"
    assert m_row.available_at == c_row.available_at
    assert m_row.ref == c_row.ref

    store = _store(tmp_path / "store")
    store.put_symbol_day("2330", DAY, _bars("2330"))
    c_res = reconcile_symbol_day(store, clean_off, "2330", DAY, CFG, clock=lambda: NOW, write=False)
    m_res = reconcile_symbol_day(store, mixed_off, "2330", DAY, CFG, clock=lambda: NOW, write=False)
    assert m_res.outcome == c_res.outcome == "pass"
    assert m_res.official == c_res.official
    assert m_res.source_refs == c_res.source_refs
    assert pass_rate_summary([m_res], CFG) == pass_rate_summary([c_res], CFG)


def test_blank_symbol_preserves_date_presence_quarantine_and_missing_field_count(tmp_path):
    day = "2026-12-15"
    # 1. Exact CLI reproduction: accepted 2330 minutes + single non-provisional blank-symbol body
    for name, body in (
        ("dict_empty", {"symbol": "", "date": day}),
        ("json_empty", json.dumps({"symbol": "", "date": day})),
        ("spaces", {"symbol": "   ", "date": day}),
        ("none_sym", {"symbol": None, "date": day}),
    ):
        _, rep = _diagnosed(tmp_path / name, [_line(body)], ["2330"], day=day)
        assert rep["summary"]["outcome_counts"] == {"no_official_row": 1}
        assert rep["summary"]["decided_symbol_days"] == 1
        assert rep["summary"]["pass_rate"] == "0"
        diag = rep["official_read_diagnostics"]
        assert diag["lines"] == {
            "lines_read": 1,
            "official_rows": 0,
            "parse_failed": 0,
            "missing_required_field": 1,
            "no_trade_quote": 0,
            "provisional_non_official": 0,
        }
        assert diag["unattributed_skipped_lines"] == 1
        assert diag["target_missing_rows"]["by_cause"] == {"no_source_line": 1}

    # Write-mode reconcile_day still enters the quarantine branch when only blank-symbol row exists
    off_w = tmp_path / "write_q" / "off"
    (off_w / "normalized" / "tw_price_daily" / day).mkdir(parents=True)
    (off_w / "normalized" / "tw_price_daily" / day / "a.jsonl").write_text(
        _line({"symbol": "", "date": day}) + "\n", encoding="utf-8"
    )
    store_w = _store(tmp_path / "write_q" / "store")
    store_w.put_symbol_day("2330", day, _bars("2330", day=day, fetched=f"{day}T08:00:00Z"))
    official_w = OfficialDaily.from_snapshot(off_w, diagnose_symbols=["2330"], diagnose_since=day)
    assert day in official_w.dates_present
    assert official_w.rows_for("", day) == []
    res_w = reconcile_day(
        store_w,
        official_w,
        day,
        CFG,
        clock=lambda: datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc),
        write=True,
    )
    assert len(res_w) == 1 and res_w[0].outcome == "no_official_row"
    assert store_w.symbol_day_status("2330", day) == "quarantined"

    # 2. Blank symbol with complete OHLCV: preserves date presence, counts missing_required_field, never admits row
    _, rep_full = _diagnosed(
        tmp_path / "full_ohlcv_blank_sym",
        [_line(_quote("", day=day))],
        ["2330"],
        day=day,
    )
    assert rep_full["summary"]["outcome_counts"] == {"no_official_row": 1}
    assert rep_full["summary"]["decided_symbol_days"] == 1
    assert rep_full["summary"]["pass_rate"] == "0"
    assert rep_full["official_read_diagnostics"]["lines"]["official_rows"] == 0
    assert rep_full["official_read_diagnostics"]["lines"]["missing_required_field"] == 1

    # 3. Blank symbol in body with fallback symbol in normalized_row: attributes missing_required_field to 2330
    _, rep_fb = _diagnosed(
        tmp_path / "fallback_norm",
        [_line({"symbol": "", "date": day}, normalized_row={"symbol": "2330", "trade_date": day})],
        ["2330"],
        day=day,
    )
    assert rep_fb["summary"]["outcome_counts"] == {"no_official_row": 1}
    assert rep_fb["summary"]["decided_symbol_days"] == 1
    assert rep_fb["summary"]["pass_rate"] == "0"
    assert rep_fb["official_read_diagnostics"]["unattributed_skipped_lines"] == 0
    assert rep_fb["official_read_diagnostics"]["target_missing_rows"]["by_cause"] == {"missing_required_field": 1}

    # 4. Provisional collector_close with blank symbol: must NOT populate dates_present
    _, rep_prov = _diagnosed(
        tmp_path / "provisional_blank_sym",
        [
            _line(
                {"symbol": "", "date": day},
                collector_close={"provisional": True, "official": False, "trade_date": day},
            )
        ],
        ["2330"],
        day=day,
    )
    assert rep_prov["summary"]["outcome_counts"] == {"pending_official": 1}
    assert rep_prov["summary"]["decided_symbol_days"] == 0
    assert rep_prov["summary"]["pass_rate"] is None
    assert rep_prov["official_read_diagnostics"]["lines"]["provisional_non_official"] == 1
    assert rep_prov["official_read_diagnostics"]["unattributed_skipped_lines"] == 1


@pytest.mark.parametrize("reader", ["run_files", "daily_bars"])
def test_session_matches_full_reconciliation_with_conflicts_and_components(tmp_path, reader):
    root = _write_snapshot(tmp_path / "off")
    prior = "2026-11-09"
    comp = root / "normalized/tw_price_daily_volume_components" / DAY / "c.jsonl"
    with comp.open("a") as handle:
        for sym, day in [("2330", prior), ("9999", DAY)]:
            print(json.dumps(dict(symbol=sym, date=day, category="block", volume=1, unit="shares")), file=handle)

    extras = [_quote("6488.TWO"), _quote("6488.TPEX", close=105), _quote("9999.TW"),
              _quote("2317", day=prior)]
    if reader == "run_files":
        lines = [_line(q) for q in extras]
        lines.append(_line(_quote("2317"), collector_close={"provisional": True}))
        (root / "normalized/tw_price_daily/extra.jsonl").write_text("\r\n".join(lines))
    else:
        pytest.importorskip("pyarrow")
        from services.source_ingestion.daily_bars_store import DailyBarsStore

        store = DailyBarsStore(root)
        quotes = [*extras, _quote("2330.TWSE", volume=REGULAR + sum(CATS.values()))]
        for day in (prior, DAY):
            store.write_day(day, [
                dict(q, market="TW", trade_date=day, available_time=None, source_id="s", lineage_ref="run",
                     content_hash=f"{day}-{q['symbol']}", adjusted=False) for q in quotes if q["date"] == day
            ], ingest_run_id="run")

    symbols = ["2330", "6488", "2317"]
    full = OfficialDaily.from_snapshot(root, reader=reader)
    scoped = OfficialDaily.from_snapshot(root, reader=reader, session_date=DAY, symbols=symbols)
    assert full.dates_present == {prior, DAY} and scoped.dates_present == {DAY}
    assert set(scoped._components) == {("2330", DAY)}
    assert scoped.line_counts == full.line_counts
    assert len(scoped.rows_for("6488", DAY)) == 2
    assert not scoped.rows_for("2317", prior) and not scoped.rows_for("9999", DAY)
    minutes = _store(tmp_path / "minutes")
    for sym in symbols:
        minutes.put_symbol_day(sym, DAY, _bars(sym))
    expected = reconcile_day(minutes, full, DAY, CFG, symbols=symbols, clock=lambda: NOW, write=False)
    results = reconcile_day(minutes, scoped, DAY, CFG, symbols=symbols, clock=lambda: NOW)
    assert results == expected
    by_symbol = {r.symbol: r for r in results}
    assert by_symbol["2330"].outcome == "pass"
    assert by_symbol["2330"].source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
    assert by_symbol["6488"].outcome == "official_row_conflict"
    assert by_symbol["2317"].outcome == "no_official_row"
    for sym in ("6488", "2317"):
        assert minutes.quarantine_path(sym, DAY).exists()
        assert _run(minutes, scoped, sym, write=False).outcome == "already_quarantined"
    # Even a single unreadable component must still invalidate an otherwise valid basis.
    (comp.parent / "bad.jsonl").write_text("{broken\n")
    invalid = OfficialDaily.from_snapshot(root, reader=reader, session_date=DAY, symbols=["2330"])
    assert _run(minutes, invalid, write=False).outcome == "fail"


@pytest.mark.parametrize("reader", ["run_files", "daily_bars"])
def test_session_distinguishes_absent_day_from_absent_symbol(tmp_path, reader):
    if reader == "run_files":
        path = tmp_path / "daily.jsonl"
        path.write_text(_line(_quote("2330"), collector_close={"official": False}) + "\n")
    else:
        _hosted_official(tmp_path, days=1, codes=["9999"])

    def load():
        return OfficialDaily.from_snapshot(tmp_path, reader=reader, session_date=DAY, symbols=["2330"])

    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars())
    assert _run(store, load(), write=False).outcome == "pending_official"
    if reader == "run_files":
        # A non-provisional blank symbol establishes the partition, never a bar.
        with path.open("a") as handle:
            print(_line(_quote(" ")), file=handle)
    else:
        _hosted_official(tmp_path, days=9, codes=["9999"])
    assert _run(store, load(), write=False).outcome == "no_official_row"


def test_session_rejects_daily_bar_generation_change(tmp_path, monkeypatch):
    from services.source_ingestion.daily_bars_reader import DailyBarsReader
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    day = _hosted_official(tmp_path, days=1)[0]
    read = DailyBarsReader.read_range

    def replace_after_read(self, *args, **kwargs):
        result = read(self, *args, **kwargs)
        store = DailyBarsStore(tmp_path)
        rows = store._read_day_rows(store.read_manifest(day))
        store.write_day(day, [dict(r, close=r["close"] + 1, content_hash="changed") for r in rows.values()],
                        ingest_run_id="bump")
        return result

    monkeypatch.setattr(DailyBarsReader, "read_range", replace_after_read)
    with pytest.raises(ReconcileError, match="changed during reconciliation"):
        OfficialDaily.from_snapshot(tmp_path, reader="daily_bars", session_date=day, symbols=["2330"])


def test_session_batches_venue_forms_at_full_universe_size(tmp_path):
    day = _hosted_official(tmp_path, days=1, codes=["1000", "1199"])[0]
    symbols = [str(code) for code in range(1000, 1200)]
    scoped = OfficialDaily.from_snapshot(tmp_path, reader="daily_bars", session_date=day, symbols=symbols)
    assert set(scoped._rows) == {("1000", day), ("1199", day)}
