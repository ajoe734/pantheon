"""Tests for propagating resolved official market identity onto ReconciliationResult.

Covers TWSE and TPEX positive cases, unknown/coarse market no-default behavior,
cross-market conflict isolation, unchanged early returns, order independence,
readmit_after_refetch recovery, serialization (to_dict), caller compatibility
(reconcile_day with snapshot_store and scripts.report_intraday_reconciliation),
and on-disk sidecar / quarantine schema preservation (#9009).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from scripts import report_intraday_reconciliation as report
from services.source_ingestion.intraday_reconcile import (
    OUTCOME_ALREADY_QUARANTINED,
    OUTCOME_CONFLICT,
    OUTCOME_FAIL,
    OUTCOME_MINUTE_MISSING,
    OUTCOME_NOT_APPLICABLE,
    OUTCOME_NO_OFFICIAL,
    OUTCOME_PASS,
    OUTCOME_PENDING,
    PRICE_FIELDS,
    OfficialDaily,
    ReconciliationResult,
    read_reconciled_rows,
    read_record,
    readmit_after_refetch,
    reconcile_day,
    reconcile_symbol_day,
)
from services.source_ingestion.tests.test_intraday_official_market_identity import (
    _snapshot,
    _write_daily_bars,
    _write_daily_bars_records,
    _write_run_files,
)
from services.source_ingestion.tests.test_intraday_reconcile import (
    CFG,
    DAY,
    NOW,
    _bars,
    _line,
    _official,
    _quote,
    _store,
)
from services.source_ingestion.tests.test_latest_market_snapshot import _load_source_main


def _read_official(root: Path, reader: str, *, scoped: bool, sym: str) -> OfficialDaily:
    if scoped:
        return OfficialDaily.from_snapshot(root, reader=reader, session_date=DAY, symbols=[sym])
    return OfficialDaily.from_snapshot(root, reader=reader)


def _assert_serialized_market(res: ReconciliationResult, expected: str | None) -> None:
    payload = res.to_dict()
    assert payload["official_market"] == expected
    roundtrip = json.loads(json.dumps(payload))
    assert roundtrip["official_market"] == expected


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize(
    ("sym", "quote_kwargs", "expected_market"),
    [
        ("2330", {"symbol": "2330.TWSE"}, "TWSE"),
        ("2330", {"symbol": "2330", "market": "TSE"}, "TWSE"),
        ("6488", {"symbol": "6488.TPEX"}, "TPEX"),
        ("6488", {"symbol": "6488.TWO"}, "TPEX"),
        ("6488", {"symbol": "6488", "market": "OTC"}, "TPEX"),
        ("6488", {"symbol": "6488", "market": "GTSM"}, "TPEX"),
        ("6488", {"symbol": "6488", "market": "GRETAI"}, "TPEX"),
    ],
)
def test_reconcile_day_run_files_propagates_twse_and_tpex_market(
    tmp_path: Path,
    scoped: bool,
    sym: str,
    quote_kwargs: dict[str, Any],
    expected_market: str,
) -> None:
    _assert_reconcile_day_propagates_market(
        tmp_path,
        reader="run_files",
        scoped=scoped,
        sym=sym,
        quote_kwargs=quote_kwargs,
        expected_market=expected_market,
    )


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize(
    ("sym", "quote_kwargs", "expected_market"),
    [
        ("2330", {"symbol": "2330.TWSE"}, "TWSE"),
        ("2330", {"symbol": "2330.TwSe"}, "TWSE"),
        ("6488", {"symbol": "6488.TPEX"}, "TPEX"),
        ("6488", {"symbol": "6488.TWO"}, "TPEX"),
        ("6488", {"symbol": "6488.TPEx"}, "TPEX"),
    ],
)
def test_reconcile_day_daily_bars_propagates_twse_and_tpex_market(
    tmp_path: Path,
    scoped: bool,
    sym: str,
    quote_kwargs: dict[str, Any],
    expected_market: str,
) -> None:
    _assert_reconcile_day_propagates_market(
        tmp_path,
        reader="daily_bars",
        scoped=scoped,
        sym=sym,
        quote_kwargs=quote_kwargs,
        expected_market=expected_market,
    )


def _assert_reconcile_day_propagates_market(
    tmp_path: Path,
    *,
    reader: str,
    scoped: bool,
    sym: str,
    quote_kwargs: dict[str, Any],
    expected_market: str,
) -> None:
    store = _store(tmp_path / "minutes")
    store.put_symbol_day(sym, DAY, _bars(sym, DAY))
    quote = _quote(**quote_kwargs)
    if reader == "run_files":
        off_root = _write_run_files(tmp_path / "off", [_line(quote)])
    else:
        off_root, write_res = _write_daily_bars_records(tmp_path / "off", [quote])
        assert write_res["rows"] == 1
        assert write_res["rejected"] == {}

    official = _read_official(off_root, reader, scoped=scoped, sym=sym)
    off_rows = official.rows_for(sym, DAY)
    assert len(off_rows) == 1
    assert off_rows[0].market == expected_market

    # Read-only mode (write=False) returns official_market with zero writes.
    before_ro = _snapshot(tmp_path / "minutes")
    ro_results = reconcile_day(store, official, DAY, CFG, symbols=[sym], clock=lambda: NOW, write=False)
    assert len(ro_results) == 1
    ro_res = ro_results[0]
    assert ro_res.outcome == OUTCOME_PASS
    assert ro_res.official_market == expected_market
    _assert_serialized_market(ro_res, expected_market)
    assert _snapshot(tmp_path / "minutes") == before_ro

    # Write mode persists unchanged sidecar schema and exposes official_market.
    results = reconcile_day(store, official, DAY, CFG, symbols=[sym], clock=lambda: NOW, write=True)
    assert len(results) == 1
    res = results[0]
    assert res.outcome == OUTCOME_PASS
    assert res.unchanged is False
    assert res.official_market == expected_market
    _assert_serialized_market(res, expected_market)
    assert len(read_reconciled_rows(store, sym, DAY)) == 271

    # Sidecar schema adds no new persistent keys.
    sidecar = read_record(store, sym, DAY)
    assert sidecar is not None
    assert "official_market" not in sidecar
    assert set(sidecar["official"].keys()) == {*PRICE_FIELDS, "volume"}

    # Identical rerun hits unchanged early return and preserves official_market with zero writes.
    before_rerun = _snapshot(tmp_path / "minutes")
    rerun_results = reconcile_day(
        store,
        official,
        DAY,
        CFG,
        symbols=[sym],
        clock=lambda: NOW + timedelta(hours=3),
        write=True,
    )
    assert len(rerun_results) == 1
    rerun = rerun_results[0]
    assert rerun.outcome == OUTCOME_PASS
    assert rerun.unchanged is True
    assert rerun.reconciled_at == res.reconciled_at
    assert rerun.bar_availability_ts == res.bar_availability_ts
    assert rerun.official_market == expected_market
    _assert_serialized_market(rerun, expected_market)
    assert _snapshot(tmp_path / "minutes") == before_rerun


@pytest.mark.parametrize("reader", ["run_files", "daily_bars"])
@pytest.mark.parametrize(
    ("sym", "pair", "expected_market"),
    [
        ("2330", ("2330.TWSE", "2330"), "TWSE"),
        ("6488", ("6488.TWO", "6488.TPEX"), "TPEX"),
    ],
)
def test_order_swap_preserves_market_on_initial_unchanged_and_readmit(
    tmp_path: Path,
    reader: str,
    sym: str,
    pair: tuple[str, str],
    expected_market: str,
) -> None:
    seen_initial: list[str | None] = []
    seen_unchanged: list[str | None] = []
    seen_readmit: list[str | None] = []
    seen_readmit_rerun: list[str | None] = []

    for idx, ordered_syms in enumerate((pair, (pair[1], pair[0]))):
        tag = f"{reader}_{idx}"
        quotes = [_quote(s) for s in ordered_syms]
        if reader == "run_files":
            off_root = _write_run_files(
                tmp_path / f"off_{tag}",
                [_line(q, source_id=f"s-{i}") for i, q in enumerate(quotes)],
            )
        else:
            off_root = _write_daily_bars(tmp_path / f"off_{tag}", quotes)
        official = OfficialDaily.from_snapshot(off_root, reader=reader)

        # Initial pass + unchanged rerun
        store = _store(tmp_path / f"min_{tag}")
        store.put_symbol_day(sym, DAY, _bars(sym, DAY))
        res = reconcile_day(store, official, DAY, CFG, symbols=[sym], clock=lambda: NOW)[0]
        assert res.outcome == OUTCOME_PASS
        assert res.official_market == expected_market
        _assert_serialized_market(res, expected_market)
        seen_initial.append(res.official_market)

        rerun = reconcile_day(
            store,
            official,
            DAY,
            CFG,
            symbols=[sym],
            clock=lambda: NOW + timedelta(hours=2),
        )[0]
        assert rerun.outcome == OUTCOME_PASS
        assert rerun.unchanged is True
        assert rerun.official_market == expected_market
        _assert_serialized_market(rerun, expected_market)
        seen_unchanged.append(rerun.official_market)

        # Quarantine -> readmit_after_refetch -> unchanged rerun
        q_store = _store(tmp_path / f"qmin_{tag}")
        q_store.put_symbol_day(sym, DAY, _bars(sym, DAY, close=120.0))
        q_res = reconcile_symbol_day(q_store, official, sym, DAY, CFG, clock=lambda: NOW)
        assert q_res.outcome == OUTCOME_FAIL
        assert q_res.official_market == expected_market

        later = NOW + timedelta(hours=1)
        rf_rows = _bars(sym, DAY, fetched=f"{DAY}T09:30:00Z")
        r_res = readmit_after_refetch(q_store, official, sym, DAY, rf_rows, CFG, clock=lambda: later)
        assert r_res.outcome == OUTCOME_PASS
        assert r_res.official_market == expected_market
        _assert_serialized_market(r_res, expected_market)
        assert len(read_reconciled_rows(q_store, sym, DAY)) == 271
        seen_readmit.append(r_res.official_market)

        r_rerun = reconcile_day(
            q_store,
            official,
            DAY,
            CFG,
            symbols=[sym],
            clock=lambda: later + timedelta(hours=2),
        )[0]
        assert r_rerun.outcome == OUTCOME_PASS
        assert r_rerun.unchanged is True
        assert r_rerun.official_market == expected_market
        _assert_serialized_market(r_rerun, expected_market)
        seen_readmit_rerun.append(r_rerun.official_market)

    assert seen_initial == [expected_market, expected_market]
    assert seen_unchanged == [expected_market, expected_market]
    assert seen_readmit == [expected_market, expected_market]
    assert seen_readmit_rerun == [expected_market, expected_market]


@pytest.mark.parametrize(
    ("label", "official_builder"),
    [
        ("bare_run_files", lambda r: OfficialDaily.from_snapshot(
            _write_run_files(r, [_line(_quote("2330"))]), reader="run_files")),
        ("coarse_tw_suffix", lambda r: OfficialDaily.from_snapshot(
            _write_run_files(r, [_line(_quote("2330.TW"))]), reader="run_files")),
        ("coarse_tw_market", lambda r: OfficialDaily.from_snapshot(
            _write_run_files(r, [_line(_quote("2330", market="TW"))]), reader="run_files")),
        ("unknown_market", lambda r: OfficialDaily.from_snapshot(
            _write_run_files(r, [_line(_quote("2330", market="UNKNOWN"))]), reader="run_files")),
        ("explicit_none_row", lambda r: OfficialDaily([_official("2330", DAY)], [DAY])),
        ("daily_bars_bare_coarse_tw", lambda r: OfficialDaily.from_snapshot(
            _write_daily_bars(r, [_quote("2330")]), reader="daily_bars")),
    ],
)
def test_unknown_market_stays_none_across_all_pass_paths(
    tmp_path: Path,
    label: str,
    official_builder: Any,
) -> None:
    official = official_builder(tmp_path / f"off_{label}")
    off_rows = official.rows_for("2330", DAY)
    assert len(off_rows) == 1
    assert off_rows[0].market is None

    store = _store(tmp_path / f"min_{label}")
    store.put_symbol_day("2330", DAY, _bars("2330", DAY))
    res = reconcile_day(store, official, DAY, CFG, symbols=["2330"], clock=lambda: NOW)[0]
    assert res.outcome == OUTCOME_PASS
    assert res.official_market is None
    _assert_serialized_market(res, None)
    assert len(read_reconciled_rows(store, "2330", DAY)) == 271

    rerun = reconcile_day(
        store,
        official,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW + timedelta(hours=2),
    )[0]
    assert rerun.outcome == OUTCOME_PASS
    assert rerun.unchanged is True
    assert rerun.official_market is None
    _assert_serialized_market(rerun, None)

    q_store = _store(tmp_path / f"qmin_{label}")
    q_store.put_symbol_day("2330", DAY, _bars("2330", DAY, close=120.0))
    q_res = reconcile_symbol_day(q_store, official, "2330", DAY, CFG, clock=lambda: NOW)
    assert q_res.outcome == OUTCOME_FAIL
    assert q_res.official_market is None

    later = NOW + timedelta(hours=1)
    r_res = readmit_after_refetch(
        q_store,
        official,
        "2330",
        DAY,
        _bars("2330", DAY, fetched=f"{DAY}T09:30:00Z"),
        CFG,
        clock=lambda: later,
    )
    assert r_res.outcome == OUTCOME_PASS
    assert r_res.official_market is None
    _assert_serialized_market(r_res, None)
    assert len(read_reconciled_rows(q_store, "2330", DAY)) == 271


@pytest.mark.parametrize("reader", ["run_files", "daily_bars"])
@pytest.mark.parametrize("order", [("2330.TWSE", "2330.TPEX"), ("2330.TPEX", "2330.TWSE")])
def test_cross_market_conflict_remains_quarantined_with_null_official_market(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reader: str,
    order: tuple[str, str],
) -> None:
    monkeypatch.setenv("PANTHEON_DAILY_PRICE_READER", reader)
    quotes = [_quote(s) for s in order]
    if reader == "run_files":
        off_root = _write_run_files(
            tmp_path / "off",
            [_line(q, source_id=f"s-{i}") for i, q in enumerate(quotes)],
        )
    else:
        off_root = _write_daily_bars(tmp_path / "off", quotes)
    official = OfficialDaily.from_snapshot(off_root, reader=reader)

    store = _store(tmp_path / "min")
    store.put_symbol_day("2330", DAY, _bars("2330", DAY))
    res = reconcile_day(store, official, DAY, CFG, symbols=["2330"], clock=lambda: NOW)[0]
    assert res.outcome == OUTCOME_CONFLICT
    assert res.reason == "conflicting_official_markets"
    assert res.official_market is None
    assert res.official["markets"] == ["TPEX", "TWSE"]
    _assert_serialized_market(res, None)
    assert read_reconciled_rows(store, "2330", DAY) == []

    # readmit_after_refetch keeps conflict isolated with null official_market.
    later = NOW + timedelta(hours=1)
    r_res = readmit_after_refetch(
        store,
        official,
        "2330",
        DAY,
        _bars("2330", DAY, fetched=f"{DAY}T09:30:00Z"),
        CFG,
        clock=lambda: later,
    )
    assert r_res.outcome == OUTCOME_CONFLICT
    assert r_res.reason == "conflicting_official_markets"
    assert r_res.official_market is None
    _assert_serialized_market(r_res, None)
    assert read_reconciled_rows(store, "2330", DAY) == []

    # Read-only report produces zero writes and reports null official_market.
    rep_min_root = tmp_path / "rep_min"
    rep_store = _store(rep_min_root)
    rep_store.put_symbol_day("2330", DAY, _bars("2330", DAY))
    before_min = _snapshot(rep_min_root)
    before_off = _snapshot(off_root)
    rep = report.build_report(rep_min_root, off_root, None, 10, ["2330"])
    assert rep["non_pass"][0]["outcome"] == OUTCOME_CONFLICT
    assert rep["non_pass"][0]["official_market"] is None
    assert _snapshot(rep_min_root) == before_min
    assert _snapshot(off_root) == before_off


def test_non_pass_outcomes_and_disk_schema_preservation(tmp_path: Path) -> None:
    off_twse_root = _write_run_files(tmp_path / "off_twse", [_line(_quote("2330.TWSE"))])
    off_twse = OfficialDaily.from_snapshot(off_twse_root, reader="run_files")

    # not_applicable (no minute entry and no official row)
    empty_store = _store(tmp_path / "empty")
    na_res = reconcile_symbol_day(empty_store, OfficialDaily([], []), "2330", DAY, CFG, clock=lambda: NOW)
    assert na_res.outcome == OUTCOME_NOT_APPLICABLE
    assert na_res.official_market is None

    # minute_missing (official row exists, no minute shard)
    mm_res = reconcile_symbol_day(empty_store, off_twse, "2330", DAY, CFG, clock=lambda: NOW)
    assert mm_res.outcome == OUTCOME_MINUTE_MISSING
    assert mm_res.official_market is None

    # pending_official (absent partition)
    p_store = _store(tmp_path / "pending")
    p_store.put_symbol_day("2330", DAY, _bars("2330", DAY))
    pend_res = reconcile_symbol_day(p_store, OfficialDaily([], []), "2330", DAY, CFG, clock=lambda: NOW)
    assert pend_res.outcome == OUTCOME_PENDING
    assert pend_res.official_market is None

    # no_official_row
    no_store = _store(tmp_path / "no_off")
    no_store.put_symbol_day("2330", DAY, _bars("2330", DAY))
    no_res = reconcile_symbol_day(no_store, OfficialDaily([], [DAY]), "2330", DAY, CFG, clock=lambda: NOW)
    assert no_res.outcome == OUTCOME_NO_OFFICIAL
    assert no_res.official_market is None

    # fail with resolved TWSE row preserves quarantine detail.official exact keys (#9009)
    fail_store = _store(tmp_path / "fail")
    fail_store.put_symbol_day("2330", DAY, _bars("2330", DAY, close=120.0))
    fail_res = reconcile_symbol_day(fail_store, off_twse, "2330", DAY, CFG, clock=lambda: NOW)
    assert fail_res.outcome == OUTCOME_FAIL
    assert fail_res.official_market == "TWSE"
    _assert_serialized_market(fail_res, "TWSE")
    assert set(fail_res.official.keys()) == {*PRICE_FIELDS, "volume"}
    qrec = json.loads(fail_store.quarantine_path("2330", DAY).read_text(encoding="utf-8"))
    assert "official_market" not in qrec["detail"]
    assert set(qrec["detail"]["official"].keys()) == {*PRICE_FIELDS, "volume"}

    # already_quarantined stays null (does not re-resolve official row)
    aq_res = reconcile_symbol_day(fail_store, off_twse, "2330", DAY, CFG, clock=lambda: NOW + timedelta(minutes=5))
    assert aq_res.outcome == OUTCOME_ALREADY_QUARANTINED
    assert aq_res.official_market is None

    # readmit_after_refetch early fail (refetch_not_after_quarantine) stays null
    early_rf = readmit_after_refetch(
        fail_store,
        off_twse,
        "2330",
        DAY,
        _bars("2330", DAY, fetched=f"{DAY}T08:00:00Z"),
        CFG,
        clock=lambda: NOW + timedelta(hours=1),
    )
    assert early_rf.outcome == OUTCOME_FAIL
    assert early_rf.reason == "refetch_not_after_quarantine"
    assert early_rf.official_market is None

    # report.build_report propagates official_market on resolved fail non_pass entry
    rep_min = tmp_path / "rep_fail"
    rep_store = _store(rep_min)
    rep_store.put_symbol_day("2330", DAY, _bars("2330", DAY, close=120.0))
    rep = report.build_report(rep_min, off_twse_root, None, 10, ["2330"])
    assert rep["non_pass"][0]["outcome"] == OUTCOME_FAIL
    assert rep["non_pass"][0]["official_market"] == "TWSE"

    # pending_official with resolved row not yet available still exposes official_market
    future_avail = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    fut_off_root = _write_run_files(
        tmp_path / "off_fut",
        [_line(_quote("2330.TWSE", available_time="2026-11-10T12:00:00Z"))],
    )
    fut_off = OfficialDaily.from_snapshot(fut_off_root, reader="run_files")
    fut_res = reconcile_symbol_day(p_store, fut_off, "2330", DAY, CFG, clock=lambda: NOW)
    assert fut_res.outcome == OUTCOME_PENDING
    assert fut_res.official_market == "TWSE"
    assert fut_res.official_available_at == future_avail.isoformat().replace("+00:00", "Z")


def test_reconcile_day_with_snapshot_store_caller_unchanged(tmp_path: Path, monkeypatch: Any) -> None:
    module = _load_source_main(monkeypatch, tmp_path / "svc")
    snap = module.runtime.latest_market_snapshot_store
    istore = _store(tmp_path / "intraday")
    istore.put_symbol_day("2330", DAY, _bars("2330", DAY))
    off_root = _write_run_files(tmp_path / "off", [_line(_quote("2330.TWSE"))])
    official = OfficialDaily.from_snapshot(off_root, reader="run_files")
    proj_report: dict[str, Any] = {}
    results = reconcile_day(
        istore,
        official,
        DAY,
        CFG,
        symbols=["2330"],
        clock=lambda: NOW,
        snapshot_store=snap,
        projection_report=proj_report,
    )
    assert len(results) == 1
    assert results[0].outcome == OUTCOME_PASS
    assert results[0].official_market == "TWSE"
    assert proj_report["projected_symbol_days"] == 1
    assert proj_report["updated_snapshot_count"] == 1
