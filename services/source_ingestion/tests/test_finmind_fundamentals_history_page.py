"""Tests for per-symbol FinMind fundamentals history starts, coverage readback, and rerun dedup."""
from __future__ import annotations

import gzip
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from services.source_ingestion import candidate_pool_market_feed as feed
from services.source_ingestion.configured import ConfiguredConnectorFetcher, JsonlConfiguredConnectorStore
from services.source_ingestion.connectors.base import SourceEvidenceError, SourceRecord
from services.source_ingestion.connectors.finmind_taiwan import (
    FINMIND_BALANCE_SHEET_DATASET,
    FINMIND_FINANCIAL_STATEMENTS_DATASET,
    FINMIND_FUNDAMENTALS_VALUE_REVISION,
    FINMIND_MONTH_REVENUE_DATASET,
    FINMIND_PER_DATASET,
    FinMindCredentialError,
    FinMindLiveFetcher,
    FinMindQuotaError,
    FinMindTaiwanFundamentalsAdapter,
    FinMindTransientError,
    finmind_fundamental_windows,
)
from services.source_ingestion.feature_catalogue import statutory_available_date
from services.source_ingestion.market_data_storage import (
    MarketDataStorageWriter,
    _iter_normalized_rows,
    measure_stored_history_depth,
)
from services.source_ingestion.provider_adapters import execute_provider_owned_adapter

RUN_DATE = "2026-12-22"
INGEST_T1 = "2026-12-22T09:00:00Z"
INGEST_T2 = "2026-12-22T10:00:00Z"
INGEST_T3 = "2026-12-23T09:00:00Z"
ADAPTER = FinMindTaiwanFundamentalsAdapter()
CONNECTOR = ADAPTER.connector()


def _rev_rows(stock_id: str, months: list[tuple[int, int]], *, base_amount: int = 100_000_000_000) -> list[dict[str, Any]]:
    rows = []
    for idx, (year, month) in enumerate(months):
        next_y = year + (month == 12)
        next_m = month % 12 + 1
        rows.append(
            {
                "date": f"{next_y:04d}-{next_m:02d}-01",
                "stock_id": stock_id,
                "country": "Taiwan",
                "revenue": base_amount + idx * 1_000_000_000,
                "revenue_month": month,
                "revenue_year": year,
            }
        )
    return rows


def _quarter_rows(
    stock_id: str,
    quarters: list[str],
    *,
    eps: float = 5.0,
    revenue: float = 500_000_000_000,
    gross: float = 250_000_000_000,
    operating: float = 200_000_000_000,
    net_parent: float = 180_000_000_000,
    equity: float = 2_000_000_000_000,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    income: list[dict[str, Any]] = []
    balance: list[dict[str, Any]] = []
    for day in quarters:
        income.extend(
            [
                {"date": day, "stock_id": stock_id, "type": "Revenue", "value": revenue},
                {"date": day, "stock_id": stock_id, "type": "GrossProfit", "value": gross},
                {"date": day, "stock_id": stock_id, "type": "OperatingIncome", "value": operating},
                {"date": day, "stock_id": stock_id, "type": "EPS", "value": eps},
                {"date": day, "stock_id": stock_id, "type": "EquityAttributableToOwnersOfParent", "value": net_parent},
            ]
        )
        balance.append(
            {"date": day, "stock_id": stock_id, "type": "EquityAttributableToOwnersOfParent", "value": equity}
        )
    return income, balance


def _run_adapter(
    *,
    dataset: str,
    symbols: list[str],
    run_date: str = RUN_DATE,
    symbol_history_starts: dict[str, str] | None = None,
    fetch_max_records: int | None = None,
    job_max_records: int | None = None,
    ingest_time: str = INGEST_T1,
    trace_id: str = "trace-hist",
) -> tuple[SourceRecord, ...]:
    fetch: dict[str, Any] = {
        **dict(ADAPTER.fetch_config()),
        "request": {"dataset": dataset},
    }
    if fetch_max_records is not None:
        fetch["max_records"] = fetch_max_records
    job_parameters: dict[str, Any] = {
        "dataset": dataset,
        "symbols": symbols,
        "run_date": run_date,
        "ingest_time": ingest_time,
    }
    if symbol_history_starts is not None:
        job_parameters["symbol_history_starts"] = symbol_history_starts
    if job_max_records is not None:
        job_parameters["max_records"] = job_max_records
    return execute_provider_owned_adapter(
        connector=CONNECTOR,
        fetch=fetch,
        trace_id=trace_id,
        job_parameters=job_parameters,
    )


def _tree_snapshot(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.name != ".lock"
    }


def _all_normalized_rows(root: Path, dataset: str) -> list[dict[str, Any]]:
    base = root / "normalized" / dataset
    if not base.is_dir():
        return []
    return [row for path in sorted(base.glob("date=*/*.jsonl*")) for row in _iter_normalized_rows(path)]


def _write_run(writer: MarketDataStorageWriter, records: tuple[SourceRecord, ...], run_id: str):
    return writer.write_run(
        result=SimpleNamespace(records=records, run=SimpleNamespace(ingest_run_id=run_id)),
        connector=CONNECTOR,
    )


# ---------------------------------------------------------------------------
# 1. Formal dispatch path & per-symbol history starts (AC1 & AC2)
# ---------------------------------------------------------------------------


def test_configured_fetcher_forwards_job_parameters_symbol_history_starts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "test-token")
    store = JsonlConfiguredConnectorStore(tmp_path / "connectors.jsonl")
    store.upsert_config(connector=CONNECTOR, fetch=dict(ADAPTER.fetch_config()))
    fetcher = ConfiguredConnectorFetcher(store)
    calls: list[tuple[str, str | None, str | None, str | None]] = []

    def fake_fetch(self, dataset, *, symbol=None, start_date=None, end_date=None):
        calls.append((dataset, symbol, start_date, end_date))
        return {"data": _rev_rows(symbol, [(2022, 1), (2024, 1)])}, {"request_url": "https://api.finmindtrade.com/x"}

    with patch.object(FinMindLiveFetcher, "fetch_dataset", fake_fetch):
        batch = fetcher.fetch_batch(
            CONNECTOR.connector_id,
            None,
            trace_id="t-cfg",
            job_parameters={
                "dataset": "tw_monthly_revenue",
                "symbols": ["2330.TWSE", "2317.TWSE"],
                "run_date": RUN_DATE,
                "symbol_history_starts": {"2330.TWSE": "2022-01"},
                "ingest_time": INGEST_T1,
            },
        )
    assert len(batch.records) == 4
    expected_default = finmind_fundamental_windows("tw_monthly_revenue", RUN_DATE)[0]
    assert calls == [
        (FINMIND_MONTH_REVENUE_DATASET, "2330", "2022-01-01", RUN_DATE),
        (FINMIND_MONTH_REVENUE_DATASET, "2317", expected_default[0], expected_default[1]),
    ]
    cov = batch.records[0].metadata["refresh_coverage"]
    assert cov["status"] == "complete"
    assert cov["symbol_history_starts"] == {"2330": "2022-01-01"}


def test_monthly_revenue_history_normal_and_mixed_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "test-token")
    default_win = finmind_fundamental_windows("tw_monthly_revenue", RUN_DATE)[0]
    calls: list[tuple[str, str | None, str | None, str | None]] = []

    def fake_fetch(self, dataset, *, symbol=None, start_date=None, end_date=None):
        calls.append((dataset, symbol, start_date, end_date))
        months = [(2022, 1), (2022, 2)] if start_date == "2022-01-01" else [(2026, 10), (2026, 11)]
        return {"data": _rev_rows(symbol, months)}, {}

    with patch.object(FinMindLiveFetcher, "fetch_dataset", fake_fetch):
        # Pure history page ("2022-01" and "2022-01-01")
        recs_hist = _run_adapter(
            dataset="tw_monthly_revenue",
            symbols=["2330.TWSE", "2317.TWSE"],
            symbol_history_starts={"2330.TW": "2022-01", "2317": "2022-01-01"},
        )
        assert calls == [
            (FINMIND_MONTH_REVENUE_DATASET, "2330", "2022-01-01", RUN_DATE),
            (FINMIND_MONTH_REVENUE_DATASET, "2317", "2022-01-01", RUN_DATE),
        ]
        assert recs_hist[0].metadata["refresh_coverage"]["window_start"] == "2022-01-01"
        assert recs_hist[0].metadata["refresh_coverage"]["per_symbol"]["2330"]["requested_start"] == "2022-01-01"

        # Pure normal update (no symbol_history_starts)
        calls.clear()
        recs_norm = _run_adapter(dataset="tw_monthly_revenue", symbols=["2330.TWSE", "2317.TWSE"])
        assert calls == [
            (FINMIND_MONTH_REVENUE_DATASET, "2330", default_win[0], default_win[1]),
            (FINMIND_MONTH_REVENUE_DATASET, "2317", default_win[0], default_win[1]),
        ]
        assert recs_norm[0].metadata["refresh_coverage"]["symbol_history_starts"] == {}
        assert recs_norm[0].metadata["refresh_coverage"]["window_start"] == default_win[0]

        # Mixed batch
        calls.clear()
        recs_mix = _run_adapter(
            dataset="tw_monthly_revenue",
            symbols=["2330.TWSE", "2317.TWSE"],
            symbol_history_starts={"2330.TWSE": "2022-01"},
        )
        assert calls == [
            (FINMIND_MONTH_REVENUE_DATASET, "2330", "2022-01-01", RUN_DATE),
            (FINMIND_MONTH_REVENUE_DATASET, "2317", default_win[0], default_win[1]),
        ]
        per_sym = recs_mix[0].metadata["refresh_coverage"]["per_symbol"]
        assert per_sym["2330"]["requested_start"] == "2022-01-01"
        assert per_sym["2317"]["requested_start"] == default_win[0]


def test_quarterly_statements_and_balance_sheet_history_normal_and_mixed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "test-token")
    default_win = finmind_fundamental_windows("tw_financial_statement", RUN_DATE)[0]
    calls: list[tuple[str, str | None, str | None, str | None]] = []

    def fake_fetch(self, dataset, *, symbol=None, start_date=None, end_date=None):
        calls.append((dataset, symbol, start_date, end_date))
        quarters = ["2022-03-31", "2023-12-31"] if start_date == "2022-01-01" else ["2026-06-30", "2026-09-30"]
        income, balance = _quarter_rows(symbol, quarters)
        if dataset == FINMIND_FINANCIAL_STATEMENTS_DATASET:
            return {"data": income}, {}
        if dataset == FINMIND_BALANCE_SHEET_DATASET:
            return {"data": balance}, {}
        raise AssertionError(f"unexpected dataset {dataset}")

    with patch.object(FinMindLiveFetcher, "fetch_dataset", fake_fetch):
        # Pure history page
        recs_hist = _run_adapter(
            dataset="tw_financial_statement",
            symbols=["2330.TWSE"],
            symbol_history_starts={"2330.TWSE": "2022-01"},
        )
        assert calls == [
            (FINMIND_FINANCIAL_STATEMENTS_DATASET, "2330", "2022-01-01", RUN_DATE),
            (FINMIND_BALANCE_SHEET_DATASET, "2330", "2022-01-01", RUN_DATE),
        ]
        assert all(r.metadata["normalized_row"]["roe"] == pytest.approx(180_000_000_000 / 2_000_000_000_000) for r in recs_hist)

        # Pure normal update
        calls.clear()
        _run_adapter(dataset="tw_financial_statement", symbols=["2317.TWSE"])
        assert calls == [
            (FINMIND_FINANCIAL_STATEMENTS_DATASET, "2317", default_win[0], default_win[1]),
            (FINMIND_BALANCE_SHEET_DATASET, "2317", default_win[0], default_win[1]),
        ]

        # Mixed batch
        calls.clear()
        recs_mix = _run_adapter(
            dataset="tw_financial_statement",
            symbols=["2330.TWSE", "2317.TWSE"],
            symbol_history_starts={"2330.TWSE": "2022-01"},
        )
        assert calls == [
            (FINMIND_FINANCIAL_STATEMENTS_DATASET, "2330", "2022-01-01", RUN_DATE),
            (FINMIND_BALANCE_SHEET_DATASET, "2330", "2022-01-01", RUN_DATE),
            (FINMIND_FINANCIAL_STATEMENTS_DATASET, "2317", default_win[0], default_win[1]),
            (FINMIND_BALANCE_SHEET_DATASET, "2317", default_win[0], default_win[1]),
        ]
        per_sym = recs_mix[0].metadata["refresh_coverage"]["per_symbol"]
        assert per_sym["2330"]["requested_start"] == "2022-01-01"
        assert per_sym["2330"]["earliest_event_time"] == "2022-03-31"
        assert per_sym["2317"]["requested_start"] == default_win[0]
        assert per_sym["2317"]["earliest_event_time"] == "2026-06-30"


def test_default_max_records_uses_adapter_limit_not_generic_100(monkeypatch: pytest.MonkeyPatch) -> None:
    """120 monthly rows must succeed under adapter.max_records=500 when fetch.max_records is omitted."""
    monkeypatch.setenv("FINMIND_API_TOKEN", "test-token")
    months = [(2022 + i // 12, (i % 12) + 1) for i in range(60)]

    def fake_fetch(self, dataset, *, symbol=None, start_date=None, end_date=None):
        return {"data": _rev_rows(symbol, months)}, {}

    fetch_no_cap = {k: v for k, v in ADAPTER.fetch_config().items() if k != "max_records"}
    with patch.object(FinMindLiveFetcher, "fetch_dataset", fake_fetch):
        records = execute_provider_owned_adapter(
            connector=CONNECTOR,
            fetch={**fetch_no_cap, "request": {"dataset": "tw_monthly_revenue"}},
            trace_id="t-cap",
            job_parameters={
                "symbols": ["2330.TWSE", "2317.TWSE"],
                "run_date": RUN_DATE,
                "symbol_history_starts": {"2330.TWSE": "2022-01", "2317.TWSE": "2022-01"},
                "ingest_time": INGEST_T1,
            },
        )
    assert len(records) == 120


@pytest.mark.parametrize(
    "bad_starts",
    [
        "2022-01",  # not a mapping
        {"9999.TWSE": "2022-01"},  # not in symbols
        {"2330.TWO": "2022-01"},  # venue mismatch
        {"2330.TWSE": "2022-13"},  # invalid month
        {"2330.TWSE": "bad-date"},  # malformed
        {"2330.TWSE": "2027-01"},  # after run_date
        {"2330.TW": "2022-01", "2330.TWSE": "2023-01"},  # conflicting aliases
        {"2330.TWSE": 202201},  # non-string
    ],
)
def test_symbol_history_starts_validation_fails_closed(monkeypatch: pytest.MonkeyPatch, bad_starts: Any) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "test-token")
    with patch.object(FinMindLiveFetcher, "fetch_dataset") as mocked:
        with pytest.raises(SourceEvidenceError):
            _run_adapter(
                dataset="tw_monthly_revenue",
                symbols=["2330.TWSE"],
                symbol_history_starts=bad_starts,  # type: ignore[arg-type]
            )
    mocked.assert_not_called()


# ---------------------------------------------------------------------------
# 2. Cap exceeded & request failures abort cleanly; reruns resume (AC3)
# ---------------------------------------------------------------------------


def test_over_cap_fails_without_emitting_and_rerun_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "test-token")
    months = [(2022, m) for m in range(1, 7)]

    def fake_fetch(self, dataset, *, symbol=None, start_date=None, end_date=None):
        return {"data": _rev_rows(symbol, months)}, {}

    with patch.object(FinMindLiveFetcher, "fetch_dataset", fake_fetch):
        with pytest.raises(SourceEvidenceError, match="max_records cannot hold"):
            _run_adapter(
                dataset="tw_monthly_revenue",
                symbols=["2330.TWSE"],
                symbol_history_starts={"2330.TWSE": "2022-01"},
                job_max_records=5,
            )
        assert _all_normalized_rows(tmp_path, "tw_monthly_revenue") == []

        # Explicit zero cap also fails closed.
        with pytest.raises(SourceEvidenceError, match="max_records must be > 0"):
            _run_adapter(
                dataset="tw_monthly_revenue",
                symbols=["2330.TWSE"],
                job_max_records=0,
            )

        # Rerun with sufficient cap succeeds cleanly.
        records = _run_adapter(
            dataset="tw_monthly_revenue",
            symbols=["2330.TWSE"],
            symbol_history_starts={"2330.TWSE": "2022-01"},
            job_max_records=6,
        )
    assert len(records) == 6
    _write_run(MarketDataStorageWriter(tmp_path), records, "run-ok")
    assert len(_all_normalized_rows(tmp_path, "tw_monthly_revenue")) == 6


@pytest.mark.parametrize(
    "exc_cls,expected_exc",
    [
        (FinMindTransientError, SourceEvidenceError),
        (FinMindQuotaError, SourceEvidenceError),
        (FinMindCredentialError, FinMindCredentialError),
    ],
)
def test_single_request_failure_aborts_whole_page_and_rerun_resumes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc_cls: type[Exception],
    expected_exc: type[Exception],
) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "test-token")
    fail_once = {"active": True}

    def fake_fetch(self, dataset, *, symbol=None, start_date=None, end_date=None):
        if fail_once["active"] and symbol == "2317" and dataset == FINMIND_BALANCE_SHEET_DATASET:
            raise exc_cls("injected failure")
        income, balance = _quarter_rows(symbol, ["2022-03-31", "2022-06-30"])
        return {"data": income if dataset == FINMIND_FINANCIAL_STATEMENTS_DATASET else balance}, {}

    with patch.object(FinMindLiveFetcher, "fetch_dataset", fake_fetch):
        with pytest.raises(expected_exc):
            _run_adapter(
                dataset="tw_financial_statement",
                symbols=["2330.TWSE", "2317.TWSE"],
                symbol_history_starts={"2330.TWSE": "2022-01", "2317.TWSE": "2022-01"},
            )
        assert _all_normalized_rows(tmp_path, "tw_financial_statement") == []

        fail_once["active"] = False
        records = _run_adapter(
            dataset="tw_financial_statement",
            symbols=["2330.TWSE", "2317.TWSE"],
            symbol_history_starts={"2330.TWSE": "2022-01", "2317.TWSE": "2022-01"},
        )
    assert len(records) == 4
    cov = records[0].metadata["refresh_coverage"]
    assert cov["status"] == "complete" and cov["covered_symbols"] == ["2330", "2317"]


# ---------------------------------------------------------------------------
# 3. refresh_coverage per-symbol detail for cursor advancement (AC4)
# ---------------------------------------------------------------------------


def test_refresh_coverage_reports_per_symbol_covered_missing_and_companion_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "test-token")

    def fake_fetch(self, dataset, *, symbol=None, start_date=None, end_date=None):
        if symbol == "2317":
            return {"data": []}, {}
        income, balance = _quarter_rows(symbol, ["2022-03-31", "2022-06-30"])
        if dataset == FINMIND_FINANCIAL_STATEMENTS_DATASET:
            return {"data": income}, {}
        # 2330 has income statement but missing balance sheet.
        return {"data": []}, {}

    with patch.object(FinMindLiveFetcher, "fetch_dataset", fake_fetch):
        records = _run_adapter(
            dataset="tw_financial_statement",
            symbols=["2330.TWSE", "2317.TWSE"],
            symbol_history_starts={"2330.TWSE": "2022-01"},
        )
        cov = records[0].metadata["refresh_coverage"]
        assert cov["status"] == "partial"
        assert cov["requested_symbols"] == ["2330", "2317"]
        assert cov["covered_symbols"] == ["2330"]
        assert cov["missing_symbols"] == ["2317"]
        assert cov["per_symbol"]["2330"] == {
            "symbol_canonical": "2330.TWSE",
            "requested_start": "2022-01-01",
            "requested_end": RUN_DATE,
            "covered": True,
            "row_count": 2,
            "earliest_event_time": "2022-03-31",
            "latest_event_time": "2022-06-30",
            "missing": False,
            "missing_datasets": [FINMIND_BALANCE_SHEET_DATASET],
        }
        default_start = finmind_fundamental_windows("tw_financial_statement", RUN_DATE)[0][0]
        assert cov["per_symbol"]["2317"] == {
            "symbol_canonical": "2317.TWSE",
            "requested_start": default_start,
            "requested_end": RUN_DATE,
            "covered": False,
            "row_count": 0,
            "earliest_event_time": None,
            "latest_event_time": None,
            "missing": True,
            "missing_datasets": [FINMIND_FINANCIAL_STATEMENTS_DATASET, FINMIND_BALANCE_SHEET_DATASET],
        }

        # All symbols empty raises instead of returning empty success.
        with pytest.raises(SourceEvidenceError, match="returned no rows"):
            _run_adapter(dataset="tw_financial_statement", symbols=["2317.TWSE"])


# ---------------------------------------------------------------------------
# 4. Storage rerun deduplication & version preservation (AC5)
# ---------------------------------------------------------------------------


def test_write_run_dedups_identical_reruns_for_monthly_revenue_and_statements(tmp_path: Path) -> None:
    writer = MarketDataStorageWriter(tmp_path)

    # Monthly revenue: identical rerun with new ingest_run_id & ingest_time writes zero new files.
    rev_payload = {FINMIND_MONTH_REVENUE_DATASET: _rev_rows("2330", [(2022, 1), (2022, 2), (2022, 3)])}
    recs1 = ADAPTER.records_from_rows(
        ADAPTER.rows_from_payloads("tw_monthly_revenue", rev_payload, symbols=["2330.TW"], ingest_time=INGEST_T1)
    )
    recs2 = ADAPTER.records_from_rows(
        ADAPTER.rows_from_payloads("tw_monthly_revenue", rev_payload, symbols=["2330.TWSE"], ingest_time=INGEST_T2)
    )
    m1 = _write_run(writer, recs1, "run-1")
    snap1 = _tree_snapshot(tmp_path)
    m2 = _write_run(writer, recs2, "run-2")
    assert m1.to_dict()["summary"]["normalized_row_count"] == 3
    assert m2.raw_refs == () and m2.normalized_refs == ()
    assert m2.to_dict()["summary"]["skipped_unchanged_fundamentals_count"] == 3
    assert _tree_snapshot(tmp_path) == snap1
    assert measure_stored_history_depth(tmp_path)["datasets"]["tw_monthly_revenue"]["row_count"] == 3
    obs_rev = feed._read_observations(feed._partitions(tmp_path, "tw_monthly_revenue"), "tw_monthly_revenue")
    assert len(obs_rev["revenue\x002330.TWSE"]) == 3

    # Quarterly statements: identical rerun writes zero new files.
    inc, bal = _quarter_rows("2330", ["2022-03-31", "2022-06-30"])
    stmt_payload = {FINMIND_FINANCIAL_STATEMENTS_DATASET: inc, FINMIND_BALANCE_SHEET_DATASET: bal}
    srecs1 = ADAPTER.records_from_rows(
        ADAPTER.rows_from_payloads("tw_financial_statement", stmt_payload, symbols=["2330.TWSE"], ingest_time=INGEST_T1)
    )
    srecs2 = ADAPTER.records_from_rows(
        ADAPTER.rows_from_payloads("tw_financial_statement", stmt_payload, symbols=["2330.TWSE"], ingest_time=INGEST_T2)
    )
    sm1 = _write_run(writer, srecs1, "srun-1")
    snap2 = _tree_snapshot(tmp_path)
    sm2 = _write_run(writer, srecs2, "srun-2")
    assert sm1.to_dict()["summary"]["normalized_row_count"] == 2
    assert sm2.raw_refs == () and sm2.normalized_refs == ()
    assert sm2.to_dict()["summary"]["skipped_unchanged_fundamentals_count"] == 2
    assert _tree_snapshot(tmp_path) == snap2
    assert measure_stored_history_depth(tmp_path)["datasets"]["tw_financial_statement"]["row_count"] == 2


def test_write_run_partial_overlap_writes_only_new_rows_and_dedups_intra_batch(tmp_path: Path) -> None:
    writer = MarketDataStorageWriter(tmp_path)
    p1 = {FINMIND_MONTH_REVENUE_DATASET: _rev_rows("2330", [(2022, 1), (2022, 2)])}
    recs1 = ADAPTER.records_from_rows(
        ADAPTER.rows_from_payloads("tw_monthly_revenue", p1, symbols=["2330.TWSE"], ingest_time=INGEST_T1)
    )
    _write_run(writer, (recs1[0], recs1[0], recs1[1]), "run-1")  # intra-batch duplicate
    assert len(_all_normalized_rows(tmp_path, "tw_monthly_revenue")) == 2

    p2 = {FINMIND_MONTH_REVENUE_DATASET: _rev_rows("2330", [(2022, 1), (2022, 2), (2022, 3)])}
    recs2 = ADAPTER.records_from_rows(
        ADAPTER.rows_from_payloads("tw_monthly_revenue", p2, symbols=["2330.TWSE"], ingest_time=INGEST_T2)
    )
    m2 = _write_run(writer, recs2, "run-2")
    assert m2.to_dict()["summary"]["normalized_row_count"] == 1
    assert m2.to_dict()["summary"]["skipped_unchanged_fundamentals_count"] == 2
    assert len(_all_normalized_rows(tmp_path, "tw_monthly_revenue")) == 3


def test_write_run_preserves_content_revisions_same_and_distinct_available_time(tmp_path: Path) -> None:
    writer = MarketDataStorageWriter(tmp_path)

    # Initial Q1 2024 release (EPS = 8.0)
    inc1, bal1 = _quarter_rows("2330", ["2024-03-31"], eps=8.0)
    r1 = ADAPTER.records_from_rows(
        ADAPTER.rows_from_payloads(
            "tw_financial_statement",
            {FINMIND_FINANCIAL_STATEMENTS_DATASET: inc1, FINMIND_BALANCE_SHEET_DATASET: bal1},
            symbols=["2330.TWSE"],
            ingest_time=INGEST_T1,
        )
    )
    _write_run(writer, r1, "run-1")

    # Revised value at SAME available_time with newer ingest_time (EPS = 8.7) -> kept!
    inc2, bal2 = _quarter_rows("2330", ["2024-03-31"], eps=8.7)
    r2 = ADAPTER.records_from_rows(
        ADAPTER.rows_from_payloads(
            "tw_financial_statement",
            {FINMIND_FINANCIAL_STATEMENTS_DATASET: inc2, FINMIND_BALANCE_SHEET_DATASET: bal2},
            symbols=["2330.TWSE"],
            ingest_time=INGEST_T2,
        )
    )
    m2 = _write_run(writer, r2, "run-2")
    assert m2.to_dict()["summary"]["normalized_row_count"] == 1
    assert "skipped_unchanged_fundamentals_count" not in m2.to_dict()["summary"]

    # Repeating the revised version writes zero new rows.
    snap = _tree_snapshot(tmp_path)
    r2_repeat = ADAPTER.records_from_rows(
        ADAPTER.rows_from_payloads(
            "tw_financial_statement",
            {FINMIND_FINANCIAL_STATEMENTS_DATASET: inc2, FINMIND_BALANCE_SHEET_DATASET: bal2},
            symbols=["2330.TWSE"],
            ingest_time=INGEST_T3,
        )
    )
    m3 = _write_run(writer, r2_repeat, "run-3")
    assert m3.normalized_refs == () and _tree_snapshot(tmp_path) == snap

    # Restatement at DISTINCT available_time (EPS = 9.0) -> both instants preserved!
    restated_avail = "2024-06-20T10:00:00Z"
    r4_base = r2[0]
    r4_nrow = {**r4_base.metadata["normalized_row"], "eps": 9.0, "available_time": restated_avail, "ingest_time": INGEST_T3}
    r4 = (
        replace(
            r4_base,
            source_id="finmind:tw_financial_statement:TWSE:2330:restated",
            metadata={**r4_base.metadata, "available_time": restated_avail, "ingest_time": INGEST_T3, "normalized_row": r4_nrow},
        ),
    )
    m4 = _write_run(writer, r4, "run-4")
    assert m4.to_dict()["summary"]["normalized_row_count"] == 1

    obs = feed._read_observations(feed._partitions(tmp_path, "tw_quarterly_statements"), "tw_quarterly_statements")
    assert [(o["available_time"], o["value"]) for o in obs["eps\x002330.TWSE"]] == [
        ("2024-05-15T10:00:00Z", 8.7),
        ("2024-06-20T10:00:00Z", 9.0),
    ]


def test_write_run_does_not_alter_non_fundamental_datasets(tmp_path: Path) -> None:
    writer = MarketDataStorageWriter(tmp_path)
    per_payload = {FINMIND_PER_DATASET: [{"date": "2026-12-22", "stock_id": "2330", "dividend_yield": 1.4, "PER": 26.5, "PBR": 6.6}]}
    r1 = ADAPTER.records_from_rows(
        ADAPTER.rows_from_payloads("tw_valuation_bwibbu", per_payload, symbols=["2330.TWSE"], ingest_time=INGEST_T1)
    )
    r2 = ADAPTER.records_from_rows(
        ADAPTER.rows_from_payloads("tw_valuation_bwibbu", per_payload, symbols=["2330.TWSE"], ingest_time=INGEST_T2)
    )
    m1 = _write_run(writer, r1, "v-1")
    m2 = _write_run(writer, r2, "v-2")
    assert m1.to_dict()["summary"]["normalized_row_count"] == 1
    assert m2.to_dict()["summary"]["normalized_row_count"] == 1
    assert "skipped_unchanged_fundamentals_count" not in m2.to_dict()["summary"]


# ---------------------------------------------------------------------------
# 5. Statutory available_time & value_revision invariant from 2022-01 (AC6)
# ---------------------------------------------------------------------------


def test_history_page_preserves_statutory_deadlines_and_value_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "test-token")
    quarters = ["2022-03-31", "2023-12-31", "2024-03-31", "2024-06-30", "2024-09-30", "2024-12-31"]
    expected_q_deadlines = {
        "2022-03-31": "2022-05-15",
        "2023-12-31": "2024-03-31",
        "2024-03-31": "2024-05-15",
        "2024-06-30": "2024-08-14",
        "2024-09-30": "2024-11-14",
        "2024-12-31": "2025-03-31",
    }

    def fake_fetch(self, dataset, *, symbol=None, start_date=None, end_date=None):
        if dataset == FINMIND_MONTH_REVENUE_DATASET:
            return {"data": _rev_rows(symbol, [(2022, 1), (2022, 12)])}, {}
        income, balance = _quarter_rows(symbol, quarters)
        return {"data": income if dataset == FINMIND_FINANCIAL_STATEMENTS_DATASET else balance}, {}

    with patch.object(FinMindLiveFetcher, "fetch_dataset", fake_fetch):
        rev_recs = _run_adapter(
            dataset="tw_monthly_revenue",
            symbols=["2330.TWSE"],
            symbol_history_starts={"2330.TWSE": "2022-01"},
        )
        stmt_recs = _run_adapter(
            dataset="tw_financial_statement",
            symbols=["2330.TWSE"],
            symbol_history_starts={"2330.TWSE": "2022-01"},
        )

    rev_by_event = {r.metadata["event_time"]: r.metadata for r in rev_recs}
    assert rev_by_event["2022-01-31"]["available_time"].startswith("2022-02-10")
    assert rev_by_event["2022-12-31"]["available_time"].startswith("2023-01-10")
    for meta in rev_by_event.values():
        assert meta["value_revision"] == FINMIND_FUNDAMENTALS_VALUE_REVISION == "provider_latest_revision_not_first_release"
        assert meta["normalized_row"]["value_revision"] == FINMIND_FUNDAMENTALS_VALUE_REVISION

    stmt_by_event = {r.metadata["event_time"]: r.metadata for r in stmt_recs}
    for event_day, deadline in expected_q_deadlines.items():
        assert statutory_available_date("tw_quarterly_statements", event_day).isoformat() == deadline
        assert stmt_by_event[event_day]["available_time"].startswith(deadline)
        assert stmt_by_event[event_day]["normalized_row"]["available_time"].startswith(deadline)
        assert stmt_by_event[event_day]["value_revision"] == FINMIND_FUNDAMENTALS_VALUE_REVISION
        assert stmt_by_event[event_day]["normalized_row"]["value_revision"] == FINMIND_FUNDAMENTALS_VALUE_REVISION


def test_execute_provider_owned_adapter_rerun_across_run_dates_writes_no_duplicates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Identical provider payloads rerun on a later run_date (different as_of_date / ingest_time) write 0 files."""
    monkeypatch.setenv("FINMIND_API_TOKEN", "test-token")
    writer = MarketDataStorageWriter(tmp_path)

    def fake_fetch(self, dataset, *, symbol=None, start_date=None, end_date=None):
        if dataset == FINMIND_MONTH_REVENUE_DATASET:
            return {"data": _rev_rows(symbol, [(2022, 1), (2022, 2)])}, {}
        income, balance = _quarter_rows(symbol, ["2022-03-31", "2022-06-30"])
        return {"data": income if dataset == FINMIND_FINANCIAL_STATEMENTS_DATASET else balance}, {}

    cases = (
        ("tw_monthly_revenue", "tw_monthly_revenue", "revenue", 2),
        ("tw_financial_statement", "tw_quarterly_statements", "eps", 2),
    )
    with patch.object(FinMindLiveFetcher, "fetch_dataset", fake_fetch):
        for ds, feed_ds, field, expected_count in cases:
            recs1 = _run_adapter(
                dataset=ds,
                symbols=["2330.TWSE"],
                run_date="2026-12-22",
                symbol_history_starts={"2330.TWSE": "2022-01"},
                ingest_time=INGEST_T1,
                trace_id="t-day1",
            )
            m1 = _write_run(writer, recs1, f"{ds}-run-day1")
            assert m1.to_dict()["summary"]["normalized_row_count"] == expected_count
            snap1 = _tree_snapshot(tmp_path)

            recs2 = _run_adapter(
                dataset=ds,
                symbols=["2330.TWSE"],
                run_date="2026-12-23",
                symbol_history_starts={"2330.TWSE": "2022-01"},
                ingest_time=INGEST_T3,
                trace_id="t-day2",
            )
            m2 = _write_run(writer, recs2, f"{ds}-run-day2")
            assert m2.raw_refs == () and m2.normalized_refs == ()
            assert m2.to_dict()["summary"]["skipped_unchanged_fundamentals_count"] == expected_count
            assert not (tmp_path / "normalized" / ds / "date=2026-12-23").exists()
            assert _tree_snapshot(tmp_path) == snap1
            assert len(_all_normalized_rows(tmp_path, ds)) == expected_count
            assert measure_stored_history_depth(tmp_path)["datasets"][ds]["row_count"] == expected_count
            obs = feed._read_observations(feed._partitions(tmp_path, feed_ds), feed_ds)
            assert len(obs[f"{field}\x002330.TWSE"]) == expected_count
