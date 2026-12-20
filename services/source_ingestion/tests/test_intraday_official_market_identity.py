"""Regression tests for official market identity conflict detection during reconciliation.

Covers cross-market identical-OHLCV conflicts across ``run_files``, ``daily_bars``,
read-only report (``scripts.report_intraday_reconciliation.build_report``), and
``readmit_after_refetch``, as well as legal same-market duplicates, aliases,
price/volume conflicts, missing/coarse market no-guess behavior, and availability limits.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import report_intraday_reconciliation as report
from services.source_ingestion.intraday_reconcile import (
    MAX_OFFICIAL_ROW_REFS,
    OfficialDaily,
    OfficialRow,
    VolumeComponent,
    read_reconciled_rows,
    read_record,
    readmit_after_refetch,
    reconcile_day,
    reconcile_symbol_day,
    record_path,
    volume_basis,
)
from services.source_ingestion.tests.test_intraday_reconcile import (
    AVAIL,
    CATS,
    CFG,
    DAY,
    NOW,
    REGULAR,
    _bars,
    _line,
    _official,
    _quote,
    _run,
    _store,
)


def _snapshot(root: Path) -> dict[Path, tuple[int, bytes]]:
    return {
        p: (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).digest())
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _write_run_files(
    root: Path,
    lines: list[str],
    *,
    day: str = DAY,
    components: list[dict[str, object]] | None = None,
) -> Path:
    daily_dir = root / "normalized" / "tw_price_daily" / day
    daily_dir.mkdir(parents=True, exist_ok=True)
    (daily_dir / "a.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if components is not None:
        comp_dir = root / "normalized" / "tw_price_daily_volume_components" / day
        comp_dir.mkdir(parents=True, exist_ok=True)
        (comp_dir / "c.jsonl").write_text(
            "".join(json.dumps(c) + "\n" for c in components),
            encoding="utf-8",
        )
    return root


def _write_daily_bars(
    root: Path,
    quotes: list[dict[str, object]],
    *,
    day: str = DAY,
    components: list[dict[str, object]] | None = None,
) -> Path:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    store = DailyBarsStore(root)
    rows = [
        {
            **q,
            "market": "TW",
            "trade_date": day,
            "available_time": None,
            "source_id": "s",
            "lineage_ref": "run",
            "content_hash": hashlib.sha256(
                json.dumps(q, sort_keys=True).encode("utf-8")
            ).hexdigest(),
            "adjusted": False,
        }
        for q in quotes
    ]
    store.write_day(day, rows, ingest_run_id="run")
    if components is not None:
        comp_dir = root / "normalized" / "tw_price_daily_volume_components" / day
        comp_dir.mkdir(parents=True, exist_ok=True)
        (comp_dir / "c.jsonl").write_text(
            "".join(json.dumps(c) + "\n" for c in components),
            encoding="utf-8",
        )
    return root


def _write_daily_bars_records(
    root: Path,
    quotes: list[dict[str, object]],
    *,
    day: str = DAY,
    components: list[dict[str, object]] | None = None,
) -> tuple[Path, dict[str, object]]:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    store = DailyBarsStore(root)
    records = [
        SimpleNamespace(
            source_id=f"s-{idx}",
            metadata={
                "normalized_row": {
                    **q,
                    "symbol_canonical": q["symbol"],
                    "market": q.get("market", "TW"),
                    "trade_date": day,
                }
            },
        )
        for idx, q in enumerate(quotes)
    ]
    write_result = store.write_records(records, ingest_run_id="run")
    if components is not None:
        comp_dir = root / "normalized" / "tw_price_daily_volume_components" / day
        comp_dir.mkdir(parents=True, exist_ok=True)
        (comp_dir / "c.jsonl").write_text(
            "".join(json.dumps(c) + "\n" for c in components),
            encoding="utf-8",
        )
    return root, write_result


def _twse_components(symbol: str = "2330", *, day: str = DAY, market: str = "TWSE") -> list[dict[str, object]]:
    return [
        {
            "symbol": symbol,
            "date": day,
            "market": market,
            "category": cat,
            "volume": val,
            "unit": "shares",
            "available_time": AVAIL,
        }
        for cat, val in CATS.items()
    ]


@pytest.mark.parametrize("pair", [("2330.TWSE", "2330.TPEX"), ("2330.TPEX", "2330.TWSE")])
def test_run_files_cross_market_same_ohlcv_quarantines_in_both_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pair: tuple[str, str]
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    off_root = _write_run_files(
        tmp_path / "off",
        [_line(_quote(sym)) for sym in pair],
    )
    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())

    # 1. Read-only report (write=False) refuses pass and leaves store/official untouched.
    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["summary"]["pass_rate"] == "0"
    assert len(rep["non_pass"]) == 1
    non_pass = rep["non_pass"][0]
    assert non_pass["outcome"] == "official_row_conflict"
    assert non_pass["reason"] == "conflicting_official_markets"
    assert non_pass["official"]["markets"] == ["TPEX", "TWSE"]
    assert len(non_pass["source_refs"]["official"]) == 2

    # 2. Initial reconciliation quarantines and exposes 0 readable bars.
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    res = _run(store, official)
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_markets"
    assert res.official["markets"] == ["TPEX", "TWSE"]
    assert len(res.source_refs["official"]) == 2
    assert {ref["line"] for ref in res.source_refs["official"]} == {1, 2}
    assert len({ref["line_sha256"] for ref in res.source_refs["official"]}) == 2
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert store.read_rows("2330", DAY) == []
    assert read_reconciled_rows(store, "2330", DAY) == []
    qrec = json.loads(store.quarantine_path("2330", DAY).read_text(encoding="utf-8"))
    assert len(qrec["detail"]["source_refs"]["official"]) == 2

    # 3. readmit_after_refetch shares the exact same official market conflict rule.
    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    readmit = readmit_after_refetch(store, official, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert readmit.outcome == "official_row_conflict"
    assert readmit.reason == "conflicting_official_markets"
    assert readmit.official["markets"] == ["TPEX", "TWSE"]
    assert len(readmit.source_refs["official"]) == 2
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(store, "2330", DAY) == []


def test_previously_passed_day_is_quarantined_when_conflicting_market_appears(tmp_path: Path) -> None:
    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars())
    clean_root = _write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE"))])
    assert _run(store, OfficialDaily.from_snapshot(clean_root, reader="run_files")).outcome == "pass"
    assert len(read_reconciled_rows(store, "2330", DAY)) == 271

    conflict_root = _write_run_files(
        tmp_path / "conflict",
        [_line(_quote("2330.TWSE")), _line(_quote("2330.TPEX"))],
    )
    res = _run(store, OfficialDaily.from_snapshot(conflict_root, reader="run_files"))
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_markets"
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(store, "2330", DAY) == []


@pytest.mark.parametrize(
    "pair",
    [
        ("2330.TWSE", "2330.TPEX"),
        ("2330.TPEX", "2330.TWSE"),
        ("2330.TWSE", "2330.TWO"),
    ],
)
def test_daily_bars_cross_market_same_ohlcv_quarantines_across_all_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pair: tuple[str, str]
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    off_root = _write_daily_bars(tmp_path / "off", [_quote(sym) for sym in pair])
    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())

    # Report path (write=False)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["non_pass"][0]["reason"] == "conflicting_official_markets"

    # Full snapshot and scoped post-close session snapshot both see the conflict
    full = OfficialDaily.from_snapshot(off_root, reader="daily_bars")
    scoped = OfficialDaily.from_snapshot(off_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    assert len(full.rows_for("2330", DAY)) == 2
    assert len(scoped.rows_for("2330", DAY)) == 2

    res = _run(store, scoped)
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_markets"
    assert res.official["markets"] == ["TPEX", "TWSE"]
    refs = res.source_refs["official"]
    assert len(refs) == 2
    assert all(r["reader"] == "daily_bars" and r["content_digest"] for r in refs)
    assert len({r["line_sha256"] for r in refs}) == 2
    assert read_reconciled_rows(store, "2330", DAY) == []

    later = NOW + timedelta(hours=1)
    readmit = readmit_after_refetch(
        store, full, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: later
    )
    assert readmit.outcome == "official_row_conflict"
    assert readmit.reason == "conflicting_official_markets"
    assert read_reconciled_rows(store, "2330", DAY) == []


@pytest.mark.parametrize(
    "lines",
    [
        [_line(_quote("2330", market="TWSE")), _line(_quote("2330", market="TPEX"))],
        [_line(_quote("2330", market="TPEX")), _line(_quote("2330", market="TWSE"))],
        [
            _line(
                _quote("2330", market="TW", venue="TWSE", symbol_canonical="2330.TWSE"),
                symbol_canonical="2330.TWSE",
                venue="TWSE",
            ),
            _line(
                _quote("2330", market="TW", venue="TPEx", symbol_canonical="2330.TPEX"),
                symbol_canonical="2330.TPEX",
                venue="TPEx",
            ),
        ],
        [_line(_quote("2330.TWSE", market="TPEX"))],
        [_line(_quote("2330", market="TWSE", venue="TPEX"))],
    ],
)
def test_other_cross_market_conflict_shapes_are_rejected(tmp_path: Path, lines: list[str]) -> None:
    off_root = _write_run_files(tmp_path / "off", lines)
    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars())
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    res = _run(store, official)
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_markets"
    assert res.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(store, "2330", DAY) == []


def test_direct_official_row_self_contradiction_and_target_venue_mismatch(tmp_path: Path) -> None:
    store1 = _store(tmp_path / "s1")
    store1.put_symbol_day("2330", DAY, _bars())
    bad_row = OfficialRow(
        "2330.TWSE",
        DAY,
        *( _official().ohlcv() ),
        NOW - timedelta(hours=1),
        {"path": "p.jsonl", "line": 1, "line_sha256": "sha-1"},
        market="TPEX",
    )
    res1 = _run(store1, OfficialDaily([bad_row], [DAY]))
    assert res1.outcome == "official_row_conflict"
    assert res1.reason == "conflicting_official_markets"
    assert res1.official["markets"] == ["TPEX", "TWSE"]

    # Requesting venue-qualified target symbol 2330.TWSE against official 2330.TPEX rejects.
    store2 = _store(tmp_path / "s2")
    store2.put_symbol_day("2330.TWSE", DAY, _bars("2330.TWSE"))
    tpex_row = _official("2330.TPEX")
    res2 = _run(store2, OfficialDaily([tpex_row], [DAY]), symbol="2330.TWSE")
    assert res2.outcome == "official_row_conflict"
    assert res2.reason == "conflicting_official_markets"
    assert res2.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(store2, "2330.TWSE", DAY) == []


def test_combined_ohlcv_and_market_conflict_quarantines(tmp_path: Path) -> None:
    off_root = _write_run_files(
        tmp_path / "off",
        [_line(_quote("2330.TWSE", close=104)), _line(_quote("2330.TPEX", close=105))],
    )
    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars())
    res = _run(store, OfficialDaily.from_snapshot(off_root, reader="run_files"))
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_rows_and_markets"
    assert res.official["markets"] == ["TPEX", "TWSE"]
    assert len(res.official["rows"]) == 2
    assert read_reconciled_rows(store, "2330", DAY) == []


@pytest.mark.parametrize("reader", ["run_files", "daily_bars"])
@pytest.mark.parametrize(
    "pair,expected_sym,expected_market",
    [
        (["2330.TWSE", "2330.TWSE"], "2330", "TWSE"),
        (["2330.TWSE", "2330"], "2330", "TWSE"),
        (["2330", "2330.TWSE"], "2330", "TWSE"),
        (["6488.TWO", "6488.TPEX"], "6488", "TPEX"),
        (["6488.TPEX", "6488.TWO"], "6488", "TPEX"),
    ],
)
def test_legal_same_market_duplicates_and_aliases_pass_order_independently(
    tmp_path: Path,
    reader: str,
    pair: list[str],
    expected_sym: str,
    expected_market: str,
) -> None:
    if reader == "daily_bars" and pair[0] == pair[1]:
        # DailyBarsStore deduplicates identical symbol keys on write_day; duplicate rows are a run_files pattern.
        quotes = [_quote(pair[0])]
    else:
        quotes = [_quote(sym) for sym in pair]
    if reader == "run_files":
        off_root = _write_run_files(tmp_path / "off", [_line(q) for q in quotes])
    else:
        off_root = _write_daily_bars(tmp_path / "off", quotes)

    store = _store(tmp_path / "minutes")
    store.put_symbol_day(expected_sym, DAY, _bars(expected_sym))
    official = OfficialDaily.from_snapshot(off_root, reader=reader)
    res = _run(store, official, symbol=expected_sym)
    assert res.outcome == "pass"
    assert len(read_reconciled_rows(store, expected_sym, DAY)) == 271
    # Verify resolved market stays exact (never overwritten or confused)
    assert official.rows_for(expected_sym, DAY)[0].market in (expected_market, None)


@pytest.mark.parametrize("reader", ["run_files", "daily_bars"])
@pytest.mark.parametrize("pair", [["2330.TWSE", "2330"], ["2330", "2330.TWSE"]])
def test_bare_plus_venue_alias_binds_volume_components_in_both_orders(
    tmp_path: Path, reader: str, pair: list[str]
) -> None:
    quotes = [_quote(sym, volume=REGULAR + sum(CATS.values())) for sym in pair]
    comps = _twse_components("2330")
    if reader == "run_files":
        off_root = _write_run_files(tmp_path / "off", [_line(q) for q in quotes], components=comps)
    else:
        off_root = _write_daily_bars(tmp_path / "off", quotes, components=comps)
    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars("2330"))
    official = OfficialDaily.from_snapshot(off_root, reader=reader)
    res = _run(store, official)
    assert res.outcome == "pass"
    assert res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
    assert len(read_reconciled_rows(store, "2330", DAY)) == 271


@pytest.mark.parametrize(
    "reader,quotes",
    [
        ("run_files", [_quote("6488.TWO"), _quote("6488.TPEX", close=105)]),
        ("daily_bars", [_quote("6488.TWO"), _quote("6488.TPEX", close=105)]),
        ("run_files", [_quote("2330.TWSE"), _quote("2330.TWSE", volume=REGULAR + 500_000)]),
        ("daily_bars", [_quote("6488.TWO"), _quote("6488.TPEX", volume=REGULAR + 500_000)]),
    ],
)
def test_price_or_volume_conflicts_still_quarantine(
    tmp_path: Path, reader: str, quotes: list[dict[str, object]]
) -> None:
    sym = quotes[0]["symbol"].split(".")[0]
    if reader == "run_files":
        off_root = _write_run_files(tmp_path / "off", [_line(q) for q in quotes])
    else:
        off_root = _write_daily_bars(tmp_path / "off", quotes)
    store = _store(tmp_path / "minutes")
    store.put_symbol_day(sym, DAY, _bars(sym))
    res = _run(store, OfficialDaily.from_snapshot(off_root, reader=reader), symbol=sym)
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_rows"
    assert store.symbol_day_status(sym, DAY) == "quarantined"


@pytest.mark.parametrize(
    "quotes",
    [
        [_quote("2330", volume=REGULAR + sum(CATS.values()))],
        [_quote("2330.TW", volume=REGULAR + sum(CATS.values()))],
        [_quote("2330", market="TW", volume=REGULAR + sum(CATS.values()))],
        [_quote("2330", volume=REGULAR + sum(CATS.values())), _quote("2330.TW", volume=REGULAR + sum(CATS.values()))],
    ],
)
def test_missing_or_coarse_market_is_never_guessed_and_fails_closed_for_components(
    tmp_path: Path, quotes: list[dict[str, object]]
) -> None:
    off_no_comp = _write_run_files(tmp_path / "no_comp", [_line(q) for q in quotes])
    off_view = OfficialDaily.from_snapshot(off_no_comp, reader="run_files")
    assert all(r.market is None for r in off_view.rows_for("2330", DAY))

    off_with_comp = _write_run_files(
        tmp_path / "with_comp",
        [_line(q) for q in quotes],
        components=_twse_components("2330"),
    )
    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars())
    res = _run(store, OfficialDaily.from_snapshot(off_with_comp, reader="run_files"))
    assert res.outcome == "fail"
    assert any(
        v.get("reason") == "volume_basis_unavailable"
        and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
        for v in res.violations
    )
    assert read_reconciled_rows(store, "2330", DAY) == []


@pytest.mark.parametrize(
    "times",
    [
        (f"{DAY}T06:30:00Z", f"{DAY}T10:00:00Z"),
        (f"{DAY}T10:00:00Z", f"{DAY}T06:30:00Z"),
        (f"{DAY}T06:30:00Z", None),
        (None, f"{DAY}T06:30:00Z"),
    ],
)
def test_duplicate_rows_enforce_strictest_availability_in_both_orders(
    tmp_path: Path, times: tuple[str | None, str | None]
) -> None:
    q1 = _quote("2330.TWSE", available_time=times[0])
    q2 = _quote("2330", available_time=times[1])
    off_root = _write_run_files(tmp_path / "off", [_line(q1), _line(q2)])
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")

    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars())
    res_early = _run(store, official)
    assert res_early.outcome == "pending_official"
    assert res_early.reason == "official_row_not_yet_available"
    assert read_reconciled_rows(store, "2330", DAY) == []

    # Check readmit_after_refetch also enforces the same availability gate on duplicate rows
    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(q_store, OfficialDaily([_official()], [DAY])).outcome == "fail"
    readmit_early = readmit_after_refetch(
        q_store,
        official,
        "2330",
        DAY,
        _bars(fetched=f"{DAY}T09:30:00Z"),
        CFG,
        clock=lambda: NOW + timedelta(minutes=45),
    )
    assert readmit_early.outcome == "pending_official"
    assert readmit_early.reason == "official_row_not_yet_available"
    assert read_reconciled_rows(q_store, "2330", DAY) == []

    if None not in times:
        later = NOW + timedelta(hours=2)
        res_late = reconcile_symbol_day(store, official, "2330", DAY, CFG, clock=lambda: later)
        assert res_late.outcome == "pass"
        assert res_late.official_available_at == f"{DAY}T10:00:00Z"
        assert res_late.reconciled_at >= res_late.official_available_at


def test_daily_bars_publish_time_limit_and_refetch_timestamp_gate(tmp_path: Path) -> None:
    # Daily bars default publish time is 14:30 Taipei (06:30Z).
    off_root = _write_daily_bars(tmp_path / "off", [_quote("2330.TWSE")])
    official = OfficialDaily.from_snapshot(off_root, reader="daily_bars")
    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars())

    before_publish = NOW.replace(hour=6, minute=0)
    pending = reconcile_symbol_day(store, official, "2330", DAY, CFG, clock=lambda: before_publish)
    assert pending.outcome == "pending_official"
    assert pending.reason == "official_row_not_yet_available"
    assert read_reconciled_rows(store, "2330", DAY) == []

    # Quarantine first, then test refetch timestamp guard still holds before clean readmission.
    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(q_store, official).outcome == "fail"

    later = NOW + timedelta(hours=1)
    stale = readmit_after_refetch(
        q_store, official, "2330", DAY, _bars(fetched=f"{DAY}T08:00:00Z"), CFG, clock=lambda: later
    )
    assert stale.outcome == "fail" and stale.reason == "refetch_not_after_quarantine"

    ok = readmit_after_refetch(
        q_store, official, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: later
    )
    assert ok.outcome == "pass"
    assert len(read_reconciled_rows(q_store, "2330", DAY)) == 271


@pytest.mark.parametrize("mode,expected_line", [("prepend", 2), ("append", 1)])
def test_passed_day_refreshes_when_later_alias_is_prepended_or_appended(
    tmp_path: Path, mode: str, expected_line: int
) -> None:
    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars())
    off_root = _write_run_files(
        tmp_path / "off",
        [_line(_quote("2330.TWSE", available_time=f"{DAY}T06:30:00Z"))],
    )
    res1 = _run(store, OfficialDaily.from_snapshot(off_root, reader="run_files"))
    assert res1.outcome == "pass" and not res1.unchanged
    assert res1.reconciled_at == f"{DAY}T09:00:00Z"
    assert res1.bar_availability_ts == f"{DAY}T09:00:00Z"
    assert res1.official_available_at == f"{DAY}T06:30:00Z"
    rec1 = read_record(store, "2330", DAY)
    assert rec1 is not None
    assert rec1["source_refs"]["official"]["line"] == 1
    assert "official_rows" not in rec1["source_refs"]

    twse_line = _line(_quote("2330.TWSE", available_time=f"{DAY}T06:30:00Z"))
    bare_late_line = _line(_quote("2330", available_time=f"{DAY}T10:00:00Z"))
    lines = [bare_late_line, twse_line] if mode == "prepend" else [twse_line, bare_late_line]
    _write_run_files(tmp_path / "off", lines)
    off2 = OfficialDaily.from_snapshot(off_root, reader="run_files")
    t11 = NOW + timedelta(hours=2)

    ro = reconcile_symbol_day(store, off2, "2330", DAY, CFG, clock=lambda: t11, write=False)
    assert ro.outcome == "pass" and not ro.unchanged
    assert ro.official_available_at == f"{DAY}T10:00:00Z"
    assert ro.reconciled_at == f"{DAY}T11:00:00Z"
    assert ro.bar_availability_ts == f"{DAY}T11:00:00Z"
    assert ro.source_refs["official"]["line"] == expected_line
    assert len(ro.source_refs["official_rows"]) == 2
    assert read_record(store, "2330", DAY)["reconciled_at"] == f"{DAY}T09:00:00Z"

    res2 = reconcile_symbol_day(store, off2, "2330", DAY, CFG, clock=lambda: t11)
    assert res2.outcome == "pass" and not res2.unchanged
    assert res2.official_available_at == f"{DAY}T10:00:00Z"
    assert res2.reconciled_at == f"{DAY}T11:00:00Z"
    assert res2.bar_availability_ts == f"{DAY}T11:00:00Z"
    rec2 = read_record(store, "2330", DAY)
    assert rec2 is not None
    assert rec2["official_available_at"] == f"{DAY}T10:00:00Z"
    assert rec2["reconciled_at"] == f"{DAY}T11:00:00Z"
    assert rec2["bar_availability_ts"] == f"{DAY}T11:00:00Z"
    assert rec2["source_refs"]["official"] == res2.source_refs["official"]
    assert rec2["source_refs"]["official"]["line"] == expected_line
    assert rec2["official_row_hash"] == rec2["source_refs"]["official"]["line_sha256"]
    assert rec2["source_refs"]["official_rows"] == res2.source_refs["official_rows"]
    assert [r["line"] for r in rec2["source_refs"]["official_rows"]] == [1, 2]
    assert len({r["line_sha256"] for r in rec2["source_refs"]["official_rows"]}) == 2
    rows2 = read_reconciled_rows(store, "2330", DAY)
    assert len(rows2) == 271
    assert all(r["reconciled_at"] == f"{DAY}T11:00:00Z" for r in rows2)
    assert all(r["bar_availability_ts"] == f"{DAY}T11:00:00Z" for r in rows2)

    t12 = NOW + timedelta(hours=3)
    res3 = reconcile_symbol_day(store, off2, "2330", DAY, CFG, clock=lambda: t12)
    assert res3.outcome == "pass" and res3.unchanged
    assert res3.reconciled_at == f"{DAY}T11:00:00Z"
    assert res3.bar_availability_ts == f"{DAY}T11:00:00Z"
    assert res3.official_available_at == f"{DAY}T10:00:00Z"
    assert res3.source_refs["official"] == rec2["source_refs"]["official"]
    assert res3.source_refs["official_rows"] == rec2["source_refs"]["official_rows"]


def test_passed_day_refreshes_when_same_time_aliases_swap_order_and_keeps_unchanged(tmp_path: Path) -> None:
    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars())
    twse_line = _line(_quote("2330.TWSE", available_time=f"{DAY}T06:30:00Z"))
    bare_line = _line(_quote("2330", available_time=f"{DAY}T06:30:00Z"))
    off_root = _write_run_files(tmp_path / "off", [twse_line, bare_line])
    off1 = OfficialDaily.from_snapshot(off_root, reader="run_files")

    res1 = _run(store, off1)
    assert res1.outcome == "pass" and not res1.unchanged
    assert res1.reconciled_at == f"{DAY}T09:00:00Z"
    rec1 = read_record(store, "2330", DAY)
    assert rec1 is not None
    assert rec1["source_refs"]["official"]["line"] == 1
    assert [r["line"] for r in rec1["source_refs"]["official_rows"]] == [1, 2]

    t10 = NOW + timedelta(hours=1)
    res2 = reconcile_symbol_day(store, off1, "2330", DAY, CFG, clock=lambda: t10)
    assert res2.outcome == "pass" and res2.unchanged
    assert res2.reconciled_at == f"{DAY}T09:00:00Z"

    _write_run_files(tmp_path / "off", [bare_line, twse_line])
    off_swapped = OfficialDaily.from_snapshot(off_root, reader="run_files")
    t11 = NOW + timedelta(hours=2)
    res3 = reconcile_symbol_day(store, off_swapped, "2330", DAY, CFG, clock=lambda: t11)
    assert res3.outcome == "pass" and not res3.unchanged
    assert res3.reconciled_at == f"{DAY}T11:00:00Z"
    assert res3.bar_availability_ts == f"{DAY}T11:00:00Z"
    rec3 = read_record(store, "2330", DAY)
    assert rec3 is not None
    assert rec3["source_refs"]["official"] == res3.source_refs["official"]
    assert rec3["source_refs"]["official"]["line"] == 2
    assert rec3["official_row_hash"] == rec3["source_refs"]["official"]["line_sha256"]
    assert rec3["source_refs"]["official_rows"][0]["line_sha256"] == rec1["source_refs"]["official_rows"][1]["line_sha256"]
    assert rec3["source_refs"]["official_rows"][1]["line_sha256"] == rec1["source_refs"]["official_rows"][0]["line_sha256"]
    rows3 = read_reconciled_rows(store, "2330", DAY)
    assert len(rows3) == 271 and all(r["bar_availability_ts"] == f"{DAY}T11:00:00Z" for r in rows3)

    t12 = NOW + timedelta(hours=3)
    res4 = reconcile_symbol_day(store, off_swapped, "2330", DAY, CFG, clock=lambda: t12)
    assert res4.outcome == "pass" and res4.unchanged
    assert res4.reconciled_at == f"{DAY}T11:00:00Z"


@pytest.mark.parametrize("mode,expected_line", [("prepend", 2), ("append", 1)])
def test_readmitted_day_refreshes_on_later_alias_and_preserves_unchanged_reruns(
    tmp_path: Path, mode: str, expected_line: int
) -> None:
    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars(close=120.0))
    twse_line = _line(_quote("2330.TWSE", available_time=f"{DAY}T06:30:00Z"))
    off_root = _write_run_files(tmp_path / "off", [twse_line])
    off1 = OfficialDaily.from_snapshot(off_root, reader="run_files")
    assert _run(store, off1).outcome == "fail"

    t_readmit = NOW + timedelta(minutes=45)
    readmit = readmit_after_refetch(
        store, off1, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: t_readmit
    )
    assert readmit.outcome == "pass" and readmit.reconciled_at == f"{DAY}T09:45:00Z"
    rec1 = read_record(store, "2330", DAY)
    assert rec1 is not None and rec1["kind"] == "readmitted"
    q_resolved, q_quarantined = rec1["quarantine_resolved_at"], rec1["quarantine_quarantined_at"]

    t10 = NOW + timedelta(hours=1)
    rerun_same = reconcile_symbol_day(store, off1, "2330", DAY, CFG, clock=lambda: t10)
    assert rerun_same.outcome == "pass" and rerun_same.unchanged
    assert rerun_same.reconciled_at == f"{DAY}T09:45:00Z"

    bare_late = _line(_quote("2330", available_time=f"{DAY}T10:00:00Z"))
    _write_run_files(tmp_path / "off", [bare_late, twse_line] if mode == "prepend" else [twse_line, bare_late])
    off2 = OfficialDaily.from_snapshot(off_root, reader="run_files")
    t11 = NOW + timedelta(hours=2)
    res2 = reconcile_symbol_day(store, off2, "2330", DAY, CFG, clock=lambda: t11)
    assert res2.outcome == "pass" and not res2.unchanged
    assert res2.official_available_at == f"{DAY}T10:00:00Z"
    assert res2.reconciled_at == f"{DAY}T11:00:00Z"
    assert res2.bar_availability_ts == f"{DAY}T11:00:00Z"

    rec2 = read_record(store, "2330", DAY)
    assert rec2 is not None
    assert rec2["kind"] == "readmitted"
    assert rec2["quarantine_resolved_at"] == q_resolved
    assert rec2["quarantine_quarantined_at"] == q_quarantined
    assert rec2["official_available_at"] == f"{DAY}T10:00:00Z"
    assert rec2["reconciled_at"] == f"{DAY}T11:00:00Z"
    assert rec2["source_refs"]["official"] == res2.source_refs["official"]
    assert rec2["source_refs"]["official"]["line"] == expected_line
    assert len(rec2["source_refs"]["official_rows"]) == 2
    rows2 = read_reconciled_rows(store, "2330", DAY)
    assert len(rows2) == 271 and all(r["bar_availability_ts"] == f"{DAY}T11:00:00Z" for r in rows2)

    t12 = NOW + timedelta(hours=3)
    res3 = reconcile_symbol_day(store, off2, "2330", DAY, CFG, clock=lambda: t12)
    assert res3.outcome == "pass" and res3.unchanged
    assert res3.reconciled_at == f"{DAY}T11:00:00Z"


def test_readmitted_day_refreshes_on_same_time_alias_order_swap(tmp_path: Path) -> None:
    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars(close=120.0))
    twse_line = _line(_quote("2330.TWSE", available_time=f"{DAY}T06:30:00Z"))
    bare_line = _line(_quote("2330", available_time=f"{DAY}T06:30:00Z"))
    off_root = _write_run_files(tmp_path / "off", [twse_line, bare_line])
    off1 = OfficialDaily.from_snapshot(off_root, reader="run_files")
    assert _run(store, off1).outcome == "fail"

    t_readmit = NOW + timedelta(minutes=45)
    readmit = readmit_after_refetch(
        store, off1, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: t_readmit
    )
    assert readmit.outcome == "pass"
    rec1 = read_record(store, "2330", DAY)
    assert rec1 is not None and rec1["kind"] == "readmitted"
    assert rec1["source_refs"]["official"]["line"] == 1
    assert len(rec1["source_refs"]["official_rows"]) == 2

    t10 = NOW + timedelta(hours=1)
    res_same = reconcile_symbol_day(store, off1, "2330", DAY, CFG, clock=lambda: t10)
    assert res_same.outcome == "pass" and res_same.unchanged
    assert res_same.reconciled_at == f"{DAY}T09:45:00Z"

    _write_run_files(tmp_path / "off", [bare_line, twse_line])
    off_swapped = OfficialDaily.from_snapshot(off_root, reader="run_files")
    t11 = NOW + timedelta(hours=2)
    res_swap = reconcile_symbol_day(store, off_swapped, "2330", DAY, CFG, clock=lambda: t11)
    assert res_swap.outcome == "pass" and not res_swap.unchanged
    assert res_swap.reconciled_at == f"{DAY}T11:00:00Z"
    rec2 = read_record(store, "2330", DAY)
    assert rec2 is not None and rec2["kind"] == "readmitted"
    assert rec2["source_refs"]["official"]["line"] == 2
    assert rec2["source_refs"]["official_rows"][0]["line_sha256"] == rec1["source_refs"]["official_rows"][1]["line_sha256"]
    assert rec2["source_refs"]["official_rows"][1]["line_sha256"] == rec1["source_refs"]["official_rows"][0]["line_sha256"]
    rows2 = read_reconciled_rows(store, "2330", DAY)
    assert len(rows2) == 271 and all(r["bar_availability_ts"] == f"{DAY}T11:00:00Z" for r in rows2)

    t12 = NOW + timedelta(hours=3)
    res_unchanged = reconcile_symbol_day(store, off_swapped, "2330", DAY, CFG, clock=lambda: t12)
    assert res_unchanged.outcome == "pass" and res_unchanged.unchanged
    assert res_unchanged.reconciled_at == f"{DAY}T11:00:00Z"


def test_daily_bars_alias_addition_refreshes_and_unchanged_rerun_keeps_timestamp(tmp_path: Path) -> None:
    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars())
    off_root1 = _write_daily_bars(tmp_path / "off1", [_quote("2330.TWSE")])
    off1 = OfficialDaily.from_snapshot(off_root1, reader="daily_bars")

    res1 = _run(store, off1)
    assert res1.outcome == "pass" and not res1.unchanged
    assert res1.reconciled_at == f"{DAY}T09:00:00Z"

    t10 = NOW + timedelta(hours=1)
    res2 = reconcile_symbol_day(store, off1, "2330", DAY, CFG, clock=lambda: t10)
    assert res2.outcome == "pass" and res2.unchanged
    assert res2.reconciled_at == f"{DAY}T09:00:00Z"

    off_root2 = _write_daily_bars(tmp_path / "off2", [_quote("2330.TWSE"), _quote("2330")])
    off2 = OfficialDaily.from_snapshot(off_root2, reader="daily_bars")
    t11 = NOW + timedelta(hours=2)
    res3 = reconcile_symbol_day(store, off2, "2330", DAY, CFG, clock=lambda: t11)
    assert res3.outcome == "pass" and not res3.unchanged
    assert res3.reconciled_at == f"{DAY}T11:00:00Z"
    assert res3.bar_availability_ts == f"{DAY}T11:00:00Z"
    rec3 = read_record(store, "2330", DAY)
    assert rec3 is not None
    assert rec3["source_refs"]["official"]["reader"] == "daily_bars"
    assert len(rec3["source_refs"]["official_rows"]) == 2
    assert rec3["official_row_hash"] == rec3["source_refs"]["official"]["line_sha256"]
    rows3 = read_reconciled_rows(store, "2330", DAY)
    assert len(rows3) == 271 and all(r["bar_availability_ts"] == f"{DAY}T11:00:00Z" for r in rows3)

    t12 = NOW + timedelta(hours=3)
    res4 = reconcile_symbol_day(store, off2, "2330", DAY, CFG, clock=lambda: t12)
    assert res4.outcome == "pass" and res4.unchanged
    assert res4.reconciled_at == f"{DAY}T11:00:00Z"


@pytest.mark.parametrize("pair", [("2330.TWSE", "2330.TPEX"), ("2330.TPEX", "2330.TWSE")])
def test_run_files_metadata_symbol_cross_market_rejects_in_both_orders_and_all_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pair: tuple[str, str]
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    off_root = _write_run_files(
        tmp_path / "off",
        [_line(_quote("2330"), symbol=sym) for sym in pair],
    )
    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["summary"]["pass_rate"] == "0"
    assert len(rep["non_pass"]) == 1
    non_pass = rep["non_pass"][0]
    assert non_pass["reason"] == "conflicting_official_markets"
    assert non_pass["official"]["markets"] == ["TPEX", "TWSE"]
    assert len(non_pass["source_refs"]["official"]) == 2

    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    res = _run(store, official)
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_markets"
    assert res.official["markets"] == ["TPEX", "TWSE"]
    assert len(res.source_refs["official"]) == 2
    assert {ref["line"] for ref in res.source_refs["official"]} == {1, 2}
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert store.read_rows("2330", DAY) == []
    assert read_reconciled_rows(store, "2330", DAY) == []
    qrec = json.loads(store.quarantine_path("2330", DAY).read_text(encoding="utf-8"))
    assert len(qrec["detail"]["source_refs"]["official"]) == 2

    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    readmit = readmit_after_refetch(store, official, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert readmit.outcome == "official_row_conflict"
    assert readmit.reason == "conflicting_official_markets"
    assert readmit.official["markets"] == ["TPEX", "TWSE"]
    assert len(readmit.source_refs["official"]) == 2
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(store, "2330", DAY) == []


@pytest.mark.parametrize("body_sym,meta_sym", [("2330.TWSE", "2330.TPEX"), ("2330.TPEX", "2330.TWSE")])
def test_run_files_single_line_body_vs_metadata_symbol_conflict_rejects_all_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body_sym: str, meta_sym: str
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    off_root = _write_run_files(tmp_path / "off", [_line(_quote(body_sym), symbol=meta_sym)])
    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["non_pass"][0]["reason"] == "conflicting_official_markets"
    assert rep["non_pass"][0]["official"]["markets"] == ["TPEX", "TWSE"]
    assert len(rep["non_pass"][0]["source_refs"]["official"]) == 1

    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    res = _run(store, official)
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_markets"
    assert res.official["markets"] == ["TPEX", "TWSE"]
    assert len(res.source_refs["official"]) == 1
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert store.read_rows("2330", DAY) == []
    assert read_reconciled_rows(store, "2330", DAY) == []

    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    readmit = readmit_after_refetch(store, official, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert readmit.outcome == "official_row_conflict"
    assert readmit.reason == "conflicting_official_markets"
    assert readmit.official["markets"] == ["TPEX", "TWSE"]
    assert len(readmit.source_refs["official"]) == 1
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(store, "2330", DAY) == []


@pytest.mark.parametrize(
    "line,has_identity_conflict",
    [
        (_line(_quote("2330", volume=REGULAR + sum(CATS.values())), symbol_canonical="6488.TWSE"), True),
        (
            _line(
                _quote("2330", volume=REGULAR + sum(CATS.values())),
                normalized_row={
                    **_quote("2330", volume=REGULAR + sum(CATS.values())),
                    "symbol_canonical": "6488.TWSE",
                },
            ),
            True,
        ),
        (_line(_quote("2330", volume=REGULAR + sum(CATS.values())), symbol="6488.TWSE"), False),
        (_line(_quote("2330", symbol_canonical="6488.TWSE", volume=REGULAR + sum(CATS.values()))), True),
        (
            _line(
                _quote("2330", volume=REGULAR + sum(CATS.values())),
                normalized_row={"symbol": "6488", "symbol_canonical": "6488.TWSE", "market": "TWSE", "exchange": "TWSE"},
            ),
            False,
        ),
        (
            _line(
                _quote("2330", volume=REGULAR + sum(CATS.values())),
                symbol_canonical="6488.TWSE",
                market="TWSE",
                venue="TWSE",
            ),
            True,
        ),
    ],
)
def test_foreign_symbol_metadata_never_lends_market_for_components(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str, has_identity_conflict: bool
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    off_root = _write_run_files(tmp_path / "off", [line], components=_twse_components("2330"))
    off_view = OfficialDaily.from_snapshot(off_root, reader="run_files")
    rows = off_view.rows_for("2330", DAY)
    assert len(rows) == 1
    assert rows[0].market is None
    assert rows[0].market_claims == ()
    assert rows[0].identity_conflict is has_identity_conflict

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())

    expected_outcome = "official_row_conflict" if has_identity_conflict else "fail"
    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {expected_outcome: 1}

    res = _run(store, off_view)
    assert res.outcome == expected_outcome
    if has_identity_conflict:
        assert res.reason == "conflicting_official_symbol_identity"
        assert res.official["symbol_identity_conflict"] is True
    else:
        assert any(
            v.get("reason") == "volume_basis_unavailable"
            and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
            for v in res.violations
        )
    assert read_reconciled_rows(store, "2330", DAY) == []

    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    readmit = readmit_after_refetch(store, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert readmit.outcome == expected_outcome
    if has_identity_conflict:
        assert readmit.reason == "conflicting_official_symbol_identity"
    else:
        assert any(
            v.get("reason") == "volume_basis_unavailable"
            and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
            for v in readmit.violations
        )
    assert read_reconciled_rows(store, "2330", DAY) == []


@pytest.mark.parametrize(
    "lines,sym,with_comps,expected_market",
    [
        (
            [
                _line(_quote("2330", volume=REGULAR + sum(CATS.values())), symbol="2330.TWSE"),
                _line(_quote("2330", volume=REGULAR + sum(CATS.values()))),
            ],
            "2330",
            True,
            "TWSE",
        ),
        (
            [
                _line(_quote("2330", volume=REGULAR + sum(CATS.values()))),
                _line(_quote("2330", volume=REGULAR + sum(CATS.values())), symbol="2330.TWSE"),
            ],
            "2330",
            True,
            "TWSE",
        ),
        (
            [_line(_quote("2330", volume=REGULAR + sum(CATS.values())), symbol_canonical="2330.TWSE")],
            "2330",
            True,
            "TWSE",
        ),
        (
            [
                _line(
                    _quote("2330", volume=REGULAR + sum(CATS.values())),
                    normalized_row={
                        **_quote("2330", volume=REGULAR + sum(CATS.values())),
                        "symbol_canonical": "2330.TWSE",
                    },
                )
            ],
            "2330",
            True,
            "TWSE",
        ),
        (
            [_line(_quote("6488"), symbol="6488.TWO"), _line(_quote("6488"), symbol="6488.TPEX")],
            "6488",
            False,
            "TPEX",
        ),
        (
            [_line(_quote("6488"), symbol="6488.TPEX"), _line(_quote("6488"), symbol="6488.TWO")],
            "6488",
            False,
            "TPEX",
        ),
    ],
)
def test_same_code_metadata_symbol_aliases_preserve_market_and_components(
    tmp_path: Path, lines: list[str], sym: str, with_comps: bool, expected_market: str
) -> None:
    comps = _twse_components(sym) if with_comps else None
    off_root = _write_run_files(tmp_path / "off", lines, components=comps)
    store = _store(tmp_path / "minutes")
    store.put_symbol_day(sym, DAY, _bars(sym))
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    res = _run(store, official, symbol=sym)
    assert res.outcome == "pass"
    if with_comps:
        assert res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
    assert official.rows_for(sym, DAY)[0].market in (expected_market, None)
    assert any(r.market == expected_market for r in official.rows_for(sym, DAY))
    assert len(read_reconciled_rows(store, sym, DAY)) == 271


@pytest.mark.parametrize(
    "pair",
    [
        ("2330.TWSE", "2330.TPEx"),
        ("2330.TPEx", "2330.TWSE"),
        ("2330.TWSE", "2330.tpex"),
        ("2330.tpex", "2330.TWSE"),
    ],
)
def test_daily_bars_mixed_case_cross_market_rejects_scoped_report_and_readmit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pair: tuple[str, str]
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    off_root, write_res = _write_daily_bars_records(
        tmp_path / "off",
        [{**_quote("2330"), "symbol": sym} for sym in pair],
    )
    assert write_res["rows"] == 2
    assert write_res["rejected"] == {}

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())

    # 1. Read-only report (write=False) refuses pass with zero writes.
    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["summary"]["pass_rate"] == "0"
    assert len(rep["non_pass"]) == 1
    non_pass = rep["non_pass"][0]
    assert non_pass["reason"] == "conflicting_official_markets"
    assert non_pass["official"]["markets"] == ["TPEX", "TWSE"]
    assert len(non_pass["source_refs"]["official"]) == 2
    assert all(r["reader"] == "daily_bars" and r["content_digest"] for r in non_pass["source_refs"]["official"])
    assert len({r["line_sha256"] for r in non_pass["source_refs"]["official"]}) == 2

    # 2. Full and scoped post-close snapshots both include both case-variant rows.
    full = OfficialDaily.from_snapshot(off_root, reader="daily_bars")
    scoped = OfficialDaily.from_snapshot(off_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    assert len(full.rows_for("2330", DAY)) == 2
    assert len(scoped.rows_for("2330", DAY)) == 2

    # 3. Initial reconciliation using scoped snapshot quarantines with 2 refs and 0 readable bars.
    res = _run(store, scoped)
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_markets"
    assert res.official["markets"] == ["TPEX", "TWSE"]
    assert len(res.source_refs["official"]) == 2
    assert all(r["reader"] == "daily_bars" and r["content_digest"] for r in res.source_refs["official"])
    assert len({r["line_sha256"] for r in res.source_refs["official"]}) == 2
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert store.read_rows("2330", DAY) == []
    assert read_reconciled_rows(store, "2330", DAY) == []
    qrec = json.loads(store.quarantine_path("2330", DAY).read_text(encoding="utf-8"))
    assert len(qrec["detail"]["source_refs"]["official"]) == 2

    # 4. readmit_after_refetch using scoped snapshot (both from scoped quarantine and full-snapshot quarantine).
    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    readmit = readmit_after_refetch(store, scoped, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert readmit.outcome == "official_row_conflict"
    assert readmit.reason == "conflicting_official_markets"
    assert readmit.official["markets"] == ["TPEX", "TWSE"]
    assert len(readmit.source_refs["official"]) == 2
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(store, "2330", DAY) == []

    full_q_store = _store(tmp_path / "full_q_minutes")
    full_q_store.put_symbol_day("2330", DAY, _bars())
    assert _run(full_q_store, full).outcome == "official_row_conflict"
    readmit_from_full = readmit_after_refetch(
        full_q_store, scoped, "2330", DAY, fresh_bars, CFG, clock=lambda: later
    )
    assert readmit_from_full.outcome == "official_row_conflict"
    assert readmit_from_full.reason == "conflicting_official_markets"
    assert readmit_from_full.official["markets"] == ["TPEX", "TWSE"]
    assert len(readmit_from_full.source_refs["official"]) == 2
    assert full_q_store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(full_q_store, "2330", DAY) == []


@pytest.mark.parametrize(
    "pair",
    [
        ("00631L.TWSE", "00631l.TPEx"),
        ("00631l.TPEx", "00631L.TWSE"),
    ],
)
def test_daily_bars_alphanumeric_case_variant_cross_market_rejects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pair: tuple[str, str]
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    off_root, write_res = _write_daily_bars_records(
        tmp_path / "off",
        [{**_quote("00631L"), "symbol": sym} for sym in pair],
    )
    assert write_res["rows"] == 2
    assert write_res["rejected"] == {}

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("00631L", DAY, _bars("00631L"))

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["00631L"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["non_pass"][0]["reason"] == "conflicting_official_markets"
    assert rep["non_pass"][0]["official"]["markets"] == ["TPEX", "TWSE"]
    assert len(rep["non_pass"][0]["source_refs"]["official"]) == 2

    scoped = OfficialDaily.from_snapshot(off_root, reader="daily_bars", session_date=DAY, symbols=["00631L"])
    assert len(scoped.rows_for("00631L", DAY)) == 2
    res = _run(store, scoped, symbol="00631L")
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_markets"
    assert res.official["markets"] == ["TPEX", "TWSE"]
    assert len(res.source_refs["official"]) == 2
    assert read_reconciled_rows(store, "00631L", DAY) == []

    later = NOW + timedelta(hours=1)
    fresh_bars = _bars("00631L", fetched=f"{DAY}T09:30:00Z")
    readmit = readmit_after_refetch(store, scoped, "00631L", DAY, fresh_bars, CFG, clock=lambda: later)
    assert readmit.outcome == "official_row_conflict"
    assert readmit.reason == "conflicting_official_markets"
    assert len(readmit.source_refs["official"]) == 2
    assert read_reconciled_rows(store, "00631L", DAY) == []


@pytest.mark.parametrize(
    "pair,expected_sym,with_comps,expected_market",
    [
        (["2330.TPEx", "2330.tpex"], "2330", False, "TPEX"),
        (["6488.TPEx", "6488.two"], "6488", False, "TPEX"),
        (["6488.two", "6488.TPEx"], "6488", False, "TPEX"),
        (["2330.TwSe", "2330"], "2330", True, "TWSE"),
        (["2330", "2330.twse"], "2330", True, "TWSE"),
        (["2330.tw", "2330.TWSE"], "2330", True, "TWSE"),
    ],
)
def test_daily_bars_mixed_case_legal_aliases_pass_in_scoped_and_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pair: list[str],
    expected_sym: str,
    with_comps: bool,
    expected_market: str,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    vol = REGULAR + sum(CATS.values()) if with_comps else REGULAR
    comps = _twse_components(expected_sym) if with_comps else None
    off_root, write_res = _write_daily_bars_records(
        tmp_path / "off",
        [{**_quote(expected_sym, volume=vol), "symbol": sym} for sym in pair],
        components=comps,
    )
    assert write_res["rows"] == 2
    assert write_res["rejected"] == {}

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day(expected_sym, DAY, _bars(expected_sym))

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, [expected_sym])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"pass": 1}

    scoped = OfficialDaily.from_snapshot(off_root, reader="daily_bars", session_date=DAY, symbols=[expected_sym])
    assert len(scoped.rows_for(expected_sym, DAY)) == 2
    res = _run(store, scoped, symbol=expected_sym)
    assert res.outcome == "pass"
    assert len(res.source_refs["official_rows"]) == 2
    if with_comps:
        assert res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
    assert any(r.market == expected_market for r in scoped.rows_for(expected_sym, DAY))
    assert len(read_reconciled_rows(store, expected_sym, DAY)) == 271


def test_daily_bars_coarse_lowercase_tw_never_guesses_market(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    off_root, write_res = _write_daily_bars_records(
        tmp_path / "off",
        [{**_quote("2330", volume=REGULAR + sum(CATS.values())), "symbol": "2330.tw"}],
        components=_twse_components("2330"),
    )
    assert write_res["rows"] == 1
    assert write_res["rejected"] == {}

    scoped = OfficialDaily.from_snapshot(off_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    rows = scoped.rows_for("2330", DAY)
    assert len(rows) == 1
    assert rows[0].market is None
    assert rows[0].market_claims == ()

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars("2330"))

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"fail": 1}

    res = _run(store, scoped)
    assert res.outcome == "fail"
    assert any(
        v.get("reason") == "volume_basis_unavailable"
        and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
        for v in res.violations
    )
    assert read_reconciled_rows(store, "2330", DAY) == []


def test_daily_bars_scoped_case_variant_discovery_stays_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pq = pytest.importorskip("pyarrow.parquet")
    from services.source_ingestion.daily_bars_reader import MAX_SYMBOLS, DailyBarsReader

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    quotes = [{**_quote(str(code)), "symbol": str(code)} for code in range(1000, 3500) if code != 2330]
    quotes.extend([
        {**_quote("2330"), "symbol": "2330.TWSE"},
        {**_quote("2330"), "symbol": "2330.TPEx"},
    ])
    off_root, write_res = _write_daily_bars_records(tmp_path / "off", quotes)
    assert write_res["rows"] == len(quotes)
    assert write_res["rejected"] == {}

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars("2330"))

    monkeypatch.setattr(DailyBarsReader, "list_symbols", lambda *a, **k: pytest.fail("whole market scan forbidden"))

    decoded_groups: list[tuple[str, list[int]]] = []
    orig_read_row_groups = pq.ParquetFile.read_row_groups

    def record_read_row_groups(self, row_groups, *args, **kwargs):
        decoded_groups.append((Path(self._source).name if hasattr(self, "_source") else "parquet", list(row_groups)))
        return orig_read_row_groups(self, row_groups, *args, **kwargs)

    read_range_sizes: list[int] = []
    orig_read_range = DailyBarsReader.read_range

    def record_read_range(self, symbols, start, end, *args, **kwargs):
        read_range_sizes.append(len(symbols))
        assert len(symbols) <= MAX_SYMBOLS
        return orig_read_range(self, symbols, start, end, *args, **kwargs)

    monkeypatch.setattr(pq.ParquetFile, "read_row_groups", record_read_row_groups)
    monkeypatch.setattr(DailyBarsReader, "read_range", record_read_range)

    scoped = OfficialDaily.from_snapshot(off_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    assert len(scoped.rows_for("2330", DAY)) == 2
    assert read_range_sizes and all(n <= MAX_SYMBOLS for n in read_range_sizes)
    # 2500 rows with ROW_GROUP_ROWS=1000 produces 3 row groups (0, 1, 2); only row group 1 holds 2330.*.
    assert decoded_groups
    assert all(groups == [1] for _, groups in decoded_groups)

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["non_pass"][0]["reason"] == "conflicting_official_markets"
    assert len(rep["non_pass"][0]["source_refs"]["official"]) == 2

    res = _run(store, scoped)
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_markets"
    assert len(res.source_refs["official"]) == 2
    assert read_reconciled_rows(store, "2330", DAY) == []


@pytest.mark.parametrize(
    "rows_spec",
    [
        [("2330", f"{DAY}T06:30:00Z"), ("2330.TwSe", f"{DAY}T10:00:00Z")],
        [("2330.TwSe", f"{DAY}T10:00:00Z"), ("2330", f"{DAY}T06:30:00Z")],
    ],
)
def test_daily_bars_stored_available_time_gates_alias_merge_report_and_readmit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows_spec: list[tuple[str, str]]
) -> None:
    from services.source_ingestion.daily_bars_reader import EXTRA_COLUMNS, DailyBarsReader, _COLUMNS

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    vol = REGULAR + sum(CATS.values())
    off_root, write_res = _write_daily_bars_records(
        tmp_path / "off",
        [{**_quote("2330", volume=vol), "symbol": sym, "available_time": avail} for sym, avail in rows_spec],
        components=_twse_components("2330"),
    )
    assert write_res["rows"] == 2
    assert write_res["rejected"] == {}

    reader = DailyBarsReader(off_root)
    raw = reader.read_range(["2330", "2330.TwSe"], DAY, DAY, columns=[*_COLUMNS, "available_time"])
    assert raw["2330"][0]["available_time"] != raw["2330.TwSe"][0]["available_time"]

    scoped = OfficialDaily.from_snapshot(off_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    full = OfficialDaily.from_snapshot(off_root, reader="daily_bars")
    assert len(scoped.rows_for("2330", DAY)) == 2
    assert {r.available_at for r in scoped.rows_for("2330", DAY)} == {
        datetime.fromisoformat(f"{DAY}T06:30:00+00:00"),
        datetime.fromisoformat(f"{DAY}T10:00:00+00:00"),
    }
    assert {r.available_at for r in full.rows_for("2330", DAY)} == {
        datetime.fromisoformat(f"{DAY}T06:30:00+00:00"),
        datetime.fromisoformat(f"{DAY}T10:00:00+00:00"),
    }

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars("2330"))

    # Initial reconciliation at NOW (09:00Z) must wait for 10:00Z alias.
    pending = _run(store, scoped)
    assert pending.outcome == "pending_official"
    assert pending.reason == "official_row_not_yet_available"
    assert pending.official_available_at == f"{DAY}T10:00:00Z"
    assert read_reconciled_rows(store, "2330", DAY) == []

    # readmit_after_refetch at 09:45Z (with 09:30Z refetch) must also stay pending.
    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars("2330", close=120.0))
    early_root, _ = _write_daily_bars_records(
        tmp_path / "early_off",
        [{**_quote("2330", volume=vol), "symbol": "2330.TWSE", "available_time": f"{DAY}T06:30:00Z"}],
        components=_twse_components("2330"),
    )
    assert _run(q_store, OfficialDaily.from_snapshot(early_root, reader="daily_bars")).outcome == "fail"
    t_0945 = NOW + timedelta(minutes=45)
    fresh_bars = _bars("2330", fetched=f"{DAY}T09:30:00Z")
    readmit_early = readmit_after_refetch(q_store, scoped, "2330", DAY, fresh_bars, CFG, clock=lambda: t_0945)
    assert readmit_early.outcome == "pending_official"
    assert readmit_early.reason == "official_row_not_yet_available"
    assert readmit_early.official_available_at == f"{DAY}T10:00:00Z"
    assert q_store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(q_store, "2330", DAY) == []

    # Once 11:00Z arrives, both initial reconcile and readmit_after_refetch pass and expose 271 bars.
    t_1100 = NOW + timedelta(hours=2)
    ok_init = reconcile_symbol_day(store, scoped, "2330", DAY, CFG, clock=lambda: t_1100)
    assert ok_init.outcome == "pass"
    assert ok_init.official_available_at == f"{DAY}T10:00:00Z"
    assert ok_init.reconciled_at == f"{DAY}T11:00:00Z"
    assert ok_init.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
    assert len(read_reconciled_rows(store, "2330", DAY)) == 271

    ok_readmit = readmit_after_refetch(q_store, scoped, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1100)
    assert ok_readmit.outcome == "pass"
    assert ok_readmit.official_available_at == f"{DAY}T10:00:00Z"
    assert ok_readmit.reconciled_at == f"{DAY}T11:00:00Z"
    assert ok_readmit.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
    assert len(read_reconciled_rows(q_store, "2330", DAY)) == 271

    # Future available_time on second alias keeps read-only report pending with zero writes.
    assert "available_time" in EXTRA_COLUMNS
    future_root, _ = _write_daily_bars_records(
        tmp_path / "future_off",
        [
            {**_quote("2330", volume=vol), "symbol": "2330", "available_time": f"{DAY}T06:30:00Z"},
            {**_quote("2330", volume=vol), "symbol": "2330.TwSe", "available_time": "2099-01-01T06:30:00Z"},
        ],
        components=_twse_components("2330"),
    )
    future_minutes = tmp_path / "future_minutes"
    future_store = _store(future_minutes)
    future_store.put_symbol_day("2330", DAY, _bars("2330"))
    before = _snapshot(future_root)
    before_min = _snapshot(future_minutes)
    rep = report.build_report(future_minutes, future_root, None, 10, ["2330"])
    assert _snapshot(future_root) == before
    assert _snapshot(future_minutes) == before_min
    assert rep["summary"]["outcome_counts"] == {"pending_official": 1}
    assert rep["non_pass"] == []
    assert read_reconciled_rows(future_store, "2330", DAY) == []


def test_daily_bars_later_stored_available_time_invalidates_prior_pass_and_readmitted_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    vol = REGULAR + sum(CATS.values())
    off_root = tmp_path / "off"
    _write_daily_bars_records(
        off_root,
        [{**_quote("2330", volume=vol), "symbol": "2330.TWSE", "available_time": f"{DAY}T06:30:00Z"}],
        components=_twse_components("2330"),
    )
    off1 = OfficialDaily.from_snapshot(off_root, reader="daily_bars", session_date=DAY, symbols=["2330"])

    # Store A: passes at 09:00Z, then later 10:00Z alias arrives and must withdraw pass at 09:30Z.
    store_a = _store(tmp_path / "min_a")
    store_a.put_symbol_day("2330", DAY, _bars("2330"))
    assert _run(store_a, off1).outcome == "pass"
    assert len(read_reconciled_rows(store_a, "2330", DAY)) == 271

    # Store B: passes at 09:00Z, then jumps to 11:00Z after 10:00Z alias arrives (must refresh).
    store_b = _store(tmp_path / "min_b")
    store_b.put_symbol_day("2330", DAY, _bars("2330"))
    assert _run(store_b, off1).outcome == "pass"

    # Store Q: quarantined, readmitted at 09:45Z, then withdrawn at 09:50Z and refreshed at 11:00Z.
    store_q = _store(tmp_path / "min_q")
    store_q.put_symbol_day("2330", DAY, _bars("2330", close=120.0))
    assert _run(store_q, off1).outcome == "fail"
    t_0945 = NOW + timedelta(minutes=45)
    assert readmit_after_refetch(
        store_q, off1, "2330", DAY, _bars("2330", fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: t_0945
    ).outcome == "pass"
    assert len(read_reconciled_rows(store_q, "2330", DAY)) == 271

    # Add second alias 2330.TwSe with stored available_time=10:00Z.
    _write_daily_bars_records(
        off_root,
        [{**_quote("2330", volume=vol), "symbol": "2330.TwSe", "available_time": f"{DAY}T10:00:00Z"}],
        components=_twse_components("2330"),
    )
    off2 = OfficialDaily.from_snapshot(off_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    assert len(off2.rows_for("2330", DAY)) == 2

    t_0930 = NOW + timedelta(minutes=30)
    res_withdrawn = reconcile_symbol_day(store_a, off2, "2330", DAY, CFG, clock=lambda: t_0930)
    assert res_withdrawn.outcome == "pending_official"
    assert res_withdrawn.reason == "official_row_not_yet_available"
    assert read_reconciled_rows(store_a, "2330", DAY) == []

    t_1100 = NOW + timedelta(hours=2)
    res_refresh = reconcile_symbol_day(store_b, off2, "2330", DAY, CFG, clock=lambda: t_1100)
    assert res_refresh.outcome == "pass" and not res_refresh.unchanged
    assert res_refresh.official_available_at == f"{DAY}T10:00:00Z"
    assert res_refresh.reconciled_at == f"{DAY}T11:00:00Z"
    assert res_refresh.bar_availability_ts == f"{DAY}T11:00:00Z"
    rows_b = read_reconciled_rows(store_b, "2330", DAY)
    assert len(rows_b) == 271 and all(r["bar_availability_ts"] == f"{DAY}T11:00:00Z" for r in rows_b)

    t_1200 = NOW + timedelta(hours=3)
    res_same = reconcile_symbol_day(store_b, off2, "2330", DAY, CFG, clock=lambda: t_1200)
    assert res_same.outcome == "pass" and res_same.unchanged
    assert res_same.reconciled_at == f"{DAY}T11:00:00Z"

    t_0950 = NOW + timedelta(minutes=50)
    q_withheld = reconcile_symbol_day(store_q, off2, "2330", DAY, CFG, clock=lambda: t_0950)
    assert q_withheld.outcome == "pending_official"
    assert q_withheld.reason == "official_row_not_yet_available"
    assert read_record(store_q, "2330", DAY)["withheld"] is True
    assert read_reconciled_rows(store_q, "2330", DAY) == []

    q_refresh = reconcile_symbol_day(store_q, off2, "2330", DAY, CFG, clock=lambda: t_1100)
    assert q_refresh.outcome == "pass" and not q_refresh.unchanged
    assert q_refresh.official_available_at == f"{DAY}T10:00:00Z"
    assert q_refresh.reconciled_at == f"{DAY}T11:00:00Z"
    rec_q = read_record(store_q, "2330", DAY)
    assert rec_q is not None and rec_q["kind"] == "readmitted" and not rec_q.get("withheld")
    rows_q = read_reconciled_rows(store_q, "2330", DAY)
    assert len(rows_q) == 271 and all(r["bar_availability_ts"] == f"{DAY}T11:00:00Z" for r in rows_q)


def test_daily_bars_v1_partition_without_available_time_column_keeps_default_publish_time(tmp_path: Path) -> None:
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    from services.source_ingestion.daily_bars_store import DailyBarsStore, _sha

    off_root = tmp_path / "off"
    schema = pa.schema([
        ("market", pa.string()), ("symbol", pa.string()), ("trade_date", pa.string()),
        ("open", pa.float64()), ("high", pa.float64()), ("low", pa.float64()), ("close", pa.float64()),
        ("volume", pa.float64()), ("adjusted", pa.bool_()), ("source_id", pa.string()),
        ("ingest_run_id", pa.string()), ("lineage_ref", pa.string()), ("content_hash", pa.string()),
    ])
    q = _quote("2330.TWSE")
    ohlcv = {
        "open": float(q["open"]), "high": float(q["high"]), "low": float(q["low"]),
        "close": float(q["close"]), "volume": float(q["volume"]), "adjusted": False,
    }
    rows = [{
        "market": "TW", "symbol": "2330.TWSE", "trade_date": DAY, **ohlcv,
        "source_id": "s", "ingest_run_id": "old", "lineage_ref": "old", "content_hash": _sha(ohlcv),
    }]
    part = off_root / "daily_bars" / "market=TW" / f"date={DAY}" / "part-g1-0.parquet"
    part.parent.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), part, compression="zstd")
    manifest = {
        "schema_version": "daily_bars_manifest.v1",
        "dataset": "daily_bars",
        "key_fields": ["market", "symbol", "trade_date"],
        "trade_date": DAY,
        "generation": 1,
        "row_count": 1,
        "symbol_count": 1,
        "bytes": part.stat().st_size,
        "content_digest": DailyBarsStore.day_digest(rows),
        "files": [{
            "path": part.relative_to(off_root / "daily_bars").as_posix(),
            "market": "TW", "rows": 1, "bytes": part.stat().st_size,
            "min_symbol": "2330.TWSE", "max_symbol": "2330.TWSE",
        }],
    }
    (off_root / "daily_bars" / "_manifest").mkdir(parents=True, exist_ok=True)
    (off_root / "daily_bars" / "_manifest" / f"date={DAY}.json").write_text(json.dumps(manifest))

    scoped = OfficialDaily.from_snapshot(off_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    loaded = scoped.rows_for("2330", DAY)
    assert len(loaded) == 1
    assert loaded[0].available_at == datetime.fromisoformat(f"{DAY}T06:30:00+00:00")
    assert loaded[0].market == "TWSE"

    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars("2330"))
    before_pub = NOW.replace(hour=6, minute=0)
    assert reconcile_symbol_day(store, scoped, "2330", DAY, CFG, clock=lambda: before_pub).outcome == "pending_official"
    assert read_reconciled_rows(store, "2330", DAY) == []
    assert _run(store, scoped).outcome == "pass"
    assert len(read_reconciled_rows(store, "2330", DAY)) == 271


@pytest.mark.parametrize("bad_market", ["UNKNOWN", "TAIWAN", "TW"])
@pytest.mark.parametrize("placement", ["meta", "body"])
def test_unknown_or_coarse_market_strings_fail_closed_across_report_reconcile_and_readmit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_market: str, placement: str
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    vol = REGULAR + sum(CATS.values())
    line = (
        _line(_quote("2330", volume=vol), market=bad_market)
        if placement == "meta"
        else _line(_quote("2330", market=bad_market, volume=vol))
    )
    off_root = _write_run_files(tmp_path / "off", [line], components=_twse_components("2330", market=bad_market))
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    rows = official.rows_for("2330", DAY)
    assert len(rows) == 1
    assert rows[0].market is None
    assert rows[0].market_claims == ()

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars("2330"))

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"fail": 1}

    res = _run(store, official)
    assert res.outcome == "fail"
    assert any(
        v.get("reason") == "volume_basis_unavailable"
        and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
        for v in res.violations
    )
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(store, "2330", DAY) == []

    later = NOW + timedelta(hours=1)
    fresh_bars = _bars("2330", fetched=f"{DAY}T09:30:00Z")
    readmit = readmit_after_refetch(store, official, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert readmit.outcome == "fail"
    assert any(
        v.get("reason") == "volume_basis_unavailable"
        and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
        for v in readmit.violations
    )
    assert read_reconciled_rows(store, "2330", DAY) == []


def test_direct_volume_basis_and_daily_bars_reject_unknown_market_strings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vol = REGULAR + sum(CATS.values())
    row = OfficialRow("2330", DAY, *(_official(v=vol).ohlcv()), NOW - timedelta(hours=1), {"line": 1}, market="UNKNOWN")
    comps = [
        VolumeComponent("2330", DAY, "UNKNOWN", cat, Decimal(val), "shares", NOW - timedelta(hours=1), {"line": i + 1})
        for i, (cat, val) in enumerate(CATS.items())
    ]
    basis = volume_basis(row, comps, CFG, NOW)
    assert basis["status"] == "unavailable"
    assert "component_market_unbound_or_mismatch" in basis["reason"]

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    off_root = tmp_path / "off"
    q = _quote("2330", volume=vol)
    DailyBarsStore(off_root).write_day(
        DAY,
        [
            {
                **q,
                "market": "UNKNOWN",
                "trade_date": DAY,
                "available_time": None,
                "source_id": "s",
                "lineage_ref": "run",
                "content_hash": hashlib.sha256(json.dumps(q, sort_keys=True).encode("utf-8")).hexdigest(),
                "adjusted": False,
            }
        ],
        ingest_run_id="run",
    )
    comp_dir = off_root / "normalized" / "tw_price_daily_volume_components" / DAY
    comp_dir.mkdir(parents=True, exist_ok=True)
    (comp_dir / "c.jsonl").write_text(
        "".join(json.dumps(c) + "\n" for c in _twse_components("2330", market="UNKNOWN")),
        encoding="utf-8",
    )
    scoped = OfficialDaily.from_snapshot(off_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    assert scoped.rows_for("2330", DAY)[0].market is None
    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars("2330"))
    res = _run(store, scoped)
    assert res.outcome == "fail"
    assert read_reconciled_rows(store, "2330", DAY) == []


@pytest.mark.parametrize(
    "sym,venue,expected_market,comp_market",
    [
        ("2330.TWSE", "TSE", "TWSE", "TWSE"),
        ("2330.TWSE", "tse", "TWSE", "TSE"),
        ("2330.TPEX", "OTC", "TPEX", "TPEX"),
        ("2330.TPEX", "GTSM", "TPEX", "OTC"),
        ("2330.TPEX", "GRETAI", "TPEX", "GRETAI"),
        ("6488.TWO", "otc", "TPEX", None),
    ],
)
def test_known_exchange_aliases_pass_across_report_reconcile_and_readmit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sym: str,
    venue: str,
    expected_market: str,
    comp_market: str | None,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    bare = sym.split(".")[0]
    vol = REGULAR + sum(CATS.values()) if comp_market else REGULAR
    comps = _twse_components(bare, market=comp_market) if comp_market else None
    off_root = _write_run_files(tmp_path / "off", [_line(_quote(sym, volume=vol), venue=venue)], components=comps)
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    rows = official.rows_for(bare, DAY)
    assert len(rows) == 1
    assert rows[0].market == expected_market

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day(bare, DAY, _bars(bare))

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, [bare])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"pass": 1}

    res = _run(store, official, symbol=bare)
    assert res.outcome == "pass"
    if comp_market:
        assert res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
    assert len(read_reconciled_rows(store, bare, DAY)) == 271

    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day(bare, DAY, _bars(bare, close=120.0))
    assert _run(q_store, official, symbol=bare).outcome == "fail"
    later = NOW + timedelta(hours=1)
    readmit = readmit_after_refetch(
        q_store, official, bare, DAY, _bars(bare, fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: later
    )
    assert readmit.outcome == "pass"
    assert len(read_reconciled_rows(q_store, bare, DAY)) == 271


@pytest.mark.parametrize(
    "lines",
    [
        [_line(_quote("2330.TWSE"), venue="OTC")],
        [_line(_quote("2330.TWSE"), venue="GTSM")],
        [_line(_quote("2330.TWSE"), venue="GRETAI")],
        [_line(_quote("2330.TPEX"), venue="TSE")],
        [_line(_quote("2330"), venue="TSE"), _line(_quote("2330"), venue="OTC")],
        [_line(_quote("2330"), venue="OTC"), _line(_quote("2330"), venue="TSE")],
    ],
)
def test_cross_market_alias_conflicts_quarantine_across_report_reconcile_and_readmit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lines: list[str]
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    off_root = _write_run_files(tmp_path / "off", lines)
    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars("2330"))

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["non_pass"][0]["reason"] == "conflicting_official_markets"
    assert rep["non_pass"][0]["official"]["markets"] == ["TPEX", "TWSE"]

    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    res = _run(store, official)
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_markets"
    assert res.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(store, "2330", DAY) == []

    later = NOW + timedelta(hours=1)
    readmit = readmit_after_refetch(
        store, official, "2330", DAY, _bars("2330", fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: later
    )
    assert readmit.outcome == "official_row_conflict"
    assert readmit.reason == "conflicting_official_markets"
    assert readmit.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(store, "2330", DAY) == []


def test_coarse_tw_never_inferred_and_does_not_conflict_with_explicit_tpex(tmp_path: Path) -> None:
    tpex_root = _write_run_files(tmp_path / "tpex", [_line(_quote("2330.TPEX"), market="TW")])
    tpex_store = _store(tmp_path / "tpex_min")
    tpex_store.put_symbol_day("2330", DAY, _bars("2330"))
    tpex_off = OfficialDaily.from_snapshot(tpex_root, reader="run_files")
    assert tpex_off.rows_for("2330", DAY)[0].market == "TPEX"
    assert _run(tpex_store, tpex_off).outcome == "pass"

    vol = REGULAR + sum(CATS.values())
    tw_root = _write_run_files(
        tmp_path / "tw",
        [_line(_quote("2330", volume=vol), market="TW")],
        components=_twse_components("2330", market="TWSE"),
    )
    tw_store = _store(tmp_path / "tw_min")
    tw_store.put_symbol_day("2330", DAY, _bars("2330"))
    tw_off = OfficialDaily.from_snapshot(tw_root, reader="run_files")
    assert tw_off.rows_for("2330", DAY)[0].market is None
    res = _run(tw_store, tw_off)
    assert res.outcome == "fail"
    assert read_reconciled_rows(tw_store, "2330", DAY) == []


@pytest.mark.parametrize(
    "meta",
    [
        {"symbol": 6488, "venue": "TWSE"},
        {"normalized_row": {"symbol": 6488, "market": "TWSE"}},
        {"symbol": True, "venue": "TWSE"},
        {"normalized_row": {"symbol_canonical": "2330.TWSE", "trade_date": "2026-11-09"}},
        {"symbol": "2330.TWSE", "date": "2026-11-09"},
        {"venue": "TWSE", "date": "2026-11-09"},
        {"symbol": "2330.TWSE", "event_time": "2026-11-09T06:30:00Z"},
        {"symbol": "2330.TWSE", "event_time": "2026-11-09T17:00:00Z"},
        {
            "normalized_row": {
                **{k: v for k, v in _quote("2330.TWSE", volume=REGULAR + sum(CATS.values())).items() if k != "date"},
                "market": "TW",
                "event_time": "2026-11-09T06:30:00Z",
            }
        },
        {
            "normalized_row": {
                **{k: v for k, v in _quote("2330.TWSE", volume=REGULAR + sum(CATS.values())).items() if k != "date"},
                "market": "TW",
                "event_time": "2026-11-09T17:00:00Z",
            }
        },
        {"symbol": "6488", "normalized_row": {"venue": "TWSE", "date": DAY}},
        {"normalized_row": {"symbol_canonical": "2330.TWSE", "session_date": "2026-11-09", "market": "TWSE"}},
        {"date": "2026-11-09", "normalized_row": {"symbol_canonical": "2330.TWSE"}},
        {"normalized_row": {"symbol_canonical": "2330.TWSE", "trade_date": 20261109}},
        {
            "normalized_row": {
                **{k: v for k, v in _quote("2330.TWSE", volume=REGULAR + sum(CATS.values())).items() if k != "date"},
                "market": "TW",
                "as_of_date": "2026-11-09",
            }
        },
        {"symbol": "2330.TWSE", "as_of_date": "2026-11-09"},
        {"as_of_date": "2026-11-09", "normalized_row": {"symbol_canonical": "2330.TWSE"}},
        {"normalized_row": {"symbol_canonical": "2330.TWSE", "as_of_date": 20261109}},
    ],
)
def test_numeric_foreign_symbol_and_other_date_metadata_never_lend_market(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, meta: dict[str, object]
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    vol = REGULAR + sum(CATS.values())
    off_root = _write_run_files(
        tmp_path / "off",
        [_line(_quote("2330", volume=vol), **meta)],
        components=_twse_components("2330"),
    )
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    rows = official.rows_for("2330", DAY)
    assert len(rows) == 1
    assert rows[0].market is None
    assert rows[0].market_claims == ()

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"fail": 1}

    res = _run(store, official)
    assert res.outcome == "fail"
    assert any(
        v.get("reason") == "volume_basis_unavailable"
        and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
        for v in res.violations
    )
    assert read_reconciled_rows(store, "2330", DAY) == []

    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    readmit = readmit_after_refetch(store, official, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert readmit.outcome == "fail"
    assert any(
        v.get("reason") == "volume_basis_unavailable"
        and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
        for v in readmit.violations
    )
    assert read_reconciled_rows(store, "2330", DAY) == []


@pytest.mark.parametrize(
    "meta",
    [
        {"normalized_row": {"symbol_canonical": "2330.TWSE", "trade_date": DAY}},
        {"symbol": "2330.TWSE", "date": DAY},
        {"symbol": 2330, "venue": "TWSE", "date": DAY},
        {"symbol": "2330.TWSE", "event_time": f"{DAY}T06:30:00Z"},
        {
            "normalized_row": {
                **{k: v for k, v in _quote("2330.TWSE", volume=REGULAR + sum(CATS.values())).items() if k != "date"},
                "market": "TW",
                "as_of_date": DAY,
            }
        },
        {"symbol": "2330.TWSE", "as_of_date": DAY},
    ],
)
def test_same_day_legal_aliases_and_same_stock_numeric_symbol_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, meta: dict[str, object]
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    vol = REGULAR + sum(CATS.values())
    off_root = _write_run_files(
        tmp_path / "off",
        [_line(_quote("2330", volume=vol), **meta)],
        components=_twse_components("2330"),
    )
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    rows = official.rows_for("2330", DAY)
    assert len(rows) == 1
    assert rows[0].market == "TWSE"

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"pass": 1}

    res = _run(store, official)
    assert res.outcome == "pass"
    assert res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
    assert len(read_reconciled_rows(store, "2330", DAY)) == 271

    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(q_store, official).outcome == "fail"
    later = NOW + timedelta(hours=1)
    readmit = readmit_after_refetch(
        q_store, official, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: later
    )
    assert readmit.outcome == "pass"
    assert len(read_reconciled_rows(q_store, "2330", DAY)) == 271


@pytest.mark.parametrize("reader", ["run_files", "daily_bars"])
@pytest.mark.parametrize(
    "off_symbol,comp_market,expected_market",
    [
        ("2330.TWSE", "TSE", "TWSE"),
        ("2330.TPEX", "OTC", "TPEX"),
        ("2330.TPEX", "GRETAI", "TPEX"),
        ("2330.TPEX", "TWO", "TPEX"),
        ("2330.TPEX", "GTSM", "TPEX"),
        ("2330.TWSE", "TWSE", "TWSE"),
        ("2330.TPEX", "TPEX", "TPEX"),
    ],
)
def test_component_markets_write_canonical_names_for_hosted_day_rows_and_reuse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reader: str,
    off_symbol: str,
    comp_market: str,
    expected_market: str,
) -> None:
    from acceptance import intraday_hosted as hosted
    from acceptance.test_intraday_hosted import add_day

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", reader)
    vol = REGULAR + sum(CATS.values())
    comps = _twse_components("2330", market=comp_market)
    off_root = tmp_path / "off"
    if reader == "run_files":
        _write_run_files(off_root, [_line(_quote(off_symbol, volume=vol))], components=comps)
    else:
        _write_daily_bars(off_root, [_quote(off_symbol, volume=vol)], components=comps)
    official = OfficialDaily.from_snapshot(off_root, reader=reader, session_date=DAY, symbols=["2330"])
    expected_refs = {c.category: dict(c.ref) for c in official.components_for("2330", DAY)}

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    assert add_day(store, "2330", DAY).outcome == "pass"

    t_run = NOW + timedelta(hours=1)
    res = reconcile_symbol_day(store, official, "2330", DAY, CFG, clock=lambda: t_run)
    assert res.outcome == "pass"
    rec = read_record(store, "2330", DAY)
    assert rec is not None and rec["replication_eligible"] is True
    written_comps = rec["source_refs"]["volume_basis"]["components"]
    assert len(written_comps) == len(CATS)
    assert all(c["market"] == expected_market for c in written_comps)
    assert {c["category"]: c["ref"] for c in written_comps} == expected_refs

    t_check = NOW + timedelta(hours=2)
    assert len(hosted.day_rows(store, "2330", DAY, now=t_check)) == 271

    # Unchanged rerun keeps timestamps and still passes hosted.day_rows.
    t_reuse = NOW + timedelta(hours=3)
    res_reuse = reconcile_symbol_day(store, official, "2330", DAY, CFG, clock=lambda: t_reuse)
    assert res_reuse.outcome == "pass" and res_reuse.unchanged
    assert res_reuse.reconciled_at == res.reconciled_at
    assert len(hosted.day_rows(store, "2330", DAY, now=t_reuse)) == 271

    # Legacy alias sidecar fails hosted check and auto-refreshes back to canonical market with preserved ref.
    if comp_market != expected_market:
        rec_path = store.root / "normalized" / "tw_price_1m_reconciled" / DAY / "2330.json"
        legacy = json.loads(rec_path.read_text(encoding="utf-8"))
        for c in legacy["source_refs"]["volume_basis"]["components"]:
            c["market"] = comp_market
        rec_path.write_text(json.dumps(legacy), encoding="utf-8")
        with pytest.raises(hosted.Unproven, match="component_market_unbound_or_mismatch"):
            hosted.day_rows(store, "2330", DAY, now=t_reuse)

        t_refresh = NOW + timedelta(hours=4)
        res_refresh = reconcile_symbol_day(store, official, "2330", DAY, CFG, clock=lambda: t_refresh)
        assert res_refresh.outcome == "pass" and not res_refresh.unchanged
        assert res_refresh.reconciled_at == "2026-11-10T13:00:00Z"
        refreshed = read_record(store, "2330", DAY)
        assert refreshed is not None
        assert all(c["market"] == expected_market for c in refreshed["source_refs"]["volume_basis"]["components"])
        assert {c["category"]: c["ref"] for c in refreshed["source_refs"]["volume_basis"]["components"]} == expected_refs
        assert len(hosted.day_rows(store, "2330", DAY, now=t_refresh)) == 271

        # Updating component source from alias to canonical changes ref line_sha256 and refreshes record.
        comp_file = off_root / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl"
        comp_file.write_text(
            "".join(json.dumps(c) + "\n" for c in _twse_components("2330", market=expected_market)),
            encoding="utf-8",
        )
        official2 = OfficialDaily.from_snapshot(off_root, reader=reader, session_date=DAY, symbols=["2330"])
        expected_refs2 = {c.category: dict(c.ref) for c in official2.components_for("2330", DAY)}
        assert expected_refs2 != expected_refs
        t_ref_change = NOW + timedelta(hours=5)
        res_ref_change = reconcile_symbol_day(store, official2, "2330", DAY, CFG, clock=lambda: t_ref_change)
        assert res_ref_change.outcome == "pass" and not res_ref_change.unchanged
        rec2 = read_record(store, "2330", DAY)
        assert rec2 is not None
        assert all(c["market"] == expected_market for c in rec2["source_refs"]["volume_basis"]["components"])
        assert {c["category"]: c["ref"] for c in rec2["source_refs"]["volume_basis"]["components"]} == expected_refs2
        assert len(hosted.day_rows(store, "2330", DAY, now=t_ref_change)) == 271


@pytest.mark.parametrize("reader", ["run_files", "daily_bars"])
@pytest.mark.parametrize(
    "off_symbol,comp_market,expected_market",
    [
        ("2330.TWSE", "TSE", "TWSE"),
        ("2330.TPEX", "OTC", "TPEX"),
        ("2330.TPEX", "GRETAI", "TPEX"),
        ("2330.TPEX", "TWO", "TPEX"),
        ("2330.TPEX", "GTSM", "TPEX"),
    ],
)
def test_component_markets_write_canonical_names_on_readmit_and_reuse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reader: str,
    off_symbol: str,
    comp_market: str,
    expected_market: str,
) -> None:
    from acceptance.test_intraday_hosted import add_day

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", reader)
    vol = REGULAR + sum(CATS.values())
    comps = _twse_components("2330", market=comp_market)
    off_root = tmp_path / "off"
    if reader == "run_files":
        _write_run_files(off_root, [_line(_quote(off_symbol, volume=vol))], components=comps)
    else:
        _write_daily_bars(off_root, [_quote(off_symbol, volume=vol)], components=comps)
    official = OfficialDaily.from_snapshot(off_root, reader=reader, session_date=DAY, symbols=["2330"])
    expected_refs = {c.category: dict(c.ref) for c in official.components_for("2330", DAY)}

    store = _store(tmp_path / "minutes")
    assert add_day(store, "2330", DAY, quarantine=True).outcome == "fail"
    t_readmit = NOW + timedelta(hours=1)
    readmit = readmit_after_refetch(
        store, official, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: t_readmit
    )
    assert readmit.outcome == "pass"
    rec = read_record(store, "2330", DAY)
    assert rec is not None and rec["kind"] == "readmitted" and rec["replication_eligible"] is True
    written_comps = rec["source_refs"]["volume_basis"]["components"]
    assert all(c["market"] == expected_market for c in written_comps)
    assert {c["category"]: c["ref"] for c in written_comps} == expected_refs
    assert len(read_reconciled_rows(store, "2330", DAY)) == 271

    t_reuse = NOW + timedelta(hours=2)
    res_reuse = reconcile_symbol_day(store, official, "2330", DAY, CFG, clock=lambda: t_reuse)
    assert res_reuse.outcome == "pass" and res_reuse.unchanged
    assert res_reuse.reconciled_at == readmit.reconciled_at

    # Mutate sidecar back to legacy raw alias and verify reuse refreshes to canonical market.
    rec_path = store.root / "normalized" / "tw_price_1m_reconciled" / DAY / "2330.json"
    legacy = json.loads(rec_path.read_text(encoding="utf-8"))
    for c in legacy["source_refs"]["volume_basis"]["components"]:
        c["market"] = comp_market
    rec_path.write_text(json.dumps(legacy), encoding="utf-8")

    t_refresh = NOW + timedelta(hours=3)
    res_refresh = reconcile_symbol_day(store, official, "2330", DAY, CFG, clock=lambda: t_refresh)
    assert res_refresh.outcome == "pass" and not res_refresh.unchanged
    refreshed = read_record(store, "2330", DAY)
    assert refreshed is not None and refreshed["kind"] == "readmitted"
    assert all(c["market"] == expected_market for c in refreshed["source_refs"]["volume_basis"]["components"])
    assert {c["category"]: c["ref"] for c in refreshed["source_refs"]["volume_basis"]["components"]} == expected_refs
    assert len(read_reconciled_rows(store, "2330", DAY)) == 271


@pytest.mark.parametrize("as_of_day,should_pass", [("2026-11-09", False), (DAY, True)])
def test_as_of_date_cross_day_matches_daily_bars_write_records_and_same_day_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, as_of_day: str, should_pass: bool
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    vol = REGULAR + sum(CATS.values())
    norm = {k: v for k, v in {**_quote("2330.TWSE", volume=vol), "market": "TW"}.items() if k != "date"}
    norm["as_of_date"] = as_of_day
    line = _line(_quote("2330", volume=vol), normalized_row=norm)
    off_root = _write_run_files(tmp_path / "off", [line], components=_twse_components("2330"))

    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [SimpleNamespace(source_id="s", metadata=json.loads(line)["metadata"])],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [as_of_day]
    if not should_pass:
        assert (bars_root / "daily_bars" / f"date={DAY}").exists() is False

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    rows = official.rows_for("2330", DAY)
    assert len(rows) == 1
    assert rows[0].market == ("TWSE" if should_pass else None)

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == ({"pass": 1} if should_pass else {"fail": 1})

    res = _run(store, official)
    assert res.outcome == ("pass" if should_pass else "fail")
    if should_pass:
        assert res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
        assert len(read_reconciled_rows(store, "2330", DAY)) == 271
    else:
        assert any(
            v.get("reason") == "volume_basis_unavailable"
            and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
            for v in res.violations
        )
        assert read_reconciled_rows(store, "2330", DAY) == []

    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(q_store, official).outcome == "fail"
    later = NOW + timedelta(hours=1)
    readmit = readmit_after_refetch(
        q_store, official, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: later
    )
    assert readmit.outcome == ("pass" if should_pass else "fail")
    assert len(read_reconciled_rows(q_store, "2330", DAY)) == (271 if should_pass else 0)

    if should_pass:
        (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
        (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
            "".join(json.dumps(c) + "\n" for c in _twse_components("2330")),
            encoding="utf-8",
        )
        monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
        db_official = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
        assert db_official.rows_for("2330", DAY)[0].market == "TWSE"
        db_store = _store(tmp_path / "db_minutes")
        db_store.put_symbol_day("2330", DAY, _bars())
        assert _run(db_store, db_official).outcome == "pass"
        assert len(read_reconciled_rows(db_store, "2330", DAY)) == 271


def _evidence_meta(kind: str, avail_ts: str, vol: int) -> dict[str, object]:
    if kind == "norm":
        return {"normalized_row": {**_quote("2330.TWSE", volume=vol, available_time=avail_ts), "market": "TW"}}
    if kind == "meta":
        return {"venue": "TWSE", "available_time": avail_ts}
    return {"available_time": avail_ts, "normalized_row": {"symbol_canonical": "2330.TWSE", "date": DAY}}


@pytest.mark.parametrize("kind", ["norm", "meta", "meta_enclosing_norm"])
def test_adopted_market_evidence_available_time_gates_initial_readmit_and_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    vol = REGULAR + sum(CATS.values())
    late_ts = f"{DAY}T11:00:00Z"
    line = _line(_quote("2330", volume=vol), **_evidence_meta(kind, late_ts, vol))
    off_root = _write_run_files(tmp_path / "off", [line], components=_twse_components("2330"))

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    row = official.rows_for("2330", DAY)[0]
    assert row.market == "TWSE"
    assert row.available_at == datetime(2026, 11, 10, 11, 0, tzinfo=timezone.utc)

    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars())
    res_0900 = reconcile_symbol_day(store, official, "2330", DAY, CFG, clock=lambda: NOW)
    assert res_0900.outcome == "pending_official"
    assert res_0900.reason == "official_row_not_yet_available"
    assert res_0900.official_available_at == late_ts
    assert read_reconciled_rows(store, "2330", DAY) == []

    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    early_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_off", [_line(_quote("2330.TWSE", volume=vol))], components=_twse_components("2330")),
        reader="run_files",
    )
    assert _run(q_store, early_off).outcome == "fail"
    t_1000 = NOW + timedelta(hours=1)
    fresh = _bars(fetched=f"{DAY}T09:30:00Z")
    readmit_1000 = readmit_after_refetch(q_store, official, "2330", DAY, fresh, CFG, clock=lambda: t_1000)
    assert readmit_1000.outcome == "pending_official"
    assert readmit_1000.reason == "official_row_not_yet_available"
    assert readmit_1000.official_available_at == late_ts
    assert read_reconciled_rows(q_store, "2330", DAY) == []

    t_1200 = NOW + timedelta(hours=3)
    res_1200 = reconcile_symbol_day(store, official, "2330", DAY, CFG, clock=lambda: t_1200)
    assert res_1200.outcome == "pass"
    assert res_1200.official_available_at == late_ts
    assert res_1200.reconciled_at == "2026-11-10T12:00:00Z"
    assert res_1200.bar_availability_ts == "2026-11-10T12:00:00Z"
    assert res_1200.source_refs["official"]["line_sha256"] == row.ref["line_sha256"]
    assert res_1200.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
    rows_1200 = read_reconciled_rows(store, "2330", DAY)
    assert len(rows_1200) == 271 and all(r["bar_availability_ts"] == "2026-11-10T12:00:00Z" for r in rows_1200)

    readmit_1200 = readmit_after_refetch(q_store, official, "2330", DAY, fresh, CFG, clock=lambda: t_1200)
    assert readmit_1200.outcome == "pass"
    assert readmit_1200.official_available_at == late_ts
    assert readmit_1200.reconciled_at == "2026-11-10T12:00:00Z"
    assert readmit_1200.bar_availability_ts == "2026-11-10T12:00:00Z"
    assert readmit_1200.source_refs["official"]["line_sha256"] == row.ref["line_sha256"]
    assert len(read_reconciled_rows(q_store, "2330", DAY)) == 271

    # Future 2099 evidence holds read-only report pending with zero writes (matching daily_bars for norm).
    fut_line = _line(_quote("2330", volume=vol), **_evidence_meta(kind, "2099-01-01T06:30:00Z", vol))
    fut_root = _write_run_files(tmp_path / "fut_off", [fut_line], components=_twse_components("2330"))
    rep_store_root = tmp_path / "rep_min"
    _store(rep_store_root).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_store_root, fut_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

    if kind == "norm":
        bars_root = tmp_path / "bars"
        dbs = DailyBarsStore(bars_root)
        dbs.write_records([SimpleNamespace(source_id="s", metadata=json.loads(line)["metadata"])], ingest_run_id="run")
        (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
        (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
            "".join(json.dumps(c) + "\n" for c in _twse_components("2330")),
            encoding="utf-8",
        )
        db_official = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
        assert db_official.rows_for("2330", DAY)[0].available_at == row.available_at
        db_store = _store(tmp_path / "db_min")
        db_store.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(db_store, db_official, "2330", DAY, CFG, clock=lambda: NOW).outcome == "pending_official"

        # Malformed norm available_time fails closed; foreign/other-day future norm does not contaminate 2330.TWSE.
        bad_root = _write_run_files(
            tmp_path / "bad_norm",
            [_line(_quote("2330", volume=vol), **_evidence_meta("norm", "not-a-timestamp", vol))],
            components=_twse_components("2330"),
        )
        bad_off = OfficialDaily.from_snapshot(bad_root, reader="run_files")
        assert bad_off.rows_for("2330", DAY)[0].available_at is None
        bad_store = _store(tmp_path / "bad_min")
        bad_store.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(bad_store, bad_off, "2330", DAY, CFG, clock=lambda: t_1200).outcome == "pending_official"

        for foreign_meta in (
            {"normalized_row": {**_quote("6488.TWSE", volume=vol, available_time="2099-01-01T06:30:00Z"), "market": "TW"}},
            {"normalized_row": {**{k: v for k, v in _quote("2330.TWSE", volume=vol, available_time="2099-01-01T06:30:00Z").items() if k != "date"}, "as_of_date": "2026-11-09"}},
        ):
            clean_root = _write_run_files(
                tmp_path / f"clean_{len(foreign_meta['normalized_row'])}",
                [_line(_quote("2330.TWSE", volume=vol), **foreign_meta)],
                components=_twse_components("2330"),
            )
            clean_off = OfficialDaily.from_snapshot(clean_root, reader="run_files")
            assert clean_off.rows_for("2330", DAY)[0].available_at == datetime(2026, 11, 10, 6, 30, tzinfo=timezone.utc)


def test_adopted_market_evidence_later_available_time_invalidates_prior_pass_and_readmitted_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    vol = REGULAR + sum(CATS.values())
    off_root = _write_run_files(
        tmp_path / "off",
        [_line(_quote("2330", volume=vol), **_evidence_meta("norm", f"{DAY}T06:30:00Z", vol))],
        components=_twse_components("2330"),
    )
    official_early = OfficialDaily.from_snapshot(off_root, reader="run_files")

    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars())
    res_0900 = reconcile_symbol_day(store, official_early, "2330", DAY, CFG, clock=lambda: NOW)
    assert res_0900.outcome == "pass"
    assert len(read_reconciled_rows(store, "2330", DAY)) == 271

    late_ts = f"{DAY}T11:00:00Z"
    late_off_root = _write_run_files(
        tmp_path / "late_off",
        [_line(_quote("2330", volume=vol), **_evidence_meta("norm", late_ts, vol))],
        components=_twse_components("2330"),
    )
    official_late = OfficialDaily.from_snapshot(late_off_root, reader="run_files")
    new_sha = official_late.rows_for("2330", DAY)[0].ref["line_sha256"]

    t_1000 = NOW + timedelta(hours=1)
    t_1200 = NOW + timedelta(hours=3)
    t_1300 = NOW + timedelta(hours=4)

    res_1000 = reconcile_symbol_day(store, official_late, "2330", DAY, CFG, clock=lambda: t_1000)
    assert res_1000.outcome == "pending_official"
    assert res_1000.reason == "official_row_not_yet_available"
    assert read_reconciled_rows(store, "2330", DAY) == []

    res_1200 = reconcile_symbol_day(store, official_late, "2330", DAY, CFG, clock=lambda: t_1200)
    assert res_1200.outcome == "pass" and res_1200.unchanged is False
    assert res_1200.official_available_at == late_ts
    assert res_1200.reconciled_at == "2026-11-10T12:00:00Z"
    assert res_1200.bar_availability_ts == "2026-11-10T12:00:00Z"
    assert res_1200.source_refs["official"]["line_sha256"] == new_sha
    assert res_1200.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
    rows_1200 = read_reconciled_rows(store, "2330", DAY)
    assert len(rows_1200) == 271 and all(r["bar_availability_ts"] == "2026-11-10T12:00:00Z" for r in rows_1200)

    res_1300 = reconcile_symbol_day(store, official_late, "2330", DAY, CFG, clock=lambda: t_1300)
    assert res_1300.outcome == "pass" and res_1300.unchanged is True
    assert res_1300.reconciled_at == "2026-11-10T12:00:00Z"

    # Direct jump from 09:00Z pass to 12:00Z rerun after norm.available_time moves to 11:00Z.
    direct_store = _store(tmp_path / "direct_minutes")
    direct_store.put_symbol_day("2330", DAY, _bars())
    assert reconcile_symbol_day(direct_store, official_early, "2330", DAY, CFG, clock=lambda: NOW).outcome == "pass"
    direct_1200 = reconcile_symbol_day(direct_store, official_late, "2330", DAY, CFG, clock=lambda: t_1200)
    assert direct_1200.outcome == "pass" and direct_1200.unchanged is False
    assert direct_1200.official_available_at == late_ts
    assert direct_1200.reconciled_at == "2026-11-10T12:00:00Z"
    assert direct_1200.source_refs["official"]["line_sha256"] == new_sha

    # Readmitted path: 09:45Z pass -> 10:00Z withheld pending -> 12:00Z pass with updated refs & timestamps.
    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(q_store, official_early).outcome == "fail"
    t_0945 = NOW + timedelta(minutes=45)
    r_0945 = readmit_after_refetch(
        q_store, official_early, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: t_0945
    )
    assert r_0945.outcome == "pass"

    q_1000 = reconcile_symbol_day(q_store, official_late, "2330", DAY, CFG, clock=lambda: t_1000)
    assert q_1000.outcome == "pending_official"
    assert read_reconciled_rows(q_store, "2330", DAY) == []
    withheld_rec = read_record(q_store, "2330", DAY)
    assert withheld_rec is not None and withheld_rec.get("withheld") is True

    q_1200 = reconcile_symbol_day(q_store, official_late, "2330", DAY, CFG, clock=lambda: t_1200)
    assert q_1200.outcome == "pass" and q_1200.unchanged is False
    assert q_1200.official_available_at == late_ts
    assert q_1200.reconciled_at == "2026-11-10T12:00:00Z"
    assert q_1200.bar_availability_ts == "2026-11-10T12:00:00Z"
    assert q_1200.source_refs["official"]["line_sha256"] == new_sha
    readmit_rec = read_record(q_store, "2330", DAY)
    assert readmit_rec is not None and readmit_rec["kind"] == "readmitted" and not readmit_rec.get("withheld")
    assert len(read_reconciled_rows(q_store, "2330", DAY)) == 271


@pytest.mark.parametrize("venues", [("TWSE", "TPEx"), ("TPEx", "TWSE")])
@pytest.mark.parametrize("norm_has_outer_event_time", [False, True])
def test_self_identified_normalized_row_under_outer_event_time_detects_conflict_across_all_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    venues: tuple[str, str],
    norm_has_outer_event_time: bool,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    outer_event_time = "2026-11-11T06:30:00Z"
    lines: list[str] = []
    for venue in venues:
        norm = _quote("2330", symbol_canonical=f"2330.{venue.upper()}", venue=venue, market="TW")
        if norm_has_outer_event_time:
            norm["event_time"] = outer_event_time
        lines.append(_line(_quote("2330"), normalized_row=norm, event_time=outer_event_time))

    off_root = _write_run_files(tmp_path / "off", lines)
    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [SimpleNamespace(source_id="s", metadata=json.loads(line)["metadata"]) for line in lines],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [DAY]
    assert write_res["rows"] == 2

    db_official = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_store = _store(tmp_path / "db_minutes")
    db_store.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_store, db_official)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(db_store, "2330", DAY) == []

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    rows = official.rows_for("2330", DAY)
    assert [r.market for r in rows] == [v.upper() for v in venues]

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["non_pass"][0]["reason"] == "conflicting_official_markets"

    res = _run(store, official)
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_markets"
    assert res.official["markets"] == ["TPEX", "TWSE"]
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(store, "2330", DAY) == []

    later = NOW + timedelta(hours=1)
    readmit = readmit_after_refetch(
        store, official, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: later
    )
    assert readmit.outcome == "official_row_conflict"
    assert readmit.reason == "conflicting_official_markets"
    assert read_reconciled_rows(store, "2330", DAY) == []

    # Prior pass and prior readmitted records must also quarantine on conflict rerun.
    early_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_off", [_line(_quote("2330.TWSE"))]),
        reader="run_files",
    )
    pass_store = _store(tmp_path / "pass_minutes")
    pass_store.put_symbol_day("2330", DAY, _bars())
    assert _run(pass_store, early_off).outcome == "pass"
    pass_rerun = _run(pass_store, official)
    assert pass_rerun.outcome == "official_row_conflict"
    assert pass_rerun.reason == "conflicting_official_markets"
    assert read_reconciled_rows(pass_store, "2330", DAY) == []

    readmit_store = _store(tmp_path / "readmit_minutes")
    readmit_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(readmit_store, early_off).outcome == "fail"
    assert readmit_after_refetch(
        readmit_store, early_off, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: later
    ).outcome == "pass"
    readmit_rerun = _run(readmit_store, official)
    assert readmit_rerun.outcome == "official_row_conflict"
    assert readmit_rerun.reason == "conflicting_official_markets"
    assert read_reconciled_rows(readmit_store, "2330", DAY) == []


def test_self_identified_normalized_row_under_outer_event_time_enforces_available_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    future_ts = "2099-01-01T06:30:00Z"
    line = _line(
        _quote("2330"),
        normalized_row=_quote(
            "2330", symbol_canonical="2330.TWSE", venue="TWSE", market="TW", available_time=future_ts
        ),
        event_time="2026-11-11T06:30:00Z",
    )
    off_root = _write_run_files(tmp_path / "off", [line])

    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    assert dbs.write_records(
        [SimpleNamespace(source_id="s", metadata=json.loads(line)["metadata"])],
        ingest_run_id="run",
    )["days_written"] == [DAY]
    db_official = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_store = _store(tmp_path / "db_minutes")
    db_store.put_symbol_day("2330", DAY, _bars())
    assert reconcile_symbol_day(db_store, db_official, "2330", DAY, CFG, clock=lambda: NOW).outcome == "pending_official"

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    row = official.rows_for("2330", DAY)[0]
    assert row.market == "TWSE"
    assert row.available_at == datetime(2099, 1, 1, 6, 30, tzinfo=timezone.utc)

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

    res = reconcile_symbol_day(store, official, "2330", DAY, CFG, clock=lambda: NOW)
    assert res.outcome == "pending_official"
    assert res.reason == "official_row_not_yet_available"
    assert read_reconciled_rows(store, "2330", DAY) == []

    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    early_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_off", [_line(_quote("2330.TWSE"))]),
        reader="run_files",
    )
    assert _run(q_store, early_off).outcome == "fail"
    later = NOW + timedelta(hours=1)
    readmit = readmit_after_refetch(
        q_store, official, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: later
    )
    assert readmit.outcome == "pending_official"
    assert readmit.reason == "official_row_not_yet_available"
    assert read_reconciled_rows(q_store, "2330", DAY) == []

    pass_store = _store(tmp_path / "pass_minutes")
    pass_store.put_symbol_day("2330", DAY, _bars())
    assert reconcile_symbol_day(pass_store, early_off, "2330", DAY, CFG, clock=lambda: NOW).outcome == "pass"
    pass_rerun = reconcile_symbol_day(pass_store, official, "2330", DAY, CFG, clock=lambda: later)
    assert pass_rerun.outcome == "pending_official"
    assert read_reconciled_rows(pass_store, "2330", DAY) == []

    readmit_pass_store = _store(tmp_path / "readmit_pass_minutes")
    readmit_pass_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(readmit_pass_store, early_off).outcome == "fail"
    assert readmit_after_refetch(
        readmit_pass_store, early_off, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: later
    ).outcome == "pass"
    readmit_rerun = reconcile_symbol_day(
        readmit_pass_store, official, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1)
    )
    assert readmit_rerun.outcome == "pending_official"
    assert read_reconciled_rows(readmit_pass_store, "2330", DAY) == []


@pytest.mark.parametrize(
    "event_ts,expected_day,should_pass",
    [
        ("2026-11-09T17:00:00Z", "2026-11-09", False),
        (f"{DAY}T06:30:00Z", DAY, True),
        (f"{DAY}T17:00:00Z", DAY, True),
    ],
)
def test_event_time_only_trade_date_matches_daily_bars_store_attribution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    event_ts: str,
    expected_day: str,
    should_pass: bool,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    vol = REGULAR + sum(CATS.values())
    norm = {k: v for k, v in {**_quote("2330.TWSE", volume=vol), "market": "TW"}.items() if k != "date"}
    norm["event_time"] = event_ts
    line = _line(_quote("2330", volume=vol), normalized_row=norm)
    off_root = _write_run_files(tmp_path / "off", [line], components=_twse_components("2330"))

    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [SimpleNamespace(source_id="s", metadata=json.loads(line)["metadata"])],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [expected_day]
    if not should_pass:
        assert (bars_root / "daily_bars" / f"date={DAY}").exists() is False

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    rows = official.rows_for("2330", DAY)
    assert len(rows) == 1
    assert rows[0].market == ("TWSE" if should_pass else None)

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == ({"pass": 1} if should_pass else {"fail": 1})

    res = _run(store, official)
    assert res.outcome == ("pass" if should_pass else "fail")
    if should_pass:
        assert res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
        assert len(read_reconciled_rows(store, "2330", DAY)) == 271
    else:
        assert any(
            v.get("reason") == "volume_basis_unavailable"
            and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
            for v in res.violations
        )
        assert read_reconciled_rows(store, "2330", DAY) == []

    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(q_store, official).outcome == "fail"
    later = NOW + timedelta(hours=1)
    readmit = readmit_after_refetch(
        q_store, official, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: later
    )
    assert readmit.outcome == ("pass" if should_pass else "fail")
    assert len(read_reconciled_rows(q_store, "2330", DAY)) == (271 if should_pass else 0)

    if should_pass:
        (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
        (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
            "".join(json.dumps(c) + "\n" for c in _twse_components("2330")),
            encoding="utf-8",
        )
        monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
        db_official = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
        assert db_official.rows_for("2330", DAY)[0].market == "TWSE"
        db_store = _store(tmp_path / "db_minutes")
        db_store.put_symbol_day("2330", DAY, _bars())
        assert _run(db_store, db_official).outcome == "pass"
        assert len(read_reconciled_rows(db_store, "2330", DAY)) == 271


def test_event_time_only_same_day_conflict_rejects_across_daily_bars_and_run_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    lines = []
    for venue in ("TWSE", "TPEx"):
        norm = {k: v for k, v in _quote("2330", symbol_canonical=f"2330.{venue.upper()}", venue=venue, market="TW").items() if k != "date"}
        norm["event_time"] = f"{DAY}T17:00:00Z"
        lines.append(_line(_quote("2330"), normalized_row=norm))

    off_root = _write_run_files(tmp_path / "off", lines)
    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [SimpleNamespace(source_id="s", metadata=json.loads(line)["metadata"]) for line in lines],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [DAY]

    db_official = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_store = _store(tmp_path / "db_minutes")
    db_store.put_symbol_day("2330", DAY, _bars())
    assert _run(db_store, db_official).outcome == "official_row_conflict"
    assert read_reconciled_rows(db_store, "2330", DAY) == []

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    store = _store(tmp_path / "minutes")
    store.put_symbol_day("2330", DAY, _bars())
    res = _run(store, official)
    assert res.outcome == "official_row_conflict"
    assert res.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(store, "2330", DAY) == []


@pytest.mark.parametrize("meta_sym_key", ["symbol_canonical", "symbol"])
@pytest.mark.parametrize("pair", [("2330.TWSE", "2330.TPEX"), ("2330.TPEX", "2330.TWSE")])
def test_composed_norm_date_and_outer_meta_symbol_conflict_rejects_all_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    meta_sym_key: str,
    pair: tuple[str, str],
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    norm = _quote("2330", market="TW")
    del norm["symbol"]
    lines = [
        _line(_quote("2330"), normalized_row=dict(norm), **{meta_sym_key: s}, event_time="2026-11-11T06:30:00Z")
        for s in pair
    ]
    off_root = _write_run_files(tmp_path / "off", lines)

    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [SimpleNamespace(source_id="s", metadata=json.loads(line)["metadata"]) for line in lines],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [DAY]
    assert write_res["rows"] == 2

    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    db_rep_min = tmp_path / "db_rep_min"
    _store(db_rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    db_rep = report.build_report(db_rep_min, bars_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert db_rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert db_rep["non_pass"][0]["reason"] == "conflicting_official_markets"

    db_official = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_store = _store(tmp_path / "db_minutes")
    db_store.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_store, db_official)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_markets"
    assert read_reconciled_rows(db_store, "2330", DAY) == []

    db_readmit = readmit_after_refetch(db_store, db_official, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert db_readmit.outcome == "official_row_conflict"
    assert db_readmit.reason == "conflicting_official_markets"
    assert read_reconciled_rows(db_store, "2330", DAY) == []

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    expected_markets = ["TWSE" if s.endswith(".TWSE") else "TPEX" for s in pair]
    assert [r.market for r in official.rows_for("2330", DAY)] == expected_markets

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["non_pass"][0]["reason"] == "conflicting_official_markets"

    res = _run(store, official)
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_markets"
    assert res.official["markets"] == ["TPEX", "TWSE"]
    assert len(res.source_refs["official"]) == 2
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(store, "2330", DAY) == []

    readmit = readmit_after_refetch(store, official, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert readmit.outcome == "official_row_conflict"
    assert readmit.reason == "conflicting_official_markets"
    assert read_reconciled_rows(store, "2330", DAY) == []

    early_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_off", [_line(_quote("2330.TWSE"))]),
        reader="run_files",
    )
    pass_store = _store(tmp_path / "pass_minutes")
    pass_store.put_symbol_day("2330", DAY, _bars())
    assert _run(pass_store, early_off).outcome == "pass"
    pass_rerun = _run(pass_store, official)
    assert pass_rerun.outcome == "official_row_conflict"
    assert pass_rerun.reason == "conflicting_official_markets"
    assert read_reconciled_rows(pass_store, "2330", DAY) == []

    readmit_store = _store(tmp_path / "readmit_minutes")
    readmit_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(readmit_store, early_off).outcome == "fail"
    assert readmit_after_refetch(
        readmit_store, early_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later
    ).outcome == "pass"
    readmit_rerun = _run(readmit_store, official)
    assert readmit_rerun.outcome == "official_row_conflict"
    assert readmit_rerun.reason == "conflicting_official_markets"
    assert read_reconciled_rows(readmit_store, "2330", DAY) == []


@pytest.mark.parametrize("meta_sym_key", ["symbol_canonical", "symbol"])
@pytest.mark.parametrize(
    "norm_day,outer_event_time,should_pass",
    [
        (DAY, "2026-11-11T06:30:00Z", True),
        ("2026-11-09", f"{DAY}T06:30:00Z", False),
    ],
)
def test_composed_norm_date_and_outer_meta_symbol_component_bidirectional_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    meta_sym_key: str,
    norm_day: str,
    outer_event_time: str,
    should_pass: bool,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    vol = REGULAR + sum(CATS.values())
    norm = _quote("2330", day=norm_day, volume=vol, market="TW")
    del norm["symbol"]
    line = _line(
        _quote("2330", volume=vol),
        normalized_row=norm,
        **{meta_sym_key: "2330.TWSE"},
        event_time=outer_event_time,
    )
    off_root = _write_run_files(tmp_path / "off", [line], components=_twse_components("2330"))

    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [SimpleNamespace(source_id="s", metadata=json.loads(line)["metadata"])],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [norm_day]
    if not should_pass:
        assert (bars_root / "daily_bars" / f"date={DAY}").exists() is False

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    rows = official.rows_for("2330", DAY)
    assert len(rows) == 1
    assert rows[0].market == ("TWSE" if should_pass else None)

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == ({"pass": 1} if should_pass else {"fail": 1})

    res = _run(store, official)
    assert res.outcome == ("pass" if should_pass else "fail")
    if should_pass:
        assert res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
        assert len(read_reconciled_rows(store, "2330", DAY)) == 271
    else:
        assert any(
            v.get("reason") == "volume_basis_unavailable"
            and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
            for v in res.violations
        )
        assert read_reconciled_rows(store, "2330", DAY) == []

    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(q_store, official).outcome == "fail"
    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    readmit = readmit_after_refetch(q_store, official, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert readmit.outcome == ("pass" if should_pass else "fail")
    assert len(read_reconciled_rows(q_store, "2330", DAY)) == (271 if should_pass else 0)

    if should_pass:
        (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
        (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
            "".join(json.dumps(c) + "\n" for c in _twse_components("2330")),
            encoding="utf-8",
        )
        db_official = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
        assert db_official.rows_for("2330", DAY)[0].market == "TWSE"
        db_store = _store(tmp_path / "db_minutes")
        db_store.put_symbol_day("2330", DAY, _bars())
        db_res = _run(db_store, db_official)
        assert db_res.outcome == "pass"
        assert db_res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
        assert len(read_reconciled_rows(db_store, "2330", DAY)) == 271


def test_composed_norm_meta_available_time_and_foreign_symbol_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    # 1. Future norm.available_time in composed (norm date + meta symbol_canonical) holds pending across all paths.
    future_norm = _quote("2330", market="TW", available_time="2099-01-01T06:30:00Z")
    del future_norm["symbol"]
    fut_line = _line(
        _quote("2330"),
        normalized_row=future_norm,
        symbol_canonical="2330.TWSE",
        event_time="2026-11-11T06:30:00Z",
    )
    fut_root = _write_run_files(tmp_path / "fut_off", [fut_line])

    bars_root = tmp_path / "fut_bars"
    dbs = DailyBarsStore(bars_root)
    assert dbs.write_records(
        [SimpleNamespace(source_id="s", metadata=json.loads(fut_line)["metadata"])],
        ingest_run_id="run",
    )["days_written"] == [DAY]
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_min = _store(tmp_path / "fut_db_min")
    db_min.put_symbol_day("2330", DAY, _bars())
    assert reconcile_symbol_day(db_min, db_off, "2330", DAY, CFG, clock=lambda: NOW).outcome == "pending_official"

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    fut_off = OfficialDaily.from_snapshot(fut_root, reader="run_files")
    assert fut_off.rows_for("2330", DAY)[0].market == "TWSE"
    assert fut_off.rows_for("2330", DAY)[0].available_at == datetime(2099, 1, 1, 6, 30, tzinfo=timezone.utc)

    rep_min = tmp_path / "fut_rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, fut_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

    fut_store = _store(tmp_path / "fut_min")
    fut_store.put_symbol_day("2330", DAY, _bars())
    assert reconcile_symbol_day(fut_store, fut_off, "2330", DAY, CFG, clock=lambda: NOW).outcome == "pending_official"

    later = NOW + timedelta(hours=1)
    fresh = _bars(fetched=f"{DAY}T09:30:00Z")
    early_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_off", [_line(_quote("2330.TWSE"))]),
        reader="run_files",
    )
    q_store = _store(tmp_path / "fut_q_min")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(q_store, early_off).outcome == "fail"
    assert readmit_after_refetch(q_store, fut_off, "2330", DAY, fresh, CFG, clock=lambda: later).outcome == "pending_official"
    assert read_reconciled_rows(q_store, "2330", DAY) == []

    pass_store = _store(tmp_path / "fut_pass_min")
    pass_store.put_symbol_day("2330", DAY, _bars())
    assert _run(pass_store, early_off).outcome == "pass"
    assert reconcile_symbol_day(pass_store, fut_off, "2330", DAY, CFG, clock=lambda: later).outcome == "pending_official"
    assert read_reconciled_rows(pass_store, "2330", DAY) == []

    readmit_pass_store = _store(tmp_path / "fut_rp_min")
    readmit_pass_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(readmit_pass_store, early_off).outcome == "fail"
    assert readmit_after_refetch(readmit_pass_store, early_off, "2330", DAY, fresh, CFG, clock=lambda: later).outcome == "pass"
    assert reconcile_symbol_day(
        readmit_pass_store, fut_off, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1)
    ).outcome == "pending_official"
    assert read_reconciled_rows(readmit_pass_store, "2330", DAY) == []

    # 2. Outer meta.available_time=11:00Z constrains composed norm/meta identity until 11:00Z, then passes at 12:00Z.
    late_ts = f"{DAY}T11:00:00Z"
    meta_norm = _quote("2330", market="TW")
    del meta_norm["symbol"]
    meta_line = _line(
        _quote("2330"),
        normalized_row=meta_norm,
        symbol_canonical="2330.TWSE",
        event_time="2026-11-11T06:30:00Z",
        available_time=late_ts,
    )
    meta_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "meta_off", [meta_line]), reader="run_files")
    assert meta_off.rows_for("2330", DAY)[0].available_at == datetime(2026, 11, 10, 11, 0, tzinfo=timezone.utc)
    m_store = _store(tmp_path / "meta_min")
    m_store.put_symbol_day("2330", DAY, _bars())
    assert reconcile_symbol_day(m_store, meta_off, "2330", DAY, CFG, clock=lambda: NOW).outcome == "pending_official"
    mq_store = _store(tmp_path / "meta_q_min")
    mq_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(mq_store, early_off).outcome == "fail"
    assert readmit_after_refetch(mq_store, meta_off, "2330", DAY, fresh, CFG, clock=lambda: later).outcome == "pending_official"
    t_1200 = NOW + timedelta(hours=3)
    res_1200 = reconcile_symbol_day(m_store, meta_off, "2330", DAY, CFG, clock=lambda: t_1200)
    assert res_1200.outcome == "pass" and res_1200.official_available_at == late_ts
    assert len(read_reconciled_rows(m_store, "2330", DAY)) == 271

    # 3. Cross-stock guard: norm.symbol=6488 prevents borrowing outer meta.symbol_canonical=2330.TWSE / venue=TWSE.
    vol = REGULAR + sum(CATS.values())
    foreign_norm = _quote("6488", volume=vol, market="TW")
    foreign_line = _line(
        _quote("2330", volume=vol),
        normalized_row=foreign_norm,
        symbol_canonical="2330.TWSE",
        venue="TWSE",
        event_time="2026-11-11T06:30:00Z",
    )
    f_root = _write_run_files(tmp_path / "foreign_off", [foreign_line], components=_twse_components("2330"))
    f_bars = tmp_path / "foreign_bars"
    DailyBarsStore(f_bars).write_records(
        [SimpleNamespace(source_id="s", metadata=json.loads(foreign_line)["metadata"])],
        ingest_run_id="run",
    )
    assert OfficialDaily.from_snapshot(f_bars, reader="daily_bars", session_date=DAY, symbols=["2330"]).rows_for("2330", DAY) == []

    f_off = OfficialDaily.from_snapshot(f_root, reader="run_files")
    assert f_off.rows_for("2330", DAY)[0].market is None
    f_min = tmp_path / "foreign_min"
    f_store = _store(f_min)
    f_store.put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    f_rep = report.build_report(f_min, f_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert f_rep["summary"]["outcome_counts"] == {"fail": 1}
    f_res = _run(f_store, f_off)
    assert f_res.outcome == "fail"
    assert any(
        v.get("reason") == "volume_basis_unavailable"
        and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
        for v in f_res.violations
    )
    assert read_reconciled_rows(f_store, "2330", DAY) == []
    f_readmit = readmit_after_refetch(f_store, f_off, "2330", DAY, fresh, CFG, clock=lambda: later)
    assert f_readmit.outcome == "fail"
    assert read_reconciled_rows(f_store, "2330", DAY) == []


@pytest.mark.parametrize("formal_date_mode", ["norm_event_time", "meta_event_time", "meta_date"])
@pytest.mark.parametrize("pair", [("2330.TWSE", "2330.TPEX"), ("2330.TPEX", "2330.TWSE")])
def test_session_date_does_not_override_formal_date_keys_in_cross_market_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pair: tuple[str, str],
    formal_date_mode: str,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    lines: list[str] = []
    for s in pair:
        norm = {
            k: v
            for k, v in _quote(s, market="TW", session_date="2026-11-09").items()
            if k != "date"
        }
        if formal_date_mode == "norm_event_time":
            norm["event_time"] = f"{DAY}T06:30:00Z"
            lines.append(_line(_quote("2330"), normalized_row=norm))
        elif formal_date_mode == "meta_event_time":
            lines.append(_line(_quote("2330"), normalized_row=norm, event_time=f"{DAY}T06:30:00Z"))
        else:
            lines.append(_line(_quote("2330"), normalized_row=norm, date=DAY))

    off_root = _write_run_files(tmp_path / "off", lines)
    expected_hashes = [hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines]

    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [SimpleNamespace(source_id="s", metadata=json.loads(line)["metadata"]) for line in lines],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [DAY]
    assert write_res["rows"] == 2

    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    db_rep_min = tmp_path / "db_rep_min"
    _store(db_rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    db_rep = report.build_report(db_rep_min, bars_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert db_rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert db_rep["non_pass"][0]["reason"] == "conflicting_official_markets"
    assert db_rep["non_pass"][0]["official"]["markets"] == ["TPEX", "TWSE"]
    assert len(db_rep["non_pass"][0]["source_refs"]["official"]) == 2
    assert all(r["reader"] == "daily_bars" for r in db_rep["non_pass"][0]["source_refs"]["official"])

    db_official = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_store = _store(tmp_path / "db_minutes")
    db_store.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_store, db_official)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_markets"
    assert db_res.official["markets"] == ["TPEX", "TWSE"]
    assert len(db_res.source_refs["official"]) == 2
    assert all(r["reader"] == "daily_bars" for r in db_res.source_refs["official"])
    assert read_reconciled_rows(db_store, "2330", DAY) == []

    db_readmit = readmit_after_refetch(db_store, db_official, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert db_readmit.outcome == "official_row_conflict"
    assert db_readmit.reason == "conflicting_official_markets"
    assert db_readmit.official["markets"] == ["TPEX", "TWSE"]
    assert len(db_readmit.source_refs["official"]) == 2
    assert all(r["reader"] == "daily_bars" for r in db_readmit.source_refs["official"])
    assert read_reconciled_rows(db_store, "2330", DAY) == []

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    expected_markets = ["TWSE" if s.endswith(".TWSE") else "TPEX" for s in pair]
    assert [r.market for r in official.rows_for("2330", DAY)] == expected_markets

    def _assert_run_files_conflict_refs(refs: dict[str, object]) -> None:
        official_refs = refs["official"]
        assert isinstance(official_refs, list) and len(official_refs) == 2
        assert [r["path"] for r in official_refs] == [f"{DAY}/a.jsonl", f"{DAY}/a.jsonl"]
        assert [r["line"] for r in official_refs] == [1, 2]
        assert [r["line_sha256"] for r in official_refs] == expected_hashes

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["non_pass"][0]["reason"] == "conflicting_official_markets"
    assert rep["non_pass"][0]["official"]["markets"] == ["TPEX", "TWSE"]
    _assert_run_files_conflict_refs(rep["non_pass"][0]["source_refs"])

    res = _run(store, official)
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_markets"
    assert res.official["markets"] == ["TPEX", "TWSE"]
    _assert_run_files_conflict_refs(res.source_refs)
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(store, "2330", DAY) == []

    readmit = readmit_after_refetch(store, official, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert readmit.outcome == "official_row_conflict"
    assert readmit.reason == "conflicting_official_markets"
    _assert_run_files_conflict_refs(readmit.source_refs)
    assert read_reconciled_rows(store, "2330", DAY) == []

    early_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_off", [_line(_quote("2330.TWSE"))]),
        reader="run_files",
    )
    pass_store = _store(tmp_path / "pass_minutes")
    pass_store.put_symbol_day("2330", DAY, _bars())
    assert _run(pass_store, early_off).outcome == "pass"
    pass_rerun = _run(pass_store, official)
    assert pass_rerun.outcome == "official_row_conflict"
    assert pass_rerun.reason == "conflicting_official_markets"
    _assert_run_files_conflict_refs(pass_rerun.source_refs)
    assert read_reconciled_rows(pass_store, "2330", DAY) == []

    readmit_store = _store(tmp_path / "readmit_minutes")
    readmit_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(readmit_store, early_off).outcome == "fail"
    assert readmit_after_refetch(
        readmit_store, early_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later
    ).outcome == "pass"
    readmit_rerun = _run(readmit_store, official)
    assert readmit_rerun.outcome == "official_row_conflict"
    assert readmit_rerun.reason == "conflicting_official_markets"
    _assert_run_files_conflict_refs(readmit_rerun.source_refs)
    assert read_reconciled_rows(readmit_store, "2330", DAY) == []


@pytest.mark.parametrize(
    "mode",
    ["norm_event_time_norm_avail", "meta_event_time_norm_avail", "meta_event_time_meta_avail"],
)
def test_session_date_with_formal_event_time_enforces_future_available_time_all_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    future_ts = "2099-01-01T06:30:00Z"
    norm = {
        k: v
        for k, v in _quote("2330.TWSE", market="TW", session_date="2026-11-09").items()
        if k != "date"
    }
    if mode == "norm_event_time_norm_avail":
        norm["event_time"] = f"{DAY}T06:30:00Z"
        norm["available_time"] = future_ts
        line = _line(_quote("2330"), normalized_row=norm)
    elif mode == "meta_event_time_norm_avail":
        norm["available_time"] = future_ts
        line = _line(_quote("2330"), normalized_row=norm, event_time=f"{DAY}T06:30:00Z")
    else:
        line = _line(
            _quote("2330"),
            normalized_row=norm,
            event_time=f"{DAY}T06:30:00Z",
            available_time=future_ts,
        )

    off_root = _write_run_files(tmp_path / "off", [line])
    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    assert dbs.write_records(
        [SimpleNamespace(source_id="s", metadata=json.loads(line)["metadata"])],
        ingest_run_id="run",
    )["days_written"] == [DAY]

    if mode != "meta_event_time_meta_avail":
        db_official = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
        db_store = _store(tmp_path / "db_minutes")
        db_store.put_symbol_day("2330", DAY, _bars())
        db_res = reconcile_symbol_day(db_store, db_official, "2330", DAY, CFG, clock=lambda: NOW)
        assert db_res.outcome == "pending_official"
        assert db_res.reason == "official_row_not_yet_available"
        assert db_res.official_available_at == future_ts
        assert read_reconciled_rows(db_store, "2330", DAY) == []

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    row = official.rows_for("2330", DAY)[0]
    assert row.market == "TWSE"
    assert row.available_at == datetime(2099, 1, 1, 6, 30, tzinfo=timezone.utc)

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

    res = reconcile_symbol_day(store, official, "2330", DAY, CFG, clock=lambda: NOW)
    assert res.outcome == "pending_official"
    assert res.reason == "official_row_not_yet_available"
    assert res.official_available_at == future_ts
    assert read_reconciled_rows(store, "2330", DAY) == []

    early_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_off", [_line(_quote("2330.TWSE"))]),
        reader="run_files",
    )
    later = NOW + timedelta(hours=1)
    fresh = _bars(fetched=f"{DAY}T09:30:00Z")

    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(q_store, early_off).outcome == "fail"
    readmit = readmit_after_refetch(q_store, official, "2330", DAY, fresh, CFG, clock=lambda: later)
    assert readmit.outcome == "pending_official"
    assert readmit.reason == "official_row_not_yet_available"
    assert readmit.official_available_at == future_ts
    assert read_reconciled_rows(q_store, "2330", DAY) == []

    pass_store = _store(tmp_path / "pass_minutes")
    pass_store.put_symbol_day("2330", DAY, _bars())
    assert _run(pass_store, early_off).outcome == "pass"
    pass_rerun = reconcile_symbol_day(pass_store, official, "2330", DAY, CFG, clock=lambda: later)
    assert pass_rerun.outcome == "pending_official"
    assert pass_rerun.reason == "official_row_not_yet_available"
    assert pass_rerun.official_available_at == future_ts
    assert read_reconciled_rows(pass_store, "2330", DAY) == []

    readmit_pass_store = _store(tmp_path / "readmit_pass_minutes")
    readmit_pass_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(readmit_pass_store, early_off).outcome == "fail"
    assert readmit_after_refetch(
        readmit_pass_store, early_off, "2330", DAY, fresh, CFG, clock=lambda: later
    ).outcome == "pass"
    readmit_rerun = reconcile_symbol_day(
        readmit_pass_store, official, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1)
    )
    assert readmit_rerun.outcome == "pending_official"
    assert readmit_rerun.reason == "official_row_not_yet_available"
    assert readmit_rerun.official_available_at == future_ts
    assert read_reconciled_rows(readmit_pass_store, "2330", DAY) == []


@pytest.mark.parametrize(
    "session_day,event_ts,placement,expected_day,should_pass",
    [
        ("2026-11-09", f"{DAY}T06:30:00Z", "norm", DAY, True),
        ("2026-11-09", f"{DAY}T06:30:00Z", "meta", DAY, True),
        (DAY, "2026-11-09T06:30:00Z", "norm", "2026-11-09", False),
        (DAY, "2026-11-09T06:30:00Z", "meta", "2026-11-09", False),
    ],
)
def test_session_date_vs_formal_event_time_bidirectional_components_and_fallback_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_day: str,
    event_ts: str,
    placement: str,
    expected_day: str,
    should_pass: bool,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    vol = REGULAR + sum(CATS.values())
    norm = {
        k: v
        for k, v in _quote("2330.TWSE", volume=vol, market="TW", session_date=session_day).items()
        if k != "date"
    }
    if placement == "norm":
        norm["event_time"] = event_ts
        line = _line(_quote("2330", volume=vol), normalized_row=norm)
    else:
        line = _line(_quote("2330", volume=vol), normalized_row=norm, event_time=event_ts)

    off_root = _write_run_files(tmp_path / "off", [line], components=_twse_components("2330"))
    expected_hash = hashlib.sha256(line.encode("utf-8")).hexdigest()

    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [SimpleNamespace(source_id="s", metadata=json.loads(line)["metadata"])],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [expected_day]
    if not should_pass:
        assert (bars_root / "daily_bars" / f"date={DAY}").exists() is False

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    rows = official.rows_for("2330", DAY)
    assert len(rows) == 1
    assert rows[0].market == ("TWSE" if should_pass else None)

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == ({"pass": 1} if should_pass else {"fail": 1})

    res = _run(store, official)
    assert res.source_refs["official"]["path"] == f"{DAY}/a.jsonl"
    assert res.source_refs["official"]["line"] == 1
    assert res.source_refs["official"]["line_sha256"] == expected_hash

    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(q_store, official).outcome == "fail"
    readmit = readmit_after_refetch(q_store, official, "2330", DAY, fresh_bars, CFG, clock=lambda: later)

    early_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_off", [_line(_quote("2330.TWSE", volume=vol))], components=_twse_components("2330")),
        reader="run_files",
    )
    pass_store = _store(tmp_path / "pass_minutes")
    pass_store.put_symbol_day("2330", DAY, _bars())
    assert _run(pass_store, early_off).outcome == "pass"
    pass_rerun = reconcile_symbol_day(pass_store, official, "2330", DAY, CFG, clock=lambda: later)

    readmit_pass_store = _store(tmp_path / "readmit_pass_minutes")
    readmit_pass_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(readmit_pass_store, early_off).outcome == "fail"
    assert readmit_after_refetch(
        readmit_pass_store, early_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later
    ).outcome == "pass"
    readmit_rerun = reconcile_symbol_day(
        readmit_pass_store, official, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1)
    )

    if should_pass:
        assert res.outcome == "pass"
        assert res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
        assert all(c["market"] == "TWSE" for c in res.source_refs["volume_basis"]["components"])
        assert len(read_reconciled_rows(store, "2330", DAY)) == 271
        assert readmit.outcome == "pass"
        assert len(read_reconciled_rows(q_store, "2330", DAY)) == 271
        assert pass_rerun.outcome == "pass"
        assert len(read_reconciled_rows(pass_store, "2330", DAY)) == 271
        assert readmit_rerun.outcome == "pass"
        assert len(read_reconciled_rows(readmit_pass_store, "2330", DAY)) == 271

        (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
        (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
            "".join(json.dumps(c) + "\n" for c in _twse_components("2330")),
            encoding="utf-8",
        )
        db_official = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
        assert db_official.rows_for("2330", DAY)[0].market == "TWSE"
        db_store = _store(tmp_path / "db_minutes")
        db_store.put_symbol_day("2330", DAY, _bars())
        db_res = _run(db_store, db_official)
        assert db_res.outcome == "pass"
        assert db_res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
        assert len(read_reconciled_rows(db_store, "2330", DAY)) == 271
    else:
        for outcome_res in (res, readmit, pass_rerun, readmit_rerun):
            assert outcome_res.outcome == "fail"
            assert any(
                v.get("reason") == "volume_basis_unavailable"
                and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
                for v in outcome_res.violations
            )
        for reconcile_res in (res, pass_rerun, readmit_rerun):
            assert reconcile_res.source_refs["official"]["line_sha256"] == expected_hash
        for s_store in (store, q_store, pass_store, readmit_pass_store):
            assert read_reconciled_rows(s_store, "2330", DAY) == []


@pytest.mark.parametrize("case", ["norm_session_only", "meta_session_only", "malformed_trade_date_with_session_day"])
def test_session_date_only_and_malformed_formal_date_preserve_cross_day_protection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    vol = REGULAR + sum(CATS.values())
    if case == "norm_session_only":
        meta: dict[str, object] = {
            "normalized_row": {"symbol_canonical": "2330.TWSE", "session_date": "2026-11-09", "market": "TWSE"}
        }
    elif case == "meta_session_only":
        meta = {"symbol_canonical": "2330.TWSE", "session_date": "2026-11-09", "venue": "TWSE"}
    else:
        meta = {
            "normalized_row": {
                "symbol_canonical": "2330.TWSE",
                "trade_date": 20261109,
                "session_date": DAY,
                "market": "TWSE",
            }
        }

    line = _line(_quote("2330", volume=vol), **meta)
    off_root = _write_run_files(tmp_path / "off", [line], components=_twse_components("2330"))

    if case == "malformed_trade_date_with_session_day":
        dbs = DailyBarsStore(tmp_path / "bars")
        write_res = dbs.write_records(
            [SimpleNamespace(source_id="s", metadata=json.loads(line)["metadata"])],
            ingest_run_id="run",
        )
        assert write_res["days_written"] == []
        assert write_res["rejected"].get("no_trade_date") == 1

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    rows = official.rows_for("2330", DAY)
    assert len(rows) == 1
    assert rows[0].market is None
    assert rows[0].market_claims == ()

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"fail": 1}

    res = _run(store, official)
    assert res.outcome == "fail"
    assert any(
        v.get("reason") == "volume_basis_unavailable"
        and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
        for v in res.violations
    )
    assert read_reconciled_rows(store, "2330", DAY) == []

    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    readmit = readmit_after_refetch(store, official, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert readmit.outcome == "fail"
    assert read_reconciled_rows(store, "2330", DAY) == []

    early_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_off", [_line(_quote("2330.TWSE", volume=vol))], components=_twse_components("2330")),
        reader="run_files",
    )
    pass_store = _store(tmp_path / "pass_minutes")
    pass_store.put_symbol_day("2330", DAY, _bars())
    assert _run(pass_store, early_off).outcome == "pass"
    pass_rerun = reconcile_symbol_day(pass_store, official, "2330", DAY, CFG, clock=lambda: later)
    assert pass_rerun.outcome == "fail"
    assert read_reconciled_rows(pass_store, "2330", DAY) == []

    readmit_pass_store = _store(tmp_path / "readmit_pass_minutes")
    readmit_pass_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(readmit_pass_store, early_off).outcome == "fail"
    assert readmit_after_refetch(
        readmit_pass_store, early_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later
    ).outcome == "pass"
    readmit_rerun = reconcile_symbol_day(
        readmit_pass_store, official, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1)
    )
    assert readmit_rerun.outcome == "fail"
    assert read_reconciled_rows(readmit_pass_store, "2330", DAY) == []


@pytest.mark.parametrize(
    "date_val",
    ["2026-11-10 06:30:00 UTC", "2026-W46-2", "2026-W46-2T06:30:00Z"],
)
@pytest.mark.parametrize("pair", [("2330.TWSE", "2330.TPEX"), ("2330.TPEX", "2330.TWSE")])
def test_validate_trade_date_formats_conflict_parity_across_daily_bars_and_run_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    date_val: str,
    pair: tuple[str, str],
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    lines = []
    expected_hashes = []
    for sym in pair:
        norm = {k: v for k, v in _quote(sym, market="TW", event_time=date_val).items() if k != "date"}
        line = _line(_quote("2330"), normalized_row=norm)
        lines.append(line)
        expected_hashes.append(hashlib.sha256(line.encode("utf-8")).hexdigest())

    off_root = _write_run_files(tmp_path / "off", lines)

    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [SimpleNamespace(source_id=f"s-{i}", metadata=json.loads(line)["metadata"]) for i, line in enumerate(lines)],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [DAY]
    assert not write_res["rejected"]
    for db_off in (
        OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"]),
        OfficialDaily.from_snapshot(bars_root, reader="daily_bars"),
    ):
        db_store = _store(tmp_path / f"db_minutes_{len(db_off.rows_for('2330', DAY))}_{id(db_off)}")
        db_store.put_symbol_day("2330", DAY, _bars())
        db_res = _run(db_store, db_off)
        assert db_res.outcome == "official_row_conflict"
        assert db_res.reason == "conflicting_official_markets"
        assert db_res.official["markets"] == ["TPEX", "TWSE"]
        assert len(db_res.source_refs["official"]) == 2
        assert read_reconciled_rows(db_store, "2330", DAY) == []

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    rows = official.rows_for("2330", DAY)
    assert len(rows) == 2
    assert [r.market_claims for r in rows] == [
        ("TWSE",) if pair[0].endswith(".TWSE") else ("TPEX",),
        ("TPEX",) if pair[1].endswith(".TPEX") else ("TWSE",),
    ]

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["non_pass"][0]["reason"] == "conflicting_official_markets"

    res = _run(store, official)
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_markets"
    assert res.official["markets"] == ["TPEX", "TWSE"]
    assert [ref["line_sha256"] for ref in res.source_refs["official"]] == expected_hashes
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(store, "2330", DAY) == []

    later = NOW + timedelta(hours=1)
    fresh = _bars(fetched=f"{DAY}T09:30:00Z")
    readmit = readmit_after_refetch(store, official, "2330", DAY, fresh, CFG, clock=lambda: later)
    assert readmit.outcome == "official_row_conflict"
    assert readmit.reason == "conflicting_official_markets"
    assert read_reconciled_rows(store, "2330", DAY) == []

    early_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_off", [_line(_quote("2330.TWSE"))]), reader="run_files"
    )
    pass_store = _store(tmp_path / "pass_minutes")
    pass_store.put_symbol_day("2330", DAY, _bars())
    assert _run(pass_store, early_off).outcome == "pass"
    pass_rerun = reconcile_symbol_day(pass_store, official, "2330", DAY, CFG, clock=lambda: later)
    assert pass_rerun.outcome == "official_row_conflict"
    assert pass_rerun.reason == "conflicting_official_markets"
    assert read_reconciled_rows(pass_store, "2330", DAY) == []

    readmit_pass_store = _store(tmp_path / "readmit_pass_minutes")
    readmit_pass_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(readmit_pass_store, early_off).outcome == "fail"
    assert readmit_after_refetch(
        readmit_pass_store, early_off, "2330", DAY, fresh, CFG, clock=lambda: later
    ).outcome == "pass"
    readmit_rerun = reconcile_symbol_day(
        readmit_pass_store, official, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1)
    )
    assert readmit_rerun.outcome == "official_row_conflict"
    assert readmit_rerun.reason == "conflicting_official_markets"
    assert read_reconciled_rows(readmit_pass_store, "2330", DAY) == []


@pytest.mark.parametrize("date_val", ["2026-11-10 06:30:00 UTC", "2026-W46-2"])
def test_validate_trade_date_formats_future_available_time_pending_across_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, date_val: str
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    future_ts = "2099-01-01T06:30:00Z"
    norm = {
        k: v
        for k, v in _quote("2330.TWSE", market="TW", event_time=date_val, available_time=future_ts).items()
        if k != "date"
    }
    line = _line(_quote("2330"), normalized_row=norm)
    off_root = _write_run_files(tmp_path / "off", [line])

    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    assert dbs.write_records(
        [SimpleNamespace(source_id="s", metadata=json.loads(line)["metadata"])], ingest_run_id="run"
    )["days_written"] == [DAY]
    db_official = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_store = _store(tmp_path / "db_minutes")
    db_store.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_store, db_official)
    assert db_res.outcome == "pending_official"
    assert db_res.reason == "official_row_not_yet_available"
    assert db_res.official_available_at == future_ts
    assert read_reconciled_rows(db_store, "2330", DAY) == []

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    rows = official.rows_for("2330", DAY)
    assert len(rows) == 1
    assert rows[0].market == "TWSE"

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

    res = _run(store, official)
    assert res.outcome == "pending_official"
    assert res.reason == "official_row_not_yet_available"
    assert res.official_available_at == future_ts
    assert read_reconciled_rows(store, "2330", DAY) == []

    later = NOW + timedelta(hours=1)
    fresh = _bars(fetched=f"{DAY}T09:30:00Z")
    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    early_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_off", [_line(_quote("2330.TWSE"))]), reader="run_files"
    )
    assert _run(q_store, early_off).outcome == "fail"
    readmit = readmit_after_refetch(q_store, official, "2330", DAY, fresh, CFG, clock=lambda: later)
    assert readmit.outcome == "pending_official"
    assert readmit.reason == "official_row_not_yet_available"
    assert read_reconciled_rows(q_store, "2330", DAY) == []

    pass_store = _store(tmp_path / "pass_minutes")
    pass_store.put_symbol_day("2330", DAY, _bars())
    assert _run(pass_store, early_off).outcome == "pass"
    pass_rerun = reconcile_symbol_day(pass_store, official, "2330", DAY, CFG, clock=lambda: later)
    assert pass_rerun.outcome == "pending_official"
    assert pass_rerun.official_available_at == future_ts
    assert read_reconciled_rows(pass_store, "2330", DAY) == []

    readmit_pass_store = _store(tmp_path / "readmit_pass_minutes")
    readmit_pass_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(readmit_pass_store, early_off).outcome == "fail"
    assert readmit_after_refetch(
        readmit_pass_store, early_off, "2330", DAY, fresh, CFG, clock=lambda: later
    ).outcome == "pass"
    readmit_rerun = reconcile_symbol_day(
        readmit_pass_store, official, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1)
    )
    assert readmit_rerun.outcome == "pending_official"
    assert readmit_rerun.official_available_at == future_ts
    assert read_reconciled_rows(readmit_pass_store, "2330", DAY) == []


@pytest.mark.parametrize(
    "norm_event_time,expected_day,should_pass",
    [
        ("2026-11-09 06:30:00 UTC", "2026-11-09", False),
        ("2026-W46-1", "2026-11-09", False),
        ("2026-11-10 06:30:00 UTC", DAY, True),
        ("2026-W46-2", DAY, True),
    ],
)
def test_validate_trade_date_prior_day_norm_with_outer_event_time_never_borrows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    norm_event_time: str,
    expected_day: str,
    should_pass: bool,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    vol = REGULAR + sum(CATS.values())
    norm = {k: v for k, v in _quote("2330.TWSE", volume=vol, market="TW", event_time=norm_event_time).items() if k != "date"}
    line = _line(_quote("2330", volume=vol), normalized_row=norm, event_time=f"{DAY}T06:30:00Z")
    expected_hash = hashlib.sha256(line.encode("utf-8")).hexdigest()
    off_root = _write_run_files(tmp_path / "off", [line], components=_twse_components("2330"))

    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [SimpleNamespace(source_id="s", metadata=json.loads(line)["metadata"])], ingest_run_id="run"
    )
    assert write_res["days_written"] == [expected_day]
    if not should_pass:
        assert not (bars_root / "daily_bars" / f"date={DAY}").exists()

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    rows = official.rows_for("2330", DAY)
    assert len(rows) == 1
    assert rows[0].market == ("TWSE" if should_pass else None)
    assert rows[0].market_claims == (("TWSE",) if should_pass else ())

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == ({"pass": 1} if should_pass else {"fail": 1})

    res = _run(store, official)
    assert res.source_refs["official"]["line_sha256"] == expected_hash
    later = NOW + timedelta(hours=1)
    fresh = _bars(fetched=f"{DAY}T09:30:00Z")

    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(q_store, official).outcome == "fail"
    readmit = readmit_after_refetch(q_store, official, "2330", DAY, fresh, CFG, clock=lambda: later)

    early_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_off", [_line(_quote("2330.TWSE", volume=vol))], components=_twse_components("2330")),
        reader="run_files",
    )
    pass_store = _store(tmp_path / "pass_minutes")
    pass_store.put_symbol_day("2330", DAY, _bars())
    assert _run(pass_store, early_off).outcome == "pass"
    pass_rerun = reconcile_symbol_day(pass_store, official, "2330", DAY, CFG, clock=lambda: later)

    readmit_pass_store = _store(tmp_path / "readmit_pass_minutes")
    readmit_pass_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(readmit_pass_store, early_off).outcome == "fail"
    assert readmit_after_refetch(
        readmit_pass_store, early_off, "2330", DAY, fresh, CFG, clock=lambda: later
    ).outcome == "pass"
    readmit_rerun = reconcile_symbol_day(
        readmit_pass_store, official, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1)
    )

    if should_pass:
        for outcome_res in (res, readmit, pass_rerun, readmit_rerun):
            assert outcome_res.outcome == "pass"
            assert outcome_res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
        for s_store in (store, q_store, pass_store, readmit_pass_store):
            assert len(read_reconciled_rows(s_store, "2330", DAY)) == 271

        (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
        (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
            "".join(json.dumps(c) + "\n" for c in _twse_components("2330")),
            encoding="utf-8",
        )
        db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
        db_store = _store(tmp_path / "db_minutes")
        db_store.put_symbol_day("2330", DAY, _bars())
        db_res = _run(db_store, db_off)
        assert db_res.outcome == "pass"
        assert db_res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
        assert len(read_reconciled_rows(db_store, "2330", DAY)) == 271
    else:
        for outcome_res in (res, readmit, pass_rerun, readmit_rerun):
            assert outcome_res.outcome == "fail"
            assert any(
                v.get("reason") == "volume_basis_unavailable"
                and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
                for v in outcome_res.violations
            )
        for s_store in (store, q_store, pass_store, readmit_pass_store):
            assert read_reconciled_rows(s_store, "2330", DAY) == []


def test_official_rows_source_refs_cap_bounds_disk_record_and_tracks_tail_changes(tmp_path: Path) -> None:
    def _dup_lines(count: int, *, mutate_idx: int | None = None, late_avail_idx: int | None = None) -> list[str]:
        lines = []
        for idx in range(count):
            avail = "2026-11-10T10:00:00Z" if idx == late_avail_idx else AVAIL
            extra: dict[str, object] = {"source_id": f"s-{idx}"}
            if idx == mutate_idx:
                extra["ingest_tag"] = "mutated"
            lines.append(_line(_quote("2330.TWSE", available_time=avail), **extra))
        return lines

    sizes: dict[int, int] = {}
    for count in (1, 2, MAX_OFFICIAL_ROW_REFS, 100):
        store = _store(tmp_path / f"minutes_{count}")
        store.put_symbol_day("2330", DAY, _bars())
        off_root = _write_run_files(tmp_path / f"off_{count}", _dup_lines(count))
        res = _run(store, OfficialDaily.from_snapshot(off_root, reader="run_files"))
        assert res.outcome == "pass"
        rec = read_record(store, "2330", DAY)
        assert rec is not None
        sizes[count] = record_path(store, "2330", DAY).stat().st_size
        refs = rec["source_refs"]
        if count == 1:
            assert "official_rows" not in refs
            assert "official_rows_total" not in refs
            assert "official_rows_sha256" not in refs
        elif count <= MAX_OFFICIAL_ROW_REFS:
            assert len(refs["official_rows"]) == count
            assert "official_rows_total" not in refs
            assert "official_rows_sha256" not in refs
        else:
            assert len(refs["official_rows"]) == MAX_OFFICIAL_ROW_REFS
            assert refs["official_rows_total"] == count
            assert len(str(refs["official_rows_sha256"])) == 64

    assert sizes[100] < 3500
    assert sizes[100] - sizes[MAX_OFFICIAL_ROW_REFS] < 200

    # Verify unchanged reuse and tail mutation/addition/availability detection beyond the 8-ref cap.
    reuse_store = _store(tmp_path / "minutes_100")
    off_100 = _write_run_files(tmp_path / "off_100_same", _dup_lines(100))
    unchanged = reconcile_symbol_day(
        reuse_store, OfficialDaily.from_snapshot(off_100, reader="run_files"), "2330", DAY, CFG,
        clock=lambda: NOW + timedelta(minutes=10),
    )
    assert unchanged.outcome == "pass"
    assert unchanged.unchanged is True
    rec_before = read_record(reuse_store, "2330", DAY)
    assert rec_before is not None

    off_mut50 = _write_run_files(tmp_path / "off_100_mut50", _dup_lines(100, mutate_idx=50))
    mutated = reconcile_symbol_day(
        reuse_store, OfficialDaily.from_snapshot(off_mut50, reader="run_files"), "2330", DAY, CFG,
        clock=lambda: NOW + timedelta(minutes=20),
    )
    assert mutated.outcome == "pass"
    assert mutated.unchanged is False
    rec_mut = read_record(reuse_store, "2330", DAY)
    assert rec_mut is not None
    assert rec_mut["source_refs"]["official_rows_sha256"] != rec_before["source_refs"]["official_rows_sha256"]

    off_101 = _write_run_files(tmp_path / "off_101", _dup_lines(101))
    added = reconcile_symbol_day(
        reuse_store, OfficialDaily.from_snapshot(off_101, reader="run_files"), "2330", DAY, CFG,
        clock=lambda: NOW + timedelta(minutes=30),
    )
    assert added.outcome == "pass"
    assert added.unchanged is False
    rec_101 = read_record(reuse_store, "2330", DAY)
    assert rec_101 is not None
    assert rec_101["source_refs"]["official_rows_total"] == 101

    off_late50 = _write_run_files(tmp_path / "off_100_late50", _dup_lines(100, late_avail_idx=50))
    late = reconcile_symbol_day(
        reuse_store, OfficialDaily.from_snapshot(off_late50, reader="run_files"), "2330", DAY, CFG,
        clock=lambda: NOW + timedelta(hours=2),
    )
    assert late.outcome == "pass"
    assert late.unchanged is False
    assert late.official_available_at == "2026-11-10T10:00:00Z"
    assert late.reconciled_at == "2026-11-10T11:00:00Z"
    assert all(r["bar_availability_ts"] == "2026-11-10T11:00:00Z" for r in read_reconciled_rows(reuse_store, "2330", DAY))


@pytest.mark.parametrize(
    "body_day",
    ["2026-W46-2", "2026-W46-2T06:30:00Z", "2026-11-10 06:30:00 UTC", " 2026-11-10 "],
)
@pytest.mark.parametrize("tpex_non_iso", [False, True])
def test_run_files_body_date_normalization_cross_market_conflict_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body_day: str,
    tpex_non_iso: bool,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    pairs = [
        ("2330.TPEX", body_day) if tpex_non_iso else ("2330.TWSE", DAY),
        ("2330.TWSE", DAY) if tpex_non_iso else ("2330.TPEX", body_day),
    ]
    lines: list[str] = []
    expected_hashes: list[str] = []
    records: list[SimpleNamespace] = []
    for idx, (sym, d_val) in enumerate(pairs):
        b = _quote("2330", day=d_val, market="TW", available_time=AVAIL)
        line = _line(json.dumps(b), normalized_row=dict(b, symbol_canonical=sym, trade_date=DAY))
        lines.append(line)
        expected_hashes.append(hashlib.sha256(line.encode("utf-8")).hexdigest())
        records.append(SimpleNamespace(source_id=f"s-{idx}", metadata=json.loads(line)["metadata"]))

    off_root = _write_run_files(tmp_path / "off", lines)

    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(records, ingest_run_id="run")
    assert write_res["days_written"] == [DAY]
    assert not write_res["rejected"]
    for db_off in (
        OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"]),
        OfficialDaily.from_snapshot(bars_root, reader="daily_bars"),
    ):
        db_store = _store(tmp_path / f"db_minutes_{id(db_off)}")
        db_store.put_symbol_day("2330", DAY, _bars())
        db_res = _run(db_store, db_off)
        assert db_res.outcome == "official_row_conflict"
        assert db_res.reason == "conflicting_official_markets"
        assert read_reconciled_rows(db_store, "2330", DAY) == []

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    full = OfficialDaily.from_snapshot(off_root, reader="run_files")
    scoped = OfficialDaily.from_snapshot(off_root, reader="run_files", session_date=DAY, symbols=["2330"])
    assert full.dates_present == frozenset({DAY})
    assert scoped.dates_present == frozenset({DAY})
    assert len(full.rows_for("2330", DAY)) == 2
    assert len(scoped.rows_for("2330", DAY)) == 2

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["summary"]["decided_symbol_days"] == 1
    assert rep["non_pass"][0]["reason"] == "conflicting_official_markets"
    assert [r["line_sha256"] for r in rep["non_pass"][0]["source_refs"]["official"]] == expected_hashes

    later = NOW + timedelta(hours=1)
    fresh = _bars(fetched=f"{DAY}T09:30:00Z")
    for label, off_view in (("scoped", scoped), ("full", full)):
        s = _store(tmp_path / f"init_{label}")
        s.put_symbol_day("2330", DAY, _bars())
        res = _run(s, off_view)
        assert res.outcome == "official_row_conflict"
        assert res.reason == "conflicting_official_markets"
        assert res.official["markets"] == ["TPEX", "TWSE"]
        assert [r["line"] for r in res.source_refs["official"]] == [1, 2]
        assert [r["line_sha256"] for r in res.source_refs["official"]] == expected_hashes
        assert s.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(s, "2330", DAY) == []

        readmit = readmit_after_refetch(s, off_view, "2330", DAY, fresh, CFG, clock=lambda: later)
        assert readmit.outcome == "official_row_conflict"
        assert readmit.reason == "conflicting_official_markets"
        assert read_reconciled_rows(s, "2330", DAY) == []

    early_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_off", [_line(_quote("2330.TWSE"))]), reader="run_files"
    )
    pass_store = _store(tmp_path / "pass_minutes")
    pass_store.put_symbol_day("2330", DAY, _bars())
    assert _run(pass_store, early_off).outcome == "pass"
    pass_rerun = reconcile_symbol_day(pass_store, scoped, "2330", DAY, CFG, clock=lambda: later)
    assert pass_rerun.outcome == "official_row_conflict"
    assert pass_rerun.reason == "conflicting_official_markets"
    assert read_reconciled_rows(pass_store, "2330", DAY) == []

    readmit_pass_store = _store(tmp_path / "readmit_pass_minutes")
    readmit_pass_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(readmit_pass_store, early_off).outcome == "fail"
    assert readmit_after_refetch(
        readmit_pass_store, early_off, "2330", DAY, fresh, CFG, clock=lambda: later
    ).outcome == "pass"
    readmit_rerun = reconcile_symbol_day(
        readmit_pass_store, scoped, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1)
    )
    assert readmit_rerun.outcome == "official_row_conflict"
    assert readmit_rerun.reason == "conflicting_official_markets"
    assert read_reconciled_rows(readmit_pass_store, "2330", DAY) == []


@pytest.mark.parametrize("late_first", [False, True])
@pytest.mark.parametrize("late_ts,expect_pass_at_11", [("2099-01-01T06:30:00Z", False), (f"{DAY}T10:00:00Z", True)])
def test_run_files_body_date_normalization_same_market_availability_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    late_first: bool,
    late_ts: str,
    expect_pass_at_11: bool,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    rows_spec = [
        ("2026-W46-2", late_ts) if late_first else (DAY, AVAIL),
        (DAY, AVAIL) if late_first else ("2026-W46-2", late_ts),
    ]
    lines = []
    records = []
    for idx, (d_val, avail_val) in enumerate(rows_spec):
        b = _quote("2330", day=d_val, market="TW", available_time=avail_val)
        line = _line(json.dumps(b), normalized_row=dict(b, symbol_canonical="2330.TWSE", trade_date=DAY))
        lines.append(line)
        records.append(SimpleNamespace(source_id=f"s-{idx}", metadata=json.loads(line)["metadata"]))

    off_root = _write_run_files(tmp_path / "off", lines)
    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    assert dbs.write_records(records, ingest_run_id="run")["days_written"] == [DAY]

    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_store = _store(tmp_path / "db_minutes")
    db_store.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_store, db_off)
    assert db_res.outcome == "pending_official"
    assert db_res.official_available_at == late_ts
    assert read_reconciled_rows(db_store, "2330", DAY) == []

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    full = OfficialDaily.from_snapshot(off_root, reader="run_files")
    scoped = OfficialDaily.from_snapshot(off_root, reader="run_files", session_date=DAY, symbols=["2330"])
    assert full.dates_present == frozenset({DAY})
    assert scoped.dates_present == frozenset({DAY})
    assert len(full.rows_for("2330", DAY)) == 2
    assert len(scoped.rows_for("2330", DAY)) == 2

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    if expect_pass_at_11:
        assert rep["summary"]["decided_symbol_days"] == 1
        assert rep["summary"]["outcome_counts"] == {"pass": 1}
    else:
        assert rep["summary"]["decided_symbol_days"] == 0
        assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

    res = _run(store, scoped)
    assert res.outcome == "pending_official"
    assert res.reason == "official_row_not_yet_available"
    assert res.official_available_at == late_ts
    assert read_reconciled_rows(store, "2330", DAY) == []

    later = NOW + timedelta(minutes=45)
    fresh = _bars(fetched=f"{DAY}T09:30:00Z")
    early_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_off", [_line(_quote("2330.TWSE"))]), reader="run_files"
    )
    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(q_store, early_off).outcome == "fail"
    readmit = readmit_after_refetch(q_store, scoped, "2330", DAY, fresh, CFG, clock=lambda: later)
    assert readmit.outcome == "pending_official"
    assert readmit.official_available_at == late_ts
    assert read_reconciled_rows(q_store, "2330", DAY) == []

    pass_store = _store(tmp_path / "pass_minutes")
    pass_store.put_symbol_day("2330", DAY, _bars())
    assert _run(pass_store, early_off).outcome == "pass"
    pass_rerun = reconcile_symbol_day(pass_store, scoped, "2330", DAY, CFG, clock=lambda: later)
    assert pass_rerun.outcome == "pending_official"
    assert pass_rerun.official_available_at == late_ts
    assert read_reconciled_rows(pass_store, "2330", DAY) == []

    readmit_pass_store = _store(tmp_path / "readmit_pass_minutes")
    readmit_pass_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(readmit_pass_store, early_off).outcome == "fail"
    assert readmit_after_refetch(
        readmit_pass_store, early_off, "2330", DAY, fresh, CFG, clock=lambda: later
    ).outcome == "pass"
    readmit_rerun = reconcile_symbol_day(
        readmit_pass_store, scoped, "2330", DAY, CFG, clock=lambda: later
    )
    assert readmit_rerun.outcome == "pending_official"
    assert readmit_rerun.official_available_at == late_ts
    assert read_reconciled_rows(readmit_pass_store, "2330", DAY) == []

    if expect_pass_at_11:
        t11 = NOW + timedelta(hours=2)
        pass_11 = reconcile_symbol_day(store, scoped, "2330", DAY, CFG, clock=lambda: t11)
        assert pass_11.outcome == "pass"
        assert pass_11.official_available_at == late_ts
        assert len(pass_11.source_refs["official_rows"]) == 2
        assert len(read_reconciled_rows(store, "2330", DAY)) == 271


@pytest.mark.parametrize(
    "bad_day,expected_cause",
    [
        ("not-a-date", "parse_failed"),
        ("2026-13-45", "parse_failed"),
        ("20261110", "parse_failed"),
        (20261110, "parse_failed"),
        (True, "parse_failed"),
        ("", "missing_required_field"),
        ("   ", "missing_required_field"),
        (None, "missing_required_field"),
    ],
)
def test_run_files_invalid_body_date_fails_closed_and_component_week_date_normalizes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_day: object,
    expected_cause: str,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    bad_off_root = _write_run_files(
        tmp_path / "bad_off",
        [_line(_quote("2330.TWSE", day=bad_day))],
    )
    full = OfficialDaily.from_snapshot(bad_off_root, reader="run_files", diagnose_symbols=["2330"])
    scoped = OfficialDaily.from_snapshot(
        bad_off_root, reader="run_files", session_date=DAY, symbols=["2330"]
    )
    assert full.dates_present == frozenset()
    assert scoped.dates_present == frozenset()
    assert full.rows_for("2330", DAY) == []
    assert scoped.rows_for("2330", DAY) == []
    assert full.line_counts["official_rows"] == 0
    assert full.line_counts[expected_cause] == 1

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, bad_off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"pending_official": 1}
    assert rep["summary"]["decided_symbol_days"] == 0

    res = _run(store, scoped)
    assert res.outcome == "pending_official"
    assert res.reason == "official_partition_not_available"
    assert read_reconciled_rows(store, "2330", DAY) == []

    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    valid_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "valid_off", [_line(_quote("2330.TWSE"))]), reader="run_files"
    )
    assert _run(q_store, valid_off).outcome == "fail"
    later = NOW + timedelta(hours=1)
    readmit = readmit_after_refetch(
        q_store, scoped, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: later
    )
    assert readmit.outcome == "pending_official"
    assert readmit.reason == "official_partition_not_available"
    assert read_reconciled_rows(q_store, "2330", DAY) == []

    comp_root = _write_run_files(
        tmp_path / "comp_week",
        [_line(_quote("2330.TWSE", volume=REGULAR + sum(CATS.values())))],
        components=_twse_components("2330", day="2026-W46-2"),
    )
    comp_off = OfficialDaily.from_snapshot(comp_root, reader="run_files", session_date=DAY, symbols=["2330"])
    comp_store = _store(tmp_path / "comp_minutes")
    comp_store.put_symbol_day("2330", DAY, _bars())
    comp_res = _run(comp_store, comp_off)
    assert comp_res.outcome == "pass"
    assert comp_res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
    assert len(read_reconciled_rows(comp_store, "2330", DAY)) == 271


@pytest.mark.parametrize("tail_conflict", [True, False])
def test_conflict_payload_cap_preserves_witnesses_and_bounds_quarantine_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tail_conflict: bool
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    sizes: dict[int, int] = {}
    counts = (2, MAX_OFFICIAL_ROW_REFS, MAX_OFFICIAL_ROW_REFS + 1, 100, 1000) if tail_conflict else (100,)
    for n in counts:
        if tail_conflict:
            lines = [_line(_quote("2330.TWSE")) for _ in range(n - 1)] + [_line(_quote("2330.TPEX"))]
            twse_hash = hashlib.sha256(lines[0].encode("utf-8")).hexdigest()
            tpex_hash = hashlib.sha256(lines[-1].encode("utf-8")).hexdigest()
        else:
            lines = [_line(_quote("2330.TPEX"))] + [_line(_quote("2330.TWSE")) for _ in range(n - 1)]
            tpex_hash = hashlib.sha256(lines[0].encode("utf-8")).hexdigest()
            twse_hash = hashlib.sha256(lines[1].encode("utf-8")).hexdigest()

        off_root = _write_run_files(tmp_path / f"off_{n}", lines)
        minutes_root = tmp_path / f"minutes_{n}"
        store = _store(minutes_root)
        store.put_symbol_day("2330", DAY, _bars())

        before = _snapshot(tmp_path)
        rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
        assert _snapshot(tmp_path) == before
        assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
        rep_np = rep["non_pass"][0]
        assert rep_np["reason"] == "conflicting_official_markets"
        assert rep_np["official"]["markets"] == ["TPEX", "TWSE"]

        official = OfficialDaily.from_snapshot(off_root, reader="run_files")
        res = _run(store, official)
        assert res.outcome == "official_row_conflict"
        assert res.reason == "conflicting_official_markets"
        assert res.official["markets"] == ["TPEX", "TWSE"]
        assert store.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(store, "2330", DAY) == []

        qpath = store.quarantine_path("2330", DAY)
        sizes[n] = qpath.stat().st_size
        qdetail = json.loads(qpath.read_text(encoding="utf-8"))["detail"]
        refs = res.source_refs["official"]
        qrefs = qdetail["source_refs"]["official"]
        assert refs == qrefs
        assert res.official == qdetail["official"]
        assert {r["line_sha256"] for r in refs} >= {twse_hash, tpex_hash}
        if n <= MAX_OFFICIAL_ROW_REFS:
            assert len(refs) == n
            assert len(res.official["rows"]) == n
            assert "rows_total" not in res.official
            assert "rows_sha256" not in res.official
            assert "official_rows_total" not in res.source_refs
            assert "official_rows_sha256" not in res.source_refs
        else:
            assert len(refs) == MAX_OFFICIAL_ROW_REFS
            assert len(res.official["rows"]) == MAX_OFFICIAL_ROW_REFS
            assert res.official["rows_total"] == n
            assert len(str(res.official["rows_sha256"])) == 64
            assert res.source_refs["official_rows_total"] == n
            assert len(str(res.source_refs["official_rows_sha256"])) == 64
            assert len(rep_np["source_refs"]["official"]) == MAX_OFFICIAL_ROW_REFS
            assert rep_np["official"]["rows_total"] == n

        later = NOW + timedelta(hours=1)
        readmit = readmit_after_refetch(
            store, official, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: later
        )
        assert readmit.outcome == "official_row_conflict"
        assert readmit.reason == "conflicting_official_markets"
        assert len(readmit.source_refs["official"]) == min(n, MAX_OFFICIAL_ROW_REFS)
        assert {r["line_sha256"] for r in readmit.source_refs["official"]} >= {twse_hash, tpex_hash}
        assert read_reconciled_rows(store, "2330", DAY) == []

    if tail_conflict:
        assert sizes[100] < 3000
        assert sizes[1000] < 3000
        assert sizes[1000] - sizes[MAX_OFFICIAL_ROW_REFS + 1] < 100


def test_tail_ohlcv_and_combined_conflict_caps_preserve_both_sides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    for kind in ("ohlcv_only", "combined"):
        if kind == "ohlcv_only":
            lines = [_line(_quote("2330.TWSE", close=104)) for _ in range(99)] + [_line(_quote("2330.TWSE", close=105))]
            expected_reason = "conflicting_official_rows"
            witness_hashes = {
                hashlib.sha256(lines[0].encode("utf-8")).hexdigest(),
                hashlib.sha256(lines[-1].encode("utf-8")).hexdigest(),
            }
        else:
            lines = (
                [_line(_quote("2330.TWSE", close=104)) for _ in range(98)]
                + [_line(_quote("2330.TPEX", close=104)), _line(_quote("2330.TWSE", close=105))]
            )
            expected_reason = "conflicting_official_rows_and_markets"
            witness_hashes = {
                hashlib.sha256(lines[0].encode("utf-8")).hexdigest(),
                hashlib.sha256(lines[-2].encode("utf-8")).hexdigest(),
                hashlib.sha256(lines[-1].encode("utf-8")).hexdigest(),
            }

        off_root = _write_run_files(tmp_path / f"off_{kind}", lines)
        minutes_root = tmp_path / f"minutes_{kind}"
        store = _store(minutes_root)
        store.put_symbol_day("2330", DAY, _bars())

        rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
        assert rep["non_pass"][0]["reason"] == expected_reason

        official = OfficialDaily.from_snapshot(off_root, reader="run_files")
        res = _run(store, official)
        assert res.outcome == "official_row_conflict"
        assert res.reason == expected_reason
        assert len(res.official["rows"]) == MAX_OFFICIAL_ROW_REFS
        assert res.official["rows_total"] == 100
        assert len(res.source_refs["official"]) == MAX_OFFICIAL_ROW_REFS
        assert res.source_refs["official_rows_total"] == 100
        assert {r[3] for r in res.official["rows"]} == {"104", "105"}
        assert {r["line_sha256"] for r in res.source_refs["official"]} >= witness_hashes
        if kind == "combined":
            assert res.official["markets"] == ["TPEX", "TWSE"]
        assert store.quarantine_path("2330", DAY).stat().st_size < 3000
        assert read_reconciled_rows(store, "2330", DAY) == []

        later = NOW + timedelta(hours=1)
        readmit = readmit_after_refetch(
            store, official, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: later
        )
        assert readmit.outcome == "official_row_conflict"
        assert readmit.reason == expected_reason
        assert read_reconciled_rows(store, "2330", DAY) == []


@pytest.mark.parametrize(
    "pair",
    [
        [("2330", "2330.TWSE"), ("6488", "2330.TPEX")],
        [("6488", "2330.TPEX"), ("2330", "2330.TWSE")],
    ],
)
def test_canonical_vs_raw_symbol_contradiction_rejects_both_orders_and_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pair: list[tuple[str, str]]
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_reader import DailyBarsReader
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    lines = [
        _line(_quote("2330"), normalized_row=_quote(raw, symbol_canonical=canon, market="TW"))
        for raw, canon in pair
    ]
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}
    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    # 1. daily_bars entry: DailyBarsStore prefers symbol_canonical with 0 rejections, then quarantines.
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [
            SimpleNamespace(source_id=f"s-{idx}", metadata=json.loads(line)["metadata"])
            for idx, line in enumerate(lines)
        ],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [DAY]
    assert write_res["rejected"] == {}
    stored = DailyBarsReader(bars_root).read_range(["2330.TWSE", "2330.TPEX"], DAY, DAY)
    assert len(stored["2330.TWSE"]) == 1 and len(stored["2330.TPEX"]) == 1

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    db_rep_min = tmp_path / "db_rep_min"
    _store(db_rep_min).put_symbol_day("2330", DAY, _bars())
    before_db = _snapshot(tmp_path)
    db_rep = report.build_report(db_rep_min, bars_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before_db
    assert db_rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert db_rep["non_pass"][0]["reason"] == "conflicting_official_markets"

    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_store = _store(tmp_path / "db_min")
    db_store.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_store, db_off)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_markets"
    assert db_store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(db_store, "2330", DAY) == []

    db_readmit = readmit_after_refetch(db_store, db_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert db_readmit.outcome == "official_row_conflict"
    assert db_readmit.reason == "conflicting_official_markets"
    assert read_reconciled_rows(db_store, "2330", DAY) == []

    clean_off_root = _write_run_files(tmp_path / "clean_off", [_line(_quote("2330.TWSE"))])
    clean_off = OfficialDaily.from_snapshot(clean_off_root, reader="run_files")

    db_pass_store = _store(tmp_path / "db_pass_min")
    db_pass_store.put_symbol_day("2330", DAY, _bars())
    assert _run(db_pass_store, clean_off).outcome == "pass"
    db_pass_rerun = reconcile_symbol_day(db_pass_store, db_off, "2330", DAY, CFG, clock=lambda: later)
    assert db_pass_rerun.outcome == "official_row_conflict"
    assert db_pass_store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(db_pass_store, "2330", DAY) == []

    db_rp_store = _store(tmp_path / "db_rp_min")
    db_rp_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(db_rp_store, clean_off).outcome == "fail"
    assert readmit_after_refetch(db_rp_store, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later).outcome == "pass"
    db_rp_rerun = reconcile_symbol_day(db_rp_store, db_off, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1))
    assert db_rp_rerun.outcome == "official_row_conflict"
    assert db_rp_store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(db_rp_store, "2330", DAY) == []

    # 2. run_files entry: refuses canonical vs raw symbol contradiction and preserves both refs.
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "run_files", lines)
    rf_rep_min = tmp_path / "rf_rep_min"
    _store(rf_rep_min).put_symbol_day("2330", DAY, _bars())
    before_rf = _snapshot(tmp_path)
    rf_rep = report.build_report(rf_rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before_rf
    assert rf_rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    rf_rep_np = rf_rep["non_pass"][0]
    assert rf_rep_np["reason"] == "conflicting_official_symbol_identity"
    assert rf_rep_np["official"]["symbol_identity_conflict"] is True
    assert {r["line_sha256"] for r in rf_rep_np["source_refs"]["official"]} == expected_hashes

    rf_off = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_rows = rf_off.rows_for("2330", DAY)
    assert len(rf_rows) == 2
    assert any(r.identity_conflict for r in rf_rows)
    assert all(r.market != "TPEX" for r in rf_rows)

    rf_store = _store(tmp_path / "rf_min")
    rf_store.put_symbol_day("2330", DAY, _bars())
    rf_res = _run(rf_store, rf_off)
    assert rf_res.outcome == "official_row_conflict"
    assert rf_res.reason == "conflicting_official_symbol_identity"
    assert rf_res.official["symbol_identity_conflict"] is True
    assert {r["line_sha256"] for r in rf_res.source_refs["official"]} == expected_hashes
    assert rf_store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(rf_store, "2330", DAY) == []

    rf_readmit = readmit_after_refetch(rf_store, rf_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert rf_readmit.outcome == "official_row_conflict"
    assert rf_readmit.reason == "conflicting_official_symbol_identity"
    assert {r["line_sha256"] for r in rf_readmit.source_refs["official"]} == expected_hashes
    assert read_reconciled_rows(rf_store, "2330", DAY) == []

    rf_pass_store = _store(tmp_path / "rf_pass_min")
    rf_pass_store.put_symbol_day("2330", DAY, _bars())
    assert _run(rf_pass_store, clean_off).outcome == "pass"
    rf_pass_rerun = reconcile_symbol_day(rf_pass_store, rf_off, "2330", DAY, CFG, clock=lambda: later)
    assert rf_pass_rerun.outcome == "official_row_conflict"
    assert rf_pass_rerun.reason == "conflicting_official_symbol_identity"
    assert rf_pass_store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(rf_pass_store, "2330", DAY) == []

    rf_rp_store = _store(tmp_path / "rf_rp_min")
    rf_rp_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(rf_rp_store, clean_off).outcome == "fail"
    assert readmit_after_refetch(rf_rp_store, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later).outcome == "pass"
    rf_rp_rerun = reconcile_symbol_day(rf_rp_store, rf_off, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1))
    assert rf_rp_rerun.outcome == "official_row_conflict"
    assert rf_rp_rerun.reason == "conflicting_official_symbol_identity"
    assert rf_rp_store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(rf_rp_store, "2330", DAY) == []


@pytest.mark.parametrize("with_components", [False, True])
@pytest.mark.parametrize(
    "case_kind",
    ["norm_canon_vs_raw", "meta_numeric_raw_vs_canon", "cross_level_norm_canon_vs_meta_raw"],
)
def test_canonical_vs_raw_single_row_and_cross_level_never_borrow_and_cap_preserves_witness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_components: bool, case_kind: str
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    vol = REGULAR + sum(CATS.values()) if with_components else REGULAR
    comps = _twse_components("2330") if with_components else None

    if case_kind == "norm_canon_vs_raw":
        line = _line(
            _quote("2330", volume=vol),
            normalized_row=_quote("6488", volume=vol, symbol_canonical="2330.TPEX", market="TW"),
        )
    elif case_kind == "meta_numeric_raw_vs_canon":
        line = _line(
            _quote("2330", volume=vol),
            symbol=6488,
            symbol_canonical="2330.TWSE",
            venue="TWSE",
        )
    else:
        line = _line(
            _quote("2330", volume=vol),
            symbol="6488",
            normalized_row={"symbol_canonical": "2330.TPEX", "date": DAY, "market": "TW"},
        )
    expected_hash = hashlib.sha256(line.encode("utf-8")).hexdigest()

    off_root = _write_run_files(tmp_path / "off", [line], components=comps)
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    rows = official.rows_for("2330", DAY)
    assert len(rows) == 1
    assert rows[0].market is None
    assert rows[0].market_claims == ()
    assert rows[0].identity_conflict is True

    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["non_pass"][0]["reason"] == "conflicting_official_symbol_identity"
    assert [r["line_sha256"] for r in rep["non_pass"][0]["source_refs"]["official"]] == [expected_hash]

    store = _store(tmp_path / "min")
    store.put_symbol_day("2330", DAY, _bars())
    res = _run(store, official)
    assert res.outcome == "official_row_conflict"
    assert res.reason == "conflicting_official_symbol_identity"
    assert res.official["symbol_identity_conflict"] is True
    assert [r["line_sha256"] for r in res.source_refs["official"]] == [expected_hash]
    assert store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(store, "2330", DAY) == []

    later = NOW + timedelta(hours=1)
    readmit = readmit_after_refetch(
        store, official, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: later
    )
    assert readmit.outcome == "official_row_conflict"
    assert readmit.reason == "conflicting_official_symbol_identity"
    assert [r["line_sha256"] for r in readmit.source_refs["official"]] == [expected_hash]
    assert read_reconciled_rows(store, "2330", DAY) == []

    if not with_components and case_kind == "norm_canon_vs_raw":
        # Other-day canonical/raw contradiction does not apply to DAY.
        other_line = _line(
            _quote("2330"),
            normalized_row=_quote("6488", day="2026-11-09", symbol_canonical="2330.TPEX", market="TW"),
        )
        other_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "other_off", [other_line]), reader="run_files"
        )
        other_row = other_off.rows_for("2330", DAY)[0]
        assert other_row.market is None
        assert other_row.market_claims == ()
        assert other_row.identity_conflict is False

        # Tail identity-conflict witness is preserved inside MAX_OFFICIAL_ROW_REFS=8.
        clean_line = _line(_quote("2330"), normalized_row=_quote("2330", symbol_canonical="2330.TWSE", market="TW"))
        tail_lines = [clean_line for _ in range(99)] + [line]
        clean_hash = hashlib.sha256(clean_line.encode("utf-8")).hexdigest()
        cap_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "cap_off", tail_lines), reader="run_files"
        )
        cap_store = _store(tmp_path / "cap_min")
        cap_store.put_symbol_day("2330", DAY, _bars())
        cap_res = _run(cap_store, cap_off)
        assert cap_res.outcome == "official_row_conflict"
        assert cap_res.reason == "conflicting_official_symbol_identity"
        assert cap_res.official["rows_total"] == 100
        assert cap_res.source_refs["official_rows_total"] == 100
        assert len(cap_res.source_refs["official"]) == MAX_OFFICIAL_ROW_REFS
        assert {r["line_sha256"] for r in cap_res.source_refs["official"]} >= {clean_hash, expected_hash}
        assert cap_store.quarantine_path("2330", DAY).stat().st_size < 3000


def test_naive_adopted_available_time_matches_daily_bars_utc_across_all_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    naive_avail = f"{DAY}T11:00:00"
    expected_dt = datetime(2026, 11, 10, 11, 0, tzinfo=timezone.utc)
    expected_iso = "2026-11-10T11:00:00Z"
    line = _line(_quote("2330"), normalized_row=_quote("2330.TWSE", market="TW", available_time=naive_avail))

    t_0900 = NOW
    t_1000 = NOW + timedelta(hours=1)
    t_1010 = NOW + timedelta(hours=1, minutes=10)
    t_1200 = NOW + timedelta(hours=3)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    early_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_off", [_line(_quote("2330.TWSE"))]), reader="run_files"
    )

    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    assert dbs.write_records(
        [SimpleNamespace(source_id="s-0", metadata=json.loads(line)["metadata"])],
        ingest_run_id="run",
    )["days_written"] == [DAY]

    rf_root = _write_run_files(tmp_path / "run_files", [line])

    for mode, off_root in (("daily_bars", bars_root), ("run_files", rf_root)):
        monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
        off = OfficialDaily.from_snapshot(
            off_root,
            reader=mode,
            **({"session_date": DAY, "symbols": ["2330"]} if mode == "daily_bars" else {}),
        )
        rows = off.rows_for("2330", DAY)
        assert len(rows) == 1
        assert rows[0].market == "TWSE"
        assert rows[0].available_at == expected_dt

        # 09:00Z initial reconcile -> pending_official / 0 bars
        init_store = _store(tmp_path / f"{mode}_init")
        init_store.put_symbol_day("2330", DAY, _bars())
        init_res = reconcile_symbol_day(init_store, off, "2330", DAY, CFG, clock=lambda: t_0900)
        assert init_res.outcome == "pending_official"
        assert init_res.official_available_at == expected_iso
        assert read_reconciled_rows(init_store, "2330", DAY) == []

        # 10:00Z readmit_after_refetch (09:30Z refetch) -> pending_official / 0 bars
        q_store = _store(tmp_path / f"{mode}_q")
        q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(q_store, early_off).outcome == "fail"
        q_res = readmit_after_refetch(q_store, off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert q_res.outcome == "pending_official"
        assert q_res.official_available_at == expected_iso
        assert read_reconciled_rows(q_store, "2330", DAY) == []

        # 10:10Z read-only reconcile_day + build_report -> pending_official / 0 writes / 0 bars
        rep_min = tmp_path / f"{mode}_rep"
        rep_store = _store(rep_min)
        rep_store.put_symbol_day("2330", DAY, _bars())
        ro_res = reconcile_day(rep_store, off, DAY, CFG, symbols=["2330"], clock=lambda: t_1010, write=False)
        assert [r.outcome for r in ro_res] == ["pending_official"]

        orig_reconcile_day = report.reconcile_day
        with monkeypatch.context() as mp:
            mp.setattr(
                report,
                "reconcile_day",
                lambda s, o, d, c, **kw: orig_reconcile_day(s, o, d, c, clock=lambda: t_1010, **kw),
            )
            before = _snapshot(tmp_path)
            rep = report.build_report(rep_min, off_root, None, 10, ["2330"])
            assert _snapshot(tmp_path) == before
        assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

        # Prior pass and prior readmitted reruns at 10:00Z / 10:10Z -> pending_official / 0 bars
        pass_store = _store(tmp_path / f"{mode}_pass")
        pass_store.put_symbol_day("2330", DAY, _bars())
        assert _run(pass_store, early_off).outcome == "pass"
        assert reconcile_symbol_day(pass_store, off, "2330", DAY, CFG, clock=lambda: t_1000).outcome == "pending_official"
        assert read_reconciled_rows(pass_store, "2330", DAY) == []

        rp_store = _store(tmp_path / f"{mode}_rp")
        rp_store.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_store, early_off).outcome == "fail"
        assert readmit_after_refetch(rp_store, early_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000).outcome == "pass"
        assert reconcile_symbol_day(rp_store, off, "2330", DAY, CFG, clock=lambda: t_1010).outcome == "pending_official"
        assert read_reconciled_rows(rp_store, "2330", DAY) == []

        # 12:00Z initial, readmit, and reruns -> pass / 271 bars
        res_1200 = reconcile_symbol_day(init_store, off, "2330", DAY, CFG, clock=lambda: t_1200)
        assert res_1200.outcome == "pass"
        assert res_1200.official_available_at == expected_iso
        assert len(read_reconciled_rows(init_store, "2330", DAY)) == 271

        q_1200 = readmit_after_refetch(q_store, off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1200)
        assert q_1200.outcome == "pass"
        assert q_1200.official_available_at == expected_iso
        assert len(read_reconciled_rows(q_store, "2330", DAY)) == 271

        pass_1200 = reconcile_symbol_day(pass_store, off, "2330", DAY, CFG, clock=lambda: t_1200)
        assert pass_1200.outcome == "pass"
        assert pass_1200.official_available_at == expected_iso
        assert len(read_reconciled_rows(pass_store, "2330", DAY)) == 271

        rp_1200 = reconcile_symbol_day(rp_store, off, "2330", DAY, CFG, clock=lambda: t_1200)
        assert rp_1200.outcome == "pass"
        assert rp_1200.official_available_at == expected_iso
        assert len(read_reconciled_rows(rp_store, "2330", DAY)) == 271

    # Unpatched build_report against future naive timestamp holds pending_official with zero writes.
    fut_line = _line(_quote("2330"), normalized_row=_quote("2330.TWSE", market="TW", available_time="2099-01-01T11:00:00"))
    fut_bars = tmp_path / "fut_bars"
    DailyBarsStore(fut_bars).write_records(
        [SimpleNamespace(source_id="s-f", metadata=json.loads(fut_line)["metadata"])],
        ingest_run_id="run",
    )
    fut_rf = _write_run_files(tmp_path / "fut_rf", [fut_line])
    for mode, root_dir in (("daily_bars", fut_bars), ("run_files", fut_rf)):
        monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
        rep_dir = tmp_path / f"fut_rep_{mode}"
        _store(rep_dir).put_symbol_day("2330", DAY, _bars())
        before_fut = _snapshot(tmp_path)
        fut_rep = report.build_report(rep_dir, root_dir, None, 10, ["2330"])
        assert _snapshot(tmp_path) == before_fut
        assert fut_rep["summary"]["outcome_counts"] == {"pending_official": 1}


@pytest.mark.parametrize(
    "avail_text,expected_dt,expected_0900,expected_1200",
    [
        (f"{DAY}T11:00:00Z", datetime(2026, 11, 10, 11, 0, tzinfo=timezone.utc), "pending_official", "pass"),
        (f"{DAY}T19:00:00+08:00", datetime(2026, 11, 10, 11, 0, tzinfo=timezone.utc), "pending_official", "pass"),
        (f"{DAY}T14:30:00+08:00", datetime(2026, 11, 10, 6, 30, tzinfo=timezone.utc), "pass", "pass"),
        (f"{DAY}T11:00:00+08:00", datetime(2026, 11, 10, 6, 30, tzinfo=timezone.utc), "pass", "pass"),
        (DAY, datetime(2026, 11, 10, 6, 30, tzinfo=timezone.utc), "pass", "pass"),
        ("2026-11-11", datetime(2026, 11, 11, 6, 30, tzinfo=timezone.utc), "pending_official", "pending_official"),
    ],
)
def test_adopted_available_time_controls_z_offset_and_date_only_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    avail_text: str,
    expected_dt: datetime,
    expected_0900: str,
    expected_1200: str,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    line = _line(_quote("2330"), normalized_row=_quote("2330.TWSE", market="TW", available_time=avail_text))
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    assert dbs.write_records(
        [SimpleNamespace(source_id="s-0", metadata=json.loads(line)["metadata"])],
        ingest_run_id="run",
    )["days_written"] == [DAY]
    rf_root = _write_run_files(tmp_path / "run_files", [line])

    t_0900 = NOW
    t_1200 = NOW + timedelta(hours=3)
    for mode, off_root in (("daily_bars", bars_root), ("run_files", rf_root)):
        monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", mode)
        off = OfficialDaily.from_snapshot(
            off_root,
            reader=mode,
            **({"session_date": DAY, "symbols": ["2330"]} if mode == "daily_bars" else {}),
        )
        row = off.rows_for("2330", DAY)[0]
        assert row.market == "TWSE"
        # DailyBarsStore stores raw norm available_time without body's 06:30Z floor for +08:00 < 06:30Z.
        if mode == "run_files":
            assert row.available_at == expected_dt
        elif avail_text == f"{DAY}T11:00:00+08:00":
            assert row.available_at == datetime(2026, 11, 10, 3, 0, tzinfo=timezone.utc)
        else:
            assert row.available_at == expected_dt

        store = _store(tmp_path / f"min_{mode}")
        store.put_symbol_day("2330", DAY, _bars())
        res_0900 = reconcile_symbol_day(store, off, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res_0900.outcome == expected_0900
        res_1200 = reconcile_symbol_day(store, off, "2330", DAY, CFG, clock=lambda: t_1200)
        assert res_1200.outcome == expected_1200
        assert len(read_reconciled_rows(store, "2330", DAY)) == (271 if expected_1200 == "pass" else 0)


def test_naive_body_meta_and_malformed_adopted_available_time_controls(tmp_path: Path) -> None:
    t_0900 = NOW
    t_1010 = NOW + timedelta(hours=1, minutes=10)
    t_1200 = NOW + timedelta(hours=3)
    naive_ts = f"{DAY}T11:00:00"

    for name, line in (
        ("body_naive", _line(_quote("2330.TWSE", available_time=naive_ts))),
        ("meta_naive", _line(_quote("2330"), venue="TWSE", available_time=naive_ts)),
    ):
        off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / name, [line]), reader="run_files")
        row = off.rows_for("2330", DAY)[0]
        assert row.market == "TWSE"
        assert row.available_at == datetime(2026, 11, 10, 11, 0, tzinfo=timezone.utc)
        store = _store(tmp_path / f"min_{name}")
        store.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(store, off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pending_official"
        assert reconcile_symbol_day(store, off, "2330", DAY, CFG, clock=lambda: t_1010).outcome == "pending_official"
        assert reconcile_symbol_day(store, off, "2330", DAY, CFG, clock=lambda: t_1200).outcome == "pass"
        assert len(read_reconciled_rows(store, "2330", DAY)) == 271

    bad_line = _line(
        _quote("2330"),
        normalized_row=_quote("2330.TWSE", market="TW", available_time="not-a-timestamp"),
    )
    bad_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "bad_ts", [bad_line]), reader="run_files")
    assert bad_off.rows_for("2330", DAY)[0].available_at is None
    bad_store = _store(tmp_path / "min_bad")
    bad_store.put_symbol_day("2330", DAY, _bars())
    assert reconcile_symbol_day(bad_store, bad_off, "2330", DAY, CFG, clock=lambda: t_1200).outcome == "pending_official"
    assert read_reconciled_rows(bad_store, "2330", DAY) == []


@pytest.mark.parametrize(
    "pair",
    [
        [("2330", "2330.TWSE"), ("6488", "2330.TPEX")],
        [("6488", "2330.TPEX"), ("2330", "2330.TWSE")],
    ],
)
def test_body_symbol_foreign_with_same_day_canonical_conflict_rejects_both_orders_and_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pair: list[tuple[str, str]]
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    lines = [
        _line(
            json.dumps(_quote(raw)),
            normalized_row=_quote(raw, symbol_canonical=canon, market="TW", trade_date=DAY),
        )
        for raw, canon in pair
    ]
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}
    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    # 1. daily_bars entry: write_records accepts both rows with 0 rejections, then quarantines.
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [
            SimpleNamespace(source_id=f"s-{idx}", metadata=json.loads(line)["metadata"])
            for idx, line in enumerate(lines)
        ],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [DAY]
    assert write_res["rejected"] == {}

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    db_rep_min = tmp_path / "db_rep_min"
    _store(db_rep_min).put_symbol_day("2330", DAY, _bars())
    before_db = _snapshot(tmp_path)
    db_rep = report.build_report(db_rep_min, bars_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before_db
    assert db_rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}

    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_store = _store(tmp_path / "db_min")
    db_store.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_store, db_off)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_markets"
    assert db_store.symbol_day_status("2330", DAY) == "quarantined"
    assert read_reconciled_rows(db_store, "2330", DAY) == []

    db_readmit = readmit_after_refetch(db_store, db_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert db_readmit.outcome == "official_row_conflict"
    assert db_readmit.reason == "conflicting_official_markets"
    assert read_reconciled_rows(db_store, "2330", DAY) == []

    # 2. run_files entry (full, scoped, report, initial, readmit, and prior pass/readmitted reruns).
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "run_files", lines)

    rf_rep_min = tmp_path / "rf_rep_min"
    _store(rf_rep_min).put_symbol_day("2330", DAY, _bars())
    before_rf = _snapshot(tmp_path)
    rf_rep = report.build_report(rf_rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before_rf
    assert rf_rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    rf_rep_np = rf_rep["non_pass"][0]
    assert rf_rep_np["reason"] == "conflicting_official_symbol_identity"
    assert rf_rep_np["official"]["symbol_identity_conflict"] is True
    assert {r["line_sha256"] for r in rf_rep_np["source_refs"]["official"]} == expected_hashes

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    # Foreign raw code 6488 never borrows 2330.TPEX market.
    rows_6488 = rf_full.rows_for("6488", DAY)
    assert len(rows_6488) == 1
    assert rows_6488[0].market is None
    assert rows_6488[0].market_claims == ()

    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean_off", [_line(_quote("2330.TWSE"))]), reader="run_files"
    )
    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        rows_2330 = off_view.rows_for("2330", DAY)
        assert len(rows_2330) == 2
        assert any(r.identity_conflict for r in rows_2330)
        assert all(r.market != "TPEX" for r in rows_2330)

        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = _run(st, off_view)
        assert res.outcome == "official_row_conflict"
        assert res.reason == "conflicting_official_symbol_identity"
        assert res.official["symbol_identity_conflict"] is True
        assert {r["line_sha256"] for r in res.source_refs["official"]} == expected_hashes
        assert st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(st, "2330", DAY) == []

        readmit = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
        assert readmit.outcome == "official_row_conflict"
        assert readmit.reason == "conflicting_official_symbol_identity"
        assert {r["line_sha256"] for r in readmit.source_refs["official"]} == expected_hashes
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert _run(pass_st, clean_off).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: later)
        assert pass_rerun.outcome == "official_row_conflict"
        assert pass_rerun.reason == "conflicting_official_symbol_identity"
        assert pass_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1))
        assert rp_rerun.outcome == "official_row_conflict"
        assert rp_rerun.reason == "conflicting_official_symbol_identity"
        assert rp_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

    if pair[0][0] == "2330":
        # Single foreign body line alone still rejects 2330 without borrowing 6488's OHLCV or market.
        solo_line = _line(
            json.dumps(_quote("6488", close=500.0)),
            normalized_row=_quote("6488", close=500.0, symbol_canonical="2330.TPEX", market="TW", trade_date=DAY),
        )
        solo_root = _write_run_files(tmp_path / "solo_off", [solo_line])
        solo_scoped = OfficialDaily.from_snapshot(solo_root, reader="run_files", session_date=DAY, symbols=["2330"])
        solo_st = _store(tmp_path / "solo_min")
        solo_st.put_symbol_day("2330", DAY, _bars())
        solo_res = _run(solo_st, solo_scoped)
        assert solo_res.outcome == "official_row_conflict"
        assert solo_res.reason == "conflicting_official_symbol_identity"
        assert solo_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(solo_st, "2330", DAY) == []

        # Other-day trade_date on the foreign line must NOT poison 2330 on DAY.
        other_day_lines = [
            lines[0],
            _line(
                json.dumps(_quote("6488")),
                normalized_row=_quote("6488", symbol_canonical="2330.TPEX", market="TW", trade_date="2026-11-09"),
            ),
        ]
        other_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "other_day_off", other_day_lines),
            reader="run_files",
            session_date=DAY,
            symbols=["2330"],
        )
        other_st = _store(tmp_path / "other_day_min")
        other_st.put_symbol_day("2330", DAY, _bars())
        assert _run(other_st, other_off).outcome == "pass"
        assert len(read_reconciled_rows(other_st, "2330", DAY)) == 271

        # Tail foreign-body canonical conflict witness is preserved under MAX_OFFICIAL_ROW_REFS=8.
        clean_line = _line(
            json.dumps(_quote("2330")),
            normalized_row=_quote("2330", symbol_canonical="2330.TWSE", market="TW", trade_date=DAY),
        )
        tail_foreign_line = _line(
            json.dumps(_quote("6488")),
            normalized_row=_quote("6488", symbol_canonical="2330.TPEX", market="TW", trade_date=DAY),
        )
        tail_hash = hashlib.sha256(tail_foreign_line.encode("utf-8")).hexdigest()
        clean_hash = hashlib.sha256(clean_line.encode("utf-8")).hexdigest()
        cap_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "cap_off", [clean_line for _ in range(99)] + [tail_foreign_line]),
            reader="run_files",
            session_date=DAY,
            symbols=["2330"],
        )
        cap_st = _store(tmp_path / "cap_min")
        cap_st.put_symbol_day("2330", DAY, _bars())
        cap_res = _run(cap_st, cap_off)
        assert cap_res.outcome == "official_row_conflict"
        assert cap_res.reason == "conflicting_official_symbol_identity"
        assert cap_res.official["rows_total"] == 100
        assert cap_res.source_refs["official_rows_total"] == 100
        assert len(cap_res.source_refs["official"]) == MAX_OFFICIAL_ROW_REFS
        assert {r["line_sha256"] for r in cap_res.source_refs["official"]} >= {clean_hash, tail_hash}


@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
def test_normalized_row_only_canonical_symbol_conflict_rejects_both_orders_and_keeps_skip_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    line_twse = _line(
        json.dumps(_quote("2330")),
        normalized_row=_quote("2330", symbol_canonical="2330.TWSE", market="TW", trade_date=DAY),
    )
    norm_tpex = _quote("2330", symbol_canonical="2330.TPEX", market="TW", trade_date=DAY)
    del norm_tpex["symbol"]
    line_tpex = _line(None, normalized_row=norm_tpex)
    lines = [line_twse, line_tpex] if order == "twse_first" else [line_tpex, line_twse]
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}
    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    # 1. daily_bars entry: 0 rejected by write_records, then quarantined.
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [
            SimpleNamespace(source_id=f"s-{idx}", metadata=json.loads(line)["metadata"])
            for idx, line in enumerate(lines)
        ],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [DAY]
    assert write_res["rejected"] == {}

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_min")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_st, db_off)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_markets"
    assert db_res.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    # 2. run_files entry across full, scoped, build_report, initial, readmit, and reruns.
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "run_files", lines)

    rf_rep_min = tmp_path / "rf_rep_min"
    _store(rf_rep_min).put_symbol_day("2330", DAY, _bars())
    before_rf = _snapshot(tmp_path)
    rf_rep = report.build_report(rf_rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before_rf
    assert rf_rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    rf_rep_np = rf_rep["non_pass"][0]
    assert rf_rep_np["reason"] == "conflicting_official_markets"
    assert rf_rep_np["official"]["markets"] == ["TPEX", "TWSE"]
    assert {r["line_sha256"] for r in rf_rep_np["source_refs"]["official"]} == expected_hashes

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean_off", [_line(_quote("2330.TWSE"))]), reader="run_files"
    )

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        assert len(off_view.rows_for("2330", DAY)) == 2

        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = _run(st, off_view)
        assert res.outcome == "official_row_conflict"
        assert res.reason == "conflicting_official_markets"
        assert res.official["markets"] == ["TPEX", "TWSE"]
        assert {r["line_sha256"] for r in res.source_refs["official"]} == expected_hashes
        assert st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(st, "2330", DAY) == []

        readmit = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
        assert readmit.outcome == "official_row_conflict"
        assert readmit.reason == "conflicting_official_markets"
        assert {r["line_sha256"] for r in readmit.source_refs["official"]} == expected_hashes
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert _run(pass_st, clean_off).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: later)
        assert pass_rerun.outcome == "official_row_conflict"
        assert pass_rerun.reason == "conflicting_official_markets"
        assert pass_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1))
        assert rp_rerun.outcome == "official_row_conflict"
        assert rp_rerun.reason == "conflicting_official_markets"
        assert rp_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

    if order == "twse_first":
        # 3. Provisional and missing-field skip rules are NOT relaxed.
        prov_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "prov_off",
                [
                    _line(
                        None,
                        normalized_row=norm_tpex,
                        collector_close={"provisional": True, "official": False},
                    )
                ],
            ),
            reader="run_files",
            diagnose_symbols=["2330"],
        )
        assert prov_off.line_counts["provisional_non_official"] == 1
        assert prov_off.line_counts["official_rows"] == 0
        assert DAY not in prov_off.dates_present
        assert prov_off.skip_cause("2330", DAY) == "provisional_non_official"
        prov_st = _store(tmp_path / "prov_min")
        prov_st.put_symbol_day("2330", DAY, _bars())
        assert _run(prov_st, prov_off).outcome == "pending_official"
        assert read_reconciled_rows(prov_st, "2330", DAY) == []

        no_date_norm = {k: v for k, v in norm_tpex.items() if k not in ("date", "trade_date")}
        no_date_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "no_date_off", [_line(None, normalized_row=no_date_norm)]),
            reader="run_files",
            diagnose_symbols=["2330"],
        )
        assert no_date_off.line_counts["missing_required_field"] == 1
        assert no_date_off.line_counts["official_rows"] == 0
        assert DAY not in no_date_off.dates_present
        assert no_date_off.unattributed_skips == 1

        no_close_norm = dict(norm_tpex)
        del no_close_norm["close"]
        no_vol_norm = dict(norm_tpex, volume=None)
        incomplete_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "incomplete_off",
                [_line(None, normalized_row=no_close_norm), _line(None, normalized_row=no_vol_norm)],
            ),
            reader="run_files",
            diagnose_symbols=["2330"],
        )
        assert incomplete_off.line_counts["missing_required_field"] == 2
        assert incomplete_off.line_counts["official_rows"] == 0
        assert incomplete_off.skip_cause("2330", DAY) == "missing_required_field"

        # 4. Cross-level body=None, norm=norm_tpex (no symbol) + outer meta symbol="6488" quarantines.
        cross_line = _line(None, normalized_row=norm_tpex, symbol="6488")
        cross_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "cross_off", [cross_line]),
            reader="run_files",
            session_date=DAY,
            symbols=["2330"],
        )
        cross_rows = cross_off.rows_for("2330", DAY)
        assert len(cross_rows) == 1
        assert cross_rows[0].identity_conflict is True
        assert cross_rows[0].market is None
        assert cross_rows[0].market_claims == ()
        cross_st = _store(tmp_path / "cross_min")
        cross_st.put_symbol_day("2330", DAY, _bars())
        cross_res = _run(cross_st, cross_off)
        assert cross_res.outcome == "official_row_conflict"
        assert cross_res.reason == "conflicting_official_symbol_identity"
        assert read_reconciled_rows(cross_st, "2330", DAY) == []

        # 5. Outer meta symbol_canonical with body=None and norm lacking symbol/symbol_canonical:
        # same-day conflicts with TWSE; mismatched formal trade_date is attributed to its formal
        # day (2026-11-09) rather than borrowed onto DAY, while genuinely missing symbol skips.
        bare_norm = dict(norm_tpex)
        del bare_norm["symbol_canonical"]
        meta_canon_line = _line(None, normalized_row=bare_norm, symbol_canonical="2330.TPEX")
        meta_canon_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "meta_canon_off", [line_twse, meta_canon_line]),
            reader="run_files",
            session_date=DAY,
            symbols=["2330"],
        )
        meta_canon_st = _store(tmp_path / "meta_canon_min")
        meta_canon_st.put_symbol_day("2330", DAY, _bars())
        meta_canon_res = _run(meta_canon_st, meta_canon_off)
        assert meta_canon_res.outcome == "official_row_conflict"
        assert meta_canon_res.reason == "conflicting_official_markets"
        assert read_reconciled_rows(meta_canon_st, "2330", DAY) == []

        mismatch_norm = dict(bare_norm, trade_date="2026-11-09")
        mismatch_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "mismatch_off",
                [_line(None, normalized_row=mismatch_norm, symbol_canonical="2330.TPEX")],
            ),
            reader="run_files",
        )
        assert mismatch_off.rows_for("2330", DAY) == []
        mismatch_prev = mismatch_off.rows_for("2330", "2026-11-09")
        assert len(mismatch_prev) == 1
        assert mismatch_prev[0].market_claims == ("TPEX",)
        assert mismatch_prev[0].identity_conflict is True

        no_sym_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "no_sym_off", [_line(None, normalized_row=bare_norm)]),
            reader="run_files",
        )
        assert no_sym_off.line_counts["missing_required_field"] == 1
        assert no_sym_off.line_counts["official_rows"] == 0


@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
@pytest.mark.parametrize("encoding", ["body_none", "body_json"])
def test_formal_trade_date_differs_from_body_date_rejects_conflict_across_all_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str, encoding: str
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    n_twse = _quote(
        "2330", day=DAY, trade_date=DAY, symbol_canonical="2330.TWSE", market="TW", available_time=AVAIL
    )
    n_tpex = _quote(
        "2330", day="2026-11-09", trade_date=DAY, symbol_canonical="2330.TPEX", market="TW", available_time=AVAIL
    )
    line_twse = _line(None if encoding == "body_none" else json.dumps(n_twse), normalized_row=n_twse)
    line_tpex = _line(None if encoding == "body_none" else json.dumps(n_tpex), normalized_row=n_tpex)
    lines = [line_twse, line_tpex] if order == "twse_first" else [line_tpex, line_twse]
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}
    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    # 1. DailyBarsStore writes 2 rows on DAY (0 rejected) and daily_bars reader rejects conflict.
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [
            SimpleNamespace(source_id=f"s-{idx}", metadata=json.loads(line)["metadata"])
            for idx, line in enumerate(lines)
        ],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [DAY]
    assert write_res["rejected"] == {}

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_min")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_st, db_off)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_markets"
    assert db_res.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    # 2. run_files full, scoped, build_report, initial, readmit, and prior pass/readmitted reruns all reject.
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "run_files", lines)

    rf_rep_min = tmp_path / "rf_rep_min"
    _store(rf_rep_min).put_symbol_day("2330", DAY, _bars())
    before_rf = _snapshot(tmp_path)
    rf_rep = report.build_report(rf_rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before_rf
    assert rf_rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    rf_np = rf_rep["non_pass"][0]
    assert rf_np["reason"] == "conflicting_official_markets_and_symbol_identity"
    assert rf_np["official"]["markets"] == ["TPEX", "TWSE"]
    assert rf_np["official"]["symbol_identity_conflict"] is True
    assert {r["line_sha256"] for r in rf_np["source_refs"]["official"]} == expected_hashes

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean_off", [_line(_quote("2330.TWSE"))]), reader="run_files"
    )

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        assert DAY in off_view.dates_present
        assert len(off_view.rows_for("2330", DAY)) == 2

        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = _run(st, off_view)
        assert res.outcome == "official_row_conflict"
        assert res.reason == "conflicting_official_markets_and_symbol_identity"
        assert res.official["markets"] == ["TPEX", "TWSE"]
        assert res.official["symbol_identity_conflict"] is True
        assert {r["line_sha256"] for r in res.source_refs["official"]} == expected_hashes
        assert st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(st, "2330", DAY) == []

        readmit = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
        assert readmit.outcome == "official_row_conflict"
        assert readmit.reason == "conflicting_official_markets_and_symbol_identity"
        assert {r["line_sha256"] for r in readmit.source_refs["official"]} == expected_hashes
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert _run(pass_st, clean_off).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: later)
        assert pass_rerun.outcome == "official_row_conflict"
        assert pass_rerun.reason == "conflicting_official_markets_and_symbol_identity"
        assert pass_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1))
        assert rp_rerun.outcome == "official_row_conflict"
        assert rp_rerun.reason == "conflicting_official_markets_and_symbol_identity"
        assert rp_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

    if order == "twse_first" and encoding == "body_none":
        # Cross-day no-borrow: 2026-11-09 row never borrows TPEX from trade_date=DAY.
        prev_rows = rf_full.rows_for("2330", "2026-11-09")
        assert len(prev_rows) == 1
        assert prev_rows[0].market is None
        assert prev_rows[0].market_claims == ()

        # Solo contradictory-date row, as_of_date=DAY, and full-meta (no normalized_row) also reject.
        as_of_norm = _quote("2330", day="2026-11-09", as_of_date=DAY, symbol_canonical="2330.TPEX", market="TW")
        meta_only_line = _line(
            json.dumps(_quote("2330", day="2026-11-09")),
            **_quote("2330.TPEX", day="2026-11-09", trade_date=DAY, market="TW"),
        )
        for tag, solo_lines in (
            ("solo", [line_tpex]),
            ("as_of", [_line(None, normalized_row=as_of_norm)]),
            ("meta_only", [meta_only_line]),
        ):
            s_off = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"solo_{tag}", solo_lines),
                reader="run_files",
                session_date=DAY,
                symbols=["2330"],
            )
            s_st = _store(tmp_path / f"solo_min_{tag}")
            s_st.put_symbol_day("2330", DAY, _bars())
            s_res = _run(s_st, s_off)
            assert s_res.outcome == "official_row_conflict"
            assert s_res.reason == "conflicting_official_symbol_identity"
            assert read_reconciled_rows(s_st, "2330", DAY) == []

        # Provisional and missing-field skip rules remain intact.
        prov_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "prov_off",
                [_line(None, normalized_row=n_tpex, collector_close={"provisional": True, "official": False})],
            ),
            reader="run_files",
            diagnose_symbols=["2330"],
        )
        assert prov_off.line_counts["provisional_non_official"] == 1
        assert prov_off.line_counts["official_rows"] == 0
        assert DAY not in prov_off.dates_present

        no_date_n = {k: v for k, v in n_tpex.items() if k not in ("date", "trade_date")}
        no_close_n = {k: v for k, v in n_tpex.items() if k != "close"}
        no_vol_n = dict(n_tpex, volume=None)
        skip_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "skip_off",
                [
                    _line(None, normalized_row=no_date_n),
                    _line(None, normalized_row=no_close_n),
                    _line(None, normalized_row=no_vol_n),
                ],
            ),
            reader="run_files",
            diagnose_symbols=["2330"],
        )
        assert skip_off.line_counts["missing_required_field"] == 3
        assert skip_off.line_counts["official_rows"] == 0
        assert DAY not in skip_off.dates_present

        # 99 clean TWSE lines + 1 tail contradictory-date TPEX line caps at MAX_OFFICIAL_ROW_REFS=8 with both witnesses.
        tail_hash = hashlib.sha256(line_tpex.encode("utf-8")).hexdigest()
        clean_hash = hashlib.sha256(line_twse.encode("utf-8")).hexdigest()
        cap_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "cap_off", [line_twse for _ in range(99)] + [line_tpex]),
            reader="run_files",
            session_date=DAY,
            symbols=["2330"],
        )
        cap_st = _store(tmp_path / "cap_min")
        cap_st.put_symbol_day("2330", DAY, _bars())
        cap_res = _run(cap_st, cap_off)
        assert cap_res.outcome == "official_row_conflict"
        assert cap_res.reason == "conflicting_official_markets_and_symbol_identity"
        assert cap_res.official["rows_total"] == 100
        assert cap_res.source_refs["official_rows_total"] == 100
        assert len(cap_res.source_refs["official"]) == MAX_OFFICIAL_ROW_REFS
        assert {r["line_sha256"] for r in cap_res.source_refs["official"]} >= {clean_hash, tail_hash}


@pytest.mark.parametrize("order", ["twse_first", "bare_late_first"])
def test_formal_meta_without_normalized_row_available_time_gates_all_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    vol = REGULAR + sum(CATS.values())
    late_ts = f"{DAY}T11:00:00Z"
    line_twse = _line(_quote("2330.TWSE", volume=vol), **_quote("2330.TWSE", volume=vol, market="TW", available_time=AVAIL))
    line_bare = _line(_quote("2330", volume=vol), **_quote("2330", volume=vol, market="TW", available_time=late_ts))
    lines = [line_twse, line_bare] if order == "twse_first" else [line_bare, line_twse]
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}
    t_1000 = NOW + timedelta(hours=1)
    t_1200 = NOW + timedelta(hours=3)
    fresh = _bars(fetched=f"{DAY}T09:30:00Z")

    # 1. DailyBarsStore writes 2 rows (0 rejected); daily_bars holds pending at 09:00Z and 10:00Z, passes at 12:00Z.
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [
            SimpleNamespace(source_id=f"s-{idx}", metadata=json.loads(line)["metadata"])
            for idx, line in enumerate(lines)
        ],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [DAY]
    assert write_res["rejected"] == {}
    (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
    (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
        "".join(json.dumps(c) + "\n" for c in _twse_components("2330")),
        encoding="utf-8",
    )
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_min")
    db_st.put_symbol_day("2330", DAY, _bars())
    assert reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: NOW).outcome == "pending_official"
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    db_q = _store(tmp_path / "db_qmin")
    db_q.put_symbol_day("2330", DAY, _bars(close=120.0))
    early_rf = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "early_rf", [line_twse], components=_twse_components("2330")),
        reader="run_files",
    )
    assert _run(db_q, early_rf).outcome == "fail"
    assert readmit_after_refetch(db_q, db_off, "2330", DAY, fresh, CFG, clock=lambda: t_1000).outcome == "pending_official"
    assert read_reconciled_rows(db_q, "2330", DAY) == []

    # 2. run_files full & scoped match daily_bars across 09:00Z initial, 10:00Z readmit, 12:00Z pass, and reruns.
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "run_files", lines, components=_twse_components("2330"))
    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        p0900 = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: NOW)
        assert p0900.outcome == "pending_official"
        assert p0900.reason == "official_row_not_yet_available"
        assert p0900.official_available_at == late_ts
        assert read_reconciled_rows(st, "2330", DAY) == []

        p1200 = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)
        assert p1200.outcome == "pass"
        assert p1200.official_available_at == late_ts
        assert p1200.reconciled_at == "2026-11-10T12:00:00Z"
        assert p1200.bar_availability_ts == "2026-11-10T12:00:00Z"
        assert p1200.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
        assert {r["line_sha256"] for r in p1200.source_refs["official_rows"]} == expected_hashes
        assert len(read_reconciled_rows(st, "2330", DAY)) == 271

        q_st = _store(tmp_path / f"rf_q_{label}")
        q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(q_st, early_rf).outcome == "fail"
        rm1000 = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh, CFG, clock=lambda: t_1000)
        assert rm1000.outcome == "pending_official"
        assert rm1000.official_available_at == late_ts
        assert read_reconciled_rows(q_st, "2330", DAY) == []

        rm1200 = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh, CFG, clock=lambda: t_1200)
        assert rm1200.outcome == "pass"
        assert rm1200.reconciled_at == "2026-11-10T12:00:00Z"
        assert rm1200.bar_availability_ts == "2026-11-10T12:00:00Z"
        assert len(read_reconciled_rows(q_st, "2330", DAY)) == 271

        # Prior 09:00Z pass / readmitted rerun withholds at 10:00Z and refreshes at 12:00Z.
        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert _run(pass_st, early_rf).outcome == "pass"
        assert reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000).outcome == "pending_official"
        assert read_reconciled_rows(pass_st, "2330", DAY) == []
        ref_pass = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)
        assert ref_pass.outcome == "pass" and ref_pass.unchanged is False
        assert len(read_reconciled_rows(pass_st, "2330", DAY)) == 271

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, early_rf).outcome == "fail"
        assert readmit_after_refetch(rp_st, early_rf, "2330", DAY, fresh, CFG, clock=lambda: t_1000 - timedelta(minutes=15)).outcome == "pass"
        assert reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000).outcome == "pending_official"
        assert read_reconciled_rows(rp_st, "2330", DAY) == []
        ref_rp = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)
        assert ref_rp.outcome == "pass" and ref_rp.unchanged is False
        assert len(read_reconciled_rows(rp_st, "2330", DAY)) == 271

    # 3. Future 2099-01-01T06:30:00Z holds read-only report pending with zero writes.
    fut_line = _line(
        _quote("2330", volume=vol),
        **_quote("2330", volume=vol, market="TW", available_time="2099-01-01T06:30:00Z"),
    )
    fut_lines = [line_twse, fut_line] if order == "twse_first" else [fut_line, line_twse]
    fut_rf = _write_run_files(tmp_path / "fut_rf", fut_lines, components=_twse_components("2330"))
    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, fut_rf, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

    if order == "twse_first":
        # Naive formal meta available_time uses UTC semantics; malformed fails closed; foreign/other-day does not leak.
        naive_line = _line(
            _quote("2330", volume=vol),
            **_quote("2330", volume=vol, market="TW", available_time=f"{DAY}T11:00:00"),
        )
        naive_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "naive_rf", [line_twse, naive_line], components=_twse_components("2330")),
            reader="run_files",
        )
        assert naive_off.rows_for("2330", DAY)[1].available_at == datetime(2026, 11, 10, 11, 0, tzinfo=timezone.utc)

        bad_line = _line(
            _quote("2330", volume=vol),
            **_quote("2330", volume=vol, market="TW", available_time="not-a-timestamp"),
        )
        bad_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "bad_rf", [line_twse, bad_line], components=_twse_components("2330")),
            reader="run_files",
        )
        bad_st = _store(tmp_path / "bad_min")
        bad_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(bad_st, bad_off, "2330", DAY, CFG, clock=lambda: t_1200).outcome == "pending_official"

        for foreign_meta in (
            _quote("6488", volume=vol, market="TW", available_time="2099-01-01T06:30:00Z"),
            _quote("2330", day="2026-11-09", volume=vol, market="TW", available_time="2099-01-01T06:30:00Z"),
        ):
            clean_off = OfficialDaily.from_snapshot(
                _write_run_files(
                    tmp_path / f"clean_{foreign_meta['symbol']}_{foreign_meta['date']}",
                    [_line(_quote("2330.TWSE", volume=vol), **foreign_meta)],
                    components=_twse_components("2330"),
                ),
                reader="run_files",
            )
            assert clean_off.rows_for("2330", DAY)[0].available_at == datetime(2026, 11, 10, 6, 30, tzinfo=timezone.utc)


@pytest.mark.parametrize("total_rows", [9, 16])
def test_chosen_primary_ref_always_within_eight_retained_official_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, total_rows: int
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    bare_count = total_rows - 1
    lines = [_line(_quote("2330"), source_id=f"bare-{i}") for i in range(1, bare_count + 1)]
    lines.append(_line(_quote("2330.TWSE"), source_id=f"twse-{total_rows}"))
    off_root = _write_run_files(tmp_path / "off", lines)

    minutes_root = tmp_path / "minutes"
    store = _store(minutes_root)
    store.put_symbol_day("2330", DAY, _bars())

    before = _snapshot(tmp_path)
    rep = report.build_report(minutes_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"pass": 1}

    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    res = _run(store, official)
    assert res.outcome == "pass"

    expected_lines = [*range(1, MAX_OFFICIAL_ROW_REFS), total_rows]
    for refs in (res.source_refs, read_record(store, "2330", DAY)["source_refs"]):
        assert refs["official"]["line"] == total_rows
        assert len(refs["official_rows"]) == MAX_OFFICIAL_ROW_REFS
        assert [r["line"] for r in refs["official_rows"]] == expected_lines
        assert refs["official"] in refs["official_rows"]
        distinct_hashes = {refs["official"]["line_sha256"]} | {
            r["line_sha256"] for r in refs["official_rows"]
        }
        assert len(distinct_hashes) == MAX_OFFICIAL_ROW_REFS
        assert refs["official_rows_total"] == total_rows
        assert len(str(refs["official_rows_sha256"])) == 64

    # Mutation of omitted line 8 is still detected via official_rows_sha256.
    mutated_lines = list(lines)
    mutated_lines[MAX_OFFICIAL_ROW_REFS - 1] = _line(_quote("2330"), source_id="bare-8-mutated")
    mut_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "off_mut", mutated_lines), reader="run_files")
    mut_res = reconcile_symbol_day(store, mut_off, "2330", DAY, CFG, clock=lambda: NOW + timedelta(minutes=15))
    assert mut_res.outcome == "pass"
    assert mut_res.unchanged is False
    assert mut_res.source_refs["official_rows_sha256"] != res.source_refs["official_rows_sha256"]

    # readmit_after_refetch shares the same bounded official_rows contract.
    q_store = _store(tmp_path / "qminutes")
    q_store.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(q_store, official).outcome == "fail"
    rm_res = readmit_after_refetch(
        q_store,
        official,
        "2330",
        DAY,
        _bars(fetched=f"{DAY}T09:30:00Z"),
        CFG,
        clock=lambda: NOW + timedelta(hours=1),
    )
    assert rm_res.outcome == "pass"
    assert rm_res.source_refs["official"] in rm_res.source_refs["official_rows"]
    assert len(rm_res.source_refs["official_rows"]) == MAX_OFFICIAL_ROW_REFS


@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
@pytest.mark.parametrize("outer_key", ["symbol_canonical", "symbol"])
def test_outer_meta_symbol_other_day_formal_row_rejects_conflict_across_all_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str, outer_key: str
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    line_twse = _line(
        None,
        normalized_row=_quote("2330", trade_date=DAY, symbol_canonical="2330.TWSE", market="TW"),
    )
    n_tpex = _quote("2330", day="2026-11-09", trade_date=DAY, market="TW", available_time=AVAIL)
    del n_tpex["symbol"]
    line_tpex = _line(None, normalized_row=n_tpex, **{outer_key: "2330.TPEX"})
    lines = [line_twse, line_tpex] if order == "twse_first" else [line_tpex, line_twse]
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}
    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    # 1. DailyBarsStore writes 2 rows on DAY (0 rejected) and daily_bars reader rejects conflict.
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [
            SimpleNamespace(source_id=f"s-{idx}", metadata=json.loads(line)["metadata"])
            for idx, line in enumerate(lines)
        ],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [DAY]
    assert write_res["rejected"] == {}

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_min")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_st, db_off)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_markets"
    assert db_res.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    # 2. run_files full, scoped, build_report, initial, readmit, and prior pass/readmitted reruns all reject.
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "run_files", lines)

    rf_rep_min = tmp_path / "rf_rep_min"
    _store(rf_rep_min).put_symbol_day("2330", DAY, _bars())
    before_rf = _snapshot(tmp_path)
    rf_rep = report.build_report(rf_rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before_rf
    assert rf_rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    rf_np = rf_rep["non_pass"][0]
    assert rf_np["reason"] == "conflicting_official_markets_and_symbol_identity"
    assert rf_np["official"]["markets"] == ["TPEX", "TWSE"]
    assert {r["line_sha256"] for r in rf_np["source_refs"]["official"]} == expected_hashes

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean_off", [_line(_quote("2330.TWSE"))]), reader="run_files"
    )

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        assert DAY in off_view.dates_present
        assert len(off_view.rows_for("2330", DAY)) == 2
        assert off_view.rows_for("2330", "2026-11-09") == []

        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = _run(st, off_view)
        assert res.outcome == "official_row_conflict"
        assert res.reason == "conflicting_official_markets_and_symbol_identity"
        assert res.official["markets"] == ["TPEX", "TWSE"]
        assert {r["line_sha256"] for r in res.source_refs["official"]} == expected_hashes
        assert st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(st, "2330", DAY) == []

        # Do not borrow the formal row onto 2026-11-09 either.
        prev_st = _store(tmp_path / f"rf_prev_{label}")
        prev_st.put_symbol_day("2330", "2026-11-09", _bars(day="2026-11-09", fetched="2026-11-09T08:00:00Z"))
        prev_res = reconcile_symbol_day(
            prev_st,
            off_view,
            "2330",
            "2026-11-09",
            CFG,
            clock=lambda: datetime(2026, 11, 9, 9, 0, tzinfo=timezone.utc),
        )
        assert prev_res.outcome == ("no_official_row" if label == "full" else "pending_official")
        assert read_reconciled_rows(prev_st, "2330", "2026-11-09") == []

        readmit = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
        assert readmit.outcome == "official_row_conflict"
        assert readmit.reason == "conflicting_official_markets_and_symbol_identity"
        assert {r["line_sha256"] for r in readmit.source_refs["official"]} == expected_hashes
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert _run(pass_st, clean_off).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: later)
        assert pass_rerun.outcome == "official_row_conflict"
        assert pass_rerun.reason == "conflicting_official_markets_and_symbol_identity"
        assert pass_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1))
        assert rp_rerun.outcome == "official_row_conflict"
        assert rp_rerun.reason == "conflicting_official_markets_and_symbol_identity"
        assert rp_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

    if order == "twse_first" and outer_key == "symbol_canonical":
        # Outer event_time must not hide the conflict either.
        evt_lines = [
            line_twse,
            _line(None, normalized_row=n_tpex, symbol_canonical="2330.TPEX", event_time="2026-11-11T06:30:00Z"),
        ]
        evt_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "evt_off", evt_lines),
            reader="run_files",
            session_date=DAY,
            symbols=["2330"],
        )
        evt_st = _store(tmp_path / "evt_min")
        evt_st.put_symbol_day("2330", DAY, _bars())
        evt_res = _run(evt_st, evt_off)
        assert evt_res.outcome == "official_row_conflict"
        assert evt_res.reason == "conflicting_official_markets_and_symbol_identity"
        assert read_reconciled_rows(evt_st, "2330", DAY) == []

        # Provisional and truly missing-field rows still skip cleanly.
        prov_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "prov_off",
                [
                    _line(
                        None,
                        normalized_row=n_tpex,
                        symbol_canonical="2330.TPEX",
                        collector_close={"provisional": True, "official": False},
                    )
                ],
            ),
            reader="run_files",
            diagnose_symbols=["2330"],
        )
        assert prov_off.line_counts["provisional_non_official"] == 1
        assert prov_off.line_counts["official_rows"] == 0
        assert DAY not in prov_off.dates_present

        no_date_n = {k: v for k, v in n_tpex.items() if k not in ("date", "trade_date")}
        no_close_n = {k: v for k, v in n_tpex.items() if k != "close"}
        no_vol_n = dict(n_tpex, volume=None)
        skip_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "skip_off",
                [
                    _line(None, normalized_row=n_tpex),  # no symbol anywhere
                    _line(None, normalized_row=no_date_n, symbol_canonical="2330.TPEX"),
                    _line(None, normalized_row=no_close_n, symbol_canonical="2330.TPEX"),
                    _line(None, normalized_row=no_vol_n, symbol_canonical="2330.TPEX"),
                ],
            ),
            reader="run_files",
        )
        assert skip_off.line_counts["missing_required_field"] == 4
        assert skip_off.line_counts["official_rows"] == 0
        assert DAY not in skip_off.dates_present


@pytest.mark.parametrize(
    "rep_mode",
    [
        "symbol_canonical_only",
        "symbol_suffixed_only",
        "bare_plus_canonical",
        "separate_body_suffixed",
    ],
)
def test_contradictory_trade_date_suffix_never_binds_across_days_all_representations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rep_mode: str
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    vol = REGULAR + sum(CATS.values())

    def _build_line(trade_day: str, mode: str) -> str:
        if mode == "symbol_canonical_only":
            norm = _quote(
                "2330", day=DAY, trade_date=trade_day, symbol_canonical="2330.TWSE", market="TW",
                volume=vol, available_time=AVAIL,
            )
            del norm["symbol"]
            return _line(None, normalized_row=norm)
        if mode == "symbol_suffixed_only":
            norm = _quote(
                "2330.TWSE", day=DAY, trade_date=trade_day, market="TW", volume=vol, available_time=AVAIL,
            )
            return _line(None, normalized_row=norm)
        if mode == "bare_plus_canonical":
            norm = _quote(
                "2330", day=DAY, trade_date=trade_day, symbol_canonical="2330.TWSE", market="TW",
                volume=vol, available_time=AVAIL,
            )
            return _line(None, normalized_row=norm)
        return _line(
            json.dumps(_quote("2330.TWSE", day=DAY, volume=vol, available_time=AVAIL)),
            normalized_row=_quote(
                "2330.TWSE", day=trade_day, trade_date=trade_day, market="TW", volume=vol, available_time=AVAIL,
            ),
        )

    line = _build_line("2026-11-09", rep_mode)

    # 1. DailyBarsStore writes only 2026-11-09, never DAY.
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [SimpleNamespace(source_id="s-0", metadata=json.loads(line)["metadata"])],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == ["2026-11-09"]
    assert (bars_root / "daily_bars" / f"date={DAY}").exists() is False

    # 2. run_files on DAY never binds TWSE from contradictory 2026-11-09 formal identity.
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "run_files", [line], components=_twse_components("2330"))

    rf_rep_min = tmp_path / "rf_rep_min"
    _store(rf_rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rf_rep = report.build_report(rf_rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rf_rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        rows = off_view.rows_for("2330", DAY)
        assert len(rows) == 1
        assert rows[0].symbol == "2330"
        assert rows[0].market is None
        assert rows[0].identity_conflict is True
        assert rows[0].market_claims == (("TWSE",) if rep_mode == "separate_body_suffixed" else ())

        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = _run(st, off_view)
        assert res.outcome == "official_row_conflict"
        assert res.reason == "conflicting_official_symbol_identity"
        assert read_reconciled_rows(st, "2330", DAY) == []

        readmit = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
        assert readmit.outcome == "official_row_conflict"
        assert readmit.reason == "conflicting_official_symbol_identity"
        assert read_reconciled_rows(st, "2330", DAY) == []

    # 3. Same-day controls still pass with comparable_volume=REGULAR and 271 readable bars.
    if rep_mode != "separate_body_suffixed":
        ctrl_root = _write_run_files(
            tmp_path / "ctrl_rf", [_build_line(DAY, rep_mode)], components=_twse_components("2330")
        )
        ctrl_off = OfficialDaily.from_snapshot(ctrl_root, reader="run_files", session_date=DAY, symbols=["2330"])
        ctrl_st = _store(tmp_path / "ctrl_min")
        ctrl_st.put_symbol_day("2330", DAY, _bars())
        ctrl_res = _run(ctrl_st, ctrl_off)
        assert ctrl_res.outcome == "pass"
        assert ctrl_res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
        assert len(read_reconciled_rows(ctrl_st, "2330", DAY)) == 271


@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
@pytest.mark.parametrize("rep_mode", ["volume_shares", "meta_close", "separate_body_no_symbol"])
def test_same_day_formal_incomplete_body_rejects_cross_market_conflict_across_all_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str, rep_mode: str
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    a = _quote("2330.TWSE", market="TW", trade_date=DAY)
    line_twse = _line(None, normalized_row=a)

    b_base = _quote("2330.TPEX", market="TW", trade_date=DAY)
    if rep_mode == "volume_shares":
        b = dict(b_base)
        b["volume_shares"] = b.pop("volume")
        line_tpex = _line(None, normalized_row=b)
    elif rep_mode == "meta_close":
        b = dict(b_base)
        close_val = b.pop("close")
        line_tpex = _line(None, normalized_row=b, close=close_val)
    else:
        body_no_sym = {k: v for k, v in b_base.items() if k != "symbol"}
        line_tpex = _line(json.dumps(body_no_sym), normalized_row=dict(b_base))

    lines = [line_twse, line_tpex] if order == "twse_first" else [line_tpex, line_twse]
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}
    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    # 1. DailyBarsStore writes 2 rows on DAY (0 rejected) and daily_bars scoped reader rejects conflict.
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [
            SimpleNamespace(source_id=f"s-{idx}", metadata=json.loads(line)["metadata"])
            for idx, line in enumerate(lines)
        ],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [DAY]
    assert write_res["rejected"] == {}

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_min")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_st, db_off)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_markets"
    assert db_res.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    # 2. run_files build_report, full, scoped, initial reconcile, readmit, and prior pass/readmitted reruns all reject.
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "run_files", lines)

    rf_rep_min = tmp_path / "rf_rep_min"
    _store(rf_rep_min).put_symbol_day("2330", DAY, _bars())
    before_rf = _snapshot(tmp_path)
    rf_rep = report.build_report(rf_rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before_rf
    assert rf_rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rf_rep["official_read_diagnostics"]["lines"]["official_rows"] == 2
    assert rf_rep["official_read_diagnostics"]["lines"]["missing_required_field"] == 0
    rf_np = rf_rep["non_pass"][0]
    assert rf_np["reason"] == "conflicting_official_markets"
    assert rf_np["official"]["markets"] == ["TPEX", "TWSE"]
    assert {r["line_sha256"] for r in rf_np["source_refs"]["official"]} == expected_hashes

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean_off", [line_twse]), reader="run_files"
    )

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        assert DAY in off_view.dates_present
        assert len(off_view.rows_for("2330", DAY)) == 2

        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = _run(st, off_view)
        assert res.outcome == "official_row_conflict"
        assert res.reason == "conflicting_official_markets"
        assert res.official["markets"] == ["TPEX", "TWSE"]
        assert {r["line_sha256"] for r in res.source_refs["official"]} == expected_hashes
        assert st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(st, "2330", DAY) == []

        readmit = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
        assert readmit.outcome == "official_row_conflict"
        assert readmit.reason == "conflicting_official_markets"
        assert {r["line_sha256"] for r in readmit.source_refs["official"]} == expected_hashes
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert _run(pass_st, clean_off).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: later)
        assert pass_rerun.outcome == "official_row_conflict"
        assert pass_rerun.unchanged is False
        assert pass_rerun.reason == "conflicting_official_markets"
        assert pass_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1))
        assert rp_rerun.outcome == "official_row_conflict"
        assert rp_rerun.unchanged is False
        assert rp_rerun.reason == "conflicting_official_markets"
        assert rp_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

    if order == "twse_first" and rep_mode == "volume_shares":
        # Separate complete body (close=104) + normalized_row (close=105) on DAY rejects OHLCV conflict.
        diff_line = _line(
            json.dumps(_quote("2330.TWSE")),
            normalized_row=_quote("2330.TWSE", market="TW", trade_date=DAY, close=105),
        )
        diff_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "diff_off", [diff_line]), reader="run_files")
        diff_st = _store(tmp_path / "diff_min")
        diff_st.put_symbol_day("2330", DAY, _bars())
        diff_res = _run(diff_st, diff_off)
        assert diff_res.outcome == "official_row_conflict"
        assert diff_res.reason == "conflicting_official_rows"
        assert read_reconciled_rows(diff_st, "2330", DAY) == []

        # Separate incomplete body with foreign symbol="6488" + normalized_row 2330.TPEX quarantines 2330 and never borrows onto 6488.
        foreign_line = _line(json.dumps({"symbol": "6488", "date": DAY}), normalized_row=dict(b_base))
        foreign_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "foreign_off", [foreign_line]), reader="run_files"
        )
        assert foreign_off.rows_for("6488", DAY) == []
        f_rows = foreign_off.rows_for("2330", DAY)
        assert len(f_rows) == 1 and f_rows[0].identity_conflict is True
        foreign_st = _store(tmp_path / "foreign_min")
        foreign_st.put_symbol_day("2330", DAY, _bars())
        foreign_res = _run(foreign_st, foreign_off)
        assert foreign_res.outcome == "official_row_conflict"
        assert read_reconciled_rows(foreign_st, "2330", DAY) == []

        # Provisional collector_close skips as provisional_non_official even when formal volume_shares is present.
        prov_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "prov_off",
                [_line(None, normalized_row=dict(b), collector_close={"provisional": True, "official": False})],
            ),
            reader="run_files",
            diagnose_symbols=["2330"],
        )
        assert prov_off.line_counts["provisional_non_official"] == 1
        assert prov_off.line_counts["official_rows"] == 0
        assert DAY not in prov_off.dates_present

        # Truly missing fields still skip as missing_required_field.
        no_date = {k: v for k, v in b.items() if k not in ("date", "trade_date")}
        no_date_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "no_date_off", [_line(None, normalized_row=no_date)]),
            reader="run_files",
        )
        assert no_date_off.line_counts["missing_required_field"] == 1
        assert no_date_off.line_counts["official_rows"] == 0
        assert DAY not in no_date_off.dates_present

        no_close = {k: v for k, v in b.items() if k != "close"}
        no_sym = {k: v for k, v in b.items() if k != "symbol"}
        skip_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "skip_off",
                [
                    _line(None, normalized_row=no_close),
                    _line(None, normalized_row=no_sym),
                ],
            ),
            reader="run_files",
        )
        assert skip_off.line_counts["missing_required_field"] == 2
        assert skip_off.line_counts["official_rows"] == 0
        assert skip_off.rows_for("2330", DAY) == []

        # Cross-day volume_shares (body.date=DAY, trade_date="2026-11-09") stays off DAY and marks 2026-11-09 conflict.
        xday = _quote("2330.TPEX", day=DAY, trade_date="2026-11-09", market="TW")
        xday["volume_shares"] = xday.pop("volume")
        xday_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "xday_off", [_line(None, normalized_row=xday)]), reader="run_files"
        )
        assert xday_off.rows_for("2330", DAY) == []
        xday_rows = xday_off.rows_for("2330", "2026-11-09")
        assert len(xday_rows) == 1 and xday_rows[0].identity_conflict is True


@pytest.mark.parametrize("order", ["twse_first", "alias_first"])
@pytest.mark.parametrize("alias_case", ["late_avail", "close_conflict", "volume_conflict", "same_valid_alias"])
def test_same_day_formal_bare_alias_availability_and_ohlcv_conflicts_match_daily_bars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str, alias_case: str
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    a = _quote("2330.TWSE", market="TW", trade_date=DAY)
    b = _quote("2330", market="TW", trade_date=DAY)
    b["volume_shares"] = b.pop("volume")
    if alias_case == "late_avail":
        b["available_time"] = f"{DAY}T11:00:00Z"
    elif alias_case == "close_conflict":
        b["close"] = 105
    elif alias_case == "volume_conflict":
        b["volume_shares"] = 26_000_000

    line_twse = _line(None, normalized_row=a)
    line_alias = _line(None, normalized_row=b)
    lines = [line_twse, line_alias] if order == "twse_first" else [line_alias, line_twse]
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}
    t_0900 = NOW
    t_1000 = NOW + timedelta(hours=1)
    t_1200 = NOW + timedelta(hours=3)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    # 1. DailyBarsStore writes 2 rows on DAY (0 rejected).
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [
            SimpleNamespace(source_id=f"s-{idx}", metadata=json.loads(line)["metadata"])
            for idx, line in enumerate(lines)
        ],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [DAY]
    assert write_res["rejected"] == {}

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_min")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "run_files", lines)
    rf_rep_min = tmp_path / "rf_rep_min"
    _store(rf_rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rf_rep = report.build_report(rf_rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean_off", [line_twse]), reader="run_files")

    if alias_case == "late_avail":
        assert db_res.outcome == "pending_official"
        assert db_res.reason == "official_row_not_yet_available"
        assert db_res.official_available_at == "2026-11-10T11:00:00Z"
        assert read_reconciled_rows(db_st, "2330", DAY) == []

        assert rf_rep["summary"]["outcome_counts"] == {"pass": 1}
        before_ro = _snapshot(rf_rep_min)
        ro_res = reconcile_day(
            _store(rf_rep_min),
            rf_scoped,
            DAY,
            CFG,
            clock=lambda: t_0900,
            write=False,
        )
        assert _snapshot(rf_rep_min) == before_ro
        assert len(ro_res) == 1 and ro_res[0].outcome == "pending_official"

        for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
            assert len(off_view.rows_for("2330", DAY)) == 2
            st = _store(tmp_path / f"rf_{label}")
            st.put_symbol_day("2330", DAY, _bars())
            res_09 = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
            assert res_09.outcome == "pending_official"
            assert res_09.reason == "official_row_not_yet_available"
            assert res_09.official_available_at == "2026-11-10T11:00:00Z"
            assert read_reconciled_rows(st, "2330", DAY) == []

            res_12 = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)
            assert res_12.outcome == "pass"
            assert res_12.official_available_at == "2026-11-10T11:00:00Z"
            assert {r["line_sha256"] for r in res_12.source_refs["official_rows"]} == expected_hashes
            assert len(read_reconciled_rows(st, "2330", DAY)) == 271

            q_st = _store(tmp_path / f"rf_q_{label}")
            q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(q_st, clean_off).outcome == "fail"
            rm_10 = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
            assert rm_10.outcome == "pending_official"
            assert rm_10.official_available_at == "2026-11-10T11:00:00Z"
            assert read_reconciled_rows(q_st, "2330", DAY) == []
            rm_12 = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1200)
            assert rm_12.outcome == "pass"
            assert len(read_reconciled_rows(q_st, "2330", DAY)) == 271

            pass_st = _store(tmp_path / f"rf_pass_{label}")
            pass_st.put_symbol_day("2330", DAY, _bars())
            assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
            withheld = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
            assert withheld.outcome == "pending_official"
            assert read_reconciled_rows(pass_st, "2330", DAY) == []
            ref_pass = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)
            assert ref_pass.outcome == "pass" and ref_pass.unchanged is False
            assert len(read_reconciled_rows(pass_st, "2330", DAY)) == 271

            rp_st = _store(tmp_path / f"rf_rp_{label}")
            rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(rp_st, clean_off).outcome == "fail"
            assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)).outcome == "pass"
            assert reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000).outcome == "pending_official"
            assert read_reconciled_rows(rp_st, "2330", DAY) == []
            ref_rp = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)
            assert ref_rp.outcome == "pass" and ref_rp.unchanged is False
            assert len(read_reconciled_rows(rp_st, "2330", DAY)) == 271

        if order == "twse_first":
            fut_b = dict(b, available_time="2099-01-01T06:30:00Z")
            fut_rf = _write_run_files(tmp_path / "fut_rf", [line_twse, _line(None, normalized_row=fut_b)])
            fut_min = tmp_path / "fut_min"
            _store(fut_min).put_symbol_day("2330", DAY, _bars())
            before_fut = _snapshot(tmp_path)
            fut_rep = report.build_report(fut_min, fut_rf, None, 10, ["2330"])
            assert _snapshot(tmp_path) == before_fut
            assert fut_rep["summary"]["outcome_counts"] == {"pending_official": 1}

    elif alias_case in ("close_conflict", "volume_conflict"):
        assert db_res.outcome == "official_row_conflict"
        assert db_res.reason == "conflicting_official_rows"
        assert read_reconciled_rows(db_st, "2330", DAY) == []

        assert rf_rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
        assert rf_rep["non_pass"][0]["reason"] == "conflicting_official_rows"
        assert {r["line_sha256"] for r in rf_rep["non_pass"][0]["source_refs"]["official"]} == expected_hashes

        for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
            assert len(off_view.rows_for("2330", DAY)) == 2
            st = _store(tmp_path / f"rf_{label}")
            st.put_symbol_day("2330", DAY, _bars())
            res = _run(st, off_view)
            assert res.outcome == "official_row_conflict"
            assert res.reason == "conflicting_official_rows"
            assert {r["line_sha256"] for r in res.source_refs["official"]} == expected_hashes
            assert read_reconciled_rows(st, "2330", DAY) == []

            readmit = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
            assert readmit.outcome == "official_row_conflict"
            assert readmit.reason == "conflicting_official_rows"
            assert read_reconciled_rows(st, "2330", DAY) == []

            pass_st = _store(tmp_path / f"rf_pass_{label}")
            pass_st.put_symbol_day("2330", DAY, _bars())
            assert _run(pass_st, clean_off).outcome == "pass"
            rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
            assert rerun.outcome == "official_row_conflict"
            assert rerun.unchanged is False
            assert read_reconciled_rows(pass_st, "2330", DAY) == []

            rp_st = _store(tmp_path / f"rf_rp_{label}")
            rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(rp_st, clean_off).outcome == "fail"
            assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000).outcome == "pass"
            rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)
            assert rp_rerun.outcome == "official_row_conflict"
            assert rp_rerun.unchanged is False
            assert read_reconciled_rows(rp_st, "2330", DAY) == []

    else:
        assert db_res.outcome == "pass"
        assert len(read_reconciled_rows(db_st, "2330", DAY)) == 271
        assert rf_rep["summary"]["outcome_counts"] == {"pass": 1}

        for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
            assert len(off_view.rows_for("2330", DAY)) == 2
            st = _store(tmp_path / f"rf_{label}")
            st.put_symbol_day("2330", DAY, _bars())
            res = _run(st, off_view)
            assert res.outcome == "pass"
            assert {r["line_sha256"] for r in res.source_refs["official_rows"]} == expected_hashes
            assert len(read_reconciled_rows(st, "2330", DAY)) == 271

            q_st = _store(tmp_path / f"rf_q_{label}")
            q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(q_st, clean_off).outcome == "fail"
            rm = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
            assert rm.outcome == "pass"
            assert {r["line_sha256"] for r in rm.source_refs["official_rows"]} == expected_hashes
            assert len(read_reconciled_rows(q_st, "2330", DAY)) == 271


@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
@pytest.mark.parametrize(
    "rep_mode",
    [
        "body_no_date_with_norm",
        "meta_only_formal",
        "meta_only_formal_no_date",
        "norm_only_trade_date",
        "body_blank_date_with_norm",
        "body_invalid_date_with_norm",
        "body_text_non_provisional_with_norm",
    ],
)
def test_body_missing_date_formal_sources_reject_cross_market_conflict_all_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str, rep_mode: str
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    a = _quote("2330.TWSE", market="TW", trade_date=DAY)
    b = _quote("2330.TPEX", market="TW", trade_date=DAY)
    line_twse = _line(None, normalized_row=a)
    if rep_mode == "body_no_date_with_norm":
        line_tpex = _line(json.dumps({k: v for k, v in b.items() if k != "date"}), normalized_row=dict(b))
    elif rep_mode == "meta_only_formal":
        line_tpex = _line(None, **b)
    elif rep_mode == "meta_only_formal_no_date":
        line_tpex = _line(None, **{k: v for k, v in b.items() if k != "date"})
    elif rep_mode == "norm_only_trade_date":
        line_tpex = _line(None, normalized_row={k: v for k, v in b.items() if k != "date"})
    elif rep_mode == "body_blank_date_with_norm":
        line_tpex = _line(json.dumps({**b, "date": ""}), normalized_row=dict(b))
    elif rep_mode == "body_invalid_date_with_norm":
        line_tpex = _line(json.dumps({**b, "date": "not-a-date"}), normalized_row=dict(b))
    else:
        line_tpex = _line("RAW-TEXT 2330", normalized_row=dict(b))

    lines = [line_twse, line_tpex] if order == "twse_first" else [line_tpex, line_twse]
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}
    later = NOW + timedelta(hours=1)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    # 1. DailyBarsStore writes 2 rows on DAY (0 rejected) and daily_bars rejects conflict.
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    write_res = dbs.write_records(
        [
            SimpleNamespace(source_id=f"s-{idx}", metadata=json.loads(line)["metadata"])
            for idx, line in enumerate(lines)
        ],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [DAY]
    assert write_res["rejected"] == {}

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_min")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_st, db_off)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_markets"
    assert db_res.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    # 2. run_files build_report, full, scoped, initial reconcile, readmit, and prior pass/readmitted reruns all reject.
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "run_files", lines)

    rf_rep_min = tmp_path / "rf_rep_min"
    _store(rf_rep_min).put_symbol_day("2330", DAY, _bars())
    before_rf = _snapshot(tmp_path)
    rf_rep = report.build_report(rf_rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before_rf
    assert rf_rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rf_rep["official_read_diagnostics"]["lines"]["official_rows"] == 2
    assert rf_rep["official_read_diagnostics"]["lines"]["missing_required_field"] == 0
    assert rf_rep["official_read_diagnostics"]["lines"]["parse_failed"] == 0
    rf_np = rf_rep["non_pass"][0]
    assert rf_np["reason"] == "conflicting_official_markets"
    assert rf_np["official"]["markets"] == ["TPEX", "TWSE"]
    assert {r["line_sha256"] for r in rf_np["source_refs"]["official"]} == expected_hashes

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean_off", [line_twse]), reader="run_files"
    )

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        assert DAY in off_view.dates_present
        assert len(off_view.rows_for("2330", DAY)) == 2

        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = _run(st, off_view)
        assert res.outcome == "official_row_conflict"
        assert res.reason == "conflicting_official_markets"
        assert res.official["markets"] == ["TPEX", "TWSE"]
        assert {r["line_sha256"] for r in res.source_refs["official"]} == expected_hashes
        assert st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(st, "2330", DAY) == []

        readmit = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
        assert readmit.outcome == "official_row_conflict"
        assert readmit.reason == "conflicting_official_markets"
        assert {r["line_sha256"] for r in readmit.source_refs["official"]} == expected_hashes
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert _run(pass_st, clean_off).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: later)
        assert pass_rerun.outcome == "official_row_conflict"
        assert pass_rerun.unchanged is False
        assert pass_rerun.reason == "conflicting_official_markets"
        assert pass_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: later + timedelta(hours=1))
        assert rp_rerun.outcome == "official_row_conflict"
        assert rp_rerun.unchanged is False
        assert rp_rerun.reason == "conflicting_official_markets"
        assert rp_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(rp_st, "2330", DAY) == []


@pytest.mark.parametrize("order", ["twse_first", "alias_first"])
@pytest.mark.parametrize("rep_mode", ["body_no_date_with_norm", "meta_only_formal", "norm_only_trade_date"])
def test_body_missing_date_formal_bare_alias_availability_and_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str, rep_mode: str
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    a = _quote("2330.TWSE", market="TW", trade_date=DAY)
    line_twse = _line(None, normalized_row=a)

    def _alias_line(avail_ts: str, extra_meta: dict[str, Any] | None = None, quote_overrides: dict[str, Any] | None = None) -> str:
        b = {**_quote("2330", market="TW", trade_date=DAY, available_time=avail_ts), **(quote_overrides or {})}
        meta = dict(extra_meta or {})
        if rep_mode == "body_no_date_with_norm":
            return _line(json.dumps({k: v for k, v in b.items() if k != "date"}), normalized_row=dict(b), **meta)
        if rep_mode == "meta_only_formal":
            return _line(None, **{**b, **meta})
        return _line(None, normalized_row={k: v for k, v in b.items() if k != "date"}, **meta)

    t_0900 = NOW
    t_1000 = NOW + timedelta(hours=1)
    t_1200 = NOW + timedelta(hours=3)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    for case_name, avail_ts in (("future_2099", "2099-01-01T06:30:00Z"), ("late_1100", f"{DAY}T11:00:00Z")):
        case_dir = tmp_path / case_name
        line_alias = _alias_line(avail_ts)
        lines = [line_twse, line_alias] if order == "twse_first" else [line_alias, line_twse]
        expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}

        bars_root = case_dir / "daily_bars"
        dbs = DailyBarsStore(bars_root)
        write_res = dbs.write_records(
            [
                SimpleNamespace(source_id=f"s-{idx}", metadata=json.loads(line)["metadata"])
                for idx, line in enumerate(lines)
            ],
            ingest_run_id="run",
        )
        assert write_res["days_written"] == [DAY]
        assert write_res["rejected"] == {}

        monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
        db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
        db_st = _store(case_dir / "db_min")
        db_st.put_symbol_day("2330", DAY, _bars())
        db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
        assert db_res.outcome == "pending_official"
        assert db_res.reason == "official_row_not_yet_available"
        assert db_res.official_available_at == avail_ts
        assert read_reconciled_rows(db_st, "2330", DAY) == []

        monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
        rf_root = _write_run_files(case_dir / "run_files", lines)
        rf_rep_min = case_dir / "rf_rep_min"
        _store(rf_rep_min).put_symbol_day("2330", DAY, _bars())
        before_rep = _snapshot(case_dir)
        rf_rep = report.build_report(rf_rep_min, rf_root, None, 10, ["2330"])
        assert _snapshot(case_dir) == before_rep
        if case_name == "future_2099":
            assert rf_rep["summary"]["outcome_counts"] == {"pending_official": 1}

        rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
        rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
        clean_off = OfficialDaily.from_snapshot(_write_run_files(case_dir / "clean_off", [line_twse]), reader="run_files")

        for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
            assert len(off_view.rows_for("2330", DAY)) == 2

            st = _store(case_dir / f"rf_{label}")
            st.put_symbol_day("2330", DAY, _bars())
            res_09 = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
            assert res_09.outcome == "pending_official"
            assert res_09.reason == "official_row_not_yet_available"
            assert res_09.official_available_at == avail_ts
            assert read_reconciled_rows(st, "2330", DAY) == []

            q_st = _store(case_dir / f"rf_q_{label}")
            q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(q_st, clean_off).outcome == "fail"
            rm_10 = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
            assert rm_10.outcome == "pending_official"
            assert rm_10.reason == "official_row_not_yet_available"
            assert rm_10.official_available_at == avail_ts
            assert read_reconciled_rows(q_st, "2330", DAY) == []

            pass_st = _store(case_dir / f"rf_pass_{label}")
            pass_st.put_symbol_day("2330", DAY, _bars())
            assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
            withheld = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
            assert withheld.outcome == "pending_official"
            assert withheld.unchanged is False
            assert withheld.official_available_at == avail_ts
            assert read_reconciled_rows(pass_st, "2330", DAY) == []

            rp_st = _store(case_dir / f"rf_rp_{label}")
            rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(rp_st, clean_off).outcome == "fail"
            assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)).outcome == "pass"
            rp_withheld = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
            assert rp_withheld.outcome == "pending_official"
            assert rp_withheld.unchanged is False
            assert rp_withheld.official_available_at == avail_ts
            assert read_reconciled_rows(rp_st, "2330", DAY) == []

            if case_name == "late_1100":
                for target_st, runner in (
                    (st, lambda: reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                    (q_st, lambda: readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1200)),
                    (pass_st, lambda: reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                    (rp_st, lambda: reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                ):
                    res_12 = runner()
                    assert res_12.outcome == "pass"
                    assert res_12.unchanged is False
                    assert res_12.official_available_at == avail_ts
                    assert {r["line_sha256"] for r in res_12.source_refs["official_rows"]} == expected_hashes
                    assert len(read_reconciled_rows(target_st, "2330", DAY)) == 271

    if order == "twse_first":
        # 1. Valid same-day bare alias passes with both refs preserved and 271 bars.
        ok_lines = [line_twse, _alias_line(AVAIL)]
        ok_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in ok_lines}
        ok_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "ok_rf", ok_lines), reader="run_files")
        ok_st = _store(tmp_path / "ok_min")
        ok_st.put_symbol_day("2330", DAY, _bars())
        ok_res = _run(ok_st, ok_off)
        assert ok_res.outcome == "pass"
        assert {r["line_sha256"] for r in ok_res.source_refs["official_rows"]} == ok_hashes
        assert len(read_reconciled_rows(ok_st, "2330", DAY)) == 271

        # 2. Provisional collector_close never admits.
        prov_line = _alias_line(AVAIL, extra_meta={"collector_close": {"provisional": True, "official": False}})
        prov_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "prov_rf", [prov_line]), reader="run_files")
        assert prov_off.line_counts["official_rows"] == 0
        assert DAY not in prov_off.dates_present

        # 3. Cross-day formal trade_date="2026-11-09" never leaks onto DAY even with outer event_time=DAY.
        xday_line = _alias_line(
            AVAIL,
            extra_meta={"event_time": f"{DAY}T06:30:00Z"},
            quote_overrides={"trade_date": "2026-11-09", "symbol": "2330.TWSE"},
        )
        xday_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "xday_rf", [xday_line]), reader="run_files")
        assert DAY not in xday_off.dates_present
        assert xday_off.rows_for("2330", DAY) == []
        assert len(xday_off.rows_for("2330", "2026-11-09")) == 1

        # 4. Truly missing required fields or not_traded status skip cleanly.
        base_q = _quote("2330.TWSE", market="TW", trade_date=DAY)
        no_any_date = {k: v for k, v in base_q.items() if k not in ("date", "trade_date", "as_of_date", "event_time")}
        no_close = {k: v for k, v in base_q.items() if k not in ("date", "close")}
        no_vol = {k: v for k, v in base_q.items() if k not in ("date", "volume")}
        no_sym = {k: v for k, v in base_q.items() if k not in ("date", "symbol")}
        not_traded = {**{k: v for k, v in base_q.items() if k != "date"}, "trading_status": "not_traded"}
        skip_lines = [
            _line(None, normalized_row=no_any_date),
            _line(None, normalized_row=no_close),
            _line(None, normalized_row=no_vol),
            _line(None, normalized_row=no_sym),
            _line(None, normalized_row=not_traded),
        ]
        skip_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "skip_rf", skip_lines), reader="run_files")
        assert skip_off.line_counts["official_rows"] == 0
        assert skip_off.line_counts["missing_required_field"] >= 4
        assert DAY not in skip_off.dates_present

        # 5. Foreign body symbol="6488" (dateless) beside 2330.TPEX normalized_row quarantines 2330 and never borrows onto 6488.
        if rep_mode == "body_no_date_with_norm":
            foreign_line = _line(
                json.dumps({"symbol": "6488"}),
                normalized_row=_quote("2330.TPEX", market="TW", trade_date=DAY),
            )
            foreign_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "foreign_rf", [foreign_line]), reader="run_files")
            assert foreign_off.rows_for("6488", DAY) == []
            f_rows = foreign_off.rows_for("2330", DAY)
            assert len(f_rows) == 1 and f_rows[0].identity_conflict is True
            f_st = _store(tmp_path / "foreign_min")
            f_st.put_symbol_day("2330", DAY, _bars())
            f_res = _run(f_st, foreign_off)
            assert f_res.outcome == "official_row_conflict"
            assert read_reconciled_rows(f_st, "2330", DAY) == []


@pytest.mark.parametrize("invalid_key", ["trade_date", "as_of_date"])
@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
def test_body_is_norm_invalid_inner_date_outer_event_time_same_day_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invalid_key: str,
    order: str,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    line_twse = _line(None, normalized_row=_quote("2330.TWSE", market="TW", trade_date=DAY))
    line_tpex = _line(
        None,
        normalized_row=_quote("2330.TPEX", market="TW", **{invalid_key: "N/A"}),
        event_time=f"{DAY}T06:30:00Z",
    )
    lines = [line_twse, line_tpex] if order == "twse_first" else [line_tpex, line_twse]
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    # 1. DailyBarsStore writes both rows with 0 rejected and daily_bars reader quarantines.
    bars_root = tmp_path / "daily_bars"
    write_res = DailyBarsStore(bars_root).write_records(
        [SimpleNamespace(source_id=f"s-{idx}", metadata=json.loads(line)["metadata"]) for idx, line in enumerate(lines)],
        ingest_run_id="run",
    )
    assert write_res["days_written"] == [DAY]
    assert write_res["rejected"] == {}
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_min")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_markets"
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    # 2. run_files build_report, full, scoped, initial reconcile, readmit, and reruns match.
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "run_files", lines)
    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["non_pass"][0]["reason"] == "conflicting_official_markets"
    assert len(rep["non_pass"][0]["source_refs"]["official"]) == 2

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [line_twse]), reader="run_files")

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        rows = off_view.rows_for("2330", DAY)
        assert len(rows) == 2
        assert {r.market_claims for r in rows} == {("TWSE",), ("TPEX",)}

        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == "official_row_conflict"
        assert res.reason == "conflicting_official_markets"
        assert {r["line_sha256"] for r in res.source_refs["official"]} == expected_hashes
        assert read_reconciled_rows(st, "2330", DAY) == []

        rm = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == "official_row_conflict"
        assert rm.reason == "conflicting_official_markets"
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rerun.outcome == "official_row_conflict"
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == "official_row_conflict"
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

    if order == "twse_first":
        # Controls: outer available_time=2099 holds pending; outer 2026-11-09 or absent outer event_time does not borrow TPEX.
        fut_line = _line(
            None,
            normalized_row=_quote("2330", market="TW", **{invalid_key: "N/A"}),
            event_time=f"{DAY}T06:30:00Z",
            available_time="2099-01-01T06:30:00Z",
        )
        fut_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "fut_rf", [line_twse, fut_line]), reader="run_files")
        fut_st = _store(tmp_path / "fut_min")
        fut_st.put_symbol_day("2330", DAY, _bars())
        fut_res = reconcile_symbol_day(fut_st, fut_off, "2330", DAY, CFG, clock=lambda: t_0900)
        assert fut_res.outcome == "pending_official"
        assert fut_res.official_available_at == "2099-01-01T06:30:00Z"

        prev_line = _line(
            None,
            normalized_row=_quote("2330.TPEX", market="TW", **{invalid_key: "N/A"}),
            event_time="2026-11-09T06:30:00Z",
        )
        prev_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "prev_rf", [prev_line]), reader="run_files")
        assert prev_off.rows_for("2330", DAY)[0].market_claims == ()

        no_outer_line = _line(None, normalized_row=_quote("2330.TPEX", market="TW", **{invalid_key: "N/A"}))
        no_outer_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "no_outer_rf", [no_outer_line]), reader="run_files")
        assert no_outer_off.rows_for("2330", DAY)[0].market_claims == ()


@pytest.mark.parametrize("variant", ["no_date", "volume_shares", "control_date_and_volume"])
def test_formal_outer_market_evidence_enforces_outer_available_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
) -> None:
    vol = REGULAR + sum(CATS.values())
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    def _build_norm() -> dict[str, object]:
        n = _quote("2330", market="TW", trade_date=DAY, volume=vol)
        if variant == "no_date":
            del n["date"]
        elif variant == "volume_shares":
            n["volume_shares"] = n.pop("volume")
        return n

    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "clean_off",
            [_line(None, normalized_row=_quote("2330.TWSE", market="TW", trade_date=DAY, volume=vol))],
            components=_twse_components("2330"),
        ),
        reader="run_files",
    )

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    for case_name, avail_ts in (("future_2099", "2099-01-01T06:30:00Z"), ("late_1100", f"{DAY}T11:00:00Z")):
        case_dir = tmp_path / case_name
        line = _line(
            None,
            normalized_row=_build_norm(),
            symbol_canonical="2330.TWSE",
            event_time="2026-11-11T06:30:00Z",
            available_time=avail_ts,
        )
        rf_root = _write_run_files(case_dir / "off", [line], components=_twse_components("2330"))

        rep_min = case_dir / "rep_min"
        _store(rep_min).put_symbol_day("2330", DAY, _bars())
        before = _snapshot(case_dir)
        rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
        assert _snapshot(case_dir) == before
        if case_name == "future_2099":
            assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

        rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
        rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])

        for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
            st = _store(case_dir / f"rf_{label}")
            st.put_symbol_day("2330", DAY, _bars())
            res_09 = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
            assert res_09.outcome == "pending_official"
            assert res_09.reason == "official_row_not_yet_available"
            assert res_09.official_available_at == avail_ts
            assert read_reconciled_rows(st, "2330", DAY) == []

            q_st = _store(case_dir / f"rf_q_{label}")
            q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(q_st, clean_off).outcome == "fail"
            rm_10 = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
            assert rm_10.outcome == "pending_official"
            assert rm_10.reason == "official_row_not_yet_available"
            assert rm_10.official_available_at == avail_ts
            assert read_reconciled_rows(q_st, "2330", DAY) == []

            pass_st = _store(case_dir / f"rf_pass_{label}")
            pass_st.put_symbol_day("2330", DAY, _bars())
            assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
            withheld = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
            assert withheld.outcome == "pending_official"
            assert withheld.unchanged is False
            assert withheld.official_available_at == avail_ts
            assert read_reconciled_rows(pass_st, "2330", DAY) == []

            rp_st = _store(case_dir / f"rf_rp_{label}")
            rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(rp_st, clean_off).outcome == "fail"
            assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)).outcome == "pass"
            rp_withheld = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
            assert rp_withheld.outcome == "pending_official"
            assert rp_withheld.unchanged is False
            assert rp_withheld.official_available_at == avail_ts
            assert read_reconciled_rows(rp_st, "2330", DAY) == []

            if case_name == "late_1100":
                for target_st, runner in (
                    (st, lambda: reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                    (q_st, lambda: readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1200)),
                    (pass_st, lambda: reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                    (rp_st, lambda: reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                ):
                    res_12 = runner()
                    assert res_12.outcome == "pass"
                    assert res_12.official_available_at == avail_ts
                    assert res_12.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
                    assert len(read_reconciled_rows(target_st, "2330", DAY)) == 271

    # Control: removing outer market fails closed on components with original AVAIL.
    no_mkt_line = _line(
        None,
        normalized_row=_build_norm(),
        event_time="2026-11-11T06:30:00Z",
        available_time="2099-01-01T06:30:00Z",
    )
    no_mkt_root = _write_run_files(tmp_path / "no_mkt_off", [no_mkt_line], components=_twse_components("2330"))
    no_mkt_rep_min = tmp_path / "no_mkt_rep_min"
    _store(no_mkt_rep_min).put_symbol_day("2330", DAY, _bars())
    no_mkt_rep = report.build_report(no_mkt_rep_min, no_mkt_root, None, 10, ["2330"])
    assert no_mkt_rep["summary"]["outcome_counts"] == {"fail": 1}

    no_mkt_off = OfficialDaily.from_snapshot(no_mkt_root, reader="run_files")
    assert no_mkt_off.rows_for("2330", DAY)[0].market is None
    no_mkt_st = _store(tmp_path / "no_mkt_st")
    no_mkt_st.put_symbol_day("2330", DAY, _bars())
    no_mkt_res = _run(no_mkt_st, no_mkt_off)
    assert no_mkt_res.outcome == "fail"
    assert no_mkt_res.official_available_at == AVAIL
    assert no_mkt_res.violations[0]["basis_reason"] == "component_market_unbound_or_mismatch"
    assert read_reconciled_rows(no_mkt_st, "2330", DAY) == []

    no_mkt_rm = readmit_after_refetch(no_mkt_st, no_mkt_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
    assert no_mkt_rm.outcome == "fail"
    assert no_mkt_rm.violations[0]["basis_reason"] == "component_market_unbound_or_mismatch"

    # Control: malformed outer available_time with outer market holds pending_official.
    bad_avail_line = _line(
        None,
        normalized_row=_build_norm(),
        symbol_canonical="2330.TWSE",
        event_time="2026-11-11T06:30:00Z",
        available_time="not-a-ts",
    )
    bad_avail_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "bad_avail_off", [bad_avail_line], components=_twse_components("2330")),
        reader="run_files",
    )
    bad_avail_st = _store(tmp_path / "bad_avail_st")
    bad_avail_st.put_symbol_day("2330", DAY, _bars())
    bad_avail_res = reconcile_symbol_day(bad_avail_st, bad_avail_off, "2330", DAY, CFG, clock=lambda: t_0900)
    assert bad_avail_res.outcome == "pending_official"
    assert bad_avail_res.official_available_at is None
    assert read_reconciled_rows(bad_avail_st, "2330", DAY) == []


@pytest.mark.parametrize("body_has_date", [False, True])
@pytest.mark.parametrize(
    "mismatch_kind",
    ["close_105", "volume_26m", "volume_shares_26m", "as_of_date_close_105", "event_time_close_105"],
)
def test_dateless_body_with_same_day_formal_date_compares_ohlcv_against_norm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body_has_date: bool,
    mismatch_kind: str,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    n = _quote("2330.TWSE", market="TW", trade_date=DAY)
    body = dict(n)
    if not body_has_date:
        del body["date"]
    if mismatch_kind == "close_105":
        body["close"] = 105
    elif mismatch_kind == "volume_26m":
        body["volume"] = 26_000_000
    elif mismatch_kind == "volume_shares_26m":
        del body["volume"]
        body["volume_shares"] = 26_000_000
    elif mismatch_kind == "as_of_date_close_105":
        del body["trade_date"]
        body["as_of_date"] = DAY
        body["close"] = 105
    elif mismatch_kind == "event_time_close_105":
        del body["trade_date"]
        body["event_time"] = f"{DAY}T06:30:00Z"
        body["close"] = 105

    line = _line(json.dumps(body), normalized_row=n)
    rf_root = _write_run_files(tmp_path / "off", [line])
    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["non_pass"][0]["reason"] == "conflicting_official_rows"

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [_line(None, normalized_row=n)]), reader="run_files")
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        assert len(off_view.rows_for("2330", DAY)) == 2
        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == "official_row_conflict"
        assert res.reason == "conflicting_official_rows"
        assert read_reconciled_rows(st, "2330", DAY) == []

        rm = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == "official_row_conflict"
        assert rm.reason == "conflicting_official_rows"
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rerun.outcome == "official_row_conflict"
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == "official_row_conflict"
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

    if mismatch_kind == "close_105" and not body_has_date:
        # Control 1: identical OHLCV dateless body passes without self-duplication.
        same_body = dict(n)
        del same_body["date"]
        same_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "same_off", [_line(json.dumps(same_body), normalized_row=n)]),
            reader="run_files",
        )
        assert len(same_off.rows_for("2330", DAY)) == 1
        same_st = _store(tmp_path / "same_min")
        same_st.put_symbol_day("2330", DAY, _bars())
        assert _run(same_st, same_off).outcome == "pass"
        assert len(read_reconciled_rows(same_st, "2330", DAY)) == 271

        # Control 2: cross-day dateless body (trade_date="2026-11-09", close=105) is resolved
        # independently on 2026-11-09 without contaminating DAY with close=105, and neither
        # day passes from the contradictory line; clean separate lines pass DAY cleanly.
        xday_body = dict(n, trade_date="2026-11-09", close=105)
        del xday_body["date"]
        xday_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "xday_off", [_line(json.dumps(xday_body), normalized_row=n)]),
            reader="run_files",
        )
        day_rows = xday_off.rows_for("2330", DAY)
        prev_rows = xday_off.rows_for("2330", "2026-11-09")
        assert len(day_rows) == 1
        assert day_rows[0].close == Decimal("104")
        assert day_rows[0].identity_conflict is True
        assert len(prev_rows) == 1
        assert prev_rows[0].close == Decimal("105")
        assert prev_rows[0].identity_conflict is True
        xday_st = _store(tmp_path / "xday_min")
        xday_st.put_symbol_day("2330", DAY, _bars())
        assert _run(xday_st, xday_off).outcome == "official_row_conflict"
        assert read_reconciled_rows(xday_st, "2330", DAY) == []

        sep_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "sep_off",
                [_line(json.dumps(xday_body)), _line(None, normalized_row=n)],
            ),
            reader="run_files",
        )
        assert len(sep_off.rows_for("2330", DAY)) == 1
        assert sep_off.rows_for("2330", DAY)[0].close == Decimal("104")
        sep_st = _store(tmp_path / "sep_min")
        sep_st.put_symbol_day("2330", DAY, _bars())
        assert _run(sep_st, sep_off).outcome == "pass"
        assert len(read_reconciled_rows(sep_st, "2330", DAY)) == 271

        # Control 3: provisional dateless mismatched line still skips cleanly.
        prov_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "prov_off",
                [_line(json.dumps(body), normalized_row=n, collector_close={"provisional": True, "official": False})],
            ),
            reader="run_files",
            diagnose_symbols=["2330"],
        )
        assert prov_off.line_counts["official_rows"] == 0
        assert prov_off.line_counts["missing_required_field"] == 1
        assert DAY not in prov_off.dates_present
        prov_st = _store(tmp_path / "prov_min")
        prov_st.put_symbol_day("2330", DAY, _bars())
        assert _run(prov_st, prov_off).outcome == "pending_official"
        assert read_reconciled_rows(prov_st, "2330", DAY) == []


@pytest.mark.parametrize(
    "case_kind",
    ["body_conflict", "norm_only_conflict", "norm_only_dateless_conflict", "body_same_market_foreign_canon"],
)
@pytest.mark.parametrize("swap_order", [False, True])
def test_raw_symbol_side_canonical_contradiction_quarantines_both_orders_and_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_kind: str,
    swap_order: bool,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    line1 = _line(_quote("2330.TWSE"))
    if case_kind == "body_conflict":
        line2 = _line(_quote("2330.TPEX", symbol_canonical="6488.TWSE"))
        expected_reason = "conflicting_official_markets_and_symbol_identity"
        expected_markets = ["TPEX", "TWSE"]
    elif case_kind == "norm_only_conflict":
        line2 = _line(None, normalized_row=_quote("2330.TPEX", symbol_canonical="6488.TWSE", market="TW", trade_date=DAY))
        expected_reason = "conflicting_official_markets_and_symbol_identity"
        expected_markets = ["TPEX", "TWSE"]
    elif case_kind == "norm_only_dateless_conflict":
        n = _quote("2330.TPEX", symbol_canonical="6488.TWSE", market="TW", trade_date=DAY)
        del n["date"]
        line2 = _line(None, normalized_row=n)
        expected_reason = "conflicting_official_markets_and_symbol_identity"
        expected_markets = ["TPEX", "TWSE"]
    else:
        line2 = _line(_quote("2330.TWSE", symbol_canonical="6488.TPEX"))
        expected_reason = "conflicting_official_symbol_identity"
        expected_markets = None

    lines = [line2, line1] if swap_order else [line1, line2]
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}
    rf_root = _write_run_files(tmp_path / "off", lines)

    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    rep_np = rep["non_pass"][0]
    assert rep_np["reason"] == expected_reason
    assert rep_np["official"].get("markets") == expected_markets
    assert {r["line_sha256"] for r in rep_np["source_refs"]["official"]} == expected_hashes

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [line1]), reader="run_files")

    rows_6488 = rf_full.rows_for("6488", DAY)
    assert len(rows_6488) == 1
    assert rows_6488[0].identity_conflict is True
    assert rows_6488[0].market is None
    assert rows_6488[0].market_claims == ()

    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        rows_2330 = off_view.rows_for("2330", DAY)
        assert len(rows_2330) == 2
        assert any(r.identity_conflict for r in rows_2330)
        if expected_markets is not None:
            assert any(r.market == "TPEX" for r in rows_2330)
        else:
            assert all(r.market == "TWSE" for r in rows_2330)

        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == "official_row_conflict"
        assert res.reason == expected_reason
        assert res.official.get("markets") == expected_markets
        assert {r["line_sha256"] for r in res.source_refs["official"]} == expected_hashes
        assert st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(st, "2330", DAY) == []

        rm = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == "official_row_conflict"
        assert rm.reason == expected_reason
        assert {r["line_sha256"] for r in rm.source_refs["official"]} == expected_hashes
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rerun.outcome == "official_row_conflict"
        assert rerun.reason == expected_reason
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == "official_row_conflict"
        assert rp_rerun.reason == expected_reason
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

    if case_kind == "body_conflict" and not swap_order:
        # Control 1: removing differing symbol_canonical still rejects as conflicting_official_markets / 0 bars.
        ctrl_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "ctrl_off", [line1, _line(_quote("2330.TPEX"))]),
            reader="run_files",
        )
        ctrl_st = _store(tmp_path / "ctrl_min")
        ctrl_st.put_symbol_day("2330", DAY, _bars())
        ctrl_res = _run(ctrl_st, ctrl_off)
        assert ctrl_res.outcome == "official_row_conflict"
        assert ctrl_res.reason == "conflicting_official_markets"
        assert read_reconciled_rows(ctrl_st, "2330", DAY) == []

        # Control 2: solo raw-conflict line retains raw venue TPEX (never borrows TWSE) and rejects with identity_conflict.
        solo_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "solo_off", [_line(_quote("2330.TPEX", symbol_canonical="6488.TWSE", market="TWSE"))]),
            reader="run_files",
        )
        solo_rows = solo_off.rows_for("2330", DAY)
        assert len(solo_rows) == 1
        assert solo_rows[0].market == "TPEX"
        assert solo_rows[0].identity_conflict is True
        solo_st = _store(tmp_path / "solo_min")
        solo_st.put_symbol_day("2330", DAY, _bars())
        solo_res = _run(solo_st, solo_off)
        assert solo_res.outcome == "official_row_conflict"
        assert solo_res.reason == "conflicting_official_symbol_identity"
        assert read_reconciled_rows(solo_st, "2330", DAY) == []

        # Control 3: other-day foreign symbol_canonical in outer meta does not poison 2330.TWSE on DAY.
        xday_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "xday_off", [_line(_quote("2330.TWSE"), date="2026-11-09", symbol_canonical="6488.TWSE")]),
            reader="run_files",
        )
        xday_st = _store(tmp_path / "xday_min")
        xday_st.put_symbol_day("2330", DAY, _bars())
        assert _run(xday_st, xday_off).outcome == "pass"
        assert len(read_reconciled_rows(xday_st, "2330", DAY)) == 271


@pytest.mark.parametrize(
    "case_kind",
    [
        "del_close_foreign_meta_close",
        "del_volume_foreign_meta_volume",
        "del_volume_numeric_foreign_meta_volume",
        "del_volume_foreign_canon_meta_volume",
        "del_volume_other_explicit_day_meta_volume",
        "del_date_and_close_foreign_meta_day_and_close",
    ],
)
def test_formal_fallback_refuses_foreign_and_other_day_value_supplementation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_kind: str,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    n = _quote("2330.TWSE", market="TW", trade_date=DAY)
    extra_lines: list[str] = []
    if case_kind == "del_close_foreign_meta_close":
        del n["close"]
        line = _line(None, normalized_row=n, symbol="6488", close=104, available_time="2099-01-01T06:30:00Z")
    elif case_kind == "del_volume_foreign_meta_volume":
        del n["volume"]
        line = _line(None, normalized_row=n, symbol="6488", volume=REGULAR, available_time="2099-01-01T06:30:00Z")
    elif case_kind == "del_volume_numeric_foreign_meta_volume":
        del n["volume"]
        line = _line(None, normalized_row=n, symbol=6488, volume=REGULAR, available_time="2099-01-01T06:30:00Z")
    elif case_kind == "del_volume_foreign_canon_meta_volume":
        del n["volume"]
        line = _line(None, normalized_row=n, symbol_canonical="6488.TWSE", volume=REGULAR, available_time="2099-01-01T06:30:00Z")
    elif case_kind == "del_volume_other_explicit_day_meta_volume":
        del n["volume"]
        line = _line(None, normalized_row=n, date="2026-11-09", volume=REGULAR, available_time="2099-01-01T06:30:00Z")
    else:
        del n["date"]
        del n["trade_date"]
        del n["close"]
        line = _line(None, normalized_row=n, symbol="6488", trade_date=DAY, close=104, available_time="2099-01-01T06:30:00Z")
        extra_lines.append(_line(_quote("2317.TWSE")))

    lines = [line, *extra_lines]
    rf_root = _write_run_files(tmp_path / "off", lines)
    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"no_official_row": 1}

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE"))]), reader="run_files")

    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        assert off_view.rows_for("2330", DAY) == []
        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == "no_official_row"
        assert st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(st, "2330", DAY) == []

        rm = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == "no_official_row"
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rerun.outcome == "no_official_row"
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == "no_official_row"
        assert read_reconciled_rows(rp_st, "2330", DAY) == []


def test_formal_fallback_key_first_outer_volume_and_close_enforce_supplying_source_available_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE"))]), reader="run_files")

    # 1. Codex Case 3: key-first selects outer volume=REGULAR over norm.volume_shares=26_000_000,
    # and enforces outer available_time="2099-01-01T06:30:00Z" even with outer event_time=2026-11-11.
    n_vol_shares = _quote("2330.TWSE", market="TW", trade_date=DAY)
    del n_vol_shares["volume"]
    n_vol_shares["volume_shares"] = 26_000_000
    line_2099 = _line(
        None,
        normalized_row=n_vol_shares,
        event_time="2026-11-11T06:30:00Z",
        volume=REGULAR,
        available_time="2099-01-01T06:30:00Z",
    )

    rf_root = _write_run_files(tmp_path / "off_2099", [line_2099])
    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        rows = off_view.rows_for("2330", DAY)
        assert len(rows) == 1
        assert rows[0].volume == Decimal(str(REGULAR))
        assert rows[0].available_at == datetime(2099, 1, 1, 6, 30, tzinfo=timezone.utc)

        st = _store(tmp_path / f"st_2099_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == "pending_official"
        assert res.official_available_at == "2099-01-01T06:30:00Z"
        assert read_reconciled_rows(st, "2330", DAY) == []

        q_st = _store(tmp_path / f"q_2099_{label}")
        q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(q_st, clean_off).outcome == "fail"
        rm = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == "pending_official"
        assert read_reconciled_rows(q_st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"pass_2099_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rerun.outcome == "pending_official"
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rp_2099_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == "pending_official"
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

    # 2. Same outer volume shape with 11:00Z holds pending at 09:00Z/10:00Z and passes at 12:00Z.
    line_1100 = _line(
        None,
        normalized_row=n_vol_shares,
        event_time="2026-11-11T06:30:00Z",
        volume=REGULAR,
        available_time=f"{DAY}T11:00:00Z",
    )
    off_1100 = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "off_1100", [line_1100]), reader="run_files")
    st_1100 = _store(tmp_path / "st_1100")
    st_1100.put_symbol_day("2330", DAY, _bars())
    assert reconcile_symbol_day(st_1100, off_1100, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pending_official"
    assert read_reconciled_rows(st_1100, "2330", DAY) == []
    res_1200 = reconcile_symbol_day(st_1100, off_1100, "2330", DAY, CFG, clock=lambda: t_1200)
    assert res_1200.outcome == "pass"
    assert res_1200.official_available_at == f"{DAY}T11:00:00Z"
    assert res_1200.reconciled_at == f"{DAY}T12:00:00Z"
    assert res_1200.bar_availability_ts == f"{DAY}T12:00:00Z"
    assert len(read_reconciled_rows(st_1100, "2330", DAY)) == 271

    # 3. Control: removing outer volume falls back to norm.volume_shares=26_000_000 and fails tolerance.
    line_no_outer_vol = _line(None, normalized_row=n_vol_shares, event_time="2026-11-11T06:30:00Z")
    off_no_outer = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "off_no_outer", [line_no_outer_vol]), reader="run_files"
    )
    st_no_outer = _store(tmp_path / "st_no_outer")
    st_no_outer.put_symbol_day("2330", DAY, _bars())
    res_no_outer = _run(st_no_outer, off_no_outer)
    assert res_no_outer.outcome == "fail"
    assert res_no_outer.reason == "volume_outside_tolerance"
    assert read_reconciled_rows(st_no_outer, "2330", DAY) == []

    # 4. Control: foreign outer symbol="6488" + volume=REGULAR cannot supplement norm.volume_shares=26_000_000.
    line_foreign_outer_vol = _line(
        None,
        normalized_row=n_vol_shares,
        symbol="6488",
        volume=REGULAR,
        available_time="2099-01-01T06:30:00Z",
    )
    off_foreign_outer = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "off_foreign_outer", [line_foreign_outer_vol]), reader="run_files"
    )
    assert off_foreign_outer.rows_for("2330", DAY)[0].volume == Decimal("26000000")
    st_foreign_outer = _store(tmp_path / "st_foreign_outer")
    st_foreign_outer.put_symbol_day("2330", DAY, _bars())
    assert _run(st_foreign_outer, off_foreign_outer).outcome == "fail"
    assert read_reconciled_rows(st_foreign_outer, "2330", DAY) == []

    # 5. Control: same-target outer close=104 (when norm lacks close) enforces outer available_time.
    n_no_close = _quote("2330.TWSE", market="TW", trade_date=DAY)
    del n_no_close["close"]
    line_close_2099 = _line(
        None,
        normalized_row=n_no_close,
        event_time="2026-11-11T06:30:00Z",
        close=104,
        available_time="2099-01-01T06:30:00Z",
    )
    off_close_2099 = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "off_close_2099", [line_close_2099]), reader="run_files"
    )
    assert off_close_2099.rows_for("2330", DAY)[0].available_at == datetime(2099, 1, 1, 6, 30, tzinfo=timezone.utc)
    st_close_2099 = _store(tmp_path / "st_close_2099")
    st_close_2099.put_symbol_day("2330", DAY, _bars())
    assert reconcile_symbol_day(st_close_2099, off_close_2099, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pending_official"
    assert read_reconciled_rows(st_close_2099, "2330", DAY) == []

    line_close_1100 = _line(
        None,
        normalized_row=n_no_close,
        event_time="2026-11-11T06:30:00Z",
        close=104,
        available_time=f"{DAY}T11:00:00Z",
    )
    off_close_1100 = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "off_close_1100", [line_close_1100]), reader="run_files"
    )
    st_close_1100 = _store(tmp_path / "st_close_1100")
    st_close_1100.put_symbol_day("2330", DAY, _bars())
    assert reconcile_symbol_day(st_close_1100, off_close_1100, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pending_official"
    assert reconcile_symbol_day(st_close_1100, off_close_1100, "2330", DAY, CFG, clock=lambda: t_1200).outcome == "pass"
    assert len(read_reconciled_rows(st_close_1100, "2330", DAY)) == 271

    # 6. Control: malformed outer available_time when outer volume supplies value fails closed to pending_official.
    line_bad_avail = _line(
        None,
        normalized_row=n_vol_shares,
        event_time="2026-11-11T06:30:00Z",
        volume=REGULAR,
        available_time="not-a-timestamp",
    )
    off_bad_avail = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "off_bad_avail", [line_bad_avail]), reader="run_files"
    )
    assert off_bad_avail.rows_for("2330", DAY)[0].available_at is None
    st_bad_avail = _store(tmp_path / "st_bad_avail")
    st_bad_avail.put_symbol_day("2330", DAY, _bars())
    assert reconcile_symbol_day(st_bad_avail, off_bad_avail, "2330", DAY, CFG, clock=lambda: t_1200).outcome == "pending_official"
    assert read_reconciled_rows(st_bad_avail, "2330", DAY) == []


@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
@pytest.mark.parametrize("other_norm_sym", ["6488.TWSE", "2330.TPEX"])
def test_other_day_formal_preserves_same_day_body_cross_market_conflict_and_rejects_contradictory_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    other_norm_sym: str,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    line_twse = _line(_quote("2330.TWSE"))
    line_tpex = _line(
        json.dumps(_quote("2330.TPEX")),
        normalized_row=_quote(other_norm_sym, day="2026-11-09", market="TW"),
    )
    lines = [line_twse, line_tpex] if order == "twse_first" else [line_tpex, line_twse]
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}

    rf_root = _write_run_files(tmp_path / "off", lines)
    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    np = rep["non_pass"][0]
    assert np["reason"] == "conflicting_official_markets_and_symbol_identity"
    assert np["official"]["markets"] == ["TPEX", "TWSE"]
    assert np["official"]["symbol_identity_conflict"] is True
    assert {r["line_sha256"] for r in np["source_refs"]["official"]} == expected_hashes

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE"))]),
        reader="run_files",
    )
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        rows = off_view.rows_for("2330", DAY)
        assert len(rows) == 2

        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == "official_row_conflict"
        assert res.reason == "conflicting_official_markets_and_symbol_identity"
        assert res.official["markets"] == ["TPEX", "TWSE"]
        assert res.official["symbol_identity_conflict"] is True
        assert {r["line_sha256"] for r in res.source_refs["official"]} == expected_hashes
        assert st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(st, "2330", DAY) == []

        rm = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == "official_row_conflict"
        assert rm.reason == "conflicting_official_markets_and_symbol_identity"
        assert rm.official["markets"] == ["TPEX", "TWSE"]
        assert rm.official["symbol_identity_conflict"] is True
        assert {r["line_sha256"] for r in rm.source_refs["official"]} == expected_hashes
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert pass_rerun.outcome == "official_row_conflict"
        assert pass_rerun.reason == "conflicting_official_markets_and_symbol_identity"
        assert {r["line_sha256"] for r in pass_rerun.source_refs["official"]} == expected_hashes
        assert pass_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(
            rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
        ).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == "official_row_conflict"
        assert rp_rerun.reason == "conflicting_official_markets_and_symbol_identity"
        assert {r["line_sha256"] for r in rp_rerun.source_refs["official"]} == expected_hashes
        assert rp_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

    if order == "twse_first":
        # Solo contradictory line cannot certify TWSE for DAY even with components, and 2026-11-09 also quarantines.
        vol = REGULAR + sum(CATS.values())
        solo_line = _line(
            json.dumps(_quote("2330.TWSE", volume=vol)),
            normalized_row=_quote(other_norm_sym, day="2026-11-09", market="TW", volume=vol),
        )
        solo_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "solo_off", [solo_line], components=_twse_components("2330")),
            reader="run_files",
        )
        day_rows = solo_off.rows_for("2330", DAY)
        assert len(day_rows) == 1
        assert day_rows[0].market is None
        assert day_rows[0].identity_conflict is True
        solo_st = _store(tmp_path / "solo_st")
        solo_st.put_symbol_day("2330", DAY, _bars())
        solo_res = reconcile_symbol_day(solo_st, solo_off, "2330", DAY, CFG, clock=lambda: t_0900)
        assert solo_res.outcome == "official_row_conflict"
        assert solo_res.reason == "conflicting_official_symbol_identity"
        assert read_reconciled_rows(solo_st, "2330", DAY) == []

        prev_sym = other_norm_sym.split(".")[0]
        prev_rows = solo_off.rows_for(prev_sym, "2026-11-09")
        assert len(prev_rows) == 1
        assert prev_rows[0].market is None
        assert prev_rows[0].identity_conflict is True
        prev_st = _store(tmp_path / "prev_st")
        prev_st.put_symbol_day(prev_sym, "2026-11-09", _bars(prev_sym, day="2026-11-09", fetched="2026-11-09T08:00:00Z"))
        prev_res = reconcile_symbol_day(
            prev_st, solo_off, prev_sym, "2026-11-09", CFG,
            clock=lambda: datetime(2026, 11, 9, 9, 0, tzinfo=timezone.utc),
        )
        assert prev_res.outcome == "official_row_conflict"
        assert prev_res.reason == "conflicting_official_symbol_identity"
        assert read_reconciled_rows(prev_st, prev_sym, "2026-11-09") == []


@pytest.mark.parametrize(
    "outer_mkt_kwargs",
    [
        {"symbol_canonical": "2330.TWSE"},
        {"market": "TWSE"},
        {"venue": "TWSE"},
        {"symbol": "2330.TWSE"},
    ],
)
@pytest.mark.parametrize("outer_date_key", ["date", "trade_date", "as_of_date", "session_date"])
@pytest.mark.parametrize("keep_norm_date", [True, False])
def test_outer_explicit_other_day_metadata_never_binds_market_on_complete_or_dateless_norm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outer_mkt_kwargs: dict[str, object],
    outer_date_key: str,
    keep_norm_date: bool,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    vol = REGULAR + sum(CATS.values())
    n = _quote("2330", market="TW", trade_date=DAY, volume=vol)
    if not keep_norm_date:
        del n["date"]
    line = _line(None, normalized_row=n, **{outer_date_key: "2026-11-09", **outer_mkt_kwargs})
    rf_root = _write_run_files(tmp_path / "off", [line], components=_twse_components("2330"))

    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"fail": 1}

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE", volume=vol))], components=_twse_components("2330")),
        reader="run_files",
    )
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        rows = off_view.rows_for("2330", DAY)
        assert len(rows) == 1
        assert rows[0].market is None
        assert rows[0].market_claims == ()

        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == "fail"
        assert any(
            v.get("reason") == "volume_basis_unavailable"
            and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
            for v in res.violations
        )
        assert st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(st, "2330", DAY) == []

        rm = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == "fail"
        assert any(
            v.get("reason") == "volume_basis_unavailable"
            and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
            for v in rm.violations
        )
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert pass_rerun.outcome == "fail"
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(
            rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
        ).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == "fail"
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

    if outer_date_key == "date" and ("symbol_canonical" in outer_mkt_kwargs or "market" in outer_mkt_kwargs):
        # Same-day positive controls & outer event_time control pass; malformed outer date fails closed.
        for ctrl_tag, extra_meta in (
            ("same_day", {outer_date_key: DAY, **outer_mkt_kwargs}),
            ("outer_event_time", {"event_time": "2026-11-11T06:30:00Z", **outer_mkt_kwargs}),
        ):
            ctrl_off = OfficialDaily.from_snapshot(
                _write_run_files(
                    tmp_path / f"ctrl_{ctrl_tag}",
                    [_line(None, normalized_row=n, **extra_meta)],
                    components=_twse_components("2330"),
                ),
                reader="run_files",
            )
            ctrl_st = _store(tmp_path / f"ctrl_st_{ctrl_tag}")
            ctrl_st.put_symbol_day("2330", DAY, _bars())
            ctrl_res = _run(ctrl_st, ctrl_off)
            assert ctrl_res.outcome == "pass"
            assert ctrl_res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
            assert len(read_reconciled_rows(ctrl_st, "2330", DAY)) == 271

        bad_date_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "bad_date",
                [_line(None, normalized_row=n, date="not-a-date", **outer_mkt_kwargs)],
                components=_twse_components("2330"),
            ),
            reader="run_files",
        )
        assert bad_date_off.rows_for("2330", DAY)[0].market is None
        bad_st = _store(tmp_path / "bad_st")
        bad_st.put_symbol_day("2330", DAY, _bars())
        assert _run(bad_st, bad_date_off).outcome == "fail"
        assert read_reconciled_rows(bad_st, "2330", DAY) == []


@pytest.mark.parametrize(
    "avail_case,avail_val,expected_avail_ts",
    [
        ("future_2099", "2099-01-01T06:30:00Z", "2099-01-01T06:30:00Z"),
        ("late_1100_utc", f"{DAY}T11:00:00Z", f"{DAY}T11:00:00Z"),
        ("late_1100_naive", f"{DAY}T11:00:00", f"{DAY}T11:00:00Z"),
        ("malformed", "not-a-timestamp", None),
    ],
)
@pytest.mark.parametrize("with_outer_event_time", [False, True])
def test_same_value_formal_fallback_enforces_supplying_source_available_time_with_complete_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    avail_case: str,
    avail_val: str,
    expected_avail_ts: str | None,
    with_outer_event_time: bool,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    n = _quote("2330.TWSE", market="TW", trade_date=DAY)
    del n["close"]
    outer_meta: dict[str, object] = {"close": 104, "available_time": avail_val}
    if with_outer_event_time:
        outer_meta["event_time"] = "2026-11-11T06:30:00Z"

    line = _line(json.dumps(_quote("2330.TWSE")), normalized_row=n, **outer_meta)
    rf_root = _write_run_files(tmp_path / "off", [line])

    if avail_case in ("future_2099", "malformed"):
        rep_min = tmp_path / "rep_min"
        _store(rep_min).put_symbol_day("2330", DAY, _bars())
        before = _snapshot(tmp_path)
        rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
        assert _snapshot(tmp_path) == before
        assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE"))]),
        reader="run_files",
    )
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == "pending_official"
        assert res.official_available_at == expected_avail_ts
        assert read_reconciled_rows(st, "2330", DAY) == []

        q_st = _store(tmp_path / f"rf_q_{label}")
        q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(q_st, clean_off).outcome == "fail"
        rm = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == "pending_official"
        assert rm.official_available_at == expected_avail_ts
        assert read_reconciled_rows(q_st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert pass_rerun.outcome == "pending_official"
        assert pass_rerun.official_available_at == expected_avail_ts
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(
            rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
        ).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == "pending_official"
        assert rp_rerun.official_available_at == expected_avail_ts
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

        if avail_case in ("late_1100_utc", "late_1100_naive"):
            for target_st, runner in (
                (st, lambda: reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                (q_st, lambda: readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1200)),
                (pass_st, lambda: reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                (rp_st, lambda: reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
            ):
                p12 = runner()
                assert p12.outcome == "pass"
                assert p12.official_available_at == f"{DAY}T11:00:00Z"
                assert p12.reconciled_at == f"{DAY}T12:00:00Z"
                assert len(read_reconciled_rows(target_st, "2330", DAY)) == 271

    if avail_case == "future_2099" and not with_outer_event_time:
        # Volume_lots complete body + norm missing volume supplemented by outer volume=REGULAR (same value) also holds pending.
        body_lots = _quote("2330.TWSE")
        del body_lots["volume"]
        body_lots["volume_lots"] = 27_100
        n_no_vol = _quote("2330.TWSE", market="TW", trade_date=DAY)
        del n_no_vol["volume"]
        lots_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "lots_off",
                [_line(json.dumps(body_lots), normalized_row=n_no_vol, volume=REGULAR, available_time="2099-01-01T06:30:00Z")],
            ),
            reader="run_files",
        )
        lots_st = _store(tmp_path / "lots_st")
        lots_st.put_symbol_day("2330", DAY, _bars())
        lots_res = reconcile_symbol_day(lots_st, lots_off, "2330", DAY, CFG, clock=lambda: t_0900)
        assert lots_res.outcome == "pending_official"
        assert lots_res.official_available_at == "2099-01-01T06:30:00Z"
        assert read_reconciled_rows(lots_st, "2330", DAY) == []

        # Controls: AVAIL passes; close=105 conflicts; body=None holds pending; foreign/other-day outer close doesn't poison 06:30Z.
        ok_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "ok_off",
                [_line(json.dumps(_quote("2330.TWSE")), normalized_row=n, close=104, available_time=AVAIL)],
            ),
            reader="run_files",
        )
        ok_st = _store(tmp_path / "ok_st")
        ok_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(ok_st, ok_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        assert len(read_reconciled_rows(ok_st, "2330", DAY)) == 271

        c105_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "c105_off",
                [_line(json.dumps(_quote("2330.TWSE")), normalized_row=n, close=105, available_time=AVAIL)],
            ),
            reader="run_files",
        )
        c105_st = _store(tmp_path / "c105_st")
        c105_st.put_symbol_day("2330", DAY, _bars())
        c105_res = reconcile_symbol_day(c105_st, c105_off, "2330", DAY, CFG, clock=lambda: t_0900)
        assert c105_res.outcome == "official_row_conflict"
        assert c105_res.reason == "conflicting_official_rows"
        assert read_reconciled_rows(c105_st, "2330", DAY) == []

        fb_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "fb_off",
                [_line(None, normalized_row=n, close=104, available_time="2099-01-01T06:30:00Z")],
            ),
            reader="run_files",
        )
        fb_st = _store(tmp_path / "fb_st")
        fb_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(fb_st, fb_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pending_official"
        assert read_reconciled_rows(fb_st, "2330", DAY) == []

        for iso_tag, extra_iso in (
            ("foreign", {"symbol": "6488", "close": 104, "available_time": "2099-01-01T06:30:00Z"}),
            ("other_day", {"date": "2026-11-09", "close": 104, "available_time": "2099-01-01T06:30:00Z"}),
        ):
            iso_off = OfficialDaily.from_snapshot(
                _write_run_files(
                    tmp_path / f"iso_{iso_tag}",
                    [_line(json.dumps(_quote("2330.TWSE")), normalized_row=n, **extra_iso)],
                ),
                reader="run_files",
            )
            assert iso_off.rows_for("2330", DAY)[0].available_at == datetime(2026, 11, 10, 6, 30, tzinfo=timezone.utc)
            iso_st = _store(tmp_path / f"iso_st_{iso_tag}")
            iso_st.put_symbol_day("2330", DAY, _bars())
            assert reconcile_symbol_day(iso_st, iso_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
            assert len(read_reconciled_rows(iso_st, "2330", DAY)) == 271


@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
@pytest.mark.parametrize("body_shape", ["trade_date", "as_of_date", "volume_shares"])
@pytest.mark.parametrize("norm_shape", ["prior_day_tpex", "same_day_6488_twse"])
def test_p1_1_independent_body_and_envelope_cross_market_conflicts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    body_shape: str,
    norm_shape: str,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    line_a = _line(_quote("2330.TWSE"))
    b = _quote("2330.TPEX")
    if body_shape == "trade_date":
        b["trade_date"] = b.pop("date")
    elif body_shape == "as_of_date":
        b["as_of_date"] = b.pop("date")
    else:
        b["volume_shares"] = b.pop("volume")
    norm = (
        _quote("2330.TPEX", day="2026-11-09", market="TW")
        if norm_shape == "prior_day_tpex"
        else _quote("6488.TWSE", day=DAY, market="TW")
    )
    line_c = _line(json.dumps(b), normalized_row=norm)
    lines = [line_a, line_c] if order == "twse_first" else [line_c, line_a]
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}

    rf_root = _write_run_files(tmp_path / "off", lines)
    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    np = rep["non_pass"][0]
    assert np["official"]["markets"] == ["TPEX", "TWSE"]
    assert {r["line_sha256"] for r in np["source_refs"]["official"]} == expected_hashes

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE"))]),
        reader="run_files",
    )
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        assert len(off_view.rows_for("2330", DAY)) == 2

        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == "official_row_conflict"
        assert res.official["markets"] == ["TPEX", "TWSE"]
        assert {r["line_sha256"] for r in res.source_refs["official"]} == expected_hashes
        assert st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(st, "2330", DAY) == []

        rm = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == "official_row_conflict"
        assert rm.official["markets"] == ["TPEX", "TWSE"]
        assert {r["line_sha256"] for r in rm.source_refs["official"]} == expected_hashes
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert pass_rerun.outcome == "official_row_conflict"
        assert pass_rerun.unchanged is False
        assert {r["line_sha256"] for r in pass_rerun.source_refs["official"]} == expected_hashes
        assert pass_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(
            rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
        ).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == "official_row_conflict"
        assert rp_rerun.unchanged is False
        assert {r["line_sha256"] for r in rp_rerun.source_refs["official"]} == expected_hashes
        assert rp_st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(rp_st, "2330", DAY) == []


@pytest.mark.parametrize("order", ["a_first", "c_first"])
@pytest.mark.parametrize("norm_shape", ["prior_day", "same_day_6488"])
@pytest.mark.parametrize("ohlcv_case", ["trade_date_close_105", "trade_date_volume_26m", "volume_shares_26m"])
def test_p1_1_independent_body_and_envelope_same_market_ohlcv_conflicts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    norm_shape: str,
    ohlcv_case: str,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    line_a = _line(_quote("2330.TWSE"))
    b = _quote("2330.TWSE")
    if ohlcv_case == "trade_date_close_105":
        b["trade_date"] = b.pop("date")
        b["close"] = 105
    elif ohlcv_case == "trade_date_volume_26m":
        b["trade_date"] = b.pop("date")
        b["volume"] = 26_000_000
    else:
        b["volume_shares"] = b.pop("volume")
        b["volume_shares"] = 26_000_000
    norm = (
        _quote("2330.TWSE", day="2026-11-09", market="TW")
        if norm_shape == "prior_day"
        else _quote("6488.TWSE", day=DAY, market="TW")
    )
    line_c = _line(json.dumps(b), normalized_row=norm)
    lines = [line_a, line_c] if order == "a_first" else [line_c, line_a]
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}

    rf_root = _write_run_files(tmp_path / "off", lines)
    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert {r["line_sha256"] for r in rep["non_pass"][0]["source_refs"]["official"]} == expected_hashes

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE"))]),
        reader="run_files",
    )
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == "official_row_conflict"
        assert {r["line_sha256"] for r in res.source_refs["official"]} == expected_hashes
        assert read_reconciled_rows(st, "2330", DAY) == []

        rm = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == "official_row_conflict"
        assert {r["line_sha256"] for r in rm.source_refs["official"]} == expected_hashes
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert pass_rerun.outcome == "official_row_conflict"
        assert {r["line_sha256"] for r in pass_rerun.source_refs["official"]} == expected_hashes
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(
            rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
        ).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == "official_row_conflict"
        assert {r["line_sha256"] for r in rp_rerun.source_refs["official"]} == expected_hashes
        assert read_reconciled_rows(rp_st, "2330", DAY) == []


@pytest.mark.parametrize(
    "case_kind,body_sym,norm_shape,avail_val,expected_outcome",
    [
        ("twse_prior_norm_2099", "2330.TWSE", "prior_day", "2099-01-01T06:30:00Z", "official_row_conflict"),
        ("twse_6488_norm_2099", "2330.TWSE", "same_day_6488", "2099-01-01T06:30:00Z", "pending_official"),
        ("bare_prior_norm_2099", "2330", "prior_day", "2099-01-01T06:30:00Z", "pending_official"),
        ("twse_6488_norm_1100", "2330.TWSE", "same_day_6488", f"{DAY}T11:00:00Z", "pending_official"),
    ],
)
def test_p1_1_independent_body_available_time_not_masked_by_norm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_kind: str,
    body_sym: str,
    norm_shape: str,
    avail_val: str,
    expected_outcome: str,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    b = _quote(body_sym, available_time=avail_val)
    b["trade_date"] = b.pop("date")
    norm = (
        _quote("2330.TWSE", day="2026-11-09", market="TW")
        if norm_shape == "prior_day"
        else _quote("6488.TWSE", day=DAY, market="TW")
    )
    line = _line(json.dumps(b), normalized_row=norm)
    rf_root = _write_run_files(tmp_path / "off", [line])

    if avail_val.startswith("2099"):
        rep_min = tmp_path / "rep_min"
        _store(rep_min).put_symbol_day("2330", DAY, _bars())
        before = _snapshot(tmp_path)
        rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
        assert _snapshot(tmp_path) == before
        assert rep["summary"]["outcome_counts"] == {expected_outcome: 1}

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE"))]),
        reader="run_files",
    )
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == expected_outcome
        assert read_reconciled_rows(st, "2330", DAY) == []

        q_st = _store(tmp_path / f"rf_q_{label}")
        q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(q_st, clean_off).outcome == "fail"
        rm = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == expected_outcome
        assert read_reconciled_rows(q_st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        assert reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000).outcome == expected_outcome
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(
            rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
        ).outcome == "pass"
        assert reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000).outcome == expected_outcome
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

        if case_kind == "twse_6488_norm_1100":
            for target_st, runner in (
                (st, lambda: reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                (q_st, lambda: readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1200)),
                (pass_st, lambda: reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                (rp_st, lambda: reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
            ):
                p12 = runner()
                assert p12.outcome == "pass"
                assert p12.official_available_at == f"{DAY}T11:00:00Z"
                assert p12.reconciled_at == f"{DAY}T12:00:00Z"
                assert len(read_reconciled_rows(target_st, "2330", DAY)) == 271


@pytest.mark.parametrize("keep_norm_date", [True, False])
@pytest.mark.parametrize("outer_sym_key", ["symbol", "symbol_canonical"])
@pytest.mark.parametrize("outer_sym", ["2330", "2330.TPEX"])
@pytest.mark.parametrize("outer_date_key", ["date", "trade_date", "as_of_date", "session_date"])
def test_p1_2_outer_symbol_requires_compatible_explicit_trade_date(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    keep_norm_date: bool,
    outer_sym_key: str,
    outer_sym: str,
    outer_date_key: str,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    vol = REGULAR + sum(CATS.values())
    n = _quote("2330", market="TWSE", trade_date=DAY, volume=vol)
    del n["symbol"]
    if not keep_norm_date:
        del n["date"]
    line = _line(None, normalized_row=n, **{outer_sym_key: outer_sym, outer_date_key: "2026-11-09"})
    rf_root = _write_run_files(tmp_path / "off", [line], components=_twse_components("2330"))

    expected_outcome = "no_official_row" if keep_norm_date else "pending_official"
    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {expected_outcome: 1}

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE", volume=vol))], components=_twse_components("2330")),
        reader="run_files",
    )
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        assert off_view.rows_for("2330", DAY) == []

        st = _store(tmp_path / f"rf_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == expected_outcome
        if keep_norm_date:
            assert st.symbol_day_status("2330", DAY) == "quarantined"
        assert read_reconciled_rows(st, "2330", DAY) == []

        if keep_norm_date:
            rm = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
            assert rm.outcome == expected_outcome
            assert read_reconciled_rows(st, "2330", DAY) == []
        else:
            q_st = _store(tmp_path / f"rf_q_{label}")
            q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(q_st, clean_off).outcome == "fail"
            rm = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
            assert rm.outcome == expected_outcome
            assert read_reconciled_rows(q_st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert pass_rerun.outcome == expected_outcome
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(
            rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
        ).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == expected_outcome
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

    if outer_sym_key == "symbol" and outer_sym == "2330" and outer_date_key == "date" and not keep_norm_date:
        day_present_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "day_present",
                [line, _line(_quote("2317.TWSE"))],
                components=_twse_components("2330"),
            ),
            reader="run_files",
        )
        assert day_present_off.rows_for("2330", DAY) == []
        dp_st = _store(tmp_path / "dp_st")
        dp_st.put_symbol_day("2330", DAY, _bars())
        assert _run(dp_st, day_present_off).outcome == "no_official_row"
        assert read_reconciled_rows(dp_st, "2330", DAY) == []

    if outer_sym_key == "symbol" and outer_sym == "2330" and outer_date_key == "date":
        # Malformed outer date also fails closed.
        bad_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "bad_date",
                [_line(None, normalized_row=n, symbol="2330", date="not-a-date")],
                components=_twse_components("2330"),
            ),
            reader="run_files",
        )
        assert bad_off.rows_for("2330", DAY) == []

        # Same-day outer bare symbol & outer event_time controls pass with 271 bars.
        for ctrl_tag, extra_meta in (
            ("same_day", {"symbol": "2330", "date": DAY}),
            ("outer_event_time", {"symbol": "2330", "event_time": "2026-11-11T06:30:00Z"}),
        ):
            ctrl_off = OfficialDaily.from_snapshot(
                _write_run_files(
                    tmp_path / f"ctrl_{ctrl_tag}",
                    [_line(None, normalized_row=n, **extra_meta)],
                    components=_twse_components("2330"),
                ),
                reader="run_files",
            )
            ctrl_st = _store(tmp_path / f"ctrl_st_{ctrl_tag}")
            ctrl_st.put_symbol_day("2330", DAY, _bars())
            ctrl_res = _run(ctrl_st, ctrl_off)
            assert ctrl_res.outcome == "pass"
            assert ctrl_res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
            assert len(read_reconciled_rows(ctrl_st, "2330", DAY)) == 271

        # Same-day outer 2330.TPEX control quarantines with conflicting_official_markets.
        tpex_off = OfficialDaily.from_snapshot(
            _write_run_files(
                tmp_path / "ctrl_tpex",
                [_line(None, normalized_row=n, symbol="2330.TPEX", date=DAY)],
                components=_twse_components("2330"),
            ),
            reader="run_files",
        )
        tpex_st = _store(tmp_path / "ctrl_st_tpex")
        tpex_st.put_symbol_day("2330", DAY, _bars())
        tpex_res = _run(tpex_st, tpex_off)
        assert tpex_res.outcome == "official_row_conflict"
        assert tpex_res.reason == "conflicting_official_markets"
        assert tpex_res.official["markets"] == ["TPEX", "TWSE"]
        assert read_reconciled_rows(tpex_st, "2330", DAY) == []


def _assert_conflict_all_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lines: list[str],
    *,
    symbol: str = "2330",
    expected_reason: str | None = None,
    expected_markets: list[str] | None = None,
    clean_line: str | None = None,
    check_scoped: bool = True,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}
    rf_root = _write_run_files(tmp_path / f"off_{symbol}", lines)

    rep_min = tmp_path / f"rep_min_{symbol}"
    _store(rep_min).put_symbol_day(symbol, DAY, _bars(symbol))
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, [symbol])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    rep_np = rep["non_pass"][0]
    if expected_reason is not None:
        assert rep_np["reason"] == expected_reason
    if expected_markets is not None:
        assert rep_np["official"]["markets"] == expected_markets
    assert {r["line_sha256"] for r in rep_np["source_refs"]["official"]} == expected_hashes

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    views: list[tuple[str, OfficialDaily]] = [("full", rf_full)]
    if check_scoped:
        views.append(
            ("scoped", OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=[symbol]))
        )
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / f"clean_{symbol}", [clean_line or _line(_quote(f"{symbol}.TWSE"))]),
        reader="run_files",
    )
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(symbol, fetched=f"{DAY}T09:30:00Z")

    for label, off_view in views:
        st = _store(tmp_path / f"rf_{symbol}_{label}")
        st.put_symbol_day(symbol, DAY, _bars(symbol))
        res = reconcile_symbol_day(st, off_view, symbol, DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == "official_row_conflict"
        if expected_reason is not None:
            assert res.reason == expected_reason
        if expected_markets is not None:
            assert res.official["markets"] == expected_markets
        assert {r["line_sha256"] for r in res.source_refs["official"]} == expected_hashes
        assert st.symbol_day_status(symbol, DAY) == "quarantined"
        assert read_reconciled_rows(st, symbol, DAY) == []

        rm = readmit_after_refetch(st, off_view, symbol, DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == "official_row_conflict"
        if expected_reason is not None:
            assert rm.reason == expected_reason
        assert {r["line_sha256"] for r in rm.source_refs["official"]} == expected_hashes
        assert st.symbol_day_status(symbol, DAY) == "quarantined"
        assert read_reconciled_rows(st, symbol, DAY) == []

        pass_st = _store(tmp_path / f"rf_pass_{symbol}_{label}")
        pass_st.put_symbol_day(symbol, DAY, _bars(symbol))
        assert reconcile_symbol_day(pass_st, clean_off, symbol, DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, symbol, DAY, CFG, clock=lambda: t_1000)
        assert pass_rerun.outcome == "official_row_conflict"
        assert pass_rerun.unchanged is False
        assert {r["line_sha256"] for r in pass_rerun.source_refs["official"]} == expected_hashes
        assert pass_st.symbol_day_status(symbol, DAY) == "quarantined"
        assert read_reconciled_rows(pass_st, symbol, DAY) == []

        rp_st = _store(tmp_path / f"rf_rp_{symbol}_{label}")
        rp_st.put_symbol_day(symbol, DAY, _bars(symbol, close=120.0))
        assert _run(rp_st, clean_off, symbol=symbol).outcome == "fail"
        assert readmit_after_refetch(
            rp_st, clean_off, symbol, DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
        ).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, symbol, DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == "official_row_conflict"
        assert rp_rerun.unchanged is False
        assert {r["line_sha256"] for r in rp_rerun.source_refs["official"]} == expected_hashes
        assert rp_st.symbol_day_status(symbol, DAY) == "quarantined"
        assert read_reconciled_rows(rp_st, symbol, DAY) == []


@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
@pytest.mark.parametrize(
    "bad_date_kwargs",
    [
        {"trade_date": 20261110},
        {"trade_date": "not-a-date"},
        {"as_of_date": "not-a-date"},
        {"as_of_date": 20261110},
    ],
)
def test_p1_1_body_invalid_higher_date_key_never_drops_market_and_quarantines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    bad_date_kwargs: dict[str, object],
) -> None:
    line_twse = _line(_quote("2330.TWSE"))
    line_tpex = _line(_quote("2330.TPEX", **bad_date_kwargs))
    lines = [line_twse, line_tpex] if order == "twse_first" else [line_tpex, line_twse]

    _assert_conflict_all_paths(
        tmp_path,
        monkeypatch,
        lines,
        expected_reason="conflicting_official_symbol_identity",
    )

    if order == "twse_first" and bad_date_kwargs == {"trade_date": 20261110}:
        # Solo body / norm-only with invalid higher-precedence trade_date also quarantines (0 bars).
        for idx, solo_line in enumerate((
            _line(_quote("2330.TWSE", trade_date=20261110)),
            _line(None, normalized_row=_quote("2330.TPEX", trade_date=20261110)),
        )):
            solo_off = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"solo_{idx}", [solo_line]), reader="run_files"
            )
            solo_st = _store(tmp_path / f"solo_st_{idx}")
            solo_st.put_symbol_day("2330", DAY, _bars())
            solo_res = _run(solo_st, solo_off)
            assert solo_res.outcome == "official_row_conflict"
            assert solo_res.reason == "conflicting_official_symbol_identity"
            assert read_reconciled_rows(solo_st, "2330", DAY) == []

        # Valid same-day trade_date / as_of_date controls pass solo and reject conflicting_official_markets when paired.
        for key in ("trade_date", "as_of_date"):
            valid_line = _line(_quote("2330.TWSE", **{key: DAY}))
            pass_off = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"valid_{key}", [valid_line]), reader="run_files"
            )
            pass_st = _store(tmp_path / f"valid_st_{key}")
            pass_st.put_symbol_day("2330", DAY, _bars())
            assert _run(pass_st, pass_off).outcome == "pass"
            assert len(read_reconciled_rows(pass_st, "2330", DAY)) == 271

            pair_off = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"pair_{key}", [valid_line, _line(_quote("2330.TPEX"))]),
                reader="run_files",
            )
            pair_st = _store(tmp_path / f"pair_st_{key}")
            pair_st.put_symbol_day("2330", DAY, _bars())
            pair_res = _run(pair_st, pair_off)
            assert pair_res.outcome == "official_row_conflict"
            assert pair_res.reason == "conflicting_official_markets"
            assert pair_res.official["markets"] == ["TPEX", "TWSE"]
            assert read_reconciled_rows(pair_st, "2330", DAY) == []


@pytest.mark.parametrize("order", ["twse_first", "conflict_first"])
@pytest.mark.parametrize(
    "direction",
    [
        "norm_raw_2330_canon_6488",
        "body_raw_6488_canon_2330",
        "norm_raw_2330_body_none",
        "norm_raw_2330_body_volume_shares",
        "body_raw_6488_volume_shares",
    ],
)
def test_p1_2_complete_body_preserves_same_day_raw_and_canonical_conflicts_both_sides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    direction: str,
) -> None:
    line_twse = _line(_quote("2330.TWSE"))
    norm_2330 = _quote("2330.TPEX", symbol_canonical="6488.TWSE", market="TW")
    if direction == "norm_raw_2330_canon_6488":
        line_conflict = _line(_quote("6488.TWSE"), normalized_row=norm_2330)
        expected_reason_2330 = "conflicting_official_markets_and_symbol_identity"
        expected_markets_2330: list[str] | None = ["TPEX", "TWSE"]
    elif direction == "body_raw_6488_canon_2330":
        line_conflict = _line(
            _quote("6488.TWSE", symbol_canonical="2330.TPEX"),
            normalized_row=_quote("6488.TWSE", market="TW"),
        )
        expected_reason_2330 = "conflicting_official_symbol_identity"
        expected_markets_2330 = None
    elif direction == "norm_raw_2330_body_none":
        line_conflict = _line(None, normalized_row=norm_2330)
        expected_reason_2330 = "conflicting_official_markets_and_symbol_identity"
        expected_markets_2330 = ["TPEX", "TWSE"]
    elif direction == "norm_raw_2330_body_volume_shares":
        body_vs = _quote("6488.TWSE")
        body_vs["volume_shares"] = body_vs.pop("volume")
        line_conflict = _line(body_vs, normalized_row=norm_2330)
        expected_reason_2330 = "conflicting_official_markets_and_symbol_identity"
        expected_markets_2330 = ["TPEX", "TWSE"]
    else:
        body_vs = _quote("6488.TWSE", symbol_canonical="2330.TPEX")
        body_vs["volume_shares"] = body_vs.pop("volume")
        line_conflict = _line(body_vs, normalized_row=_quote("6488.TWSE", market="TW"))
        expected_reason_2330 = "conflicting_official_symbol_identity"
        expected_markets_2330 = None

    lines = [line_twse, line_conflict] if order == "twse_first" else [line_conflict, line_twse]
    _assert_conflict_all_paths(
        tmp_path / "sym2330",
        monkeypatch,
        lines,
        symbol="2330",
        expected_reason=expected_reason_2330,
        expected_markets=expected_markets_2330,
    )

    # The 6488 side also rejects across full, scoped, report, initial, readmit, and reruns.
    _assert_conflict_all_paths(
        tmp_path / "sym6488",
        monkeypatch,
        [line_conflict],
        symbol="6488",
        expected_reason="conflicting_official_symbol_identity",
        clean_line=_line(_quote("6488.TWSE")),
    )

    if order == "twse_first" and direction == "norm_raw_2330_canon_6488":
        # Control 1: never borrow foreign OHLCV (close=200) or foreign TWSE market from 6488 body.
        no_borrow_line = _line(
            _quote("6488.TWSE", close=200),
            normalized_row=_quote("2330.TPEX", symbol_canonical="6488.TWSE", market="TW", close=104),
        )
        nb_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "no_borrow", [no_borrow_line]), reader="run_files"
        )
        nb_rows_2330 = nb_off.rows_for("2330", DAY)
        assert len(nb_rows_2330) == 1
        assert nb_rows_2330[0].close == Decimal("104")
        assert nb_rows_2330[0].market_claims == ("TPEX",)
        assert nb_rows_2330[0].identity_conflict is True
        nb_st = _store(tmp_path / "no_borrow_st")
        nb_st.put_symbol_day("2330", DAY, _bars())
        assert _run(nb_st, nb_off).outcome == "official_row_conflict"
        assert read_reconciled_rows(nb_st, "2330", DAY) == []

        # Control 2: other-day norm (day="2026-11-09") does not poison 2330 on DAY while quarantining 2026-11-09.
        xday_line = _line(
            _quote("6488.TWSE"),
            normalized_row=_quote("2330.TPEX", day="2026-11-09", symbol_canonical="6488.TWSE", market="TW"),
        )
        xday_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "xday", [line_twse, xday_line]), reader="run_files"
        )
        assert xday_off.rows_for("2330", DAY)[0].market == "TWSE"
        assert len(xday_off.rows_for("2330", DAY)) == 1
        assert xday_off.rows_for("2330", "2026-11-09")[0].identity_conflict is True
        xday_st = _store(tmp_path / "xday_st")
        xday_st.put_symbol_day("2330", DAY, _bars())
        assert _run(xday_st, xday_off).outcome == "pass"
        assert len(read_reconciled_rows(xday_st, "2330", DAY)) == 271

        # Control 3: cross-level norm.symbol="2330.TPEX" + meta.symbol_canonical="6488.TWSE" quarantines both sides.
        cross_line = _line(
            None,
            normalized_row=_quote("2330.TPEX", market="TW", trade_date=DAY),
            symbol_canonical="6488.TWSE",
        )
        cross_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "cross", [line_twse, cross_line]), reader="run_files"
        )
        for sym_check in ("2330", "6488"):
            cst = _store(tmp_path / f"cross_st_{sym_check}")
            cst.put_symbol_day(sym_check, DAY, _bars(sym_check))
            assert _run(cst, cross_off, symbol=sym_check).outcome == "official_row_conflict"
            assert read_reconciled_rows(cst, sym_check, DAY) == []


@pytest.mark.parametrize("with_norm", [True, False])
def test_p1_3_foreign_normalized_row_does_not_suppress_same_stock_outer_meta(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_norm: bool,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    foreign_norm = _quote("6488.TWSE", market="TW")
    extra_norm = {"normalized_row": foreign_norm} if with_norm else {}

    # 3A. Outer symbol="2330.TPEX" + date=DAY conflicts with body 2330.TWSE even with foreign normalized_row.
    for tag, body_quote in (
        ("date_key", _quote("2330.TWSE")),
        ("trade_date_key", {k: v for k, v in _quote("2330.TWSE", trade_date=DAY).items() if k != "date"}),
    ):
        conflict_line = _line(body_quote, symbol="2330.TPEX", date=DAY, **extra_norm)
        _assert_conflict_all_paths(
            tmp_path / f"case3a_{tag}",
            monkeypatch,
            [conflict_line],
            expected_reason="conflicting_official_markets",
            expected_markets=["TPEX", "TWSE"],
        )

    # 3B. Bare body + outer symbol="2330.TWSE" / bare outer formal row preserves outer available_time gate.
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean_3b", [_line(_quote("2330.TWSE"))]), reader="run_files"
    )

    for avail_tag, avail_val in (
        ("fut_2099", "2099-01-01T06:30:00Z"),
        ("late_1100", f"{DAY}T11:00:00Z"),
        ("bad_ts", "not-a-ts"),
        ("bare_outer_formal_2099", "2099-01-01T06:30:00Z"),
    ):
        if avail_tag == "bare_outer_formal_2099":
            meta_kwargs: dict[str, object] = {**_quote("2330", market="TW", available_time=avail_val), **extra_norm}
        else:
            meta_kwargs = {"symbol": "2330.TWSE", "date": DAY, "available_time": avail_val, **extra_norm}
        line_3b = _line(_quote("2330"), **meta_kwargs)
        rf_root = _write_run_files(tmp_path / f"off_3b_{avail_tag}", [line_3b])

        if avail_tag != "late_1100":
            rep_min = tmp_path / f"rep_min_3b_{avail_tag}"
            _store(rep_min).put_symbol_day("2330", DAY, _bars())
            before = _snapshot(tmp_path)
            rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
            assert _snapshot(tmp_path) == before
            assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

        rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
        rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
        for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
            st = _store(tmp_path / f"st_3b_{avail_tag}_{label}")
            st.put_symbol_day("2330", DAY, _bars())
            res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
            assert res.outcome == "pending_official"
            assert res.reason == "official_row_not_yet_available"
            assert read_reconciled_rows(st, "2330", DAY) == []

            q_st = _store(tmp_path / f"q_st_3b_{avail_tag}_{label}")
            q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(q_st, clean_off).outcome == "fail"
            rm = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
            assert rm.outcome == "pending_official"
            assert rm.reason == "official_row_not_yet_available"
            assert read_reconciled_rows(q_st, "2330", DAY) == []

            pass_st = _store(tmp_path / f"pass_st_3b_{avail_tag}_{label}")
            pass_st.put_symbol_day("2330", DAY, _bars())
            assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
            assert reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000).outcome == "pending_official"
            assert read_reconciled_rows(pass_st, "2330", DAY) == []

            rp_st = _store(tmp_path / f"rp_st_3b_{avail_tag}_{label}")
            rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(rp_st, clean_off).outcome == "fail"
            assert readmit_after_refetch(
                rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
            ).outcome == "pass"
            assert reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000).outcome == "pending_official"
            assert read_reconciled_rows(rp_st, "2330", DAY) == []

            if avail_tag == "late_1100":
                for target_st, runner in (
                    (st, lambda: reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                    (q_st, lambda: readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1200)),
                    (pass_st, lambda: reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                    (rp_st, lambda: reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                ):
                    p12 = runner()
                    assert p12.outcome == "pass"
                    assert p12.official_available_at == f"{DAY}T11:00:00Z"
                    assert len(read_reconciled_rows(target_st, "2330", DAY)) == 271

    if with_norm:
        # Control 1: prior-day foreign normalized_row still lets same-day outer meta hold pending / quarantine conflict.
        prior_foreign = _quote("6488.TWSE", day="2026-11-09", market="TW")
        pf_line_pend = _line(
            _quote("2330"), symbol="2330.TWSE", date=DAY, available_time="2099-01-01T06:30:00Z", normalized_row=prior_foreign
        )
        pf_off_pend = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "pf_pend", [pf_line_pend]), reader="run_files"
        )
        pf_st = _store(tmp_path / "pf_st")
        pf_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pf_st, pf_off_pend, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pending_official"

        pf_line_conf = _line(
            _quote("2330.TWSE"), symbol="2330.TPEX", date=DAY, normalized_row=prior_foreign
        )
        pf_off_conf = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "pf_conf", [pf_line_conf]), reader="run_files"
        )
        pf_conf_res = reconcile_symbol_day(pf_st, pf_off_conf, "2330", DAY, CFG, clock=lambda: t_0900)
        assert pf_conf_res.outcome == "official_row_conflict"
        assert pf_conf_res.reason == "conflicting_official_symbol_identity"
        assert read_reconciled_rows(pf_st, "2330", DAY) == []

        # Control 2: other-day outer meta (date=2026-11-09 or event_time=2026-11-11) + foreign norm never lends market.
        vol = REGULAR + sum(CATS.values())
        for c_tag, meta_extra in (
            ("meta_prev_date", {"symbol": "2330.TWSE", "date": "2026-11-09", "normalized_row": foreign_norm}),
            ("meta_next_evt", {"symbol": "2330.TWSE", "event_time": "2026-11-11T06:30:00Z", "normalized_row": foreign_norm}),
            ("unattributed_venue", {"venue": "TWSE", "normalized_row": foreign_norm}),
        ):
            ctrl_off = OfficialDaily.from_snapshot(
                _write_run_files(
                    tmp_path / f"ctrl_{c_tag}",
                    [_line(_quote("2330", volume=vol), **meta_extra)],
                    components=_twse_components("2330"),
                ),
                reader="run_files",
            )
            assert ctrl_off.rows_for("2330", DAY)[0].market is None
            ctrl_st = _store(tmp_path / f"ctrl_st_{c_tag}")
            ctrl_st.put_symbol_day("2330", DAY, _bars())
            ctrl_res = _run(ctrl_st, ctrl_off)
            assert ctrl_res.outcome == "fail"
            assert read_reconciled_rows(ctrl_st, "2330", DAY) == []


@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
@pytest.mark.parametrize("norm_kind", ["full_prev_norm", "minimal_prev_norm"])
@pytest.mark.parametrize("date_key", ["date", "trade_date", "as_of_date"])
def test_p1_1_other_day_norm_does_not_mask_same_day_outer_meta_market_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    norm_kind: str,
    date_key: str,
) -> None:
    line_a = _line(_quote("2330.TWSE"))
    prev_norm = (
        _quote("2330", day="2026-11-09", market="TW")
        if norm_kind == "full_prev_norm"
        else {"symbol": "2330", "date": "2026-11-09"}
    )
    line_b = _line(_quote("2330"), symbol="2330.TPEX", **{date_key: DAY}, normalized_row=prev_norm)
    lines = [line_a, line_b] if order == "twse_first" else [line_b, line_a]

    _assert_conflict_all_paths(
        tmp_path / "day_conflict",
        monkeypatch,
        lines,
        expected_reason="conflicting_official_markets",
        expected_markets=["TPEX", "TWSE"],
    )

    if order == "twse_first" and date_key == "date":
        # No-borrow controls: outer meta without an explicit same-day date cannot certify TWSE onto DAY.
        vol = REGULAR + sum(CATS.values())
        prev_vol_norm = (
            _quote("2330", day="2026-11-09", market="TW", volume=vol)
            if norm_kind == "full_prev_norm"
            else {"symbol": "2330", "date": "2026-11-09"}
        )
        for c_tag, meta_extra in (
            ("no_outer_date", {"symbol": "2330.TWSE"}),
            ("outer_prev_date", {"symbol": "2330.TWSE", "date": "2026-11-09"}),
            ("outer_event_time_only", {"symbol": "2330.TWSE", "event_time": f"{DAY}T06:30:00Z"}),
        ):
            ctrl_off = OfficialDaily.from_snapshot(
                _write_run_files(
                    tmp_path / f"ctrl_{c_tag}",
                    [_line(_quote("2330", volume=vol), normalized_row=prev_vol_norm, **meta_extra)],
                    components=_twse_components("2330"),
                ),
                reader="run_files",
            )
            assert ctrl_off.rows_for("2330", DAY)[0].market is None
            ctrl_st = _store(tmp_path / f"ctrl_st_{c_tag}")
            ctrl_st.put_symbol_day("2330", DAY, _bars())
            assert _run(ctrl_st, ctrl_off).outcome == "fail"
            assert read_reconciled_rows(ctrl_st, "2330", DAY) == []

        if norm_kind == "full_prev_norm":
            # 2026-11-09 bucket for full prev_norm quarantines (0 readable bars).
            prev_off = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / "prev_off", [line_b]),
                reader="run_files",
            )
            prev_rows = prev_off.rows_for("2330", "2026-11-09")
            assert len(prev_rows) == 1
            assert prev_rows[0].identity_conflict is True
            prev_st = _store(tmp_path / "prev_st")
            prev_st.put_symbol_day("2330", "2026-11-09", _bars(day="2026-11-09", fetched="2026-11-09T08:00:00Z"))
            prev_res = reconcile_symbol_day(
                prev_st, prev_off, "2330", "2026-11-09", CFG,
                clock=lambda: datetime(2026, 11, 9, 9, 0, tzinfo=timezone.utc),
            )
            assert prev_res.outcome == "official_row_conflict"
            assert read_reconciled_rows(prev_st, "2330", "2026-11-09") == []


@pytest.mark.parametrize("norm_kind", ["full_prev_norm", "minimal_prev_norm"])
@pytest.mark.parametrize(
    "outer_kind,avail_val",
    [
        ("suffixed", "2099-01-01T06:30:00Z"),
        ("suffixed", f"{DAY}T11:00:00Z"),
        ("suffixed", "not-a-ts"),
        ("bare_outer_formal", "2099-01-01T06:30:00Z"),
        ("bare_outer", "2099-01-01T06:30:00Z"),
    ],
)
def test_p1_1_other_day_norm_does_not_mask_same_day_outer_meta_available_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    norm_kind: str,
    outer_kind: str,
    avail_val: str,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    prev_norm = (
        _quote("2330", day="2026-11-09", market="TW")
        if norm_kind == "full_prev_norm"
        else {"symbol": "2330", "date": "2026-11-09"}
    )
    if outer_kind == "bare_outer_formal":
        meta_kwargs: dict[str, object] = {**_quote("2330", market="TW", available_time=avail_val)}
    elif outer_kind == "bare_outer":
        meta_kwargs = {"symbol": "2330", "date": DAY, "available_time": avail_val}
    else:
        meta_kwargs = {"symbol": "2330.TWSE", "date": DAY, "available_time": avail_val}
    line = _line(_quote("2330"), normalized_row=prev_norm, **meta_kwargs)
    rf_root = _write_run_files(tmp_path / "off", [line])

    if avail_val != f"{DAY}T11:00:00Z":
        rep_min = tmp_path / "rep_min"
        _store(rep_min).put_symbol_day("2330", DAY, _bars())
        before = _snapshot(tmp_path)
        rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
        assert _snapshot(tmp_path) == before
        assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE"))]),
        reader="run_files",
    )
    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])

    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        st = _store(tmp_path / f"st_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == "pending_official"
        assert res.reason == "official_row_not_yet_available"
        assert read_reconciled_rows(st, "2330", DAY) == []

        q_st = _store(tmp_path / f"q_{label}")
        q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(q_st, clean_off).outcome == "fail"
        rm = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == "pending_official"
        assert rm.reason == "official_row_not_yet_available"
        assert read_reconciled_rows(q_st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        assert reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000).outcome == "pending_official"
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(
            rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
        ).outcome == "pass"
        assert reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000).outcome == "pending_official"
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

        if avail_val == f"{DAY}T11:00:00Z":
            for target_st, runner in (
                (st, lambda: reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                (q_st, lambda: readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1200)),
                (pass_st, lambda: reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                (rp_st, lambda: reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
            ):
                p12 = runner()
                assert p12.outcome == "pass"
                assert p12.official_available_at == f"{DAY}T11:00:00Z"
                rows_out = read_reconciled_rows(target_st, "2330", DAY)
                assert len(rows_out) == 271
                assert all(r["replication_eligible"] is True for r in rows_out)


@pytest.mark.parametrize("norm_kind", ["foreign_6488", "full_prev_2330", "minimal_prev_2330"])
@pytest.mark.parametrize("meta_shape", ["suffixed_close_105", "bare_close_105", "suffixed_vol_26m", "suffixed_vol_shares_26m"])
def test_p1_1_foreign_or_other_day_norm_does_not_mask_same_day_outer_meta_ohlcv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    norm_kind: str,
    meta_shape: str,
) -> None:
    if norm_kind == "foreign_6488":
        norm: dict[str, object] = _quote("6488", market="TW")
    elif norm_kind == "full_prev_2330":
        norm = _quote("2330", day="2026-11-09", market="TW")
    else:
        norm = {"symbol": "2330", "date": "2026-11-09"}

    body_q = _quote("2330")
    if meta_shape == "suffixed_close_105":
        meta_q = _quote("2330.TWSE", close=105)
    elif meta_shape == "bare_close_105":
        meta_q = _quote("2330", market="TW", close=105)
    elif meta_shape == "suffixed_vol_26m":
        meta_q = _quote("2330.TWSE", volume=26_000_000)
    else:
        body_q["volume_shares"] = body_q.pop("volume")
        meta_q = _quote("2330.TWSE")
        meta_q["volume_shares"] = meta_q.pop("volume")
        meta_q["volume_shares"] = 26_000_000

    line = _line(body_q, **meta_q, normalized_row=norm)
    _assert_conflict_all_paths(
        tmp_path / "ohlcv_conflict",
        monkeypatch,
        [line],
        expected_reason="conflicting_official_rows",
    )

    if norm_kind == "foreign_6488" and meta_shape == "suffixed_close_105":
        # Controls: same-OHLCV outer passes; other-day outer close=105 stays off DAY and quarantines 2026-11-09;
        # foreign 6488 outer close=105 does not poison 2330.
        for c_tag, c_line in (
            ("same_ohlcv", _line(_quote("2330"), **_quote("2330.TWSE", close=104), normalized_row=norm)),
            ("prev_day_outer", _line(_quote("2330"), **_quote("2330.TWSE", day="2026-11-09", close=105), normalized_row=norm)),
            ("foreign_outer", _line(_quote("2330"), **_quote("6488.TWSE", close=105), normalized_row=norm)),
        ):
            ctrl_off = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"ctrl_{c_tag}", [c_line]),
                reader="run_files",
            )
            ctrl_st = _store(tmp_path / f"ctrl_st_{c_tag}")
            ctrl_st.put_symbol_day("2330", DAY, _bars())
            assert _run(ctrl_st, ctrl_off).outcome == "pass"
            rows_out = read_reconciled_rows(ctrl_st, "2330", DAY)
            assert len(rows_out) == 271
            assert all(r["replication_eligible"] is True for r in rows_out)


@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
@pytest.mark.parametrize("date_key", ["trade_date", "as_of_date"])
@pytest.mark.parametrize("bad_val", [20261110, "not-a-date"])
def test_p1_2_body_invalid_higher_date_with_volume_shares_quarantines_all_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    date_key: str,
    bad_val: object,
) -> None:
    line_a = _line(_quote("2330.TWSE"))
    b = _quote("2330.TPEX", **{date_key: bad_val})
    b["volume_shares"] = b.pop("volume")
    line_b = _line(b)
    lines = [line_a, line_b] if order == "twse_first" else [line_b, line_a]

    _assert_conflict_all_paths(
        tmp_path / "pair",
        monkeypatch,
        lines,
        expected_reason="conflicting_official_symbol_identity",
    )
    rf_full = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "chk", lines), reader="run_files")
    assert rf_full.line_counts is not None
    assert rf_full.line_counts["missing_required_field"] == 0

    if order == "twse_first" and bad_val == 20261110:
        # Norm-only and solo volume_shares with invalid higher-precedence date also quarantine (0 bars).
        for idx, solo_line in enumerate((line_b, _line(None, normalized_row=b))):
            solo_off = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"solo_{idx}", [solo_line]),
                reader="run_files",
            )
            solo_st = _store(tmp_path / f"solo_st_{idx}")
            solo_st.put_symbol_day("2330", DAY, _bars())
            solo_res = _run(solo_st, solo_off)
            assert solo_res.outcome == "official_row_conflict"
            assert solo_res.reason == "conflicting_official_symbol_identity"
            assert read_reconciled_rows(solo_st, "2330", DAY) == []

        # Valid same-day date + volume_shares passes solo (271 bars) and conflicts on cross-market pair.
        valid_b = _quote("2330.TWSE", **{date_key: DAY})
        valid_b["volume_shares"] = valid_b.pop("volume")
        valid_line = _line(valid_b)
        pass_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "valid_solo", [valid_line]),
            reader="run_files",
        )
        pass_st = _store(tmp_path / "valid_st")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert _run(pass_st, pass_off).outcome == "pass"
        assert len(read_reconciled_rows(pass_st, "2330", DAY)) == 271

        pair_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "valid_pair", [valid_line, _line(_quote("2330.TPEX"))]),
            reader="run_files",
        )
        pair_st = _store(tmp_path / "valid_pair_st")
        pair_st.put_symbol_day("2330", DAY, _bars())
        pair_res = _run(pair_st, pair_off)
        assert pair_res.outcome == "official_row_conflict"
        assert pair_res.reason == "conflicting_official_markets"
        assert pair_res.official["markets"] == ["TPEX", "TWSE"]
        assert read_reconciled_rows(pair_st, "2330", DAY) == []

        # Malformed volume_shares skips as parse_failed without admitting a row.
        bad_vol_b = _quote("2330.TWSE", **{date_key: DAY})
        del bad_vol_b["volume"]
        bad_vol_b["volume_shares"] = "bad"
        bad_vol_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "bad_vol", [_line(bad_vol_b)]),
            reader="run_files",
            diagnose_symbols=["2330"],
        )
        assert bad_vol_off.rows_for("2330", DAY) == []
        assert bad_vol_off.skip_cause("2330", DAY) == "parse_failed"


@pytest.mark.parametrize("order", ["twse_first", "alias_first"])
@pytest.mark.parametrize("body_mode", ["dict", "json_str"])
@pytest.mark.parametrize("bad_shares", [999, 0])
def test_p1_3_same_code_lots_and_conflicting_volume_shares_quarantines_both_readers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    body_mode: str,
    bad_shares: int,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    q_twse = _quote("2330.TWSE", market="TW")
    q_lots = _quote("2330", market="TW", volume=None, volume_lots=27100, volume_shares=bad_shares)
    if body_mode == "json_str":
        line_a = _line(json.dumps(q_twse))
        line_b = _line(json.dumps(q_lots))
    else:
        line_a = _line(q_twse)
        line_b = _line(q_lots)
    lines = [line_a, line_b] if order == "twse_first" else [line_b, line_a]

    # 1. effective_metadata -> DailyBarsStore.write_records -> daily_bars quarantines (0 bars).
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    records = [
        SimpleNamespace(source_id=f"s-{idx}", metadata=effective_metadata(json.loads(line)))
        for idx, line in enumerate(lines)
    ]
    write_res = dbs.write_records(records, ingest_run_id="run")
    assert write_res["rows"] == 2
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_st")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_st, db_off)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_rows"
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    # 2. run_files across full, scoped, build_report, initial, readmit, and prior pass/readmitted reruns.
    _assert_conflict_all_paths(
        tmp_path / "rf",
        monkeypatch,
        lines,
        expected_reason="conflicting_official_rows",
    )

    if order == "twse_first" and body_mode == "dict" and bad_shares == 999:
        # Solo conflicting lots+volume_shares also quarantines on run_files (0 bars).
        solo_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "solo", [line_b]), reader="run_files")
        solo_st = _store(tmp_path / "solo_st")
        solo_st.put_symbol_day("2330", DAY, _bars())
        solo_res = _run(solo_st, solo_off)
        assert solo_res.outcome == "official_row_conflict"
        assert solo_res.reason == "conflicting_official_rows"
        assert read_reconciled_rows(solo_st, "2330", DAY) == []

        # Control 1: agreeing volume_shares=27_100_000 passes on BOTH daily_bars and run_files (both orders).
        q_ok_shares = _quote("2330", market="TW", volume=None, volume_lots=27100, volume_shares=27_100_000)
        for c_order, c_lines in (
            ("twse_first", [_line(q_twse), _line(q_ok_shares)]),
            ("alias_first", [_line(q_ok_shares), _line(q_twse)]),
        ):
            ok_bars_root = tmp_path / f"ok_bars_{c_order}"
            ok_dbs = DailyBarsStore(ok_bars_root)
            ok_recs = [
                SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln)))
                for i, ln in enumerate(c_lines)
            ]
            assert ok_dbs.write_records(ok_recs, ingest_run_id="run")["rows"] == 2
            ok_db_off = OfficialDaily.from_snapshot(
                ok_bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"]
            )
            ok_db_st = _store(tmp_path / f"ok_db_st_{c_order}")
            ok_db_st.put_symbol_day("2330", DAY, _bars())
            assert _run(ok_db_st, ok_db_off).outcome == "pass"
            assert len(read_reconciled_rows(ok_db_st, "2330", DAY)) == 271

            ok_rf_off = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"ok_rf_{c_order}", c_lines),
                reader="run_files",
            )
            ok_rf_st = _store(tmp_path / f"ok_rf_st_{c_order}")
            ok_rf_st.put_symbol_day("2330", DAY, _bars())
            ok_rf_res = _run(ok_rf_st, ok_rf_off)
            assert ok_rf_res.outcome == "pass"
            rows_out = read_reconciled_rows(ok_rf_st, "2330", DAY)
            assert len(rows_out) == 271
            assert all(r["replication_eligible"] is True for r in rows_out)

        # Control 2: lots-only (no volume_shares) maintains normal pass across both orders on run_files.
        q_lots_only = _quote("2330", market="TW", volume=None, volume_lots=27100)
        for c_order, c_lines in (
            ("twse_first", [_line(q_twse), _line(q_lots_only)]),
            ("alias_first", [_line(q_lots_only), _line(q_twse)]),
        ):
            lo_off = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"lo_rf_{c_order}", c_lines),
                reader="run_files",
            )
            lo_st = _store(tmp_path / f"lo_rf_st_{c_order}")
            lo_st.put_symbol_day("2330", DAY, _bars())
            assert _run(lo_st, lo_off).outcome == "pass"
            assert len(read_reconciled_rows(lo_st, "2330", DAY)) == 271


@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
@pytest.mark.parametrize("body_mode", ["json_str", "dict"])
@pytest.mark.parametrize(
    "shape",
    [
        "codex_tpex_body_and_norm",
        "coarse_tw_body_tpex_norm",
        "tpex_body_norm_trade_date_only",
        "tpex_body_outer_meta_trade_date",
    ],
)
def test_partial_norm_dateless_body_cross_market_conflicts_both_readers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    body_mode: str,
    shape: str,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    line_a = _line(_quote("2330.TWSE", market="TW"))
    if shape == "codex_tpex_body_and_norm":
        b = _quote("2330.TPEX", market="TW")
        del b["date"]
        meta: dict[str, object] = {"normalized_row": {"symbol": "2330.TPEX", "trade_date": DAY}}
    elif shape == "coarse_tw_body_tpex_norm":
        b = _quote("2330.TW", market="TW")
        del b["date"]
        meta = {"normalized_row": {"symbol": "2330.TPEX", "trade_date": DAY}}
    elif shape == "tpex_body_norm_trade_date_only":
        b = _quote("2330.TPEX", market="TW")
        del b["date"]
        meta = {"normalized_row": {"trade_date": DAY}}
    else:
        b = _quote("2330.TPEX", market="TW")
        del b["date"]
        meta = {"trade_date": DAY}
    line_b = _line(json.dumps(b) if body_mode == "json_str" else b, **meta)
    lines = [line_a, line_b] if order == "twse_first" else [line_b, line_a]
    expected_hashes = {hashlib.sha256(line.encode("utf-8")).hexdigest() for line in lines}
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    later = NOW + timedelta(hours=1)

    # 1. effective_metadata -> DailyBarsStore.write_records -> daily_bars quarantines (0 bars).
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    records = [
        SimpleNamespace(source_id=f"s-{idx}", metadata=effective_metadata(json.loads(line)))
        for idx, line in enumerate(lines)
    ]
    write_res = dbs.write_records(records, ingest_run_id="run")
    assert write_res["rows"] == 2
    assert write_res["rejected"] == {}

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    db_rep_min = tmp_path / "db_rep_min"
    _store(db_rep_min).put_symbol_day("2330", DAY, _bars())
    before_db = _snapshot(tmp_path)
    db_rep = report.build_report(db_rep_min, bars_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before_db
    assert db_rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert db_rep["non_pass"][0]["reason"] == "conflicting_official_markets"

    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_st")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_st, db_off)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_markets"
    assert db_res.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    db_rm = readmit_after_refetch(db_st, db_off, "2330", DAY, fresh_bars, CFG, clock=lambda: later)
    assert db_rm.outcome == "official_row_conflict"
    assert db_rm.reason == "conflicting_official_markets"
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    # 2. run_files across full, scoped, build_report, initial, readmit, and prior pass/readmitted reruns.
    _assert_conflict_all_paths(
        tmp_path / "rf",
        monkeypatch,
        lines,
        expected_reason="conflicting_official_markets",
        expected_markets=["TPEX", "TWSE"],
    )
    rf_full = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "chk", lines), reader="run_files")
    assert rf_full.line_counts is not None
    assert rf_full.line_counts["missing_required_field"] == 0

    if order == "twse_first" and body_mode == "json_str" and shape == "codex_tpex_body_and_norm":
        # Single-line dateless 2330.TWSE body + 2330.TPEX partial normalized_row also quarantines.
        solo_b = _quote("2330.TWSE", market="TW")
        del solo_b["date"]
        solo_line = _line(json.dumps(solo_b), normalized_row={"symbol": "2330.TPEX", "trade_date": DAY})
        solo_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "solo", [solo_line]), reader="run_files")
        assert solo_off.line_counts is not None
        assert solo_off.line_counts["missing_required_field"] == 0
        solo_st = _store(tmp_path / "solo_st")
        solo_st.put_symbol_day("2330", DAY, _bars())
        solo_res = _run(solo_st, solo_off)
        assert solo_res.outcome == "official_row_conflict"
        assert solo_res.reason == "conflicting_official_markets"
        assert solo_res.official["markets"] == ["TPEX", "TWSE"]
        assert read_reconciled_rows(solo_st, "2330", DAY) == []
        assert len(expected_hashes) == 2


@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
@pytest.mark.parametrize("keep_date", [False, True])
@pytest.mark.parametrize(
    "override_case,override_fields",
    [
        ("close_105", {"close": 105}),
        ("volume_26m", {"volume": 26_000_000}),
        ("open_101", {"open": 101}),
        ("high_106", {"high": 106}),
        ("low_98", {"low": 98}),
    ],
)
def test_partial_norm_ohlcv_overrides_quarantine_both_readers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    keep_date: bool,
    override_case: str,
    override_fields: dict[str, object],
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    line_a = _line(_quote("2330.TWSE", market="TW"))
    b = _quote("2330.TW", market="TW")
    norm: dict[str, object] = dict(override_fields)
    if not keep_date:
        del b["date"]
        norm.update({"symbol": "2330.TW", "trade_date": DAY})
    line_b = _line(json.dumps(b), normalized_row=norm)
    lines = [line_a, line_b] if order == "twse_first" else [line_b, line_a]

    # 1. effective_metadata -> DailyBarsStore.write_records -> daily_bars quarantines (0 bars).
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    records = [
        SimpleNamespace(source_id=f"s-{idx}", metadata=effective_metadata(json.loads(line)))
        for idx, line in enumerate(lines)
    ]
    assert dbs.write_records(records, ingest_run_id="run")["rows"] == 2
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_st")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_st, db_off)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_rows"
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    # 2. run_files across all 6 paths.
    _assert_conflict_all_paths(
        tmp_path / "rf",
        monkeypatch,
        lines,
        expected_reason="conflicting_official_rows",
    )
    rf_full = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "chk", lines), reader="run_files")
    assert rf_full.line_counts is not None
    assert rf_full.line_counts["missing_required_field"] == 0

    if order == "twse_first" and keep_date and override_case in ("close_105", "volume_26m"):
        # Solo body+partial norm override and body-missing-close + norm close=105 also quarantine.
        solo_st = _store(tmp_path / "solo_st")
        solo_st.put_symbol_day("2330", DAY, _bars())
        solo_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "solo", [line_b]), reader="run_files")
        solo_res = _run(solo_st, solo_off)
        assert solo_res.outcome == "official_row_conflict"
        assert solo_res.reason == "conflicting_official_rows"
        assert read_reconciled_rows(solo_st, "2330", DAY) == []

        if override_case == "close_105":
            b_no_close = _quote("2330.TW", market="TW")
            del b_no_close["close"]
            no_close_line = _line(json.dumps(b_no_close), normalized_row={"close": 105})
            _assert_conflict_all_paths(
                tmp_path / "no_close",
                monkeypatch,
                [line_a, no_close_line],
                expected_reason="conflicting_official_rows",
            )


@pytest.mark.parametrize("keep_date", [False, True])
@pytest.mark.parametrize(
    "avail_case,avail_val,expected_ts",
    [
        ("future_2099", "2099-11-10T11:00:00Z", "2099-11-10T11:00:00Z"),
        ("late_1100", f"{DAY}T11:00:00Z", f"{DAY}T11:00:00Z"),
        ("naive_1100", f"{DAY}T11:00:00", f"{DAY}T11:00:00Z"),
        ("malformed", "not-a-ts", None),
    ],
)
def test_partial_norm_available_time_gates_both_readers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    keep_date: bool,
    avail_case: str,
    avail_val: str,
    expected_ts: str | None,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    line_a = _line(_quote("2330.TWSE", market="TW"))
    b = _quote("2330.TW", market="TW")
    norm: dict[str, object] = {"available_time": avail_val}
    if not keep_date:
        del b["date"]
        norm.update({"symbol": "2330.TW", "trade_date": DAY})
    line_b = _line(json.dumps(b), normalized_row=norm)
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [line_a]), reader="run_files")
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    for order, lines in (("twse_first", [line_a, line_b]), ("alias_first", [line_b, line_a])):
        sub = tmp_path / order
        expected_hashes = {hashlib.sha256(ln.encode("utf-8")).hexdigest() for ln in lines}

        if avail_case != "malformed":
            bars_root = sub / "daily_bars"
            dbs = DailyBarsStore(bars_root)
            recs = [
                SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln)))
                for i, ln in enumerate(lines)
            ]
            assert dbs.write_records(recs, ingest_run_id="run")["rows"] == 2
            db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
            db_st = _store(sub / "db_st")
            db_st.put_symbol_day("2330", DAY, _bars())
            db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
            assert db_res.outcome == "pending_official"
            assert db_res.official_available_at == expected_ts
            assert read_reconciled_rows(db_st, "2330", DAY) == []

        monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
        rf_root = _write_run_files(sub / "rf", lines)
        if avail_case in ("future_2099", "malformed"):
            rep_min = sub / "rep_min"
            _store(rep_min).put_symbol_day("2330", DAY, _bars())
            before = _snapshot(sub)
            rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
            assert _snapshot(sub) == before
            assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

        rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
        rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
        assert rf_full.line_counts is not None and rf_full.line_counts["missing_required_field"] == 0

        for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
            st = _store(sub / f"rf_{label}")
            st.put_symbol_day("2330", DAY, _bars())
            res_09 = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
            assert res_09.outcome == "pending_official"
            assert res_09.reason == "official_row_not_yet_available"
            assert res_09.official_available_at == expected_ts
            assert read_reconciled_rows(st, "2330", DAY) == []

            q_st = _store(sub / f"rf_q_{label}")
            q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(q_st, clean_off).outcome == "fail"
            rm_10 = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
            assert rm_10.outcome == "pending_official"
            assert rm_10.official_available_at == expected_ts
            assert read_reconciled_rows(q_st, "2330", DAY) == []

            pass_st = _store(sub / f"rf_pass_{label}")
            pass_st.put_symbol_day("2330", DAY, _bars())
            assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
            pass_pending = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
            assert pass_pending.outcome == "pending_official"
            assert pass_pending.unchanged is False
            assert read_reconciled_rows(pass_st, "2330", DAY) == []

            rp_st = _store(sub / f"rf_rp_{label}")
            rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(rp_st, clean_off).outcome == "fail"
            assert readmit_after_refetch(
                rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
            ).outcome == "pass"
            rp_pending = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
            assert rp_pending.outcome == "pending_official"
            assert rp_pending.unchanged is False
            assert read_reconciled_rows(rp_st, "2330", DAY) == []

            if avail_case in ("late_1100", "naive_1100"):
                for target_st, runner in (
                    (st, lambda: reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                    (q_st, lambda: readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1200)),
                    (pass_st, lambda: reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                    (rp_st, lambda: reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)),
                ):
                    p12 = runner()
                    assert p12.outcome == "pass"
                    assert p12.unchanged is False
                    assert p12.official_available_at == f"{DAY}T11:00:00Z"
                    assert p12.reconciled_at == f"{DAY}T12:00:00Z"
                    assert {r["line_sha256"] for r in p12.source_refs["official_rows"]} == expected_hashes
                    assert len(read_reconciled_rows(target_st, "2330", DAY)) == 271


def test_partial_norm_legal_aliases_no_guess_no_borrow_and_skips(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    t_1000 = NOW + timedelta(hours=1)
    t_1100 = NOW + timedelta(hours=2)

    # 1. Legal aliases with dateless body + partial norm pass in both orders on daily_bars & run_files,
    # and appending B to a prior pass/readmitted day refreshes refs rather than returning unchanged=True.
    line_a = _line(_quote("2330.TWSE", market="TW"))
    b_alias = _quote("2330.TW", market="TW")
    del b_alias["date"]
    line_b = _line(json.dumps(b_alias), normalized_row={"symbol": "2330.TW", "trade_date": DAY}, venue="TSE")
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [line_a]), reader="run_files")

    for order, lines in (("twse_first", [line_a, line_b]), ("alias_first", [line_b, line_a])):
        sub = tmp_path / f"alias_{order}"
        expected_hashes = {hashlib.sha256(ln.encode("utf-8")).hexdigest() for ln in lines}
        bars_root = sub / "bars"
        DailyBarsStore(bars_root).write_records(
            [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(lines)],
            ingest_run_id="run",
        )
        db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
        db_st = _store(sub / "db_st")
        db_st.put_symbol_day("2330", DAY, _bars())
        assert _run(db_st, db_off).outcome == "pass"
        assert len(read_reconciled_rows(db_st, "2330", DAY)) == 271

        rf_off = OfficialDaily.from_snapshot(_write_run_files(sub / "rf", lines), reader="run_files")
        st = _store(sub / "rf_st")
        st.put_symbol_day("2330", DAY, _bars())
        res = _run(st, rf_off)
        assert res.outcome == "pass"
        assert {r["line_sha256"] for r in res.source_refs["official_rows"]} == expected_hashes
        assert len(read_reconciled_rows(st, "2330", DAY)) == 271

        rerun_same = reconcile_symbol_day(st, rf_off, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rerun_same.outcome == "pass" and rerun_same.unchanged is True

        pass_st = _store(sub / "pass_st")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert _run(pass_st, clean_off).outcome == "pass"
        refreshed = reconcile_symbol_day(pass_st, rf_off, "2330", DAY, CFG, clock=lambda: t_1000)
        assert refreshed.outcome == "pass" and refreshed.unchanged is False
        assert {r["line_sha256"] for r in refreshed.source_refs["official_rows"]} == expected_hashes

        rp_st = _store(sub / "rp_st")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000).outcome == "pass"
        rp_ref = reconcile_symbol_day(rp_st, rf_off, "2330", DAY, CFG, clock=lambda: t_1100)
        assert rp_ref.outcome == "pass" and rp_ref.unchanged is False
        assert {r["line_sha256"] for r in rp_ref.source_refs["official_rows"]} == expected_hashes

    # 6488.TWO + dateless 6488 + exchange="OTC" also passes in both orders.
    b_6488 = _quote("6488", market="TW")
    del b_6488["date"]
    line_6488_a = _line(_quote("6488.TWO", market="TW"))
    line_6488_b = _line(json.dumps(b_6488), normalized_row={"symbol": "6488", "trade_date": DAY}, exchange="OTC")
    for order, lines_6488 in (("two_first", [line_6488_a, line_6488_b]), ("otc_first", [line_6488_b, line_6488_a])):
        st_6488 = _store(tmp_path / f"st_6488_{order}")
        st_6488.put_symbol_day("6488", DAY, _bars("6488"))
        off_6488 = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"rf_6488_{order}", lines_6488), reader="run_files")
        res_6488 = _run(st_6488, off_6488, symbol="6488")
        assert res_6488.outcome == "pass"
        assert len(read_reconciled_rows(st_6488, "6488", DAY)) == 271

    # 2. Coarse 2330.TW alone stays market=None and fails closed on components.
    vol = REGULAR + sum(CATS.values())
    b_coarse = _quote("2330.TW", market="TW", volume=vol)
    del b_coarse["date"]
    coarse_line = _line(json.dumps(b_coarse), normalized_row={"symbol": "2330.TW", "trade_date": DAY})
    coarse_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "coarse", [coarse_line], components=_twse_components("2330")),
        reader="run_files",
    )
    assert coarse_off.rows_for("2330", DAY)[0].market is None
    coarse_st = _store(tmp_path / "coarse_st")
    coarse_st.put_symbol_day("2330", DAY, _bars())
    assert _run(coarse_st, coarse_off).outcome == "fail"
    assert read_reconciled_rows(coarse_st, "2330", DAY) == []

    # 3. Cross-stock no-borrow: dateless 6488.TWSE body + 2330.TPEX partial norm yields 0 rows for both.
    b_6488_x = _quote("6488.TWSE", market="TW")
    del b_6488_x["date"]
    xstock_line = _line(json.dumps(b_6488_x), normalized_row={"symbol": "2330.TPEX", "trade_date": DAY})
    xstock_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "xstock", [xstock_line]), reader="run_files")
    assert xstock_off.rows_for("2330", DAY) == []
    assert xstock_off.rows_for("6488", DAY) == []

    # 4. Cross-day no-borrow: 2026-11-09 body + DAY norm yields 0 rows on DAY; DAY body + 2026-11-09 norm never borrows.
    b_prev = _quote("2330.TWSE", day="2026-11-09", market="TW")
    xday_line1 = _line(json.dumps(b_prev), normalized_row={"symbol": "2330.TPEX", "trade_date": DAY})
    xday_off1 = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "xday1", [xday_line1]), reader="run_files")
    assert xday_off1.rows_for("2330", DAY) == []

    b_cur = _quote("2330.TW", market="TW")
    xday_line2 = _line(json.dumps(b_cur), normalized_row={"symbol": "2330.TPEX", "trade_date": "2026-11-09", "close": 105})
    xday_off2 = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "xday2", [xday_line2]), reader="run_files")
    assert xday_off2.rows_for("2330", "2026-11-09") == []
    day2_rows = xday_off2.rows_for("2330", DAY)
    assert len(day2_rows) == 1
    assert day2_rows[0].close == Decimal("104")
    assert day2_rows[0].market is None

    # 5. Provisional, not_traded, and truly incomplete dateless rows still skip cleanly.
    b_prov_day = _quote("2330.TWSE", market="TW")
    b_prov_dateless = _quote("2330.TWSE", market="TW")
    del b_prov_dateless["date"]
    b_nt = _quote("2330.TWSE", market="TW")
    del b_nt["date"]
    b_inc = _quote("2330.TWSE", market="TW")
    del b_inc["date"]
    del b_inc["close"]
    skip_off = OfficialDaily.from_snapshot(
        _write_run_files(
            tmp_path / "skips",
            [
                _line(json.dumps(b_prov_day), normalized_row={"close": 105}, collector_close={"provisional": True}),
                _line(json.dumps(b_prov_dateless), normalized_row={"trade_date": DAY}, collector_close={"provisional": True}),
                _line(json.dumps(b_nt), normalized_row={"trade_date": DAY, "trading_status": "not_traded"}),
                _line(json.dumps(b_inc), normalized_row={"trade_date": DAY}),
            ],
        ),
        reader="run_files",
    )
    assert skip_off.line_counts is not None
    assert skip_off.line_counts["official_rows"] == 0
    assert skip_off.line_counts["provisional_non_official"] == 1
    assert skip_off.line_counts["missing_required_field"] >= 2
    assert skip_off.rows_for("2330", DAY) == []


@pytest.mark.parametrize("order", ["twse_first", "alias_first"])
@pytest.mark.parametrize(
    "case_name,norm_fields,expected_outcome,expected_reason,expected_markets,expected_avail",
    [
        ("tpex", {"symbol": "2330.TPEX"}, "official_row_conflict", "conflicting_official_markets", ["TPEX", "TWSE"], None),
        ("close_105", {"close": 105}, "official_row_conflict", "conflicting_official_rows", None, None),
        ("vol_26m", {"volume": 26_000_000}, "official_row_conflict", "conflicting_official_rows", None, None),
        ("avail_2099", {"available_time": "2099-11-10T11:00:00Z"}, "pending_official", "official_row_not_yet_available", None, "2099-11-10T11:00:00Z"),
        ("same_market_twse", {"symbol": "2330.TWSE"}, "pass", "", None, f"{DAY}T06:30:00Z"),
    ],
)
def test_partial_norm_outer_event_time_parity_both_readers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    case_name: str,
    norm_fields: dict[str, object],
    expected_outcome: str,
    expected_reason: str,
    expected_markets: list[str] | None,
    expected_avail: str | None,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    line_a = _line(_quote("2330.TWSE", market="TW"))
    line_b = _line(
        json.dumps(_quote("2330.TW", market="TW")),
        normalized_row=dict(norm_fields),
        event_time="2026-11-11T06:30:00Z",
    )
    lines = [line_a, line_b] if order == "twse_first" else [line_b, line_a]
    expected_hashes = {hashlib.sha256(ln.encode("utf-8")).hexdigest() for ln in lines}
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [line_a]), reader="run_files")

    # 1. effective_metadata -> DailyBarsStore.write_records -> daily_bars parity.
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    recs = [
        SimpleNamespace(source_id=f"s-{idx}", metadata=effective_metadata(json.loads(ln)))
        for idx, ln in enumerate(lines)
    ]
    write_res = dbs.write_records(recs, ingest_run_id="run")
    assert write_res["rejected"] == {}
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_st")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
    assert db_res.outcome == expected_outcome
    assert db_res.reason == expected_reason
    if expected_markets is not None:
        assert db_res.official["markets"] == expected_markets
    if expected_avail is not None:
        assert db_res.official_available_at == expected_avail
    assert len(read_reconciled_rows(db_st, "2330", DAY)) == (271 if expected_outcome == "pass" else 0)

    # 2. run_files across build_report, full/scoped, initial, readmit, and prior pass/readmitted reruns.
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "rf", lines)
    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {expected_outcome: 1}
    if expected_outcome == "official_row_conflict":
        assert rep["non_pass"][0]["reason"] == expected_reason

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        st = _store(tmp_path / f"st_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == expected_outcome
        assert res.reason == expected_reason
        if expected_markets is not None:
            assert res.official["markets"] == expected_markets
        if expected_avail is not None:
            assert res.official_available_at == expected_avail
        assert len(read_reconciled_rows(st, "2330", DAY)) == (271 if expected_outcome == "pass" else 0)
        if expected_outcome == "pass":
            assert {r["line_sha256"] for r in res.source_refs["official_rows"]} == expected_hashes
        elif expected_outcome == "official_row_conflict":
            assert {r["line_sha256"] for r in res.source_refs["official"]} == expected_hashes

        q_st = _store(tmp_path / f"q_{label}")
        q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
        rm = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == expected_outcome
        assert rm.reason == expected_reason
        assert len(read_reconciled_rows(q_st, "2330", DAY)) == (271 if expected_outcome == "pass" else 0)

        pass_st = _store(tmp_path / f"pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert pass_rerun.outcome == expected_outcome
        assert pass_rerun.unchanged is False
        assert len(read_reconciled_rows(pass_st, "2330", DAY)) == (271 if expected_outcome == "pass" else 0)

        rp_st = _store(tmp_path / f"rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert reconcile_symbol_day(rp_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
        assert readmit_after_refetch(
            rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_0900 + timedelta(minutes=45)
        ).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == expected_outcome
        assert rp_rerun.unchanged is False
        assert len(read_reconciled_rows(rp_st, "2330", DAY)) == (271 if expected_outcome == "pass" else 0)


def test_partial_norm_outer_event_time_date_keys_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    line_a = _line(_quote("2330.TWSE", market="TW"))

    # 1. Rotating body date key (date / trade_date / as_of_date) under outer event_time=2026-11-11 matches daily_bars.
    for date_key in ("date", "trade_date", "as_of_date"):
        b_tpex = _quote("2330.TW", market="TW")
        if date_key != "date":
            b_tpex[date_key] = b_tpex.pop("date")
        line_b = _line(json.dumps(b_tpex), normalized_row={"symbol": "2330.TPEX"}, event_time="2026-11-11T06:30:00Z")
        dbs = DailyBarsStore(tmp_path / f"dk_bars_{date_key}")
        dbs.write_records(
            [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(l))) for i, l in enumerate([line_a, line_b])],
            ingest_run_id="run",
        )
        db_off = OfficialDaily.from_snapshot(tmp_path / f"dk_bars_{date_key}", reader="daily_bars", session_date=DAY, symbols=["2330"])
        rf_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"dk_rf_{date_key}", [line_a, line_b]), reader="run_files")
        for tag, view in (("db", db_off), ("rf", rf_off)):
            st = _store(tmp_path / f"dk_st_{date_key}_{tag}")
            st.put_symbol_day("2330", DAY, _bars())
            res = _run(st, view)
            assert res.outcome == "official_row_conflict"
            assert res.official["markets"] == ["TPEX", "TWSE"]
            assert read_reconciled_rows(st, "2330", DAY) == []

    # 2. Compatible bare body + components + partial norm symbol_canonical + outer event_time=2026-11-11 passes on both readers.
    vol = REGULAR + sum(CATS.values())
    comp_line = _line(_quote("2330", volume=vol, market="TW"), normalized_row={"symbol_canonical": "2330.TWSE"}, event_time="2026-11-11T06:30:00Z")
    comp_bars = tmp_path / "comp_bars"
    DailyBarsStore(comp_bars).write_records(
        [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(comp_line)))],
        ingest_run_id="run",
    )
    (comp_bars / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
    (comp_bars / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
        "".join(json.dumps(c) + "\n" for c in _twse_components("2330")), encoding="utf-8"
    )
    comp_rf = _write_run_files(tmp_path / "comp_rf", [comp_line], components=_twse_components("2330"))
    for rdr, root_dir in (("daily_bars", comp_bars), ("run_files", comp_rf)):
        st = _store(tmp_path / f"comp_st_{rdr}")
        st.put_symbol_day("2330", DAY, _bars())
        off = OfficialDaily.from_snapshot(root_dir, reader=rdr, session_date=DAY, symbols=["2330"])
        res = _run(st, off)
        assert res.outcome == "pass"
        assert len(read_reconciled_rows(st, "2330", DAY)) == 271

    # 3. Cross-day / cross-stock guards remain intact.
    b_dateless = _quote("2330.TW", market="TW")
    del b_dateless["date"]
    dateless_line = _line(json.dumps(b_dateless), normalized_row={"symbol": "2330.TPEX"}, event_time="2026-11-11T06:30:00Z")
    dateless_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "dateless", [dateless_line]), reader="run_files")
    assert dateless_off.rows_for("2330", DAY) == []
    assert len(dateless_off.rows_for("2330", "2026-11-11")) == 1

    for bad_meta in (
        {"normalized_row": {"symbol": "2330.TPEX"}, "date": "2026-11-09"},
        {"normalized_row": {"symbol": "2330.TPEX"}, "as_of_date": "2026-11-09"},
        {"normalized_row": {}, "symbol": "2330.TWSE", "event_time": "2026-11-11T06:30:00Z"},
    ):
        g_line = _line(json.dumps(_quote("2330", volume=vol, market="TW")), **bad_meta)
        g_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / f"guard_{len(bad_meta)}_{bad_meta.get('date', bad_meta.get('as_of_date', 'evt'))}", [g_line], components=_twse_components("2330")),
            reader="run_files",
        )
        rows = g_off.rows_for("2330", DAY)
        assert len(rows) == 1 and rows[0].market is None

    foreign_line = _line(
        json.dumps(_quote("6488.TWSE", market="TW")),
        normalized_row={"symbol": "2330.TPEX"},
        event_time="2026-11-11T06:30:00Z",
    )
    foreign_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "foreign", [foreign_line]), reader="run_files")
    rows_2330 = foreign_off.rows_for("2330", DAY)
    assert rows_2330 and all(r.identity_conflict and r.market is None and r.market_claims == () for r in rows_2330)
    rows_6488 = foreign_off.rows_for("6488", DAY)
    assert rows_6488 and all("TPEX" not in r.market_claims for r in rows_6488)


@pytest.mark.parametrize("date_key", ["date", "trade_date", "as_of_date"])
@pytest.mark.parametrize(
    "avail_case,body_avail,norm_fields,expected_09,expected_12",
    [
        ("valid_0630", None, {"available_time": f"{DAY}T06:30:00Z"}, ("pass", f"{DAY}T06:30:00Z", 271), None),
        ("late_1100", None, {"available_time": f"{DAY}T11:00:00Z"}, ("pending_official", f"{DAY}T11:00:00Z", 0), ("pass", f"{DAY}T11:00:00Z", 271)),
        ("future_2099", None, {"available_time": "2099-11-10T11:00:00Z"}, ("pending_official", "2099-11-10T11:00:00Z", 0), None),
        ("absent_both", None, {}, ("pending_official", None, 0), None),
        ("malformed_body", "not-a-ts", {"available_time": f"{DAY}T06:30:00Z"}, ("pending_official", None, 0), None),
        ("malformed_norm", f"{DAY}T06:30:00Z", {"available_time": "not-a-ts"}, ("pending_official", None, 0), None),
        ("tpex_0630", None, {"symbol": "2330.TPEX", "available_time": f"{DAY}T06:30:00Z"}, ("official_row_conflict", None, 0), None),
    ],
)
def test_partial_norm_same_row_availability_date_keys_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    date_key: str,
    avail_case: str,
    body_avail: str | None,
    norm_fields: dict[str, object],
    expected_09: tuple[str, str | None, int],
    expected_12: tuple[str, str | None, int] | None,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    line_a = _line(_quote("2330.TWSE", market="TW"))
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [line_a]), reader="run_files")
    exp_outcome, exp_avail, exp_bars = expected_09

    for evt_tag, extra_meta in (("no_evt", {}), ("outer_evt", {"event_time": "2026-11-11T06:30:00Z"})):
        b = _quote("2330.TW", market="TW")
        if body_avail is None:
            del b["available_time"]
        else:
            b["available_time"] = body_avail
        if date_key != "date":
            b[date_key] = b.pop("date")
        line_b = _line(json.dumps(b), normalized_row=dict(norm_fields), **extra_meta)

        for order, lines in (("twse_first", [line_a, line_b]), ("alias_first", [line_b, line_a])):
            sub = tmp_path / f"{evt_tag}_{order}"
            expected_hashes = {hashlib.sha256(ln.encode("utf-8")).hexdigest() for ln in lines}

            if avail_case in ("valid_0630", "late_1100", "future_2099", "tpex_0630"):
                bars_root = sub / "bars"
                dbs = DailyBarsStore(bars_root)
                recs = [
                    SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln)))
                    for i, ln in enumerate(lines)
                ]
                assert dbs.write_records(recs, ingest_run_id="run")["rows"] == 2
                db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
                db_st = _store(sub / "db_st")
                db_st.put_symbol_day("2330", DAY, _bars())
                db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
                assert db_res.outcome == exp_outcome
                if exp_avail is not None:
                    assert db_res.official_available_at == exp_avail
                assert len(read_reconciled_rows(db_st, "2330", DAY)) == exp_bars

            monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
            rf_root = _write_run_files(sub / "rf", lines)
            if evt_tag == "no_evt" and avail_case != "late_1100":
                rep_min = sub / "rep_min"
                _store(rep_min).put_symbol_day("2330", DAY, _bars())
                before = _snapshot(sub)
                rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
                assert _snapshot(sub) == before
                assert rep["summary"]["outcome_counts"] == {exp_outcome: 1}

            rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
            rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
            for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
                st = _store(sub / f"st_{label}")
                st.put_symbol_day("2330", DAY, _bars())
                res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
                assert res.outcome == exp_outcome
                assert res.official_available_at == exp_avail
                assert len(read_reconciled_rows(st, "2330", DAY)) == exp_bars
                if exp_outcome == "pass":
                    assert {r["line_sha256"] for r in res.source_refs["official_rows"]} == expected_hashes

                q_st = _store(sub / f"q_{label}")
                q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
                assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
                rm = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
                assert rm.outcome == exp_outcome
                assert rm.official_available_at == exp_avail
                assert len(read_reconciled_rows(q_st, "2330", DAY)) == exp_bars

                pass_st = _store(sub / f"pass_{label}")
                pass_st.put_symbol_day("2330", DAY, _bars())
                assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
                pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
                assert pass_rerun.outcome == exp_outcome
                assert len(read_reconciled_rows(pass_st, "2330", DAY)) == exp_bars

                rp_st = _store(sub / f"rp_{label}")
                rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
                assert reconcile_symbol_day(rp_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
                assert readmit_after_refetch(
                    rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_0900 + timedelta(minutes=45)
                ).outcome == "pass"
                rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
                assert rp_rerun.outcome == exp_outcome
                assert len(read_reconciled_rows(rp_st, "2330", DAY)) == exp_bars

                if expected_12 is not None:
                    exp12_outcome, exp12_avail, exp12_bars = expected_12
                    for runner in (
                        lambda: reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_1200),
                        lambda: readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1200),
                        lambda: reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200),
                        lambda: reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1200),
                    ):
                        r12 = runner()
                        assert r12.outcome == exp12_outcome
                        assert r12.official_available_at == exp12_avail
                        assert {r["line_sha256"] for r in r12.source_refs["official_rows"]} == expected_hashes
                    assert len(read_reconciled_rows(st, "2330", DAY)) == exp12_bars
                    assert len(read_reconciled_rows(q_st, "2330", DAY)) == exp12_bars
                    assert len(read_reconciled_rows(pass_st, "2330", DAY)) == exp12_bars
                    assert len(read_reconciled_rows(rp_st, "2330", DAY)) == exp12_bars


@pytest.mark.parametrize("order", ["twse_first", "alias_first"])
@pytest.mark.parametrize(
    "case_name,norm_fields,expected_outcome,expected_reason,expected_markets,expected_avail",
    [
        (
            "tpex",
            {"event_time": "2026-11-11T06:30:00Z", "symbol": "2330.TPEX"},
            "official_row_conflict",
            "conflicting_official_markets",
            ["TPEX", "TWSE"],
            None,
        ),
        (
            "close_105",
            {"event_time": "2026-11-11T06:30:00Z", "close": 105},
            "official_row_conflict",
            "conflicting_official_rows",
            None,
            None,
        ),
        (
            "vol_26m",
            {"event_time": "2026-11-11T06:30:00Z", "volume": 26_000_000},
            "official_row_conflict",
            "conflicting_official_rows",
            None,
            None,
        ),
        (
            "avail_2099",
            {"event_time": "2026-11-11T06:30:00Z", "available_time": "2099-11-10T11:00:00Z"},
            "pending_official",
            "official_row_not_yet_available",
            None,
            "2099-11-10T11:00:00Z",
        ),
        (
            "same_market_twse",
            {"event_time": "2026-11-11T06:30:00Z", "symbol": "2330.TWSE"},
            "pass",
            "",
            None,
            f"{DAY}T06:30:00Z",
        ),
    ],
)
def test_partial_norm_inner_event_time_parity_both_readers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    case_name: str,
    norm_fields: dict[str, object],
    expected_outcome: str,
    expected_reason: str,
    expected_markets: list[str] | None,
    expected_avail: str | None,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    line_a = _line(_quote("2330.TWSE", market="TW"))
    line_b = _line(
        json.dumps(_quote("2330.TW", market="TW")),
        normalized_row=dict(norm_fields),
    )
    lines = [line_a, line_b] if order == "twse_first" else [line_b, line_a]
    expected_hashes = {hashlib.sha256(ln.encode("utf-8")).hexdigest() for ln in lines}
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [line_a]), reader="run_files")

    # 1. effective_metadata -> DailyBarsStore.write_records -> daily_bars parity.
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    recs = [
        SimpleNamespace(source_id=f"s-{idx}", metadata=effective_metadata(json.loads(ln)))
        for idx, ln in enumerate(lines)
    ]
    write_res = dbs.write_records(recs, ingest_run_id="run")
    assert write_res["rejected"] == {}
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_st")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
    assert db_res.outcome == expected_outcome
    assert db_res.reason == expected_reason
    if expected_markets is not None:
        assert db_res.official["markets"] == expected_markets
    if expected_avail is not None:
        assert db_res.official_available_at == expected_avail
    assert len(read_reconciled_rows(db_st, "2330", DAY)) == (271 if expected_outcome == "pass" else 0)

    # 2. run_files across build_report, full/scoped, initial, readmit, and prior pass/readmitted reruns.
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "rf", lines)
    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {expected_outcome: 1}
    if expected_outcome == "official_row_conflict":
        assert rep["non_pass"][0]["reason"] == expected_reason

    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    for label, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        st = _store(tmp_path / f"st_{label}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == expected_outcome
        assert res.reason == expected_reason
        if expected_markets is not None:
            assert res.official["markets"] == expected_markets
        if expected_avail is not None:
            assert res.official_available_at == expected_avail
        assert len(read_reconciled_rows(st, "2330", DAY)) == (271 if expected_outcome == "pass" else 0)
        if expected_outcome == "pass":
            assert {r["line_sha256"] for r in res.source_refs["official_rows"]} == expected_hashes
        elif expected_outcome == "official_row_conflict":
            assert {r["line_sha256"] for r in res.source_refs["official"]} == expected_hashes

        q_st = _store(tmp_path / f"q_{label}")
        q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
        rm = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == expected_outcome
        assert rm.reason == expected_reason
        assert len(read_reconciled_rows(q_st, "2330", DAY)) == (271 if expected_outcome == "pass" else 0)

        pass_st = _store(tmp_path / f"pass_{label}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert pass_rerun.outcome == expected_outcome
        assert pass_rerun.unchanged is False
        assert len(read_reconciled_rows(pass_st, "2330", DAY)) == (271 if expected_outcome == "pass" else 0)

        rp_st = _store(tmp_path / f"rp_{label}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert reconcile_symbol_day(rp_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
        assert readmit_after_refetch(
            rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_0900 + timedelta(minutes=45)
        ).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == expected_outcome
        assert rp_rerun.unchanged is False
        assert len(read_reconciled_rows(rp_st, "2330", DAY)) == (271 if expected_outcome == "pass" else 0)


def test_partial_norm_inner_event_time_date_keys_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    line_a = _line(_quote("2330.TWSE", market="TW"))
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    # 1. Rotating body date keys (date / trade_date / as_of_date) and dict/json_str under norm.event_time.
    for date_key in ("date", "trade_date", "as_of_date"):
        for body_mode in ("json_str", "dict"):
            for norm_evt in ("2026-11-11T06:30:00Z", "2026-11-09T17:00:00Z"):
                b_tpex = _quote("2330.TW", market="TW")
                if date_key != "date":
                    b_tpex[date_key] = b_tpex.pop("date")
                raw_b: object = json.dumps(b_tpex) if body_mode == "json_str" else b_tpex
                line_b = _line(raw_b, normalized_row={"event_time": norm_evt, "symbol": "2330.TPEX"})
                tag = f"{date_key}_{body_mode}_{norm_evt[:10]}"
                dbs = DailyBarsStore(tmp_path / f"dk_bars_{tag}")
                dbs.write_records(
                    [
                        SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln)))
                        for i, ln in enumerate([line_a, line_b])
                    ],
                    ingest_run_id="run",
                )
                db_off = OfficialDaily.from_snapshot(
                    tmp_path / f"dk_bars_{tag}", reader="daily_bars", session_date=DAY, symbols=["2330"]
                )
                rf_off = OfficialDaily.from_snapshot(
                    _write_run_files(tmp_path / f"dk_rf_{tag}", [line_a, line_b]), reader="run_files"
                )
                for rdr, view in (("db", db_off), ("rf", rf_off)):
                    st = _store(tmp_path / f"dk_st_{tag}_{rdr}")
                    st.put_symbol_day("2330", DAY, _bars())
                    res = _run(st, view)
                    assert res.outcome == "official_row_conflict"
                    assert res.official["markets"] == ["TPEX", "TWSE"]
                    assert read_reconciled_rows(st, "2330", DAY) == []

    # 2. Same-day 11:00Z available_time under partial norm.event_time gates 09:00Z/10:00Z and passes at 12:00Z.
    line_1100 = _line(
        json.dumps(_quote("2330.TW", market="TW")),
        normalized_row={"event_time": "2026-11-11T06:30:00Z", "available_time": f"{DAY}T11:00:00Z"},
    )
    bars_1100 = tmp_path / "bars_1100"
    DailyBarsStore(bars_1100).write_records(
        [
            SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln)))
            for i, ln in enumerate([line_a, line_1100])
        ],
        ingest_run_id="run",
    )
    rf_1100 = _write_run_files(tmp_path / "rf_1100", [line_a, line_1100])
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean_1100", [line_a]), reader="run_files")
    for rdr, off_view in (
        ("daily_bars", OfficialDaily.from_snapshot(bars_1100, reader="daily_bars", session_date=DAY, symbols=["2330"])),
        ("run_files", OfficialDaily.from_snapshot(rf_1100, reader="run_files", session_date=DAY, symbols=["2330"])),
    ):
        st = _store(tmp_path / f"st_1100_{rdr}")
        st.put_symbol_day("2330", DAY, _bars())
        r09 = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert r09.outcome == "pending_official" and r09.official_available_at == f"{DAY}T11:00:00Z"
        assert read_reconciled_rows(st, "2330", DAY) == []
        r12 = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)
        assert r12.outcome == "pass" and r12.official_available_at == f"{DAY}T11:00:00Z"
        assert len(read_reconciled_rows(st, "2330", DAY)) == 271

        q_st = _store(tmp_path / f"q_1100_{rdr}")
        q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
        rm10 = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm10.outcome == "pending_official" and read_reconciled_rows(q_st, "2330", DAY) == []
        rm12 = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1200)
        assert rm12.outcome == "pass" and len(read_reconciled_rows(q_st, "2330", DAY)) == 271

    # 3. Cross-day / standalone / cross-stock guards remain intact.
    b_dateless = _quote("2330.TW", market="TW")
    del b_dateless["date"]
    dateless_line = _line(
        json.dumps(b_dateless),
        normalized_row={"event_time": "2026-11-11T06:30:00Z", "symbol": "2330.TPEX"},
    )
    dateless_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "dateless", [dateless_line]), reader="run_files")
    assert dateless_off.rows_for("2330", DAY) == []
    assert len(dateless_off.rows_for("2330", "2026-11-11")) == 1

    vol = REGULAR + sum(CATS.values())
    standalone_norm = {
        k: v for k, v in _quote("2330.TWSE", volume=vol).items() if k != "date"
    }
    standalone_norm.update({"market": "TW", "event_time": "2026-11-11T06:30:00Z"})
    for idx, bad_norm in enumerate(
        [
            {"trade_date": "2026-11-09", "symbol": "2330.TWSE"},
            {"date": "2026-11-09", "symbol": "2330.TWSE"},
            {"as_of_date": "2026-11-09", "symbol": "2330.TWSE"},
            {"session_date": "2026-11-09", "symbol": "2330.TWSE"},
            standalone_norm,
        ]
    ):
        g_line = _line(json.dumps(_quote("2330", volume=vol, market="TW")), normalized_row=bad_norm)
        g_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / f"guard_{idx}", [g_line], components=_twse_components("2330")),
            reader="run_files",
        )
        rows = g_off.rows_for("2330", DAY)
        assert len(rows) == 1 and rows[0].market is None and rows[0].market_claims == ()

    foreign_line = _line(
        json.dumps(_quote("6488.TWSE", market="TW")),
        normalized_row={"event_time": "2026-11-11T06:30:00Z", "symbol": "2330.TPEX"},
    )
    foreign_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "foreign", [foreign_line]), reader="run_files")
    rows_2330 = foreign_off.rows_for("2330", DAY)
    assert rows_2330 and all(r.identity_conflict and r.market is None and r.market_claims == () for r in rows_2330)
    rows_6488 = foreign_off.rows_for("6488", DAY)
    assert rows_6488 and all("TPEX" not in r.market_claims for r in rows_6488)


@pytest.mark.parametrize("date_key", ["date", "trade_date", "as_of_date", "event_time"])
@pytest.mark.parametrize("order", ["twse_first", "alias_first"])
@pytest.mark.parametrize("body_mode", ["dict", "json_str"])
def test_volume_lots_vs_volume_shares_conflict_unified_across_date_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    date_key: str,
    order: str,
    body_mode: str,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    q_twse = _quote("2330.TWSE", market="TW")
    b = _quote("2330.TW", market="TW", volume=None, volume_lots=50000, volume_shares=27_100_000)
    if date_key != "date":
        b.pop("date")
        b[date_key] = f"{DAY}T06:30:00Z" if date_key == "event_time" else DAY
    line_a = _line(json.dumps(q_twse) if body_mode == "json_str" else q_twse)
    line_b = _line(json.dumps(b) if body_mode == "json_str" else b)
    lines = [line_a, line_b] if order == "twse_first" else [line_b, line_a]

    _assert_conflict_all_paths(
        tmp_path / "pair",
        monkeypatch,
        lines,
        expected_reason="conflicting_official_rows",
    )

    if order == "twse_first" and body_mode == "json_str":
        # Solo conflicting line_b also quarantines across all date keys.
        solo_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "solo", [line_b]), reader="run_files")
        solo_st = _store(tmp_path / "solo_st")
        solo_st.put_symbol_day("2330", DAY, _bars())
        solo_res = _run(solo_st, solo_off)
        assert solo_res.outcome == "official_row_conflict"
        assert solo_res.reason == "conflicting_official_rows"
        assert read_reconciled_rows(solo_st, "2330", DAY) == []

        # Zero-boundary pairs (lots=0 vs shares=27.1M, lots=27100 vs shares=0) also quarantine.
        for z_tag, z_lots, z_shares in (("zero_lots", 0, 27_100_000), ("zero_shares", 27100, 0)):
            zb = _quote("2330.TW", market="TW", volume=None, volume_lots=z_lots, volume_shares=z_shares)
            if date_key != "date":
                zb.pop("date")
                zb[date_key] = f"{DAY}T06:30:00Z" if date_key == "event_time" else DAY
            z_off = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"z_{z_tag}", [line_a, _line(json.dumps(zb))]),
                reader="run_files",
            )
            z_st = _store(tmp_path / f"z_st_{z_tag}")
            z_st.put_symbol_day("2330", DAY, _bars())
            z_res = _run(z_st, z_off)
            assert z_res.outcome == "official_row_conflict"
            assert z_res.reason == "conflicting_official_rows"
            assert read_reconciled_rows(z_st, "2330", DAY) == []

    if order == "twse_first" and body_mode == "dict" and date_key == "trade_date":
        # normalized_row-only, meta-only, and body+partial normalized_row merged shapes also quarantine.
        b_shape = _quote("2330.TW", market="TW", volume=None, volume_lots=50000, volume_shares=27_100_000)
        b_shape["trade_date"] = b_shape.pop("date")
        b_dateless_lots = _quote("2330.TW", market="TW", volume=None, volume_lots=50000)
        del b_dateless_lots["date"]
        for s_tag, s_line in (
            ("norm_only", _line(None, normalized_row=dict(b_shape))),
            ("meta_only", _line(None, **b_shape)),
            ("merged_partial", _line(json.dumps(b_dateless_lots), normalized_row={"trade_date": DAY, "volume_shares": 27_100_000})),
        ):
            s_off = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"shape_{s_tag}", [line_a, s_line]),
                reader="run_files",
            )
            s_st = _store(tmp_path / f"shape_st_{s_tag}")
            s_st.put_symbol_day("2330", DAY, _bars())
            s_res = _run(s_st, s_off)
            assert s_res.outcome == "official_row_conflict"
            assert s_res.reason == "conflicting_official_rows"
            assert read_reconciled_rows(s_st, "2330", DAY) == []

    if body_mode == "dict" and date_key != "event_time":
        # Positive controls: agreeing volume_shares=27_100_000 and lots-only pass across all date keys and orders.
        t_1000 = NOW + timedelta(hours=1)
        fresh = _bars(fetched=f"{DAY}T09:30:00Z")
        for ctrl_tag, ctrl_kw in (
            ("agreeing", {"volume": None, "volume_lots": 27100, "volume_shares": 27_100_000}),
            ("lots_only", {"volume": None, "volume_lots": 27100}),
        ):
            q_ok = _quote("2330.TW", market="TW", **ctrl_kw)
            if date_key != "date":
                q_ok[date_key] = q_ok.pop("date")
            line_ok = _line(json.dumps(q_ok))
            ctrl_lines = [line_a, line_ok] if order == "twse_first" else [line_ok, line_a]
            rf_root = _write_run_files(tmp_path / f"ctrl_{ctrl_tag}", ctrl_lines)
            rep_min = tmp_path / f"ctrl_rep_{ctrl_tag}"
            _store(rep_min).put_symbol_day("2330", DAY, _bars())
            before = _snapshot(tmp_path)
            rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
            assert _snapshot(tmp_path) == before
            assert rep["summary"]["outcome_counts"] == {"pass": 1}

            off_ok = OfficialDaily.from_snapshot(rf_root, reader="run_files")
            st_ok = _store(tmp_path / f"ctrl_st_{ctrl_tag}")
            st_ok.put_symbol_day("2330", DAY, _bars())
            res_ok = _run(st_ok, off_ok)
            assert res_ok.outcome == "pass"
            assert len(read_reconciled_rows(st_ok, "2330", DAY)) == 271
            assert reconcile_symbol_day(st_ok, off_ok, "2330", DAY, CFG, clock=lambda: t_1000).unchanged is True

            q_ok_st = _store(tmp_path / f"ctrl_q_{ctrl_tag}")
            q_ok_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(q_ok_st, off_ok).outcome == "fail"
            rm_ok = readmit_after_refetch(q_ok_st, off_ok, "2330", DAY, fresh, CFG, clock=lambda: t_1000)
            assert rm_ok.outcome == "pass"
            assert len(read_reconciled_rows(q_ok_st, "2330", DAY)) == 271


@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
@pytest.mark.parametrize(
    "shape_name,body_mode,sym_key,norm_payload,date_key",
    [
        ("json_symbol", "json_str", "symbol", None, "date"),
        ("dict_symbol", "dict", "symbol", None, "date"),
        ("canon_partial_open", "json_str", "symbol_canonical", {"open": 100}, "date"),
        (
            "canon_partial_open_inner_evt",
            "json_str",
            "symbol_canonical",
            {"open": 100, "event_time": "2026-11-11T06:30:00Z"},
            "date",
        ),
        ("json_symbol_trade_date", "json_str", "symbol", None, "trade_date"),
        ("json_symbol_as_of_date", "json_str", "symbol", None, "as_of_date"),
    ],
)
def test_outer_only_symbol_under_outer_event_time_conflict_and_pending_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    shape_name: str,
    body_mode: str,
    sym_key: str,
    norm_payload: dict[str, object] | None,
    date_key: str,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    line_a = _line(_quote("2330.TWSE", market="TW"))
    b = _quote("2330.TPEX", market="TW")
    outer_sym = b.pop("symbol")
    if date_key != "date":
        b[date_key] = b.pop("date")
    extra_meta: dict[str, object] = {sym_key: outer_sym, "event_time": "2026-11-11T06:30:00Z"}
    if norm_payload is not None:
        extra_meta["normalized_row"] = dict(norm_payload)
    line_b = _line(json.dumps(b) if body_mode == "json_str" else b, **extra_meta)
    lines = [line_a, line_b] if order == "twse_first" else [line_b, line_a]
    expected_hashes = {hashlib.sha256(ln.encode("utf-8")).hexdigest() for ln in lines}

    # 1. effective_metadata -> DailyBarsStore.write_records -> daily_bars parity.
    bars_root = tmp_path / "daily_bars"
    dbs = DailyBarsStore(bars_root)
    recs = [
        SimpleNamespace(source_id=f"s-{idx}", metadata=effective_metadata(json.loads(ln)))
        for idx, ln in enumerate(lines)
    ]
    write_res = dbs.write_records(recs, ingest_run_id="run")
    assert write_res["rejected"] == {}
    assert write_res["rows"] == 2
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_st")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_st, db_off)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_markets"
    assert db_res.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    # 2. run_files across report, full/scoped, initial, readmit, and prior pass/readmitted reruns.
    _assert_conflict_all_paths(
        tmp_path / "rf_conflict",
        monkeypatch,
        lines,
        expected_reason="conflicting_official_markets",
        expected_markets=["TPEX", "TWSE"],
        clean_line=line_a,
    )

    # 3. Outer coarse 2330.TW + future/late available_time under outer event_time holds pending_official.
    if date_key == "date":
        t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
        t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
        t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
        fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
        clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [line_a]), reader="run_files")

        for p_tag, body_avail, meta_avail in (
            ("body_2099", "2099-11-10T06:30:00Z", None),
            ("body_1100", f"{DAY}T11:00:00Z", None),
            ("meta_2099", None, "2099-11-10T06:30:00Z"),
        ):
            b_p = _quote("2330.TW", market="TW")
            if body_avail is None:
                b_p.pop("available_time", None)
            else:
                b_p["available_time"] = body_avail
            b_p.pop("symbol")
            p_meta: dict[str, object] = {sym_key: "2330.TW", "event_time": "2026-11-11T06:30:00Z"}
            if norm_payload is not None:
                p_meta["normalized_row"] = dict(norm_payload)
            if meta_avail is not None:
                p_meta["available_time"] = meta_avail
            line_p = _line(json.dumps(b_p) if body_mode == "json_str" else b_p, **p_meta)
            expected_avail = meta_avail or body_avail
            assert expected_avail is not None

            for mode_tag, p_lines in (("pair", [line_a, line_p] if order == "twse_first" else [line_p, line_a]), ("solo", [line_p])):
                if mode_tag == "solo" and order != "twse_first":
                    continue
                p_hashes = {hashlib.sha256(ln.encode("utf-8")).hexdigest() for ln in p_lines}
                p_bars = tmp_path / f"p_bars_{p_tag}_{mode_tag}"
                p_dbs = DailyBarsStore(p_bars)
                p_recs = [
                    SimpleNamespace(source_id=f"ps-{idx}", metadata=effective_metadata(json.loads(ln)))
                    for idx, ln in enumerate(p_lines)
                ]
                assert p_dbs.write_records(p_recs, ingest_run_id="run")["rejected"] == {}
                p_db_off = OfficialDaily.from_snapshot(p_bars, reader="daily_bars", session_date=DAY, symbols=["2330"])
                p_db_st = _store(tmp_path / f"p_db_st_{p_tag}_{mode_tag}")
                p_db_st.put_symbol_day("2330", DAY, _bars())
                p_db_res = reconcile_symbol_day(p_db_st, p_db_off, "2330", DAY, CFG, clock=lambda: t_0900)
                assert p_db_res.outcome == "pending_official"
                assert p_db_res.official_available_at == expected_avail
                assert read_reconciled_rows(p_db_st, "2330", DAY) == []

                monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
                p_rf = _write_run_files(tmp_path / f"p_rf_{p_tag}_{mode_tag}", p_lines)
                rep_min = tmp_path / f"p_rep_{p_tag}_{mode_tag}"
                _store(rep_min).put_symbol_day("2330", DAY, _bars())
                before = _snapshot(tmp_path)
                p_rep = report.build_report(rep_min, p_rf, None, 10, ["2330"])
                assert _snapshot(tmp_path) == before
                expected_rep = {"pending_official": 1} if expected_avail.startswith("2099-") else {"pass": 1}
                assert p_rep["summary"]["outcome_counts"] == expected_rep

                p_full = OfficialDaily.from_snapshot(p_rf, reader="run_files")
                p_scoped = OfficialDaily.from_snapshot(p_rf, reader="run_files", session_date=DAY, symbols=["2330"])
                for lbl, p_off in (("full", p_full), ("scoped", p_scoped)):
                    st = _store(tmp_path / f"p_st_{p_tag}_{mode_tag}_{lbl}")
                    st.put_symbol_day("2330", DAY, _bars())
                    res = reconcile_symbol_day(st, p_off, "2330", DAY, CFG, clock=lambda: t_0900)
                    assert res.outcome == "pending_official"
                    assert res.official_available_at == expected_avail
                    assert read_reconciled_rows(st, "2330", DAY) == []

                    q_st = _store(tmp_path / f"p_q_{p_tag}_{mode_tag}_{lbl}")
                    q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
                    assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
                    rm = readmit_after_refetch(q_st, p_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
                    assert rm.outcome == "pending_official"
                    assert rm.official_available_at == expected_avail
                    assert read_reconciled_rows(q_st, "2330", DAY) == []

                    pass_st = _store(tmp_path / f"p_pass_{p_tag}_{mode_tag}_{lbl}")
                    pass_st.put_symbol_day("2330", DAY, _bars())
                    assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
                    pass_rerun = reconcile_symbol_day(pass_st, p_off, "2330", DAY, CFG, clock=lambda: t_1000)
                    assert pass_rerun.outcome == "pending_official"
                    assert pass_rerun.unchanged is False
                    assert pass_rerun.official_available_at == expected_avail
                    assert read_reconciled_rows(pass_st, "2330", DAY) == []

                    rp_st = _store(tmp_path / f"p_rp_{p_tag}_{mode_tag}_{lbl}")
                    rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
                    assert _run(rp_st, clean_off).outcome == "fail"
                    assert readmit_after_refetch(
                        rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
                    ).outcome == "pass"
                    rp_rerun = reconcile_symbol_day(rp_st, p_off, "2330", DAY, CFG, clock=lambda: t_1000)
                    assert rp_rerun.outcome == "pending_official"
                    assert rp_rerun.unchanged is False
                    assert rp_rerun.official_available_at == expected_avail
                    assert read_reconciled_rows(rp_st, "2330", DAY) == []

                    if p_tag == "body_1100":
                        late_res = reconcile_symbol_day(st, p_off, "2330", DAY, CFG, clock=lambda: t_1200)
                        assert late_res.outcome == "pass"
                        assert late_res.official_available_at == f"{DAY}T11:00:00Z"
                        assert len(read_reconciled_rows(st, "2330", DAY)) == 271
                        if len(p_hashes) > 1:
                            assert {r["line_sha256"] for r in late_res.source_refs["official_rows"]} == p_hashes
                        else:
                            assert {late_res.source_refs["official"]["line_sha256"]} == p_hashes


def test_outer_only_symbol_under_outer_event_time_positive_and_no_borrow_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    vol = REGULAR + sum(CATS.values())

    # 1. Positive controls: symbolless body + outer symbol/symbol_canonical + outer event_time=2026-11-11 + components pass.
    for ctrl_tag, extra_meta in (
        ("outer_sym", {"symbol": "2330.TWSE", "event_time": "2026-11-11T06:30:00Z"}),
        ("outer_canon_partial_norm", {"symbol_canonical": "2330.TWSE", "normalized_row": {"open": 100}, "event_time": "2026-11-11T06:30:00Z"}),
    ):
        b_ok = _quote("2330.TWSE", market="TW", volume=vol)
        b_ok.pop("symbol")
        line_ok = _line(json.dumps(b_ok), **extra_meta)

        bars_root = tmp_path / f"pos_bars_{ctrl_tag}"
        DailyBarsStore(bars_root).write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(line_ok)))],
            ingest_run_id="run",
        )
        (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
        (bars_root / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
            "".join(json.dumps(c) + "\n" for c in _twse_components("2330")), encoding="utf-8"
        )
        rf_root = _write_run_files(tmp_path / f"pos_rf_{ctrl_tag}", [line_ok], components=_twse_components("2330"))

        for rdr, root_dir in (("daily_bars", bars_root), ("run_files", rf_root)):
            off = OfficialDaily.from_snapshot(root_dir, reader=rdr, session_date=DAY, symbols=["2330"])
            rows = off.rows_for("2330", DAY)
            assert len(rows) == 1
            assert rows[0].market == "TWSE"
            st = _store(tmp_path / f"pos_st_{ctrl_tag}_{rdr}")
            st.put_symbol_day("2330", DAY, _bars())
            res = _run(st, off)
            assert res.outcome == "pass"
            assert res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
            assert len(read_reconciled_rows(st, "2330", DAY)) == 271

    # 2. Negative controls: explicit outer other day/malformed date never supplies symbol onto DAY.
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    for dk, dv in (
        ("date", "2026-11-09"),
        ("trade_date", "2026-11-09"),
        ("as_of_date", "2026-11-09"),
        ("session_date", "2026-11-09"),
        ("date", "not-a-date"),
    ):
        b_neg = _quote("2330.TPEX", market="TW")
        b_neg.pop("symbol")
        neg_line = _line(json.dumps(b_neg), symbol="2330.TPEX", **{dk: dv})
        neg_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"neg_outer_{dk}_{dv}", [neg_line]), reader="run_files")
        assert neg_off.rows_for("2330", DAY) == []

    # 3. Body explicit other day 2026-11-09 + outer event_time=DAY + outer symbol stays on 2026-11-09.
    b_prev = _quote("2330.TWSE", day="2026-11-09", market="TW")
    b_prev.pop("symbol")
    prev_line = _line(json.dumps(b_prev), symbol="2330.TWSE", event_time=f"{DAY}T06:30:00Z")
    prev_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "neg_prev_body", [prev_line]), reader="run_files")
    assert prev_off.rows_for("2330", DAY) == []
    assert len(prev_off.rows_for("2330", "2026-11-09")) == 1

    # 4. Foreign outer symbol stays on 6488; foreign body symbol + outer 2330.TPEX never lends onto 2330.
    b_for_outer = _quote("6488.TWSE", market="TW")
    b_for_outer.pop("symbol")
    for_outer_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "neg_for_outer", [_line(json.dumps(b_for_outer), symbol="6488.TWSE", event_time="2026-11-11T06:30:00Z")]),
        reader="run_files",
    )
    assert for_outer_off.rows_for("2330", DAY) == []
    assert len(for_outer_off.rows_for("6488", DAY)) == 1

    for_body_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "neg_for_body", [_line(json.dumps(_quote("6488.TWSE", market="TW")), symbol="2330.TPEX", event_time="2026-11-11T06:30:00Z")]),
        reader="run_files",
    )
    assert for_body_off.rows_for("2330", DAY) == []

    # 5. Bare body symbol="2330" + outer symbol="2330.TWSE" + outer event_time=2026-11-11 still yields market=None.
    bare_line = _line(json.dumps(_quote("2330", market="TW", volume=vol)), symbol="2330.TWSE", event_time="2026-11-11T06:30:00Z")
    bare_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "neg_bare_body", [bare_line], components=_twse_components("2330")),
        reader="run_files",
    )
    bare_rows = bare_off.rows_for("2330", DAY)
    assert len(bare_rows) == 1 and bare_rows[0].market is None

    # 6. Symbolless body + complete normalized_row carrying bare symbol="2330" (no date) + outer symbol="2330.TWSE",
    # event_time=2026-11-11 still yields market=None (does not borrow TWSE from outer meta).
    b_no_sym = _quote("2330", market="TW", volume=vol)
    b_no_sym.pop("symbol")
    norm_bare = {k: v for k, v in _quote("2330", market="TW", volume=vol).items() if k != "date"}
    norm_bare_line = _line(
        json.dumps(b_no_sym),
        normalized_row=norm_bare,
        symbol="2330.TWSE",
        event_time="2026-11-11T06:30:00Z",
    )
    norm_bare_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "neg_norm_bare", [norm_bare_line], components=_twse_components("2330")),
        reader="run_files",
    )
    norm_bare_rows = norm_bare_off.rows_for("2330", DAY)
    assert len(norm_bare_rows) == 1 and norm_bare_rows[0].market is None


@pytest.mark.parametrize("volume_mode", ["volume_shares", "volume", "volume_lots"])
@pytest.mark.parametrize("date_key", ["date", "trade_date", "as_of_date"])
@pytest.mark.parametrize("body_mode", ["dict", "json_str"])
def test_not_traded_contradictory_row_rejected_across_volume_and_date_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    volume_mode: str,
    date_key: str,
    body_mode: str,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    b = _quote("2330.TWSE", market="TW", trading_status="not_traded")
    if volume_mode == "volume_shares":
        b["volume_shares"] = b.pop("volume")
    elif volume_mode == "volume_lots":
        b["volume"] = None
        b["volume_lots"] = 27100
    if date_key != "date":
        b[date_key] = b.pop("date")

    test_lines: list[tuple[str, str]] = [
        ("body", _line(json.dumps(b) if body_mode == "json_str" else b)),
    ]
    if body_mode == "json_str" and volume_mode in ("volume_shares", "volume"):
        b_no_status = {k: v for k, v in b.items() if k != "trading_status"}
        test_lines.append(("partial_norm_nt", _line(json.dumps(b_no_status), normalized_row={"trading_status": "not_traded"})))
        test_lines.append(("outer_meta_nt", _line(json.dumps(b_no_status), trading_status="not_traded")))

    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE"))]), reader="run_files")
    expected_outcome = "no_official_row" if date_key == "date" else "pending_official"

    for shape_tag, nt_line in test_lines:
        # 1. DailyBarsStore.extract_rows / write_records rejects contradictory_status.
        dbs = DailyBarsStore(tmp_path / f"dbs_{shape_tag}")
        recs = [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(nt_line)))]
        extracted, rejected, _ = dbs.extract_rows(recs, ingest_run_id="run")
        assert extracted == []
        assert rejected == {"contradictory_status": 1}
        write_res = dbs.write_records(recs, ingest_run_id="run")
        assert write_res["rows"] == 0
        assert write_res["rejected"] == {"contradictory_status": 1}

        # 2. run_files produces 0 rows and never passes report, initial, readmit, or reruns.
        monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
        rf_root = _write_run_files(tmp_path / f"rf_{shape_tag}", [nt_line])
        rep_min = tmp_path / f"rep_min_{shape_tag}"
        _store(rep_min).put_symbol_day("2330", DAY, _bars())
        before = _snapshot(tmp_path)
        rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
        assert _snapshot(tmp_path) == before
        assert rep["summary"]["outcome_counts"] == {expected_outcome: 1}

        rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
        rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
        assert rf_full.line_counts is not None
        assert rf_full.line_counts["official_rows"] == 0
        for lbl, off_view in (("full", rf_full), ("scoped", rf_scoped)):
            assert off_view.rows_for("2330", DAY) == []

            st = _store(tmp_path / f"st_{shape_tag}_{lbl}")
            st.put_symbol_day("2330", DAY, _bars())
            res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
            assert res.outcome == expected_outcome
            assert read_reconciled_rows(st, "2330", DAY) == []

            q_st = _store(tmp_path / f"q_{shape_tag}_{lbl}")
            q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
            rm = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
            assert rm.outcome == expected_outcome
            assert read_reconciled_rows(q_st, "2330", DAY) == []

            pass_st = _store(tmp_path / f"pass_{shape_tag}_{lbl}")
            pass_st.put_symbol_day("2330", DAY, _bars())
            assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
            pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
            assert pass_rerun.outcome == expected_outcome
            assert pass_rerun.unchanged is False
            assert read_reconciled_rows(pass_st, "2330", DAY) == []

            rp_st = _store(tmp_path / f"rp_{shape_tag}_{lbl}")
            rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(rp_st, clean_off).outcome == "fail"
            assert readmit_after_refetch(
                rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
            ).outcome == "pass"
            rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
            assert rp_rerun.outcome == expected_outcome
            assert rp_rerun.unchanged is False
            assert read_reconciled_rows(rp_st, "2330", DAY) == []


@pytest.mark.parametrize("date_key", ["date", "trade_date", "as_of_date"])
@pytest.mark.parametrize("status_val", [None, "traded"])
@pytest.mark.parametrize("body_mode", ["dict", "json_str"])
def test_valid_volume_shares_positive_and_status_precedence_controls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    date_key: str,
    status_val: str | None,
    body_mode: str,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    b = _quote("2330.TWSE", market="TW")
    b["volume_shares"] = b.pop("volume")
    if status_val is not None:
        b["trading_status"] = status_val
    if date_key != "date":
        b[date_key] = b.pop("date")
    line_ok = _line(json.dumps(b) if body_mode == "json_str" else b)

    # 1. Both daily_bars and run_files pass with 271 readable bars.
    bars_root = tmp_path / "bars"
    DailyBarsStore(bars_root).write_records(
        [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(line_ok)))],
        ingest_run_id="run",
    )
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_st")
    db_st.put_symbol_day("2330", DAY, _bars())
    assert _run(db_st, db_off).outcome == "pass"
    assert len(read_reconciled_rows(db_st, "2330", DAY)) == 271

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "rf", [line_ok])
    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"pass": 1}

    rf_off = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    st = _store(tmp_path / "rf_st")
    st.put_symbol_day("2330", DAY, _bars())
    assert _run(st, rf_off).outcome == "pass"
    assert len(read_reconciled_rows(st, "2330", DAY)) == 271
    t_1000 = NOW + timedelta(hours=1)
    assert reconcile_symbol_day(st, rf_off, "2330", DAY, CFG, clock=lambda: t_1000).unchanged is True

    q_st = _store(tmp_path / "rf_q")
    q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(q_st, rf_off).outcome == "fail"
    rm = readmit_after_refetch(q_st, rf_off, "2330", DAY, _bars(fetched=f"{DAY}T09:30:00Z"), CFG, clock=lambda: t_1000)
    assert rm.outcome == "pass"
    assert len(read_reconciled_rows(q_st, "2330", DAY)) == 271

    # 2. Precedence & isolation controls (run once on date/json_str).
    if date_key == "date" and status_val == "traded" and body_mode == "json_str":
        # body.trading_status="traded" overrides outer meta.trading_status="not_traded" (matches DailyBarsStore._first).
        prec_line = _line(json.dumps(b), trading_status="not_traded")
        prec_dbs = DailyBarsStore(tmp_path / "prec_bars")
        assert prec_dbs.write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(prec_line)))],
            ingest_run_id="run",
        )["rows"] == 1
        prec_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "prec_rf", [prec_line]), reader="run_files")
        prec_st = _store(tmp_path / "prec_st")
        prec_st.put_symbol_day("2330", DAY, _bars())
        assert _run(prec_st, prec_off).outcome == "pass"
        assert len(read_reconciled_rows(prec_st, "2330", DAY)) == 271

        # Foreign or other-day normalized_row trading_status="not_traded" never disqualifies valid 2330 volume_shares on DAY.
        for ctrl_tag, norm_nt in (
            ("foreign_norm_nt", {"symbol": "6488", "trading_status": "not_traded"}),
            ("other_day_norm_nt", {"date": "2026-11-09", "trading_status": "not_traded"}),
        ):
            b_clean = _quote("2330.TWSE", market="TW")
            b_clean["volume_shares"] = b_clean.pop("volume")
            iso_line = _line(json.dumps(b_clean), normalized_row=norm_nt)
            iso_off = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"iso_{ctrl_tag}", [iso_line]),
                reader="run_files",
            )
            iso_st = _store(tmp_path / f"iso_st_{ctrl_tag}")
            iso_st.put_symbol_day("2330", DAY, _bars())
            assert _run(iso_st, iso_off).outcome == "pass"
            assert len(read_reconciled_rows(iso_st, "2330", DAY)) == 271


@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
@pytest.mark.parametrize("norm_date_key", ["trade_date", "as_of_date", "date"])
@pytest.mark.parametrize("body_mode", ["json_str", "dict"])
@pytest.mark.parametrize("body_evt", ["2026-11-11T06:30:00Z", "2026-11-09T17:00:00Z"])
def test_p1_1_dateless_symbolless_body_with_next_day_event_time_and_explicit_norm_date(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    norm_date_key: str,
    body_mode: str,
    body_evt: str,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    line_a = _line(_quote("2330.TWSE", market="TW"))
    b = _quote("2330.TPEX", market="TW")
    b.pop("symbol")
    b.pop("date")
    b["event_time"] = body_evt
    line_b = _line(
        json.dumps(b) if body_mode == "json_str" else b,
        normalized_row={"symbol": "2330.TPEX", norm_date_key: DAY},
    )
    lines = [line_a, line_b] if order == "twse_first" else [line_b, line_a]

    # 1. effective_metadata -> DailyBarsStore.write_records -> daily_bars parity.
    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    recs = [
        SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln)))
        for i, ln in enumerate(lines)
    ]
    w_res = dbs.write_records(recs, ingest_run_id="run")
    assert w_res["rejected"] == {}
    assert w_res["rows"] == 2
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_st")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_st, db_off)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_markets"
    assert db_res.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    # 2. run_files across report (zero missing_required_field), full/scoped, initial, readmit, and reruns.
    _assert_conflict_all_paths(
        tmp_path / "rf",
        monkeypatch,
        lines,
        expected_reason="conflicting_official_markets",
        expected_markets=["TPEX", "TWSE"],
        clean_line=line_a,
    )
    if order == "twse_first" and norm_date_key == "trade_date" and body_mode == "json_str":
        rep_min = tmp_path / "rep_min"
        _store(rep_min).put_symbol_day("2330", DAY, _bars())
        rf_root = _write_run_files(tmp_path / "rf_chk", lines)
        rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
        assert rep["official_read_diagnostics"]["lines"]["official_rows"] == 2
        assert rep["official_read_diagnostics"]["lines"]["missing_required_field"] == 0


def test_p1_1_dateless_body_event_time_norm_variants_pending_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    line_a = _line(_quote("2330.TWSE", market="TW"))
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    # 1. symbol_canonical, outer-meta symbol, and coarse body symbol="2330.TW" + next-day event_time.
    b_nosym = _quote("2330.TPEX", market="TW")
    b_nosym.pop("symbol")
    b_nosym.pop("date")
    b_nosym["event_time"] = "2026-11-11T06:30:00Z"
    b_coarse = _quote("2330.TW", market="TW")
    b_coarse.pop("date")
    b_coarse["event_time"] = "2026-11-11T06:30:00Z"
    variants = [
        ("norm_canon", _line(json.dumps(b_nosym), normalized_row={"symbol_canonical": "2330.TPEX", "trade_date": DAY})),
        ("outer_meta_sym", _line(json.dumps(b_nosym), symbol="2330.TPEX", normalized_row={"trade_date": DAY})),
        ("coarse_body_sym", _line(json.dumps(b_coarse), normalized_row={"symbol": "2330.TPEX", "trade_date": DAY})),
    ]
    for v_tag, v_line in variants:
        for ord_tag, pair in (("a_first", [line_a, v_line]), ("b_first", [v_line, line_a])):
            bars_root = tmp_path / f"vbars_{v_tag}_{ord_tag}"
            DailyBarsStore(bars_root).write_records(
                [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(pair)],
                ingest_run_id="run",
            )
            db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
            db_st = _store(tmp_path / f"vdst_{v_tag}_{ord_tag}")
            db_st.put_symbol_day("2330", DAY, _bars())
            assert _run(db_st, db_off).outcome == "official_row_conflict"
            _assert_conflict_all_paths(
                tmp_path / f"vrf_{v_tag}_{ord_tag}",
                monkeypatch,
                pair,
                expected_reason="conflicting_official_markets",
                expected_markets=["TPEX", "TWSE"],
                clean_line=line_a,
            )

    # 2. Future 2099 / late 11:00Z 2330.TW alias holds pending_official and invalidates prior pass/readmitted.
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [line_a]), reader="run_files")
    for p_tag, avail_ts in (("fut_2099", "2099-11-10T06:30:00Z"), ("late_1100", f"{DAY}T11:00:00Z")):
        b_p = _quote("2330.TW", market="TW")
        b_p.pop("symbol")
        b_p.pop("date")
        b_p["event_time"] = "2026-11-11T06:30:00Z"
        b_p["available_time"] = avail_ts
        p_line = _line(json.dumps(b_p), normalized_row={"symbol": "2330.TW", "trade_date": DAY})
        p_lines = [line_a, p_line]

        p_bars = tmp_path / f"pb_{p_tag}"
        DailyBarsStore(p_bars).write_records(
            [SimpleNamespace(source_id=f"ps-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(p_lines)],
            ingest_run_id="run",
        )
        p_db = OfficialDaily.from_snapshot(p_bars, reader="daily_bars", session_date=DAY, symbols=["2330"])
        p_db_st = _store(tmp_path / f"pdb_{p_tag}")
        p_db_st.put_symbol_day("2330", DAY, _bars())
        p_db_res = reconcile_symbol_day(p_db_st, p_db, "2330", DAY, CFG, clock=lambda: t_0900)
        assert p_db_res.outcome == "pending_official" and p_db_res.official_available_at == avail_ts
        assert read_reconciled_rows(p_db_st, "2330", DAY) == []

        monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
        p_rf = _write_run_files(tmp_path / f"prf_{p_tag}", p_lines)
        rep_min = tmp_path / f"prep_{p_tag}"
        _store(rep_min).put_symbol_day("2330", DAY, _bars())
        rep = report.build_report(rep_min, p_rf, None, 10, ["2330"])
        assert rep["summary"]["outcome_counts"] == ({"pending_official": 1} if p_tag == "fut_2099" else {"pass": 1})

        p_off = OfficialDaily.from_snapshot(p_rf, reader="run_files", session_date=DAY, symbols=["2330"])
        st = _store(tmp_path / f"pst_{p_tag}")
        st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(st, p_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pending_official"
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"ppass_{p_tag}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        rerun = reconcile_symbol_day(pass_st, p_off, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rerun.outcome == "pending_official" and rerun.unchanged is False
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"prp_{p_tag}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(
            rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
        ).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, p_off, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == "pending_official" and rp_rerun.unchanged is False
        assert read_reconciled_rows(rp_st, "2330", DAY) == []

        if p_tag == "late_1100":
            assert reconcile_symbol_day(st, p_off, "2330", DAY, CFG, clock=lambda: t_1200).outcome == "pass"
            assert len(read_reconciled_rows(st, "2330", DAY)) == 271

    # 3. Price/volume conflicts reject conflicting_official_rows; legal TWSE passes with components.
    for o_tag, ov in (("close_105", {"close": 105}), ("vol_26m", {"volume": 26_000_000})):
        b_o = _quote("2330.TW", market="TW", **ov)
        b_o.pop("symbol")
        b_o.pop("date")
        b_o["event_time"] = "2026-11-11T06:30:00Z"
        o_line = _line(json.dumps(b_o), normalized_row={"symbol": "2330.TWSE", "trade_date": DAY})
        _assert_conflict_all_paths(
            tmp_path / f"ohlcv_{o_tag}",
            monkeypatch,
            [line_a, o_line],
            expected_reason="conflicting_official_rows",
            clean_line=line_a,
        )

    vol = REGULAR + sum(CATS.values())
    b_pos = _quote("2330.TW", market="TW", volume=vol)
    b_pos.pop("symbol")
    b_pos.pop("date")
    b_pos["event_time"] = "2026-11-11T06:30:00Z"
    pos_line = _line(json.dumps(b_pos), normalized_row={"symbol": "2330.TWSE", "trade_date": DAY})
    pos_bars = tmp_path / "pos_bars"
    DailyBarsStore(pos_bars).write_records(
        [SimpleNamespace(source_id="pos", metadata=effective_metadata(json.loads(pos_line)))],
        ingest_run_id="run",
    )
    (pos_bars / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
    (pos_bars / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
        "".join(json.dumps(c) + "\n" for c in _twse_components("2330")), encoding="utf-8"
    )
    pos_rf = _write_run_files(tmp_path / "pos_rf", [pos_line], components=_twse_components("2330"))
    for rdr, rdir in (("daily_bars", pos_bars), ("run_files", pos_rf)):
        p_off = OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])
        p_st = _store(tmp_path / f"pos_st_{rdr}")
        p_st.put_symbol_day("2330", DAY, _bars())
        p_res = _run(p_st, p_off)
        assert p_res.outcome == "pass"
        assert p_res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
        assert len(read_reconciled_rows(p_st, "2330", DAY)) == 271

    # 4. True cross-day / cross-stock negative guards still refuse to borrow onto 2330 DAY.
    for g_tag, b_patch, norm_patch in (
        ("other_day_next", {"date": "2026-11-11"}, {"symbol": "2330.TWSE", "trade_date": DAY}),
        ("other_day_prev", {"date": "2026-11-09"}, {"symbol": "2330.TWSE", "trade_date": DAY}),
        ("foreign_body", {"symbol": "6488.TWSE", "event_time": "2026-11-11T06:30:00Z"}, {"symbol": "2330.TWSE", "trade_date": DAY}),
    ):
        b_g = _quote("2330.TW", market="TW", volume=vol)
        b_g.pop("symbol")
        b_g.pop("date")
        b_g.update(b_patch)
        g_line = _line(json.dumps(b_g), normalized_row=norm_patch)
        g_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / f"guard_{g_tag}", [g_line], components=_twse_components("2330")),
            reader="run_files",
        )
        g_rows = g_off.rows_for("2330", DAY)
        assert g_rows == [] or all(r.market is None for r in g_rows)


@pytest.mark.parametrize(
    "plain_sym,gz_sym",
    [("2330.TWSE", "2330.TPEX"), ("2330.TPEX", "2330.TWSE")],
)
def test_p1_2_mixed_jsonl_and_jsonl_gz_partition_conflict_and_provenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    plain_sym: str,
    gz_sym: str,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import _iter_lines, effective_metadata, partition_files
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    rf_root = tmp_path / "rf"
    part = rf_root / "normalized" / "tw_price_daily" / f"date={DAY}"
    part.mkdir(parents=True, exist_ok=True)
    plain_line = _line(_quote(plain_sym, market="TW"))
    gz_line = _line(_quote(gz_sym, market="TW"))
    (part / "a.jsonl").write_text(plain_line + "\n", encoding="utf-8")
    with gzip.open(part / "b.jsonl.gz", "wt", encoding="utf-8") as handle:
        handle.write(gz_line + "\n")

    # 1. Parity with daily_bars_completion.partition_files / _iter_lines -> DailyBarsStore.
    pfiles = partition_files(part)
    assert [p.name for p in pfiles] == ["a.jsonl", "b.jsonl.gz"]
    raw_recs = [row for p in pfiles for row in _iter_lines(p)]
    assert len(raw_recs) == 2
    bars_root = tmp_path / "bars"
    w_res = DailyBarsStore(bars_root).write_records(
        [SimpleNamespace(source_id=r.get("source_id", "s"), metadata=effective_metadata(r)) for r in raw_recs],
        ingest_run_id="run",
    )
    assert w_res["rejected"] == {}
    assert w_res["rows"] == 2
    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_st")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = _run(db_st, db_off)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    # 2. Exact provenance across build_report, full/scoped run_files, initial, readmit, and reruns.
    expected_refs = {
        (f"date={DAY}/a.jsonl", 1, hashlib.sha256(plain_line.encode("utf-8")).hexdigest(), "s"),
        (f"date={DAY}/b.jsonl.gz", 1, hashlib.sha256(gz_line.encode("utf-8")).hexdigest(), "s"),
    }
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    rep_np = rep["non_pass"][0]
    assert rep_np["reason"] == "conflicting_official_markets"
    assert rep_np["official"]["markets"] == ["TPEX", "TWSE"]
    assert {(r["path"], r["line"], r["line_sha256"], r["source_id"]) for r in rep_np["source_refs"]["official"]} == expected_refs

    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE"))]), reader="run_files")
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    for lbl, off_view in (
        ("full", OfficialDaily.from_snapshot(rf_root, reader="run_files")),
        ("scoped", OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])),
    ):
        st = _store(tmp_path / f"st_{lbl}")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == "official_row_conflict" and res.reason == "conflicting_official_markets"
        assert {(r["path"], r["line"], r["line_sha256"], r["source_id"]) for r in res.source_refs["official"]} == expected_refs
        assert read_reconciled_rows(st, "2330", DAY) == []

        rm = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == "official_row_conflict" and rm.reason == "conflicting_official_markets"
        assert {(r["path"], r["line"], r["line_sha256"], r["source_id"]) for r in rm.source_refs["official"]} == expected_refs
        assert read_reconciled_rows(st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"pass_{lbl}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert pass_rerun.outcome == "official_row_conflict" and pass_rerun.unchanged is False
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rp_{lbl}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(
            rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
        ).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == "official_row_conflict" and rp_rerun.unchanged is False
        assert read_reconciled_rows(rp_st, "2330", DAY) == []


def test_p1_2_jsonl_gz_pending_alias_same_market_dup_price_conflict_and_components(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    twse_line = _line(_quote("2330.TWSE", market="TW"))
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [twse_line]), reader="run_files")

    # 1. Appending future 2099 2330.TW alias in b.jsonl.gz holds pending_official and invalidates pass/readmitted.
    fut_root = tmp_path / "fut_gz"
    fut_part = fut_root / "normalized" / "tw_price_daily" / f"date={DAY}"
    fut_part.mkdir(parents=True)
    (fut_part / "a.jsonl").write_text(twse_line + "\n", encoding="utf-8")
    with gzip.open(fut_part / "b.jsonl.gz", "wt", encoding="utf-8") as fh:
        fh.write(_line(_quote("2330.TW", market="TW", available_time="2099-11-10T06:30:00Z")) + "\n")
    rep_min = tmp_path / "rep_fut"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    assert report.build_report(rep_min, fut_root, None, 10, ["2330"])["summary"]["outcome_counts"] == {"pending_official": 1}

    fut_off = OfficialDaily.from_snapshot(fut_root, reader="run_files", session_date=DAY, symbols=["2330"])
    pass_st = _store(tmp_path / "fut_pass")
    pass_st.put_symbol_day("2330", DAY, _bars())
    assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
    p_rerun = reconcile_symbol_day(pass_st, fut_off, "2330", DAY, CFG, clock=lambda: t_1000)
    assert p_rerun.outcome == "pending_official" and p_rerun.unchanged is False
    assert read_reconciled_rows(pass_st, "2330", DAY) == []

    rp_st = _store(tmp_path / "fut_rp")
    rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
    assert _run(rp_st, clean_off).outcome == "fail"
    assert readmit_after_refetch(
        rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
    ).outcome == "pass"
    rp_rerun = reconcile_symbol_day(rp_st, fut_off, "2330", DAY, CFG, clock=lambda: t_1000)
    assert rp_rerun.outcome == "pending_official" and rp_rerun.unchanged is False
    assert read_reconciled_rows(rp_st, "2330", DAY) == []

    # 2. Legal same-market duplicate across a.jsonl + b.jsonl.gz + gzip components passes (and non-official suffixes ignored).
    vol = REGULAR + sum(CATS.values())
    dup_root = tmp_path / "dup_gz"
    dup_part = dup_root / "normalized" / "tw_price_daily" / f"date={DAY}"
    dup_part.mkdir(parents=True)
    dup_l1 = _line(_quote("2330.TWSE", market="TW", volume=vol))
    dup_l2 = _line(_quote("2330", market="TW", volume=vol))
    (dup_part / "a.jsonl").write_text(dup_l1 + "\n", encoding="utf-8")
    with gzip.open(dup_part / "b.jsonl.gz", "wt", encoding="utf-8") as fh:
        fh.write(dup_l2 + "\n")
    (dup_part / "b.jsonl.gz.tmp").write_text("not-json\n", encoding="utf-8")
    with gzip.open(dup_part / "notes.txt.gz", "wt", encoding="utf-8") as fh:
        fh.write(_line(_quote("2330.TPEX", market="TW", volume=vol)) + "\n")
    comp_dir = dup_root / "normalized" / "tw_price_daily_volume_components" / f"date={DAY}"
    comp_dir.mkdir(parents=True)
    with gzip.open(comp_dir / "c.jsonl.gz", "wt", encoding="utf-8") as fh:
        fh.write("".join(json.dumps(c) + "\n" for c in _twse_components("2330")))

    dup_off = OfficialDaily.from_snapshot(dup_root, reader="run_files", session_date=DAY, symbols=["2330"])
    dup_st = _store(tmp_path / "dup_st")
    dup_st.put_symbol_day("2330", DAY, _bars())
    dup_res = reconcile_symbol_day(dup_st, dup_off, "2330", DAY, CFG, clock=lambda: t_0900)
    assert dup_res.outcome == "pass"
    assert dup_res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
    assert {r["path"] for r in dup_res.source_refs["official_rows"]} == {f"date={DAY}/a.jsonl", f"date={DAY}/b.jsonl.gz"}
    assert len(read_reconciled_rows(dup_st, "2330", DAY)) == 271
    assert reconcile_symbol_day(dup_st, dup_off, "2330", DAY, CFG, clock=lambda: t_1000).unchanged is True

    # 3. Price/volume conflict across a.jsonl + b.jsonl.gz quarantines conflicting_official_rows.
    bad_root = tmp_path / "bad_gz"
    bad_part = bad_root / "normalized" / "tw_price_daily" / f"date={DAY}"
    bad_part.mkdir(parents=True)
    (bad_part / "a.jsonl").write_text(twse_line + "\n", encoding="utf-8")
    with gzip.open(bad_part / "b.jsonl.gz", "wt", encoding="utf-8") as fh:
        fh.write(_line(_quote("2330.TWSE", market="TW", close=105)) + "\n")
    bad_off = OfficialDaily.from_snapshot(bad_root, reader="run_files")
    bad_st = _store(tmp_path / "bad_st")
    bad_st.put_symbol_day("2330", DAY, _bars())
    bad_res = reconcile_symbol_day(bad_st, bad_off, "2330", DAY, CFG, clock=lambda: t_0900)
    assert bad_res.outcome == "official_row_conflict" and bad_res.reason == "conflicting_official_rows"
    assert read_reconciled_rows(bad_st, "2330", DAY) == []


@pytest.mark.parametrize("date_key", ["date", "trade_date", "as_of_date"])
@pytest.mark.parametrize("vol_key", ["volume", "volume_shares", "volume_lots"])
@pytest.mark.parametrize("shape", ["norm_with_full_outer", "norm_with_full_outer_traded", "body_plus_norm_full_outer", "partial_norm_full_outer", "body_not_traded_outer_traded"])
def test_p1_3_not_traded_normalized_row_with_full_outer_meta_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    date_key: str,
    vol_key: str,
    shape: str,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    q = _quote("2330.TPEX", market="TW")
    if vol_key == "volume_shares":
        q["volume_shares"] = q.pop("volume")
    elif vol_key == "volume_lots":
        q["volume"] = None
        q["volume_lots"] = 27100
    if date_key != "date":
        q[date_key] = q.pop("date")

    if shape == "norm_with_full_outer":
        nt_line = _line(None, normalized_row={**q, "trading_status": "not_traded"}, **q)
    elif shape == "norm_with_full_outer_traded":
        nt_line = _line(None, normalized_row={**q, "trading_status": "not_traded"}, **{**q, "trading_status": "traded"})
    elif shape == "body_plus_norm_full_outer":
        nt_line = _line(json.dumps(q), normalized_row={**q, "trading_status": "not_traded"}, **q)
    elif shape == "partial_norm_full_outer":
        nt_line = _line(None, normalized_row={"trading_status": "not_traded"}, **q)
    else:
        nt_line = _line(json.dumps({**q, "trading_status": "not_traded"}), **{**q, "trading_status": "traded"})

    # 1. DailyBarsStore rejects contradictory_status and writes 0 rows.
    dbs = DailyBarsStore(tmp_path / "dbs")
    recs = [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(nt_line)))]
    extracted, rejected, _ = dbs.extract_rows(recs, ingest_run_id="run")
    assert extracted == []
    assert rejected == {"contradictory_status": 1}
    assert dbs.write_records(recs, ingest_run_id="run")["rows"] == 0

    # 2. run_files produces 0 rows across report, initial, readmit, and prior pass/readmitted reruns.
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "rf", [nt_line])
    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    expected_outcome = "no_official_row" if (date_key == "date" and shape != "partial_norm_full_outer") else "pending_official"
    assert rep["summary"]["outcome_counts"] == {expected_outcome: 1}

    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE"))]), reader="run_files")
    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    assert rf_full.line_counts is not None and rf_full.line_counts["official_rows"] == 0

    for lbl, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        assert off_view.rows_for("2330", DAY) == []
        st = _store(tmp_path / f"st_{lbl}")
        st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900).outcome == expected_outcome
        assert read_reconciled_rows(st, "2330", DAY) == []

        q_st = _store(tmp_path / f"q_{lbl}")
        q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
        assert readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000).outcome == expected_outcome
        assert read_reconciled_rows(q_st, "2330", DAY) == []

        pass_st = _store(tmp_path / f"pass_{lbl}")
        pass_st.put_symbol_day("2330", DAY, _bars())
        assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        pass_rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert pass_rerun.outcome == expected_outcome and pass_rerun.unchanged is False
        assert read_reconciled_rows(pass_st, "2330", DAY) == []

        rp_st = _store(tmp_path / f"rp_{lbl}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert _run(rp_st, clean_off).outcome == "fail"
        assert readmit_after_refetch(
            rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
        ).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == expected_outcome and rp_rerun.unchanged is False
        assert read_reconciled_rows(rp_st, "2330", DAY) == []


def test_p1_3_traded_status_precedence_and_foreign_other_day_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    q_tpex = _quote("2330.TPEX", market="TW")
    q_twse = _quote("2330.TWSE", market="TW")

    # 1. traded control: solo passes (271 bars); paired with TWSE quarantines in both orders on both readers.
    traded_line = _line(None, normalized_row={**q_tpex, "trading_status": "traded"}, **q_tpex)
    solo_bars = tmp_path / "solo_bars"
    assert DailyBarsStore(solo_bars).write_records(
        [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(traded_line)))],
        ingest_run_id="run",
    )["rows"] == 1
    solo_rf = _write_run_files(tmp_path / "solo_rf", [traded_line])
    for rdr, rdir in (("daily_bars", solo_bars), ("run_files", solo_rf)):
        off = OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])
        st = _store(tmp_path / f"solo_st_{rdr}")
        st.put_symbol_day("2330", DAY, _bars())
        assert _run(st, off).outcome == "pass"
        assert len(read_reconciled_rows(st, "2330", DAY)) == 271

    line_twse = _line(q_twse)
    for ord_tag, pair in (("twse_first", [line_twse, traded_line]), ("tpex_first", [traded_line, line_twse])):
        c_bars = tmp_path / f"cb_{ord_tag}"
        DailyBarsStore(c_bars).write_records(
            [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(pair)],
            ingest_run_id="run",
        )
        c_db_off = OfficialDaily.from_snapshot(c_bars, reader="daily_bars", session_date=DAY, symbols=["2330"])
        c_db_st = _store(tmp_path / f"cdst_{ord_tag}")
        c_db_st.put_symbol_day("2330", DAY, _bars())
        assert _run(c_db_st, c_db_off).outcome == "official_row_conflict"
        _assert_conflict_all_paths(
            tmp_path / f"crf_{ord_tag}",
            monkeypatch,
            pair,
            expected_reason="conflicting_official_markets",
            expected_markets=["TPEX", "TWSE"],
            clean_line=line_twse,
        )

    # 2. Precedence: norm traded > meta not_traded; body traded > meta not_traded; norm traded > body not_traded.
    for p_tag, p_line in (
        ("norm_over_meta", _line(None, normalized_row={**q_twse, "trading_status": "traded"}, **{**q_twse, "trading_status": "not_traded"})),
        ("body_over_meta", _line(json.dumps({**q_twse, "trading_status": "traded"}), **{**q_twse, "trading_status": "not_traded"})),
        ("norm_over_body", _line(json.dumps({**q_twse, "trading_status": "not_traded"}), normalized_row={"trading_status": "traded"})),
    ):
        pb = tmp_path / f"pb_{p_tag}"
        assert DailyBarsStore(pb).write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(p_line)))],
            ingest_run_id="run",
        )["rows"] == 1
        prf = _write_run_files(tmp_path / f"prf_{p_tag}", [p_line])
        for rdr, rdir in (("daily_bars", pb), ("run_files", prf)):
            off = OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])
            st = _store(tmp_path / f"pst_{p_tag}_{rdr}")
            st.put_symbol_day("2330", DAY, _bars())
            assert _run(st, off).outcome == "pass"
            assert len(read_reconciled_rows(st, "2330", DAY)) == 271

    # 3. Foreign / other-day norm not_traded does not suppress valid same-day outer meta or body.
    for i_tag, iso_line in (
        ("foreign_norm_nt", _line(None, normalized_row={"symbol": "6488", "trading_status": "not_traded"}, **q_twse)),
        ("other_day_norm_nt", _line(json.dumps(q_twse), normalized_row={"date": "2026-11-09", "trading_status": "not_traded"})),
    ):
        iso_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"iso_{i_tag}", [iso_line]), reader="run_files")
        iso_st = _store(tmp_path / f"iso_st_{i_tag}")
        iso_st.put_symbol_day("2330", DAY, _bars())
        assert _run(iso_st, iso_off).outcome == "pass"
        assert len(read_reconciled_rows(iso_st, "2330", DAY)) == 271


def _strip_date(quote: dict[str, object]) -> dict[str, object]:
    out = dict(quote)
    out.pop("date", None)
    return out


@pytest.mark.parametrize("order", ["twse_first", "tpex_first"])
@pytest.mark.parametrize("date_key", ["trade_date", "as_of_date", "date"])
@pytest.mark.parametrize("body_mode", ["dict", "json_str"])
@pytest.mark.parametrize("body_with_sym", [False, True])
def test_p1_standalone_evt_norm_with_explicit_body_date_repro(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
    date_key: str,
    body_mode: str,
    body_with_sym: bool,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    a = _line(_quote("2330.TWSE", market="TW"))
    n = _strip_date(_quote("2330.TPEX", market="TW", event_time="2026-11-11T06:30:00Z"))
    raw_b: dict[str, object] = {date_key: DAY}
    if body_with_sym:
        raw_b["symbol"] = "2330.TPEX"
    b = _line(json.dumps(raw_b) if body_mode == "json_str" else raw_b, normalized_row=n)
    lines = [a, b] if order == "twse_first" else [b, a]
    expected_hashes = {hashlib.sha256(ln.encode("utf-8")).hexdigest() for ln in lines}

    # 1. effective_metadata -> DailyBarsStore.write_records -> daily_bars parity.
    bars_root = tmp_path / "bars"
    dbs = DailyBarsStore(bars_root)
    w_res = dbs.write_records(
        [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(lines)],
        ingest_run_id="run",
    )
    assert w_res["rejected"] == {}
    assert w_res["rows"] == 2
    assert w_res["days_written"] == [DAY]

    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "daily_bars")
    db_rep_min = tmp_path / "db_rep_min"
    _store(db_rep_min).put_symbol_day("2330", DAY, _bars())
    db_rep = report.build_report(db_rep_min, bars_root, None, 10, ["2330"])
    assert db_rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}

    db_off = OfficialDaily.from_snapshot(bars_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
    db_st = _store(tmp_path / "db_st")
    db_st.put_symbol_day("2330", DAY, _bars())
    db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
    assert db_res.outcome == "official_row_conflict"
    assert db_res.reason == "conflicting_official_markets"
    assert db_res.official["markets"] == ["TPEX", "TWSE"]
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    db_rm = readmit_after_refetch(db_st, db_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
    assert db_rm.outcome == "official_row_conflict"
    assert db_rm.reason == "conflicting_official_markets"
    assert read_reconciled_rows(db_st, "2330", DAY) == []

    # 2. run_files full & scoped keep 2 rows on DAY and 0 on 2026-11-11 (no minute_missing).
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    rf_root = _write_run_files(tmp_path / "rf", lines)
    rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
    assert len(rf_full.rows_for("2330", DAY)) == 2
    assert rf_full.rows_for("2330", "2026-11-11") == []
    assert len(rf_scoped.rows_for("2330", DAY)) == 2
    assert rf_scoped.rows_for("2330", "2026-11-11") == []

    rep_min = tmp_path / "rep_min"
    _store(rep_min).put_symbol_day("2330", DAY, _bars())
    before = _snapshot(tmp_path)
    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before
    assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
    assert rep["official_read_diagnostics"]["lines"]["official_rows"] == 2
    assert rep["official_read_diagnostics"]["lines"]["missing_required_field"] == 0
    assert {r["line_sha256"] for r in rep["non_pass"][0]["source_refs"]["official"]} == expected_hashes

    _assert_conflict_all_paths(
        tmp_path / "all_paths",
        monkeypatch,
        lines,
        expected_reason="conflicting_official_markets",
        expected_markets=["TPEX", "TWSE"],
        clean_line=a,
    )


def test_p1_standalone_evt_norm_with_explicit_body_date_ohlcv_avail_positive_and_not_traded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    a = _line(_quote("2330.TWSE", market="TW"))
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [a]), reader="run_files")

    for date_key in ("trade_date", "as_of_date", "date"):
        # 1. close=105 & volume=26_000_000 conflict across both readers and all paths.
        for ov_tag, ov in (("close_105", {"close": 105}), ("vol_26m", {"volume": 26_000_000})):
            n_ov = _strip_date(_quote("2330.TW", market="TW", event_time="2026-11-11T06:30:00Z", **ov))
            b_ov = _line({date_key: DAY}, normalized_row=n_ov)
            pair = [a, b_ov]
            bars_ov = tmp_path / f"ov_bars_{date_key}_{ov_tag}"
            DailyBarsStore(bars_ov).write_records(
                [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(pair)],
                ingest_run_id="run",
            )
            db_off = OfficialDaily.from_snapshot(bars_ov, reader="daily_bars", session_date=DAY, symbols=["2330"])
            db_st = _store(tmp_path / f"ov_dbst_{date_key}_{ov_tag}")
            db_st.put_symbol_day("2330", DAY, _bars())
            db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
            assert db_res.outcome == "official_row_conflict" and db_res.reason == "conflicting_official_rows"
            assert read_reconciled_rows(db_st, "2330", DAY) == []

            rf_ov = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"ov_chk_{date_key}_{ov_tag}", pair), reader="run_files")
            assert len(rf_ov.rows_for("2330", DAY)) == 2
            assert rf_ov.rows_for("2330", "2026-11-11") == []
            _assert_conflict_all_paths(
                tmp_path / f"ov_rf_{date_key}_{ov_tag}",
                monkeypatch,
                pair,
                expected_reason="conflicting_official_rows",
                clean_line=a,
            )

        # 2. available_time 2099-11-10T11:00:00Z & DAY+11:00:00Z hold pending_official and invalidate reruns.
        for p_tag, avail_ts in (("fut_2099", "2099-11-10T11:00:00Z"), ("late_1100", f"{DAY}T11:00:00Z")):
            n_av = _strip_date(_quote("2330.TW", market="TW", event_time="2026-11-11T06:30:00Z", available_time=avail_ts))
            b_av = _line({date_key: DAY}, normalized_row=n_av)
            pair = [a, b_av]

            p_bars = tmp_path / f"pb_{date_key}_{p_tag}"
            DailyBarsStore(p_bars).write_records(
                [SimpleNamespace(source_id=f"ps-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(pair)],
                ingest_run_id="run",
            )
            p_db = OfficialDaily.from_snapshot(p_bars, reader="daily_bars", session_date=DAY, symbols=["2330"])
            p_db_st = _store(tmp_path / f"pdb_{date_key}_{p_tag}")
            p_db_st.put_symbol_day("2330", DAY, _bars())
            p_db_res = reconcile_symbol_day(p_db_st, p_db, "2330", DAY, CFG, clock=lambda: t_0900)
            assert p_db_res.outcome == "pending_official" and p_db_res.official_available_at == avail_ts
            assert read_reconciled_rows(p_db_st, "2330", DAY) == []

            monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
            p_rf_root = _write_run_files(tmp_path / f"prf_{date_key}_{p_tag}", pair)
            rep_min = tmp_path / f"prep_{date_key}_{p_tag}"
            _store(rep_min).put_symbol_day("2330", DAY, _bars())
            rep = report.build_report(rep_min, p_rf_root, None, 10, ["2330"])
            assert rep["summary"]["outcome_counts"] == ({"pending_official": 1} if p_tag == "fut_2099" else {"pass": 1})

            p_off = OfficialDaily.from_snapshot(p_rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
            assert p_off.rows_for("2330", "2026-11-11") == []

            st = _store(tmp_path / f"pst_{date_key}_{p_tag}")
            st.put_symbol_day("2330", DAY, _bars())
            r09 = reconcile_symbol_day(st, p_off, "2330", DAY, CFG, clock=lambda: t_0900)
            assert r09.outcome == "pending_official" and r09.official_available_at == avail_ts
            assert read_reconciled_rows(st, "2330", DAY) == []

            q_st = _store(tmp_path / f"pq_{date_key}_{p_tag}")
            q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
            assert readmit_after_refetch(q_st, p_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000).outcome == "pending_official"
            assert read_reconciled_rows(q_st, "2330", DAY) == []

            pass_st = _store(tmp_path / f"ppass_{date_key}_{p_tag}")
            pass_st.put_symbol_day("2330", DAY, _bars())
            assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
            rerun = reconcile_symbol_day(pass_st, p_off, "2330", DAY, CFG, clock=lambda: t_1000)
            assert rerun.outcome == "pending_official" and rerun.unchanged is False
            assert read_reconciled_rows(pass_st, "2330", DAY) == []

            rp_st = _store(tmp_path / f"prp_{date_key}_{p_tag}")
            rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert _run(rp_st, clean_off).outcome == "fail"
            assert readmit_after_refetch(
                rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
            ).outcome == "pass"
            rp_rerun = reconcile_symbol_day(rp_st, p_off, "2330", DAY, CFG, clock=lambda: t_1000)
            assert rp_rerun.outcome == "pending_official" and rp_rerun.unchanged is False
            assert read_reconciled_rows(rp_st, "2330", DAY) == []

            if p_tag == "late_1100":
                assert reconcile_symbol_day(st, p_off, "2330", DAY, CFG, clock=lambda: t_1200).outcome == "pass"
                assert len(read_reconciled_rows(st, "2330", DAY)) == 271

    # 3. Positive control: 2330.TWSE + components passes (271 bars) and same-market duplicate retains 2 refs.
    vol = REGULAR + sum(CATS.values())
    n_twse = _strip_date(_quote("2330.TWSE", volume=vol, market="TW", event_time="2026-11-11T06:30:00Z"))
    pos_line = _line({"trade_date": DAY}, normalized_row=n_twse)
    pos_bars = tmp_path / "pos_bars"
    DailyBarsStore(pos_bars).write_records(
        [SimpleNamespace(source_id="pos", metadata=effective_metadata(json.loads(pos_line)))],
        ingest_run_id="run",
    )
    (pos_bars / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
    (pos_bars / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
        "".join(json.dumps(c) + "\n" for c in _twse_components("2330")), encoding="utf-8"
    )
    pos_rf = _write_run_files(tmp_path / "pos_rf", [pos_line], components=_twse_components("2330"))
    for rdr, rdir in (("daily_bars", pos_bars), ("run_files", pos_rf)):
        p_off = OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])
        assert p_off.rows_for("2330", "2026-11-11") == []
        p_st = _store(tmp_path / f"pos_st_{rdr}")
        p_st.put_symbol_day("2330", DAY, _bars())
        p_res = _run(p_st, p_off)
        assert p_res.outcome == "pass"
        assert p_res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
        assert len(read_reconciled_rows(p_st, "2330", DAY)) == 271

    dup_line = _line({"trade_date": DAY}, normalized_row=_strip_date(_quote("2330.TWSE", market="TW", event_time="2026-11-11T06:30:00Z")))
    dup_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "dup_rf", [a, dup_line]), reader="run_files")
    dup_st = _store(tmp_path / "dup_st")
    dup_st.put_symbol_day("2330", DAY, _bars())
    dup_res = _run(dup_st, dup_off)
    assert dup_res.outcome == "pass"
    assert len(dup_res.source_refs["official_rows"]) == 2
    assert len(read_reconciled_rows(dup_st, "2330", DAY)) == 271

    # 4. not_traded under explicit body trade_date + standalone event_time norm yields 0 rows on both readers.
    n_nt = _strip_date(_quote("2330.TPEX", market="TW", event_time="2026-11-11T06:30:00Z", trading_status="not_traded"))
    nt_line = _line({"trade_date": DAY}, normalized_row=n_nt)
    nt_dbs = DailyBarsStore(tmp_path / "nt_bars")
    assert nt_dbs.write_records(
        [SimpleNamespace(source_id="nt", metadata=effective_metadata(json.loads(nt_line)))],
        ingest_run_id="run",
    )["rows"] == 0
    nt_rf = _write_run_files(tmp_path / "nt_rf", [nt_line])
    assert OfficialDaily.from_snapshot(nt_rf, reader="run_files").rows_for("2330", DAY) == []
    assert OfficialDaily.from_snapshot(nt_rf, reader="run_files", session_date=DAY, symbols=["2330"]).rows_for("2330", DAY) == []


def test_p1_standalone_evt_norm_reverse_complete_body_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    vol = REGULAR + sum(CATS.values())
    a = _line(_quote("2330.TWSE", market="TW"))

    # 1. Reverse incomplete-body: body={date_key: 2026-11-09} + norm event_time=DAY never borrows onto DAY.
    n_rev = _strip_date(_quote("2330.TWSE", volume=vol, market="TW", event_time=f"{DAY}T06:30:00Z"))
    for date_key in ("trade_date", "as_of_date", "date"):
        rev_line = _line({date_key: "2026-11-09"}, normalized_row=n_rev)
        rev_bars = tmp_path / f"rev_bars_{date_key}"
        w_rev = DailyBarsStore(rev_bars).write_records(
            [SimpleNamespace(source_id="rev", metadata=effective_metadata(json.loads(rev_line)))],
            ingest_run_id="run",
        )
        assert w_rev["days_written"] == ["2026-11-09"]
        assert (rev_bars / "daily_bars" / f"date={DAY}").exists() is False

        rev_rf = _write_run_files(tmp_path / f"rev_rf_{date_key}", [rev_line], components=_twse_components("2330"))
        rev_off = OfficialDaily.from_snapshot(rev_rf, reader="run_files")
        assert rev_off.rows_for("2330", DAY) == []
        assert len(rev_off.rows_for("2330", "2026-11-09")) == 1
        rev_st = _store(tmp_path / f"rev_st_{date_key}")
        rev_st.put_symbol_day("2330", DAY, _bars())
        assert _run(rev_st, rev_off).outcome in {"pending_official", "no_official_row"}
        assert read_reconciled_rows(rev_st, "2330", DAY) == []

    # 2. Complete body (2330.TW) + standalone next-day event_time norm (TPEX / close=105 / 2099 avail) matches daily_bars.
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    for tag, norm_patch, exp_outcome, exp_reason, exp_markets in (
        ("tpex", {"symbol": "2330.TPEX"}, "official_row_conflict", "conflicting_official_markets", ["TPEX", "TWSE"]),
        ("close_105", {"close": 105}, "official_row_conflict", "conflicting_official_rows", None),
        ("avail_2099", {"available_time": "2099-11-10T11:00:00Z"}, "pending_official", "official_row_not_yet_available", None),
    ):
        n_full = {**_strip_date(_quote("2330.TW", market="TW", event_time="2026-11-11T06:30:00Z")), **norm_patch}
        b_full = _line(_quote("2330.TW", market="TW"), normalized_row=n_full)
        for ord_tag, pair in (("a_first", [a, b_full]), ("b_first", [b_full, a])):
            bars_dir = tmp_path / f"cb_bars_{tag}_{ord_tag}"
            DailyBarsStore(bars_dir).write_records(
                [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(pair)],
                ingest_run_id="run",
            )
            db_off = OfficialDaily.from_snapshot(bars_dir, reader="daily_bars", session_date=DAY, symbols=["2330"])
            db_st = _store(tmp_path / f"cb_dbst_{tag}_{ord_tag}")
            db_st.put_symbol_day("2330", DAY, _bars())
            db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
            assert db_res.outcome == exp_outcome and db_res.reason == exp_reason
            if exp_markets is not None:
                assert db_res.official["markets"] == exp_markets
            assert read_reconciled_rows(db_st, "2330", DAY) == []

            rf_dir = _write_run_files(tmp_path / f"cb_rf_{tag}_{ord_tag}", pair)
            rf_off = OfficialDaily.from_snapshot(rf_dir, reader="run_files", session_date=DAY, symbols=["2330"])
            assert rf_off.rows_for("2330", "2026-11-11") == []
            if exp_outcome == "official_row_conflict":
                _assert_conflict_all_paths(
                    tmp_path / f"cb_chk_{tag}_{ord_tag}",
                    monkeypatch,
                    pair,
                    expected_reason=exp_reason,
                    expected_markets=exp_markets,
                    clean_line=a,
                )
            else:
                st = _store(tmp_path / f"cb_pst_{tag}_{ord_tag}")
                st.put_symbol_day("2330", DAY, _bars())
                r09 = reconcile_symbol_day(st, rf_off, "2330", DAY, CFG, clock=lambda: t_0900)
                assert r09.outcome == "pending_official" and r09.official_available_at == "2099-11-10T11:00:00Z"
                assert read_reconciled_rows(st, "2330", DAY) == []

                pass_st = _store(tmp_path / f"cb_ppass_{tag}_{ord_tag}")
                pass_st.put_symbol_day("2330", DAY, _bars())
                clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"cb_clean_{tag}_{ord_tag}", [a]), reader="run_files")
                assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
                rerun = reconcile_symbol_day(pass_st, rf_off, "2330", DAY, CFG, clock=lambda: t_1000)
                assert rerun.outcome == "pending_official" and rerun.unchanged is False
                assert read_reconciled_rows(pass_st, "2330", DAY) == []

    # 3. Solo bare body + standalone other-day event_time norm NEVER certifies a market (no cross-day borrow).
    for evt_ts in ("2026-11-09T17:00:00Z", "2026-11-11T06:30:00Z"):
        n_solo = _strip_date(_quote("2330.TWSE", volume=vol, market="TW", event_time=evt_ts))
        solo_line = _line(_quote("2330", volume=vol, market="TW"), normalized_row=n_solo)
        solo_rf = _write_run_files(tmp_path / f"solo_{evt_ts[:10]}", [solo_line], components=_twse_components("2330"))
        solo_off = OfficialDaily.from_snapshot(solo_rf, reader="run_files")
        solo_rows = solo_off.rows_for("2330", DAY)
        assert len(solo_rows) == 1
        assert solo_rows[0].market is None
        assert solo_rows[0].market_claims == ()
        solo_st = _store(tmp_path / f"solo_st_{evt_ts[:10]}")
        solo_st.put_symbol_day("2330", DAY, _bars())
        solo_res = _run(solo_st, solo_off)
        assert solo_res.outcome == "fail"
        assert any(
            v.get("reason") == "volume_basis_unavailable"
            and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
            for v in solo_res.violations
        )
        assert read_reconciled_rows(solo_st, "2330", DAY) == []

    # 4. Foreign incomplete body never lends DAY trade_date onto 2330.TPEX.
    for_line = _line(
        {"trade_date": DAY, "symbol": "6488.TWSE"},
        normalized_row=_strip_date(_quote("2330.TPEX", market="TW", event_time="2026-11-11T06:30:00Z")),
    )
    for_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "for_body", [for_line]), reader="run_files")
    assert for_off.rows_for("2330", DAY) == []


def test_p1_outer_event_time_meta_fallback_36_matrix_and_exact_repro(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    a = _line(_quote("2330.TWSE", market="TW"))
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    base_bars = _bars()
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [a]), reader="run_files")

    # 1. Exact Codex repro across both orders on daily_bars and all 6 run_files paths.
    b_exact = _quote("2330.TPEX", market="TW")
    v_exact = b_exact.pop("volume")
    line_exact = _line(b_exact, volume=v_exact, event_time="2026-11-11T06:30:00Z")
    for ord_tag, pair in (("twse_first", [a, line_exact]), ("tpex_first", [line_exact, a])):
        dbs_dir = tmp_path / f"exact_dbs_{ord_tag}"
        wr = DailyBarsStore(dbs_dir).write_records(
            [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(pair)],
            ingest_run_id="run",
        )
        assert wr["rejected"] == {}
        db_off = OfficialDaily.from_snapshot(dbs_dir, reader="daily_bars", session_date=DAY, symbols=["2330"])
        db_st = _store(tmp_path / f"exact_dbst_{ord_tag}")
        db_st.put_symbol_day("2330", DAY, base_bars)
        db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
        assert db_res.outcome == "official_row_conflict" and db_res.reason == "conflicting_official_markets"
        assert db_res.official["markets"] == ["TPEX", "TWSE"]
        assert read_reconciled_rows(db_st, "2330", DAY) == []

        _assert_conflict_all_paths(
            tmp_path / f"exact_rf_{ord_tag}",
            monkeypatch,
            pair,
            expected_reason="conflicting_official_markets",
            expected_markets=["TPEX", "TWSE"],
            clean_line=a,
        )

    # 2. Full 36-combination matrix: date/trade_date/as_of_date x outer volume/close x None/{}/partial norm x dict/JSON.
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    for date_key in ("date", "trade_date", "as_of_date"):
        for pop_field in ("volume", "close"):
            for norm_mode in ("none", "empty", "partial"):
                for body_mode in ("dict", "json_str"):
                    tag = f"{date_key}_{pop_field}_{norm_mode}_{body_mode}"
                    b = _quote("2330.TPEX", market="TW")
                    popped = b.pop(pop_field)
                    if date_key != "date":
                        b[date_key] = b.pop("date")
                    body_arg: object = json.dumps(b) if body_mode == "json_str" else b
                    meta_kw: dict[str, object] = {
                        pop_field: popped,
                        "event_time": "2026-11-11T06:30:00Z",
                    }
                    if norm_mode == "empty":
                        meta_kw["normalized_row"] = {}
                    elif norm_mode == "partial":
                        meta_kw["normalized_row"] = {"open": 100}
                    line_b = _line(body_arg, **meta_kw)

                    for ord_tag, pair in (("twse_first", [a, line_b]), ("tpex_first", [line_b, a])):
                        if norm_mode == "none" and body_mode == "dict":
                            dbs_dir = tmp_path / f"m_dbs_{tag}_{ord_tag}"
                            wr = DailyBarsStore(dbs_dir).write_records(
                                [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(pair)],
                                ingest_run_id="run",
                            )
                            assert wr["rejected"] == {}
                            db_off = OfficialDaily.from_snapshot(dbs_dir, reader="daily_bars", session_date=DAY, symbols=["2330"])
                            db_st = _store(tmp_path / f"m_dbst_{tag}_{ord_tag}")
                            db_st.put_symbol_day("2330", DAY, base_bars)
                            db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
                            assert db_res.outcome == "official_row_conflict"
                            assert db_res.official["markets"] == ["TPEX", "TWSE"]
                            assert read_reconciled_rows(db_st, "2330", DAY) == []

                        rf_root = _write_run_files(tmp_path / f"m_rf_{tag}_{ord_tag}", pair)
                        rep_min = tmp_path / f"m_rep_{tag}_{ord_tag}"
                        _store(rep_min).put_symbol_day("2330", DAY, base_bars)
                        rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
                        assert rep["summary"]["outcome_counts"] == {"official_row_conflict": 1}
                        assert rep["non_pass"][0]["official"]["markets"] == ["TPEX", "TWSE"]

                        for scope_tag, off_view in (
                            ("full", OfficialDaily.from_snapshot(rf_root, reader="run_files")),
                            ("scoped", OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])),
                        ):
                            assert off_view.rows_for("2330", "2026-11-11") == []
                            st = _store(tmp_path / f"m_st_{tag}_{ord_tag}_{scope_tag}")
                            st.put_symbol_day("2330", DAY, base_bars)
                            r09 = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
                            assert r09.outcome == "official_row_conflict"
                            assert r09.official["markets"] == ["TPEX", "TWSE"]
                            assert read_reconciled_rows(st, "2330", DAY) == []

                            rm = readmit_after_refetch(st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
                            assert rm.outcome == "official_row_conflict"
                            assert read_reconciled_rows(st, "2330", DAY) == []

                            if ord_tag == "twse_first" and scope_tag == "scoped":
                                pass_st = _store(tmp_path / f"m_pass_{tag}")
                                pass_st.put_symbol_day("2330", DAY, base_bars)
                                assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
                                rerun = reconcile_symbol_day(pass_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
                                assert rerun.outcome == "official_row_conflict" and rerun.unchanged is False
                                assert read_reconciled_rows(pass_st, "2330", DAY) == []


def test_p1_outer_event_time_meta_volume_over_shares_and_dateless_norm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    a = _line(_quote("2330.TWSE", market="TW"))
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    base_bars = _bars()

    # 1. Complete 2330.TW body with volume_shares=27100000 + outer volume=26000000 + outer event_time=2026-11-11.
    for date_key in ("date", "trade_date", "as_of_date"):
        for norm_mode, norm_kw in (
            ("none", {}),
            ("empty", {"normalized_row": {}}),
            ("partial", {"normalized_row": {"open": 100}}),
        ):
            for body_mode in ("dict", "json_str"):
                b_vs = _quote("2330.TW", market="TW")
                b_vs["volume_shares"] = b_vs.pop("volume")
                if date_key != "date":
                    b_vs[date_key] = b_vs.pop("date")
                body_arg: object = json.dumps(b_vs) if body_mode == "json_str" else b_vs
                line_vs = _line(body_arg, volume=26000000, event_time="2026-11-11T06:30:00Z", **norm_kw)

                # Solo check on run_files & daily_bars for dict/none and json_str/partial
                if (norm_mode == "none" and body_mode == "dict") or (norm_mode == "partial" and body_mode == "json_str"):
                    solo_dbs = tmp_path / f"vs_solo_dbs_{date_key}_{norm_mode}"
                    DailyBarsStore(solo_dbs).write_records(
                        [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(line_vs)))],
                        ingest_run_id="run",
                    )
                    db_solo_off = OfficialDaily.from_snapshot(solo_dbs, reader="daily_bars", session_date=DAY, symbols=["2330"])
                    db_solo_st = _store(tmp_path / f"vs_solo_dbst_{date_key}_{norm_mode}")
                    db_solo_st.put_symbol_day("2330", DAY, base_bars)
                    assert _run(db_solo_st, db_solo_off).outcome == "fail"
                    assert read_reconciled_rows(db_solo_st, "2330", DAY) == []

                    _assert_conflict_all_paths(
                        tmp_path / f"vs_solo_rf_{date_key}_{norm_mode}",
                        monkeypatch,
                        [line_vs],
                        expected_reason="conflicting_official_rows",
                        clean_line=a,
                    )

                for ord_tag, pair in (("twse_first", [a, line_vs]), ("tpex_first", [line_vs, a])):
                    if norm_mode == "none" and body_mode == "dict":
                        dbs_dir = tmp_path / f"vs_pair_dbs_{date_key}_{ord_tag}"
                        DailyBarsStore(dbs_dir).write_records(
                            [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(pair)],
                            ingest_run_id="run",
                        )
                        db_off = OfficialDaily.from_snapshot(dbs_dir, reader="daily_bars", session_date=DAY, symbols=["2330"])
                        db_st = _store(tmp_path / f"vs_pair_dbst_{date_key}_{ord_tag}")
                        db_st.put_symbol_day("2330", DAY, base_bars)
                        db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
                        assert db_res.outcome == "official_row_conflict" and db_res.reason == "conflicting_official_rows"
                        assert read_reconciled_rows(db_st, "2330", DAY) == []

                    _assert_conflict_all_paths(
                        tmp_path / f"vs_pair_rf_{date_key}_{norm_mode}_{body_mode}_{ord_tag}",
                        monkeypatch,
                        pair,
                        expected_reason="conflicting_official_rows",
                        clean_line=a,
                    )

    # 2. Date-only body + dateless norm missing volume/close + outer volume/close + outer event_time=2026-11-11.
    for pop_field in ("volume", "close"):
        n_dateless = _strip_date(_quote("2330.TPEX", market="TW"))
        popped = n_dateless.pop(pop_field)
        line_dn = _line({"trade_date": DAY}, normalized_row=n_dateless, **{pop_field: popped}, event_time="2026-11-11T06:30:00Z")
        for ord_tag, pair in (("twse_first", [a, line_dn]), ("tpex_first", [line_dn, a])):
            dbs_dir = tmp_path / f"dn_dbs_{pop_field}_{ord_tag}"
            DailyBarsStore(dbs_dir).write_records(
                [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(pair)],
                ingest_run_id="run",
            )
            db_off = OfficialDaily.from_snapshot(dbs_dir, reader="daily_bars", session_date=DAY, symbols=["2330"])
            db_st = _store(tmp_path / f"dn_dbst_{pop_field}_{ord_tag}")
            db_st.put_symbol_day("2330", DAY, base_bars)
            db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
            assert db_res.outcome == "official_row_conflict" and db_res.reason == "conflicting_official_markets"
            assert read_reconciled_rows(db_st, "2330", DAY) == []

            _assert_conflict_all_paths(
                tmp_path / f"dn_rf_{pop_field}_{ord_tag}",
                monkeypatch,
                pair,
                expected_reason="conflicting_official_markets",
                expected_markets=["TPEX", "TWSE"],
                clean_line=a,
            )


def test_p1_outer_event_time_not_traded_and_precedence_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    base_bars = _bars()
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE"))]), reader="run_files")

    # 1. Single complete 2330.TWSE row + outer trading_status='not_traded' + outer event_time=2026-11-11
    #    must be rejected across DailyBarsStore and all run_files paths.
    for date_key in ("date", "trade_date", "as_of_date"):
        for vol_mode in ("volume", "volume_shares", "volume_lots"):
            for shape_tag, body_mode, norm_kw in (
                ("dict_no_norm", "dict", {}),
                ("json_partial_norm", "json_str", {"normalized_row": {"open": 100}}),
                ("norm_only", "none", {}),
            ):
                q = _quote("2330.TWSE", market="TW")
                if vol_mode == "volume_shares":
                    q["volume_shares"] = q.pop("volume")
                elif vol_mode == "volume_lots":
                    q["volume"] = None
                    q["volume_lots"] = 27100
                if date_key != "date":
                    q[date_key] = q.pop("date")

                if body_mode == "none":
                    nt_line = _line(None, normalized_row=q, trading_status="not_traded", event_time="2026-11-11T06:30:00Z")
                elif body_mode == "json_str":
                    nt_line = _line(json.dumps(q), trading_status="not_traded", event_time="2026-11-11T06:30:00Z", **norm_kw)
                else:
                    nt_line = _line(q, trading_status="not_traded", event_time="2026-11-11T06:30:00Z")

                tag = f"{date_key}_{vol_mode}_{shape_tag}"
                dbs = DailyBarsStore(tmp_path / f"nt_dbs_{tag}")
                recs = [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(nt_line)))]
                extracted, rejected, _ = dbs.extract_rows(recs, ingest_run_id="run")
                assert extracted == [] and rejected == {"contradictory_status": 1}

                rf_root = _write_run_files(tmp_path / f"nt_rf_{tag}", [nt_line])
                rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
                rf_scoped = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
                assert rf_full.rows_for("2330", DAY) == []
                assert rf_scoped.rows_for("2330", DAY) == []

                if vol_mode == "volume_shares":
                    rep_min = tmp_path / f"nt_rep_{tag}"
                    _store(rep_min).put_symbol_day("2330", DAY, base_bars)
                    before = _snapshot(tmp_path)
                    rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
                    assert _snapshot(tmp_path) == before
                    expected_out = "no_official_row" if date_key == "date" else "pending_official"
                    assert rep["summary"]["outcome_counts"] == {expected_out: 1}

                    for scope_tag, off_view in (("full", rf_full), ("scoped", rf_scoped)):
                        st = _store(tmp_path / f"nt_st_{tag}_{scope_tag}")
                        st.put_symbol_day("2330", DAY, base_bars)
                        assert reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900).outcome == expected_out
                        assert read_reconciled_rows(st, "2330", DAY) == []

                        q_st = _store(tmp_path / f"nt_q_{tag}_{scope_tag}")
                        q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
                        assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
                        assert readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000).outcome == expected_out
                        assert read_reconciled_rows(q_st, "2330", DAY) == []

                    pass_st = _store(tmp_path / f"nt_pass_{tag}")
                    pass_st.put_symbol_day("2330", DAY, base_bars)
                    assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
                    rerun = reconcile_symbol_day(pass_st, rf_scoped, "2330", DAY, CFG, clock=lambda: t_1000)
                    assert rerun.outcome == expected_out and rerun.unchanged is False
                    assert read_reconciled_rows(pass_st, "2330", DAY) == []

    # 2. Precedence & isolation guards under outer event_time=2026-11-11.
    q_twse = _quote("2330.TWSE", market="TW")
    for p_tag, check_dbs, p_line in (
        ("body_traded_over_meta_nt", True, _line({**q_twse, "trading_status": "traded"}, trading_status="not_traded", event_time="2026-11-11T06:30:00Z")),
        ("norm_traded_over_meta_nt", True, _line(None, normalized_row={**q_twse, "trading_status": "traded"}, trading_status="not_traded", event_time="2026-11-11T06:30:00Z")),
        ("other_explicit_day_meta_nt", False, _line(q_twse, date="2026-11-09", trading_status="not_traded")),
        ("foreign_meta_nt", False, _line(q_twse, symbol="6488", trading_status="not_traded", event_time="2026-11-11T06:30:00Z")),
    ):
        rf = _write_run_files(tmp_path / f"nt_guard_rf_{p_tag}", [p_line])
        readers: list[tuple[str, Path]] = [("run_files", rf)]
        if check_dbs:
            dbs = tmp_path / f"nt_guard_dbs_{p_tag}"
            assert DailyBarsStore(dbs).write_records(
                [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(p_line)))],
                ingest_run_id="run",
            )["rows"] == 1
            readers.insert(0, ("daily_bars", dbs))
        for rdr, rdir in readers:
            off = OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])
            st = _store(tmp_path / f"nt_guard_st_{p_tag}_{rdr}")
            st.put_symbol_day("2330", DAY, base_bars)
            assert _run(st, off).outcome == "pass"
            assert len(read_reconciled_rows(st, "2330", DAY)) == 271


def test_p1_outer_event_time_meta_fallback_avail_positive_and_no_borrow_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    base_bars = _bars()
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE"))]), reader="run_files")

    # 1. Supplying outer meta available_time (2099 / 11:00Z / malformed) under outer event_time=2026-11-11
    #    holds pending_official across initial, readmit, report, and reruns.
    for avail_tag, avail_val, exp_at in (
        ("future_2099", "2099-01-01T06:30:00Z", "2099-01-01T06:30:00Z"),
        ("late_1100", f"{DAY}T11:00:00Z", f"{DAY}T11:00:00Z"),
        ("malformed", "not-a-ts", None),
    ):
        for shape_tag, body_dict, meta_patch in (
            ("pop_vol", {k: v for k, v in _quote("2330.TWSE", market="TW").items() if k not in ("volume", "available_time")}, {"volume": 27100000}),
            ("pop_close", {k: v for k, v in _quote("2330.TWSE", market="TW").items() if k not in ("close", "available_time")}, {"close": 104}),
            (
                "vol_key_first",
                {**{k: v for k, v in _quote("2330.TWSE", market="TW").items() if k != "available_time"}, "volume_shares": 27100000, "volume": None},
                {"volume": 27100000, "normalized_row": {"open": 100}},
            ),
        ):
            line = _line(body_dict, event_time="2026-11-11T06:30:00Z", available_time=avail_val, **meta_patch)
            tag = f"{avail_tag}_{shape_tag}"
            dbs_dir = tmp_path / f"av_dbs_{tag}"
            DailyBarsStore(dbs_dir).write_records(
                [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(line)))],
                ingest_run_id="run",
            )
            rf_root = _write_run_files(tmp_path / f"av_rf_{tag}", [line])
            readers = [("run_files", rf_root)]
            if avail_tag != "malformed":
                readers.insert(0, ("daily_bars", dbs_dir))
            for rdr, rdir in readers:
                off = OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])
                st = _store(tmp_path / f"av_st_{tag}_{rdr}")
                st.put_symbol_day("2330", DAY, base_bars)
                r09 = reconcile_symbol_day(st, off, "2330", DAY, CFG, clock=lambda: t_0900)
                assert r09.outcome == "pending_official"
                assert r09.official_available_at == exp_at
                assert read_reconciled_rows(st, "2330", DAY) == []

                if avail_tag == "late_1100":
                    r12 = reconcile_symbol_day(st, off, "2330", DAY, CFG, clock=lambda: t_1200)
                    assert r12.outcome == "pass"
                    assert len(read_reconciled_rows(st, "2330", DAY)) == 271

            if shape_tag == "pop_vol":
                rf_full = OfficialDaily.from_snapshot(rf_root, reader="run_files")
                pass_st = _store(tmp_path / f"av_pass_{tag}")
                pass_st.put_symbol_day("2330", DAY, base_bars)
                assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
                rerun = reconcile_symbol_day(pass_st, rf_full, "2330", DAY, CFG, clock=lambda: t_1000)
                assert rerun.outcome == "pending_official" and rerun.unchanged is False
                assert read_reconciled_rows(pass_st, "2330", DAY) == []

                q_st = _store(tmp_path / f"av_q_{tag}")
                q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
                assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
                assert readmit_after_refetch(q_st, rf_full, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000).outcome == "pending_official"
                assert read_reconciled_rows(q_st, "2330", DAY) == []

        # Even when body retains available_time=06:30Z, supplying outer meta available_time gates run_files.
        body_with_at = {k: v for k, v in _quote("2330.TWSE", market="TW").items() if k != "volume"}
        strict_line = _line(body_with_at, volume=27100000, event_time="2026-11-11T06:30:00Z", available_time=avail_val)
        strict_rf = _write_run_files(tmp_path / f"av_strict_{avail_tag}", [strict_line])
        strict_off = OfficialDaily.from_snapshot(strict_rf, reader="run_files", session_date=DAY, symbols=["2330"])
        strict_st = _store(tmp_path / f"av_strict_st_{avail_tag}")
        strict_st.put_symbol_day("2330", DAY, base_bars)
        strict_r09 = reconcile_symbol_day(strict_st, strict_off, "2330", DAY, CFG, clock=lambda: t_0900)
        assert strict_r09.outcome == "pending_official"
        assert strict_r09.official_available_at == exp_at
        assert read_reconciled_rows(strict_st, "2330", DAY) == []

    # 2. Positive legal TWSE row with popped volume/close supplied by outer meta under event_time=2026-11-11 passes.
    for pop_field in ("volume", "close"):
        b_ok = _quote("2330.TWSE", market="TW")
        popped = b_ok.pop(pop_field)
        ok_line = _line(json.dumps(b_ok), **{pop_field: popped}, event_time="2026-11-11T06:30:00Z")
        dbs_ok = tmp_path / f"pos_dbs_{pop_field}"
        DailyBarsStore(dbs_ok).write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(ok_line)))],
            ingest_run_id="run",
        )
        rf_ok = _write_run_files(tmp_path / f"pos_rf_{pop_field}", [ok_line])
        for rdr, rdir in (("daily_bars", dbs_ok), ("run_files", rf_ok)):
            off = OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])
            st = _store(tmp_path / f"pos_st_{pop_field}_{rdr}")
            st.put_symbol_day("2330", DAY, base_bars)
            assert _run(st, off).outcome == "pass"
            assert len(read_reconciled_rows(st, "2330", DAY)) == 271

    # 3. Cross-stock / explicit other-day outer metadata never supplies volume/close onto DAY.
    b_no_vol = _quote("2330.TWSE", market="TW")
    b_no_vol.pop("volume")
    for g_tag, g_meta in (
        ("foreign_sym", {"symbol": "6488", "volume": 27100000, "event_time": "2026-11-11T06:30:00Z"}),
        ("other_date", {"date": "2026-11-09", "volume": 27100000}),
        ("other_trade_date", {"trade_date": "2026-11-09", "volume": 27100000}),
        ("other_as_of_date", {"as_of_date": "2026-11-09", "volume": 27100000}),
        ("other_session_date", {"session_date": "2026-11-09", "volume": 27100000}),
        ("bad_date", {"date": "not-a-date", "volume": 27100000}),
    ):
        g_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"g_rf_{g_tag}", [_line(b_no_vol, **g_meta)]), reader="run_files")
        assert g_off.rows_for("2330", DAY) == []

    # 4. No-market-borrowing guard: bare 2330 body + outer symbol="2330.TWSE", event_time="2026-11-11" + components
    #    must stay market=None and fail closed with component_market_unbound_or_mismatch on both readers.
    vol = REGULAR + sum(CATS.values())
    for nb_tag, body_dict, meta_kw in (
        ("bare_popped_vol", {k: v for k, v in _quote("2330", market="TW", volume=vol).items() if k != "volume"}, {"volume": vol, "symbol": "2330.TWSE", "event_time": "2026-11-11T06:30:00Z"}),
        ("bare_with_vol", _quote("2330", market="TW", volume=vol), {"symbol": "2330.TWSE", "event_time": "2026-11-11T06:30:00Z"}),
    ):
        nb_line = _line(body_dict, **meta_kw)
        nb_dbs = tmp_path / f"nb_dbs_{nb_tag}"
        DailyBarsStore(nb_dbs).write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(nb_line)))],
            ingest_run_id="run",
        )
        (nb_dbs / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
        (nb_dbs / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
            "".join(json.dumps(c) + "\n" for c in _twse_components("2330")), encoding="utf-8"
        )
        nb_rf = _write_run_files(tmp_path / f"nb_rf_{nb_tag}", [nb_line], components=_twse_components("2330"))
        for rdr, rdir in (("daily_bars", nb_dbs), ("run_files", nb_rf)):
            off = OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])
            rows = off.rows_for("2330", DAY)
            assert len(rows) == 1
            assert rows[0].market is None
            assert rows[0].market_claims == ()
            st = _store(tmp_path / f"nb_st_{nb_tag}_{rdr}")
            st.put_symbol_day("2330", DAY, base_bars)
            res = _run(st, off)
            assert res.outcome == "fail"
            assert any(
                v.get("reason") == "volume_basis_unavailable"
                and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
                for v in res.violations
            )
            assert read_reconciled_rows(st, "2330", DAY) == []


def test_p1_same_line_formal_merge_before_dedup_repro_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    base_bars = _bars()
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    a = _line(_quote("2330.TWSE", market="TW"))
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [a]), reader="run_files")

    # 1. Codex P1 repro: both shapes (body.symbol_canonical+norm.symbol and body.symbol+outer meta.symbol)
    #    x both orders [a, b] / [b, a] x date/trade_date/as_of_date on norm across daily_bars and all run_files paths.
    for date_key in ("date", "trade_date", "as_of_date"):
        n1 = _quote("2330", market="TW")
        n2 = _quote("2330", market="TW")
        del n2["symbol"]
        if date_key != "date":
            n1[date_key] = n1.pop("date")
            n2[date_key] = n2.pop("date")
        b1 = _line({"symbol_canonical": "2330.TPEX", "event_time": "2026-11-11T06:30:00Z"}, normalized_row=n1)
        b2 = _line({"symbol": "2330.TPEX", "event_time": "2026-11-11T06:30:00Z"}, normalized_row=n2, symbol="2330")

        for shape_tag, b in (("body_canon_norm_bare", b1), ("body_sym_outer_bare", b2)):
            for ord_tag, pair in (("twse_first", [a, b]), ("tpex_first", [b, a])):
                tag = f"{date_key}_{shape_tag}_{ord_tag}"
                dbs_dir = tmp_path / f"dbs_{tag}"
                wr = DailyBarsStore(dbs_dir).write_records(
                    [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(pair)],
                    ingest_run_id="run",
                )
                assert wr["rows"] == 2
                for view_tag, dbs_view in (
                    ("full", OfficialDaily.from_snapshot(dbs_dir, reader="daily_bars")),
                    ("scoped", OfficialDaily.from_snapshot(dbs_dir, reader="daily_bars", session_date=DAY, symbols=["2330"])),
                ):
                    dbs_rows = dbs_view.rows_for("2330", DAY)
                    assert len(dbs_rows) == 2
                    assert sorted(r.market for r in dbs_rows) == ["TPEX", "TWSE"]
                    db_st = _store(tmp_path / f"dbst_{tag}_{view_tag}")
                    db_st.put_symbol_day("2330", DAY, base_bars)
                    db_res = reconcile_symbol_day(db_st, dbs_view, "2330", DAY, CFG, clock=lambda: t_0900)
                    assert db_res.outcome == "official_row_conflict"
                    assert db_res.reason == "conflicting_official_markets"
                    assert db_res.official["markets"] == ["TPEX", "TWSE"]
                    assert read_reconciled_rows(db_st, "2330", DAY) == []

                    db_q = _store(tmp_path / f"dbq_{tag}_{view_tag}")
                    db_q.put_symbol_day("2330", DAY, _bars(close=120.0))
                    assert reconcile_symbol_day(db_q, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
                    db_rm = readmit_after_refetch(db_q, dbs_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
                    assert db_rm.outcome == "official_row_conflict"
                    assert db_rm.reason == "conflicting_official_markets"
                    assert read_reconciled_rows(db_q, "2330", DAY) == []

                rf_dir = _write_run_files(tmp_path / f"rf_chk_{tag}", pair)
                expected_order = ["TWSE", "TPEX"] if ord_tag == "twse_first" else ["TPEX", "TWSE"]
                for rf_view in (
                    OfficialDaily.from_snapshot(rf_dir, reader="run_files"),
                    OfficialDaily.from_snapshot(rf_dir, reader="run_files", session_date=DAY, symbols=["2330"]),
                ):
                    rf_rows = rf_view.rows_for("2330", DAY)
                    assert len(rf_rows) == 2
                    assert [r.market for r in rf_rows] == expected_order
                    assert [r.market_claims for r in rf_rows] == [(m,) for m in expected_order]

                if date_key == "date":
                    _assert_conflict_all_paths(
                        tmp_path / f"all_{tag}",
                        monkeypatch,
                        pair,
                        expected_reason="conflicting_official_markets",
                        expected_markets=["TPEX", "TWSE"],
                        clean_line=a,
                    )

    # 2. Strict availability on merged same-line formal evidence (body or outer meta) for both shapes.
    for avail_tag, avail_val, exp_at in (
        ("future_2099", "2099-01-01T06:30:00Z", "2099-01-01T06:30:00Z"),
        ("late_1100", f"{DAY}T11:00:00Z", f"{DAY}T11:00:00Z"),
        ("malformed", "not-a-ts", None),
    ):
        for shape_tag, avail_on in (
            ("s1_body", "body"),
            ("s1_meta", "meta"),
            ("s2_body", "body"),
            ("s2_meta", "meta"),
        ):
            n_av = {k: v for k, v in _quote("2330", market="TW").items() if k != "available_time"}
            if shape_tag.startswith("s2_"):
                del n_av["symbol"]
                body_av: dict[str, object] = {"symbol": "2330.TWSE", "event_time": "2026-11-11T06:30:00Z"}
                meta_av: dict[str, object] = {"symbol": "2330"}
            else:
                body_av = {"symbol_canonical": "2330.TWSE", "event_time": "2026-11-11T06:30:00Z"}
                meta_av = {}
            if avail_on == "body":
                body_av["available_time"] = avail_val
            else:
                meta_av["available_time"] = avail_val
            av_line = _line(body_av, normalized_row=n_av, **meta_av)
            tag = f"{avail_tag}_{shape_tag}"
            rf_av = _write_run_files(tmp_path / f"av_rf_{tag}", [av_line])
            readers: list[tuple[str, Path]] = [("run_files", rf_av)]
            if avail_tag != "malformed":
                dbs_av = tmp_path / f"av_dbs_{tag}"
                DailyBarsStore(dbs_av).write_records(
                    [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(av_line)))],
                    ingest_run_id="run",
                )
                readers.insert(0, ("daily_bars", dbs_av))
            for rdr, rdir in readers:
                off = OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])
                assert len(off.rows_for("2330", DAY)) == 1
                st = _store(tmp_path / f"av_st_{tag}_{rdr}")
                st.put_symbol_day("2330", DAY, base_bars)
                r09 = reconcile_symbol_day(st, off, "2330", DAY, CFG, clock=lambda: t_0900)
                assert r09.outcome == "pending_official"
                assert r09.official_available_at == exp_at
                assert read_reconciled_rows(st, "2330", DAY) == []

                q_st = _store(tmp_path / f"av_q_{tag}_{rdr}")
                q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
                assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
                assert readmit_after_refetch(q_st, off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000).outcome == "pending_official"
                assert read_reconciled_rows(q_st, "2330", DAY) == []

                if avail_tag == "late_1100":
                    r12 = reconcile_symbol_day(st, off, "2330", DAY, CFG, clock=lambda: t_1200)
                    assert r12.outcome == "pass"
                    assert "official_rows" not in r12.source_refs
                    assert len(read_reconciled_rows(st, "2330", DAY)) == 271

    # 3. Positive legal same-market aliases (solo with components + paired with a) pass with exact single ref per line.
    vol = REGULAR + sum(CATS.values())
    n_pos1 = _quote("2330", market="TW", volume=vol)
    n_pos2 = _quote("2330", market="TW", volume=vol)
    del n_pos2["symbol"]
    for pos_tag, pos_line in (
        ("s1_twse", _line({"symbol_canonical": "2330.TWSE", "event_time": "2026-11-11T06:30:00Z"}, normalized_row=n_pos1)),
        ("s2_twse", _line({"symbol": "2330.TWSE", "event_time": "2026-11-11T06:30:00Z"}, normalized_row=n_pos2, symbol="2330")),
    ):
        dbs_pos = tmp_path / f"pos_dbs_{pos_tag}"
        DailyBarsStore(dbs_pos).write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(pos_line)))],
            ingest_run_id="run",
        )
        (dbs_pos / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
        (dbs_pos / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
            "".join(json.dumps(c) + "\n" for c in _twse_components("2330")),
            encoding="utf-8",
        )
        rf_pos = _write_run_files(tmp_path / f"pos_rf_{pos_tag}", [pos_line], components=_twse_components("2330"))
        for rdr, rdir in (("daily_bars", dbs_pos), ("run_files", rf_pos)):
            off = OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])
            assert len(off.rows_for("2330", DAY)) == 1
            st = _store(tmp_path / f"pos_st_{pos_tag}_{rdr}")
            st.put_symbol_day("2330", DAY, base_bars)
            res = _run(st, off)
            assert res.outcome == "pass"
            assert "official_rows" not in res.source_refs
            assert res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
            assert len(read_reconciled_rows(st, "2330", DAY)) == 271

        n_pair1 = _quote("2330", market="TW")
        n_pair2 = _quote("2330", market="TW")
        del n_pair2["symbol"]
        pair_line = (
            _line({"symbol_canonical": "2330.TWSE", "event_time": "2026-11-11T06:30:00Z"}, normalized_row=n_pair1)
            if pos_tag == "s1_twse"
            else _line({"symbol": "2330.TWSE", "event_time": "2026-11-11T06:30:00Z"}, normalized_row=n_pair2, symbol="2330")
        )
        rf_pair = _write_run_files(tmp_path / f"pos_pair_rf_{pos_tag}", [a, pair_line])
        off_pair = OfficialDaily.from_snapshot(rf_pair, reader="run_files", session_date=DAY, symbols=["2330"])
        assert len(off_pair.rows_for("2330", DAY)) == 2
        st_pair = _store(tmp_path / f"pos_pair_st_{pos_tag}")
        st_pair.put_symbol_day("2330", DAY, base_bars)
        res_pair = _run(st_pair, off_pair)
        assert res_pair.outcome == "pass"
        assert len(res_pair.source_refs["official_rows"]) == 2
        assert len(read_reconciled_rows(st_pair, "2330", DAY)) == 271

    # 4. Foreign-stock, explicit-other-day, and overwritten-body-symbol no-borrow guards.
    b_foreign = _line({"symbol_canonical": "6488.TWSE", "event_time": "2026-11-11T06:30:00Z"}, normalized_row=_quote("2330", market="TW"))
    rf_for = _write_run_files(tmp_path / "for_rf", [b_foreign])
    off_for = OfficialDaily.from_snapshot(rf_for, reader="run_files", session_date=DAY, symbols=["2330"])
    st_for = _store(tmp_path / "for_st")
    st_for.put_symbol_day("2330", DAY, base_bars)
    res_for = _run(st_for, off_for)
    assert res_for.outcome == "official_row_conflict"
    assert res_for.reason == "conflicting_official_symbol_identity"
    assert read_reconciled_rows(st_for, "2330", DAY) == []

    for dk in ("date", "trade_date", "as_of_date", "session_date"):
        b_od = _line({"symbol_canonical": "2330.TWSE", dk: "2026-11-09"}, normalized_row=_quote("2330", market="TW", volume=vol))
        rf_od = _write_run_files(tmp_path / f"od_rf_{dk}", [b_od], components=_twse_components("2330"))
        off_od = OfficialDaily.from_snapshot(rf_od, reader="run_files", session_date=DAY, symbols=["2330"])
        for row in off_od.rows_for("2330", DAY):
            assert row.market is None
            assert row.market_claims == ()
        st_od = _store(tmp_path / f"od_st_{dk}")
        st_od.put_symbol_day("2330", DAY, base_bars)
        res_od = _run(st_od, off_od)
        assert res_od.outcome in ("fail", "official_row_conflict")
        if res_od.outcome == "fail":
            assert any(
                v.get("reason") == "volume_basis_unavailable"
                and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
                for v in res_od.violations
            )
        assert read_reconciled_rows(st_od, "2330", DAY) == []

    b_overwritten = _line(
        {"symbol": "2330.TWSE", "event_time": "2026-11-11T06:30:00Z"},
        normalized_row=_quote("2330", market="TW", volume=vol),
    )
    dbs_ow = tmp_path / "ow_dbs"
    DailyBarsStore(dbs_ow).write_records(
        [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(b_overwritten)))],
        ingest_run_id="run",
    )
    (dbs_ow / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
    (dbs_ow / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
        "".join(json.dumps(c) + "\n" for c in _twse_components("2330")),
        encoding="utf-8",
    )
    rf_ow = _write_run_files(tmp_path / "ow_rf", [b_overwritten], components=_twse_components("2330"))
    for rdr, rdir in (("daily_bars", dbs_ow), ("run_files", rf_ow)):
        off_ow = OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])
        rows_ow = off_ow.rows_for("2330", DAY)
        assert len(rows_ow) == 1
        assert rows_ow[0].market is None
        assert rows_ow[0].market_claims == ()
        st_ow = _store(tmp_path / f"ow_st_{rdr}")
        st_ow.put_symbol_day("2330", DAY, base_bars)
        res_ow = _run(st_ow, off_ow)
        assert res_ow.outcome == "fail"
        assert any(
            v.get("reason") == "volume_basis_unavailable"
            and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
            for v in res_ow.violations
        )
        assert read_reconciled_rows(st_ow, "2330", DAY) == []


def test_p1_same_day_session_date_event_time_composition_repro_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    evt = "2026-11-11T06:30:00Z"
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    base_bars = _bars()
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    a = _line(_quote("2330.TWSE", market="TW"))
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [a]), reader="run_files")

    def _assert_pending_all_paths(
        work_dir: Path,
        lines: list[str],
        *,
        expected_available_at: str | None,
        allow_daily_bars: bool,
        clean_pass_line: str,
        check_pass_at_1200: bool = False,
    ) -> None:
        rf_dir = _write_run_files(work_dir / "rf", lines)
        readers: list[tuple[str, Path]] = [("run_files", rf_dir)]
        if allow_daily_bars:
            dbs_dir = work_dir / "dbs"
            wr = DailyBarsStore(dbs_dir).write_records(
                [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(lines)],
                ingest_run_id="run",
            )
            assert wr["rejected"] == {}
            readers.insert(0, ("daily_bars", dbs_dir))

        clean_local = OfficialDaily.from_snapshot(
            _write_run_files(work_dir / "clean_local", [clean_pass_line]),
            reader="run_files",
        )
        for rdr, rdir in readers:
            views = [("full", OfficialDaily.from_snapshot(rdir, reader=rdr))]
            views.append(("scoped", OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])))
            for vtag, off_view in views:
                rows = off_view.rows_for("2330", DAY)
                assert len(rows) == len(lines)
                if rdr == "run_files":
                    assert off_view.line_counts["missing_required_field"] == 0

                st = _store(work_dir / f"st_{rdr}_{vtag}")
                st.put_symbol_day("2330", DAY, base_bars)
                r09 = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
                assert r09.outcome == "pending_official"
                assert r09.reason == "official_row_not_yet_available"
                assert r09.official_available_at == expected_available_at
                assert read_reconciled_rows(st, "2330", DAY) == []

                q_st = _store(work_dir / f"q_{rdr}_{vtag}")
                q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
                assert reconcile_symbol_day(q_st, clean_local, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
                rm = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
                assert rm.outcome == "pending_official"
                assert rm.official_available_at == expected_available_at
                assert read_reconciled_rows(q_st, "2330", DAY) == []

                p_st = _store(work_dir / f"p_{rdr}_{vtag}")
                p_st.put_symbol_day("2330", DAY, base_bars)
                assert reconcile_symbol_day(p_st, clean_local, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
                p_rerun = reconcile_symbol_day(p_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
                assert p_rerun.outcome == "pending_official"
                assert p_rerun.unchanged is False
                assert read_reconciled_rows(p_st, "2330", DAY) == []

                rp_st = _store(work_dir / f"rp_{rdr}_{vtag}")
                rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
                assert reconcile_symbol_day(rp_st, clean_local, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
                assert readmit_after_refetch(
                    rp_st, clean_local, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
                ).outcome == "pass"
                rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
                assert rp_rerun.outcome == "pending_official"
                assert rp_rerun.unchanged is False
                assert read_reconciled_rows(rp_st, "2330", DAY) == []

                if check_pass_at_1200:
                    r12 = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)
                    assert r12.outcome == "pass"
                    assert len(read_reconciled_rows(st, "2330", DAY)) == 271

        rep_min = work_dir / "rep_min"
        _store(rep_min).put_symbol_day("2330", DAY, base_bars)
        before = _snapshot(work_dir)
        rep = report.build_report(rep_min, rf_dir, None, 10, ["2330"])
        assert _snapshot(work_dir) == before
        if check_pass_at_1200:
            assert rep["summary"]["outcome_counts"] == {"pass": 1}
            ro_09 = reconcile_day(
                _store(rep_min),
                OfficialDaily.from_snapshot(rf_dir, reader="run_files"),
                DAY,
                CFG,
                symbols=["2330"],
                write=False,
                clock=lambda: t_0900,
            )
            assert _snapshot(work_dir) == before
            assert len(ro_09) == 1 and ro_09[0].outcome == "pending_official"
            assert ro_09[0].official_available_at == expected_available_at
        else:
            assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

    # 1. Exact Codex P1 repro cases (1) & (2), rotating formal date keys and shapes, in BOTH orders.
    p1_cases: list[tuple[str, str]] = []
    for dk in ("date", "trade_date", "as_of_date"):
        n1 = _quote("2330", market="TW")
        if dk != "date":
            n1[dk] = n1.pop("date")
        p1_cases.append((
            f"case1_canon_{dk}",
            _line({"symbol_canonical": "2330.TPEX", "event_time": evt, "session_date": DAY}, normalized_row=n1),
        ))
        n1_s2 = _quote("2330", market="TW")
        del n1_s2["symbol"]
        if dk != "date":
            n1_s2[dk] = n1_s2.pop("date")
        p1_cases.append((
            f"case1_sym_outer_{dk}",
            _line({"symbol": "2330.TPEX", "event_time": evt, "session_date": DAY}, normalized_row=n1_s2, symbol="2330"),
        ))
        q2 = _quote("2330.TPEX", market="TW")
        if dk != "date":
            q2[dk] = q2.pop("date")
        v2 = q2.pop("volume")
        p1_cases.append((
            f"case2_vol_{dk}",
            _line(q2, normalized_row={"volume": v2, "session_date": DAY}, event_time=evt),
        ))
    q2_close = _quote("2330.TPEX", market="TW")
    c2 = q2_close.pop("close")
    p1_cases.append((
        "case2_close_inner_evt",
        _line(q2_close, normalized_row={"close": c2, "session_date": DAY, "event_time": evt}),
    ))

    for case_tag, b in p1_cases:
        for ord_tag, pair in (("twse_first", [a, b]), ("tpex_first", [b, a])):
            tag = f"{case_tag}_{ord_tag}"
            dbs_dir = tmp_path / f"dbs_{tag}"
            wr = DailyBarsStore(dbs_dir).write_records(
                [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(pair)],
                ingest_run_id="run",
            )
            assert wr["rejected"] == {}
            assert wr["rows"] == 2
            for view_tag, db_view in (
                ("full", OfficialDaily.from_snapshot(dbs_dir, reader="daily_bars")),
                ("scoped", OfficialDaily.from_snapshot(dbs_dir, reader="daily_bars", session_date=DAY, symbols=["2330"])),
            ):
                db_rows = db_view.rows_for("2330", DAY)
                assert len(db_rows) == 2
                assert sorted(r.market for r in db_rows) == ["TPEX", "TWSE"]
                db_st = _store(tmp_path / f"dbst_{tag}_{view_tag}")
                db_st.put_symbol_day("2330", DAY, base_bars)
                db_res = reconcile_symbol_day(db_st, db_view, "2330", DAY, CFG, clock=lambda: t_0900)
                assert db_res.outcome == "official_row_conflict"
                assert db_res.reason == "conflicting_official_markets"
                assert db_res.official["markets"] == ["TPEX", "TWSE"]
                assert read_reconciled_rows(db_st, "2330", DAY) == []

                db_q = _store(tmp_path / f"dbq_{tag}_{view_tag}")
                db_q.put_symbol_day("2330", DAY, _bars(close=120.0))
                assert reconcile_symbol_day(db_q, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
                db_rm = readmit_after_refetch(db_q, db_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
                assert db_rm.outcome == "official_row_conflict"
                assert db_rm.reason == "conflicting_official_markets"
                assert read_reconciled_rows(db_q, "2330", DAY) == []

            rf_dir = _write_run_files(tmp_path / f"rf_chk_{tag}", pair)
            expected_order = ["TWSE", "TPEX"] if ord_tag == "twse_first" else ["TPEX", "TWSE"]
            for rf_view in (
                OfficialDaily.from_snapshot(rf_dir, reader="run_files"),
                OfficialDaily.from_snapshot(rf_dir, reader="run_files", session_date=DAY, symbols=["2330"]),
            ):
                assert rf_view.line_counts["missing_required_field"] == 0
                rf_rows = rf_view.rows_for("2330", DAY)
                assert len(rf_rows) == 2
                assert [r.market for r in rf_rows] == expected_order
                assert [r.market_claims for r in rf_rows] == [(m,) for m in expected_order]

            _assert_conflict_all_paths(
                tmp_path / f"all_{tag}",
                monkeypatch,
                pair,
                expected_reason="conflicting_official_markets",
                expected_markets=["TPEX", "TWSE"],
                clean_line=a,
            )

    # 2. Late-alias availability regressions (including Codex exact Case 2 bare-2330 + 2099 variant).
    a_bare = _line(_quote("2330", market="TW"))
    for avail_tag, avail_val, exp_at, allow_dbs, check_1200 in (
        ("future_2099", "2099-01-01T06:30:00Z", "2099-01-01T06:30:00Z", True, False),
        ("late_1100", f"{DAY}T11:00:00Z", f"{DAY}T11:00:00Z", True, True),
        ("malformed", "not-a-ts", None, False, False),
    ):
        q_late = _quote("2330.TWSE", market="TW", available_time=avail_val)
        v_late = q_late.pop("volume")
        b_late_c2 = _line(q_late, normalized_row={"volume": v_late, "session_date": DAY}, event_time=evt)
        for ord_tag, pair in (("bare_first", [a_bare, b_late_c2]), ("alias_first", [b_late_c2, a_bare])):
            _assert_pending_all_paths(
                tmp_path / f"late_c2_{avail_tag}_{ord_tag}",
                pair,
                expected_available_at=exp_at,
                allow_daily_bars=allow_dbs,
                clean_pass_line=a,
                check_pass_at_1200=check_1200,
            )
    b_late_c1_body = _line(
        {"symbol_canonical": "2330.TWSE", "event_time": evt, "session_date": DAY, "available_time": "2099-01-01T06:30:00Z"},
        normalized_row={k: v for k, v in _quote("2330", market="TW").items() if k != "available_time"},
    )
    b_late_c1_norm = _line(
        {"symbol_canonical": "2330.TWSE", "event_time": evt, "session_date": DAY},
        normalized_row=_quote("2330", market="TW", available_time="2099-01-01T06:30:00Z"),
    )
    for c1_tag, b_late_c1 in (("body_avail", b_late_c1_body), ("norm_avail", b_late_c1_norm)):
        for ord_tag, pair in (("bare_first", [a_bare, b_late_c1]), ("alias_first", [b_late_c1, a_bare])):
            _assert_pending_all_paths(
                tmp_path / f"late_c1_{c1_tag}_{ord_tag}",
                pair,
                expected_available_at="2099-01-01T06:30:00Z",
                allow_daily_bars=True,
                clean_pass_line=a,
            )

    # 3. Positive legal same-market controls (solo with components + paired with a).
    vol = REGULAR + sum(CATS.values())
    q_pos2 = _quote("2330.TWSE", market="TW", volume=vol)
    v_pos2 = q_pos2.pop("volume")
    pos_c1 = _line(
        {"symbol_canonical": "2330.TWSE", "event_time": evt, "session_date": DAY},
        normalized_row=_quote("2330", market="TW", volume=vol),
    )
    pos_c2 = _line(q_pos2, normalized_row={"volume": v_pos2, "session_date": DAY}, event_time=evt)
    for pos_tag, pos_line in (("case1_twse", pos_c1), ("case2_twse", pos_c2)):
        dbs_pos = tmp_path / f"pos_dbs_{pos_tag}"
        DailyBarsStore(dbs_pos).write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(pos_line)))],
            ingest_run_id="run",
        )
        (dbs_pos / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
        (dbs_pos / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
            "".join(json.dumps(c) + "\n" for c in _twse_components("2330")),
            encoding="utf-8",
        )
        rf_pos = _write_run_files(tmp_path / f"pos_rf_{pos_tag}", [pos_line], components=_twse_components("2330"))
        for rdr, rdir in (("daily_bars", dbs_pos), ("run_files", rf_pos)):
            off = OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])
            assert len(off.rows_for("2330", DAY)) == 1
            st = _store(tmp_path / f"pos_st_{pos_tag}_{rdr}")
            st.put_symbol_day("2330", DAY, base_bars)
            res = _run(st, off)
            assert res.outcome == "pass"
            assert "official_rows" not in res.source_refs
            assert res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
            assert len(read_reconciled_rows(st, "2330", DAY)) == 271

        n_pair = _quote("2330", market="TW")
        pair_pos = (
            _line({"symbol_canonical": "2330.TWSE", "event_time": evt, "session_date": DAY}, normalized_row=n_pair)
            if pos_tag == "case1_twse"
            else _line(
                {k: v for k, v in _quote("2330.TWSE", market="TW").items() if k != "volume"},
                normalized_row={"volume": _quote("2330.TWSE", market="TW")["volume"], "session_date": DAY},
                event_time=evt,
            )
        )
        rf_pair = _write_run_files(tmp_path / f"pos_pair_{pos_tag}", [a, pair_pos])
        off_pair = OfficialDaily.from_snapshot(rf_pair, reader="run_files", session_date=DAY, symbols=["2330"])
        assert len(off_pair.rows_for("2330", DAY)) == 2
        st_pair = _store(tmp_path / f"pos_pair_st_{pos_tag}")
        st_pair.put_symbol_day("2330", DAY, base_bars)
        res_pair = _run(st_pair, off_pair)
        assert res_pair.outcome == "pass"
        assert len(res_pair.source_refs["official_rows"]) == 2
        assert len(read_reconciled_rows(st_pair, "2330", DAY)) == 271

    # 4. Real foreign-stock, other-day/malformed session_date, and overwritten-body-symbol guards.
    for_line = _line(
        {"symbol_canonical": "6488.TWSE", "event_time": evt, "session_date": DAY},
        normalized_row=_quote("2330", market="TW"),
    )
    rf_for = _write_run_files(tmp_path / "for_rf", [for_line])
    off_for = OfficialDaily.from_snapshot(rf_for, reader="run_files", session_date=DAY, symbols=["2330"])
    st_for = _store(tmp_path / "for_st")
    st_for.put_symbol_day("2330", DAY, base_bars)
    res_for = _run(st_for, off_for)
    assert res_for.outcome == "official_row_conflict"
    assert res_for.reason == "conflicting_official_symbol_identity"
    assert read_reconciled_rows(st_for, "2330", DAY) == []

    for sd_tag, sd_val in (("other_day", "2026-11-09"), ("malformed", "not-a-date")):
        q_sd = _quote("2330.TWSE", market="TW", volume=vol)
        v_sd = q_sd.pop("volume")
        g_line = _line(q_sd, normalized_row={"volume": v_sd, "session_date": sd_val}, event_time=evt)
        g_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / f"sd_guard_{sd_tag}", [g_line], components=_twse_components("2330")),
            reader="run_files",
            session_date=DAY,
            symbols=["2330"],
        )
        for row in g_off.rows_for("2330", DAY):
            assert row.market is None
            assert row.market_claims == ()
        g_st = _store(tmp_path / f"sd_guard_st_{sd_tag}")
        g_st.put_symbol_day("2330", DAY, base_bars)
        g_res = _run(g_st, g_off)
        assert g_res.outcome in ("fail", "no_official_row", "official_row_conflict")
        assert read_reconciled_rows(g_st, "2330", DAY) == []

    ow_line = _line(
        {"symbol": "2330.TWSE", "event_time": evt, "session_date": DAY},
        normalized_row=_quote("2330", market="TW", volume=vol),
    )
    ow_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "ow_rf", [ow_line], components=_twse_components("2330")),
        reader="run_files",
        session_date=DAY,
        symbols=["2330"],
    )
    ow_rows = ow_off.rows_for("2330", DAY)
    assert len(ow_rows) == 1
    assert ow_rows[0].market is None
    assert ow_rows[0].market_claims == ()
    ow_st = _store(tmp_path / "ow_st")
    ow_st.put_symbol_day("2330", DAY, base_bars)
    ow_res = _run(ow_st, ow_off)
    assert ow_res.outcome == "fail"
    assert any(
        v.get("reason") == "volume_basis_unavailable"
        and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
        for v in ow_res.violations
    )
    assert read_reconciled_rows(ow_st, "2330", DAY) == []


def test_p2_report_window_eviction_in_emit_formal_pair_bounded_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    n = _quote("2330.TPEX", market="TW")
    n["trade_date"] = n.pop("date")
    only_line = _line(None, normalized_row=n, **_quote("2330.TWSE", day="2026-11-09", market="TW"))
    off_root = _write_run_files(tmp_path / "off", [only_line])

    empty_store_root = tmp_path / "empty_store"
    _store(empty_store_root)
    before_empty = _snapshot(tmp_path)
    rep1 = report.build_report(empty_store_root, off_root, None, 1, ["2330"])
    assert _snapshot(tmp_path) == before_empty
    assert rep1["read_only"] is True
    assert rep1["window_trading_days"] == ["2026-11-09"]
    assert rep1["days_available"] == 2
    assert rep1["summary"]["outcome_counts"] == {"minute_missing": 1}

    stored_root = tmp_path / "stored"
    stored = _store(stored_root)
    stored.put_symbol_day("2330", "2026-11-06", _bars("2330", "2026-11-06"))
    stored.put_symbol_day("2330", "2026-11-12", _bars("2330", "2026-11-12"))
    before_stored = _snapshot(tmp_path)
    rep2 = report.build_report(stored_root, off_root, None, 2, ["2330"])
    assert _snapshot(tmp_path) == before_stored
    assert rep2["read_only"] is True
    assert rep2["window_trading_days"] == ["2026-11-06", "2026-11-09"]
    assert rep2["days_available"] == 4

    before_full = _snapshot(tmp_path)
    rep3 = report.build_report(empty_store_root, off_root, None, 10, ["2330"])
    assert _snapshot(tmp_path) == before_full
    assert rep3["read_only"] is True
    assert rep3["window_trading_days"] == ["2026-11-09", "2026-11-10"]
    assert rep3["days_available"] == 2


def test_p1_unparseable_raw_date_formal_fallback_64_matrix_and_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    base_bars = _bars()
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    a = _line(_quote("2330.TWSE", market="TW"))
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [a]), reader="run_files")

    def _assert_daily_bars_conflict(work_dir: Path, pair: list[str]) -> None:
        dbs_dir = work_dir / "dbs"
        wr = DailyBarsStore(dbs_dir).write_records(
            [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(pair)],
            ingest_run_id="run",
        )
        assert wr["rejected"] == {}
        assert wr["rows"] == 2
        for vtag, db_view in (
            ("full", OfficialDaily.from_snapshot(dbs_dir, reader="daily_bars")),
            ("scoped", OfficialDaily.from_snapshot(dbs_dir, reader="daily_bars", session_date=DAY, symbols=["2330"])),
        ):
            db_rows = db_view.rows_for("2330", DAY)
            assert len(db_rows) == 2
            assert sorted(r.market for r in db_rows) == ["TPEX", "TWSE"]
            db_st = _store(work_dir / f"db_st_{vtag}")
            db_st.put_symbol_day("2330", DAY, base_bars)
            db_res = reconcile_symbol_day(db_st, db_view, "2330", DAY, CFG, clock=lambda: t_0900)
            assert db_res.outcome == "official_row_conflict"
            assert db_res.reason == "conflicting_official_markets"
            assert db_res.official["markets"] == ["TPEX", "TWSE"]
            assert read_reconciled_rows(db_st, "2330", DAY) == []

            db_q = _store(work_dir / f"db_q_{vtag}")
            db_q.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert reconcile_symbol_day(db_q, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
            db_rm = readmit_after_refetch(db_q, db_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
            assert db_rm.outcome == "official_row_conflict"
            assert db_rm.reason == "conflicting_official_markets"
            assert read_reconciled_rows(db_q, "2330", DAY) == []

    # 1. Exact Codex repros in BOTH orders ([a, b] and [b, a]).
    b_na = _quote("2330.TPEX", market="TW", day="N/A", available_time=f"{DAY}T06:30:00Z")
    b_higher_na = _quote("2330.TPEX", market="TW", trade_date="N/A", available_time=f"{DAY}T06:30:00Z")
    repro_shapes = [
        ("body_trade_date", _line(dict(b_na), trade_date=DAY)),
        ("body_norm_date", _line(dict(b_na), normalized_row={"date": DAY})),
        ("norm_only_control", _line(None, normalized_row=dict(b_na), trade_date=DAY)),
        ("higher_trade_date_na_with_date", _line(dict(b_higher_na), trade_date=DAY)),
    ]
    for shape_tag, b_line in repro_shapes:
        for ord_tag, pair in (("twse_first", [a, b_line]), ("tpex_first", [b_line, a])):
            tag = f"repro_{shape_tag}_{ord_tag}"
            _assert_daily_bars_conflict(tmp_path / f"dbs_{tag}", pair)
            rf_dir = _write_run_files(tmp_path / f"rf_{tag}", pair)
            expected_order = ["TWSE", "TPEX"] if ord_tag == "twse_first" else ["TPEX", "TWSE"]
            for rf_view in (
                OfficialDaily.from_snapshot(rf_dir, reader="run_files"),
                OfficialDaily.from_snapshot(rf_dir, reader="run_files", session_date=DAY, symbols=["2330"]),
            ):
                assert rf_view.line_counts["parse_failed"] == 0
                assert rf_view.line_counts["missing_required_field"] == 0
                rf_rows = rf_view.rows_for("2330", DAY)
                assert len(rf_rows) == 2
                assert [r.market for r in rf_rows] == expected_order
                assert [r.market_claims for r in rf_rows] == [(m,) for m in expected_order]
            _assert_conflict_all_paths(
                tmp_path / f"all_{tag}",
                monkeypatch,
                pair,
                expected_reason="conflicting_official_markets",
                expected_markets=["TPEX", "TWSE"],
                clean_line=a,
            )

    # 2. All 64 combinations: 4 raw date keys x 4 outer date keys x 2 encodings x 2 partial norm modes, in BOTH orders.
    raw_keys = ("trade_date", "as_of_date", "date", "event_time")
    outer_keys = ("trade_date", "as_of_date", "date", "event_time")
    dbs_checker = DailyBarsStore(tmp_path / "dbs_extract_only")
    heavy_slices: set[tuple[str, str, str, str]] = {
        ("trade_date", "trade_date", "dict", "none"),
        ("as_of_date", "as_of_date", "json", "partial_norm"),
        ("date", "event_time", "dict", "partial_norm"),
        ("event_time", "date", "json", "none"),
    }
    combo_count = 0
    for r_key in raw_keys:
        for o_key in outer_keys:
            outer_val = f"{DAY}T06:30:00Z" if o_key == "event_time" else DAY
            for enc_tag in ("dict", "json"):
                for norm_tag in ("none", "partial_norm"):
                    combo_count += 1
                    raw_q = _quote("2330.TPEX", market="TW", available_time=f"{DAY}T06:30:00Z")
                    raw_q.pop("date")
                    raw_q[r_key] = "N/A"
                    raw_payload: Any = json.dumps(raw_q) if enc_tag == "json" else dict(raw_q)
                    meta_kw: dict[str, Any] = {o_key: outer_val}
                    if norm_tag == "partial_norm":
                        meta_kw["normalized_row"] = {"market": "TW"}
                    b_combo = _line(raw_payload, **meta_kw)

                    for ord_tag, pair in (("twse_first", [a, b_combo]), ("tpex_first", [b_combo, a])):
                        expected_order = ["TWSE", "TPEX"] if ord_tag == "twse_first" else ["TPEX", "TWSE"]
                        expected_hashes = {hashlib.sha256(ln.encode("utf-8")).hexdigest() for ln in pair}
                        extracted, rejected, _ = dbs_checker.extract_rows(
                            [
                                SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln)))
                                for i, ln in enumerate(pair)
                            ],
                            ingest_run_id="run",
                        )
                        assert rejected == {}
                        assert len(extracted) == 2
                        assert {r["trade_date"] for r in extracted} == {DAY}
                        assert {r["symbol"] for r in extracted} == {"2330.TWSE", "2330.TPEX"}

                        tag = f"m64_{r_key}_{o_key}_{enc_tag}_{norm_tag}_{ord_tag}"
                        rf_dir = _write_run_files(tmp_path / f"rf_{tag}", pair)
                        for rf_view in (
                            OfficialDaily.from_snapshot(rf_dir, reader="run_files"),
                            OfficialDaily.from_snapshot(rf_dir, reader="run_files", session_date=DAY, symbols=["2330"]),
                        ):
                            assert rf_view.line_counts["parse_failed"] == 0
                            assert rf_view.line_counts["missing_required_field"] == 0
                            rf_rows = rf_view.rows_for("2330", DAY)
                            assert len(rf_rows) == 2
                            assert [r.market for r in rf_rows] == expected_order
                            assert [r.market_claims for r in rf_rows] == [(m,) for m in expected_order]
                            assert {r.ref["line_sha256"] for r in rf_rows} == expected_hashes

                        if (r_key, o_key, enc_tag, norm_tag) in heavy_slices:
                            _assert_daily_bars_conflict(tmp_path / f"dbs_{tag}", pair)
                            _assert_conflict_all_paths(
                                tmp_path / f"all_{tag}",
                                monkeypatch,
                                pair,
                                expected_reason="conflicting_official_markets",
                                expected_markets=["TPEX", "TWSE"],
                                clean_line=a,
                            )
    assert combo_count == 64

    # 3. Availability regressions: bare 2330 + unparseable raw date + future/late/malformed available_time paired with a (2330.TWSE).
    for avail_tag, avail_val, exp_at, allow_dbs, check_1200 in (
        ("future_2099", "2099-01-01T00:00:00Z", "2099-01-01T00:00:00Z", True, False),
        ("late_1100", f"{DAY}T11:00:00Z", f"{DAY}T11:00:00Z", True, True),
        ("malformed", "not-a-ts", None, False, False),
    ):
        bare_na = _quote("2330", market="TW", day="N/A", available_time=avail_val)
        bare_td_na = _quote("2330", market="TW", trade_date="N/A", available_time=avail_val)
        avail_shapes = [
            ("outer_trade_date", _line(dict(bare_na), trade_date=DAY)),
            ("norm_date", _line(dict(bare_na), normalized_row={"date": DAY})),
            ("json_partial_outer_evt", _line(json.dumps(bare_na), normalized_row={"market": "TW"}, event_time=f"{DAY}T06:30:00Z")),
            ("higher_td_na", _line(dict(bare_td_na), trade_date=DAY)),
        ]
        for shape_tag, b_avail in avail_shapes:
            for ord_tag, pair in (("twse_first", [a, b_avail]), ("late_first", [b_avail, a])):
                if avail_tag == "late_1100" and shape_tag not in ("outer_trade_date", "norm_date"):
                    continue
                if avail_tag == "malformed" and shape_tag != "outer_trade_date":
                    continue
                tag = f"av_{avail_tag}_{shape_tag}_{ord_tag}"
                rf_dir = _write_run_files(tmp_path / f"rf_{tag}", pair)
                readers: list[tuple[str, Path]] = [("run_files", rf_dir)]
                if allow_dbs:
                    dbs_dir = tmp_path / f"dbs_{tag}"
                    wr = DailyBarsStore(dbs_dir).write_records(
                        [
                            SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln)))
                            for i, ln in enumerate(pair)
                        ],
                        ingest_run_id="run",
                    )
                    assert wr["rejected"] == {}
                    readers.insert(0, ("daily_bars", dbs_dir))
                for rdr, rdir in readers:
                    for vtag, off_view in (
                        ("full", OfficialDaily.from_snapshot(rdir, reader=rdr)),
                        ("scoped", OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])),
                    ):
                        assert len(off_view.rows_for("2330", DAY)) == 2
                        if rdr == "run_files":
                            assert off_view.line_counts["parse_failed"] == 0
                            assert off_view.line_counts["missing_required_field"] == 0

                        st = _store(tmp_path / f"st_{tag}_{rdr}_{vtag}")
                        st.put_symbol_day("2330", DAY, base_bars)
                        r09 = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
                        assert r09.outcome == "pending_official"
                        assert r09.reason == "official_row_not_yet_available"
                        assert r09.official_available_at == exp_at
                        assert read_reconciled_rows(st, "2330", DAY) == []

                        q_st = _store(tmp_path / f"q_{tag}_{rdr}_{vtag}")
                        q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
                        assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
                        rm = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
                        assert rm.outcome == "pending_official"
                        assert rm.official_available_at == exp_at
                        assert read_reconciled_rows(q_st, "2330", DAY) == []

                        p_st = _store(tmp_path / f"p_{tag}_{rdr}_{vtag}")
                        p_st.put_symbol_day("2330", DAY, base_bars)
                        assert reconcile_symbol_day(p_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
                        p_rerun = reconcile_symbol_day(p_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
                        assert p_rerun.outcome == "pending_official"
                        assert p_rerun.unchanged is False
                        assert read_reconciled_rows(p_st, "2330", DAY) == []

                        rp_st = _store(tmp_path / f"rp_{tag}_{rdr}_{vtag}")
                        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
                        assert reconcile_symbol_day(rp_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
                        assert readmit_after_refetch(
                            rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000 - timedelta(minutes=15)
                        ).outcome == "pass"
                        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
                        assert rp_rerun.outcome == "pending_official"
                        assert rp_rerun.unchanged is False
                        assert read_reconciled_rows(rp_st, "2330", DAY) == []

                        if check_1200:
                            r12 = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_1200)
                            assert r12.outcome == "pass"
                            assert len(read_reconciled_rows(st, "2330", DAY)) == 271

                rep_min = tmp_path / f"rep_min_{tag}"
                _store(rep_min).put_symbol_day("2330", DAY, base_bars)
                before = _snapshot(tmp_path)
                rep = report.build_report(rep_min, rf_dir, None, 10, ["2330"])
                assert _snapshot(tmp_path) == before
                if check_1200:
                    assert rep["summary"]["outcome_counts"] == {"pass": 1}
                    ro_09 = reconcile_day(
                        _store(rep_min),
                        OfficialDaily.from_snapshot(rf_dir, reader="run_files"),
                        DAY,
                        CFG,
                        symbols=["2330"],
                        write=False,
                        clock=lambda: t_0900,
                    )
                    assert _snapshot(tmp_path) == before
                    assert len(ro_09) == 1 and ro_09[0].outcome == "pending_official"
                    assert ro_09[0].official_available_at == exp_at
                else:
                    assert rep["summary"]["outcome_counts"] == {"pending_official": 1}

    # 4. Positive legal same-market TWSE controls (solo with components and paired with a).
    vol = REGULAR + sum(CATS.values())
    b_pos_raw = _quote("2330.TWSE", market="TW", day="N/A", volume=vol, available_time=AVAIL)
    for pos_tag, pos_line in (
        ("outer_trade_date", _line(dict(b_pos_raw), trade_date=DAY)),
        ("norm_date", _line(dict(b_pos_raw), normalized_row={"date": DAY})),
    ):
        dbs_pos = tmp_path / f"pos_dbs_{pos_tag}"
        DailyBarsStore(dbs_pos).write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(pos_line)))],
            ingest_run_id="run",
        )
        (dbs_pos / "normalized" / "tw_price_daily_volume_components" / DAY).mkdir(parents=True, exist_ok=True)
        (dbs_pos / "normalized" / "tw_price_daily_volume_components" / DAY / "c.jsonl").write_text(
            "".join(json.dumps(c) + "\n" for c in _twse_components("2330")),
            encoding="utf-8",
        )
        rf_pos = _write_run_files(tmp_path / f"pos_rf_{pos_tag}", [pos_line], components=_twse_components("2330"))
        for rdr, rdir in (("daily_bars", dbs_pos), ("run_files", rf_pos)):
            off = OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])
            assert len(off.rows_for("2330", DAY)) == 1
            st = _store(tmp_path / f"pos_st_{pos_tag}_{rdr}")
            st.put_symbol_day("2330", DAY, base_bars)
            res = _run(st, off)
            assert res.outcome == "pass"
            assert res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
            assert len(read_reconciled_rows(st, "2330", DAY)) == 271

        b_pos_pair = _quote("2330.TWSE", market="TW", day="N/A", available_time=AVAIL)
        pair_pos = (
            _line(dict(b_pos_pair), trade_date=DAY)
            if pos_tag == "outer_trade_date"
            else _line(dict(b_pos_pair), normalized_row={"date": DAY})
        )
        off_pair = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / f"pos_pair_rf_{pos_tag}", [a, pair_pos]),
            reader="run_files",
            session_date=DAY,
            symbols=["2330"],
        )
        assert len(off_pair.rows_for("2330", DAY)) == 2
        st_pair = _store(tmp_path / f"pos_pair_st_{pos_tag}")
        st_pair.put_symbol_day("2330", DAY, base_bars)
        res_pair = _run(st_pair, off_pair)
        assert res_pair.outcome == "pass"
        assert len(res_pair.source_refs["official_rows"]) == 2
        assert len(read_reconciled_rows(st_pair, "2330", DAY)) == 271

    # 5. Real other-day, foreign-stock, no-valid-date, provisional, and not_traded guards.
    for od_tag, od_line in (
        ("other_day_outer", _line(_quote("2330.TWSE", market="TW", day="2026-11-09", volume=vol), trade_date=DAY)),
        ("other_day_norm", _line(_quote("2330.TWSE", market="TW", day="2026-11-09", volume=vol), normalized_row={"trade_date": DAY})),
        ("other_session_date", _line(_quote("2330.TWSE", market="TW", day="N/A", volume=vol, available_time=AVAIL), session_date="2026-11-09")),
        ("bad_session_date", _line(_quote("2330.TWSE", market="TW", day="N/A", volume=vol, available_time=AVAIL), session_date="not-a-date")),
        ("norm_other_session_date", _line(_quote("2330.TWSE", market="TW", day="N/A", volume=vol, available_time=AVAIL), normalized_row={"session_date": "2026-11-09"})),
    ):
        od_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / f"od_{od_tag}", [od_line], components=_twse_components("2330")),
            reader="run_files",
            session_date=DAY,
            symbols=["2330"],
        )
        assert od_off.rows_for("2330", DAY) == []

    for fg_tag, fg_line in (
        ("foreign_body", _line(_quote("6488.TWSE", market="TW", day="N/A", volume=vol, available_time=AVAIL), trade_date=DAY)),
        ("foreign_outer_sym", _line(_quote("2330.TWSE", market="TW", day="N/A", volume=vol, available_time=AVAIL), symbol="6488", trade_date=DAY)),
        ("foreign_norm", _line(_quote("2330.TWSE", market="TW", day="N/A", volume=vol, available_time=AVAIL), normalized_row={"symbol": "6488", "date": DAY})),
    ):
        fg_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / f"fg_{fg_tag}", [fg_line], components=_twse_components("2330")),
            reader="run_files",
            session_date=DAY,
            symbols=["2330"],
        )
        for row in fg_off.rows_for("2330", DAY):
            assert row.market is None
            assert row.market_claims == ()

    b_no_date = _quote("2330.TWSE", market="TW", day="N/A", volume=vol, available_time=AVAIL)
    b_td_na_only = {k: v for k, v in b_no_date.items() if k != "date"}
    b_td_na_only["trade_date"] = "N/A"
    for nd_tag, nd_line in (
        ("na_alone", _line(dict(b_no_date))),
        ("na_bad_td", _line(dict(b_no_date), trade_date="not-a-date")),
        ("na_session_only", _line(dict(b_no_date), session_date=DAY)),
        ("td_na_norm_date_no_outer", _line(dict(b_td_na_only), normalized_row={"date": DAY})),
    ):
        nd_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / f"nd_{nd_tag}", [nd_line]),
            reader="run_files",
            session_date=DAY,
            symbols=["2330"],
        )
        assert nd_off.rows_for("2330", DAY) == []

    for pv_tag, pv_line in (
        ("prov_td", _line(dict(b_no_date), trade_date=DAY, collector_close={"provisional": True, "official": False})),
        ("prov_norm", _line(dict(b_no_date), normalized_row={"date": DAY}, collector_close={"provisional": True, "official": False})),
    ):
        pv_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / f"pv_{pv_tag}", [pv_line]),
            reader="run_files",
            session_date=DAY,
            symbols=["2330"],
        )
        assert pv_off.rows_for("2330", DAY) == []
        assert pv_off.line_counts["provisional_non_official"] == 1

    b_not_traded = _quote("2330.TWSE", market="TW", day="N/A", trading_status="not_traded", available_time=AVAIL)
    for nt_tag, nt_line in (
        ("nt_td", _line(dict(b_not_traded), trade_date=DAY)),
        ("nt_norm", _line(dict(b_not_traded), normalized_row={"date": DAY})),
    ):
        nt_dbs = tmp_path / f"nt_dbs_{nt_tag}"
        nt_wr = DailyBarsStore(nt_dbs).write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(nt_line)))],
            ingest_run_id="run",
        )
        assert nt_wr["days_written"] == []
        assert nt_wr["rejected"].get("contradictory_status") == 1
        nt_rf = _write_run_files(tmp_path / f"nt_rf_{nt_tag}", [nt_line])
        nt_off = OfficialDaily.from_snapshot(nt_rf, reader="run_files", session_date=DAY, symbols=["2330"])
        assert nt_off.rows_for("2330", DAY) == []


def test_p1_1_unparseable_raw_date_bare_norm_symbol_preserves_body_market_128_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    avail = f"{DAY}T06:30:00Z"
    a = _line(_quote("2330.TWSE", market="TW"))
    b = _quote("2330.TPEX", market="TW", day="N/A", available_time=avail)
    b_higher_na = _quote("2330.TPEX", market="TW", trade_date="N/A", available_time=avail)

    # 1. Exact Codex repros (normalized_row.symbol in {'2330', '2330.TW'}, norm date vs outer trade_date,
    #    plus body with valid date + higher trade_date='N/A') in BOTH orders across all 3 entry points.
    repro_cases: list[tuple[str, str]] = []
    for norm_sym in ("2330", "2330.TW"):
        sym_tag = norm_sym.replace(".", "_")
        repro_cases.append(
            (f"norm_date_{sym_tag}", _line(dict(b), normalized_row={"symbol": norm_sym, "date": DAY}))
        )
        repro_cases.append(
            (f"outer_td_{sym_tag}", _line(dict(b), normalized_row={"symbol": norm_sym}, trade_date=DAY))
        )
        repro_cases.append(
            (
                f"higher_td_na_{sym_tag}",
                _line(dict(b_higher_na), normalized_row={"symbol": norm_sym}, trade_date=DAY),
            )
        )

    for case_tag, b_line in repro_cases:
        for ord_tag, pair in (("twse_first", [a, b_line]), ("tpex_first", [b_line, a])):
            tag = f"{case_tag}_{ord_tag}"
            dbs_dir = tmp_path / f"dbs_{tag}"
            wr = DailyBarsStore(dbs_dir).write_records(
                [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(pair)],
                ingest_run_id="run",
            )
            assert wr["rejected"] == {}
            assert wr["rows"] == 2
            db_view = OfficialDaily.from_snapshot(dbs_dir, reader="daily_bars", session_date=DAY, symbols=["2330"])
            db_rows = db_view.rows_for("2330", DAY)
            assert len(db_rows) == 2
            assert sorted(r.market or "" for r in db_rows) == ["", "TWSE"]

            rf_dir = _write_run_files(tmp_path / f"rf_{tag}", pair)
            expected_order = ["TWSE", "TPEX"] if ord_tag == "twse_first" else ["TPEX", "TWSE"]
            for rf_view in (
                OfficialDaily.from_snapshot(rf_dir, reader="run_files"),
                OfficialDaily.from_snapshot(rf_dir, reader="run_files", session_date=DAY, symbols=["2330"]),
            ):
                assert rf_view.line_counts["parse_failed"] == 0
                assert rf_view.line_counts["missing_required_field"] == 0
                rf_rows = rf_view.rows_for("2330", DAY)
                assert len(rf_rows) == 2
                assert [r.market for r in rf_rows] == expected_order
                assert [r.market_claims for r in rf_rows] == [(m,) for m in expected_order]

            _assert_conflict_all_paths(
                tmp_path / f"all_{tag}",
                monkeypatch,
                pair,
                expected_reason="conflicting_official_markets",
                expected_markets=["TPEX", "TWSE"],
                clean_line=a,
            )

    # 2. Full 128-case matrix: 4 raw date keys x 4 outer date keys x dict/JSON x both orders x {'2330', '2330.TW'}.
    raw_keys = ("trade_date", "as_of_date", "date", "event_time")
    outer_keys = ("trade_date", "as_of_date", "date", "event_time")
    dbs_checker = DailyBarsStore(tmp_path / "dbs_extract_only")
    heavy_slices: set[tuple[str, str, str, str]] = {
        ("trade_date", "trade_date", "dict", "2330"),
        ("as_of_date", "as_of_date", "json", "2330.TW"),
        ("date", "event_time", "dict", "2330.TW"),
        ("event_time", "date", "json", "2330"),
    }
    combo_count = 0
    for norm_sym in ("2330", "2330.TW"):
        for r_key in raw_keys:
            for o_key in outer_keys:
                outer_val = f"{DAY}T06:30:00Z" if o_key == "event_time" else DAY
                for enc_tag in ("dict", "json"):
                    for ord_tag in ("twse_first", "tpex_first"):
                        combo_count += 1
                        raw_q = _quote("2330.TPEX", market="TW", available_time=avail)
                        raw_q.pop("date")
                        raw_q[r_key] = "N/A"
                        raw_payload: Any = json.dumps(raw_q) if enc_tag == "json" else dict(raw_q)
                        b_combo = _line(raw_payload, normalized_row={"symbol": norm_sym}, **{o_key: outer_val})
                        pair = [a, b_combo] if ord_tag == "twse_first" else [b_combo, a]
                        expected_order = ["TWSE", "TPEX"] if ord_tag == "twse_first" else ["TPEX", "TWSE"]
                        expected_hashes = {hashlib.sha256(ln.encode("utf-8")).hexdigest() for ln in pair}

                        extracted, rejected, _ = dbs_checker.extract_rows(
                            [
                                SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln)))
                                for i, ln in enumerate(pair)
                            ],
                            ingest_run_id="run",
                        )
                        assert rejected == {}
                        assert len(extracted) == 2
                        assert {r["trade_date"] for r in extracted} == {DAY}
                        assert {r["symbol"] for r in extracted} == {"2330.TWSE", norm_sym}

                        tag = f"m128_{norm_sym.replace('.', '_')}_{r_key}_{o_key}_{enc_tag}_{ord_tag}"
                        rf_dir = _write_run_files(tmp_path / f"rf_{tag}", pair)
                        for rf_view in (
                            OfficialDaily.from_snapshot(rf_dir, reader="run_files"),
                            OfficialDaily.from_snapshot(rf_dir, reader="run_files", session_date=DAY, symbols=["2330"]),
                        ):
                            assert rf_view.line_counts["parse_failed"] == 0
                            assert rf_view.line_counts["missing_required_field"] == 0
                            rf_rows = rf_view.rows_for("2330", DAY)
                            assert len(rf_rows) == 2
                            assert [r.market for r in rf_rows] == expected_order
                            assert [r.market_claims for r in rf_rows] == [(m,) for m in expected_order]
                            assert {r.ref["line_sha256"] for r in rf_rows} == expected_hashes

                        if (r_key, o_key, enc_tag, norm_sym) in heavy_slices:
                            _assert_conflict_all_paths(
                                tmp_path / f"all_{tag}",
                                monkeypatch,
                                pair,
                                expected_reason="conflicting_official_markets",
                                expected_markets=["TPEX", "TWSE"],
                                clean_line=a,
                            )
    assert combo_count == 128

    # 3. Real other-day, foreign-symbol guards, and same-market positive control.
    vol = REGULAR + sum(CATS.values())
    base_bars = _bars()
    for g_tag, g_line in (
        ("other_day_body", _line(_quote("2330.TWSE", market="TW", day="2026-11-09", volume=vol, available_time=avail), normalized_row={"symbol": "2330", "date": DAY})),
        ("next_day_event_body", _line(_quote("2330.TWSE", market="TW", day="2026-11-11", volume=vol, event_time="2026-11-11T06:30:00Z", available_time=avail), normalized_row={"symbol": "2330", "date": DAY})),
        ("next_day_event_only_body", _line({k: v for k, v in _quote("2330.TWSE", market="TW", volume=vol, event_time="2026-11-11T06:30:00Z").items() if k != "date"}, normalized_row={"symbol": "2330", "date": DAY})),
        ("foreign_body", _line(_quote("6488.TWSE", market="TW", day="N/A", volume=vol, available_time=avail), normalized_row={"symbol": "2330", "date": DAY})),
    ):
        g_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / f"g_{g_tag}", [g_line], components=_twse_components("2330")),
            reader="run_files",
            session_date=DAY,
            symbols=["2330"],
        )
        for row in g_off.rows_for("2330", DAY):
            assert row.market is None
            assert row.market_claims == ()
        g_st = _store(tmp_path / f"g_st_{g_tag}")
        g_st.put_symbol_day("2330", DAY, base_bars)
        g_res = _run(g_st, g_off)
        assert g_res.outcome != "pass"
        if g_res.outcome == "pending_official":
            assert g_res.reason == "official_partition_not_available"
        assert read_reconciled_rows(g_st, "2330", DAY) == []

    b_twse_ctrl = _quote("2330.TWSE", market="TW", day="N/A", available_time=avail)
    pos_pair = [a, _line(dict(b_twse_ctrl), normalized_row={"symbol": "2330", "date": DAY})]
    pos_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "pos_ctrl", pos_pair),
        reader="run_files",
        session_date=DAY,
        symbols=["2330"],
    )
    assert [r.market for r in pos_off.rows_for("2330", DAY)] == ["TWSE", "TWSE"]
    pos_st = _store(tmp_path / "pos_ctrl_st")
    pos_st.put_symbol_day("2330", DAY, base_bars)
    pos_res = _run(pos_st, pos_off)
    assert pos_res.outcome == "pass"
    assert len(read_reconciled_rows(pos_st, "2330", DAY)) == 271


def test_p1_2_not_traded_after_unparseable_date_fallback_rejected_all_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    avail = f"{DAY}T06:30:00Z"
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    base_bars = _bars()
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    clean_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "clean", [_line(_quote("2330.TWSE"))]), reader="run_files")

    b_base = _quote("2330.TPEX", market="TW", day="N/A", available_time=avail)
    n = dict(b_base, trading_status="not_traded")

    nt_cases: list[tuple[str, str]] = [
        ("norm_outer_td", _line(None, normalized_row=dict(n), trade_date=DAY)),
        ("norm_outer_as_of", _line(None, normalized_row=dict(n), as_of_date=DAY)),
        ("norm_outer_date", _line(None, normalized_row=dict(n), date=DAY)),
        ("norm_outer_evt", _line(None, normalized_row=dict(n), event_time=avail)),
        ("body_date_td_na_outer_td", _line(dict(n, date=DAY, trade_date="N/A"), trade_date=DAY)),
        ("body_date_td_na_no_outer", _line(dict(n, date=DAY, trade_date="N/A"))),
        ("body_date_as_of_na_outer_td", _line(dict(n, date=DAY, as_of_date="N/A"), trade_date=DAY)),
        ("body_json_date_td_na_outer_td", _line(json.dumps(dict(n, date=DAY, trade_date="N/A")), trade_date=DAY)),
        ("norm_date_td_na_outer_td", _line(None, normalized_row=dict(n, date=DAY, trade_date="N/A"), trade_date=DAY)),
        ("norm_nt_full_traded_meta", _line(None, normalized_row=dict(n), **_quote("2330.TPEX", market="TW", day=DAY))),
        ("body_nt_other_td_outer_td", _line(dict(n, date=DAY, trade_date="2026-11-09"), trade_date=DAY)),
        ("body_nt_norm_bare_date", _line(dict(n), normalized_row={"symbol": "2330", "date": DAY})),
        ("body_nt_norm_bare_outer_td", _line(dict(n), normalized_row={"symbol": "2330"}, trade_date=DAY)),
    ]
    heavy_cases = {
        "norm_outer_td",
        "body_date_td_na_outer_td",
        "body_json_date_td_na_outer_td",
        "norm_nt_full_traded_meta",
        "body_nt_other_td_outer_td",
        "body_nt_norm_bare_date",
    }

    for tag, nt_line in nt_cases:
        dbs_dir = tmp_path / f"dbs_{tag}"
        wr = DailyBarsStore(dbs_dir).write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(nt_line)))],
            ingest_run_id="run",
        )
        assert wr["days_written"] == []
        expected_dbs_reject = "no_trade_date" if tag == "body_date_td_na_no_outer" else "contradictory_status"
        assert wr["rejected"].get(expected_dbs_reject) == 1

        rf_dir = _write_run_files(tmp_path / f"rf_{tag}", [nt_line])
        rf_full = OfficialDaily.from_snapshot(rf_dir, reader="run_files")
        rf_scoped = OfficialDaily.from_snapshot(rf_dir, reader="run_files", session_date=DAY, symbols=["2330"])
        assert rf_full.rows_for("2330", DAY) == []
        assert rf_scoped.rows_for("2330", DAY) == []

        if tag in heavy_cases:
            rep_min = tmp_path / f"rep_min_{tag}"
            _store(rep_min).put_symbol_day("2330", DAY, base_bars)
            before = _snapshot(tmp_path)
            rep = report.build_report(rep_min, rf_dir, None, 10, ["2330"])
            assert _snapshot(tmp_path) == before
            assert "pass" not in rep["summary"]["outcome_counts"]

            for vtag, off_view in (("full", rf_full), ("scoped", rf_scoped)):
                st = _store(tmp_path / f"st_{tag}_{vtag}")
                st.put_symbol_day("2330", DAY, base_bars)
                res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
                assert res.outcome in ("no_official_row", "pending_official")
                assert read_reconciled_rows(st, "2330", DAY) == []

                q_st = _store(tmp_path / f"q_{tag}_{vtag}")
                q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
                assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
                rm = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
                assert rm.outcome in ("no_official_row", "pending_official")
                assert read_reconciled_rows(q_st, "2330", DAY) == []

            p_st = _store(tmp_path / f"p_{tag}")
            p_st.put_symbol_day("2330", DAY, base_bars)
            assert reconcile_symbol_day(p_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
            rerun = reconcile_symbol_day(p_st, rf_scoped, "2330", DAY, CFG, clock=lambda: t_1000)
            assert rerun.outcome in ("no_official_row", "pending_official") and rerun.unchanged is False
            assert read_reconciled_rows(p_st, "2330", DAY) == []

    # Positive precedence & isolation controls (traded overrides lower not_traded; foreign/other-day not_traded isolated).
    b_twse_na = _quote("2330.TWSE", market="TW", day="N/A", available_time=avail)
    pos_controls: list[tuple[str, bool, str]] = [
        ("norm_traded_over_meta_nt", True, _line(None, normalized_row=dict(b_twse_na, trading_status="traded"), trade_date=DAY, trading_status="not_traded")),
        ("body_traded_over_meta_nt", True, _line(dict(b_twse_na, date=DAY, trade_date="N/A", trading_status="traded"), trade_date=DAY, trading_status="not_traded")),
        ("norm_traded_over_body_nt", True, _line(dict(b_twse_na, date=DAY, trade_date="N/A", trading_status="not_traded"), normalized_row={"trading_status": "traded", "trade_date": DAY})),
        ("other_day_norm_nt", False, _line(dict(b_twse_na, date=DAY, trade_date="N/A"), normalized_row={"date": "2026-11-09", "trading_status": "not_traded"}, trade_date=DAY)),
        ("foreign_sym_norm_nt", False, _line(dict(b_twse_na, date=DAY, trade_date="N/A"), normalized_row={"symbol": "6488", "date": "N/A", "trading_status": "not_traded"}, trade_date=DAY)),
    ]
    for p_tag, check_dbs, p_line in pos_controls:
        rf = _write_run_files(tmp_path / f"pos_rf_{p_tag}", [p_line])
        readers: list[tuple[str, Path]] = [("run_files", rf)]
        if check_dbs:
            dbs = tmp_path / f"pos_dbs_{p_tag}"
            wr = DailyBarsStore(dbs).write_records(
                [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(p_line)))],
                ingest_run_id="run",
            )
            assert wr["rejected"] == {}
            assert wr["rows"] == 1
            readers.insert(0, ("daily_bars", dbs))
        for rdr, rdir in readers:
            off = OfficialDaily.from_snapshot(rdir, reader=rdr, session_date=DAY, symbols=["2330"])
            st = _store(tmp_path / f"pos_st_{p_tag}_{rdr}")
            st.put_symbol_day("2330", DAY, base_bars)
            assert _run(st, off).outcome == "pass"
            assert len(read_reconciled_rows(st, "2330", DAY)) == 271


def _assert_merged_pair_cross_path(
    root: Path,
    tag: str,
    lines: list[str],
    expected_outcome: str,
    expected_reason: str,
    *,
    expected_markets: list[str] | None = None,
    expected_avail: str | None = None,
    check_daily_bars: bool = True,
    later_pass_clock: datetime | None = None,
    line_a: str | None = None,
) -> None:
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    base_bars = _bars()
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    clean_a = line_a if line_a is not None else _line(_quote("2330.TWSE", market="TW"))
    clean_off = OfficialDaily.from_snapshot(_write_run_files(root / f"clean_{tag}", [clean_a]), reader="run_files")
    expected_hashes = {hashlib.sha256(ln.encode("utf-8")).hexdigest() for ln in lines}
    expected_bars = 271 if expected_outcome == "pass" else 0

    if check_daily_bars:
        dbs_dir = root / f"dbs_{tag}"
        wr = DailyBarsStore(dbs_dir).write_records(
            [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(lines)],
            ingest_run_id="run",
        )
        assert wr["rejected"] == {}
        assert wr["days_written"] == [DAY]
        db_off = OfficialDaily.from_snapshot(dbs_dir, reader="daily_bars", session_date=DAY, symbols=["2330"])
        db_st = _store(root / f"db_st_{tag}")
        db_st.put_symbol_day("2330", DAY, base_bars)
        db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
        assert db_res.outcome == expected_outcome
        assert db_res.reason == expected_reason
        if expected_markets is not None:
            assert db_res.official["markets"] == expected_markets
        if expected_avail is not None:
            assert db_res.official_available_at == expected_avail
        assert len(read_reconciled_rows(db_st, "2330", DAY)) == expected_bars
        if later_pass_clock is not None:
            db_late = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: later_pass_clock)
            assert db_late.outcome == "pass"
            assert len(read_reconciled_rows(db_st, "2330", DAY)) == 271

    rf_dir = _write_run_files(root / f"rf_{tag}", lines)
    rep_min = root / f"rep_min_{tag}"
    _store(rep_min).put_symbol_day("2330", DAY, base_bars)
    before = _snapshot(rf_dir), _snapshot(rep_min)
    rep = report.build_report(rep_min, rf_dir, None, 10, ["2330"])
    assert (_snapshot(rf_dir), _snapshot(rep_min)) == before
    expected_report_outcome = "pass" if later_pass_clock is not None else expected_outcome
    assert rep["summary"]["outcome_counts"] == {expected_report_outcome: 1}
    if expected_report_outcome == "official_row_conflict":
        assert rep["non_pass"][0]["reason"] == expected_reason

    rf_full = OfficialDaily.from_snapshot(rf_dir, reader="run_files")
    rf_scoped = OfficialDaily.from_snapshot(rf_dir, reader="run_files", session_date=DAY, symbols=["2330"])
    assert rf_full.line_counts is not None
    assert rf_full.line_counts["missing_required_field"] == 0
    for vtag, off_view in (("full", rf_full), ("scoped", rf_scoped)):
        st = _store(root / f"rf_st_{tag}_{vtag}")
        st.put_symbol_day("2330", DAY, base_bars)
        res = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == expected_outcome
        assert res.reason == expected_reason
        if expected_markets is not None:
            assert res.official["markets"] == expected_markets
        if expected_avail is not None:
            assert res.official_available_at == expected_avail
        assert len(read_reconciled_rows(st, "2330", DAY)) == expected_bars
        if expected_outcome == "pass":
            assert {r["line_sha256"] for r in res.source_refs["official_rows"]} == expected_hashes
        if later_pass_clock is not None:
            late = reconcile_symbol_day(st, off_view, "2330", DAY, CFG, clock=lambda: later_pass_clock)
            assert late.outcome == "pass"
            assert len(read_reconciled_rows(st, "2330", DAY)) == 271

        q_st = _store(root / f"q_st_{tag}_{vtag}")
        q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
        rm = readmit_after_refetch(q_st, off_view, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == expected_outcome
        assert rm.reason == expected_reason
        assert len(read_reconciled_rows(q_st, "2330", DAY)) == expected_bars

        p_st = _store(root / f"p_st_{tag}_{vtag}")
        p_st.put_symbol_day("2330", DAY, base_bars)
        assert reconcile_symbol_day(p_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
        rerun = reconcile_symbol_day(p_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rerun.outcome == expected_outcome
        assert rerun.unchanged is False
        assert len(read_reconciled_rows(p_st, "2330", DAY)) == expected_bars

        rp_st = _store(root / f"rp_st_{tag}_{vtag}")
        rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert reconcile_symbol_day(rp_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
        assert readmit_after_refetch(
            rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_0900 + timedelta(minutes=45)
        ).outcome == "pass"
        rp_rerun = reconcile_symbol_day(rp_st, off_view, "2330", DAY, CFG, clock=lambda: t_1000)
        assert rp_rerun.outcome == expected_outcome
        assert rp_rerun.unchanged is False
        assert len(read_reconciled_rows(rp_st, "2330", DAY)) == expected_bars
        if expected_outcome == "official_row_conflict":
            expected_refs = {
                (f"{DAY}/a.jsonl", i, hashlib.sha256(line.encode()).hexdigest())
                for i, line in enumerate(lines, 1)
            }
            for result in (res, rm, rerun, rp_rerun):
                assert {
                    (ref["path"], ref["line"], ref["line_sha256"])
                    for ref in result.source_refs["official"]
                } == expected_refs


def test_p1_merged_date_precedence_unparseable_lower_norm_date_repro(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex P1-1: body explicit trade_date wins over lower-precedence unparseable norm date under outer event_time."""
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    line_a = _line(_quote("2330.TWSE", market="TW"))
    evt_next = "2026-11-11T06:30:00Z"

    # 1. Exact repro in both orders across daily_bars & run_files (full, scoped, report, initial, readmit, reruns).
    b_td = _quote("2330", market="TW")
    b_td["trade_date"] = b_td.pop("date")
    line_b = _line(json.dumps(b_td), normalized_row={"symbol": "2330.TPEX", "date": "N/A"}, event_time=evt_next)
    for order, pair in (("twse_first", [line_a, line_b]), ("tpex_first", [line_b, line_a])):
        _assert_merged_pair_cross_path(
            tmp_path,
            f"case1_{order}",
            pair,
            "official_row_conflict",
            "conflicting_official_markets",
            expected_markets=["TPEX", "TWSE"],
            line_a=line_a,
        )

    # 2. Same-market 2330.TWSE controls (clean pass, close=130, volume=555, available_time 2099 / 11:00Z / malformed, not_traded).
    ctrl_specs: list[tuple[str, dict[str, object], str, str, str | None, bool, datetime | None]] = [
        ("clean", {"symbol": "2330.TWSE", "date": "N/A"}, "pass", "", f"{DAY}T06:30:00Z", True, None),
        ("close_130", {"symbol": "2330.TWSE", "date": "N/A", "close": 130}, "official_row_conflict", "conflicting_official_rows", None, False, None),
        ("vol_555", {"symbol": "2330.TWSE", "date": "N/A", "volume": 555}, "official_row_conflict", "conflicting_official_rows", None, False, None),
        ("avail_2099", {"symbol": "2330.TWSE", "date": "N/A", "available_time": "2099-01-01T06:30:00Z"}, "pending_official", "official_row_not_yet_available", "2099-01-01T06:30:00Z", True, None),
        ("avail_1100", {"symbol": "2330.TWSE", "date": "N/A", "available_time": f"{DAY}T11:00:00Z"}, "pending_official", "official_row_not_yet_available", f"{DAY}T11:00:00Z", True, datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)),
        ("avail_bad", {"symbol": "2330.TWSE", "date": "N/A", "available_time": "not-a-ts"}, "pending_official", "official_row_not_yet_available", None, False, None),
    ]
    line_a_bare = _line(_quote("2330", market="TW"))
    for ctag, norm_patch, exp_out, exp_reason, exp_avail, chk_db, late_clk in ctrl_specs:
        c_line = _line(json.dumps(b_td), normalized_row=norm_patch, event_time=evt_next)
        for order, pair in (("twse_first", [line_a, c_line]), ("ctrl_first", [c_line, line_a])):
            _assert_merged_pair_cross_path(
                tmp_path,
                f"c1_{ctag}_{order}",
                pair,
                exp_out,
                exp_reason,
                expected_avail=exp_avail,
                check_daily_bars=chk_db,
                later_pass_clock=late_clk,
                line_a=line_a,
            )
            if ctag in ("close_130", "vol_555"):
                if ctag == "close_130":
                    dup_wr = DailyBarsStore(tmp_path / f"c1_dup_{ctag}_{order}").write_records(
                        [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(pair)],
                        ingest_run_id="run",
                    )
                    assert dup_wr["rejected"].get("conflicting_duplicate") == 1
                bare_pair = [line_a_bare, c_line] if order == "twse_first" else [c_line, line_a_bare]
                _assert_merged_pair_cross_path(
                    tmp_path,
                    f"c1_bare_{ctag}_{order}",
                    bare_pair,
                    exp_out,
                    exp_reason,
                    check_daily_bars=True,
                    line_a=line_a_bare,
                )

    nt_line = _line(json.dumps(b_td), normalized_row={"symbol": "2330.TWSE", "date": "N/A", "trading_status": "not_traded"}, event_time=evt_next)
    wr_nt = DailyBarsStore(tmp_path / "c1_nt_dbs").write_records(
        [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(nt_line)))],
        ingest_run_id="run",
    )
    assert wr_nt["days_written"] == [] and wr_nt["rejected"].get("contradictory_status") == 1
    nt_rf = _write_run_files(tmp_path / "c1_nt_rf", [nt_line])
    assert OfficialDaily.from_snapshot(nt_rf, reader="run_files").rows_for("2330", DAY) == []

    # 3. Precedence rotations: (trade_date, as_of_date="N/A"), (as_of_date, date="N/A"), (date, event_time="N/A"),
    #    complete norm _quote("2330.TPEX", day="N/A") + body.trade_date=DAY, and reverse (body.date="N/A", norm.trade_date=DAY).
    rot_cases: list[tuple[str, str]] = []
    b_as_of = _quote("2330", market="TW")
    b_as_of["as_of_date"] = b_as_of.pop("date")
    b_full_norm = _quote("2330.TPEX", market="TW", day="N/A")
    b_na_body = _quote("2330", market="TW", day="N/A")
    rot_cases.extend([
        ("td_vs_asof_na", _line(json.dumps(b_td), normalized_row={"symbol": "2330.TPEX", "as_of_date": "N/A"}, event_time=evt_next)),
        ("asof_vs_date_na", _line(json.dumps(b_as_of), normalized_row={"symbol": "2330.TPEX", "date": "N/A"}, event_time=evt_next)),
        ("date_vs_evt_na", _line(json.dumps(_quote("2330", market="TW")), normalized_row={"symbol": "2330.TPEX", "event_time": "N/A"}, event_time=evt_next)),
        ("complete_norm_na", _line(json.dumps(b_td), normalized_row=b_full_norm, event_time=evt_next)),
        ("rev_body_na_norm_td", _line(json.dumps(b_na_body), normalized_row={"symbol": "2330.TPEX", "trade_date": DAY}, event_time=evt_next)),
    ])
    for rtag, rline in rot_cases:
        for order, pair in (("twse_first", [line_a, rline]), ("tpex_first", [rline, line_a])):
            _assert_merged_pair_cross_path(
                tmp_path,
                f"rot_{rtag}_{order}",
                pair,
                "official_row_conflict",
                "conflicting_official_markets",
                expected_markets=["TPEX", "TWSE"],
                line_a=line_a,
            )


def test_p1_merged_body_event_time_meta_volume_partial_norm_repro(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex P1-2: body.event_time=DAY + outer meta.volume + partial norm survives outer next-day event_time."""
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    line_a = _line(_quote("2330.TWSE", market="TW"))
    evt_next = "2026-11-11T06:30:00Z"

    # 1. Exact repro: body=_quote("2330.TPEX", market="TW") without date, body.event_time=DAY, volume in outer meta, norm={"open": 100}.
    b_evt = _quote("2330.TPEX", market="TW")
    del b_evt["date"]
    b_evt["event_time"] = f"{DAY}T06:30:00Z"
    vol = b_evt.pop("volume")
    line_b = _line(json.dumps(b_evt), normalized_row={"open": 100}, volume=vol, event_time=evt_next)

    # Additional shapes: complete body.event_time=DAY + norm={"symbol": "2330.TPEX"}, and body.date="N/A" cleared by norm.date=None.
    b_full_evt = _quote("2330", market="TW")
    del b_full_evt["date"]
    b_full_evt["event_time"] = f"{DAY}T06:30:00Z"
    line_b_full = _line(json.dumps(b_full_evt), normalized_row={"symbol": "2330.TPEX"}, event_time=evt_next)
    b_na_evt = dict(b_evt, date="N/A")
    line_b_cleared = _line(json.dumps(b_na_evt), normalized_row={"open": 100, "date": None}, volume=vol, event_time=evt_next)

    for stag, sline in (("exact", line_b), ("complete_body_evt", line_b_full), ("cleared_na", line_b_cleared)):
        for order, pair in (("twse_first", [line_a, sline]), ("tpex_first", [sline, line_a])):
            _assert_merged_pair_cross_path(
                tmp_path,
                f"case2_{stag}_{order}",
                pair,
                "official_row_conflict",
                "conflicting_official_markets",
                expected_markets=["TPEX", "TWSE"],
                line_a=line_a,
            )

    # 2. Same-market 2330.TWSE controls for Case 2.
    b_twse = _quote("2330.TWSE", market="TW")
    del b_twse["date"]
    b_twse["event_time"] = f"{DAY}T06:30:00Z"
    twse_vol = b_twse.pop("volume")
    b_twse_no_at = {k: v for k, v in b_twse.items() if k != "available_time"}

    c2_ctrls: list[tuple[str, dict[str, object], dict[str, object], dict[str, object], str, str, str | None, bool, datetime | None]] = [
        ("clean", b_twse, {"open": 100}, {"volume": twse_vol, "event_time": evt_next}, "pass", "", f"{DAY}T06:30:00Z", True, None),
        ("norm_close_130", b_twse, {"open": 100, "close": 130}, {"volume": twse_vol, "event_time": evt_next}, "official_row_conflict", "conflicting_official_rows", None, False, None),
        ("meta_vol_555", b_twse, {"open": 100}, {"volume": 555, "event_time": evt_next}, "official_row_conflict", "conflicting_official_rows", None, False, None),
        ("norm_vol_555", b_twse, {"open": 100, "volume": 555}, {"volume": twse_vol, "event_time": evt_next}, "official_row_conflict", "conflicting_official_rows", None, False, None),
        ("norm_avail_2099", b_twse, {"open": 100, "available_time": "2099-01-01T06:30:00Z"}, {"volume": twse_vol, "event_time": evt_next}, "pending_official", "official_row_not_yet_available", "2099-01-01T06:30:00Z", True, None),
        ("meta_avail_2099", b_twse_no_at, {"open": 100}, {"volume": twse_vol, "available_time": "2099-01-01T06:30:00Z", "event_time": evt_next}, "pending_official", "official_row_not_yet_available", "2099-01-01T06:30:00Z", True, None),
        ("meta_avail_1100", b_twse_no_at, {"open": 100}, {"volume": twse_vol, "available_time": f"{DAY}T11:00:00Z", "event_time": evt_next}, "pending_official", "official_row_not_yet_available", f"{DAY}T11:00:00Z", True, datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)),
    ]
    line_a_bare = _line(_quote("2330", market="TW"))
    for ctag, b_dict, norm_d, meta_kw, exp_out, exp_reason, exp_avail, chk_db, late_clk in c2_ctrls:
        c_line = _line(json.dumps(b_dict), normalized_row=norm_d, **meta_kw)
        for order, pair in (("twse_first", [line_a, c_line]), ("ctrl_first", [c_line, line_a])):
            _assert_merged_pair_cross_path(
                tmp_path,
                f"c2_{ctag}_{order}",
                pair,
                exp_out,
                exp_reason,
                expected_avail=exp_avail,
                check_daily_bars=chk_db,
                later_pass_clock=late_clk,
                line_a=line_a,
            )
            if ctag in ("norm_close_130", "meta_vol_555", "norm_vol_555"):
                if ctag == "norm_close_130":
                    dup_wr = DailyBarsStore(tmp_path / f"c2_dup_{ctag}_{order}").write_records(
                        [SimpleNamespace(source_id=f"s-{i}", metadata=effective_metadata(json.loads(ln))) for i, ln in enumerate(pair)],
                        ingest_run_id="run",
                    )
                    assert dup_wr["rejected"].get("conflicting_duplicate") == 1
                bare_pair = [line_a_bare, c_line] if order == "twse_first" else [c_line, line_a_bare]
                _assert_merged_pair_cross_path(
                    tmp_path,
                    f"c2_bare_{ctag}_{order}",
                    bare_pair,
                    exp_out,
                    exp_reason,
                    check_daily_bars=True,
                    line_a=line_a_bare,
                )

    for nt_tag, norm_d, meta_kw in (
        ("norm_nt", {"open": 100, "trading_status": "not_traded"}, {"volume": twse_vol, "event_time": evt_next}),
        ("meta_nt", {"open": 100}, {"volume": twse_vol, "trading_status": "not_traded", "event_time": evt_next}),
    ):
        nt_line = _line(json.dumps(b_twse), normalized_row=norm_d, **meta_kw)
        wr_nt = DailyBarsStore(tmp_path / f"c2_nt_dbs_{nt_tag}").write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(nt_line)))],
            ingest_run_id="run",
        )
        assert wr_nt["days_written"] == [] and wr_nt["rejected"].get("contradictory_status") == 1
        nt_rf = _write_run_files(tmp_path / f"c2_nt_rf_{nt_tag}", [nt_line])
        assert OfficialDaily.from_snapshot(nt_rf, reader="run_files").rows_for("2330", DAY) == []


def test_p1_merged_date_precedence_isolation_and_no_borrow_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit other-day, higher-precedence N/A override, bare-body no-borrow, and foreign-symbol guards hold."""
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    line_a = _line(_quote("2330.TWSE", market="TW"))
    evt_next = "2026-11-11T06:30:00Z"
    base_bars = _bars()

    # 1. Higher-or-equal-precedence unparseable norm date routes to outer event_time (2026-11-11), never DAY.
    b_date = _quote("2330", market="TW")
    b_evt_only = _quote("2330", market="TW")
    del b_evt_only["date"]
    b_evt_only["event_time"] = f"{DAY}T06:30:00Z"
    for htag, hb, hnorm in (
        ("date_vs_norm_td_na", b_date, {"symbol": "2330.TPEX", "trade_date": "N/A"}),
        ("date_vs_norm_date_na", b_date, {"symbol": "2330.TPEX", "date": "N/A"}),
        ("evt_vs_norm_date_na", b_evt_only, {"symbol": "2330.TPEX", "date": "N/A"}),
    ):
        hline = _line(json.dumps(hb), normalized_row=hnorm, event_time=evt_next)
        wr = DailyBarsStore(tmp_path / f"h_dbs_{htag}").write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(hline)))],
            ingest_run_id="run",
        )
        assert wr["days_written"] == ["2026-11-11"]
        hoff = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"h_rf_{htag}", [line_a, hline]), reader="run_files")
        day_rows = hoff.rows_for("2330", DAY)
        assert "TWSE" in [r.market for r in day_rows]
        assert all("TPEX" not in r.market_claims for r in day_rows)

    # 2. Explicit parsed other-day norm.date / mismatched norm.session_date stays isolated from DAY.
    b_td = _quote("2330", market="TW")
    b_td["trade_date"] = b_td.pop("date")
    for itag, inorm in (
        ("norm_other_date", {"symbol": "2330.TPEX", "date": "2026-11-09"}),
        ("norm_other_session", {"symbol": "2330.TPEX", "date": "N/A", "session_date": "2026-11-09"}),
    ):
        iline = _line(json.dumps(b_td), normalized_row=inorm, event_time=evt_next)
        ioff = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"iso_rf_{itag}", [line_a, iline]), reader="run_files")
        st = _store(tmp_path / f"iso_st_{itag}")
        st.put_symbol_day("2330", DAY, base_bars)
        res = _run(st, ioff)
        assert res.outcome == "pass"
        assert len(read_reconciled_rows(st, "2330", DAY)) == 271

    # 3. Explicit other-day outer metadata isolated for Case 1 (no TPEX borrow) and Case 2 (no outer volume borrow).
    #    Unparseable outer date ('not-a-date') still blocks outer volume borrow in Case 2, while Case 1's
    #    self-sufficient inner body + normalized_row retains TPEX conflict matching DailyBarsStore.
    b_tpex_no_vol = _quote("2330.TPEX", market="TW")
    del b_tpex_no_vol["date"]
    b_tpex_no_vol["event_time"] = f"{DAY}T06:30:00Z"
    vol = b_tpex_no_vol.pop("volume")
    for mtag, meta_kw in (
        ("meta_date", {"date": "2026-11-09"}),
        ("meta_td", {"trade_date": "2026-11-09"}),
        ("meta_asof", {"as_of_date": "2026-11-09"}),
        ("meta_sess", {"session_date": "2026-11-09"}),
        ("meta_bad", {"date": "not-a-date"}),
    ):
        m1 = _line(json.dumps(b_td), normalized_row={"symbol": "2330.TPEX", "date": "N/A"}, **meta_kw)
        m1_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"m1_{mtag}", [line_a, m1]), reader="run_files")
        if mtag == "meta_bad":
            assert any("TPEX" in r.market_claims for r in m1_off.rows_for("2330", DAY))
            m1_st = _store(tmp_path / f"m1_st_{mtag}")
            m1_st.put_symbol_day("2330", DAY, base_bars)
            m1_res = _run(m1_st, m1_off)
            assert m1_res.outcome == "official_row_conflict"
            assert m1_res.reason == "conflicting_official_markets"
            assert read_reconciled_rows(m1_st, "2330", DAY) == []
        else:
            assert all("TPEX" not in r.market_claims for r in m1_off.rows_for("2330", DAY))

        m2 = _line(json.dumps(b_tpex_no_vol), normalized_row={"open": 100}, volume=vol, **meta_kw)
        m2_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"m2_{mtag}", [line_a, m2]), reader="run_files")
        assert len(m2_off.rows_for("2330", DAY)) == 1
        assert all("TPEX" not in r.market_claims for r in m2_off.rows_for("2330", DAY))

    # 4. Bare body + outer TWSE under next-day event_time never borrows TWSE onto components.
    comp_vol = REGULAR + sum(CATS.values())
    b_bare_td = _quote("2330", market="TW", volume=comp_vol)
    b_bare_td["trade_date"] = b_bare_td.pop("date")
    b_bare_evt = _quote("2330", market="TW", volume=comp_vol)
    del b_bare_evt["date"]
    b_bare_evt["event_time"] = f"{DAY}T06:30:00Z"
    for btag, bbody in (("bare_td", b_bare_td), ("bare_evt", b_bare_evt)):
        nb_line = _line(json.dumps(bbody), normalized_row={"open": 100}, symbol="2330.TWSE", event_time=evt_next)
        nb_off = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / f"nb_{btag}", [nb_line], components=_twse_components("2330")),
            reader="run_files",
        )
        rows = nb_off.rows_for("2330", DAY)
        assert len(rows) == 1 and rows[0].market is None and rows[0].market_claims == ()
        st = _store(tmp_path / f"nb_st_{btag}")
        st.put_symbol_day("2330", DAY, base_bars)
        res = _run(st, nb_off)
        assert res.outcome == "fail"
        assert any(
            v.get("reason") == "volume_basis_unavailable"
            and "component_market_unbound_or_mismatch" in str(v.get("basis_reason"))
            for v in res.violations
        )
        assert read_reconciled_rows(st, "2330", DAY) == []

    # 5. Foreign-symbol isolation: 6488.TWSE body + 2330.TPEX norm (no borrow onto 6488), and foreign meta.symbol=6488 volume.
    b_6488 = _quote("6488.TWSE", market="TW")
    b_6488["trade_date"] = b_6488.pop("date")
    for_line = _line(json.dumps(b_6488), normalized_row={"symbol": "2330.TPEX", "date": "N/A"}, event_time=evt_next)
    for_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "for_iso", [for_line]), reader="run_files")
    assert all("TPEX" not in r.market_claims for r in for_off.rows_for("6488", DAY))
    rows_2330 = for_off.rows_for("2330", DAY)
    assert rows_2330 and all(r.identity_conflict and r.market is None and r.market_claims == () for r in rows_2330)

    for_vol_line = _line(json.dumps(b_tpex_no_vol), normalized_row={"open": 100}, symbol="6488", volume=vol, event_time=evt_next)
    for_vol_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "for_vol", [for_vol_line]), reader="run_files")
    assert for_vol_off.rows_for("2330", DAY) == []


def test_p1_equivalent_event_time_merged_repro(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex P1: equivalent UTC instant event_time between body and normalized_row preserves TPEX conflict."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")

    line_a = _line(_quote("2330.TWSE", market="TW"))
    b_base = _quote("2330", market="TW", event_time="2026-11-09T16:00:00Z")
    del b_base["symbol"]
    del b_base["date"]

    b_keep_sym = _quote("2330", market="TW", event_time="2026-11-09T16:00:00Z")
    del b_keep_sym["date"]

    b_rev_tz = _quote("2330", market="TW", event_time="2026-11-11T00:00:00+08:00")
    del b_rev_tz["symbol"]
    del b_rev_tz["date"]

    b_space_utc = _quote("2330", market="TW", event_time="2026-11-09 16:00:00 UTC")
    del b_space_utc["symbol"]
    del b_space_utc["date"]

    b_iso_week = _quote("2330", market="TW", event_time="2026-W46-1T16:00:00Z")
    del b_iso_week["symbol"]
    del b_iso_week["date"]

    b_no_vol = dict(b_base)
    popped_vol = b_no_vol.pop("volume")

    cases: list[tuple[str, str]] = [
        ("exact_json", _line(json.dumps(b_base), normalized_row={"symbol": "2330.TPEX", "event_time": "2026-11-10T00:00:00+08:00"})),
        ("exact_dict", _line(dict(b_base), normalized_row={"symbol": "2330.TPEX", "event_time": "2026-11-10T00:00:00+08:00"})),
        ("norm_canon", _line(json.dumps(b_base), normalized_row={"symbol_canonical": "2330.TPEX", "event_time": "2026-11-10T00:00:00+08:00"})),
        ("outer_meta_sym", _line(json.dumps(b_base), normalized_row={"event_time": "2026-11-10T00:00:00+08:00"}, symbol="2330.TPEX")),
        ("body_keeps_bare_sym", _line(json.dumps(b_keep_sym), normalized_row={"symbol": "2330.TPEX", "event_time": "2026-11-10T00:00:00+08:00"})),
        ("reverse_tz_offset", _line(json.dumps(b_rev_tz), normalized_row={"symbol": "2330.TPEX", "event_time": "2026-11-10T16:00:00Z"})),
        ("space_utc", _line(json.dumps(b_space_utc), normalized_row={"symbol": "2330.TPEX", "event_time": "2026-11-10T00:00:00+08:00"})),
        ("iso_week_evt", _line(json.dumps(b_iso_week), normalized_row={"symbol": "2330.TPEX", "event_time": "2026-11-10T00:00:00+08:00"})),
        ("outer_next_evt_popped_vol", _line(json.dumps(b_no_vol), normalized_row={"symbol": "2330.TPEX", "event_time": "2026-11-10T00:00:00+08:00"}, volume=popped_vol, event_time="2026-11-11T06:30:00Z")),
    ]
    for tag, line_b in cases:
        for order, pair in (("twse_first", [line_a, line_b]), ("tpex_first", [line_b, line_a])):
            _assert_merged_pair_cross_path(
                tmp_path,
                f"eq_evt_{tag}_{order}",
                pair,
                "official_row_conflict",
                "conflicting_official_markets",
                expected_markets=["TPEX", "TWSE"],
                line_a=line_a,
            )


def test_p1_equivalent_event_time_availability_and_same_market_controls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Equivalent event_time preserves body available_time (2099/11:00Z/malformed), same-market dual refs, OHLCV, and not_traded."""
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore
    from services.source_ingestion.intraday_reconcile import _extract_run_file_market_evidence

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    line_a = _line(_quote("2330.TWSE", market="TW"))
    line_a_bare = _line(_quote("2330", market="TW"))
    b_base = _quote("2330", market="TW", event_time="2026-11-09T16:00:00Z")
    del b_base["symbol"]
    del b_base["date"]

    # 1. Exact Codex availability repro (2330.TW + body.available_time=2099-11-10T06:30:00Z) + 11:00Z + malformed.
    avail_cases: list[tuple[str, str, str | None, bool, datetime | None]] = [
        ("avail_2099", "2099-11-10T06:30:00Z", "2099-11-10T06:30:00Z", True, None),
        ("avail_1100", f"{DAY}T11:00:00Z", f"{DAY}T11:00:00Z", True, datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)),
        ("avail_bad", "not-a-ts", None, False, None),
    ]
    for atag, avail_val, exp_avail, chk_db, late_clk in avail_cases:
        b_av = dict(b_base, available_time=avail_val)
        line_av = _line(json.dumps(b_av), normalized_row={"symbol": "2330.TW", "event_time": "2026-11-10T00:00:00+08:00"})
        for order, pair in (("twse_first", [line_a, line_av]), ("avail_first", [line_av, line_a])):
            _assert_merged_pair_cross_path(
                tmp_path,
                f"eq_av_{atag}_{order}",
                pair,
                "pending_official",
                "official_row_not_yet_available",
                expected_avail=exp_avail,
                check_daily_bars=chk_db,
                later_pass_clock=late_clk,
                line_a=line_a,
            )

    # 2. Same-market dual-ref positive controls (pass, 271 bars, both line hashes in official_rows, no 2026-11-09 leak).
    b_keep_sym = _quote("2330", market="TW", event_time="2026-11-09T16:00:00Z")
    del b_keep_sym["date"]
    pos_cases: list[tuple[str, str]] = [
        ("norm_twse", _line(json.dumps(b_base), normalized_row={"symbol": "2330.TWSE", "event_time": "2026-11-10T00:00:00+08:00"})),
        ("norm_coarse_tw", _line(json.dumps(b_base), normalized_row={"symbol": "2330.TW", "event_time": "2026-11-10T00:00:00+08:00"})),
        ("body_keep_sym_twse", _line(json.dumps(b_keep_sym), normalized_row={"symbol": "2330.TWSE", "event_time": "2026-11-10T00:00:00+08:00"})),
    ]
    for ptag, pline in pos_cases:
        for order, pair in (("twse_first", [line_a, pline]), ("pos_first", [pline, line_a])):
            _assert_merged_pair_cross_path(
                tmp_path,
                f"eq_pos_{ptag}_{order}",
                pair,
                "pass",
                "",
                expected_avail=f"{DAY}T06:30:00Z",
                check_daily_bars=True,
                line_a=line_a,
            )
            rf_check = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"eq_dt_{ptag}_{order}", pair), reader="run_files")
            assert rf_check.dates_present == frozenset({DAY})

    # 3. OHLCV conflicts (close=130, volume=555) and not_traded.
    for otag, patch in (("close_130", {"close": 130}), ("vol_555", {"volume": 555})):
        b_ohlcv = dict(b_base, **patch)
        ohlcv_line = _line(json.dumps(b_ohlcv), normalized_row={"symbol": "2330.TW", "event_time": "2026-11-10T00:00:00+08:00"})
        for order, pair in (("twse_first", [line_a, ohlcv_line]), ("ohlcv_first", [ohlcv_line, line_a])):
            _assert_merged_pair_cross_path(
                tmp_path,
                f"eq_{otag}_{order}",
                pair,
                "official_row_conflict",
                "conflicting_official_rows",
                check_daily_bars=False,
                line_a=line_a,
            )
            bare_pair = [line_a_bare, ohlcv_line] if order == "twse_first" else [ohlcv_line, line_a_bare]
            _assert_merged_pair_cross_path(
                tmp_path,
                f"eq_bare_{otag}_{order}",
                bare_pair,
                "official_row_conflict",
                "conflicting_official_rows",
                check_daily_bars=True,
                line_a=line_a_bare,
            )

    nt_line = _line(
        json.dumps(dict(b_base, trading_status="not_traded")),
        normalized_row={"symbol": "2330.TWSE", "event_time": "2026-11-10T00:00:00+08:00"},
    )
    wr_nt = DailyBarsStore(tmp_path / "eq_nt_dbs").write_records(
        [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(nt_line)))],
        ingest_run_id="run",
    )
    assert wr_nt["days_written"] == [] and wr_nt["rejected"].get("contradictory_status") == 1
    assert OfficialDaily.from_snapshot(_write_run_files(tmp_path / "eq_nt_rf", [nt_line]), reader="run_files").rows_for("2330", DAY) == []

    claims, avail, id_conflict = _extract_run_file_market_evidence(
        "2330", DAY, b_base, {"normalized_row": {"symbol": "2330.TPEX", "event_time": "2026-11-10T00:00:00+08:00"}}
    )
    assert claims == ("TPEX",)
    assert avail == datetime(2026, 11, 10, 6, 30, tzinfo=timezone.utc)
    assert id_conflict is False


def test_p1_equivalent_event_time_isolation_and_no_borrow_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-equivalent instants, naive/date-only event_time, explicit other-day dates, and foreign symbols never borrow."""
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    comp_vol = REGULAR + sum(CATS.values())
    base_bars = _bars()

    # 1. Different UTC instants / naive / date-only / explicit body.date or session_date never borrow onto DAY.
    guard_specs: list[tuple[str, dict[str, object], dict[str, object]]] = [
        ("diff_instant_0630Z", {"event_time": "2026-11-09T06:30:00Z"}, {"symbol": "2330", "event_time": "2026-11-10T00:00:00+08:00"}),
        ("diff_instant_1559Z", {"event_time": "2026-11-09T15:59:59Z"}, {"symbol": "2330", "event_time": "2026-11-10T00:00:00+08:00"}),
        ("diff_instant_next_0001", {"event_time": "2026-11-11T00:00:01+08:00"}, {"symbol": "2330", "event_time": "2026-11-10T16:00:00Z"}),
        ("naive_evt", {"event_time": "2026-11-09T16:00:00"}, {"symbol": "2330", "event_time": "2026-11-10T00:00:00+08:00"}),
        ("date_only_evt", {"event_time": "2026-11-09"}, {"symbol": "2330", "event_time": "2026-11-10T00:00:00+08:00"}),
        ("explicit_other_date", {"date": "2026-11-09", "event_time": "2026-11-09T16:00:00Z"}, {"symbol": "2330", "event_time": "2026-11-10T00:00:00+08:00"}),
        ("explicit_other_session", {"session_date": "2026-11-09", "event_time": "2026-11-09T16:00:00Z"}, {"symbol": "2330", "event_time": "2026-11-10T00:00:00+08:00"}),
    ]
    for gtag, b_patch, norm_d in guard_specs:
        gb = _quote("2330.TWSE", market="TW", volume=comp_vol)
        del gb["date"]
        gb.update(b_patch)
        gline = _line(json.dumps(gb), normalized_row=norm_d)
        goff = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / f"g_{gtag}", [gline], components=_twse_components("2330")),
            reader="run_files",
        )
        assert goff.rows_for("2330", DAY) == []
        gst = _store(tmp_path / f"gst_{gtag}")
        gst.put_symbol_day("2330", DAY, base_bars)
        gres = _run(gst, goff)
        assert gres.outcome == "pending_official"
        assert read_reconciled_rows(gst, "2330", DAY) == []

    # 2. Foreign symbol body (6488.TWSE) with equivalent event_time never borrows onto 2330 (or vice versa).
    fb = _quote("6488.TWSE", market="TW", event_time="2026-11-09T16:00:00Z", volume=comp_vol)
    del fb["date"]
    fline = _line(json.dumps(fb), normalized_row={"symbol": "2330.TPEX", "event_time": "2026-11-10T00:00:00+08:00"})
    foff = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "g_foreign", [fline], components=_twse_components("2330")),
        reader="run_files",
    )
    assert foff.rows_for("2330", DAY) == []
    assert foff.rows_for("6488", DAY) == []

    # 3. Reverse-day merge: body=2026-11-10T00:00:00+08:00, norm=2026-11-09T16:00:00Z resolves on 2026-11-09 (never DAY).
    rb = _quote("2330", market="TW", event_time="2026-11-10T00:00:00+08:00")
    del rb["symbol"]
    del rb["date"]
    rline = _line(json.dumps(rb), normalized_row={"symbol": "2330.TPEX", "event_time": "2026-11-09T16:00:00Z"})
    r_wr = DailyBarsStore(tmp_path / "rev_dbs").write_records(
        [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(rline)))],
        ingest_run_id="run",
    )
    assert r_wr["days_written"] == ["2026-11-09"]
    roff = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "rev_rf", [rline]), reader="run_files")
    assert roff.rows_for("2330", DAY) == []
    rows_1109 = roff.rows_for("2330", "2026-11-09")
    assert len(rows_1109) == 1 and rows_1109[0].market == "TPEX"


def test_p1_equivalent_event_time_preserves_body_ohlcv_conflict_both_orders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 (2770-2787): dateless body with equivalent Z event_time preserves body OHLCV for conflict comparison on winning day."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")

    a = _line(_quote("2330.TWSE", market="TW"))
    b_close = _quote("2330.TWSE", market="TW", event_time="2026-11-09T16:00:00Z", close=107)
    del b_close["date"]
    n_close = {"symbol": "2330.TWSE", "event_time": "2026-11-10T00:00:00+08:00", "close": 104}

    b_vol = _quote("2330.TWSE", market="TW", event_time="2026-11-09T16:00:00Z", volume=800000)
    del b_vol["date"]
    n_vol = {"symbol": "2330.TWSE", "event_time": "2026-11-10T00:00:00+08:00", "volume": 27100000}

    b_close_sess = dict(b_close, session_date=DAY)

    cases: list[tuple[str, str]] = [
        ("close_107", _line(json.dumps(b_close), normalized_row=n_close)),
        ("volume_800k", _line(json.dumps(b_vol), normalized_row=n_vol)),
        ("close_107_sess", _line(json.dumps(b_close_sess), normalized_row=n_close)),
    ]
    for tag, line_b in cases:
        for order, pair in (("a_first", [a, line_b]), ("b_first", [line_b, a]), ("solo_b", [line_b])):
            _assert_merged_pair_cross_path(
                tmp_path,
                f"eq_body_ohlcv_{tag}_{order}",
                pair,
                "official_row_conflict",
                "conflicting_official_rows",
                check_daily_bars=False,
                line_a=a,
            )
            rf_check = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"eq_body_ohlcv_dt_{tag}_{order}", pair),
                reader="run_files",
            )
            assert rf_check.dates_present == frozenset({DAY})
            assert rf_check.rows_for("2330", "2026-11-09") == []

    # Reverse direction: body +08:00 vs norm Z on 2026-11-09 resolves on 2026-11-09 (never DAY).
    prev_day = "2026-11-09"
    b_rev = _quote("2330.TWSE", market="TW", event_time="2026-11-10T00:00:00+08:00", close=107)
    del b_rev["date"]
    n_rev = {"symbol": "2330.TWSE", "event_time": "2026-11-09T16:00:00Z", "close": 104}
    rev_line = _line(json.dumps(b_rev), normalized_row=n_rev)
    rev_rf = _write_run_files(tmp_path / "eq_body_ohlcv_rev", [rev_line])
    rev_off = OfficialDaily.from_snapshot(rev_rf, reader="run_files")
    assert rev_off.dates_present == frozenset({prev_day})
    assert rev_off.rows_for("2330", DAY) == []

    rev_st = _store(tmp_path / "eq_body_ohlcv_rev_st")
    rev_st.put_symbol_day("2330", prev_day, _bars(day=prev_day))
    rev_res = reconcile_symbol_day(rev_st, rev_off, "2330", prev_day, CFG, clock=lambda: datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc))
    assert rev_res.outcome == "official_row_conflict"
    assert rev_res.reason == "conflicting_official_rows"
    assert read_reconciled_rows(rev_st, "2330", prev_day) == []


def test_p1_equivalent_event_time_not_traded_blocks_body_fallback_both_days(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 (2763-2773): normalized_row trading_status='not_traded' on an equivalent instant blocks standalone body fallback on both days."""
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    next_day = "2026-11-11"
    t_11_0900 = datetime(2026, 11, 11, 9, 0, tzinfo=timezone.utc)
    t_11_1000 = datetime(2026, 11, 11, 10, 0, tzinfo=timezone.utc)
    fresh_1110 = _bars(day=DAY, fetched="2026-11-11T09:30:00Z")
    fresh_1111 = _bars(day=next_day, fetched="2026-11-11T09:30:00Z")

    b_base = _quote("2330.TWSE", market="TW", event_time="2026-11-10T16:00:00Z", available_time="2026-11-11T06:30:00Z")
    del b_base["date"]

    nt_specs: list[tuple[str, dict[str, object], dict[str, object]]] = [
        ("norm_twse", dict(b_base), {"symbol": "2330.TWSE", "event_time": "2026-11-11T00:00:00+08:00", "trading_status": "not_traded"}),
        ("norm_tpex", dict(b_base), {"symbol": "2330.TPEX", "event_time": "2026-11-11T00:00:00+08:00", "trading_status": "not_traded"}),
        ("norm_bare", dict(b_base), {"symbol": "2330", "event_time": "2026-11-11T00:00:00+08:00", "trading_status": "not_traded"}),
        ("norm_nosym", dict(b_base), {"event_time": "2026-11-11T00:00:00+08:00", "trading_status": "not_traded"}),
        ("body_traded_norm_nt", dict(b_base, trading_status="traded"), {"symbol": "2330.TWSE", "event_time": "2026-11-11T00:00:00+08:00", "trading_status": "not_traded"}),
        ("norm_sess_1111", dict(b_base), {"symbol": "2330.TWSE", "event_time": "2026-11-11T00:00:00+08:00", "session_date": next_day, "trading_status": "not_traded"}),
        ("rev_tz", _quote("2330.TWSE", market="TW", event_time="2026-11-11T00:00:00+08:00", available_time="2026-11-11T06:30:00Z"), {"symbol": "2330.TWSE", "event_time": "2026-11-10T16:00:00Z", "trading_status": "not_traded"}),
    ]
    for tag, b_obj, n_obj in nt_specs:
        b_clean = dict(b_obj)
        b_clean.pop("date", None)
        nt_line = _line(json.dumps(b_clean), normalized_row=n_obj)
        wr = DailyBarsStore(tmp_path / f"nt_dbs_{tag}").write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(nt_line)))],
            ingest_run_id="run",
        )
        assert wr["days_written"] == []
        assert wr["rejected"].get("contradictory_status") == 1

        rf_dir = _write_run_files(tmp_path / f"nt_rf_{tag}", [nt_line])
        off = OfficialDaily.from_snapshot(rf_dir, reader="run_files")
        assert off.dates_present == frozenset()
        assert off.rows_for("2330", DAY) == []
        assert off.rows_for("2330", next_day) == []

        for d, f_bars in ((DAY, fresh_1110), (next_day, fresh_1111)):
            st = _store(tmp_path / f"nt_st_{tag}_{d}")
            st.put_symbol_day("2330", d, _bars(day=d))
            res = reconcile_symbol_day(st, off, "2330", d, CFG, clock=lambda: t_11_0900)
            assert res.outcome == "pending_official"
            assert read_reconciled_rows(st, "2330", d) == []

            q_st = _store(tmp_path / f"nt_q_{tag}_{d}")
            q_st.put_symbol_day("2330", d, _bars(day=d, close=120.0))
            clean_other = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"nt_c_{tag}_{d}", [_line(_quote("2330.TWSE", day=d, market="TW"))]), reader="run_files")
            assert reconcile_symbol_day(q_st, clean_other, "2330", d, CFG, clock=lambda: t_11_0900).outcome == "fail"
            rm = readmit_after_refetch(q_st, off, "2330", d, f_bars, CFG, clock=lambda: t_11_1000)
            assert rm.outcome == "pending_official"
            assert read_reconciled_rows(q_st, "2330", d) == []

        # With 6488 establishing both dates, build_report / initial / readmit yield no_official_row (zero writes).
        other_lines = [
            nt_line,
            _line(_quote("6488.TWSE", day=DAY, market="TW")),
            _line(_quote("6488.TWSE", day=next_day, market="TW")),
        ]
        other_rf = _write_run_files(tmp_path / f"nt_other_rf_{tag}", other_lines)
        rep_min = tmp_path / f"nt_rep_min_{tag}"
        rep_st = _store(rep_min)
        rep_st.put_symbol_day("2330", DAY, _bars(day=DAY))
        rep_st.put_symbol_day("2330", next_day, _bars(day=next_day))
        before = _snapshot(other_rf)
        rep = report.build_report(rep_min, other_rf, None, 10, ["2330"])
        assert _snapshot(other_rf) == before
        assert rep["summary"]["outcome_counts"] == {"no_official_row": 2}
        other_off = OfficialDaily.from_snapshot(other_rf, reader="run_files")
        for d, f_bars in ((DAY, fresh_1110), (next_day, fresh_1111)):
            st2 = _store(tmp_path / f"nt_o_st_{tag}_{d}")
            st2.put_symbol_day("2330", d, _bars(day=d))
            assert reconcile_symbol_day(st2, other_off, "2330", d, CFG, clock=lambda: t_11_0900).outcome == "no_official_row"
            assert read_reconciled_rows(st2, "2330", d) == []

    # Positive precedence: body not_traded + norm traded on equivalent instant passes ONLY on 2026-11-11.
    pos_line = _line(
        json.dumps(dict(b_base, trading_status="not_traded")),
        normalized_row={"symbol": "2330.TWSE", "event_time": "2026-11-11T00:00:00+08:00", "trading_status": "traded"},
    )
    pos_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "nt_pos", [pos_line]), reader="run_files")
    assert pos_off.rows_for("2330", DAY) == []
    assert len(pos_off.rows_for("2330", next_day)) == 1
    pos_st = _store(tmp_path / "nt_pos_st")
    pos_st.put_symbol_day("2330", next_day, _bars(day=next_day))
    assert reconcile_symbol_day(pos_st, pos_off, "2330", next_day, CFG, clock=lambda: t_11_0900).outcome == "pass"
    assert len(read_reconciled_rows(pos_st, "2330", next_day)) == 271

    # Explicit body.date=DAY + dateless norm not_traded merges onto DAY (matching DailyBarsStore contradictory_status -> 0 rows).
    merged_nt_line = _line(
        json.dumps(dict(b_base, date=DAY)),
        normalized_row={"symbol": "2330.TWSE", "event_time": "2026-11-11T00:00:00+08:00", "trading_status": "not_traded"},
    )
    assert len(OfficialDaily.from_snapshot(_write_run_files(tmp_path / "nt_g_merged", [merged_nt_line]), reader="run_files").rows_for("2330", DAY)) == 0

    # Isolation guards: non-equivalent instant, foreign symbol, explicit other norm date, and contradictory session_date never suppress 2330 on DAY.
    guard_lines = [
        ("diff_inst", _line(json.dumps(b_base), normalized_row={"symbol": "2330.TWSE", "event_time": "2026-11-11T00:00:01+08:00", "trading_status": "not_traded"})),
        ("foreign_sym", _line(json.dumps(b_base), normalized_row={"symbol": "6488.TWSE", "event_time": "2026-11-11T00:00:00+08:00", "trading_status": "not_traded"})),
        ("explicit_norm_date_no_evt", _line(json.dumps(b_base), normalized_row={"symbol": "2330.TWSE", "date": next_day, "trading_status": "not_traded"})),
        ("explicit_norm_date_diff_evt", _line(json.dumps(b_base), normalized_row={"symbol": "2330.TWSE", "date": next_day, "event_time": "2026-11-11T06:30:00Z", "trading_status": "not_traded"})),
        ("explicit_both_dates", _line(json.dumps(dict(b_base, date=DAY)), normalized_row={"symbol": "2330.TWSE", "date": next_day, "event_time": "2026-11-11T00:00:00+08:00", "trading_status": "not_traded"})),
        ("contra_session", _line(json.dumps(dict(b_base, session_date=DAY)), normalized_row={"symbol": "2330.TWSE", "event_time": "2026-11-11T00:00:00+08:00", "session_date": next_day, "trading_status": "not_traded"})),
    ]
    for gtag, gline in guard_lines:
        goff = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"nt_g_{gtag}", [gline]), reader="run_files")
        assert len(goff.rows_for("2330", DAY)) == 1


def test_p2_equivalent_event_time_matching_vs_contradictory_session_date(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2 (2778): matching session_date=DAY merges cleanly without creating 2026-11-09 or false symbol_identity conflict; contradictory session_date stays isolated."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")

    a = _line(_quote("2330.TWSE", market="TW"))
    b_match = _quote("2330.TWSE", market="TW", event_time="2026-11-09T16:00:00Z", session_date=DAY)
    del b_match["date"]
    n_match = {"symbol": "2330.TWSE", "event_time": "2026-11-10T00:00:00+08:00", "close": 104}
    line_b = _line(json.dumps(b_match), normalized_row=n_match)

    for order, pair in (("a_first", [a, line_b]), ("b_first", [line_b, a])):
        _assert_merged_pair_cross_path(
            tmp_path,
            f"p2_match_sess_{order}",
            pair,
            "pass",
            "",
            expected_avail=f"{DAY}T06:30:00Z",
            check_daily_bars=True,
            line_a=a,
        )
        rf_full = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"p2_match_dt_{order}", pair), reader="run_files")
        assert rf_full.dates_present == frozenset({DAY})
        assert rf_full.rows_for("2330", "2026-11-09") == []
        assert all(not r.identity_conflict for r in rf_full.rows_for("2330", DAY))

    # Contradictory / malformed session_date & non-equivalent instant guards:
    # 1. body.session_date="2026-11-09" with partial n does NOT merge onto DAY (stays on 2026-11-09).
    b_contra = _quote("2330.TWSE", market="TW", event_time="2026-11-09T16:00:00Z", session_date="2026-11-09")
    del b_contra["date"]
    contra_line = _line(json.dumps(b_contra), normalized_row=n_match)
    contra_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "p2_contra_partial", [a, contra_line]), reader="run_files")
    assert contra_off.rows_for("2330", DAY) and len(contra_off.rows_for("2330", DAY)) == 1
    assert len(contra_off.rows_for("2330", "2026-11-09")) == 1

    # 2. body.session_date="2026-11-09" with complete standalone n on DAY triggers conflicting_official_symbol_identity (0 bars).
    n_full_day = _quote("2330.TWSE", market="TW", event_time="2026-11-10T00:00:00+08:00")
    del n_full_day["date"]
    contra_full_line = _line(json.dumps(b_contra), normalized_row=n_full_day)
    _assert_merged_pair_cross_path(
        tmp_path,
        "p2_contra_full",
        [a, contra_full_line],
        "official_row_conflict",
        "conflicting_official_symbol_identity",
        check_daily_bars=False,
        line_a=a,
    )

    # 3. Malformed body.session_date="not-a-date" fails closed (never merges onto DAY).
    b_bad_sess = _quote("2330.TWSE", market="TW", event_time="2026-11-09T16:00:00Z", session_date="not-a-date")
    del b_bad_sess["date"]
    bad_sess_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "p2_bad_sess", [_line(json.dumps(b_bad_sess), normalized_row=n_match)]),
        reader="run_files",
    )
    assert bad_sess_off.rows_for("2330", DAY) == []

    # 4. Non-equivalent event_time with matching session_date=DAY never merges onto DAY.
    b_diff_evt = _quote("2330.TWSE", market="TW", event_time="2026-11-09T06:30:00Z", session_date=DAY)
    del b_diff_evt["date"]
    diff_evt_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "p2_diff_evt", [_line(json.dumps(b_diff_evt), normalized_row=n_match)]),
        reader="run_files",
    )
    assert diff_evt_off.rows_for("2330", DAY) == []


@pytest.mark.parametrize(
    "norm_evt",
    [
        "2026-11-09T16:00:00Z",
        "2026-11-09T17:00:00+01:00",
        "2026-11-10T00:00:00+08:00",
    ],
)
@pytest.mark.parametrize("date_key", ["trade_date", "date", "as_of_date"])
def test_p1_equivalent_event_time_with_explicit_norm_date_market_and_ohlcv_conflicts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    norm_evt: str,
    date_key: str,
) -> None:
    """Codex P1-1: explicit trade_date/date/as_of_date with Z/+01:00/+08:00 equivalent event_time keeps body market & OHLCV conflicts."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    comp_vol = REGULAR + sum(CATS.values())
    a = _line(_quote("2330.TWSE", market="TW"))

    # 1. Cross-market conflict: b is 2330.TPEX (prev UTC evening + session_date=DAY, no date),
    #    n is bare 2330 (equivalent Z / +01:00 / +08:00 + explicit date_key=DAY). Both orders must reject TPEX/TWSE.
    b_tpex = _quote("2330.TPEX", market="TW", event_time="2026-11-09T16:00:00Z", session_date=DAY)
    del b_tpex["date"]
    n_bare = {"symbol": "2330", "event_time": norm_evt, date_key: DAY}
    line_tpex = _line(json.dumps(b_tpex), normalized_row=n_bare)
    for order, pair in (("a_first", [a, line_tpex]), ("b_first", [line_tpex, a])):
        _assert_merged_pair_cross_path(
            tmp_path,
            f"eq_exp_mkt_{order}",
            pair,
            "official_row_conflict",
            "conflicting_official_markets",
            expected_markets=["TPEX", "TWSE"],
            check_daily_bars=False,
            line_a=a,
        )
        rf_full = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / f"eq_exp_mkt_dt_{order}", pair),
            reader="run_files",
        )
        assert rf_full.dates_present == frozenset({DAY})
        assert rf_full.rows_for("2330", "2026-11-09") == []

    # 2. Same-market OHLCV conflicts (b.close=107 vs n.close=104; b.volume=800000 vs n.volume=27100000).
    b_close = _quote("2330.TWSE", market="TW", event_time="2026-11-09T16:00:00Z", session_date=DAY, close=107)
    del b_close["date"]
    n_close = {"symbol": "2330.TWSE", "event_time": norm_evt, date_key: DAY, "close": 104}

    b_vol = _quote("2330.TWSE", market="TW", event_time="2026-11-09T16:00:00Z", session_date=DAY, volume=800000)
    del b_vol["date"]
    n_vol = {"symbol": "2330.TWSE", "event_time": norm_evt, date_key: DAY, "volume": 27100000}

    for o_tag, b_obj, n_obj in (("close_107", b_close, n_close), ("volume_800k", b_vol, n_vol)):
        line_ohlcv = _line(json.dumps(b_obj), normalized_row=n_obj)
        for order, pair in (("a_first", [a, line_ohlcv]), ("b_first", [line_ohlcv, a]), ("solo_b", [line_ohlcv])):
            _assert_merged_pair_cross_path(
                tmp_path,
                f"eq_exp_ohlcv_{o_tag}_{order}",
                pair,
                "official_row_conflict",
                "conflicting_official_rows",
                check_daily_bars=False,
                line_a=a,
            )
            rf_full = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"eq_exp_ohlcv_dt_{o_tag}_{order}", pair),
                reader="run_files",
            )
            assert rf_full.dates_present == frozenset({DAY})
            assert rf_full.rows_for("2330", "2026-11-09") == []

    # 3. Positive legal matching control across both orders and both readers.
    b_ok = _quote("2330.TWSE", market="TW", event_time="2026-11-09T16:00:00Z", session_date=DAY)
    del b_ok["date"]
    n_ok = {"symbol": "2330.TWSE", "event_time": norm_evt, date_key: DAY, "close": 104}
    line_ok = _line(json.dumps(b_ok), normalized_row=n_ok)
    for order, pair in (("a_first", [a, line_ok]), ("b_first", [line_ok, a])):
        _assert_merged_pair_cross_path(
            tmp_path,
            f"eq_exp_ok_{order}",
            pair,
            "pass",
            "",
            expected_avail=f"{DAY}T06:30:00Z",
            check_daily_bars=True,
            line_a=a,
        )
        rf_ok = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / f"eq_exp_ok_dt_{order}", pair),
            reader="run_files",
        )
        assert rf_ok.dates_present == frozenset({DAY})
        assert rf_ok.rows_for("2330", "2026-11-09") == []

    # 4. Isolation guards (once per norm_evt on trade_date): real other-day, foreign stock,
    #    non-equivalent instants, naive/date-only event_time, no-event_time norm, and event_time-only
    #    never borrow TWSE onto bare 2330 on DAY or rewrite event_time-only calendar attribution.
    if date_key == "trade_date":
        n_guard_bare = {"symbol": "2330", "event_time": norm_evt, "trade_date": DAY}
        guard_specs: list[tuple[str, str, dict[str, object], dict[str, object]]] = [
            ("other_date", "pending_official", {"date": "2026-11-09", "event_time": "2026-11-09T16:00:00Z"}, n_guard_bare),
            ("other_session", "pending_official", {"session_date": "2026-11-09", "event_time": "2026-11-09T16:00:00Z"}, n_guard_bare),
            ("diff_0630Z", "fail", {"event_time": "2026-11-09T06:30:00Z", "session_date": DAY}, n_guard_bare),
            ("diff_1559Z", "fail", {"event_time": "2026-11-09T15:59:59Z", "session_date": DAY}, n_guard_bare),
            ("naive_evt", "fail", {"event_time": "2026-11-09T16:00:00", "session_date": DAY}, n_guard_bare),
            ("date_only_evt", "fail", {"event_time": "2026-11-09", "session_date": DAY}, n_guard_bare),
            ("no_norm_evt", "fail", {"event_time": "2026-11-09T06:30:00Z", "session_date": DAY}, {"symbol": "2330", "trade_date": DAY}),
        ]
        for gtag, exp_out, b_patch, norm_d in guard_specs:
            gb = _quote("2330.TWSE", market="TW", volume=comp_vol)
            del gb["date"]
            gb.update(b_patch)
            gline = _line(json.dumps(gb), normalized_row=norm_d)
            goff = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"eq_exp_g_{gtag}", [gline], components=_twse_components("2330")),
                reader="run_files",
            )
            rows_day = goff.rows_for("2330", DAY)
            if exp_out == "pending_official":
                assert rows_day == []
            else:
                assert len(rows_day) == 1 and rows_day[0].market is None and rows_day[0].market_claims == ()
            gst = _store(tmp_path / f"eq_exp_gst_{gtag}")
            gst.put_symbol_day("2330", DAY, _bars())
            gres = _run(gst, goff)
            assert gres.outcome == exp_out
            if exp_out == "fail":
                assert gres.reason == "volume_basis_unavailable"
            assert read_reconciled_rows(gst, "2330", DAY) == []

        # event_time-only norm (without explicit date_key) keeps literal calendar attribution (2026-11-09 vs DAY).
        evt_only_norm = {"symbol": "2330", "event_time": norm_evt}
        eb = _quote("2330.TWSE", market="TW", event_time="2026-11-09T16:00:00Z", session_date=DAY, volume=comp_vol)
        del eb["date"]
        eline = _line(json.dumps(eb), normalized_row=evt_only_norm)
        eoff = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "eq_exp_g_evt_only", [eline], components=_twse_components("2330")),
            reader="run_files",
        )
        expected_evt_day = "2026-11-10" if norm_evt.startswith("2026-11-10") else "2026-11-09"
        assert eoff.dates_present == frozenset({expected_evt_day})
        if expected_evt_day == "2026-11-09":
            assert eoff.rows_for("2330", DAY) == []
            assert len(eoff.rows_for("2330", "2026-11-09")) == 1
        else:
            assert eoff.rows_for("2330", "2026-11-09") == []
            assert len(eoff.rows_for("2330", DAY)) == 1

        # Foreign stock body 6488.TWSE never borrows onto 2330 on DAY even with equivalent instant + explicit trade_date.
        fb = _quote("6488.TWSE", market="TW", event_time="2026-11-09T16:00:00Z", session_date=DAY, volume=comp_vol)
        del fb["date"]
        fline = _line(json.dumps(fb), normalized_row=n_guard_bare)
        foff = OfficialDaily.from_snapshot(
            _write_run_files(tmp_path / "eq_exp_g_foreign", [fline], components=_twse_components("2330")),
            reader="run_files",
        )
        assert foff.rows_for("2330", DAY) == []
        assert foff.rows_for("6488", DAY) == []
        fst = _store(tmp_path / "eq_exp_fst_foreign")
        fst.put_symbol_day("2330", DAY, _bars())
        assert _run(fst, foff).outcome == "pending_official"
        assert read_reconciled_rows(fst, "2330", DAY) == []

        # Even when norm carries bare 2330 OHLCV on DAY, foreign/other-day/non-equivalent body never certifies TWSE.
        n_guard_full = _quote("2330", market="TW", volume=comp_vol, event_time=norm_evt, trade_date=DAY)
        del n_guard_full["date"]
        for gtag, exp_out, exp_reason, b_patch in (
            ("other_date", "official_row_conflict", "conflicting_official_symbol_identity", {"date": "2026-11-09", "event_time": "2026-11-09T16:00:00Z"}),
            ("other_session", "official_row_conflict", "conflicting_official_symbol_identity", {"session_date": "2026-11-09", "event_time": "2026-11-09T16:00:00Z"}),
            ("diff_0630Z", "fail", "volume_basis_unavailable", {"event_time": "2026-11-09T06:30:00Z", "session_date": DAY}),
            ("foreign_6488", "official_row_conflict", "conflicting_official_symbol_identity", {"symbol": "6488.TWSE", "event_time": "2026-11-09T16:00:00Z", "session_date": DAY}),
        ):
            gb = _quote("2330.TWSE", market="TW", volume=comp_vol)
            del gb["date"]
            gb.update(b_patch)
            gline = _line(json.dumps(gb), normalized_row=n_guard_full)
            goff = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"eq_exp_gf_{gtag}", [gline], components=_twse_components("2330")),
                reader="run_files",
            )
            grows = goff.rows_for("2330", DAY)
            assert len(grows) == 1 and grows[0].market is None and grows[0].market_claims == ()
            gst = _store(tmp_path / f"eq_exp_gfst_{gtag}")
            gst.put_symbol_day("2330", DAY, _bars())
            gres = _run(gst, goff)
            assert gres.outcome == exp_out
            assert gres.reason == exp_reason
            assert read_reconciled_rows(gst, "2330", DAY) == []


@pytest.mark.parametrize(
    "norm_evt",
    [
        "2026-11-10T16:00:00Z",
        "2026-11-10T17:00:00+01:00",
        "2026-11-11T00:00:00+08:00",
    ],
)
@pytest.mark.parametrize("date_key", ["trade_date", "date", "as_of_date"])
def test_p1_equivalent_event_time_with_explicit_norm_date_not_traded_blocks_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    norm_evt: str,
    date_key: str,
) -> None:
    """Codex P1-2: explicit trade_date/date/as_of_date with Z/+01:00/+08:00 equivalent not_traded blocks body fallback onto prior day."""
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    next_day = "2026-11-11"
    t_11_0900 = datetime(2026, 11, 11, 9, 0, tzinfo=timezone.utc)
    t_11_1000 = datetime(2026, 11, 11, 10, 0, tzinfo=timezone.utc)
    fresh_1110 = _bars(day=DAY, fetched="2026-11-11T09:30:00Z")
    fresh_1111 = _bars(day=next_day, fetched="2026-11-11T09:30:00Z")

    b_with_sess = _quote(
        "2330.TWSE",
        market="TW",
        session_date=next_day,
        event_time="2026-11-10T16:00:00Z",
        available_time="2026-11-11T06:30:00Z",
    )
    del b_with_sess["date"]
    b_no_sess = _quote(
        "2330.TWSE",
        market="TW",
        event_time="2026-11-10T16:00:00Z",
        available_time="2026-11-11T06:30:00Z",
    )
    del b_no_sess["date"]

    nt_cases: list[tuple[str, str]] = [
        (
            "with_sess",
            _line(
                json.dumps(b_with_sess),
                normalized_row={
                    "symbol": "2330.TWSE",
                    date_key: next_day,
                    "event_time": norm_evt,
                    "trading_status": "not_traded",
                },
            ),
        ),
        (
            "no_sess",
            _line(
                json.dumps(b_no_sess),
                normalized_row={
                    "symbol": "2330.TWSE",
                    date_key: next_day,
                    "event_time": norm_evt,
                    "trading_status": "not_traded",
                },
            ),
        ),
        (
            "outer_meta",
            _line(
                json.dumps(b_with_sess),
                symbol="2330.TWSE",
                event_time=norm_evt,
                trading_status="not_traded",
                **{date_key: next_day},
            ),
        ),
    ]
    # Reverse timezone direction: body +08:00 with session_date=11/10, norm Z/+01:00/+08:00 + explicit date_key=11/10
    b_rev = _quote(
        "2330.TWSE",
        market="TW",
        session_date=DAY,
        event_time="2026-11-11T00:00:00+08:00",
        available_time="2026-11-11T06:30:00Z",
    )
    del b_rev["date"]
    nt_cases.append((
        "rev_tz",
        _line(
            json.dumps(b_rev),
            normalized_row={
                "symbol": "2330.TWSE",
                date_key: DAY,
                "event_time": norm_evt,
                "trading_status": "not_traded",
            },
        ),
    ))

    for tag, nt_line in nt_cases:
        wr = DailyBarsStore(tmp_path / f"eq_nt_dbs_{tag}").write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(nt_line)))],
            ingest_run_id="run",
        )
        assert wr["days_written"] == []
        assert wr["rejected"].get("contradictory_status") == 1

        rf_dir = _write_run_files(tmp_path / f"eq_nt_rf_{tag}", [nt_line])
        off = OfficialDaily.from_snapshot(rf_dir, reader="run_files")
        assert off.dates_present == frozenset()
        assert off.rows_for("2330", DAY) == []
        assert off.rows_for("2330", next_day) == []

        for d, f_bars in ((DAY, fresh_1110), (next_day, fresh_1111)):
            st = _store(tmp_path / f"eq_nt_st_{tag}_{d}")
            st.put_symbol_day("2330", d, _bars(day=d))
            res = reconcile_symbol_day(st, off, "2330", d, CFG, clock=lambda: t_11_0900)
            assert res.outcome == "pending_official"
            assert read_reconciled_rows(st, "2330", d) == []

            q_st = _store(tmp_path / f"eq_nt_q_{tag}_{d}")
            q_st.put_symbol_day("2330", d, _bars(day=d, close=120.0))
            clean_other = OfficialDaily.from_snapshot(
                _write_run_files(tmp_path / f"eq_nt_c_{tag}_{d}", [_line(_quote("2330.TWSE", day=d, market="TW"))]),
                reader="run_files",
            )
            assert reconcile_symbol_day(q_st, clean_other, "2330", d, CFG, clock=lambda: t_11_0900).outcome == "fail"
            rm = readmit_after_refetch(q_st, off, "2330", d, f_bars, CFG, clock=lambda: t_11_1000)
            assert rm.outcome == "pending_official"
            assert read_reconciled_rows(q_st, "2330", d) == []

        other_lines = [
            nt_line,
            _line(_quote("6488.TWSE", day=DAY, market="TW")),
            _line(_quote("6488.TWSE", day=next_day, market="TW")),
        ]
        other_rf = _write_run_files(tmp_path / f"eq_nt_other_rf_{tag}", other_lines)
        rep_min = tmp_path / f"eq_nt_rep_min_{tag}"
        rep_st = _store(rep_min)
        rep_st.put_symbol_day("2330", DAY, _bars(day=DAY))
        rep_st.put_symbol_day("2330", next_day, _bars(day=next_day))
        before = _snapshot(other_rf)
        rep = report.build_report(rep_min, other_rf, None, 10, ["2330"])
        assert _snapshot(other_rf) == before
        assert rep["summary"]["outcome_counts"] == {"no_official_row": 2}

        other_off = OfficialDaily.from_snapshot(other_rf, reader="run_files")
        for d, f_bars in ((DAY, fresh_1110), (next_day, fresh_1111)):
            st2 = _store(tmp_path / f"eq_nt_o_st_{tag}_{d}")
            st2.put_symbol_day("2330", d, _bars(day=d))
            assert reconcile_symbol_day(st2, other_off, "2330", d, CFG, clock=lambda: t_11_0900).outcome == "no_official_row"
            assert read_reconciled_rows(st2, "2330", d) == []

    # Positive precedence control: body not_traded + norm traded with explicit date_key=11/11 passes ONLY on 11/11.
    pos_line = _line(
        json.dumps(dict(b_with_sess, trading_status="not_traded")),
        normalized_row={
            "symbol": "2330.TWSE",
            date_key: next_day,
            "event_time": norm_evt,
            "trading_status": "traded",
        },
    )
    pos_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "eq_nt_pos", [pos_line]), reader="run_files")
    assert pos_off.rows_for("2330", DAY) == []
    assert len(pos_off.rows_for("2330", next_day)) == 1
    pos_st = _store(tmp_path / "eq_nt_pos_st")
    pos_st.put_symbol_day("2330", next_day, _bars(day=next_day))
    assert reconcile_symbol_day(pos_st, pos_off, "2330", next_day, CFG, clock=lambda: t_11_0900).outcome == "pass"
    assert len(read_reconciled_rows(pos_st, "2330", next_day)) == 271

    # Isolation guards (once per norm_evt on trade_date): explicit body.date=DAY, contradictory body.session_date=DAY,
    # foreign norm.symbol, non-equivalent norm.event_time, and no-event_time norm do NOT suppress 2330 on DAY.
    if date_key == "trade_date":
        guard_lines = [
            ("explicit_body_date", _line(json.dumps(dict(b_no_sess, date=DAY)), normalized_row={"symbol": "2330.TWSE", "trade_date": next_day, "event_time": norm_evt, "trading_status": "not_traded"})),
            ("contra_session", _line(json.dumps(dict(b_no_sess, session_date=DAY)), normalized_row={"symbol": "2330.TWSE", "trade_date": next_day, "event_time": norm_evt, "trading_status": "not_traded"})),
            ("foreign_sym", _line(json.dumps(b_no_sess), normalized_row={"symbol": "6488.TWSE", "trade_date": next_day, "event_time": norm_evt, "trading_status": "not_traded"})),
            ("diff_inst_0001", _line(json.dumps(b_no_sess), normalized_row={"symbol": "2330.TWSE", "trade_date": next_day, "event_time": "2026-11-11T00:00:01+08:00", "trading_status": "not_traded"})),
            ("diff_inst_0630Z", _line(json.dumps(b_no_sess), normalized_row={"symbol": "2330.TWSE", "trade_date": next_day, "event_time": "2026-11-11T06:30:00Z", "trading_status": "not_traded"})),
            ("no_norm_evt", _line(json.dumps(b_no_sess), normalized_row={"symbol": "2330.TWSE", "trade_date": next_day, "trading_status": "not_traded"})),
        ]
        for gtag, gline in guard_lines:
            goff = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"eq_nt_g_{gtag}", [gline]), reader="run_files")
            assert len(goff.rows_for("2330", DAY)) == 1


@pytest.mark.parametrize(
    "outer_date_key,outer_bad_val",
    [
        ("date", "N/A"),
        ("trade_date", "N/A"),
        ("as_of_date", "N/A"),
        ("session_date", "N/A"),
        ("date", "not-a-date"),
    ],
)
def test_p1_unparseable_outer_date_retains_same_day_cross_market_and_norm_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outer_date_key: str,
    outer_bad_val: str,
) -> None:
    """Codex P1: unparseable outer date (e.g. date='N/A') never drops same-day inner body + normalized_row evidence."""
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    line_a = _line(_quote("2330.TWSE", market="TW"))
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean_twse", [line_a]),
        reader="run_files",
    )

    def _assert_pair_outcome(
        case_tag: str,
        first_line: str,
        second_line: str,
        expected_outcome: str,
        expected_reason: str,
        *,
        expected_rf_claims: tuple[str, ...] | None = None,
        check_report: bool = True,
        check_reruns: bool = True,
    ) -> None:
        lines = [first_line, second_line]
        hashes = [hashlib.sha256(x.encode("utf-8")).hexdigest() for x in lines]
        db_root = tmp_path / f"{case_tag}_dbs"
        wr = DailyBarsStore(db_root).write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(x))) for x in lines],
            ingest_run_id="run",
        )
        assert wr["rows"] == 2
        assert wr["rejected"] == {}
        db_off = OfficialDaily.from_snapshot(db_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
        db_st = _store(tmp_path / f"{case_tag}_db_st")
        db_st.put_symbol_day("2330", DAY, _bars())
        db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
        assert db_res.outcome == expected_outcome
        assert db_res.reason == expected_reason
        assert read_reconciled_rows(db_st, "2330", DAY) == []

        rf_root = _write_run_files(tmp_path / f"{case_tag}_rf", lines)
        full_off = OfficialDaily.from_snapshot(rf_root, reader="run_files")
        scoped_off = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
        for off_view in (full_off, scoped_off):
            rows = off_view.rows_for("2330", DAY)
            assert len(rows) >= 2
            if expected_rf_claims is not None:
                assert any(r.market_claims == expected_rf_claims for r in rows)

        if check_report:
            rep_min = tmp_path / f"{case_tag}_rep_min"
            rep_st = _store(rep_min)
            rep_st.put_symbol_day("2330", DAY, _bars())
            before = _snapshot(rf_root)
            rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
            assert _snapshot(rf_root) == before
            assert rep["summary"]["outcome_counts"] == {expected_outcome: 1}

        st = _store(tmp_path / f"{case_tag}_st")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, full_off, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == expected_outcome
        assert res.reason == expected_reason
        assert read_reconciled_rows(st, "2330", DAY) == []
        if expected_outcome == "official_row_conflict":
            ref_hashes = {r["line_sha256"] for r in res.source_refs.get("official", [])}
            assert set(hashes) <= ref_hashes
            assert len((res.official or {}).get("rows", [])) >= 2

        q_st = _store(tmp_path / f"{case_tag}_q_st")
        q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
        rm = readmit_after_refetch(q_st, full_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == expected_outcome
        assert rm.reason == expected_reason
        assert read_reconciled_rows(q_st, "2330", DAY) == []

        if check_reruns:
            pass_st = _store(tmp_path / f"{case_tag}_pass_st")
            pass_st.put_symbol_day("2330", DAY, _bars())
            assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
            rerun = reconcile_symbol_day(pass_st, full_off, "2330", DAY, CFG, clock=lambda: t_1000)
            assert rerun.outcome == expected_outcome
            assert read_reconciled_rows(pass_st, "2330", DAY) == []

            rp_st = _store(tmp_path / f"{case_tag}_rp_st")
            rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert reconcile_symbol_day(rp_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
            assert readmit_after_refetch(
                rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_0900 + timedelta(minutes=45)
            ).outcome == "pass"
            rp_rerun = reconcile_symbol_day(rp_st, full_off, "2330", DAY, CFG, clock=lambda: t_1000)
            assert rp_rerun.outcome == expected_outcome
            assert read_reconciled_rows(rp_st, "2330", DAY) == []

    # 1. Cross-market TPEX claim under outer unparseable date in both orders.
    b_tpex = _line(
        json.dumps(_quote("2330", market="TW")),
        normalized_row={"symbol": "2330.TPEX", "session_date": DAY},
        **{outer_date_key: outer_bad_val},
    )
    for order_tag, (l1, l2) in (("ab", (line_a, b_tpex)), ("ba", (b_tpex, line_a))):
        _assert_pair_outcome(
            f"tpex_{order_tag}",
            l1,
            l2,
            "official_row_conflict",
            "conflicting_official_markets",
            expected_rf_claims=("TPEX",),
        )

    # 2. Additional date/shape variants & 2330.TW OHLCV / availability / not_traded overrides on date='N/A'.
    if outer_date_key == "date" and outer_bad_val == "N/A":
        b_no_sess = _line(
            json.dumps(_quote("2330", market="TW")),
            normalized_row={"symbol": "2330.TPEX"},
            date="N/A",
        )
        b_evt_same = _quote("2330", market="TW", event_time=f"{DAY}T06:30:00Z")
        del b_evt_same["date"]
        line_evt_same = _line(
            json.dumps(b_evt_same),
            normalized_row={"symbol": "2330.TPEX", "session_date": DAY},
            date="N/A",
        )
        b_evt_next = _quote("2330", market="TW", event_time="2026-11-11T06:30:00Z")
        del b_evt_next["date"]
        line_evt_next = _line(
            json.dumps(b_evt_next),
            normalized_row={"symbol": "2330.TPEX", "trade_date": DAY},
            date="N/A",
        )
        for v_tag, extra_line in (
            ("no_sess", b_no_sess),
            ("body_evt_same", line_evt_same),
            ("body_evt_next", line_evt_next),
        ):
            for order_tag, (l1, l2) in (("ab", (line_a, extra_line)), ("ba", (extra_line, line_a))):
                _assert_pair_outcome(
                    f"shape_{v_tag}_{order_tag}",
                    l1,
                    l2,
                    "official_row_conflict",
                    "conflicting_official_markets",
                    expected_rf_claims=("TPEX",),
                    check_reruns=False,
                )

        b_close = _line(
            json.dumps(_quote("2330", market="TW")),
            normalized_row={"symbol": "2330.TW", "session_date": DAY, "close": 107},
            date="N/A",
        )
        b_vol = _line(
            json.dumps(_quote("2330", market="TW")),
            normalized_row={"symbol": "2330.TW", "session_date": DAY, "volume": 50000},
            date="N/A",
        )
        b_avail_2099 = _line(
            json.dumps(_quote("2330", market="TW")),
            normalized_row={"symbol": "2330.TW", "session_date": DAY, "available_time": "2099-11-10T06:30:00Z"},
            date="N/A",
        )
        for o_tag, second_line, exp_out, exp_rsn in (
            ("close107", b_close, "official_row_conflict", "conflicting_official_rows"),
            ("vol50000", b_vol, "official_row_conflict", "conflicting_official_rows"),
            ("avail2099", b_avail_2099, "pending_official", "official_row_not_yet_available"),
        ):
            for order_tag, (l1, l2) in (("ab", (line_a, second_line)), ("ba", (second_line, line_a))):
                _assert_pair_outcome(f"{o_tag}_{order_tag}", l1, l2, exp_out, exp_rsn)

        # Late 11:00Z available_time holds pending at 09:00Z/10:00Z and passes at 12:00Z in both orders.
        b_avail_1100 = _line(
            json.dumps(_quote("2330", market="TW")),
            normalized_row={"symbol": "2330.TW", "session_date": DAY, "available_time": f"{DAY}T11:00:00Z"},
            date="N/A",
        )
        for order_tag, (l1, l2) in (("ab", (line_a, b_avail_1100)), ("ba", (b_avail_1100, line_a))):
            _assert_pair_outcome(
                f"avail1100_{order_tag}",
                l1,
                l2,
                "pending_official",
                "official_row_not_yet_available",
                check_report=False,
                check_reruns=False,
            )
            ok_rf = tmp_path / f"avail1100_{order_tag}_rf"
            ok_off = OfficialDaily.from_snapshot(ok_rf, reader="run_files")
            ok_st = _store(tmp_path / f"avail1100_ok_{order_tag}")
            ok_st.put_symbol_day("2330", DAY, _bars())
            ok_res = reconcile_symbol_day(ok_st, ok_off, "2330", DAY, CFG, clock=lambda: t_1200)
            assert ok_res.outcome == "pass"
            assert len(read_reconciled_rows(ok_st, "2330", DAY)) == 271

        # Same-day normalized_row trading_status='not_traded' suppresses the row on both readers.
        b_nt = _line(
            json.dumps(_quote("2330", market="TW")),
            normalized_row={"symbol": "2330.TWSE", "session_date": DAY, "trading_status": "not_traded"},
            date="N/A",
        )
        nt_wr = DailyBarsStore(tmp_path / "nt_dbs").write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(b_nt)))],
            ingest_run_id="run",
        )
        assert nt_wr["days_written"] == []
        assert nt_wr["rejected"].get("contradictory_status") == 1
        nt_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "nt_rf", [b_nt]), reader="run_files")
        assert nt_off.rows_for("2330", DAY) == []


def test_p1_unparseable_outer_date_positive_controls_and_isolation_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legal same-market controls pass while invalid outer meta, foreign/other-day, coarse, and provisional guards hold."""
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    line_a = _line(_quote("2330.TWSE", market="TW"))
    vol = REGULAR + sum(CATS.values())

    # 1. Legal same-market TWSE pair and TWSE volume-component control under outer date='N/A'.
    b_twse = _line(
        json.dumps(_quote("2330", market="TW")),
        normalized_row={"symbol": "2330.TWSE", "session_date": DAY},
        date="N/A",
    )
    for order_tag, lines in (("ab", [line_a, b_twse]), ("ba", [b_twse, line_a])):
        db_root = tmp_path / f"pos_db_{order_tag}"
        wr = DailyBarsStore(db_root).write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(x))) for x in lines],
            ingest_run_id="run",
        )
        assert wr["rows"] == 1
        assert wr["rejected"] == {}
        rf_root = _write_run_files(tmp_path / f"pos_rf_{order_tag}", lines)
        for rdr, root in (("daily_bars", db_root), ("run_files", rf_root)):
            off = OfficialDaily.from_snapshot(root, reader=rdr, session_date=DAY, symbols=["2330"])
            st = _store(tmp_path / f"pos_st_{order_tag}_{rdr}")
            st.put_symbol_day("2330", DAY, _bars())
            assert reconcile_symbol_day(st, off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
            assert len(read_reconciled_rows(st, "2330", DAY)) == 271

            q_st = _store(tmp_path / f"pos_q_{order_tag}_{rdr}")
            q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert reconcile_symbol_day(q_st, off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
            assert readmit_after_refetch(q_st, off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000).outcome == "pass"
            assert len(read_reconciled_rows(q_st, "2330", DAY)) == 271

        rep_min = tmp_path / f"pos_rep_{order_tag}"
        _store(rep_min).put_symbol_day("2330", DAY, _bars())
        rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
        assert rep["summary"]["outcome_counts"] == {"pass": 1}

    comp_line = _line(
        json.dumps(_quote("2330", market="TW", volume=vol)),
        normalized_row={"symbol": "2330.TWSE", "session_date": DAY},
        date="N/A",
    )
    comp_rf = _write_run_files(tmp_path / "comp_rf", [comp_line], components=_twse_components("2330"))
    comp_st = _store(tmp_path / "comp_st")
    comp_st.put_symbol_day("2330", DAY, _bars())
    comp_res = reconcile_symbol_day(
        comp_st,
        OfficialDaily.from_snapshot(comp_rf, reader="run_files"),
        "2330",
        DAY,
        CFG,
        clock=lambda: t_0900,
    )
    assert comp_res.outcome == "pass"
    assert comp_res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
    assert len(read_reconciled_rows(comp_st, "2330", DAY)) == 271

    # 2. Invalid outer metadata (date='N/A') never leaks market, symbol, close, volume, available_time, or not_traded.
    bare_inner = _line(
        json.dumps(_quote("2330", market="TW", volume=vol)),
        normalized_row={"symbol": "2330", "session_date": DAY},
        date="N/A",
        market="TWSE",
        symbol="2330.TWSE",
        venue="TWSE",
        available_time="2099-11-10T06:30:00Z",
    )
    bare_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "bare_guard_rf", [bare_inner], components=_twse_components("2330")),
        reader="run_files",
    )
    bare_rows = bare_off.rows_for("2330", DAY)
    assert len(bare_rows) == 1
    assert bare_rows[0].market is None
    assert bare_rows[0].market_claims == ()
    bare_st = _store(tmp_path / "bare_guard_st")
    bare_st.put_symbol_day("2330", DAY, _bars())
    bare_res = reconcile_symbol_day(bare_st, bare_off, "2330", DAY, CFG, clock=lambda: t_0900)
    assert bare_res.outcome == "fail"
    assert bare_res.reason == "volume_basis_unavailable"
    assert read_reconciled_rows(bare_st, "2330", DAY) == []

    # Valid inner TWSE is not poisoned by invalid outer close/volume/available_time/not_traded/TPEX under date='N/A'.
    clean_inner = _line(
        json.dumps(_quote("2330", market="TW", volume=vol)),
        normalized_row={"symbol": "2330.TWSE", "session_date": DAY},
        date="N/A",
        symbol="2330.TPEX",
        market="TPEX",
        close=107,
        volume=50000,
        available_time="2099-11-10T06:30:00Z",
        trading_status="not_traded",
    )
    clean_inner_rf = _write_run_files(tmp_path / "clean_inner_rf", [clean_inner], components=_twse_components("2330"))
    clean_inner_st = _store(tmp_path / "clean_inner_st")
    clean_inner_st.put_symbol_day("2330", DAY, _bars())
    ci_res = reconcile_symbol_day(
        clean_inner_st,
        OfficialDaily.from_snapshot(clean_inner_rf, reader="run_files"),
        "2330",
        DAY,
        CFG,
        clock=lambda: t_0900,
    )
    assert ci_res.outcome == "pass"
    assert len(read_reconciled_rows(clean_inner_st, "2330", DAY)) == 271

    # Invalid outer date='N/A' never supplies missing inner symbol or missing inner volume.
    no_sym_inner = _quote("2330", market="TW")
    no_sym_inner.pop("symbol")
    no_vol_inner = _quote("2330.TWSE", market="TW")
    no_vol_inner.pop("volume")
    for miss_tag, miss_line in (
        ("missing_sym", _line(json.dumps(no_sym_inner), normalized_row={"session_date": DAY}, symbol="2330.TWSE", date="N/A")),
        ("missing_vol", _line(json.dumps(no_vol_inner), normalized_row={"symbol": "2330.TWSE", "session_date": DAY}, volume=vol, date="N/A")),
    ):
        miss_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"miss_{miss_tag}", [miss_line]), reader="run_files")
        assert miss_off.rows_for("2330", DAY) == []

    # 3. Proven other-day outer date, foreign stock, other/malformed norm session_date, coarse TW, and provisional stay blocked.
    for guard_tag, guard_line in (
        ("proven_other_outer", _line(json.dumps(_quote("2330", market="TW", volume=vol)), normalized_row={"symbol": "2330.TWSE"}, date="2026-11-09")),
        ("outer_na_other_session", _line(json.dumps(_quote("2330", market="TW", volume=vol)), normalized_row={"symbol": "2330.TWSE"}, date="N/A", session_date="2026-11-09")),
        ("other_norm_session", _line(json.dumps(_quote("2330", market="TW", volume=vol)), normalized_row={"symbol": "2330.TWSE", "session_date": "2026-11-09"}, date="N/A")),
        ("bad_norm_session", _line(json.dumps(_quote("2330", market="TW", volume=vol)), normalized_row={"symbol": "2330.TWSE", "session_date": "not-a-date"}, date="N/A")),
        ("foreign_norm_sym", _line(json.dumps(_quote("2330", market="TW", volume=vol)), normalized_row={"symbol": "6488.TWSE", "session_date": DAY}, date="N/A")),
        ("coarse_tw_norm", _line(json.dumps(_quote("2330", market="TW", volume=vol)), normalized_row={"symbol": "2330.TW", "session_date": DAY}, date="N/A")),
    ):
        g_rf = _write_run_files(tmp_path / f"guard_{guard_tag}", [guard_line], components=_twse_components("2330"))
        g_off = OfficialDaily.from_snapshot(g_rf, reader="run_files")
        g_rows = g_off.rows_for("2330", DAY)
        assert all(r.market is None and r.market_claims == () for r in g_rows)
        g_st = _store(tmp_path / f"guard_st_{guard_tag}")
        g_st.put_symbol_day("2330", DAY, _bars())
        g_res = reconcile_symbol_day(g_st, g_off, "2330", DAY, CFG, clock=lambda: t_0900)
        assert g_res.outcome != "pass"
        assert read_reconciled_rows(g_st, "2330", DAY) == []

    prov_line = _line(
        json.dumps(_quote("2330", market="TW")),
        normalized_row={"symbol": "2330.TPEX", "session_date": DAY},
        date="N/A",
        collector_close={"provisional": True},
    )
    prov_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "prov_rf", [prov_line]), reader="run_files")
    assert prov_off.rows_for("2330", DAY) == []
    assert prov_off.line_counts["provisional_non_official"] == 1


@pytest.mark.parametrize("outer_sym", ["6488", 6488])
def test_p1_foreign_outer_symbol_inner_merged_repro_and_variants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outer_sym: str | int,
) -> None:
    """Codex P1: foreign outer metadata.symbol never drops self-sufficient inner body + normalized_row evidence."""
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    t_1200 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    line_a = _line(_quote("2330.TWSE", market="TW"))
    clean_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "clean_twse", [line_a]),
        reader="run_files",
    )

    def _assert_pair_outcome(
        case_tag: str,
        first_line: str,
        second_line: str,
        expected_outcome: str,
        expected_reason: str,
        *,
        expected_rf_claims: tuple[str, ...] | None = None,
        check_report: bool = True,
        check_reruns: bool = True,
    ) -> None:
        lines = [first_line, second_line]
        hashes = [hashlib.sha256(x.encode("utf-8")).hexdigest() for x in lines]
        db_root = tmp_path / f"{case_tag}_dbs"
        wr = DailyBarsStore(db_root).write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(x))) for x in lines],
            ingest_run_id="run",
        )
        assert wr["rows"] == 2
        assert wr["rejected"] == {}
        db_off = OfficialDaily.from_snapshot(db_root, reader="daily_bars", session_date=DAY, symbols=["2330"])
        db_st = _store(tmp_path / f"{case_tag}_db_st")
        db_st.put_symbol_day("2330", DAY, _bars())
        db_res = reconcile_symbol_day(db_st, db_off, "2330", DAY, CFG, clock=lambda: t_0900)
        assert db_res.outcome == expected_outcome
        assert db_res.reason == expected_reason
        assert read_reconciled_rows(db_st, "2330", DAY) == []

        rf_root = _write_run_files(tmp_path / f"{case_tag}_rf", lines)
        full_off = OfficialDaily.from_snapshot(rf_root, reader="run_files")
        scoped_off = OfficialDaily.from_snapshot(rf_root, reader="run_files", session_date=DAY, symbols=["2330"])
        for off_view in (full_off, scoped_off):
            assert all(
                r.identity_conflict and r.market is None and r.market_claims == ()
                for r in off_view.rows_for("6488", DAY)
            )
            rows = off_view.rows_for("2330", DAY)
            assert len(rows) >= 2
            if expected_rf_claims is not None:
                assert any(r.market_claims == expected_rf_claims for r in rows)

        if check_report:
            rep_min = tmp_path / f"{case_tag}_rep_min"
            _store(rep_min).put_symbol_day("2330", DAY, _bars())
            before = _snapshot(rf_root)
            rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
            assert _snapshot(rf_root) == before
            assert rep["summary"]["outcome_counts"] == {expected_outcome: 1}

        st = _store(tmp_path / f"{case_tag}_st")
        st.put_symbol_day("2330", DAY, _bars())
        res = reconcile_symbol_day(st, full_off, "2330", DAY, CFG, clock=lambda: t_0900)
        assert res.outcome == expected_outcome
        assert res.reason == expected_reason
        assert read_reconciled_rows(st, "2330", DAY) == []
        if expected_outcome == "official_row_conflict":
            ref_hashes = {r["line_sha256"] for r in res.source_refs.get("official", [])}
            assert set(hashes) <= ref_hashes
            assert len((res.official or {}).get("rows", [])) >= 2

        q_st = _store(tmp_path / f"{case_tag}_q_st")
        q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
        assert reconcile_symbol_day(q_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
        rm = readmit_after_refetch(q_st, full_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000)
        assert rm.outcome == expected_outcome
        assert rm.reason == expected_reason
        assert read_reconciled_rows(q_st, "2330", DAY) == []

        if check_reruns:
            pass_st = _store(tmp_path / f"{case_tag}_pass_st")
            pass_st.put_symbol_day("2330", DAY, _bars())
            assert reconcile_symbol_day(pass_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
            rerun = reconcile_symbol_day(pass_st, full_off, "2330", DAY, CFG, clock=lambda: t_1000)
            assert rerun.unchanged is False
            assert rerun.outcome == expected_outcome
            assert rerun.reason == expected_reason
            assert read_reconciled_rows(pass_st, "2330", DAY) == []

            rp_st = _store(tmp_path / f"{case_tag}_rp_st")
            rp_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert reconcile_symbol_day(rp_st, clean_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
            assert readmit_after_refetch(
                rp_st, clean_off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_0900 + timedelta(minutes=45)
            ).outcome == "pass"
            rp_rerun = reconcile_symbol_day(rp_st, full_off, "2330", DAY, CFG, clock=lambda: t_1000)
            assert rp_rerun.unchanged is False
            assert rp_rerun.outcome == expected_outcome
            assert rp_rerun.reason == expected_reason
            assert read_reconciled_rows(rp_st, "2330", DAY) == []

    # Case 1: exact Codex Repro 1 in both orders.
    b_tpex = _quote("2330.TPEX", market="TW")
    v_tpex = b_tpex.pop("volume")
    line_b = _line(json.dumps(b_tpex), normalized_row={"trade_date": DAY, "volume": v_tpex}, symbol=outer_sym)
    for order_tag, (l1, l2) in (("ab", (line_a, line_b)), ("ba", (line_b, line_a))):
        _assert_pair_outcome(
            f"repro1_{order_tag}",
            l1,
            l2,
            "official_row_conflict",
            "conflicting_official_markets",
            expected_rf_claims=("TPEX",),
        )

    # Case 2 & Case 3 run fully on string outer_sym="6488" (and numeric 6488 covered on Case 1 + close107/avail1100).
    if outer_sym == "6488":
        # Case 2: Date/symbol shape variants under outer symbol="6488" in both orders.
        b_next_evt = _quote("2330.TPEX", market="TW", event_time="2026-11-11T06:30:00Z")
        v_next_evt = b_next_evt.pop("volume")
        del b_next_evt["date"]

        b_canon = _quote("2330", market="TW", symbol_canonical="2330.TPEX")
        v_canon = b_canon.pop("volume")
        del b_canon["symbol"]

        b_na_date = _quote("2330.TPEX", market="TW", day="N/A")
        v_na_date = b_na_date.pop("volume")

        shape_variants = (
            ("no_norm_date", _line(json.dumps(b_tpex), normalized_row={"volume": v_tpex}, symbol="6488")),
            ("norm_next_evt", _line(json.dumps(b_tpex), normalized_row={"volume": v_tpex, "event_time": "2026-11-11T06:30:00Z"}, symbol="6488")),
            ("body_next_evt", _line(json.dumps(b_next_evt), normalized_row={"trade_date": DAY, "volume": v_next_evt}, symbol="6488")),
            ("body_canon_only", _line(json.dumps(b_canon), normalized_row={"trade_date": DAY, "volume": v_canon}, symbol="6488")),
            ("body_na_date", _line(json.dumps(b_na_date), normalized_row={"trade_date": DAY, "volume": v_na_date}, symbol="6488")),
        )
        for v_tag, v_line in shape_variants:
            for order_tag, (l1, l2) in (("ab", (line_a, v_line)), ("ba", (v_line, line_a))):
                _assert_pair_outcome(
                    f"shape_{v_tag}_{order_tag}",
                    l1,
                    l2,
                    "official_row_conflict",
                    "conflicting_official_markets",
                    expected_rf_claims=("TPEX",),
                    check_reruns=False,
                )

    # Case 3: Codex Repro 2a & 2b — complete b=_quote("2330.TW", market="TW") with outer symbol="6488".
    b_tw_close = _line(
        json.dumps(_quote("2330.TW", market="TW")),
        normalized_row={"trade_date": DAY, "close": 107},
        symbol=outer_sym,
    )
    for order_tag, (l1, l2) in (("ab", (line_a, b_tw_close)), ("ba", (b_tw_close, line_a))):
        _assert_pair_outcome(
            f"tw_close107_{order_tag}",
            l1,
            l2,
            "official_row_conflict",
            "conflicting_official_rows",
            check_reruns=(outer_sym == "6488"),
        )

    if outer_sym == "6488":
        b_tw_2099 = _line(
            json.dumps(_quote("2330.TW", market="TW")),
            normalized_row={"trade_date": DAY, "available_time": "2099-01-01T06:30:00Z"},
            symbol="6488",
        )
        for order_tag, (l1, l2) in (("ab", (line_a, b_tw_2099)), ("ba", (b_tw_2099, line_a))):
            _assert_pair_outcome(
                f"avail2099_td_{order_tag}",
                l1,
                l2,
                "pending_official",
                "official_row_not_yet_available",
                check_report=True,
                check_reruns=True,
            )

    avail_variants: list[tuple[str, str]] = [
        (
            "avail1100_td",
            _line(
                json.dumps(_quote("2330.TW", market="TW")),
                normalized_row={"trade_date": DAY, "available_time": f"{DAY}T11:00:00Z"},
                symbol=outer_sym,
            ),
        )
    ]
    if outer_sym == "6488":
        b_tw_vol = _line(
            json.dumps(_quote("2330.TW", market="TW")),
            normalized_row={"trade_date": DAY, "volume": 50000},
            symbol="6488",
        )
        for order_tag, (l1, l2) in (("ab", (line_a, b_tw_vol)), ("ba", (b_tw_vol, line_a))):
            _assert_pair_outcome(
                f"tw_vol50000_{order_tag}",
                l1,
                l2,
                "official_row_conflict",
                "conflicting_official_rows",
            )
        avail_variants.extend([
            (
                "avail1100_nodate",
                _line(
                    json.dumps(_quote("2330.TW", market="TW")),
                    normalized_row={"available_time": f"{DAY}T11:00:00Z"},
                    symbol="6488",
                ),
            ),
            (
                "avail1100_evt",
                _line(
                    json.dumps(_quote("2330.TW", market="TW")),
                    normalized_row={"event_time": "2026-11-11T06:30:00Z", "available_time": f"{DAY}T11:00:00Z"},
                    symbol="6488",
                ),
            ),
        ])

    for av_tag, av_line in avail_variants:
        for order_tag, (l1, l2) in (("ab", (line_a, av_line)), ("ba", (av_line, line_a))):
            _assert_pair_outcome(
                f"{av_tag}_{order_tag}",
                l1,
                l2,
                "pending_official",
                "official_row_not_yet_available",
                check_report=False,
                check_reruns=(av_tag == "avail1100_td" and outer_sym == "6488"),
            )
            ok_rf = tmp_path / f"{av_tag}_{order_tag}_rf"
            ok_off = OfficialDaily.from_snapshot(ok_rf, reader="run_files")
            ok_st = _store(tmp_path / f"{av_tag}_ok_{order_tag}")
            ok_st.put_symbol_day("2330", DAY, _bars())
            ok_res = reconcile_symbol_day(ok_st, ok_off, "2330", DAY, CFG, clock=lambda: t_1200)
            assert ok_res.outcome == "pass"
            assert len(read_reconciled_rows(ok_st, "2330", DAY)) == 271

    if outer_sym == "6488":
        nt_line = _line(
            json.dumps(_quote("2330.TWSE", market="TW")),
            normalized_row={"trade_date": DAY, "trading_status": "not_traded"},
            symbol="6488",
        )
        nt_wr = DailyBarsStore(tmp_path / "nt_dbs").write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(nt_line)))],
            ingest_run_id="run",
        )
        assert nt_wr["days_written"] == []
        assert nt_wr["rejected"].get("contradictory_status") == 1
        nt_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "nt_rf", [nt_line]), reader="run_files")
        assert nt_off.rows_for("2330", DAY) == []


def test_p1_foreign_outer_symbol_inner_merged_controls_and_no_borrow_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legal same-market controls pass while foreign outer metadata never lends or poisons inner rows."""
    pytest.importorskip("pyarrow")
    from services.source_ingestion.daily_bars_completion import effective_metadata
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    t_0900 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    t_1000 = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    fresh_bars = _bars(fetched=f"{DAY}T09:30:00Z")
    line_a = _line(_quote("2330.TWSE", market="TW"))
    vol = REGULAR + sum(CATS.values())

    # 1. Legal same-market TWSE pair and single-row TWSE component control under outer symbol="6488".
    b_twse = _quote("2330.TWSE", market="TW")
    v_twse = b_twse.pop("volume")
    line_b_twse = _line(json.dumps(b_twse), normalized_row={"trade_date": DAY, "volume": v_twse}, symbol="6488")
    for order_tag, lines in (("ab", [line_a, line_b_twse]), ("ba", [line_b_twse, line_a])):
        db_root = tmp_path / f"pos_db_{order_tag}"
        wr = DailyBarsStore(db_root).write_records(
            [SimpleNamespace(source_id="s", metadata=effective_metadata(json.loads(x))) for x in lines],
            ingest_run_id="run",
        )
        assert wr["rows"] == 1
        assert wr["rejected"] == {}
        rf_root = _write_run_files(tmp_path / f"pos_rf_{order_tag}", lines)
        for rdr, root in (("daily_bars", db_root), ("run_files", rf_root)):
            off = OfficialDaily.from_snapshot(root, reader=rdr, session_date=DAY, symbols=["2330"])
            assert off.rows_for("6488", DAY) == []
            st = _store(tmp_path / f"pos_st_{order_tag}_{rdr}")
            st.put_symbol_day("2330", DAY, _bars())
            assert reconcile_symbol_day(st, off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
            assert len(read_reconciled_rows(st, "2330", DAY)) == 271

            q_st = _store(tmp_path / f"pos_q_{order_tag}_{rdr}")
            q_st.put_symbol_day("2330", DAY, _bars(close=120.0))
            assert reconcile_symbol_day(q_st, off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "fail"
            assert readmit_after_refetch(q_st, off, "2330", DAY, fresh_bars, CFG, clock=lambda: t_1000).outcome == "pass"
            assert len(read_reconciled_rows(q_st, "2330", DAY)) == 271

        rep_min = tmp_path / f"pos_rep_{order_tag}"
        _store(rep_min).put_symbol_day("2330", DAY, _bars())
        rep = report.build_report(rep_min, rf_root, None, 10, ["2330"])
        assert rep["summary"]["outcome_counts"] == {"pass": 1}

    b_comp = _quote("2330.TWSE", market="TW", volume=vol)
    b_comp.pop("volume")
    comp_line = _line(json.dumps(b_comp), normalized_row={"trade_date": DAY, "volume": vol}, symbol="6488")
    comp_rf = _write_run_files(tmp_path / "comp_rf", [comp_line], components=_twse_components("2330"))
    comp_st = _store(tmp_path / "comp_st")
    comp_st.put_symbol_day("2330", DAY, _bars())
    comp_res = reconcile_symbol_day(
        comp_st,
        OfficialDaily.from_snapshot(comp_rf, reader="run_files"),
        "2330",
        DAY,
        CFG,
        clock=lambda: t_0900,
    )
    assert comp_res.outcome == "pass"
    assert comp_res.source_refs["volume_basis"]["comparable_volume"] == str(REGULAR)
    assert len(read_reconciled_rows(comp_st, "2330", DAY)) == 271

    # 2. Foreign outer metadata (symbol="6488") never poisons inner 2330.TWSE row with outer market/OHLCV/avail/not_traded.
    b_clean = _quote("2330.TWSE", market="TW", volume=vol)
    b_clean.pop("volume")
    poison_line = _line(
        json.dumps(b_clean),
        normalized_row={"trade_date": DAY, "volume": vol},
        symbol="6488",
        market="TPEX",
        venue="TPEX",
        close=107,
        volume=50000,
        available_time="2099-01-01T06:30:00Z",
        trading_status="not_traded",
    )
    poison_rf = _write_run_files(tmp_path / "poison_rf", [poison_line], components=_twse_components("2330"))
    poison_off = OfficialDaily.from_snapshot(poison_rf, reader="run_files")
    assert poison_off.rows_for("6488", DAY) == []
    poison_st = _store(tmp_path / "poison_st")
    poison_st.put_symbol_day("2330", DAY, _bars())
    assert reconcile_symbol_day(poison_st, poison_off, "2330", DAY, CFG, clock=lambda: t_0900).outcome == "pass"
    assert len(read_reconciled_rows(poison_st, "2330", DAY)) == 271

    # 3. Bare 2330 body + symbol-less norm(venue="TWSE") under outer symbol="6488" never lends TWSE.
    b_bare = _quote("2330", market="TW", volume=vol)
    b_bare.pop("volume")
    bare_line = _line(
        json.dumps(b_bare),
        normalized_row={"trade_date": DAY, "volume": vol, "venue": "TWSE"},
        symbol="6488",
    )
    bare_off = OfficialDaily.from_snapshot(
        _write_run_files(tmp_path / "bare_rf", [bare_line], components=_twse_components("2330")),
        reader="run_files",
    )
    bare_rows = bare_off.rows_for("2330", DAY)
    assert len(bare_rows) == 1
    assert bare_rows[0].market is None
    assert bare_rows[0].market_claims == ()
    bare_st = _store(tmp_path / "bare_st")
    bare_st.put_symbol_day("2330", DAY, _bars())
    bare_res = reconcile_symbol_day(bare_st, bare_off, "2330", DAY, CFG, clock=lambda: t_0900)
    assert bare_res.outcome == "fail"
    assert bare_res.reason == "volume_basis_unavailable"
    assert read_reconciled_rows(bare_st, "2330", DAY) == []

    # 4. Foreign outer symbol="6488" never supplies missing inner volume/close/symbol/trade_date or empty norm.symbol override.
    b_no_vol = _quote("2330.TWSE", market="TW")
    b_no_vol.pop("volume")
    b_no_close = _quote("2330.TWSE", market="TW")
    b_no_close.pop("close")
    b_no_sym = _quote("2330.TWSE", market="TW")
    b_no_sym.pop("symbol")
    b_no_date = _quote("2330.TWSE", market="TW")
    b_no_date.pop("date")

    for miss_tag, miss_line in (
        ("miss_vol", _line(json.dumps(b_no_vol), normalized_row={"trade_date": DAY}, symbol="6488", volume=vol)),
        ("miss_close", _line(json.dumps(b_no_close), normalized_row={"trade_date": DAY}, symbol="6488", close=104)),
        ("miss_sym", _line(json.dumps(b_no_sym), normalized_row={"trade_date": DAY}, symbol="6488")),
        ("miss_date", _line(json.dumps(b_no_date), normalized_row={"volume": vol}, symbol="6488", trade_date=DAY)),
        ("cleared_norm_sym", _line(json.dumps(b_no_vol), normalized_row={"symbol": "", "trade_date": DAY, "volume": vol}, symbol="6488")),
    ):
        miss_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"miss_{miss_tag}", [miss_line]), reader="run_files")
        assert miss_off.rows_for("2330", DAY) == []
        if miss_tag != "miss_sym":
            assert miss_off.rows_for("6488", DAY) == []

    # 5. Explicit foreign norm.symbol, other-day norm.trade_date, and provisional remain blocked/skipped.
    for guard_tag, guard_line in (
        ("foreign_norm_sym", _line(json.dumps(b_no_vol), normalized_row={"symbol": "6488.TWSE", "trade_date": DAY, "volume": vol}, symbol="6488")),
        ("other_norm_day", _line(json.dumps(b_no_vol), normalized_row={"trade_date": "2026-11-09", "volume": vol}, symbol="6488")),
    ):
        g_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / f"guard_{guard_tag}", [guard_line]), reader="run_files")
        assert g_off.rows_for("2330", DAY) == []

    prov_line = _line(
        json.dumps(b_no_vol),
        normalized_row={"trade_date": DAY, "volume": vol},
        symbol="6488",
        collector_close={"provisional": True},
    )
    prov_off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / "prov_rf", [prov_line]), reader="run_files")
    assert prov_off.rows_for("2330", DAY) == []
    assert prov_off.line_counts["provisional_non_official"] == 1


@pytest.mark.parametrize("outer_key", ["date", "trade_date", "as_of_date", "session_date"])
@pytest.mark.parametrize("reverse", [False, True])
def test_matching_inner_session_under_stale_outer_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outer_key: str, reverse: bool,
) -> None:
    """The inner date and session agree. Neither the date nor the volume comes from metadata."""
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    a = _line(_quote("2330.TWSE", market="TW"))
    body = _quote("2330.TPEX", market="TW")
    norm = {"symbol": body["symbol"], "session_date": DAY, "volume": body.pop("volume")}
    b = _line(json.dumps(body), normalized_row=norm, **{outer_key: "2026-11-09"})
    _assert_merged_pair_cross_path(
        tmp_path, "split", [b, a] if reverse else [a, b],
        "official_row_conflict", "conflicting_official_markets", expected_markets=["TPEX", "TWSE"],
    )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("override", ["close", "future", "boundary"])
def test_inner_overrides_under_stale_outer_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: str, reverse: bool,
) -> None:
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", "run_files")
    a = _line(_quote("2330.TWSE", market="TW"))
    body = _quote("2330.TW", market="TW")
    norm = {"symbol": body["symbol"], "session_date": DAY}
    boundary = datetime(2026, 11, 10, 11, tzinfo=timezone.utc)
    if override == "close":
        norm["close"] = 105
        outcome, reason = "official_row_conflict", "conflicting_official_rows"
    else:
        norm["available_time"] = f"{DAY}T11:00:00Z" if override == "boundary" else "2099-01-01T06:30:00Z"
        outcome, reason = "pending_official", "official_row_not_yet_available"
    b = _line(json.dumps(body), normalized_row=norm, date="2026-11-09")
    _assert_merged_pair_cross_path(
        tmp_path, override, [b, a] if reverse else [a, b], outcome, reason,
        expected_avail=norm.get("available_time"),
        later_pass_clock=boundary if override == "boundary" else None,
    )


@pytest.mark.parametrize("outer_key", ["date", "trade_date", "as_of_date", "session_date"])
def test_stale_outer_day_cannot_supply_inner_fields(tmp_path: Path, outer_key: str) -> None:
    body = _quote("2330.TW", market="TW")
    volume = body.pop("volume")
    norm = {"session_date": DAY, "volume": volume, "symbol": "2330.TWSE"}
    stale = {
        outer_key: "2026-11-09", "symbol": "2330.TPEX", "market": "TPEX",
        "volume": 50000, "close": 107,
        "available_time": "2099-01-01T06:30:00Z",
    }

    def read(tag, quote, partial, **extra):
        line = _line(json.dumps(quote), normalized_row=partial, **stale, **extra)
        off = OfficialDaily.from_snapshot(_write_run_files(tmp_path / tag, [line]), reader="run_files")
        return off.rows_for("2330", DAY)

    for symbol, claims in (("2330.TWSE", ("TWSE",)), ("2330.TW", ())):
        (row,) = read(symbol, body, dict(norm, symbol=symbol), trading_status="not_traded")
        assert row.market_claims == claims
        assert (row.close, row.volume) == (104, volume)
        assert row.available_at == datetime(2026, 11, 10, 6, 30, tzinfo=timezone.utc)

    assert not read("missing_volume", body, {"session_date": DAY, "symbol": "2330.TWSE"})
    assert not read("missing_close", {k: v for k, v in body.items() if k != "close"}, norm)
    assert not read(
        "missing_symbol", {k: v for k, v in body.items() if k != "symbol"},
        {"session_date": DAY, "volume": volume},
    )
    assert not read("foreign", body, dict(norm, symbol="6488.TWSE"))
    assert not read("other_session", body, dict(norm, session_date="2026-11-09"))
    assert not read("other_trade", body, dict(norm, trade_date="2026-11-09"))
    assert not read("invalid", body, dict(norm, session_date="invalid"))
    assert not read("not_traded", body, dict(norm, trading_status="not_traded"))
    assert not read("provisional", body, norm, collector_close={"provisional": True})
