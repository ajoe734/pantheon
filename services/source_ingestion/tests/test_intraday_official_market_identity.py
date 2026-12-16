"""Regression tests for official market identity conflict detection during reconciliation.

Covers cross-market identical-OHLCV conflicts across ``run_files``, ``daily_bars``,
read-only report (``scripts.report_intraday_reconciliation.build_report``), and
``readmit_after_refetch``, as well as legal same-market duplicates, aliases,
price/volume conflicts, missing/coarse market no-guess behavior, and availability limits.
"""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from pathlib import Path

import pytest

from scripts import report_intraday_reconciliation as report
from services.source_ingestion.intraday_reconcile import (
    OfficialDaily,
    OfficialRow,
    read_reconciled_rows,
    readmit_after_refetch,
    reconcile_symbol_day,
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
