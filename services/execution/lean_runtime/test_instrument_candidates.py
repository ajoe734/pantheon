"""Candidate generator tests over the captured TAIFEX Date=20261106 fixtures."""

from __future__ import annotations

import json
import socket
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from services.execution.lean_runtime import instrument_candidates as ic
from services.source_ingestion.connectors.taiwan_official import taifex_ssf_normalized_rows

FIXTURES = Path(__file__).parent / "fixtures" / "taifex_20261106"
# Friday 2026-11-06 is the last regular session captured; Monday 2026-11-09 decides.
DECISION_DAY = "2026-11-09"
BUDGET = {"available_cash": 1_000_000.0, "gross_limit": 2_000_000.0, "gross_used": 0.0}


def write_daily_bars_store(
    root: Path, trade_dates: list[str], volumes: dict[str, Any], *, fillers: int = 0, run: str = "run"
) -> None:
    """Write bars through the real store writer (``DailyBarsStore.write_records``), one day at a time.

    ``volumes`` maps a code to a float (same volume every day) or a callable ``(day_index) -> float | None``
    (``None``: no bar that day). Stored the way hosted stores them: ``<code>.TWSE``. ``fillers`` adds that
    many other codes per day so a day holds a market-sized set of symbols, not a toy file.
    """
    pytest.importorskip("pyarrow")
    from services.source_ingestion.connectors import SourceRecord
    from services.source_ingestion.daily_bars_store import DailyBarsStore

    store = DailyBarsStore(root)
    for idx, day in enumerate(trade_dates):
        per_day = {c: (v(idx) if callable(v) else v) for c, v in volumes.items()}
        per_day.update({f"{3000 + i}": 1000.0 + i for i in range(fillers)})
        records = [
            SourceRecord(
                source_id="tw-official:tw_price_daily:TWSE:" + code, connector_id="c", source_type="market",
                title="t", content_ref=f"ref-{code}-{day}",
                metadata={"symbol": f"{code}.TWSE", "market": "TW", "dataset": "tw_price_daily", "trade_date": day,
                          "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": vol},
            )
            for code, vol in per_day.items()
            if vol is not None
        ]
        result = store.write_records(records, ingest_run_id=f"{run}-{day}", default_market="TW")
        assert result["rejected"] == {} and result["days_written"] == [day]


def _load(name: str) -> list[dict[str, Any]]:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def payload() -> dict[str, Any]:
    return {
        "SingleStockFuturesMargining": _load("SingleStockFuturesMargining"),
        "SingleStockFuturesETFMargining": _load("SingleStockFuturesETFMargining"),
        "DailyMarketReportFut": _load("DailyMarketReportFut"),
        "FinalSettlementPriceSSF": _load("FinalSettlementPriceSSF"),
        "stockLists": (FIXTURES / "stockLists.html").read_text(encoding="utf-8"),
    }


@pytest.fixture(scope="module")
def rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [dict(row) for row in taifex_ssf_normalized_rows(payload)]


def _build(rows: list[dict[str, Any]], underlying: str, day: str = DECISION_DAY, **kwargs: Any) -> list[dict[str, Any]]:
    kwargs.setdefault("cash_price", 2200.0)
    kwargs.setdefault("cash_price_date", "2026-11-06")
    return ic.build_candidates(underlying, day, {}, BUDGET, rows_reader=lambda: rows, **kwargs)


def _by_id(candidates: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {c["instrument_id"]: c for c in candidates}


def test_2330_candidates_reproduce_the_fixture_numbers(rows: list[dict[str, Any]]) -> None:
    candidates = _by_id(_build(rows, "2330"))
    assert set(candidates) == {"eq:2330", "ssf:QFF:202611", "ssf:CDF:202611"}
    assert candidates["eq:2330"]["side_capability"] == ["long"]
    qff, cdf = candidates["ssf:QFF:202611"], candidates["ssf:CDF:202611"]
    for future in (qff, cdf):
        assert future["side_capability"] == ["long", "short"]
        assert future["price"] == 2133.0
        assert future["price_date"] == "2026-11-06"
        assert future["price_basis"] == "futures_daily_settlement_prev_session"
        assert future["kind"] == "stock_future"
        assert future["underlying"] == "2330"
        assert future["expiry"] == future["last_trading_day"] == "2026-11-18"
    assert (qff["unit"], qff["multiplier"], qff["initial_margin_per_unit"]) == (100, 100, 28795.5)
    assert (cdf["unit"], cdf["multiplier"], cdf["initial_margin_per_unit"]) == (2000, 2000, 575910.0)
    assert qff["maintenance_margin_per_unit"] == 22076.55
    assert qff["liquidity"] == {"volume": 126386, "open_interest": 65034}


def test_2317_candidates(rows: list[dict[str, Any]]) -> None:
    candidates = _by_id(_build(rows, "2317", cash_price=230.0))
    assert set(candidates) == {"eq:2317", "ssf:DHF:202611"}
    dhf = candidates["ssf:DHF:202611"]
    assert (dhf["unit"], dhf["price"], dhf["initial_margin_per_unit"]) == (2000, 225.0, 60750.0)
    assert dhf["liquidity"]["volume"] == 14260


def test_0050_candidates_use_fixed_margins(rows: list[dict[str, Any]]) -> None:
    candidates = _by_id(_build(rows, "0050", cash_price=92.0))
    assert set(candidates) == {"eq:0050", "ssf:SRF:202611", "ssf:NYF:202611"}
    srf, nyf = candidates["ssf:SRF:202611"], candidates["ssf:NYF:202611"]
    assert (srf["unit"], srf["initial_margin_per_unit"], srf["maintenance_margin_per_unit"]) == (1000, 8700.0, 6700.0)
    assert (nyf["unit"], nyf["initial_margin_per_unit"], nyf["maintenance_margin_per_unit"]) == (10000, 87000.0, 67000.0)
    assert srf["price"] == 92.35
    assert srf["fee_per_unit_per_side"] == 8.0 and nyf["fee_per_unit_per_side"] == 12.5
    assert srf["tax_rate_per_side"] == nyf["tax_rate_per_side"] == 0.00002


def test_fee_and_required_fields_on_every_candidate(rows: list[dict[str, Any]]) -> None:
    required = {
        "instrument_id", "kind", "underlying", "side_capability", "unit", "multiplier", "price", "price_date",
        "price_basis", "initial_margin_per_unit", "maintenance_margin_per_unit", "fee_per_unit_per_side",
        "tax_rate_per_side", "expiry", "last_trading_day", "liquidity", "source_refs", "max_units_by_risk",
    }
    for candidate in _build(rows, "2330", decision_id="d-1"):
        assert required <= set(candidate)
        assert candidate["decision_id"] == "d-1"
    qff = _by_id(_build(rows, "2330"))["ssf:QFF:202611"]
    assert qff["fee_per_unit_per_side"] == 5.0
    assert qff["source_refs"][0]["price_date"] == "2026-11-06"


@pytest.mark.parametrize("symbol", ["2330.TW", "2330.TWSE", " 2330 "])
def test_underlying_is_normalised(rows: list[dict[str, Any]], symbol: str) -> None:
    assert {c["instrument_id"] for c in _build(rows, symbol)} == {"eq:2330", "ssf:QFF:202611", "ssf:CDF:202611"}


def test_unknown_underlying_gets_only_the_cash_share(rows: list[dict[str, Any]]) -> None:
    assert [c["instrument_id"] for c in _build(rows, "9999")] == ["eq:9999"]


def test_stale_data_drops_futures_but_keeps_cash(rows: list[dict[str, Any]]) -> None:
    # Decision on Tuesday: the previous trading day is Monday 11-09, newer than the Date 20261106 rows.
    assert [c["instrument_id"] for c in _build(rows, "2330", day="2026-11-10")] == ["eq:2330"]
    # Monday: previous trading day is Friday 11-06, so the same rows are fresh.
    assert len(_build(rows, "2330", day="2026-11-09")) == 3


def test_holiday_moves_the_previous_trading_day(rows: list[dict[str, Any]]) -> None:
    holidays = {date(2026, 11, 6)}
    # With 11-06 a holiday, the previous trading day of 11-09 is 11-05 and the rows are still fresh.
    assert len(_build(rows, "2330", holidays=holidays)) == 3
    # With 11-09 a holiday, a decision on 11-10 looks back to 11-06 and the rows are fresh.
    assert len(_build(rows, "2330", day="2026-11-10", holidays={date(2026, 11, 9)})) == 3


def test_missing_margin_row_is_not_a_candidate(rows: list[dict[str, Any]]) -> None:
    broken = [dict(row) for row in rows]
    for row in broken:
        if row["contract"] == "QFF":
            row["initial_margin_rate"] = None
    ids = {c["instrument_id"] for c in _build(broken, "2330")}
    assert ids == {"eq:2330", "ssf:CDF:202611"}
    for row in broken:
        if row["contract"] == "CDF":
            row["margin_date"] = ""
    assert {c["instrument_id"] for c in _build(broken, "2330")} == {"eq:2330"}


def test_normalizer_emits_no_row_for_a_contract_without_a_margin_table_entry(payload: dict[str, Any]) -> None:
    trimmed = dict(payload)
    trimmed["SingleStockFuturesMargining"] = [r for r in payload["SingleStockFuturesMargining"] if r["Contract"] != "QFF"]
    assert "QFF" not in {row["contract"] for row in taifex_ssf_normalized_rows(trimmed)}


def test_zero_volume_and_open_interest_is_not_a_candidate(rows: list[dict[str, Any]]) -> None:
    quiet = [dict(row) for row in rows]
    for row in quiet:
        if row["contract"] == "QFF":
            row["volume"], row["open_interest"] = 0, 0
        if row["contract"] == "CDF":
            row["volume"], row["open_interest"] = 0, 5
    assert {c["instrument_id"] for c in _build(quiet, "2330")} == {"eq:2330", "ssf:CDF:202611"}


def _shifted(rows: list[dict[str, Any]], day: str) -> list[dict[str, Any]]:
    out = [dict(row) for row in rows]
    for row in out:
        row["price_date"] = row["margin_date"] = day
    return out


def test_only_the_nearest_month_whose_last_trading_day_is_after_the_decision_day(rows: list[dict[str, Any]]) -> None:
    shifted = _shifted(rows, "2026-11-16")
    before = _by_id(_build(shifted, "2330", day="2026-11-17"))
    assert {"ssf:QFF:202611", "ssf:CDF:202611"} <= set(before)
    assert not any(i.endswith(("202612", "202703")) for i in before)
    # 2026-11-18 is the last trading day itself: 202611 is no longer strictly after, so 202612 is nearest.
    on_expiry = _by_id(_build(_shifted(rows, "2026-11-17"), "2330", day="2026-11-18"))
    assert set(on_expiry) == {"eq:2330", "ssf:QFF:202612", "ssf:CDF:202612"}
    assert on_expiry["ssf:QFF:202612"]["price"] == 2139.0
    assert on_expiry["ssf:QFF:202612"]["last_trading_day"] == "2026-12-16"


def test_nearest_month_failing_a_rule_does_not_fall_through_to_the_next_month(rows: list[dict[str, Any]]) -> None:
    quiet = [dict(row) for row in rows]
    for row in quiet:
        if row["contract"] == "QFF" and row["contract_month"] == "202611":
            row["volume"], row["open_interest"] = 0, 0
    assert {c["instrument_id"] for c in _build(quiet, "2330")} == {"eq:2330", "ssf:CDF:202611"}


def test_last_trading_day_shifts_past_a_holiday() -> None:
    assert ic.last_trading_day("202611") == date(2026, 11, 18)
    assert ic.last_trading_day("202611", {date(2026, 11, 18)}) == date(2026, 11, 19)
    assert ic.last_trading_day("202611", {date(2026, 11, 18), date(2026, 11, 19)}) == date(2026, 11, 20)


def test_adjusted_codes_and_spread_rows_are_never_candidates(rows: list[dict[str, Any]]) -> None:
    extra = []
    for contract, month in (("CDA", "202611"), ("CD1", "202611"), ("CDF", "202611/202612"), ("QFFX", "202611")):
        row = dict(next(r for r in rows if r["contract"] == "QFF" and r["contract_month"] == "202611"))
        row["contract"], row["contract_month"] = contract, month
        extra.append(row)
    assert {c["instrument_id"] for c in _build([*rows, *extra], "2330")} == {"eq:2330", "ssf:QFF:202611", "ssf:CDF:202611"}


def test_normalizer_skips_after_hours_and_spread_rows(rows: list[dict[str, Any]]) -> None:
    assert all("/" not in row["contract_month"] for row in rows)
    assert all(row["raw_market_row"]["TradingSession"] == "一般" for row in rows)
    assert {"QFF", "CDF", "DHF", "SRF", "NYF", "CAF"} == {row["contract"] for row in rows}


def test_missing_dataset_yields_only_the_cash_share_with_reason(tmp_path: Path) -> None:
    for kwargs in (
        {"rows_reader": lambda: None},
        {"rows_reader": lambda: []},
        {"normalized_root": tmp_path},
        {},
    ):
        candidates = ic.build_candidates(
            "2330", DECISION_DAY, {}, BUDGET, cash_price=2200.0, cash_price_date="2026-11-06", **kwargs
        )
        assert [c["instrument_id"] for c in candidates] == ["eq:2330"]
        assert {"reason": "candidates_unavailable", "dataset": "taifex_ssf_contracts"} in candidates[0]["source_refs"]


def test_cash_candidate_without_a_price_is_flagged(rows: list[dict[str, Any]]) -> None:
    [cash, *_] = ic.build_candidates("2330", DECISION_DAY, {}, BUDGET, rows_reader=lambda: rows)
    assert cash["max_units_by_risk"] == 0 and cash["price"] is None
    assert {"reason": "cash_price_unavailable"} in cash["source_refs"]


def test_max_units_by_risk(rows: list[dict[str, Any]]) -> None:
    budget = {"available_cash": 100_000.0, "gross_limit": 500_000.0}
    candidates = _by_id(
        ic.build_candidates("2330", DECISION_DAY, {"gross_notional": 100_000.0}, budget, cash_price=2000.0,
                            cash_price_date="2026-11-06", rows_reader=lambda: rows)
    )
    # Remaining gross 400,000. Cash share: min(100,000, 400,000) / 2000 = 50.
    assert candidates["eq:2330"]["max_units_by_risk"] == 50
    # QFF: margin 28,795.5 -> 3 units by cash; notional 213,300 -> 1 unit by gross; min is 1.
    assert candidates["ssf:QFF:202611"]["max_units_by_risk"] == 1
    # CDF: margin 575,910 > cash -> 0.
    assert candidates["ssf:CDF:202611"]["max_units_by_risk"] == 0


def test_missing_budget_fails_closed(rows: list[dict[str, Any]]) -> None:
    candidates = ic.build_candidates("2330", DECISION_DAY, {}, {}, cash_price=2200.0, rows_reader=lambda: rows)
    assert {c["max_units_by_risk"] for c in candidates} == {0}


def _write_partition(root: Path, day: str, run: str, rows: list[dict[str, Any]]) -> None:
    path = root / "normalized" / "taifex_ssf_contracts" / f"date={day}"
    path.mkdir(parents=True, exist_ok=True)
    with (path / f"{run}.jsonl").open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps({"source_id": "x", "metadata": {"normalized_row": row}}) + "\n")


def test_candidates_from_the_normalized_dataset_on_disk(rows: list[dict[str, Any]], tmp_path: Path) -> None:
    _write_partition(tmp_path, "2026-11-06", "run1", rows)
    candidates = ic.build_candidates(
        "2330", DECISION_DAY, {}, BUDGET, cash_price=2200.0, cash_price_date="2026-11-06", normalized_root=tmp_path
    )
    assert {c["instrument_id"] for c in candidates} == {"eq:2330", "ssf:QFF:202611", "ssf:CDF:202611"}


def test_on_disk_multi_run_deduplicates_to_newest_snapshot_without_fallback(
    rows: list[dict[str, Any]], tmp_path: Path
) -> None:
    newer_quiet = [dict(row) for row in rows]
    for row in newer_quiet:
        if row["contract"] == "QFF" and row["contract_month"] == "202611":
            row["volume"], row["open_interest"] = 0, 0
    _write_partition(tmp_path, "2026-11-06", "a-old", rows)
    _write_partition(tmp_path, "2026-11-06", "b-new", newer_quiet)

    candidates = _by_id(
        ic.build_candidates(
            "2330", DECISION_DAY, {}, BUDGET, cash_price=2200.0, cash_price_date="2026-11-06", normalized_root=tmp_path
        )
    )
    assert set(candidates) == {"eq:2330", "ssf:CDF:202611"}

    newer_repriced = [dict(row) for row in rows]
    for row in newer_repriced:
        if row["contract"] == "QFF" and row["contract_month"] == "202611":
            row["settlement_price"] = 2150.0
            row["volume"], row["open_interest"] = 12, 34
    _write_partition(tmp_path, "2026-11-06", "c-newest", newer_repriced)
    repriced = _by_id(
        ic.build_candidates(
            "2330", DECISION_DAY, {}, BUDGET, cash_price=2200.0, cash_price_date="2026-11-06", normalized_root=tmp_path
        )
    )
    assert set(repriced) == {"eq:2330", "ssf:QFF:202611", "ssf:CDF:202611"}
    assert repriced["ssf:QFF:202611"]["price"] == 2150.0
    assert repriced["ssf:QFF:202611"]["liquidity"] == {"volume": 12, "open_interest": 34}


def test_snapshot_deduplication_is_order_independent(rows: list[dict[str, Any]]) -> None:
    stale = _shifted(rows, "2026-11-05")
    for row in stale:
        if row["contract"] == "QFF" and row["contract_month"] == "202611":
            row["settlement_price"] = 1999.0
    for combined in ([*stale, *rows], [*rows, *stale]):
        built = _by_id(_build(combined, "2330"))
        assert set(built) == {"eq:2330", "ssf:QFF:202611", "ssf:CDF:202611"}
        assert built["ssf:QFF:202611"]["price"] == 2133.0

    older_avail = [dict(row, available_time="2026-11-06T16:30:00Z", ingest_time="2026-11-06T16:31:00Z") for row in rows]
    newer_avail_quiet = [
        dict(row, available_time="2026-11-06T17:00:00Z", ingest_time="2026-11-06T16:31:00Z") for row in rows
    ]
    for row in newer_avail_quiet:
        if row["contract"] == "QFF" and row["contract_month"] == "202611":
            row["volume"], row["open_interest"] = 0, 0
    for combined in ([*older_avail, *newer_avail_quiet], [*newer_avail_quiet, *older_avail]):
        assert {c["instrument_id"] for c in _build(combined, "2330")} == {"eq:2330", "ssf:CDF:202611"}

    older_ingest = [dict(row, available_time="2026-11-06T16:30:00Z", ingest_time="2026-11-07T01:00:00Z") for row in rows]
    newer_ingest_no_margin = [
        dict(row, available_time="2026-11-06T16:30:00Z", ingest_time="2026-11-07T02:00:00Z") for row in rows
    ]
    for row in newer_ingest_no_margin:
        if row["contract"] == "QFF" and row["contract_month"] == "202611":
            row["margin_date"] = ""
    for combined in ([*older_ingest, *newer_ingest_no_margin], [*newer_ingest_no_margin, *older_ingest]):
        assert {c["instrument_id"] for c in _build(combined, "2330")} == {"eq:2330", "ssf:CDF:202611"}


def test_reader_is_bounded(rows: list[dict[str, Any]], tmp_path: Path) -> None:
    for index in range(5):
        _write_partition(tmp_path, f"2026-11-0{index + 1}", "run", rows)
    assert len(ic.read_normalized_ssf_rows(tmp_path, max_rows=10)) == 10
    assert len(ic.read_normalized_ssf_rows(tmp_path, max_partitions=2)) == 2 * len(rows)
    assert len(ic.read_normalized_ssf_rows(tmp_path, max_files=1)) == len(rows)
    assert ic.read_normalized_ssf_rows(tmp_path / "absent") is None
    (tmp_path / "normalized" / "taifex_ssf_contracts" / "date=2026-11-09").mkdir()
    big = tmp_path / "normalized" / "taifex_ssf_contracts" / "date=2026-11-09" / "big.jsonl"
    big.write_text("x" * 100, encoding="utf-8")
    assert ic.read_normalized_ssf_rows(tmp_path, max_file_bytes=10, max_partitions=1) == []


def test_generator_makes_no_network_call(rows: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    def _deny(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "socket", _deny)
    monkeypatch.setattr(socket, "create_connection", _deny)
    monkeypatch.setattr(socket, "getaddrinfo", _deny)
    assert len(_build(rows, "2330")) == 3


def test_normalization_to_disk_snapshot_removal_does_not_resurrect_removed_contract(
    payload: dict[str, Any], tmp_path: Path
) -> None:
    from types import SimpleNamespace

    from services.source_ingestion.connectors.taiwan_official import TaifexDerivativesChipAdapter
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    adapter = TaifexDerivativesChipAdapter()
    writer = MarketDataStorageWriter(tmp_path)

    old_records = adapter.records_from_payload(
        payload,
        dataset="taifex_ssf_contracts",
        available_time="2026-11-06T16:30:00Z",
    )
    writer.write_run(
        result=SimpleNamespace(records=old_records, run=SimpleNamespace(ingest_run_id="run-1630")),
        connector=adapter.connector(),
    )

    trimmed = dict(
        payload,
        SingleStockFuturesMargining=[r for r in payload["SingleStockFuturesMargining"] if r["Contract"] != "QFF"],
    )
    new_records = adapter.records_from_payload(
        trimmed,
        dataset="taifex_ssf_contracts",
        available_time="2026-11-06T17:00:00Z",
    )
    assert "QFF" not in {r.metadata["contract"] for r in new_records}
    writer.write_run(
        result=SimpleNamespace(records=new_records, run=SimpleNamespace(ingest_run_id="run-1700")),
        connector=adapter.connector(),
    )

    candidates = ic.build_candidates(
        "2330", DECISION_DAY, {}, BUDGET, cash_price=2200.0, cash_price_date="2026-11-06", normalized_root=tmp_path
    )
    assert {c["instrument_id"] for c in candidates} == {"eq:2330", "ssf:CDF:202611"}


def test_scoped_normalization_to_disk_removes_absent_margin_without_clobbering_other_underlyings(
    payload: dict[str, Any], tmp_path: Path
) -> None:
    old_rows = list(taifex_ssf_normalized_rows(payload, available_time="2026-11-06T16:30:00Z"))
    _write_partition(tmp_path, "2026-11-06", "01-unscoped-1630", old_rows)

    # Scoped 17:00Z run for 2330 with QFF removed from SingleStockFuturesMargining.
    trimmed_2330 = dict(
        payload,
        SingleStockFuturesMargining=[r for r in payload["SingleStockFuturesMargining"] if r["Contract"] != "QFF"],
    )
    scoped_2330_rows = list(
        taifex_ssf_normalized_rows(
            trimmed_2330,
            underlying_codes=["2330"],
            available_time="2026-11-06T17:00:00Z",
        )
    )
    assert {r["contract"] for r in scoped_2330_rows} == {"CDF"}
    _write_partition(tmp_path, "2026-11-06", "02-scoped-2330-1700", scoped_2330_rows)

    # 2330 drops QFF (not resurrected from 16:30Z) while keeping CDF.
    candidates_2330 = ic.build_candidates(
        "2330", DECISION_DAY, {}, BUDGET, cash_price=2200.0, cash_price_date="2026-11-06", normalized_root=tmp_path
    )
    assert {c["instrument_id"] for c in candidates_2330} == {"eq:2330", "ssf:CDF:202611"}

    # Other underlyings (2317, 0050) were outside the 17:00Z scope and remain intact from 16:30Z.
    candidates_2317 = ic.build_candidates(
        "2317", DECISION_DAY, {}, BUDGET, cash_price=230.0, cash_price_date="2026-11-06", normalized_root=tmp_path
    )
    assert {c["instrument_id"] for c in candidates_2317} == {"eq:2317", "ssf:DHF:202611"}
    candidates_0050 = ic.build_candidates(
        "0050", DECISION_DAY, {}, BUDGET, cash_price=92.0, cash_price_date="2026-11-06", normalized_root=tmp_path
    )
    assert {c["instrument_id"] for c in candidates_0050} == {"eq:0050", "ssf:SRF:202611", "ssf:NYF:202611"}

    # Scoped 17:30Z run for 2317 where DHF (the only 2317 contract) is removed from margins emits a tombstone.
    trimmed_2317 = dict(
        payload,
        SingleStockFuturesMargining=[r for r in payload["SingleStockFuturesMargining"] if r["Contract"] != "DHF"],
    )
    scoped_2317_rows = list(
        taifex_ssf_normalized_rows(
            trimmed_2317,
            underlying_codes=["2317"],
            available_time="2026-11-06T17:30:00Z",
        )
    )
    assert len(scoped_2317_rows) == 1 and scoped_2317_rows[0].get("tombstone") is True
    _write_partition(tmp_path, "2026-11-06", "03-scoped-2317-1730", scoped_2317_rows)

    after_2317_removal = ic.build_candidates(
        "2317", DECISION_DAY, {}, BUDGET, cash_price=230.0, cash_price_date="2026-11-06", normalized_root=tmp_path
    )
    assert {c["instrument_id"] for c in after_2317_removal} == {"eq:2317"}
    # 2330 and 0050 remain unaffected by the 2317 tombstone.
    assert {
        c["instrument_id"]
        for c in ic.build_candidates(
            "2330", DECISION_DAY, {}, BUDGET, cash_price=2200.0, cash_price_date="2026-11-06", normalized_root=tmp_path
        )
    } == {"eq:2330", "ssf:CDF:202611"}


def test_missing_nearest_settlement_does_not_fall_back_to_farther_month_or_older_snapshot(
    payload: dict[str, Any], tmp_path: Path
) -> None:
    from types import SimpleNamespace

    from services.source_ingestion.connectors.taiwan_official import TaifexDerivativesChipAdapter
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    adapter = TaifexDerivativesChipAdapter()
    writer = MarketDataStorageWriter(tmp_path)

    # First verify single-snapshot normalization -> build_candidates rejects QFF 202611 without selecting QFF 202612.
    unpriced_front = dict(
        payload,
        DailyMarketReportFut=[
            {**row, "SettlementPrice": "-"}
            if (
                row.get("Contract") == "QFF"
                and str(row.get("ContractMonth(Week)")).strip() == "202611"
                and row.get("TradingSession") == "一般"
            )
            else row
            for row in payload["DailyMarketReportFut"]
        ],
    )
    in_memory_rows = adapter.normalized_rows_from_payload(
        unpriced_front,
        dataset="taifex_ssf_contracts",
        contracts=["2330"],
        available_time="2026-11-06T16:30:00Z",
    )
    in_memory_candidates = ic.build_candidates(
        "2330",
        DECISION_DAY,
        {},
        BUDGET,
        cash_price=2200.0,
        cash_price_date="2026-11-06",
        rows_reader=lambda: in_memory_rows,
    )
    assert [c["instrument_id"] for c in in_memory_candidates] == ["eq:2330", "ssf:CDF:202611"]

    # Now verify normalization -> storage -> reader when an earlier 16:30 snapshot had priced QFF 202611.
    old_records = adapter.records_from_payload(
        payload,
        dataset="taifex_ssf_contracts",
        contracts=["2330"],
        available_time="2026-11-06T16:30:00Z",
    )
    writer.write_run(
        result=SimpleNamespace(records=old_records, run=SimpleNamespace(ingest_run_id="run-1630")),
        connector=adapter.connector(),
    )
    new_records = adapter.records_from_payload(
        unpriced_front,
        dataset="taifex_ssf_contracts",
        contracts=["2330"],
        available_time="2026-11-06T17:00:00Z",
    )
    writer.write_run(
        result=SimpleNamespace(records=new_records, run=SimpleNamespace(ingest_run_id="run-1700")),
        connector=adapter.connector(),
    )

    disk_candidates = ic.build_candidates(
        "2330",
        DECISION_DAY,
        {},
        BUDGET,
        cash_price=2200.0,
        cash_price_date="2026-11-06",
        normalized_root=tmp_path,
    )
    assert [c["instrument_id"] for c in disk_candidates] == ["eq:2330", "ssf:CDF:202611"]


def test_empty_scoped_snapshot_when_contract_removed_from_margin_and_market_tables_evicts_old_snapshot(
    payload: dict[str, Any], tmp_path: Path
) -> None:
    from types import SimpleNamespace

    from services.source_ingestion.connectors.taiwan_official import TaifexDerivativesChipAdapter
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    adapter = TaifexDerivativesChipAdapter()
    writer = MarketDataStorageWriter(tmp_path)

    old_2330 = adapter.records_from_payload(
        payload,
        dataset="taifex_ssf_contracts",
        contracts=["2330"],
        available_time="2026-11-06T16:20:00Z",
    )
    writer.write_run(
        result=SimpleNamespace(records=old_2330, run=SimpleNamespace(ingest_run_id="run-1620")),
        connector=adapter.connector(),
    )
    old_2317 = adapter.records_from_payload(
        payload,
        dataset="taifex_ssf_contracts",
        contracts=["2317"],
        available_time="2026-11-06T16:30:00Z",
    )
    writer.write_run(
        result=SimpleNamespace(records=old_2317, run=SimpleNamespace(ingest_run_id="run-1630")),
        connector=adapter.connector(),
    )

    no_dhf = {
        **payload,
        "SingleStockFuturesMargining": [
            row for row in payload["SingleStockFuturesMargining"] if row["Contract"] != "DHF"
        ],
        "DailyMarketReportFut": [
            row for row in payload["DailyMarketReportFut"] if row["Contract"] != "DHF"
        ],
    }
    new_2317 = adapter.records_from_payload(
        no_dhf,
        dataset="taifex_ssf_contracts",
        contracts=["2317"],
        available_time="2026-11-06T17:00:00Z",
    )
    assert len(new_2317) == 1
    assert new_2317[0].metadata["normalized_row"]["tombstone"] is True
    writer.write_run(
        result=SimpleNamespace(records=new_2317, run=SimpleNamespace(ingest_run_id="run-1700")),
        connector=adapter.connector(),
    )

    candidates_2317 = ic.build_candidates(
        "2317",
        DECISION_DAY,
        {},
        BUDGET,
        cash_price=230.0,
        cash_price_date="2026-11-06",
        normalized_root=tmp_path,
    )
    assert [c["instrument_id"] for c in candidates_2317] == ["eq:2317"]

    candidates_2330 = ic.build_candidates(
        "2330",
        DECISION_DAY,
        {},
        BUDGET,
        cash_price=2200.0,
        cash_price_date="2026-11-06",
        normalized_root=tmp_path,
    )
    assert [c["instrument_id"] for c in candidates_2330] == ["eq:2330", "ssf:CDF:202611", "ssf:QFF:202611"]


def test_more_than_six_random_ingest_runs_preserve_latest_removal_and_unpriced_snapshots(
    payload: dict[str, Any], tmp_path: Path
) -> None:
    from types import SimpleNamespace

    from services.source_ingestion.connectors.taiwan_official import TaifexDerivativesChipAdapter
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    assert ic.MAX_FILES == 6
    adapter = TaifexDerivativesChipAdapter()
    old_run_ids = (
        "ingest-ffffffffffff",
        "ingest-eeeeeeeeeeee",
        "ingest-dddddddddddd",
        "ingest-cccccccccccc",
        "ingest-bbbbbbbbbbbb",
        "ingest-aaaaaaaaaaaa",
        "ingest-999999999999",
    )

    # 1. Margin removal in newest snapshot named ingest-000000000000 after >6 lexicographically larger runs.
    removal_root = tmp_path / "margin_removal"
    removal_writer = MarketDataStorageWriter(removal_root)
    for run_id in old_run_ids:
        old_records = adapter.records_from_payload(
            payload,
            dataset="taifex_ssf_contracts",
            contracts=["2330"],
            available_time="2026-11-06T16:30:00Z",
        )
        removal_writer.write_run(
            result=SimpleNamespace(records=old_records, run=SimpleNamespace(ingest_run_id=run_id)),
            connector=adapter.connector(),
        )
    trimmed_qff = {
        **payload,
        "SingleStockFuturesMargining": [
            row for row in payload["SingleStockFuturesMargining"] if row["Contract"] != "QFF"
        ],
    }
    newest_removed = adapter.records_from_payload(
        trimmed_qff,
        dataset="taifex_ssf_contracts",
        contracts=["2330"],
        available_time="2026-11-06T17:00:00Z",
    )
    removal_writer.write_run(
        result=SimpleNamespace(records=newest_removed, run=SimpleNamespace(ingest_run_id="ingest-000000000000")),
        connector=adapter.connector(),
    )
    assert [
        c["instrument_id"]
        for c in ic.build_candidates(
            "2330",
            DECISION_DAY,
            {},
            BUDGET,
            cash_price=2200.0,
            cash_price_date="2026-11-06",
            normalized_root=removal_root,
        )
    ] == ["eq:2330", "ssf:CDF:202611"]
    default_disk_rows = ic.read_normalized_ssf_rows(removal_root)
    assert default_disk_rows is not None
    assert [
        c["instrument_id"]
        for c in ic.build_candidates(
            "2330",
            DECISION_DAY,
            {},
            BUDGET,
            cash_price=2200.0,
            cash_price_date="2026-11-06",
            rows_reader=lambda: default_disk_rows,
        )
    ] == ["eq:2330", "ssf:CDF:202611"]

    # 2. Unpriced front-month in newest snapshot named ingest-000000000000 (even with same available_time)
    #    plus >6 scoped 2317 runs with tombstone in ingest-000000000001.
    mixed_root = tmp_path / "unpriced_and_tombstone"
    mixed_writer = MarketDataStorageWriter(mixed_root)
    for run_id in old_run_ids:
        old_2330 = adapter.records_from_payload(
            payload,
            dataset="taifex_ssf_contracts",
            contracts=["2330"],
            available_time="2026-11-06T16:30:00Z",
        )
        mixed_writer.write_run(
            result=SimpleNamespace(records=old_2330, run=SimpleNamespace(ingest_run_id=f"{run_id[:15]}a")),
            connector=adapter.connector(),
        )
        old_2317 = adapter.records_from_payload(
            payload,
            dataset="taifex_ssf_contracts",
            contracts=["2317"],
            available_time="2026-11-06T16:30:00Z",
        )
        mixed_writer.write_run(
            result=SimpleNamespace(records=old_2317, run=SimpleNamespace(ingest_run_id=f"{run_id[:15]}b")),
            connector=adapter.connector(),
        )

    unpriced_qff_front = {
        **payload,
        "DailyMarketReportFut": [
            {**row, "SettlementPrice": "-"}
            if (
                row.get("Contract") == "QFF"
                and str(row.get("ContractMonth(Week)")).strip() == "202611"
                and row.get("TradingSession") == "一般"
            )
            else row
            for row in payload["DailyMarketReportFut"]
        ],
    }
    newest_unpriced_2330 = adapter.records_from_payload(
        unpriced_qff_front,
        dataset="taifex_ssf_contracts",
        contracts=["2330"],
        available_time="2026-11-06T16:30:00Z",
    )
    mixed_writer.write_run(
        result=SimpleNamespace(records=newest_unpriced_2330, run=SimpleNamespace(ingest_run_id="ingest-000000000000")),
        connector=adapter.connector(),
    )

    no_dhf = {
        **payload,
        "SingleStockFuturesMargining": [
            row for row in payload["SingleStockFuturesMargining"] if row["Contract"] != "DHF"
        ],
        "DailyMarketReportFut": [
            row for row in payload["DailyMarketReportFut"] if row["Contract"] != "DHF"
        ],
    }
    newest_tombstone_2317 = adapter.records_from_payload(
        no_dhf,
        dataset="taifex_ssf_contracts",
        contracts=["2317"],
        available_time="2026-11-06T17:05:00Z",
    )
    mixed_writer.write_run(
        result=SimpleNamespace(records=newest_tombstone_2317, run=SimpleNamespace(ingest_run_id="ingest-000000000001")),
        connector=adapter.connector(),
    )

    assert [
        c["instrument_id"]
        for c in ic.build_candidates(
            "2330",
            DECISION_DAY,
            {},
            BUDGET,
            cash_price=2200.0,
            cash_price_date="2026-11-06",
            normalized_root=mixed_root,
        )
    ] == ["eq:2330", "ssf:CDF:202611"]
    assert [
        c["instrument_id"]
        for c in ic.build_candidates(
            "2317",
            DECISION_DAY,
            {},
            BUDGET,
            cash_price=230.0,
            cash_price_date="2026-11-06",
            normalized_root=mixed_root,
        )
    ] == ["eq:2317"]


def test_bounded_reader_fails_closed_when_latest_coverage_cannot_be_established(
    rows: list[dict[str, Any]], tmp_path: Path
) -> None:
    # 1. Row-truncated newest snapshot fails closed in build_candidates.
    trunc_root = tmp_path / "truncated"
    _write_partition(trunc_root, "2026-11-06", "ingest-aaaaaaaaaaaa", rows)
    partial_rows = ic.read_normalized_ssf_rows(trunc_root, max_rows=2)
    assert partial_rows is not None and len(partial_rows) == 2
    candidates_trunc = ic.build_candidates(
        "2330",
        DECISION_DAY,
        {},
        BUDGET,
        cash_price=2200.0,
        cash_price_date="2026-11-06",
        rows_reader=lambda: partial_rows,
    )
    assert [c["instrument_id"] for c in candidates_trunc] == ["eq:2330"]
    assert {"reason": "candidates_unavailable", "dataset": "taifex_ssf_contracts"} in candidates_trunc[0]["source_refs"]

    # 2. Ambiguous tied random-UUID snapshots with identical timestamps and conflicting rows fail closed.
    ambig_root = tmp_path / "ambiguous"
    same_stamp_full = [
        dict(r, available_time="2026-11-06T17:00:00Z", ingest_time="2026-11-06T17:00:01Z")
        for r in rows
        if r["underlying_code"] == "2330"
    ]
    same_stamp_removed = [
        dict(r, snapshot_contracts=["CDF"], snapshot_absent_contracts=["QFF"])
        for r in same_stamp_full
        if r["contract"] != "QFF"
    ]
    _write_partition(ambig_root, "2026-11-06", "ingest-ffffffffffff", same_stamp_full)
    _write_partition(ambig_root, "2026-11-06", "ingest-000000000000", same_stamp_removed)
    candidates_ambig = ic.build_candidates(
        "2330",
        DECISION_DAY,
        {},
        BUDGET,
        cash_price=2200.0,
        cash_price_date="2026-11-06",
        normalized_root=ambig_root,
    )
    assert [c["instrument_id"] for c in candidates_ambig] == ["eq:2330"]
    assert {"reason": "candidates_unavailable", "dataset": "taifex_ssf_contracts"} in candidates_ambig[0]["source_refs"]

    # 3. Scan limit exceeded fails closed.
    assert ic.read_normalized_ssf_rows(ambig_root, max_scan_files=1) == []


def test_older_market_date_replay_with_newer_available_time_aligns_contract_master_and_candidates(
    payload: dict[str, Any], tmp_path: Path
) -> None:
    import importlib.util
    import sys
    from types import SimpleNamespace

    from services.source_ingestion.connectors.taiwan_official import (
        TaifexDerivativesChipAdapter,
        taifex_ssf_normalized_rows,
    )
    from services.source_ingestion.market_data_storage import MarketDataStorageWriter

    spec = importlib.util.spec_from_file_location(
        "contract_master",
        Path(__file__).resolve().parents[2] / "data-plane" / "models" / "contract_master.py",
    )
    assert spec and spec.loader
    cm_mod = importlib.util.module_from_spec(spec)
    sys.modules["contract_master"] = cm_mod
    spec.loader.exec_module(cm_mod)
    ContractMaster = cm_mod.ContractMaster

    payload_20261109 = {
        **payload,
        "SingleStockFuturesMargining": [
            {**r, "Date": "20261109"} for r in payload["SingleStockFuturesMargining"]
        ],
        "SingleStockFuturesETFMargining": [
            {**r, "Date": "20261109"} for r in payload["SingleStockFuturesETFMargining"]
        ],
        "DailyMarketReportFut": [
            {
                **r,
                "Date": "20261109",
                "SettlementPrice": "2150"
                if (
                    r.get("Contract") == "QFF"
                    and str(r.get("ContractMonth(Week)")).strip() == "202611"
                    and r.get("TradingSession") == "一般"
                )
                else r.get("SettlementPrice"),
            }
            for r in payload["DailyMarketReportFut"]
        ],
    }

    adapter = TaifexDerivativesChipAdapter()
    replay_root = tmp_path / "replay_priced"
    writer = MarketDataStorageWriter(replay_root)
    rec_20261109 = adapter.records_from_payload(
        payload_20261109,
        dataset="taifex_ssf_contracts",
        contracts=["2330", "2317"],
        available_time="2026-11-09T16:30:00Z",
    )
    for r in rec_20261109:
        r.metadata["ingest_time"] = "2026-11-09T16:30:01Z"
        r.metadata["normalized_row"]["ingest_time"] = "2026-11-09T16:30:01Z"
    rec_replay_20261106 = adapter.records_from_payload(
        payload,
        dataset="taifex_ssf_contracts",
        contracts=["2330", "2317"],
        available_time="2026-11-10T06:00:00Z",
    )
    for r in rec_replay_20261106:
        r.metadata["ingest_time"] = "2026-11-10T06:00:01Z"
        r.metadata["normalized_row"]["ingest_time"] = "2026-11-10T06:00:01Z"
    writer.write_run(
        result=SimpleNamespace(records=rec_20261109, run=SimpleNamespace(ingest_run_id="ingest-000000000000")),
        connector=adapter.connector(),
    )
    writer.write_run(
        result=SimpleNamespace(records=rec_replay_20261106, run=SimpleNamespace(ingest_run_id="ingest-ffffffffffff")),
        connector=adapter.connector(),
    )

    disk_rows = ic.read_normalized_ssf_rows(replay_root)
    masters = {m.contract_id: m for m in ContractMaster.from_ssf_normalized_rows(disk_rows)}
    assert masters["ssf:QFF:202611"].metadata_json["settlement_price"] == 2150.0
    assert masters["ssf:QFF:202611"].metadata_json["settlement_price_date"] == "2026-11-09"
    assert masters["ssf:QFF:202611"].metadata_json["margin_date"] == "2026-11-09"

    cands = {
        c["instrument_id"]: c
        for c in ic.build_candidates(
            "2330",
            date(2026, 11, 10),
            {},
            BUDGET,
            cash_price=2200.0,
            cash_price_date="2026-11-09",
            normalized_root=replay_root,
        )
    }
    assert cands["ssf:QFF:202611"]["price"] == 2150.0
    assert cands["ssf:QFF:202611"]["price_date"] == "2026-11-09"
    assert cands["ssf:QFF:202611"]["source_refs"][0]["margin_date"] == "2026-11-09"

    # Older unpriced/tombstone replayed with newer available_time must NOT evict newer 2026-11-09 snapshot.
    unpriced_20261106 = {
        **payload,
        "DailyMarketReportFut": [
            {**r, "SettlementPrice": "-"}
            if (
                r.get("Contract") == "QFF"
                and str(r.get("ContractMonth(Week)")).strip() == "202611"
                and r.get("TradingSession") == "一般"
            )
            else r
            for r in payload["DailyMarketReportFut"]
        ],
    }
    no_dhf_20261106 = {
        **payload,
        "SingleStockFuturesMargining": [
            r for r in payload["SingleStockFuturesMargining"] if r["Contract"] != "DHF"
        ],
        "DailyMarketReportFut": [
            r for r in payload["DailyMarketReportFut"] if r["Contract"] != "DHF"
        ],
    }
    rows_20261109 = [dict(r.metadata["normalized_row"]) for r in rec_20261109]
    replayed_old_unpriced = [
        dict(r, ingest_time="2026-11-10T06:00:01Z")
        for r in taifex_ssf_normalized_rows(
            unpriced_20261106,
            underlying_codes=["2330"],
            available_time="2026-11-10T06:00:00Z",
        )
    ]
    replayed_old_tombstone = [
        dict(r, ingest_time="2026-11-10T06:00:01Z")
        for r in taifex_ssf_normalized_rows(
            no_dhf_20261106,
            underlying_codes=["2317"],
            available_time="2026-11-10T06:00:00Z",
        )
    ]
    for ordered in (
        [*rows_20261109, *replayed_old_unpriced, *replayed_old_tombstone],
        [*replayed_old_unpriced, *replayed_old_tombstone, *rows_20261109],
    ):
        m_map = {m.contract_id: m for m in ContractMaster.from_ssf_normalized_rows(ordered)}
        assert m_map["ssf:QFF:202611"].metadata_json["settlement_price"] == 2150.0
        assert "ssf:DHF:202611" in m_map
        c_2330 = {
            c["instrument_id"]: c
            for c in ic.build_candidates(
                "2330",
                date(2026, 11, 10),
                {},
                BUDGET,
                cash_price=2200.0,
                cash_price_date="2026-11-09",
                rows_reader=lambda ordered=ordered: ordered,
            )
        }
        assert c_2330["ssf:QFF:202611"]["price"] == 2150.0
        c_2317 = {
            c["instrument_id"]: c
            for c in ic.build_candidates(
                "2317",
                date(2026, 11, 10),
                {},
                BUDGET,
                cash_price=230.0,
                cash_price_date="2026-11-09",
                rows_reader=lambda ordered=ordered: ordered,
            )
        }
        assert "ssf:DHF:202611" in c_2317



class TestMaxLeverageBoundsRemainingGross:
    """``max_leverage`` is a multiple of equity; the tighter of it and gross_limit binds."""

    def _cash_units(self, budget):
        from services.execution.lean_runtime.instrument_candidates import build_candidates

        [cash] = build_candidates("2330", "2026-11-09", {}, budget, cash_price=2235.0)
        return cash["max_units_by_risk"]

    def test_gross_limit_alone_is_unchanged(self) -> None:
        budget = {"available_cash": 1_000_000.0, "gross_limit": 200000.0, "gross_used": 0.0}
        assert self._cash_units(budget) == 89

    def test_leverage_multiple_binds_when_tighter_than_gross_limit(self) -> None:
        budget = {
            "equity": 100000.0,
            "available_cash": 1_000_000.0,
            "gross_limit": 200000.0,
            "gross_used": 0.0,
            "max_leverage": 1.0,
        }
        assert self._cash_units(budget) == 44  # 100,000 / 2,235

    def test_looser_leverage_does_not_raise_the_limit(self) -> None:
        budget = {
            "equity": 100000.0,
            "available_cash": 1_000_000.0,
            "gross_limit": 200000.0,
            "gross_used": 0.0,
            "max_leverage": 5.0,
        }
        assert self._cash_units(budget) == 89


def test_lookup_final_settlement_price_reads_dataset_root_and_callable(tmp_path: Path) -> None:
    from services.execution.lean_runtime.futures_session_inputs import DatasetFinalSettlementSource

    _write_partition(
        tmp_path,
        "2026-11-18",
        "run-settlement",
        [
            {
                "dataset": "taifex_ssf_contracts",
                "market_date": "2026-11-18",
                "contract": "SRF",
                "underlying_code": "0050",
                "contract_month": "202611",
                "final_settlement_price": 95.25,
                "final_settlement_date": "2026-11-18",
                "available_time": "2026-11-18T06:00:00Z",
                "ingest_time": "2026-11-18T06:00:01Z",
            }
        ],
    )
    resolved_dir = ic.lookup_final_settlement_price("SRF", "202611", tmp_path, as_of_trading_day="2026-11-18")
    assert resolved_dir is not None and resolved_dir["final_settlement_price"] == 95.25
    assert ic.lookup_final_settlement_price("SRF", "202611", tmp_path, as_of_trading_day="2026-11-17") is None
    source = DatasetFinalSettlementSource(tmp_path)
    resolved_src = ic.lookup_final_settlement_price("SRF", "202611", source, as_of_trading_day="2026-11-18")
    assert resolved_src is not None and resolved_src["final_settlement_price"] == 95.25


def test_candidates_respect_single_name_net_limit_cash_reserve_and_reservations() -> None:
    """PAPER-SIZING-BOUND-RISK-POLICY-20261121: most restrictive constraint bounds max_units_by_risk."""
    # 1. Explicit fixture max_single_name_weight=0.25 on 100k equity -> 25,000 cap -> floor(25000 / 221) = 113
    budget_single = {
        "equity": 100000.0,
        "available_cash": 100000.0,
        "gross_limit": 200000.0,
        "gross_used": 0.0,
        "max_single_name_weight": 0.25,
    }
    [cash_single] = ic.build_candidates("2317", "2026-11-19", {}, budget_single, cash_price=221.0)
    assert cash_single["max_units_by_risk"] == 113

    # With existing 100 shares (22,100) of 2317 in persona_book, remaining single-name notional is 2,900 -> 13 shares
    book_with_2317 = {
        "positions": [
            {"underlying": "2317", "instrument_id": "eq:2317", "direction": "LONG", "units": 100, "notional": 22100.0}
        ],
        "gross_notional": 22100.0,
    }
    [cash_single_held] = ic.build_candidates("2317", "2026-11-19", book_with_2317, budget_single, cash_price=221.0)
    assert cash_single_held["max_units_by_risk"] == 13

    # 2. Explicit fixture min_cash_reserve_pct=0.20 on 100k -> 80,000 spendable -> floor(80000 / 221) = 361
    budget_reserve = {
        "equity": 100000.0,
        "available_cash": 100000.0,
        "gross_limit": 200000.0,
        "gross_used": 0.0,
        "min_cash_reserve_pct": 0.20,
    }
    [cash_reserve] = ic.build_candidates("2317", "2026-11-19", {}, budget_reserve, cash_price=221.0)
    assert cash_reserve["max_units_by_risk"] == 361

    # 3. Explicit fixture net_limit=40,000 with existing signed_net_used=15,000 -> 25,000 remaining -> 113
    budget_net = {
        "equity": 100000.0,
        "available_cash": 100000.0,
        "gross_limit": 200000.0,
        "gross_used": 15000.0,
        "net_limit": 40000.0,
        "signed_net_used": 15000.0,
    }
    [cash_net] = ic.build_candidates("2317", "2026-11-19", {}, budget_net, cash_price=221.0)
    assert cash_net["max_units_by_risk"] == 113

    # 4. Competing cash reservation of 50,000 leaves 50,000 spendable -> floor(50000 / 221) = 226
    budget_reserved = {
        "equity": 100000.0,
        "available_cash": 100000.0,
        "gross_limit": 200000.0,
        "gross_used": 0.0,
        "order_reservations": [
            {"reservation_id": "r1", "underlying": "2330", "side": "buy", "kind": "cash_share", "cash_reserved": 50000.0, "notional": 49900.0}
        ],
    }
    [cash_res_cap] = ic.build_candidates("2317", "2026-11-19", {}, budget_reserved, cash_price=221.0)
    assert cash_res_cap["max_units_by_risk"] == 226

    # 5. Competing futures reservation of margin=60,000 on 100,000 capital leaves 40,000 free_margin/available_cash
    # -> deducted once across both build_expression_inputs (folded provider budget) and raw fixture budgets (floor(40000 / 221) = 180)
    from decimal import Decimal
    from services.capital.risk_policy import RiskPolicy
    from services.execution.lean_runtime.expression_inputs import build_expression_inputs

    fut_res = {
        "reservation_id": "r-fut-60k",
        "underlying": "2330",
        "instrument_id": "ssf:CDF:202612",
        "side": "buy",
        "kind": "stock_future",
        "quantity": 1,
        "multiplier": 2000,
        "price": 30.0,
        "notional": 60000.0,
        "margin_reserved": 60000.0,
    }
    folded_inputs = build_expression_inputs(
        pool={"pool_id": "pool-1", "budget": 100000.0},
        policy=RiskPolicy.from_mapping(
            {
                "risk_policy_id": "rp-pool-1",
                "version": "1.0",
                "status": "active",
                "gross_limit": 2.0,
                "net_limit": 2.0,
                "max_leverage": 2.0,
                "max_drawdown": 0.15,
                "max_daily_loss": 0.05,
                "allowed_asset_classes": ["equity", "future"],
            }
        ),
        summary={"runtime_id": "rt-1", "binding_id": "rb-1", "ledger_fill_count": 0, "positions": [], "order_reservations": [fut_res]},
    )
    assert folded_inputs["risk_budget"]["free_margin"] == 40000.0
    assert folded_inputs["risk_budget"]["available_cash"] == 40000.0
    assert ic._available_cash(folded_inputs["risk_budget"], folded_inputs["persona_book"]) == Decimal("40000")
    [cash_folded_fut_res] = ic.build_candidates(
        "2317", "2026-11-19", folded_inputs["persona_book"], folded_inputs["risk_budget"], cash_price=221.0
    )
    assert cash_folded_fut_res["max_units_by_risk"] == 180

    raw_fut_res_budget = {
        "equity": 100000.0,
        "raw_cash": 100000.0,
        "available_cash": 100000.0,
        "gross_limit": 200000.0,
        "gross_used": 0.0,
        "order_reservations": [fut_res],
    }
    assert ic._available_cash(raw_fut_res_budget, {}) == Decimal("40000")
    [cash_raw_fut_res] = ic.build_candidates("2317", "2026-11-19", {}, raw_fut_res_budget, cash_price=221.0)
    assert cash_raw_fut_res["max_units_by_risk"] == 180


def test_industry_classification_and_20d_adv_readers_with_bounded_cache_and_sector_cap(
    rows: list[dict[str, Any]], tmp_path: Path
) -> None:
    ic.clear_market_fact_cache()
    ind_dir = tmp_path / "normalized" / "tw_industry_classification" / "date=2026-11-06"
    ind_dir.mkdir(parents=True)
    with (ind_dir / "ingest-ind.jsonl").open("w", encoding="utf-8") as handle:
        for sym, code_int, code_raw in (("2330", 24, "24"), ("2303", 24, "24"), ("2317", 25, "25")):
            handle.write(
                json.dumps(
                    {
                        "source_id": "tw_official_industry_classification",
                        "symbol": sym,
                        "metadata": {
                            "normalized_row": {
                                "symbol": sym,
                                "industry_code": code_int,
                                "industry_code_raw": code_raw,
                                "venue": "TWSE",
                                "observed_at": "2026-11-06T02:00:00Z",
                            }
                        },
                    }
                )
                + "\n"
            )

    write_daily_bars_store(
        tmp_path,
        [f"2026-10-{day_idx:02d}" for day_idx in range(1, 21)],
        {"2330": lambda i: 100_000.0 + (i + 1) * 1000.0},
    )

    sectors = ic.read_industry_classifications(tmp_path, as_of_trading_day="2026-11-09")
    assert sectors == {"2330": "24", "2303": "24", "2317": "25"}
    assert ic.read_industry_classifications(tmp_path, underlying="2330.TW", as_of_trading_day="2026-11-09") == {
        "2330": "24"
    }

    adv_2330 = ic.read_avg_daily_volume(tmp_path, "2330.TW", as_of_trading_day="2026-11-09", window_days=20)
    expected_adv = sum(100_000.0 + i * 1000.0 for i in range(1, 21)) / 20.0
    assert adv_2330 == pytest.approx(expected_adv)
    assert ic.read_avg_daily_volume(tmp_path, "9999", as_of_trading_day="2026-11-09") is None
    assert ic.market_fact_cache_stats()["entries"] >= 2

    # Sector cap limits max_units_by_risk across holdings in the same Taiwan industry sector ("24").
    book = {
        "positions": [
            {
                "instrument_id": "eq:2303",
                "underlying": "2303",
                "direction": "LONG",
                "units": 200,
                "multiplier": 1,
                "mark_price": 100.0,
                "notional": 20_000.0,
            }
        ],
        "gross_notional": 20_000.0,
    }
    budget = {
        "equity": 100_000.0,
        "available_cash": 80_000.0,
        "gross_limit": 200_000.0,
        "gross_used": 20_000.0,
        "max_sector_exposure": {"24": 0.30},
        "sector_by_underlying": sectors,
        "liquidity_constraints": {"max_order_pct_adv": 0.05},
    }
    [cash_2330, *_] = ic.build_candidates(
        "2330",
        "2026-11-09",
        book,
        budget,
        cash_price=1000.0,
        cash_price_date="2026-11-06",
        normalized_root=tmp_path,
        rows_reader=lambda: rows,
    )
    # Sector 24 cap is 30,000 TWD; 2303 already uses 20,000 TWD -> 10,000 TWD remaining -> 10 shares @ 1000 TWD
    assert cash_2330["max_units_by_risk"] == 10
    assert cash_2330["liquidity"] == {"avg_daily_volume": pytest.approx(expected_adv)}







# ---------------------------------------------------------------------------------------------------
# PAPER-RISK-ADV-OFFICIAL-DAILY-BARS-20261210: the 20 day average reads the official daily bars store.
# ---------------------------------------------------------------------------------------------------

def _trade_dates(count: int, end: str = "2026-12-08") -> list[str]:
    from datetime import timedelta

    out, day = [], date.fromisoformat(end)
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day -= timedelta(days=1)
    return sorted(out)


def _vol_2330(i: int) -> float:
    return 30_000_000.0 + i * 700_000.0  # 25 days: the last day is far from the 20 day mean


def _vol_0050(i: int) -> float:
    return 100_000_000.0 + i * 12_000_000.0


@pytest.fixture()
def hosted_shaped_store(tmp_path: Path) -> tuple[Path, list[str]]:
    """25 trade dates and 320 symbols per date, written by the real writer."""
    days = _trade_dates(25)
    write_daily_bars_store(
        tmp_path,
        days,
        {
            "2330": _vol_2330,
            "0050": _vol_0050,
            "2317": lambda i: 28_000_000.0 + i * 500_000.0,
            "6999": lambda i: 5_000.0 if i >= 18 else None,  # listed later: 7 stored bars
        },
        fillers=316,
    )
    ic.clear_market_fact_cache()
    return tmp_path, days


def test_adv_is_the_mean_of_the_last_20_stored_trade_dates_for_every_symbol_form(hosted_shaped_store) -> None:
    root, days = hosted_shaped_store
    from services.source_ingestion.daily_bars_reader import DailyBarsReader

    expected = sum(_vol_2330(i) for i in range(5, 25)) / 20.0
    assert expected != _vol_2330(24)  # the one-day value the old reader returned is not the answer
    for form in ("2330", "2330.TW", "2330.TWSE", "EQ:2330"):
        assert ic.read_avg_daily_volume(root, form, as_of_trading_day=days[-1]) == pytest.approx(expected)
    # the same number as the official reader gives for the same window
    bars = DailyBarsReader(root).read_close_window("2330", days[-1], 20, any_form=True)
    assert sum(b["volume"] for b in bars) / len(bars) == pytest.approx(expected)
    # as_of in the middle of the store: the 20 days ending there, as a date object or text
    mid = sum(_vol_0050(i) for i in range(0, 20)) / 20.0
    assert ic.read_avg_daily_volume(root, "0050", as_of_trading_day=date.fromisoformat(days[19])) == pytest.approx(mid)
    assert ic.read_avg_daily_volume(root, "0050.TW", as_of_trading_day=days[19]) == pytest.approx(mid)
    # no as_of: the newest 20
    assert ic.read_avg_daily_volume(root, "2317") == pytest.approx(
        sum(28_000_000.0 + i * 500_000.0 for i in range(5, 25)) / 20.0
    )


def test_adv_with_fewer_stored_bars_is_their_mean_and_without_any_is_none(hosted_shaped_store) -> None:
    root, days = hosted_shaped_store
    assert ic.read_avg_daily_volume(root, "6999", as_of_trading_day=days[-1]) == pytest.approx(5_000.0)
    assert ic.read_avg_daily_volume(root, "9999", as_of_trading_day=days[-1]) is None
    assert ic.read_avg_daily_volume(root, "2330", as_of_trading_day="2000-01-03") is None  # before the first day


def test_adv_has_no_fallback_to_normalized_run_files(hosted_shaped_store, tmp_path_factory) -> None:
    root, days = hosted_shaped_store
    import inspect

    source = inspect.getsource(ic.read_avg_daily_volume)
    assert "tw_price_daily" not in source and "data_plane" not in source
    assert not hasattr(ic, "DAILY_PRICE_DATASET")
    # run files alone (the old fallback source) give nothing now
    only_files = tmp_path_factory.mktemp("run-files")
    price_dir = only_files / "normalized" / "tw_price_daily" / "date=2026-12-08"
    price_dir.mkdir(parents=True)
    (price_dir / "ingest-x.jsonl").write_text(
        json.dumps({"metadata": {"normalized_row": {"symbol": "2330", "trade_date": "2026-12-08", "volume": 5.0}}}) + "\n"
    )
    assert ic.read_avg_daily_volume(only_files, "2330", as_of_trading_day="2026-12-08") is None


def test_adv_cache_key_changes_when_a_day_is_added_or_a_stored_day_is_rewritten(hosted_shaped_store) -> None:
    root, days = hosted_shaped_store
    before = ic.read_avg_daily_volume(root, "2330", as_of_trading_day=None)
    assert before == pytest.approx(sum(_vol_2330(i) for i in range(5, 25)) / 20.0)
    assert ic.read_avg_daily_volume(root, "2330", as_of_trading_day=None) == before  # a repeat is a cache hit
    assert ic.market_fact_cache_stats()["entries"] == 1

    # a new trade date is stored: the new mean without clearing the cache or restarting the process
    next_day = "2026-12-09"
    write_daily_bars_store(root, [next_day], {"2330": 90_000_000.0}, run="late")
    after = ic.read_avg_daily_volume(root, "2330", as_of_trading_day=None)
    assert after == pytest.approx((sum(_vol_2330(i) for i in range(6, 25)) + 90_000_000.0) / 20.0)
    assert after != before

    # a stored day is rewritten (same symbol and date, different volume): the new mean as well
    write_daily_bars_store(root, [next_day], {"2330": 10_000_000.0}, run="rewrite")
    rewritten = ic.read_avg_daily_volume(root, "2330", as_of_trading_day=None)
    assert rewritten == pytest.approx((sum(_vol_2330(i) for i in range(6, 25)) + 10_000_000.0) / 20.0)
    assert rewritten != after


def test_adv_unreadable_store_returns_none_logs_one_warning_and_is_not_cached(tmp_path, caplog) -> None:
    ic.clear_market_fact_cache()
    with caplog.at_level("WARNING", logger=ic.logger.name):
        assert ic.read_avg_daily_volume(tmp_path / "no-store", "2330", as_of_trading_day="2026-12-08") is None
        assert ic.read_avg_daily_volume(tmp_path, "2330", as_of_trading_day="2026-12-08") is None  # no daily_bars
    messages = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(messages) == 2 and all("2330" in m and "FileNotFoundError" in m for m in messages)
    assert ic.market_fact_cache_stats()["entries"] == 0
    # the store appears: the next call reads it (an error was not cached)
    write_daily_bars_store(tmp_path, ["2026-12-08"], {"2330": 123.0})
    assert ic.read_avg_daily_volume(tmp_path, "2330", as_of_trading_day="2026-12-08") == pytest.approx(123.0)


def test_adv_missing_pyarrow_corrupt_store_and_reader_limit_log_the_error_class(
    hosted_shaped_store, caplog, monkeypatch
) -> None:
    root, days = hosted_shaped_store

    def logged(call) -> list[str]:
        caplog.clear()
        with caplog.at_level("WARNING", logger=ic.logger.name):
            assert call() is None
        return [r.getMessage() for r in caplog.records]

    # a reader limit: more days than the reader allows
    [msg] = logged(lambda: ic.read_avg_daily_volume(root, "2330", as_of_trading_day=days[-1], window_days=505))
    assert "DailyBarsReadLimit" in msg and "2330" in msg

    # a corrupt store: a part file with a different size than its manifest
    manifest = json.loads((root / "daily_bars" / "_manifest" / f"date={days[-1]}.json").read_text())
    part = root / "daily_bars" / manifest["files"][0]["path"]
    original = part.read_bytes()
    part.write_bytes(original[:-8])
    [msg] = logged(lambda: ic.read_avg_daily_volume(root, "2330", as_of_trading_day=days[-1]))
    assert "DailyBarsCorrupt" in msg and "2330" in msg
    part.write_bytes(original)

    # pyarrow is not installed in the image
    from services.source_ingestion import daily_bars_reader as reader_module
    from services.source_ingestion.daily_bars_store import DailyBarsError

    def no_pyarrow():
        raise DailyBarsError("pyarrow is required for the daily bars store")

    ic.clear_market_fact_cache()
    ic._DAILY_BARS_READERS.clear()
    monkeypatch.setattr(reader_module, "_require_pyarrow", no_pyarrow)
    [msg] = logged(lambda: ic.read_avg_daily_volume(root, "2330", as_of_trading_day=days[-1]))
    assert "DailyBarsError" in msg and "2330" in msg
    assert ic.market_fact_cache_stats()["entries"] == 0
