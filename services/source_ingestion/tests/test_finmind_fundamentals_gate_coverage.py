"""End-to-end TDD tests for FINMIND-FUNDAMENTALS-GATE-COVERAGE-20261222-DEV-2 (Option B).

Option B contract:
- Each schedule produces exactly ONE mixed job per FinMind fundamental connector
  (`tw-finmind-monthly-revenue` and `tw-finmind-quarterly-statements`), unless active
  symbols already exceed `rule.max_symbols_per_run` (in which case existing batching
  is preserved with zero dropped symbols and no extra jobs).
- Job `symbols` puts ALL active symbols first (never truncated), followed by the
  rotating page symbols. Only rotating page symbols appear in `symbol_history_starts`.
- Cursor advances via the existing pipeline & scheduler ONLY after storage write succeeds,
  is bound to union members, never regresses, never skips pages, and transitions to short-window
  maintenance rotation once all target filers are backfilled.
"""

from __future__ import annotations

import json
import shutil
import threading
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from services.research import governed_market_dataset as gmd
from services.research import template_demand_search as tds
from services.source_ingestion import active_universe as au
from services.source_ingestion import daily_bars_store as dbs
from services.source_ingestion.active_universe import (
    DEFAULT_SOURCE_UPDATE_RULES,
    FINMIND_CURSOR_MAX_INCOMPLETE_ATTEMPTS,
    FINMIND_INCOMPLETE_DEFER_DAYS,
    _plan_finmind_gate_rotation,
    build_active_universe_job_fanout,
    build_active_universe_update_plan,
    canonical_tw_fundamental_symbol,
    clear_finmind_gate_universe_cache,
    parse_finmind_fundamental_cursor,
    resolve_finmind_gate_filer_universe,
    serialize_finmind_fundamental_cursor,
)
from services.source_ingestion.api_models import RunScheduledRequest
from services.source_ingestion.chip_publication_schedule import expected_finmind_fundamental_period_ends
from services.source_ingestion.configured import (
    ConfiguredConnectorFetcher,
    JsonlConfiguredConnectorStore,
    _advance_finmind_gate_cursor,
    _execute_isolated_finmind_gate_fetch,
)
from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
from services.source_ingestion.connectors.base import SourceEvidenceError
from services.source_ingestion.connectors.finmind_taiwan import (
    FINMIND_BALANCE_SHEET_DATASET,
    FINMIND_FINANCIAL_STATEMENTS_DATASET,
    FINMIND_FUNDAMENTALS_VALUE_REVISION,
    FINMIND_MONTH_REVENUE_DATASET,
    FinMindCredentialError,
    FinMindFetchError,
    FinMindLiveFetcher,
    FinMindQuotaError,
    FinMindTaiwanFundamentalsAdapter,
    FinMindTransientError,
    finmind_fundamental_windows,
)
from services.source_ingestion.controller_worker import _validate_terminal_readback
from services.source_ingestion.daily_bars_store import DailyBarsStore
from services.source_ingestion.feature_catalogue import statutory_available_date
from services.source_ingestion.main import create_app
from services.source_ingestion.market_data_storage import MarketDataStorageWriter, _iter_normalized_rows
from services.source_ingestion.runtime import SourceIngestionRuntime
from services.source_ingestion.security_listing import (
    HOSTED_STATE_FILENAME,
    ListingRow,
    ListingState,
    ParsedListing,
    _taipei_today,
)

pytest.importorskip("pyarrow")

MONTHLY = "tw-finmind-monthly-revenue"
QUARTERLY = "tw-finmind-quarterly-statements"
RUN_DATE = "2026-12-22"
RUN_NOW = datetime(2026, 12, 22, 10, 30, tzinfo=timezone.utc)
ACTIVE_INPUT = ("2330.TW", "2317.TWSE", "0050.TWSE")


def _trading_days(n: int, end: str = RUN_DATE) -> list[str]:
    out: list[str] = []
    d = date.fromisoformat(end)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return sorted(out)


def _bar_row(symbol: str, day: str, close: float, traded_value: float) -> dict[str, Any]:
    ohlcv = {
        "open": close,
        "high": close + 1.0,
        "low": close - 1.0,
        "close": close,
        "volume": 1000.0,
        "adjusted": False,
        "traded_value": traded_value,
        "available_time": datetime.fromisoformat(day + "T11:00:00+00:00"),
        "trading_status": "traded",
    }
    return {
        "market": "TW",
        "symbol": symbol,
        "trade_date": day,
        **ohlcv,
        "source_id": "s",
        "ingest_run_id": "r",
        "lineage_ref": "r",
        "content_hash": dbs._sha(
            {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in ohlcv.items()}
        ),
    }


def _write_listing(
    store_root: Path,
    filers: list[str],
    non_filers: list[str] | None = None,
    *,
    listing_date: str | None = None,
) -> None:
    day = listing_date or _taipei_today()
    twse_rows: list[ListingRow] = []
    tpex_rows: list[ListingRow] = []
    for sym in filers:
        code, _, suffix = sym.partition(".")
        if suffix.upper() in ("TWO", "TPEX"):
            tpex_rows.append(ListingRow(code, "TPEX", "股票", "ESVUFR", False))
        else:
            twse_rows.append(ListingRow(code, "TWSE", "股票", "ESVUFR", False))
    for sym in (non_filers or ()):
        code, _, suffix = sym.partition(".")
        if suffix.upper() in ("TWO", "TPEX"):
            tpex_rows.append(ListingRow(code, "TPEX", "ETF", "CEOGDU", False))
        else:
            twse_rows.append(ListingRow(code, "TWSE", "ETF", "CEOGDU", False))
    state = ListingState()
    state.apply_listing(
        [ParsedListing("TWSE", day, tuple(twse_rows)), ParsedListing("TPEX", day, tuple(tpex_rows))],
        listing_date=day,
    )
    state.save(store_root.parent / HOSTED_STATE_FILENAME)


def _seed_settled_daily_bars(
    store_root: Path,
    symbols_tv: dict[str, float],
    *,
    days_count: int = 530,
    end: str = RUN_DATE,
) -> list[str]:
    """Write a real DailyBarsStore passing settled_market_policy() (480 bars, >=730 cal days)."""
    store = DailyBarsStore(store_root)
    days = _trading_days(days_count, end=end)
    for idx, day in enumerate(days):
        close = 100.0 + idx * 0.1
        rows = [_bar_row(sym, day, close, tv) for sym, tv in symbols_tv.items()]
        store.write_day(day, rows, ingest_run_id=f"seed-{day}")
    return days


def _months_between(start_ym: str, end_date: str) -> list[tuple[int, int]]:
    sy, sm = int(start_ym[:4]), int(start_ym[5:7])
    end = date.fromisoformat(end_date[:10])
    # Monthly revenue for the latest closed month prior to end_date.
    ey, em = (end.year - 1, 12) if end.month == 1 else (end.year, end.month - 1)
    out: list[tuple[int, int]] = []
    y, m = sy, sm
    while (y, m) <= (ey, em):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _quarters_between(start_date: str, end_date: str) -> list[str]:
    start = date.fromisoformat(start_date[:10])
    end = date.fromisoformat(end_date[:10])
    out: list[str] = []
    for yr in range(start.year, end.year + 1):
        for qm, qd in ((3, 31), (6, 30), (9, 30), (12, 31)):
            q = date(yr, qm, qd)
            if start <= q < end:
                out.append(q.isoformat())
    return out


def _fake_finmind_fetch(
    *,
    calls: list[tuple[str, str | None, str | None, str | None]] | None = None,
    fail_on_call: int | None = None,
    always_fail: bool = False,
    missing_balance_for: set[str] | None = None,
    empty_for: set[str] | None = None,
):
    call_count = {"n": 0}

    def _fetch(self, dataset, *, symbol=None, start_date=None, end_date=None):
        call_count["n"] += 1
        if calls is not None:
            calls.append((dataset, symbol, start_date, end_date))
        if always_fail or (fail_on_call is not None and call_count["n"] == fail_on_call):
            raise RuntimeError("simulated provider fetch failure")
        if empty_for and symbol in empty_for:
            return {"data": []}, {"request_url": "https://api.finmindtrade.com/api/v4/data"}
        if dataset == FINMIND_MONTH_REVENUE_DATASET:
            months = _months_between(start_date, end_date)
            rows = []
            for idx, (y, m) in enumerate(months):
                ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
                rows.append(
                    {
                        "date": f"{ny:04d}-{nm:02d}-01",
                        "stock_id": symbol,
                        "revenue": 100_000_000_000 + idx * 1_000_000_000,
                        "revenue_month": m,
                        "revenue_year": y,
                    }
                )
            return {"data": rows}, {"request_url": "https://api.finmindtrade.com/api/v4/data"}
        if dataset == FINMIND_FINANCIAL_STATEMENTS_DATASET:
            rows = []
            for q in _quarters_between(start_date, end_date):
                rows.extend(
                    [
                        {"date": q, "stock_id": symbol, "type": "Revenue", "value": 500_000_000_000},
                        {"date": q, "stock_id": symbol, "type": "GrossProfit", "value": 250_000_000_000},
                        {"date": q, "stock_id": symbol, "type": "OperatingIncome", "value": 200_000_000_000},
                        {"date": q, "stock_id": symbol, "type": "EPS", "value": 5.0},
                        {
                            "date": q,
                            "stock_id": symbol,
                            "type": "EquityAttributableToOwnersOfParent",
                            "value": 180_000_000_000,
                        },
                    ]
                )
            return {"data": rows}, {"request_url": "https://api.finmindtrade.com/api/v4/data"}
        if dataset == FINMIND_BALANCE_SHEET_DATASET:
            if missing_balance_for and symbol in missing_balance_for:
                return {"data": []}, {"request_url": "https://api.finmindtrade.com/api/v4/data"}
            rows = [
                {
                    "date": q,
                    "stock_id": symbol,
                    "type": "EquityAttributableToOwnersOfParent",
                    "value": 2_000_000_000_000,
                }
                for q in _quarters_between(start_date, end_date)
            ]
            return {"data": rows}, {"request_url": "https://api.finmindtrade.com/api/v4/data"}
        return {"data": []}, {}

    return _fetch


def _deploy_schedule_payload(connector_id: str, dataset: str, active_symbols: tuple[str, ...], run_date: str) -> dict[str, Any]:
    """Exact POST body sent by scripts/deploy_nonprod_vm.sh prepare_bounded_source_refresh_dataset."""
    rule = next(r for r in DEFAULT_SOURCE_UPDATE_RULES if r.connector_id == connector_id and r.dataset == dataset)
    return {
        "members": [
            {
                "symbol": sym,
                "tier": "core_universe",
                "market": "TW",
                "reason": "paper_active",
                "metadata": {"mode": "paper", "status": "active"},
            }
            for sym in active_symbols
        ],
        "rules": [rule.to_dict()],
        "run_date": run_date,
        "enqueue": True,
    }


def _setup_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, market_root: Path):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("SOURCE_INGEST_STARTUP_STAGE_LOG", "0")
    monkeypatch.setenv("SOURCE_INGEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(market_root))
    monkeypatch.setenv("FINMIND_API_TOKEN", "test-token")
    rt = SourceIngestionRuntime(data_dir=data_dir)
    rt.MARKET_DATA_STORAGE_ROOT = market_root
    client = TestClient(create_app(rt))

    # Reconcile both connectors using the same bare adapter contract deploy_nonprod_vm.sh posts.
    # Register directly on the runtime stores (strict auth on /connectors expects a JWT).
    for cid, ds in ((MONTHLY, "tw_monthly_revenue"), (QUARTERLY, "tw_financial_statement")):
        adapter = FinMindTaiwanFundamentalsAdapter(
            connector_id=cid,
            max_records=500,
            connector_metadata={"definition_id": cid, "refresh_profile": TW_CHIP_REFRESH_PROFILES[cid]},
        )
        connector = adapter.connector()
        fetch_raw = dict(adapter.fetch_config())
        fetch_cfg = {
            **{k: fetch_raw[k] for k in ("mode", "adapter", "adapter_config", "next_watermark") if k in fetch_raw},
            "request": {"dataset": ds, "symbols": list(ACTIVE_INPUT)},
            "max_records": 500,
        }
        rt.manager.register_connector(connector)
        rt.connector_store.upsert_config(connector, fetch_cfg)
        rt.schedule_config_store.upsert_schedule(cid, interval_seconds=86400, enabled=True)

    return rt, client


def _reconcile_for_connector(connector_id: str, dataset: str) -> dict[str, Any]:
    return {
        "desired_state_sha256": "abc123",
        "results": [
            {
                "actions": [
                    {
                        "connector_id": connector_id,
                        "dataset": dataset,
                        "status": "reconciled",
                    }
                ]
            }
        ],
    }


def _deployment_identity(actual: dict[str, Any]) -> tuple[str, int, dict[str, Any]]:
    cs = actual["controller_state"]
    return (cs["controller_id"], int(cs["sequence_no"]), dict(cs["deployment"]))


@pytest.fixture(scope="module")
def settled_universe_fixture(tmp_path_factory: pytest.TempPathFactory):
    """Module-scoped real DailyBarsStore + ListingState with 22 symbols (1 non-filer ETF + 21 filers)."""
    base = tmp_path_factory.mktemp("finmind_gate_store")
    store_root = base / "market_data_store"
    filers = ["2330.TWSE", "2317.TWSE", "2454.TWSE"] + [f"{2000 + i}.TWSE" for i in range(18)]
    non_filers = ["0050.TWSE"]
    symbols_tv: dict[str, float] = {"0050.TWSE": 500_000_000.0}
    for rank, sym in enumerate(filers):
        symbols_tv[sym] = 400_000_000.0 - rank * 1_000_000.0
    days = _seed_settled_daily_bars(store_root, symbols_tv, days_count=530, end=RUN_DATE)
    _write_listing(store_root, filers, non_filers)
    return {
        "base": base,
        "store_root": store_root,
        "filers": filers,
        "non_filers": non_filers,
        "days": days,
    }


# ---------------------------------------------------------------------------
# 1. Option B bounded execution (max_ticks=1, concurrency=1) + terminal readback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("connector_id", "dataset"),
    [(MONTHLY, "tw_monthly_revenue"), (QUARTERLY, "tw_financial_statement")],
)
def test_option_b_single_mixed_job_drains_in_one_tick_and_passes_terminal_readback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
    connector_id: str,
    dataset: str,
) -> None:
    store_root = settled_universe_fixture["store_root"]
    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    payload = _deploy_schedule_payload(connector_id, dataset, ACTIVE_INPUT, RUN_DATE)
    r = client.post("/api/source-ingest/active-universe/schedule", json=payload, headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()

    # Exactly 1 job and 1 enqueued frontier item per connector.
    jobs = [j for j in body["jobs"] if j["connector_id"] == connector_id]
    assert len(jobs) == 1
    assert len(body["enqueued"]) == 1
    job = jobs[0]

    # Active symbols come FIRST (exact strings, never truncated), rotating page follows.
    assert job["symbols"][: len(ACTIVE_INPUT)] == list(ACTIVE_INPUT)
    assert len(job["symbols"]) == len(set(job["symbols"]))
    history_starts = job.get("symbol_history_starts") or {}
    assert history_starts, "initial run must backfill unbackfilled filers from 2022-01"
    assert all(v == "2022-01" for v in history_starts.values())
    # Non-filer ETF 0050.TWSE stays in active prefix and NEVER enters symbol_history_starts.
    assert "0050.TWSE" not in history_starts
    # Active filers needing 2022-01 history are included in symbol_history_starts without duplication.
    assert history_starts.get("2330.TW") == "2022-01"
    assert history_starts.get("2317.TWSE") == "2022-01"
    # Gate coverage metadata exposes full target union, page members, and remaining counts.
    gc = job["gate_coverage"]
    assert gc["mode"] == "backfill"
    assert gc["max_records"] == 500
    assert gc["worst_case_rows"] <= 500
    assert gc["page_symbols"] == list(history_starts.keys())
    assert set(gc["target_symbols"]) >= {"2330.TW", "2317.TWSE", "0050.TWSE", "2454.TWSE"}
    assert gc["remaining_count"] == len(gc["remaining_symbols"])

    # Run bounded tick: max_ticks=1, concurrency=1.
    calls: list[tuple[str, str | None, str | None, str | None]] = []
    with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch(calls=calls)):
        schedule = rt.run_scheduled_connectors(
            RunScheduledRequest(
                max_concurrency=1,
                force_connector_ids=[connector_id],
                exclusive_connector_ids=[connector_id],
            )
        )

    assert schedule["summary"]["total_ran"] == 1
    assert schedule["summary"]["total_failed"] == 0
    # Verify non-rotating symbols kept default window while rotating symbols started at 2022-01-01.
    calls_by_sym: dict[str, set[str]] = {}
    for _ds, sym, start, _end in calls:
        calls_by_sym.setdefault(sym, set()).add(start)
    for rot_sym in history_starts:
        code = rot_sym.split(".")[0]
        assert calls_by_sym[code] == {"2022-01-01"}

    # Readback: frontier backlog is 0 and _validate_terminal_readback passes.
    rb = client.get("/api/source-ingest/controller/readback")
    assert rb.status_code == 200, rb.text
    actual = rb.json()
    assert actual["frontier_backlog"] == 0
    assert actual["frontier_backlog_by_connector"] == {}

    conn_rb = next(c for c in actual["connectors"] if c["connector_id"] == connector_id)
    latest = conn_rb["latest_source_record"]
    assert latest is not None
    expected_periods = {
        d.isoformat() for d in expected_finmind_fundamental_period_ends(dataset, date.fromisoformat(RUN_DATE))
    }
    assert latest["metadata"]["date"] in expected_periods
    assert latest["provenance"]["event_time"][:10] in expected_periods
    assert latest["metadata"]["as_of_date"][:10] == RUN_DATE
    assert latest["metadata"]["ingest_job"]["run_date"][:10] == RUN_DATE
    # Historical 2022 rows must never become latest_source_record.
    assert not latest["metadata"]["date"].startswith("2022-")

    # Patch only deployment identity fields because unit test runtime has no container build env.
    deployment = {
        "identity_complete": True,
        "git_sha": "a" * 40,
        "image_digest": "sha256:" + "b" * 64,
        "build_time": "2026-12-22T00:00:00Z",
        "deployment_id": "dep-1",
        "runtime_instance_id": "inst-1",
    }
    actual["controller_state"] = {
        "controller_id": "ctrl-test",
        "sequence_no": 1,
        "deployment": deployment,
    }
    actual["requirement_snapshot"] = {"desired_state_sha256": "abc123", "authoritative": True}
    actual["captured_at"] = RUN_NOW.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    conn_rb["desired_state"] = {
        "dataset": dataset,
        "cadence": "daily",
        "source_class": "live_pull",
        "policy_gates": [],
        "policy_gate_results": {},
    }
    _validate_terminal_readback(
        reconcile=_reconcile_for_connector(connector_id, dataset),
        schedule=schedule,
        actual=actual,
        expected_controller_id="ctrl-test",
        expected_sequence_no=1,
        expected_deployment=deployment,
        expected_exclusive_connector_ids=[connector_id],
        now=RUN_NOW,
    )

    # Explicit record-order check: historical 2022 rows precede current-period rows.
    with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch()):
        ordered_batch = rt.configured_fetcher.fetch_batch(
            connector_id,
            None,
            trace_id="trace-order-check",
            job_parameters=job,
        )
    batch_dates = [r.metadata["event_time"][:10] for r in ordered_batch.records]
    assert batch_dates == sorted(batch_dates)
    assert batch_dates[0].startswith("2022-")
    assert batch_dates[-1] in expected_periods

    # Watermark committed as JSON rotation cursor covering the verified page symbols.
    wm = rt.store.get_watermark(connector_id)
    assert wm is not None and wm.value
    cursor = json.loads(wm.value)
    assert cursor["v"] == 1
    assert cursor["start"] == "2022-01"
    for rot_sym in history_starts:
        assert canonical_tw_fundamental_symbol(rot_sym) in cursor["backfilled"]


# ---------------------------------------------------------------------------
# 2. Multi-day backfill -> new entrant -> maintenance rotation -> gate coverage
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("connector_id", "dataset"),
    [(MONTHLY, "tw_monthly_revenue"), (QUARTERLY, "tw_financial_statement")],
)
def test_multi_day_backfill_new_entrant_maintenance_and_gate_coverage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    connector_id: str,
    dataset: str,
) -> None:
    store_root = tmp_path / "market_data_store"
    # Start with 10 filers + 1 ETF non-filer.
    initial_filers = ["2330.TWSE", "2317.TWSE", "2454.TWSE"] + [f"{2100 + i}.TWSE" for i in range(7)]
    new_entrant = "2881.TWSE"
    symbols_tv = {"0050.TWSE": 500_000_000.0}
    for rank, sym in enumerate(initial_filers):
        symbols_tv[sym] = 400_000_000.0 - rank * 1_000_000.0
    days = _seed_settled_daily_bars(store_root, symbols_tv, days_count=530, end=RUN_DATE)
    _write_listing(store_root, initial_filers, ["0050.TWSE"])

    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    def run_day(day_str: str) -> dict[str, Any]:
        r = client.post(
            "/api/source-ingest/active-universe/schedule",
            json=_deploy_schedule_payload(connector_id, dataset, ACTIVE_INPUT, day_str),
            headers=headers,
        )
        assert r.status_code == 200, r.text
        job = r.json()["jobs"][0]
        with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch()):
            sched = rt.run_scheduled_connectors(
                RunScheduledRequest(
                    max_concurrency=1,
                    force_connector_ids=[connector_id],
                    exclusive_connector_ids=[connector_id],
                )
            )
        assert sched["summary"]["total_ran"] == 1
        assert sched["summary"]["total_failed"] == 0
        return job

    # Drain initial backfill (monthly revenue ~2 days at 6-8/day; quarterly 1 day).
    run_dates = ["2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25"]
    idx = 0
    saw_maintenance = False
    for day_str in run_dates:
        job = run_day(day_str)
        assert job["gate_coverage"]["worst_case_rows"] <= 500
        if job["gate_coverage"]["mode"] == "maintenance":
            saw_maintenance = True
            break
        idx += 1
    assert saw_maintenance, "cursor must switch to maintenance mode once all filers are backfilled"

    # Introduce a new company entering top-60 between two runs.
    store = DailyBarsStore(store_root)
    for d_i, day in enumerate(days):
        store.write_day(
            day,
            [_bar_row(sym, day, 100.0 + d_i * 0.1, tv) for sym, tv in {**symbols_tv, new_entrant: 450_000_000.0}.items()],
            ingest_run_id=f"entrant-{day}",
        )
    _write_listing(store_root, [*initial_filers, new_entrant], ["0050.TWSE"])

    entrant_job = run_day("2026-12-28")
    assert entrant_job["gate_coverage"]["mode"] == "backfill"
    assert entrant_job["symbol_history_starts"] == {new_entrant: "2022-01"}

    # Next run is back in maintenance mode with a short window (not 2022-01).
    maint_job = run_day("2026-12-29")
    assert maint_job["gate_coverage"]["mode"] == "maintenance"
    assert maint_job["gate_coverage"]["worst_case_rows"] <= 500
    assert all(start > "2022-01" for start in maint_job["symbol_history_starts"].values())

    # Verify stored files have expected value_revision & statutory available_time intact.
    norm_dir = store_root / "normalized" / dataset
    assert norm_dir.is_dir()
    stored_rows = [row for p in sorted(norm_dir.glob("date=*/*.jsonl*")) for row in _iter_normalized_rows(p)]
    assert stored_rows
    for srow in stored_rows:
        meta = srow["metadata"]
        assert meta["value_revision"] == FINMIND_FUNDAMENTALS_VALUE_REVISION
        assert meta["available_time"] > meta["event_time"]


def test_completed_backfill_satisfies_gate_market_fundamental_coverage_gaps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "market_data_store"
    filers = ["2330.TWSE", "2317.TWSE", "2454.TWSE", "2881.TWSE"]
    symbols_tv = {"0050.TWSE": 500_000_000.0, **{s: 400_000_000.0 - i * 1_000_000.0 for i, s in enumerate(filers)}}
    days = _seed_settled_daily_bars(store_root, symbols_tv, days_count=530, end=RUN_DATE)
    _write_listing(store_root, filers, ["0050.TWSE"])

    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    for cid, ds in ((MONTHLY, "tw_monthly_revenue"), (QUARTERLY, "tw_financial_statement")):
        r = client.post(
            "/api/source-ingest/active-universe/schedule",
            json=_deploy_schedule_payload(cid, ds, ACTIVE_INPUT, RUN_DATE),
            headers=headers,
        )
        assert r.status_code == 200
        with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch()):
            sched = rt.run_scheduled_connectors(
                RunScheduledRequest(max_concurrency=1, force_connector_ids=[cid], exclusive_connector_ids=[cid])
            )
        assert sched["summary"]["total_failed"] == 0

    from services.source_ingestion.corporate_action_reader import persist_verified_actions

    persist_verified_actions(store_root, [])
    boundary = gmd.build_market_boundary(store_root, policy=gmd.settled_market_policy(), end_date=RUN_DATE)
    dataset_payload = gmd.dataset_for(boundary, strategy_id="test-gate-cov", root=store_root, verify_pit_history=True)
    fake_attest = {
        "schema_version": "daily_bars_survivorship_attestation.v1",
        "includes_delisted": True,
        "includes_suspended": True,
        "sessions": days,
    }
    monkeypatch.setattr(tds, "attest_daily_bars_window", lambda root, sessions, **kw: fake_attest)
    market = tds.market_from_dataset(dataset_payload, root=store_root)
    inputs = [
        {"dataset": "tw_monthly_revenue", "field": "revenue"},
        {"dataset": "tw_monthly_revenue", "field": "mom"},
        {"dataset": "tw_monthly_revenue", "field": "yoy"},
        {"dataset": "tw_quarterly_statements", "field": "eps"},
        {"dataset": "tw_quarterly_statements", "field": "gross_margin"},
        {"dataset": "tw_quarterly_statements", "field": "operating_margin"},
        {"dataset": "tw_quarterly_statements", "field": "roe"},
    ]
    gaps = tds.gate_market_fundamental_coverage_gaps(inputs, market, dataset=dataset_payload)
    assert gaps == [], f"expected full filer coverage, got gaps: {gaps}"


# ---------------------------------------------------------------------------
# 3. Cursor safety: fetch fail, write fail, partial fail, same-day & interrupt rerun
# ---------------------------------------------------------------------------


def test_cursor_does_not_advance_on_fetch_failure_or_write_failure_or_partial_symbol(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
) -> None:
    store_root = settled_universe_fixture["store_root"]
    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    # 3a. Fetch failure -> watermark stays None, next schedule asks for the exact same page.
    r1 = client.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
        headers=headers,
    )
    page1 = r1.json()["jobs"][0]["symbol_history_starts"]
    with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch(always_fail=True)):
        sched_fail = rt.run_scheduled_connectors(
            RunScheduledRequest(max_concurrency=1, force_connector_ids=[MONTHLY], exclusive_connector_ids=[MONTHLY])
        )
    assert sched_fail["summary"]["total_failed"] == 1
    assert rt.store.get_watermark(MONTHLY) is None

    # 3b. Storage write failure -> watermark stays None (never commits cursor before write succeeds).
    rt_w, client_w = _setup_runtime(tmp_path / "write_fail", monkeypatch, store_root)
    headers_w = {"Authorization": f"Bearer {rt_w.controller_token}"}
    r2 = client_w.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
        headers=headers_w,
    )
    assert r2.json()["jobs"][0]["symbol_history_starts"] == page1
    with (
        patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch()),
        patch.object(MarketDataStorageWriter, "write_run", side_effect=OSError("disk full")),
    ):
        sched_write_fail = rt_w.run_scheduled_connectors(
            RunScheduledRequest(max_concurrency=1, force_connector_ids=[MONTHLY], exclusive_connector_ids=[MONTHLY])
        )
    assert sched_write_fail["summary"]["total_failed"] == 1
    assert "disk full" in sched_write_fail["failed"][0]["error"]
    assert rt_w.store.get_watermark(MONTHLY) is None
    r2_retry = client_w.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
        headers=headers_w,
    )
    assert r2_retry.json()["jobs"][0]["symbol_history_starts"] == page1

    # 3c. Partial missing balance sheet on QUARTERLY -> failed symbol stays unbackfilled.
    rq = client.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(QUARTERLY, "tw_financial_statement", ACTIVE_INPUT, RUN_DATE),
        headers=headers,
    )
    q_starts = rq.json()["jobs"][0]["symbol_history_starts"]
    assert "2317.TWSE" in q_starts
    with patch.object(
        FinMindLiveFetcher,
        "fetch_dataset",
        _fake_finmind_fetch(missing_balance_for={"2317"}),
    ):
        sched_partial = rt.run_scheduled_connectors(
            RunScheduledRequest(max_concurrency=1, force_connector_ids=[QUARTERLY], exclusive_connector_ids=[QUARTERLY])
        )
    assert sched_partial["summary"]["total_ran"] == 1
    q_cursor = json.loads(rt.store.get_watermark(QUARTERLY).value)
    assert "2317.TWSE" not in q_cursor["backfilled"]
    assert "2330.TWSE" in q_cursor["backfilled"]


def test_same_day_rerun_and_interrupted_rerun_no_regression_no_skip_no_duplicates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
) -> None:
    store_root = settled_universe_fixture["store_root"]
    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    # Run 1 succeeds
    r1 = client.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
        headers=headers,
    )
    page1_keys = list(r1.json()["jobs"][0]["symbol_history_starts"].keys())
    with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch()):
        rt.run_scheduled_connectors(
            RunScheduledRequest(max_concurrency=1, force_connector_ids=[MONTHLY], exclusive_connector_ids=[MONTHLY])
        )
    wm1 = json.loads(rt.store.get_watermark(MONTHLY).value)
    norm_dir = store_root / "normalized" / "tw_monthly_revenue"
    files_after_run1 = sorted(p.relative_to(norm_dir).as_posix() for p in norm_dir.glob("date=*/*.jsonl*"))

    # Replay exact same job_parameters (simulating same-day rerun / interrupted replay) -> no regression, no dupes
    replayed_job = r1.json()["jobs"][0]
    rt.store.enqueue_frontier(
        connector_id=MONTHLY,
        trace_id="replay-same-day",
        trigger_type="active_universe_scheduled",
        max_attempts=1,
        available_at="2026-12-22T10:31:00Z",
        job_parameters=replayed_job,
    )
    with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch()):
        rt.run_scheduled_connectors(
            RunScheduledRequest(max_concurrency=1, force_connector_ids=[MONTHLY], exclusive_connector_ids=[MONTHLY])
        )
    wm2 = json.loads(rt.store.get_watermark(MONTHLY).value)
    assert set(wm2["backfilled"]) >= set(wm1["backfilled"])
    files_after_replay = sorted(p.relative_to(norm_dir).as_posix() for p in norm_dir.glob("date=*/*.jsonl*"))
    assert files_after_replay == files_after_run1

    # Next scheduled run moves to page 2 without skipping any unbackfilled member.
    r3 = client.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
        headers=headers,
    )
    r3_job = r3.json()["jobs"][0]
    page2_keys = list(r3_job["symbol_history_starts"].keys())
    assert set(page1_keys).isdisjoint(set(page2_keys))
    # Once active filers are backfilled, they stay at the front using the normal window.
    assert r3_job["symbols"][: len(ACTIVE_INPUT)] == list(ACTIVE_INPUT)
    assert "2330.TW" not in page2_keys
    assert "2317.TWSE" not in page2_keys
    assert r3_job["gate_coverage"]["unbackfilled_before_count"] == (
        r1.json()["jobs"][0]["gate_coverage"]["remaining_count"]
    )


# ---------------------------------------------------------------------------
# 4. Active > rule.max_symbols_per_run, fallback, and other connectors unchanged
# ---------------------------------------------------------------------------


def test_active_exceeding_rule_batch_cap_keeps_all_symbols_and_same_job_count(
    settled_universe_fixture: dict[str, Any],
) -> None:
    store_root = settled_universe_fixture["store_root"]
    members = [{"symbol": f"{2300 + i}.TWSE", "tier": "core_universe"} for i in range(15)]
    rule = next(r for r in DEFAULT_SOURCE_UPDATE_RULES if r.connector_id == MONTHLY)

    baseline = build_active_universe_job_fanout(members, rules=[rule], run_date=RUN_DATE)
    assert len(baseline["jobs"]) == 2
    assert [j["symbol_count"] for j in baseline["jobs"]] == [12, 3]

    expanded = build_active_universe_job_fanout(
        members,
        rules=[rule],
        run_date=RUN_DATE,
        market_data_storage_root=store_root,
    )
    assert len(expanded["jobs"]) == len(baseline["jobs"]) == 2
    all_symbols = [s for j in expanded["jobs"] for s in j["symbols"]]
    assert all_symbols == [m["symbol"] for m in members]
    assert all(j["gate_coverage"]["reason"] == "active_exceeds_rule_batch_cap" for j in expanded["jobs"])
    assert all(j["gate_coverage"]["mode"] == "active_only" for j in expanded["jobs"])


def test_missing_storage_root_reports_fallback_and_preserves_active_symbols(tmp_path: Path) -> None:
    missing_root = tmp_path / "does_not_exist"
    members = [{"symbol": s, "tier": "core_universe"} for s in ACTIVE_INPUT]
    rule = next(r for r in DEFAULT_SOURCE_UPDATE_RULES if r.connector_id == MONTHLY)

    fanout = build_active_universe_job_fanout(
        members,
        rules=[rule],
        run_date=RUN_DATE,
        market_data_storage_root=missing_root,
    )
    assert len(fanout["jobs"]) == 1
    job = fanout["jobs"][0]
    assert job["symbols"] == list(ACTIVE_INPUT)
    assert job["gate_coverage"]["status"] == "fallback_active_only"
    assert job["gate_coverage"]["reason"]


def test_other_connectors_fanout_and_watermarks_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "test-token")
    store_root = settled_universe_fixture["store_root"]
    members = [
        {"symbol": "2330.TW", "tier": "core_universe"},
        {"symbol": "2317.TWSE", "tier": "candidate_universe"},
        {"symbol": "6488.TWO", "tier": "archive_universe"},
        {"symbol": "AAPL", "market": "US", "tier": "core_universe"},
        {"symbol": "BTC", "market": "CRYPTO", "tier": "core_universe"},
    ]
    base = build_active_universe_job_fanout(members, run_date=RUN_DATE)
    with_root = build_active_universe_job_fanout(
        members,
        run_date=RUN_DATE,
        market_data_storage_root=store_root,
        connector_watermarks={MONTHLY: None, QUARTERLY: None},
    )
    other_base = [j for j in base["jobs"] if j["connector_id"] not in (MONTHLY, QUARTERLY)]
    other_with = [j for j in with_root["jobs"] if j["connector_id"] not in (MONTHLY, QUARTERLY)]
    assert other_with == other_base

    # Non-rotation calls in ConfiguredConnectorFetcher keep config.fetch.next_watermark untouched.
    store = JsonlConfiguredConnectorStore(tmp_path / "connectors.jsonl")
    adapter = FinMindTaiwanFundamentalsAdapter(connector_id="tw-finmind-valuation", max_records=500)
    fetch = {**dict(adapter.fetch_config()), "next_watermark": "wm-static-keep"}
    store.upsert_config(connector=adapter.connector(), fetch=fetch)
    fetcher = ConfiguredConnectorFetcher(store)
    with patch.object(
        FinMindLiveFetcher,
        "fetch_dataset",
        return_value=(
            {"data": [{"stock_id": "2330", "date": RUN_DATE, "PER": 20.0, "PBR": 5.0, "dividend_yield": 1.5}]},
            {"request_url": "https://api.finmindtrade.com/api/v4/data"},
        ),
    ):
        batch = fetcher.fetch_batch(
            "tw-finmind-valuation",
            "prev-wm",
            job_parameters={"dataset": "tw_valuation_bwibbu", "symbols": ["2330.TWSE"], "run_date": RUN_DATE},
        )
    assert batch.next_watermark == "wm-static-keep"


# ---------------------------------------------------------------------------
# 5. Review regressions: [P1-a] missing data deferral, [P1-b] page-head
#    starvation, [P1-c] isolated rotation fetch errors, [P2] active=12 and
#    hosted alias deduplication.
# ---------------------------------------------------------------------------


def _fake_finmind_fetch_with_errors(
    *,
    error_for: dict[str, Exception] | None = None,
    empty_for: set[str] | None = None,
    missing_balance_for: set[str] | None = None,
    calls: list[tuple[str, str | None]] | None = None,
):
    base = _fake_finmind_fetch(empty_for=empty_for, missing_balance_for=missing_balance_for)

    def _fetch(self, dataset, *, symbol=None, start_date=None, end_date=None):
        if calls is not None:
            calls.append((dataset, symbol))
        if error_for and symbol in error_for:
            raise error_for[symbol]
        return base(self, dataset, symbol=symbol, start_date=start_date, end_date=end_date)

    return _fetch


def _simulate_planner_and_cursor(
    *,
    connector_id: str,
    dataset: str,
    active_symbols: tuple[str, ...],
    non_active_count: int,
    stuck_symbols: set[str],
    days: int = 60,
    start_date: str = RUN_DATE,
) -> dict[str, Any]:
    rule = next(r for r in DEFAULT_SOURCE_UPDATE_RULES if r.connector_id == connector_id and r.dataset == dataset)
    non_active = [f"{3000 + i}.TWSE" for i in range(non_active_count)]
    active_filers = [s for s in active_symbols if not s.startswith("0050")]
    gate_filers = [*active_filers, *non_active]
    resolved = {
        "status": "ok",
        "reason": None,
        "gate_filers": gate_filers,
        "active_filers": active_filers,
        "target_symbols": [*active_symbols, *non_active],
    }
    watermark: str | None = None
    maintenance_days = 0
    backfill_days = 0
    first_page_stuck_hits = 0
    base_day = date.fromisoformat(start_date)
    for offset in range(days):
        run_day = (base_day + timedelta(days=offset)).isoformat()
        plan = _plan_finmind_gate_rotation(
            rule=rule,
            active_symbols=active_symbols,
            resolved=resolved,
            watermark=watermark,
            run_date=run_day,
        )
        if plan["page_symbols"] and canonical_tw_fundamental_symbol(plan["page_symbols"][0]) in stuck_symbols:
            first_page_stuck_hits += 1
        if plan["mode"] == "maintenance":
            maintenance_days += 1
        elif plan["mode"] == "backfill":
            backfill_days += 1
        rotation = plan["rotation"]
        if rotation is None:
            continue
        cursor = parse_finmind_fundamental_cursor(watermark)
        backfilled = set(cursor["backfilled"])
        incomplete = {k: dict(v) for k, v in cursor["incomplete"].items()}
        maint_after = cursor["maint_after"]
        if rotation["mode"] == "backfill":
            for sym in rotation["page_symbols"]:
                canon = canonical_tw_fundamental_symbol(sym)
                if canon in stuck_symbols:
                    attempts = int((incomplete.get(canon) or {}).get("attempts") or 0) + 1
                    deferred_until = (
                        (date.fromisoformat(run_day) + timedelta(days=FINMIND_INCOMPLETE_DEFER_DAYS)).isoformat()
                        if attempts >= FINMIND_CURSOR_MAX_INCOMPLETE_ATTEMPTS
                        else None
                    )
                    incomplete[canon] = {
                        "attempts": attempts,
                        "last_attempt_date": run_day,
                        "deferred_until": deferred_until,
                        "reason": "no_rows",
                    }
                else:
                    backfilled.add(canon)
                    incomplete.pop(canon, None)
        else:
            if rotation["page_symbols"]:
                maint_after = canonical_tw_fundamental_symbol(rotation["page_symbols"][-1])
        watermark = serialize_finmind_fundamental_cursor(
            {
                "v": 1,
                "start": "2022-01",
                "backfilled": sorted(backfilled),
                "incomplete": incomplete,
                "maint_after": maint_after,
                "last_run_date": run_day,
            },
            target_universe=rotation["target_union"],
        )
    final_cursor = parse_finmind_fundamental_cursor(watermark)
    healthy_non_active = {s for s in non_active if s not in stuck_symbols}
    return {
        "maintenance_days": maintenance_days,
        "backfill_days": backfill_days,
        "healthy_backfilled": len(healthy_non_active & set(final_cursor["backfilled"])),
        "healthy_total": len(healthy_non_active),
        "deferred_count": sum(1 for v in final_cursor["incomplete"].values() if v.get("deferred_until")),
        "incomplete": final_cursor["incomplete"],
        "first_page_stuck_hits": first_page_stuck_hits,
    }


def test_permanent_missing_monthly_revenue_defers_and_unblocks_maintenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
) -> None:
    store_root = settled_universe_fixture["store_root"]
    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    def run_day(day_str: str, *, empty_for: set[str]) -> dict[str, Any]:
        r = client.post(
            "/api/source-ingest/active-universe/schedule",
            json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, day_str),
            headers=headers,
        )
        assert r.status_code == 200, r.text
        job = r.json()["jobs"][0]
        with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch(empty_for=empty_for)):
            sched = rt.run_scheduled_connectors(
                RunScheduledRequest(max_concurrency=1, force_connector_ids=[MONTHLY], exclusive_connector_ids=[MONTHLY])
            )
        assert sched["summary"]["total_ran"] == 1
        assert sched["summary"]["total_failed"] == 0
        return job

    saw_maintenance = False
    saw_2454_deferred = False
    saw_2454_behind_fresh = False
    day_cursor = date.fromisoformat(RUN_DATE)
    for step in range(15):
        day_str = (day_cursor + timedelta(days=step)).isoformat()
        job = run_day(day_str, empty_for={"2454"})
        gc = job["gate_coverage"]
        page = gc["page_symbols"]
        if step >= 1 and "2454.TWSE" in page and page[0] != "2454.TWSE":
            saw_2454_behind_fresh = True
        if "2454.TWSE" in gc["deferred_symbols"]:
            saw_2454_deferred = True
            assert gc["incomplete_symbols"]["2454.TWSE"]["reason"] == "no_rows"
            assert gc["incomplete_symbols"]["2454.TWSE"]["attempts"] == FINMIND_CURSOR_MAX_INCOMPLETE_ATTEMPTS
            assert gc["incomplete_symbols"]["2454.TWSE"]["deferred"] is True
        if gc["mode"] == "maintenance" and saw_2454_deferred:
            saw_maintenance = True
            assert "2454.TWSE" not in page
            break
    assert saw_2454_deferred, "2454.TWSE must defer after bounded retries"
    assert saw_maintenance, "maintenance must proceed once healthy filers finish backfill"
    # Fresh companies must precede retrying 2454.TWSE while 2454 has attempts >= 1.
    assert saw_2454_behind_fresh, "retrying 2454.TWSE must drop behind fresh companies"

    # After deferral expires (on RUN_DATE, within static fixture window) and 2454 returns data,
    # it self-heals into backfilled.
    wm_now = rt.store.get_watermark(MONTHLY)
    cur_now = parse_finmind_fundamental_cursor(wm_now.value)
    cur_now["incomplete"]["2454.TWSE"]["deferred_until"] = RUN_DATE
    rt.store.update_watermark(
        replace(
            wm_now,
            value=serialize_finmind_fundamental_cursor(
                cur_now,
                target_universe=settled_universe_fixture["filers"],
            ),
        )
    )
    heal_job = run_day(RUN_DATE, empty_for=set())
    assert heal_job["gate_coverage"]["mode"] == "backfill"
    assert "2454.TWSE" in heal_job["gate_coverage"]["page_symbols"]
    healed_cursor = parse_finmind_fundamental_cursor(rt.store.get_watermark(MONTHLY).value)
    assert "2454.TWSE" in healed_cursor["backfilled"]
    assert "2454.TWSE" not in healed_cursor["incomplete"]


def test_permanent_missing_balance_sheet_defers_and_unblocks_maintenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
) -> None:
    store_root = settled_universe_fixture["store_root"]
    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    day_cursor = date.fromisoformat(RUN_DATE)
    saw_maintenance = False
    for step in range(10):
        day_str = (day_cursor + timedelta(days=step)).isoformat()
        r = client.post(
            "/api/source-ingest/active-universe/schedule",
            json=_deploy_schedule_payload(QUARTERLY, "tw_financial_statement", ACTIVE_INPUT, day_str),
            headers=headers,
        )
        assert r.status_code == 200, r.text
        job = r.json()["jobs"][0]
        gc = job["gate_coverage"]
        with patch.object(
            FinMindLiveFetcher,
            "fetch_dataset",
            _fake_finmind_fetch(missing_balance_for={"2454"}),
        ):
            sched = rt.run_scheduled_connectors(
                RunScheduledRequest(
                    max_concurrency=1, force_connector_ids=[QUARTERLY], exclusive_connector_ids=[QUARTERLY]
                )
            )
        assert sched["summary"]["total_ran"] == 1
        assert sched["summary"]["total_failed"] == 0
        if gc["mode"] == "maintenance" and "2454.TWSE" in gc["deferred_symbols"]:
            saw_maintenance = True
            assert gc["incomplete_symbols"]["2454.TWSE"]["reason"] == (
                f"missing_datasets:{FINMIND_BALANCE_SHEET_DATASET}"
            )
            assert "2454.TWSE" not in gc["page_symbols"]
            break

    assert saw_maintenance, "missing balance sheet must defer and unblock quarterly maintenance"


@pytest.mark.parametrize(
    ("connector_id", "dataset", "stuck_count", "expected_min_maint_days"),
    [
        (MONTHLY, "tw_monthly_revenue", 0, 35),
        (MONTHLY, "tw_monthly_revenue", 1, 30),
        (MONTHLY, "tw_monthly_revenue", 6, 30),
        (QUARTERLY, "tw_financial_statement", 0, 50),
        (QUARTERLY, "tw_financial_statement", 1, 45),
        (QUARTERLY, "tw_financial_statement", 20, 45),
    ],
)
def test_simulation_120_filers_with_missing_data_up_to_full_page(
    connector_id: str,
    dataset: str,
    stuck_count: int,
    expected_min_maint_days: int,
) -> None:
    stuck = {f"{3000 + i}.TWSE" for i in range(stuck_count)}
    sim = _simulate_planner_and_cursor(
        connector_id=connector_id,
        dataset=dataset,
        active_symbols=ACTIVE_INPUT,
        non_active_count=120,
        stuck_symbols=stuck,
        days=60,
    )
    assert sim["healthy_backfilled"] == sim["healthy_total"]
    assert sim["maintenance_days"] >= expected_min_maint_days
    assert sim["deferred_count"] == stuck_count


@pytest.mark.parametrize(
    ("connector_id", "dataset"),
    [(MONTHLY, "tw_monthly_revenue"), (QUARTERLY, "tw_financial_statement")],
)
def test_rotation_fetch_error_isolates_active_and_peer_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
    connector_id: str,
    dataset: str,
) -> None:
    isolated_root = tmp_path / "isolated" / "market_data_store"
    isolated_root.mkdir(parents=True)
    (isolated_root / "daily_bars").symlink_to(settled_universe_fixture["store_root"] / "daily_bars")
    shutil.copy2(
        settled_universe_fixture["base"] / HOSTED_STATE_FILENAME,
        isolated_root.parent / HOSTED_STATE_FILENAME,
    )
    rt, client = _setup_runtime(tmp_path, monkeypatch, isolated_root)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    r = client.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(connector_id, dataset, ACTIVE_INPUT, RUN_DATE),
        headers=headers,
    )
    assert r.status_code == 200, r.text
    job = r.json()["jobs"][0]
    assert "2454.TWSE" in job["gate_coverage"]["page_symbols"]

    with patch.object(
        FinMindLiveFetcher,
        "fetch_dataset",
        _fake_finmind_fetch_with_errors(error_for={"2454": FinMindFetchError("HTTP 400 bad request")}),
    ):
        sched = rt.run_scheduled_connectors(
            RunScheduledRequest(
                max_concurrency=1, force_connector_ids=[connector_id], exclusive_connector_ids=[connector_id]
            )
        )
    assert sched["summary"]["total_ran"] == 1
    assert sched["summary"]["total_failed"] == 0

    # Active symbols and healthy peer rotation symbols ARE written; 2454 is absent.
    norm_dir = isolated_root / "normalized" / dataset
    stored_symbols = {
        row["metadata"]["symbol"]
        for p in sorted(norm_dir.glob("date=*/*.jsonl*"))
        for row in _iter_normalized_rows(p)
    }
    assert {"2330", "2317", "2000"}.issubset(stored_symbols)
    assert "2454" not in stored_symbols

    # Cursor marks active filers & healthy peers backfilled and records 2454 fetch_error.
    cursor = parse_finmind_fundamental_cursor(rt.store.get_watermark(connector_id).value)
    assert "2330.TWSE" in cursor["backfilled"]
    assert "2317.TWSE" in cursor["backfilled"]
    assert "2000.TWSE" in cursor["backfilled"]
    assert "2454.TWSE" not in cursor["backfilled"]
    assert cursor["incomplete"]["2454.TWSE"]["reason"] == "fetch_error"
    assert cursor["incomplete"]["2454.TWSE"]["attempts"] == 1

    # Terminal readback passes with frontier_backlog == 0.
    rb = client.get("/api/source-ingest/controller/readback")
    assert rb.status_code == 200
    actual = rb.json()
    assert actual["frontier_backlog"] == 0
    conn_rb = next(c for c in actual["connectors"] if c["connector_id"] == connector_id)
    deployment = {
        "identity_complete": True,
        "git_sha": "a" * 40,
        "image_digest": "sha256:" + "b" * 64,
        "build_time": "2026-12-22T00:00:00Z",
        "deployment_id": "dep-1",
        "runtime_instance_id": "inst-1",
    }
    actual["controller_state"] = {"controller_id": "ctrl-test", "sequence_no": 1, "deployment": deployment}
    actual["requirement_snapshot"] = {"desired_state_sha256": "abc123", "authoritative": True}
    actual["captured_at"] = RUN_NOW.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    conn_rb["desired_state"] = {
        "dataset": dataset,
        "cadence": "daily",
        "source_class": "live_pull",
        "policy_gates": [],
        "policy_gate_results": {},
    }
    _validate_terminal_readback(
        reconcile=_reconcile_for_connector(connector_id, dataset),
        schedule=sched,
        actual=actual,
        expected_controller_id="ctrl-test",
        expected_sequence_no=1,
        expected_deployment=deployment,
        expected_exclusive_connector_ids=[connector_id],
        now=RUN_NOW,
    )

    # Next schedule places fresh unbackfilled companies ahead of retrying 2454.TWSE.
    r_next = client.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(connector_id, dataset, ACTIVE_INPUT, "2026-12-23"),
        headers=headers,
    )
    assert r_next.status_code == 200
    next_page = r_next.json()["jobs"][0]["gate_coverage"]["page_symbols"]
    if next_page:
        assert next_page[0] != "2454.TWSE"


def test_rotation_error_boundaries_credential_active_and_quota(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
) -> None:
    store_root = settled_universe_fixture["store_root"]

    # 1. Credential error on rotation symbol MUST fail closed (watermark unchanged).
    rt_cred, client_cred = _setup_runtime(tmp_path / "cred", monkeypatch, store_root)
    client_cred.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
        headers={"Authorization": f"Bearer {rt_cred.controller_token}"},
    )
    with patch.object(
        FinMindLiveFetcher,
        "fetch_dataset",
        _fake_finmind_fetch_with_errors(error_for={"2454": FinMindCredentialError("bad token")}),
    ):
        s_cred = rt_cred.run_scheduled_connectors(
            RunScheduledRequest(max_concurrency=1, force_connector_ids=[MONTHLY], exclusive_connector_ids=[MONTHLY])
        )
    assert s_cred["summary"]["total_failed"] == 1
    assert rt_cred.store.get_watermark(MONTHLY) is None

    # 2. Fetch error on active symbol MUST fail closed (watermark unchanged).
    rt_act, client_act = _setup_runtime(tmp_path / "act", monkeypatch, store_root)
    client_act.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
        headers={"Authorization": f"Bearer {rt_act.controller_token}"},
    )
    with patch.object(
        FinMindLiveFetcher,
        "fetch_dataset",
        _fake_finmind_fetch_with_errors(error_for={"2330": FinMindFetchError("HTTP 500")}),
    ):
        s_act = rt_act.run_scheduled_connectors(
            RunScheduledRequest(max_concurrency=1, force_connector_ids=[MONTHLY], exclusive_connector_ids=[MONTHLY])
        )
    assert s_act["summary"]["total_failed"] == 1
    assert rt_act.store.get_watermark(MONTHLY) is None

    # 3. Quota error on rotation symbol preserves active write, stops remaining rotation calls,
    #    and does NOT add incomplete strikes for skipped symbols.
    rt_q, client_q = _setup_runtime(tmp_path / "quota", monkeypatch, store_root)
    r_q = client_q.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
        headers={"Authorization": f"Bearer {rt_q.controller_token}"},
    )
    page_q = r_q.json()["jobs"][0]["gate_coverage"]["page_symbols"]
    calls_q: list[tuple[str, str | None]] = []
    with patch.object(
        FinMindLiveFetcher,
        "fetch_dataset",
        _fake_finmind_fetch_with_errors(error_for={"2454": FinMindQuotaError("quota exceeded")}, calls=calls_q),
    ):
        s_q = rt_q.run_scheduled_connectors(
            RunScheduledRequest(max_concurrency=1, force_connector_ids=[MONTHLY], exclusive_connector_ids=[MONTHLY])
        )
    assert s_q["summary"]["total_ran"] == 1
    assert s_q["summary"]["total_failed"] == 0
    cursor_q = parse_finmind_fundamental_cursor(rt_q.store.get_watermark(MONTHLY).value)
    assert "2330.TWSE" in cursor_q["backfilled"]
    assert "2454.TWSE" not in cursor_q["incomplete"]
    non_active_after_2454 = page_q[page_q.index("2454.TWSE") + 1 :]
    called_syms = {sym for _ds, sym in calls_q}
    for skipped_sym in non_active_after_2454:
        assert skipped_sym.split(".")[0] not in called_syms
        assert skipped_sym not in cursor_q["incomplete"]


def test_monthly_active_12_reports_degraded_row_budget_explicitly(
    settled_universe_fixture: dict[str, Any],
) -> None:
    store_root = settled_universe_fixture["store_root"]
    rule = next(r for r in DEFAULT_SOURCE_UPDATE_RULES if r.connector_id == MONTHLY)
    active_12 = [f"{2000 + i}.TWSE" for i in range(12)]
    members = [{"symbol": s, "tier": "core_universe"} for s in active_12]

    # When active_12 filers are unbackfilled: 12*38=456, delta=23 -> 1 active filer backfills per day (479 <= 500).
    fan_unbackfilled = build_active_universe_job_fanout(
        members,
        rules=[rule],
        run_date=RUN_DATE,
        market_data_storage_root=store_root,
        connector_watermarks={MONTHLY: None},
    )
    job_unback = fan_unbackfilled["jobs"][0]
    assert job_unback["gate_coverage"]["mode"] == "backfill"
    assert len(job_unback["gate_coverage"]["page_symbols"]) == 1
    assert job_unback["gate_coverage"]["worst_case_rows"] == 12 * 38 + (61 - 38)

    # Once active_12 filers are backfilled, remaining non-active filers need 61 > 44 remaining rows.
    wm_active_done = serialize_finmind_fundamental_cursor(
        {"v": 1, "start": "2022-01", "backfilled": active_12, "maint_after": None, "last_run_date": RUN_DATE},
        target_universe=active_12,
    )
    fan_blocked = build_active_universe_job_fanout(
        members,
        rules=[rule],
        run_date=RUN_DATE,
        market_data_storage_root=store_root,
        connector_watermarks={MONTHLY: wm_active_done},
    )
    job_blocked = fan_blocked["jobs"][0]
    gc = job_blocked["gate_coverage"]
    assert gc["status"] == "degraded_row_budget"
    assert gc["mode"] == "active_only"
    assert gc["reason"] == "row_budget_insufficient_for_rotation_page"
    assert gc["page_symbols"] == []
    assert gc["remaining_count"] > 0
    assert job_blocked["symbols"] == active_12
    assert "gate_coverage_rotation" not in job_blocked


@pytest.mark.parametrize(
    ("connector_id", "dataset", "expected_base_rows"),
    [
        (MONTHLY, "tw_monthly_revenue", 3 * 38),
        (QUARTERLY, "tw_financial_statement", 3 * 9),
    ],
)
def test_hosted_actual_active_symbols_dedup_alias_pair(
    settled_universe_fixture: dict[str, Any],
    connector_id: str,
    dataset: str,
    expected_base_rows: int,
) -> None:
    store_root = settled_universe_fixture["store_root"]
    hosted_active = ("2330.TW", "2330.TWSE", "2317.TWSE", "0050.TWSE")
    rule = next(r for r in DEFAULT_SOURCE_UPDATE_RULES if r.connector_id == connector_id and r.dataset == dataset)
    members = [{"symbol": s, "tier": "core_universe"} for s in hosted_active]

    fanout = build_active_universe_job_fanout(
        members,
        rules=[rule],
        run_date=RUN_DATE,
        market_data_storage_root=store_root,
        connector_watermarks={connector_id: None},
    )
    job = fanout["jobs"][0]
    gc = job["gate_coverage"]
    assert job["symbols"][:4] == list(hosted_active)
    assert gc["worst_case_rows"] <= 500
    # 2330 must appear at most once in page_symbols and symbol_history_starts.
    page_2330 = [s for s in gc["page_symbols"] if canonical_tw_fundamental_symbol(s) == "2330.TWSE"]
    assert len(page_2330) == 1
    # Verify base_rows counts canonical active symbols (3), not raw alias strings (4).
    wm_done = serialize_finmind_fundamental_cursor(
        {
            "v": 1,
            "start": "2022-01",
            "backfilled": settled_universe_fixture["filers"],
            "maint_after": None,
            "last_run_date": RUN_DATE,
        },
        target_universe=settled_universe_fixture["filers"],
    )
    plan_only = build_active_universe_update_plan(
        members,
        rules=[rule],
        market_data_storage_root=store_root,
        connector_watermarks={connector_id: wm_done},
        run_date=RUN_DATE,
    )
    maint_gc = plan_only["connector_updates"][0]["gate_coverage"]
    assert maint_gc["mode"] == "maintenance"
    maint_rows = 16 if dataset == "tw_monthly_revenue" else 5
    assert maint_gc["worst_case_rows"] == expected_base_rows + len(maint_gc["page_symbols"]) * maint_rows


# ---------------------------------------------------------------------------
# 6. Schedule-path ranking timeout bound, single-flight, and LRU cache reuse
# ---------------------------------------------------------------------------


def test_slow_boundary_times_out_to_active_only_without_mutating_cursor_and_reuses_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
) -> None:
    from services.source_ingestion.scheduler import SourceWatermark

    store_root = settled_universe_fixture["store_root"]
    clear_finmind_gate_universe_cache()
    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    # Pre-seed a realistic cursor so we can prove fallback never marks or defers any company.
    initial_watermark = serialize_finmind_fundamental_cursor(
        {
            "v": 1,
            "start": "2022-01",
            "backfilled": ["2330.TWSE"],
            "incomplete": {
                "2454.TWSE": {
                    "attempts": 1,
                    "last_attempt_date": "2026-12-21",
                    "deferred_until": None,
                    "reason": "no_rows",
                }
            },
            "maint_after": None,
            "last_run_date": "2026-12-21",
        },
        target_universe=settled_universe_fixture["filers"],
    )
    rt.store.update_watermark(
        SourceWatermark(
            connector_id=MONTHLY,
            source_type="market",
            value=initial_watermark,
            updated_at="2026-12-21T10:30:00Z",
        )
    )

    real_build_boundary = gmd.build_market_boundary
    started = threading.Event()
    release = threading.Event()
    boundary_finished = threading.Event()
    calls = {"n": 0}
    calls_lock = threading.Lock()

    def _slow_boundary(*args: Any, **kwargs: Any):
        with calls_lock:
            calls["n"] += 1
        started.set()
        release.wait(timeout=30.0)
        try:
            return real_build_boundary(*args, **kwargs)
        finally:
            boundary_finished.set()

    with patch.object(gmd, "build_market_boundary", side_effect=_slow_boundary):
        try:
            monkeypatch.setattr(au, "FINMIND_GATE_UNIVERSE_RANKING_TIMEOUT_SECONDS", 0.05)

            # 1. Slow boundary times out into active-only fallback while boundary is still blocked.
            r1 = client.post(
                "/api/source-ingest/active-universe/schedule",
                json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
                headers=headers,
            )
            assert r1.status_code == 200, r1.text
            assert started.wait(timeout=5.0)
            assert not release.is_set()
            assert not boundary_finished.is_set()
            job1 = r1.json()["jobs"][0]
            assert job1["symbols"] == list(ACTIVE_INPUT)
            gc1 = job1["gate_coverage"]
            assert gc1["status"] == "fallback_active_only"
            assert gc1["mode"] == "fallback_active_only"
            assert gc1["reason"] == "gate_universe_timeout"
            assert gc1["page_symbols"] == []
            assert "symbol_history_starts" not in job1
            assert "gate_coverage_rotation" not in job1
            assert calls["n"] == 1

            # 2. Second connector while flight is still running does NOT spawn a second read.
            q_payload = _deploy_schedule_payload(QUARTERLY, "tw_financial_statement", ACTIVE_INPUT, RUN_DATE)
            q_payload["enqueue"] = False
            r_concurrent = client.post(
                "/api/source-ingest/active-universe/schedule",
                json=q_payload,
                headers=headers,
            )
            assert r_concurrent.status_code == 200, r_concurrent.text
            q_gc = r_concurrent.json()["jobs"][0]["gate_coverage"]
            assert q_gc["status"] == "fallback_active_only"
            assert q_gc["reason"] == "gate_universe_timeout"
            assert calls["n"] == 1

            # 3. Running the fallback job updates active symbols without modifying watermark/cursor.
            with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch()):
                sched = rt.run_scheduled_connectors(
                    RunScheduledRequest(
                        max_concurrency=1,
                        force_connector_ids=[MONTHLY],
                        exclusive_connector_ids=[MONTHLY],
                    )
                )
            assert sched["summary"]["total_ran"] == 1
            assert sched["summary"]["total_failed"] == 0
            assert rt.store.get_watermark(MONTHLY).value == initial_watermark

            # 4. Once the ranking finishes, both connectors and a same-day rerun reuse the cache.
            release.set()
            monkeypatch.setattr(au, "FINMIND_GATE_UNIVERSE_RANKING_TIMEOUT_SECONDS", 5.0)

            r_m_ok = client.post(
                "/api/source-ingest/active-universe/schedule",
                json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
                headers=headers,
            )
            assert r_m_ok.status_code == 200, r_m_ok.text
            m_ok_gc = r_m_ok.json()["jobs"][0]["gate_coverage"]
            assert m_ok_gc["status"] == "ok"
            assert m_ok_gc["mode"] == "backfill"
            assert m_ok_gc["page_symbols"]

            r_q_ok = client.post(
                "/api/source-ingest/active-universe/schedule",
                json=_deploy_schedule_payload(QUARTERLY, "tw_financial_statement", ACTIVE_INPUT, RUN_DATE),
                headers=headers,
            )
            assert r_q_ok.status_code == 200, r_q_ok.text
            q_ok_gc = r_q_ok.json()["jobs"][0]["gate_coverage"]
            assert q_ok_gc["status"] == "ok"
            assert q_ok_gc["mode"] == "backfill"
            assert q_ok_gc["page_symbols"]

            m_rerun_payload = _deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE)
            m_rerun_payload["enqueue"] = False
            r_m_rerun = client.post(
                "/api/source-ingest/active-universe/schedule",
                json=m_rerun_payload,
                headers=headers,
            )
            assert r_m_rerun.status_code == 200, r_m_rerun.text
            assert r_m_rerun.json()["jobs"][0]["gate_coverage"]["status"] == "ok"
            assert calls["n"] == 1

            # 5. A different run_date invalidates the per-(root, run_date) cache key.
            next_day_payload = _deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, "2026-12-23")
            next_day_payload["enqueue"] = False
            r_next_day = client.post(
                "/api/source-ingest/active-universe/schedule",
                json=next_day_payload,
                headers=headers,
            )
            assert r_next_day.status_code == 200, r_next_day.text
            assert r_next_day.json()["jobs"][0]["gate_coverage"]["status"] == "ok"
            assert calls["n"] == 2
        finally:
            release.set()
            clear_finmind_gate_universe_cache(wait_seconds=5.0)


def test_gate_universe_cache_delta_active_and_lru_bound(
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
) -> None:
    store_root = settled_universe_fixture["store_root"]
    clear_finmind_gate_universe_cache()
    real_build_boundary = gmd.build_market_boundary
    real_fundamental_universe = tds._fundamental_universe
    boundary_calls = {"n": 0}
    listing_calls: list[list[str]] = []

    def _counting_boundary(*args: Any, **kwargs: Any):
        boundary_calls["n"] += 1
        return real_build_boundary(*args, **kwargs)

    def _counting_listing(symbols: Any, root: Path):
        ordered = list(symbols)
        listing_calls.append(ordered)
        return real_fundamental_universe(ordered, root)

    monkeypatch.setattr(au, "FINMIND_GATE_UNIVERSE_CACHE_MAX_ENTRIES", 2)
    with (
        patch.object(gmd, "build_market_boundary", side_effect=_counting_boundary),
        patch.object(tds, "_fundamental_universe", side_effect=_counting_listing),
    ):
        try:
            # First call populates cache for RUN_DATE.
            res1 = resolve_finmind_gate_filer_universe(
                store_root,
                active_symbols=ACTIVE_INPUT,
                run_date=RUN_DATE,
                top_n=5,
            )
            assert res1["status"] == "ok"
            assert res1["cache_hit"] is False
            assert boundary_calls["n"] == 1
            assert len(listing_calls) == 1

            # Calling again with a new extra active symbol outside top_n classifies only the delta.
            res2 = resolve_finmind_gate_filer_universe(
                store_root,
                active_symbols=(*ACTIVE_INPUT, "2017.TWSE"),
                run_date=RUN_DATE,
                top_n=5,
            )
            assert res2["status"] == "ok"
            assert res2["cache_hit"] is True
            assert "2017.TWSE" in res2["active_filers"]
            assert boundary_calls["n"] == 1
            assert listing_calls[-1] == ["2017.TWSE"]

            # LRU bound of 2 evicts oldest run_date when 3 distinct run_dates are cached.
            resolve_finmind_gate_filer_universe(store_root, active_symbols=ACTIVE_INPUT, run_date="2026-12-23", top_n=5)
            resolve_finmind_gate_filer_universe(store_root, active_symbols=ACTIVE_INPUT, run_date="2026-12-24", top_n=5)
            assert len(au._GATE_UNIVERSE_CACHE) == 2
            assert boundary_calls["n"] == 3

            # RUN_DATE was evicted, so requesting it again recomputes the boundary.
            res_evicted = resolve_finmind_gate_filer_universe(
                store_root,
                active_symbols=ACTIVE_INPUT,
                run_date=RUN_DATE,
                top_n=5,
            )
            assert res_evicted["status"] == "ok"
            assert res_evicted["cache_hit"] is False
            assert boundary_calls["n"] == 4
            assert len(au._GATE_UNIVERSE_CACHE) == 2
        finally:
            clear_finmind_gate_universe_cache(wait_seconds=5.0)


def test_gate_universe_thread_start_failure_clears_active_flight(
    settled_universe_fixture: dict[str, Any],
) -> None:
    store_root = settled_universe_fixture["store_root"]
    clear_finmind_gate_universe_cache()
    real_start = threading.Thread.start
    attempts = {"n": 0}

    def _fail_once(self: threading.Thread) -> None:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("can't start new thread")
        real_start(self)

    try:
        with patch.object(threading.Thread, "start", _fail_once):
            res1 = resolve_finmind_gate_filer_universe(
                store_root,
                active_symbols=ACTIVE_INPUT,
                run_date=RUN_DATE,
                top_n=5,
            )
            assert res1["status"] == "fallback_active_only"
            assert str(res1["reason"]).startswith("market_boundary_unavailable:")
            assert au._GATE_UNIVERSE_ACTIVE_FLIGHT is None

            res2 = resolve_finmind_gate_filer_universe(
                store_root,
                active_symbols=ACTIVE_INPUT,
                run_date=RUN_DATE,
                top_n=5,
            )
            assert res2["status"] == "ok"
            assert res2["gate_filers"]
    finally:
        clear_finmind_gate_universe_cache(wait_seconds=5.0)


def test_gate_store_fingerprint_uses_readonly_daily_bars_reader_and_invalidates_on_manifest_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "market_data_store"
    manifest_dir = store_root / "daily_bars" / "_manifest"
    manifest_dir.mkdir(parents=True)
    m1 = manifest_dir / "date=2026-12-21.json"
    m1.write_text('{"trade_date":"2026-12-21"}\n', encoding="utf-8")
    listing_path = tmp_path / "security-listing.jsonl"
    listing_path.write_text('{"symbol":"2330.TWSE"}\n', encoding="utf-8")

    def _forbid_repair(_root: Any) -> None:
        raise AssertionError("must not write or repair during fingerprint read")

    monkeypatch.setattr(dbs, "_repair_keyed_broker_top_if_needed", _forbid_repair)

    before_files = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    fp1 = au._finmind_gate_store_fingerprint(store_root)
    after_files = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert after_files == before_files

    st_listing = listing_path.stat()
    st_m1 = m1.stat()
    assert fp1 == (
        (st_listing.st_mtime_ns, st_listing.st_size),
        (1, "2026-12-21", st_m1.st_mtime_ns, st_m1.st_size),
    )

    # Modifying an existing manifest changes the fingerprint.
    m1.write_text('{"trade_date":"2026-12-21","generation":2}\n', encoding="utf-8")
    fp2 = au._finmind_gate_store_fingerprint(store_root)
    st_m1_updated = m1.stat()
    assert fp2 != fp1
    assert fp2[1] == (1, "2026-12-21", st_m1_updated.st_mtime_ns, st_m1_updated.st_size)

    # Adding a newer manifest updates count and latest trade date.
    m2 = manifest_dir / "date=2026-12-22.json"
    m2.write_text('{"trade_date":"2026-12-22"}\n', encoding="utf-8")
    fp3 = au._finmind_gate_store_fingerprint(store_root)
    st_m2 = m2.stat()
    assert fp3 != fp2
    assert fp3[1] == (
        2,
        "2026-12-22",
        max(st_m1_updated.st_mtime_ns, st_m2.st_mtime_ns),
        st_m1_updated.st_size + st_m2.st_size,
    )


def _parse_schedule_log_events(stderr: str) -> list[dict[str, Any]]:
    """Extract structured active_universe_schedule JSON events from captured stderr."""
    events: list[dict[str, Any]] = []
    for line in stderr.splitlines():
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and payload.get("event") == "active_universe_schedule":
            events.append(payload)
    return events


def test_schedule_endpoint_reports_phase_timing_and_logs_cache_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    store_root = settled_universe_fixture["store_root"]
    clear_finmind_gate_universe_cache()
    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}
    required_keys = {
        "total_ms",
        "watermarks_ms",
        "fanout_ms",
        "gate_ranking_ms",
        "gate_ranking_fingerprint_ms",
        "ranking_cache_state",
        "ranking_cache_hit",
        "ranking_status",
        "ranking_reason",
        "plan_ms",
        "fanout_rules_ms",
        "lock_wait_ms",
        "authoritative_reconcile_lock_wait_ms",
        "source_execution_lock_wait_ms",
        "enqueue_ms",
    }

    capsys.readouterr()
    try:
        r1 = client.post(
            "/api/source-ingest/active-universe/schedule",
            json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
            headers=headers,
        )
        r2 = client.post(
            "/api/source-ingest/active-universe/schedule",
            json=_deploy_schedule_payload(QUARTERLY, "tw_financial_statement", ACTIVE_INPUT, RUN_DATE),
            headers=headers,
        )
        val_payload = _deploy_schedule_payload("tw-finmind-valuation", "tw_valuation_bwibbu", ACTIVE_INPUT, RUN_DATE)
        r3 = client.post(
            "/api/source-ingest/active-universe/schedule",
            json=val_payload,
            headers=headers,
        )
    finally:
        clear_finmind_gate_universe_cache(wait_seconds=5.0)

    captured_err = capsys.readouterr().err
    assert r1.status_code == 200, r1.text
    assert r2.status_code == 200, r2.text
    assert r3.status_code == 200, r3.text

    t1 = r1.json()["phase_timing"]
    t2 = r2.json()["phase_timing"]
    t3 = r3.json()["phase_timing"]
    for t in (t1, t2, t3):
        assert required_keys.issubset(t.keys())
        for ms_key in (
            "total_ms",
            "watermarks_ms",
            "fanout_ms",
            "gate_ranking_ms",
            "plan_ms",
            "lock_wait_ms",
            "authoritative_reconcile_lock_wait_ms",
            "source_execution_lock_wait_ms",
            "enqueue_ms",
        ):
            assert isinstance(t[ms_key], float)
            assert t[ms_key] >= 0.0
        assert len(t["fanout_rules_ms"]) == 1

    assert t1["ranking_cache_state"] == "miss"
    assert t1["ranking_cache_hit"] is False
    assert isinstance(t1["gate_ranking_fingerprint_ms"], float)
    assert t2["ranking_cache_state"] == "hit"
    assert t2["ranking_cache_hit"] is True
    assert isinstance(t2["gate_ranking_fingerprint_ms"], float)
    assert t3["ranking_cache_state"] == "not_applicable"
    assert t3["ranking_cache_hit"] is None
    assert t3["gate_ranking_fingerprint_ms"] is None

    events = _parse_schedule_log_events(captured_err)
    assert len(events) == 3
    assert [e["outcome"] for e in events] == ["ok", "ok", "ok"]
    assert [e["ranking_cache_state"] for e in events] == ["miss", "hit", "not_applicable"]
    expected_rules = [
        (MONTHLY, "tw_monthly_revenue", 1),
        (QUARTERLY, "tw_financial_statement", 1),
        ("tw-finmind-valuation", "tw_valuation_bwibbu", 1),
    ]
    for event, response_timing, (exp_cid, exp_ds, exp_jobs) in zip(
        events, (t1, t2, t3), expected_rules, strict=True
    ):
        assert required_keys.issubset(event.keys())
        assert event["fanout_rules_ms"] == response_timing["fanout_rules_ms"]
        assert len(event["fanout_rules_ms"]) == 1
        rule_entry = event["fanout_rules_ms"][0]
        assert rule_entry["connector_id"] == exp_cid
        assert rule_entry["dataset"] == exp_ds
        assert isinstance(rule_entry["elapsed_ms"], (int, float))
        assert rule_entry["elapsed_ms"] >= 0.0
        assert rule_entry["job_count"] == exp_jobs


def test_schedule_three_fundamentals_profiles_scoped_watermarks_and_cache_hit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    store_root = settled_universe_fixture["store_root"]
    clear_finmind_gate_universe_cache()
    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    valuation_cid = "tw-finmind-valuation"
    val_adapter = FinMindTaiwanFundamentalsAdapter(
        connector_id=valuation_cid,
        max_records=500,
        connector_metadata={
            "definition_id": valuation_cid,
            "refresh_profile": TW_CHIP_REFRESH_PROFILES[valuation_cid],
        },
    )
    val_connector = val_adapter.connector()
    val_fetch_raw = dict(val_adapter.fetch_config())
    val_fetch_cfg = {
        **{k: val_fetch_raw[k] for k in ("mode", "adapter", "adapter_config", "next_watermark") if k in val_fetch_raw},
        "request": {"dataset": "tw_valuation_bwibbu", "symbols": list(ACTIVE_INPUT)},
        "max_records": 500,
    }
    rt.manager.register_connector(val_connector)
    rt.connector_store.upsert_config(val_connector, val_fetch_cfg)
    rt.schedule_config_store.upsert_schedule(valuation_cid, interval_seconds=86400, enabled=True)

    headers = {"Authorization": f"Bearer {rt.controller_token}"}
    wm_calls: list[str] = []
    real_get_watermark = rt.store.get_watermark

    def _recording_get_watermark(connector_id: str):
        wm_calls.append(connector_id)
        return real_get_watermark(connector_id)

    monkeypatch.setattr(rt.store, "get_watermark", _recording_get_watermark)
    real_build_boundary = gmd.build_market_boundary
    boundary_calls = {"n": 0}

    def _counting_boundary(*args: Any, **kwargs: Any):
        boundary_calls["n"] += 1
        return real_build_boundary(*args, **kwargs)

    # Empty request rules with ?connector_id=... proves server-side filtering against DEFAULT_SOURCE_UPDATE_RULES.
    def _query_payload() -> dict[str, Any]:
        return {
            "members": [
                {
                    "symbol": sym,
                    "tier": "core_universe",
                    "market": "TW",
                    "reason": "paper_active",
                    "metadata": {"mode": "paper", "status": "active"},
                }
                for sym in ACTIVE_INPUT
            ],
            "rules": [],
            "run_date": RUN_DATE,
            "enqueue": True,
        }

    capsys.readouterr()
    try:
        with patch.object(gmd, "build_market_boundary", side_effect=_counting_boundary):
            r_m = client.post(
                f"/api/source-ingest/active-universe/schedule?connector_id={MONTHLY}",
                json=_query_payload(),
                headers=headers,
            )
            wm_after_m = list(wm_calls)
            wm_calls.clear()

            r_q = client.post(
                f"/api/source-ingest/active-universe/schedule?connector_id={QUARTERLY}",
                json=_query_payload(),
                headers=headers,
            )
            wm_after_q = list(wm_calls)
            wm_calls.clear()

            r_v = client.post(
                f"/api/source-ingest/active-universe/schedule?connector_id={valuation_cid}",
                json=_query_payload(),
                headers=headers,
            )
            wm_after_v = list(wm_calls)
    finally:
        clear_finmind_gate_universe_cache(wait_seconds=5.0)

    captured_err = capsys.readouterr().err
    assert r_m.status_code == 200, r_m.text
    assert r_q.status_code == 200, r_q.text
    assert r_v.status_code == 200, r_v.text
    assert boundary_calls["n"] == 1
    assert wm_after_m == [MONTHLY]
    assert wm_after_q == [QUARTERLY]
    assert wm_after_v == []

    b_m, b_q, b_v = r_m.json(), r_q.json(), r_v.json()
    assert b_m["enqueue_status"] == "enqueued"
    assert b_q["enqueue_status"] == "enqueued"
    assert b_v["enqueue_status"] == "enqueued"
    assert [(j["connector_id"], j["dataset"]) for j in b_m["jobs"]] == [(MONTHLY, "tw_monthly_revenue")]
    assert [(j["connector_id"], j["dataset"]) for j in b_q["jobs"]] == [(QUARTERLY, "tw_financial_statement")]
    assert [(j["connector_id"], j["dataset"]) for j in b_v["jobs"]] == [(valuation_cid, "tw_valuation_bwibbu")]
    assert len(b_m["enqueued"]) == len(b_q["enqueued"]) == len(b_v["enqueued"]) == 1
    assert b_m["jobs"][0]["gate_coverage"]["status"] == "ok"
    assert b_q["jobs"][0]["gate_coverage"]["status"] == "ok"
    assert "gate_coverage" not in b_v["jobs"][0]
    assert b_m["phase_timing"]["ranking_cache_state"] == "miss"
    assert b_q["phase_timing"]["ranking_cache_state"] == "hit"
    assert b_q["phase_timing"]["ranking_cache_hit"] is True
    assert b_v["phase_timing"]["ranking_cache_state"] == "not_applicable"
    assert len(b_m["phase_timing"]["fanout_rules_ms"]) == 1
    assert len(b_q["phase_timing"]["fanout_rules_ms"]) == 1
    assert len(b_v["phase_timing"]["fanout_rules_ms"]) == 1
    assert len(rt.store.list_frontier()) == 3

    events = _parse_schedule_log_events(captured_err)
    assert len(events) == 3
    assert all(e["outcome"] == "ok" and e["rule_count"] == 1 for e in events)
    for event, (exp_cid, exp_ds) in zip(
        events,
        [
            (MONTHLY, "tw_monthly_revenue"),
            (QUARTERLY, "tw_financial_statement"),
            (valuation_cid, "tw_valuation_bwibbu"),
        ],
        strict=True,
    ):
        assert len(event["fanout_rules_ms"]) == 1
        assert event["fanout_rules_ms"][0]["connector_id"] == exp_cid
        assert event["fanout_rules_ms"][0]["dataset"] == exp_ds
        assert isinstance(event["fanout_rules_ms"][0]["elapsed_ms"], (int, float))
        assert event["fanout_rules_ms"][0]["elapsed_ms"] >= 0.0


class _RecordingLock:
    """Thread-lock wrapper that records acquire(timeout=...) arguments."""

    def __init__(self, inner: threading.RLock) -> None:
        self._inner = inner
        self.acquire_calls: list[tuple[bool, float]] = []

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        self.acquire_calls.append((blocking, timeout))
        return self._inner.acquire(blocking=blocking, timeout=timeout)

    def release(self) -> None:
        self._inner.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def test_schedule_enqueues_without_waiting_when_source_execution_lock_held(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
) -> None:
    from services.source_ingestion.routers import catalog_controller

    # Structural budget invariants: 20 s total budget leaves 10 s under the 30 s caller timeout.
    assert catalog_controller.ACTIVE_UNIVERSE_SCHEDULE_BUDGET_SECONDS == 20.0
    assert (
        0.0
        < catalog_controller.ACTIVE_UNIVERSE_SCHEDULE_MIN_LOCK_RESERVE_SECONDS
        < catalog_controller.ACTIVE_UNIVERSE_SCHEDULE_BUDGET_SECONDS
    )
    assert (
        au.FINMIND_GATE_UNIVERSE_RANKING_TIMEOUT_SECONDS
        + catalog_controller.ACTIVE_UNIVERSE_SCHEDULE_MIN_LOCK_RESERVE_SECONDS
        <= catalog_controller.ACTIVE_UNIVERSE_SCHEDULE_BUDGET_SECONDS
    )

    store_root = settled_universe_fixture["store_root"]
    clear_finmind_gate_universe_cache()
    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    valuation_cid = "tw-finmind-valuation"
    val_adapter = FinMindTaiwanFundamentalsAdapter(
        connector_id=valuation_cid,
        max_records=500,
        connector_metadata={
            "definition_id": valuation_cid,
            "refresh_profile": TW_CHIP_REFRESH_PROFILES[valuation_cid],
        },
    )
    val_connector = val_adapter.connector()
    val_fetch_raw = dict(val_adapter.fetch_config())
    val_fetch_cfg = {
        **{k: val_fetch_raw[k] for k in ("mode", "adapter", "adapter_config", "next_watermark") if k in val_fetch_raw},
        "request": {"dataset": "tw_valuation_bwibbu", "symbols": list(ACTIVE_INPUT)},
        "max_records": 500,
    }
    rt.manager.register_connector(val_connector)
    rt.connector_store.upsert_config(val_connector, val_fetch_cfg)
    rt.schedule_config_store.upsert_schedule(valuation_cid, interval_seconds=86400, enabled=True)

    raw_exec_lock = rt.source_execution_lock
    recorded_exec_lock = _RecordingLock(raw_exec_lock)
    rt.source_execution_lock = recorded_exec_lock  # type: ignore[assignment]
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    held = threading.Event()
    release = threading.Event()

    def _hold_execution_lock() -> None:
        raw_exec_lock.acquire()
        try:
            held.set()
            release.wait(timeout=10.0)
        finally:
            raw_exec_lock.release()

    holder = threading.Thread(target=_hold_execution_lock, daemon=True)
    holder.start()
    assert held.wait(timeout=5.0)
    try:
        r_monthly = client.post(
            "/api/source-ingest/active-universe/schedule",
            json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
            headers=headers,
        )
        r_quarterly = client.post(
            "/api/source-ingest/active-universe/schedule",
            json=_deploy_schedule_payload(QUARTERLY, "tw_financial_statement", ACTIVE_INPUT, RUN_DATE),
            headers=headers,
        )
        r_valuation = client.post(
            "/api/source-ingest/active-universe/schedule",
            json=_deploy_schedule_payload(valuation_cid, "tw_valuation_bwibbu", ACTIVE_INPUT, RUN_DATE),
            headers=headers,
        )
        r_monthly_dup = client.post(
            "/api/source-ingest/active-universe/schedule",
            json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
            headers=headers,
        )
        # All requests returned while holder still owns source_execution_lock.
        assert not release.is_set()
        assert holder.is_alive()
    finally:
        release.set()
        holder.join(timeout=5.0)
        clear_finmind_gate_universe_cache(wait_seconds=5.0)

    expected_cache_states = [
        (r_monthly, "miss"),
        (r_quarterly, "hit"),
        (r_valuation, "not_applicable"),
        (r_monthly_dup, "hit"),
    ]
    for resp, cache_state in expected_cache_states:
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["enqueue_status"] == "enqueued"
        assert len(body["enqueued"]) == 1
        assert body["phase_timing"]["lock_timed_out"] is False
        assert body["phase_timing"]["source_execution_lock_wait_ms"] == 0.0
        assert body["phase_timing"]["ranking_cache_state"] == cache_state

    assert recorded_exec_lock.acquire_calls == []
    assert r_monthly_dup.json()["enqueued"][0]["frontier_id"] == r_monthly.json()["enqueued"][0]["frontier_id"]
    queued = rt.store.list_frontier(status="queued")
    assert len(queued) == 3

    claimed = rt.store.claim_due_frontier(limit=10)
    assert len(claimed) == 3
    assert {item.connector_id for item in claimed} == {MONTHLY, QUARTERLY, valuation_cid}


def test_schedule_waits_past_2s_for_authoritative_reconcile_lock_within_budget_and_enqueues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
) -> None:
    store_root = settled_universe_fixture["store_root"]
    clear_finmind_gate_universe_cache()
    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    held = threading.Event()
    wait_started = threading.Event()
    released = threading.Event()
    stop_early = threading.Event()
    raw_reconcile_lock = rt.authoritative_reconcile_lock

    class _SignalOnAcquireLock(_RecordingLock):
        def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
            wait_started.set()
            return super().acquire(blocking=blocking, timeout=timeout)

    rt.authoritative_reconcile_lock = _SignalOnAcquireLock(raw_reconcile_lock)  # type: ignore[assignment]

    def _hold_reconcile_lock_briefly() -> None:
        raw_reconcile_lock.acquire()
        try:
            held.set()
            # Start the 2.2 s hold only once the handler enters acquire(), so ranking
            # time cannot shorten the measured lock wait below 2 s.
            wait_started.wait(timeout=10.0)
            stop_early.wait(timeout=2.2)
        finally:
            raw_reconcile_lock.release()
            released.set()

    holder = threading.Thread(target=_hold_reconcile_lock_briefly, daemon=True)
    holder.start()
    assert held.wait(timeout=5.0)
    try:
        resp = client.post(
            "/api/source-ingest/active-universe/schedule",
            json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
            headers=headers,
        )
    finally:
        stop_early.set()
        holder.join(timeout=5.0)
        clear_finmind_gate_universe_cache(wait_seconds=5.0)

    assert released.is_set()
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["enqueue_status"] == "enqueued"
    assert len(body["enqueued"]) == 1
    assert body["phase_timing"]["lock_timed_out"] is False
    assert body["phase_timing"]["timed_out_lock"] is None
    assert body["phase_timing"]["authoritative_reconcile_lock_wait_ms"] >= 2000.0
    assert body["phase_timing"]["lock_timeout_seconds"] > 2.0
    assert len(rt.store.list_frontier()) == 1


def test_schedule_bounded_when_authoritative_reconcile_lock_held_past_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    from services.source_ingestion.routers import catalog_controller

    store_root = settled_universe_fixture["store_root"]
    clear_finmind_gate_universe_cache()
    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    raw_reconcile_lock = rt.authoritative_reconcile_lock
    recorded_reconcile_lock = _RecordingLock(raw_reconcile_lock)
    rt.authoritative_reconcile_lock = recorded_reconcile_lock  # type: ignore[assignment]
    monkeypatch.setattr(catalog_controller, "ACTIVE_UNIVERSE_SCHEDULE_BUDGET_SECONDS", 0.25)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    held = threading.Event()
    release = threading.Event()

    def _hold_reconcile_lock() -> None:
        raw_reconcile_lock.acquire()
        try:
            held.set()
            release.wait(timeout=10.0)
        finally:
            raw_reconcile_lock.release()

    holder = threading.Thread(target=_hold_reconcile_lock, daemon=True)
    holder.start()
    assert held.wait(timeout=5.0)
    capsys.readouterr()
    try:
        resp = client.post(
            "/api/source-ingest/active-universe/schedule",
            json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
            headers=headers,
        )
        assert not release.is_set()
        assert holder.is_alive()
    finally:
        release.set()
        holder.join(timeout=5.0)
        clear_finmind_gate_universe_cache(wait_seconds=5.0)

    captured_err = capsys.readouterr().err
    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body["enqueue_status"] == "lock_timeout"
    assert body["detail"]["code"] == "active_universe_schedule_lock_timeout"
    assert body["detail"]["lock"] == "authoritative_reconcile_lock"
    assert body["lock_timeout"]["lock"] == "authoritative_reconcile_lock"
    assert body["enqueued"] == []
    assert body["phase_timing"]["lock_timed_out"] is True
    assert body["phase_timing"]["timed_out_lock"] == "authoritative_reconcile_lock"
    assert body["phase_timing"]["lock_timeout_seconds"] <= 0.25
    assert rt.store.list_frontier() == []
    assert recorded_reconcile_lock.acquire_calls
    blocking, timeout = recorded_reconcile_lock.acquire_calls[0]
    assert blocking is True
    assert 0.0 <= timeout <= 0.25
    events = _parse_schedule_log_events(captured_err)
    assert len(events) == 1
    event = events[0]
    assert event["outcome"] == "lock_timeout"
    assert event["lock_timed_out"] is True
    assert event["timed_out_lock"] == "authoritative_reconcile_lock"
    assert event["enqueued_count"] == 0
    assert len(event["fanout_rules_ms"]) == 1
    assert event["fanout_rules_ms"][0]["connector_id"] == MONTHLY
    assert event["fanout_rules_ms"][0]["dataset"] == "tw_monthly_revenue"


def test_schedule_clamps_lock_wait_to_remaining_budget_and_no_partial_enqueue_on_auth_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    from services.source_ingestion.routers import catalog_controller

    store_root = settled_universe_fixture["store_root"]
    clear_finmind_gate_universe_cache()
    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)

    # Mark only the SECOND connector (QUARTERLY) as controller-owned so an unauthenticated
    # multi-job request must reject with 401 before enqueuing the FIRST connector (MONTHLY).
    q_cfg = rt.connector_store.get_config(QUARTERLY)
    assert q_cfg is not None
    managed_q = replace(
        q_cfg.connector,
        metadata={
            **dict(q_cfg.connector.metadata),
            "persona_source_reconciliation": {"managed_by": "persona_source_provisioning_reconciler"},
        },
    )
    rt.connector_store.upsert_config(managed_q, q_cfg.fetch)

    # 1. Verify ranking budget reserves lock headroom and lock timeout clamps to remaining handler budget.
    monkeypatch.setattr(catalog_controller, "ACTIVE_UNIVERSE_SCHEDULE_BUDGET_SECONDS", 1.0)
    monkeypatch.setattr(catalog_controller, "ACTIVE_UNIVERSE_SCHEDULE_MIN_LOCK_RESERVE_SECONDS", 0.4)
    seen_ranking_timeouts: list[float | None] = []
    real_fanout = catalog_controller.build_active_universe_job_fanout

    def _spy_fanout(*args: Any, **kwargs: Any):
        seen_ranking_timeouts.append(kwargs.get("ranking_timeout_seconds"))
        return real_fanout(*args, **kwargs)

    monkeypatch.setattr(catalog_controller, "build_active_universe_job_fanout", _spy_fanout)

    # 2. Multi-job request where the second connector is controller-owned without auth must enqueue ZERO jobs.
    capsys.readouterr()
    r_unauth = client.post(
        "/api/source-ingest/active-universe/schedule",
        json={
            "members": [
                {"symbol": sym, "tier": "core_universe", "market": "TW", "reason": "paper_active"}
                for sym in ACTIVE_INPUT
            ],
            "rules": [
                next(r for r in DEFAULT_SOURCE_UPDATE_RULES if r.connector_id == MONTHLY).to_dict(),
                next(r for r in DEFAULT_SOURCE_UPDATE_RULES if r.connector_id == QUARTERLY).to_dict(),
            ],
            "run_date": RUN_DATE,
            "enqueue": True,
        },
    )
    captured_err = capsys.readouterr().err
    clear_finmind_gate_universe_cache(wait_seconds=5.0)
    assert r_unauth.status_code == 401
    assert rt.store.list_frontier() == []
    assert seen_ranking_timeouts
    assert seen_ranking_timeouts[0] is not None
    # lock_reserve = min(0.4, 1.0 * 0.25) = 0.25 -> ranking budget <= 0.75
    assert 0.0 < seen_ranking_timeouts[0] <= 0.75
    events = _parse_schedule_log_events(captured_err)
    assert len(events) == 1
    assert events[0]["outcome"] == "error"
    assert events[0]["rule_count"] == 2
    assert [(r["connector_id"], r["dataset"]) for r in events[0]["fanout_rules_ms"]] == [
        (MONTHLY, "tw_monthly_revenue"),
        (QUARTERLY, "tw_financial_statement"),
    ]


def test_schedule_phase_timing_log_reaches_stderr_under_default_uvicorn_logging(
    tmp_path: Path,
    settled_universe_fixture: dict[str, Any],
) -> None:
    import os
    import subprocess
    import sys

    store_root = settled_universe_fixture["store_root"]
    data_dir = tmp_path / "data"
    env = {
        **os.environ,
        "SOURCE_INGEST_STARTUP_STAGE_LOG": "0",
        "SOURCE_INGEST_DATA_DIR": str(data_dir),
        "SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT": str(store_root),
        "FINMIND_API_TOKEN": "test-token",
    }
    script = f"""
import logging
import logging.config
import uvicorn.config
from fastapi.testclient import TestClient

logging.config.dictConfig(uvicorn.config.LOGGING_CONFIG)

import services.source_ingestion.main as svc_main
import services.source_ingestion.routers.catalog_controller as cc
from services.source_ingestion.active_universe import DEFAULT_SOURCE_UPDATE_RULES
from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
from services.source_ingestion.connectors.finmind_taiwan import FinMindTaiwanFundamentalsAdapter

assert logging.getLogger().handlers == []
cc_logger = logging.getLogger(cc.__name__)
assert cc_logger.getEffectiveLevel() == logging.WARNING
assert cc_logger.isEnabledFor(logging.INFO) is False

rt = svc_main.runtime
active = {list(ACTIVE_INPUT)!r}
try:
    for cid, ds in (({MONTHLY!r}, "tw_monthly_revenue"), ({QUARTERLY!r}, "tw_financial_statement")):
        adapter = FinMindTaiwanFundamentalsAdapter(
            connector_id=cid,
            max_records=500,
            connector_metadata={{"definition_id": cid, "refresh_profile": TW_CHIP_REFRESH_PROFILES[cid]}},
        )
        connector = adapter.connector()
        fetch_raw = dict(adapter.fetch_config())
        fetch_cfg = {{
            **{{k: fetch_raw[k] for k in ("mode", "adapter", "adapter_config", "next_watermark") if k in fetch_raw}},
            "request": {{"dataset": ds, "symbols": active}},
            "max_records": 500,
        }}
        rt.manager.register_connector(connector)
        rt.connector_store.upsert_config(connector, fetch_cfg)
        rt.schedule_config_store.upsert_schedule(cid, interval_seconds=86400, enabled=True)

    client = TestClient(svc_main.app)
    headers = {{"Authorization": f"Bearer {{rt.controller_token}}"}}
    members = [
        {{
            "symbol": sym,
            "tier": "core_universe",
            "market": "TW",
            "reason": "paper_active",
            "metadata": {{"mode": "paper", "status": "active"}},
        }}
        for sym in active
    ]
    for cid, ds in (({MONTHLY!r}, "tw_monthly_revenue"), ({QUARTERLY!r}, "tw_financial_statement")):
        rule = next(r for r in DEFAULT_SOURCE_UPDATE_RULES if r.connector_id == cid and r.dataset == ds)
        resp = client.post(
            "/api/source-ingest/active-universe/schedule",
            json={{
                "members": members,
                "rules": [rule.to_dict()],
                "run_date": {RUN_DATE!r},
                "enqueue": True,
            }},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
finally:
    rt.snapshot_universe.stop_background_sweeps()
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"subprocess failed\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    events = _parse_schedule_log_events(proc.stderr)
    assert len(events) == 2

    ev_m, ev_q = events
    assert ev_m["outcome"] == "ok"
    assert ev_m["ranking_cache_state"] == "miss"
    assert ev_m["enqueued_count"] == 1
    for key in ("watermarks_ms", "fanout_ms", "lock_wait_ms", "enqueue_ms"):
        assert isinstance(ev_m[key], (int, float))
        assert ev_m[key] >= 0.0
    assert len(ev_m["fanout_rules_ms"]) == 1
    assert ev_m["fanout_rules_ms"][0]["connector_id"] == MONTHLY
    assert ev_m["fanout_rules_ms"][0]["dataset"] == "tw_monthly_revenue"
    assert isinstance(ev_m["fanout_rules_ms"][0]["elapsed_ms"], (int, float))
    assert ev_m["fanout_rules_ms"][0]["elapsed_ms"] >= 0.0
    assert ev_m["fanout_rules_ms"][0]["job_count"] == 1

    assert ev_q["outcome"] == "ok"
    assert ev_q["ranking_cache_state"] == "hit"
    assert ev_q["enqueued_count"] == 1
    assert len(ev_q["fanout_rules_ms"]) == 1
    assert ev_q["fanout_rules_ms"][0]["connector_id"] == QUARTERLY
    assert ev_q["fanout_rules_ms"][0]["dataset"] == "tw_financial_statement"
    assert isinstance(ev_q["fanout_rules_ms"][0]["elapsed_ms"], (int, float))
    assert ev_q["fanout_rules_ms"][0]["elapsed_ms"] >= 0.0
    assert ev_q["fanout_rules_ms"][0]["job_count"] == 1


# ---------------------------------------------------------------------------
# 7. FINMIND-GATE-PENDING-PAGE-20261226: pending page reuse & drain safety
# ---------------------------------------------------------------------------


def _attach_terminal_readback_identity(
    actual: dict[str, Any],
    *,
    connector_id: str,
    dataset: str,
    now_dt: datetime,
) -> tuple[dict[str, Any], dict[str, Any]]:
    conn_rb = next(c for c in actual["connectors"] if c["connector_id"] == connector_id)
    deployment = {
        "identity_complete": True,
        "git_sha": "a" * 40,
        "image_digest": "sha256:" + "b" * 64,
        "build_time": "2026-12-22T00:00:00Z",
        "deployment_id": "dep-1",
        "runtime_instance_id": "inst-1",
    }
    actual["controller_state"] = {
        "controller_id": "ctrl-test",
        "sequence_no": 1,
        "deployment": deployment,
    }
    actual["requirement_snapshot"] = {"desired_state_sha256": "abc123", "authoritative": True}
    actual["captured_at"] = now_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    conn_rb["desired_state"] = {
        "dataset": dataset,
        "cadence": "daily",
        "source_class": "live_pull",
        "policy_gates": [],
        "policy_gate_results": {},
    }
    return conn_rb, deployment


@pytest.mark.parametrize(
    ("connector_id", "dataset"),
    [(MONTHLY, "tw_monthly_revenue"), (QUARTERLY, "tw_financial_statement")],
)
def test_same_session_pending_page_not_stacked_and_advances_cursor_in_one_tick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
    connector_id: str,
    dataset: str,
) -> None:
    store_root = settled_universe_fixture["store_root"]
    clear_finmind_gate_universe_cache()
    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    # Plan a real rotation/backfill page (simulating the 12/23 queued item).
    plan_payload = _deploy_schedule_payload(connector_id, dataset, ACTIVE_INPUT, RUN_DATE)
    plan_payload["enqueue"] = False
    planned_resp = client.post("/api/source-ingest/active-universe/schedule", json=plan_payload, headers=headers)
    assert planned_resp.status_code == 200, planned_resp.text
    page1_job = planned_resp.json()["jobs"][0]
    page1_keys = list(page1_job["symbol_history_starts"].keys())
    assert page1_keys
    assert page1_job["gate_coverage"]["mode"] == "backfill"
    assert page1_job["gate_coverage"]["max_records"] == 500

    # Enqueue that single due queued item (attempts=0, available_at in past, unstructured/None watermark).
    pending_item = rt.store.enqueue_frontier(
        connector_id=connector_id,
        trace_id=f"active-universe-{connector_id}-{RUN_DATE}",
        trigger_type="active_universe_scheduled",
        max_attempts=2,
        available_at="2026-12-22T01:00:00Z",
        job_parameters=page1_job,
    )
    assert rt.store.get_watermark(connector_id) is None

    # A subsequent schedule call with differing job_parameters must NOT stack a second page.
    diff_active = ("2330.TW", "2317.TWSE", "0050.TWSE", "2454.TWSE")
    r_dup = client.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(connector_id, dataset, diff_active, RUN_DATE),
        headers=headers,
    )
    assert r_dup.status_code == 200, r_dup.text
    dup_body = r_dup.json()
    assert dup_body["enqueue_status"] == "pending_frontier_exists"
    assert dup_body["enqueued"] == []
    assert dup_body["summary"]["enqueued_count"] == 0
    assert dup_body["summary"]["pending_frontier_count"] == 1
    assert [f["frontier_id"] for f in dup_body["pending_frontier"]] == [pending_item.frontier_id]
    assert [f.frontier_id for f in rt.store.list_frontier(status="queued")] == [pending_item.frontier_id]

    # Single bounded tick (max_concurrency=1) consumes the pending page and advances the cursor.
    with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch()):
        sched = rt.run_scheduled_connectors(
            RunScheduledRequest(
                max_concurrency=1,
                force_connector_ids=[connector_id],
                exclusive_connector_ids=[connector_id],
            )
        )
    assert sched["summary"]["total_ran"] == 1
    assert sched["summary"]["total_failed"] == 0
    assert rt.store.get_frontier(pending_item.frontier_id).status == "done"

    cursor = parse_finmind_fundamental_cursor(rt.store.get_watermark(connector_id).value)
    for rot_sym in page1_keys:
        assert canonical_tw_fundamental_symbol(rot_sym) in cursor["backfilled"]

    rb = client.get("/api/source-ingest/controller/readback")
    assert rb.status_code == 200
    actual = rb.json()
    assert actual["frontier_backlog"] == 0
    assert actual["frontier_backlog_by_connector"] == {}
    _conn_rb, deployment = _attach_terminal_readback_identity(
        actual, connector_id=connector_id, dataset=dataset, now_dt=RUN_NOW
    )
    _validate_terminal_readback(
        reconcile=_reconcile_for_connector(connector_id, dataset),
        schedule=sched,
        actual=actual,
        expected_controller_id="ctrl-test",
        expected_sequence_no=1,
        expected_deployment=deployment,
        expected_exclusive_connector_ids=[connector_id],
        now=RUN_NOW,
    )

    # Next schedule moves cleanly to disjoint Page 2 (no duplicate or skipped page).
    r_next = client.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(connector_id, dataset, ACTIVE_INPUT, "2026-12-23"),
        headers=headers,
    )
    assert r_next.status_code == 200, r_next.text
    next_body = r_next.json()
    assert next_body["enqueue_status"] == "enqueued"
    assert len(next_body["enqueued"]) == 1
    page2_keys = list((next_body["jobs"][0].get("symbol_history_starts") or {}).keys())
    assert set(page1_keys).isdisjoint(set(page2_keys))
    clear_finmind_gate_universe_cache(wait_seconds=5.0)


@pytest.mark.parametrize(
    ("connector_id", "dataset"),
    [(MONTHLY, "tw_monthly_revenue"), (QUARTERLY, "tw_financial_statement")],
)
def test_older_session_pending_page_drains_first_then_schedules_disjoint_current_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
    connector_id: str,
    dataset: str,
) -> None:
    store_root = settled_universe_fixture["store_root"]
    clear_finmind_gate_universe_cache()
    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    older_day = "2026-12-22"
    current_day = "2026-12-23"
    # Seed a due pending Page 1 from the older trading day (like 12/23 stranded on 12/26+).
    plan_old = _deploy_schedule_payload(connector_id, dataset, ACTIVE_INPUT, older_day)
    plan_old["enqueue"] = False
    r_old = client.post("/api/source-ingest/active-universe/schedule", json=plan_old, headers=headers)
    assert r_old.status_code == 200, r_old.text
    old_job = r_old.json()["jobs"][0]
    page1_keys = list(old_job["symbol_history_starts"].keys())
    assert page1_keys
    old_item = rt.store.enqueue_frontier(
        connector_id=connector_id,
        trace_id=f"active-universe-{connector_id}-{older_day}",
        trigger_type="active_universe_scheduled",
        max_attempts=2,
        available_at="2026-12-22T01:00:00Z",
        job_parameters=old_job,
    )

    # First schedule for current_day defers enqueue until the older page drains.
    r_defer = client.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(connector_id, dataset, ACTIVE_INPUT, current_day),
        headers=headers,
    )
    assert r_defer.status_code == 200, r_defer.text
    defer_body = r_defer.json()
    assert defer_body["enqueue_status"] == "pending_frontier_exists"
    assert defer_body["enqueued"] == []
    assert [f["frontier_id"] for f in defer_body["pending_frontier"]] == [old_item.frontier_id]
    skip_entry = next(s for s in defer_body["skipped"] if s.get("reason") == "pending-frontier-exists")
    assert skip_entry["existing_run_date"] == older_day
    assert len(rt.store.list_frontier(status="queued")) == 1

    # Tick 1 drains the older-day page and advances the cursor.
    with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch()):
        sched1 = rt.run_scheduled_connectors(
            RunScheduledRequest(
                max_concurrency=1,
                force_connector_ids=[connector_id],
                exclusive_connector_ids=[connector_id],
            )
        )
    assert sched1["summary"]["total_ran"] == 1
    assert sched1["summary"]["total_failed"] == 0
    assert rt.store.get_frontier(old_item.frontier_id).status == "done"
    rb1 = client.get("/api/source-ingest/controller/readback").json()
    assert rb1["frontier_backlog"] == 0
    _attach_terminal_readback_identity(rb1, connector_id=connector_id, dataset=dataset, now_dt=RUN_NOW)
    _validate_terminal_readback(
        reconcile=_reconcile_for_connector(connector_id, dataset),
        schedule=sched1,
        actual=rb1,
        expected_controller_id="ctrl-test",
        expected_sequence_no=1,
        expected_deployment=rb1["controller_state"]["deployment"],
        expected_exclusive_connector_ids=[connector_id],
        now=RUN_NOW,
    )

    # Second schedule for current_day now plans disjoint Page 2 against the advanced cursor.
    r_cur = client.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(connector_id, dataset, ACTIVE_INPUT, current_day),
        headers=headers,
    )
    assert r_cur.status_code == 200, r_cur.text
    cur_body = r_cur.json()
    assert cur_body["enqueue_status"] == "enqueued"
    assert len(cur_body["enqueued"]) == 1
    cur_job = cur_body["jobs"][0]
    page2_keys = list((cur_job.get("symbol_history_starts") or {}).keys())
    assert set(page1_keys).isdisjoint(set(page2_keys))
    assert cur_job["gate_coverage"]["worst_case_rows"] <= 500

    # Tick 2 drains current_day Page 2 so latest_source_record.as_of_date == current_day.
    with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch()):
        sched2 = rt.run_scheduled_connectors(
            RunScheduledRequest(
                max_concurrency=1,
                force_connector_ids=[connector_id],
                exclusive_connector_ids=[connector_id],
            )
        )
    assert sched2["summary"]["total_ran"] == 1
    assert sched2["summary"]["total_failed"] == 0
    rb2 = client.get("/api/source-ingest/controller/readback").json()
    assert rb2["frontier_backlog"] == 0
    conn_rb2, deployment2 = _attach_terminal_readback_identity(
        rb2, connector_id=connector_id, dataset=dataset, now_dt=RUN_NOW
    )
    assert conn_rb2["latest_source_record"]["metadata"]["as_of_date"][:10] == current_day
    _validate_terminal_readback(
        reconcile=_reconcile_for_connector(connector_id, dataset),
        schedule=sched2,
        actual=rb2,
        expected_controller_id="ctrl-test",
        expected_sequence_no=1,
        expected_deployment=deployment2,
        expected_exclusive_connector_ids=[connector_id],
        now=RUN_NOW,
    )
    clear_finmind_gate_universe_cache(wait_seconds=5.0)


def test_pending_page_future_failed_retry_and_coexisting_connectors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
) -> None:
    store_root = settled_universe_fixture["store_root"]
    clear_finmind_gate_universe_cache()
    rt, client = _setup_runtime(tmp_path, monkeypatch, store_root)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    # 1. Future available_at page is NOT reused as runnable pending work.
    future_avail = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    f_future_time = rt.store.enqueue_frontier(
        connector_id=MONTHLY,
        trace_id="future-time",
        trigger_type="active_universe_scheduled",
        max_attempts=2,
        available_at=future_avail,
        job_parameters={"connector_id": MONTHLY, "dataset": "tw_monthly_revenue", "symbols": ["2330.TW"], "run_date": RUN_DATE},
    )
    r_ft = client.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
        headers=headers,
    )
    assert r_ft.status_code == 200, r_ft.text
    assert r_ft.json()["enqueue_status"] == "enqueued"
    assert len(r_ft.json()["enqueued"]) == 1
    assert r_ft.json()["enqueued"][0]["frontier_id"] != f_future_time.frontier_id

    # Clean up via separate runtime for future run_date test.
    rt2, client2 = _setup_runtime(tmp_path / "future_rd", monkeypatch, store_root)
    headers2 = {"Authorization": f"Bearer {rt2.controller_token}"}
    f_future_rd = rt2.store.enqueue_frontier(
        connector_id=MONTHLY,
        trace_id="future-rd",
        trigger_type="active_universe_scheduled",
        max_attempts=2,
        available_at="2026-12-22T01:00:00Z",
        job_parameters={"connector_id": MONTHLY, "dataset": "tw_monthly_revenue", "symbols": ["2330.TW"], "run_date": "2099-01-01"},
    )
    r_frd = client2.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
        headers=headers2,
    )
    assert r_frd.status_code == 200, r_frd.text
    assert r_frd.json()["enqueue_status"] == "enqueued"
    assert r_frd.json()["enqueued"][0]["frontier_id"] != f_future_rd.frontier_id

    # 2. Failed page is NOT reused or dropped; failing active execution never advances cursor.
    rt3, client3 = _setup_runtime(tmp_path / "failed_page", monkeypatch, store_root)
    headers3 = {"Authorization": f"Bearer {rt3.controller_token}"}
    failed_item = rt3.store.enqueue_frontier(
        connector_id=MONTHLY,
        trace_id="old-failed",
        trigger_type="active_universe_scheduled",
        max_attempts=1,
        available_at="2026-12-22T01:00:00Z",
        job_parameters={"connector_id": MONTHLY, "dataset": "tw_monthly_revenue", "symbols": ["2330.TW"], "run_date": RUN_DATE},
    )
    rt3.store.claim_frontier(failed_item.frontier_id, now="2026-12-22T02:00:00Z")
    rt3.store.fail_frontier(failed_item.frontier_id, error="simulated prior failure", backoff_seconds=1)
    assert rt3.store.get_frontier(failed_item.frontier_id).status == "failed"
    r_after_fail = client3.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
        headers=headers3,
    )
    assert r_after_fail.status_code == 200, r_after_fail.text
    assert r_after_fail.json()["enqueue_status"] == "enqueued"
    # Failed item stays intact in the store.
    assert rt3.store.get_frontier(failed_item.frontier_id).status == "failed"
    with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch(always_fail=True)):
        s_fail = rt3.run_scheduled_connectors(
            RunScheduledRequest(max_concurrency=1, force_connector_ids=[MONTHLY], exclusive_connector_ids=[MONTHLY])
        )
    assert s_fail["summary"]["total_failed"] == 1
    assert rt3.store.get_watermark(MONTHLY) is None

    # 3. Retry page blocks stacking a duplicate; coexisting QUARTERLY is still enqueued in same request.
    rt4, client4 = _setup_runtime(tmp_path / "retry_and_coexist", monkeypatch, store_root)
    headers4 = {"Authorization": f"Bearer {rt4.controller_token}"}
    retry_item = rt4.store.enqueue_frontier(
        connector_id=MONTHLY,
        trace_id="old-retry",
        trigger_type="active_universe_scheduled",
        max_attempts=3,
        available_at="2026-12-22T01:00:00Z",
        job_parameters={"connector_id": MONTHLY, "dataset": "tw_monthly_revenue", "symbols": ["2330.TW"], "run_date": RUN_DATE},
    )
    rt4.store.claim_frontier(retry_item.frontier_id, now="2026-12-22T02:00:00Z")
    rt4.store.fail_frontier(retry_item.frontier_id, error="transient error", backoff_seconds=1)
    assert rt4.store.get_frontier(retry_item.frontier_id).status == "retry"
    r_mix = client4.post(
        "/api/source-ingest/active-universe/schedule",
        json={
            "members": [
                {"symbol": sym, "tier": "core_universe", "market": "TW", "reason": "paper_active"}
                for sym in ACTIVE_INPUT
            ],
            "rules": [
                next(r for r in DEFAULT_SOURCE_UPDATE_RULES if r.connector_id == MONTHLY).to_dict(),
                next(r for r in DEFAULT_SOURCE_UPDATE_RULES if r.connector_id == QUARTERLY).to_dict(),
            ],
            "run_date": RUN_DATE,
            "enqueue": True,
        },
        headers=headers4,
    )
    assert r_mix.status_code == 200, r_mix.text
    mix_body = r_mix.json()
    assert mix_body["enqueue_status"] == "enqueued"
    assert [f["frontier_id"] for f in mix_body["pending_frontier"]] == [retry_item.frontier_id]
    assert [e["connector_id"] for e in mix_body["enqueued"]] == [QUARTERLY]
    clear_finmind_gate_universe_cache(wait_seconds=5.0)


def test_real_get_frontier_route_status_filter_matches_preflight_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
) -> None:
    """Verify real GET /api/source-ingest/frontier?status=... matches preflight's active-status filter."""
    store_root = settled_universe_fixture["store_root"]
    rt, client = _setup_runtime(tmp_path / "real_frontier_route", monkeypatch, store_root)
    other_cid = "tw-official-twse-margin-balances"

    queued_item = rt.store.enqueue_frontier(
        connector_id=MONTHLY,
        trace_id="q1",
        trigger_type="active_universe_scheduled",
        available_at="2026-12-23T01:00:00Z",
        job_parameters={"connector_id": MONTHLY, "dataset": "tw_monthly_revenue", "run_date": "2026-12-23", "symbols": ["2330.TW"]},
    )
    retry_item = rt.store.enqueue_frontier(
        connector_id=QUARTERLY,
        trace_id="r1",
        trigger_type="active_universe_scheduled",
        max_attempts=3,
        available_at="2026-12-23T01:00:00Z",
        job_parameters={"connector_id": QUARTERLY, "dataset": "tw_financial_statement", "run_date": "2026-12-23", "symbols": ["2330.TW"]},
    )
    rt.store.claim_frontier(retry_item.frontier_id, now="2026-12-23T02:00:00Z")
    rt.store.fail_frontier(retry_item.frontier_id, error="transient", backoff_seconds=300)

    running_item = rt.store.enqueue_frontier(
        connector_id=other_cid,
        trace_id="run1",
        trigger_type="active_universe_scheduled",
        available_at="2026-12-23T01:00:00Z",
        job_parameters={"connector_id": other_cid, "dataset": "tw_margin_short_balance", "run_date": "2026-12-23"},
    )
    rt.store.claim_frontier(running_item.frontier_id, now="2026-12-23T02:00:00Z")

    done_item = rt.store.enqueue_frontier(
        connector_id=MONTHLY,
        trace_id="d1",
        trigger_type="active_universe_scheduled",
        available_at="2026-12-22T01:00:00Z",
        job_parameters={"connector_id": MONTHLY, "dataset": "tw_monthly_revenue", "run_date": "2026-12-22", "symbols": ["2330.TW"]},
    )
    rt.store.claim_frontier(done_item.frontier_id, now="2026-12-22T02:00:00Z")
    rt.store.complete_frontier(done_item.frontier_id, ingest_run_id="done-run-1")

    failed_item = rt.store.enqueue_frontier(
        connector_id=MONTHLY,
        trace_id="f1",
        trigger_type="active_universe_scheduled",
        max_attempts=1,
        available_at="2026-12-21T01:00:00Z",
        job_parameters={"connector_id": MONTHLY, "dataset": "tw_monthly_revenue", "run_date": "2026-12-21", "symbols": ["2330.TW"]},
    )
    rt.store.claim_frontier(failed_item.frontier_id, now="2026-12-21T02:00:00Z")
    rt.store.fail_frontier(failed_item.frontier_id, error="hard failure", backoff_seconds=0)

    r_q = client.get("/api/source-ingest/frontier?status=queued")
    assert r_q.status_code == 200, r_q.text
    q_rows = r_q.json()["frontier"]
    assert [row["frontier_id"] for row in q_rows] == [queued_item.frontier_id]
    for required_key in ("frontier_id", "connector_id", "status", "available_at", "attempts", "last_error", "job_parameters"):
        assert required_key in q_rows[0]
    assert q_rows[0]["job_parameters"]["dataset"] == "tw_monthly_revenue"
    assert q_rows[0]["job_parameters"]["run_date"] == "2026-12-23"

    r_r = client.get("/api/source-ingest/frontier?status=retry")
    assert r_r.status_code == 200, r_r.text
    assert [row["frontier_id"] for row in r_r.json()["frontier"]] == [retry_item.frontier_id]

    r_run = client.get("/api/source-ingest/frontier?status=running")
    assert r_run.status_code == 200, r_run.text
    assert [row["frontier_id"] for row in r_run.json()["frontier"]] == [running_item.frontier_id]

    active_ids = {
        row["frontier_id"]
        for resp in (r_q, r_r, r_run)
        for row in resp.json()["frontier"]
    }
    assert done_item.frontier_id not in active_ids
    assert failed_item.frontier_id not in active_ids

    r_bad = client.get("/api/source-ingest/frontier?status=bogus")
    assert r_bad.status_code == 422
    clear_finmind_gate_universe_cache(wait_seconds=5.0)


# ---------------------------------------------------------------------------
# 8. FINMIND-GATE-TRANSIENT-STRIKES-20261231: transient errors do not count
#    as missing-data strikes
# ---------------------------------------------------------------------------


def _build_gate_control_setup(connector_id: str, dataset: str, active: tuple[str, ...]):
    rule = next(r for r in DEFAULT_SOURCE_UPDATE_RULES if r.connector_id == connector_id and r.dataset == dataset)
    adapter = FinMindTaiwanFundamentalsAdapter(connector_id=connector_id, max_records=500)
    connector = adapter.connector()
    fetch_raw = dict(adapter.fetch_config())
    fetch_cfg = {
        **{k: fetch_raw[k] for k in ("mode", "adapter", "adapter_config", "next_watermark") if k in fetch_raw},
        "request": {"dataset": dataset, "symbols": list(active)},
        "max_records": 500,
    }
    return rule, connector, fetch_cfg


def _run_gate_control_step(
    *,
    rule: Any,
    connector: Any,
    fetch_cfg: dict[str, Any],
    dataset: str,
    active: tuple[str, ...],
    resolved: dict[str, Any],
    watermark: str | None,
    day: str,
    trace_id: str,
    max_records: int = 500,
):
    plan = _plan_finmind_gate_rotation(
        rule=rule,
        active_symbols=active,
        resolved=resolved,
        watermark=watermark,
        run_date=day,
        max_records=max_records,
    )
    rotation = plan["rotation"]
    params = {
        "dataset": dataset,
        "symbols": list(plan["job_symbols"]),
        "run_date": day,
        "symbol_history_starts": dict(plan["symbol_history_starts"]),
        "gate_coverage_rotation": rotation,
    }
    records = _execute_isolated_finmind_gate_fetch(
        connector=connector,
        fetch=fetch_cfg,
        trace_id=trace_id,
        job_parameters=params,
        rotation=rotation,
    )
    next_wm = _advance_finmind_gate_cursor(watermark=watermark, records=records, rotation=rotation)
    return plan, records, next_wm


def _parsed_finmind_error(status: object, msg: str = "unavailable") -> FinMindFetchError:
    raw = json.dumps({"status": status, "msg": msg, "data": []}).encode()
    with pytest.raises(FinMindFetchError) as caught:
        FinMindLiveFetcher().parse_json_payload(raw, {"http_status": 200})
    return caught.value


@pytest.mark.parametrize("app_status", [None, 500, 503, "503", 599], ids=["transport", "500", "503", "str503", "599"])
@pytest.mark.parametrize(
    ("connector_id", "dataset"),
    [(MONTHLY, "tw_monthly_revenue"), (QUARTERLY, "tw_financial_statement")],
)
def test_transient_error_three_runs_does_not_defer_and_recovers_on_day4(
    app_status: int | str | None,
    monkeypatch: pytest.MonkeyPatch,
    connector_id: str,
    dataset: str,
) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "test-token")
    active = ("2330.TW", "2317.TWSE")
    non_active = ["2454.TWSE", "2000.TWSE"]
    resolved = {
        "status": "ok",
        "reason": None,
        "gate_filers": ["2330.TWSE", "2317.TWSE", *non_active],
        "active_filers": ["2330.TWSE", "2317.TWSE"],
        "target_symbols": [*active, *non_active],
    }
    rule, connector, fetch_cfg = _build_gate_control_setup(connector_id, dataset, active)
    transient_msgs = {
        "2026-12-28": "FinMind API error HTTP 503: Service Unavailable",
        "2026-12-29": "FinMind connection error: connection reset",
        "2026-12-30": "FinMind connection error: TimeoutError: timed out",
    }
    wm: str | None = None

    for day in ("2026-12-28", "2026-12-29", "2026-12-30"):
        calls: list[tuple[str, str | None, str | None, str | None]] = []
        base = _fake_finmind_fetch(calls=calls)

        error = FinMindTransientError(transient_msgs[day]) if app_status is None else _parsed_finmind_error(app_status)
        if app_status is not None:
            # Only rotation may skip these. Broker retries FinMindTransientError.
            assert type(error) is FinMindFetchError
            assert error.quota_meta == {"http_status": 200}

        def _fetch(self, ds_name, *, symbol=None, start_date=None, end_date=None):
            # On day two fail only the quarterly companion, after the main dataset succeeded.
            companion_only = day == "2026-12-29" and dataset == "tw_financial_statement"
            if symbol == "2454" and (not companion_only or ds_name == FINMIND_BALANCE_SHEET_DATASET):
                calls.append((ds_name, symbol, start_date, end_date))
                raise error
            return base(self, ds_name, symbol=symbol, start_date=start_date, end_date=end_date)

        prev_wm = wm
        with patch.object(FinMindLiveFetcher, "fetch_dataset", _fetch):
            plan, records, wm = _run_gate_control_step(
                rule=rule,
                connector=connector,
                fetch_cfg=fetch_cfg,
                dataset=dataset,
                active=active,
                resolved=resolved,
                watermark=wm,
                day=day,
                trace_id=f"transient-{connector_id}-{day}",
            )

        assert plan["mode"] == "backfill"
        assert "2454.TWSE" in plan["page_symbols"]
        calls_2454 = [c for c in calls if c[1] == "2454"]
        if day == "2026-12-29" and dataset == "tw_financial_statement":
            assert [c[0] for c in calls_2454] == [
                FINMIND_FINANCIAL_STATEMENTS_DATASET,
                FINMIND_BALANCE_SHEET_DATASET,
            ]
        else:
            assert len(calls_2454) == 1

        record_syms = {str(r.metadata.get("symbol")) for r in records}
        expected_syms = {"2330", "2317", "2000"} if day == "2026-12-28" else {"2330", "2317"}
        assert expected_syms.issubset(record_syms)
        assert "2454" not in record_syms

        cov = records[0].metadata["refresh_coverage"]
        assert cov["status"] == "partial"
        assert "2454" in cov["missing_symbols"]
        assert "2454" in cov["failed_symbols"]
        assert "2454" not in cov["covered_symbols"]
        ps_2454 = cov["per_symbol"]["2454"]
        assert ps_2454["covered"] is False
        assert ps_2454["row_count"] == 0
        assert ps_2454["missing"] is True
        assert ps_2454["skipped_reason"] == "transient_fetch_error"
        assert "failure_reason" not in ps_2454

        cur = parse_finmind_fundamental_cursor(wm)
        assert "2454.TWSE" not in cur["backfilled"]
        assert "2454.TWSE" not in cur["incomplete"]
        assert cur["incomplete"] == {}
        if day == "2026-12-28":
            assert {"2330.TWSE", "2317.TWSE", "2000.TWSE"}.issubset(set(cur["backfilled"]))
        else:
            assert wm == prev_wm

    # Day 4 (2026-12-31): source recovers; 2454 stays in backfill page and completes.
    with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch()):
        plan4, records4, wm4 = _run_gate_control_step(
            rule=rule,
            connector=connector,
            fetch_cfg=fetch_cfg,
            dataset=dataset,
            active=active,
            resolved=resolved,
            watermark=wm,
            day="2026-12-31",
            trace_id=f"transient-recover-{connector_id}-2026-12-31",
        )
    assert plan4["mode"] == "backfill"
    assert "2454.TWSE" in plan4["page_symbols"]
    assert plan4["symbol_history_starts"]["2454.TWSE"] == "2022-01"
    cov4 = records4[0].metadata["refresh_coverage"]
    assert cov4["status"] == "complete"
    assert "2454" in cov4["covered_symbols"]
    cur4 = parse_finmind_fundamental_cursor(wm4)
    assert "2454.TWSE" in cur4["backfilled"]
    assert cur4["incomplete"] == {}


@pytest.mark.parametrize(
    ("connector_id", "dataset"),
    [(MONTHLY, "tw_monthly_revenue"), (QUARTERLY, "tw_financial_statement")],
)
def test_transient_error_preserves_prior_strikes_via_real_live_fetcher_http5xx_and_disconnect(
    monkeypatch: pytest.MonkeyPatch,
    connector_id: str,
    dataset: str,
) -> None:
    import io
    import urllib.error
    from urllib.parse import parse_qsl, urlsplit

    monkeypatch.setenv("FINMIND_API_TOKEN", "test-token")
    active = ("2330.TW", "2317.TWSE")
    non_active = ["2454.TWSE", "2000.TWSE"]
    resolved = {
        "status": "ok",
        "reason": None,
        "gate_filers": ["2330.TWSE", "2317.TWSE", *non_active],
        "active_filers": ["2330.TWSE", "2317.TWSE"],
        "target_symbols": [*active, *non_active],
    }
    prior_strike = {
        "attempts": 2,
        "last_attempt_date": "2026-12-24",
        "deferred_until": None,
        "reason": "no_rows",
    }
    wm = serialize_finmind_fundamental_cursor(
        {
            "v": 1,
            "start": "2022-01",
            "backfilled": ["2000.TWSE", "2317.TWSE", "2330.TWSE"],
            "incomplete": {"2454.TWSE": dict(prior_strike)},
            "maint_after": None,
            "last_run_date": "2026-12-24",
        },
        target_universe=[*active, *non_active],
    )
    rule, connector, fetch_cfg = _build_gate_control_setup(connector_id, dataset, active)
    base_fake = _fake_finmind_fetch()

    class _FakeResp:
        def __init__(self, payload_bytes: bytes) -> None:
            self._data = payload_bytes
            self.headers: dict[str, str] = {}
            self.status = 200

        def read(self, _max_bytes: int = -1) -> bytes:
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

    def _make_urlopen(day_mode: str):
        def _fake_open(request, *, caller: str, timeout: float):
            params = dict(parse_qsl(urlsplit(request.full_url).query))
            sym = params.get("data_id")
            if sym == "2454":
                if day_mode == "app_503":
                    return _FakeResp(b'{"status":"503","msg":"unavailable"}')
                if day_mode == "http_503":
                    raise urllib.error.HTTPError(
                        request.full_url,
                        503,
                        "Service Unavailable",
                        {},
                        io.BytesIO(b'{"msg":"upstream 503"}'),
                    )
                if day_mode == "disconnect":
                    raise urllib.error.URLError("connection reset by peer")
                return _FakeResp(json.dumps({"status": 200, "msg": "success", "data": []}).encode("utf-8"))
            payload, _meta = base_fake(
                None,
                params["dataset"],
                symbol=sym,
                start_date=params.get("start_date"),
                end_date=params.get("end_date"),
            )
            return _FakeResp(json.dumps({"status": 200, "msg": "success", "data": payload["data"]}).encode("utf-8"))

        return _fake_open

    for day, mode in (("2026-12-25", "http_503"), ("2026-12-28", "disconnect"), ("2026-12-29", "app_503")):
        with patch("services.source_ingestion.connectors.finmind_taiwan.open_external_url", _make_urlopen(mode)):
            _plan, records, wm = _run_gate_control_step(
                rule=rule,
                connector=connector,
                fetch_cfg=fetch_cfg,
                dataset=dataset,
                active=active,
                resolved=resolved,
                watermark=wm,
                day=day,
                trace_id=f"live-fetcher-{mode}-{connector_id}-{day}",
            )
        cov = records[0].metadata["refresh_coverage"]
        assert cov["per_symbol"]["2454"]["skipped_reason"] == "transient_fetch_error"
        assert cov["per_symbol"]["2454"]["covered"] is False
        assert "2454" in cov["missing_symbols"]
        assert "2454" in cov["failed_symbols"]
        cur = parse_finmind_fundamental_cursor(wm)
        assert "2454.TWSE" not in cur["backfilled"]
        assert cur["incomplete"]["2454.TWSE"] == prior_strike

    # 3rd REAL missing-data strike (empty data) on 2026-12-30 defers until 2027-01-29.
    with patch("services.source_ingestion.connectors.finmind_taiwan.open_external_url", _make_urlopen("empty")):
        _plan3, records3, wm3 = _run_gate_control_step(
            rule=rule,
            connector=connector,
            fetch_cfg=fetch_cfg,
            dataset=dataset,
            active=active,
            resolved=resolved,
            watermark=wm,
            day="2026-12-30",
            trace_id=f"live-fetcher-empty-{connector_id}-2026-12-30",
        )
    assert records3[0].metadata["refresh_coverage"]["per_symbol"]["2454"]["failure_reason"] == "no_rows"
    cur3 = parse_finmind_fundamental_cursor(wm3)
    assert cur3["incomplete"]["2454.TWSE"] == {
        "attempts": 3,
        "last_attempt_date": "2026-12-30",
        "deferred_until": "2027-01-29",
        "reason": "no_rows",
    }
    plan4 = _plan_finmind_gate_rotation(
        rule=rule, active_symbols=active, resolved=resolved, watermark=wm3, run_date="2026-12-31"
    )
    assert "2454.TWSE" not in plan4["page_symbols"]


@pytest.mark.parametrize(
    ("connector_id", "dataset"),
    [(MONTHLY, "tw_monthly_revenue"), (QUARTERLY, "tw_financial_statement")],
)
def test_non_transient_errors_and_text_not_relaxed_keep_strikes_and_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    connector_id: str,
    dataset: str,
) -> None:
    monkeypatch.setenv("FINMIND_API_TOKEN", "test-token")
    active = ("2330.TW", "2317.TWSE")
    non_active = ["2454.TWSE", "2000.TWSE"]
    resolved = {
        "status": "ok",
        "reason": None,
        "gate_filers": ["2330.TWSE", "2317.TWSE", *non_active],
        "active_filers": ["2330.TWSE", "2317.TWSE"],
        "target_symbols": [*active, *non_active],
    }
    rule, connector, fetch_cfg = _build_gate_control_setup(connector_id, dataset, active)
    seed_wm = serialize_finmind_fundamental_cursor(
        {
            "v": 1,
            "start": "2022-01",
            "backfilled": ["2330.TWSE", "2317.TWSE"],
            "incomplete": {},
            "maint_after": None,
            "last_run_date": "2026-12-27",
        },
        target_universe=[*active, *non_active],
    )

    # 1. Permanent HTTP 400 (FinMindFetchError) defers after 3 strikes.
    wm_400: str | None = seed_wm
    for day in ("2026-12-28", "2026-12-29", "2026-12-30"):
        with patch.object(
            FinMindLiveFetcher,
            "fetch_dataset",
            _fake_finmind_fetch_with_errors(error_for={"2454": FinMindFetchError("FinMind API error HTTP 400: bad")}),
        ):
            _p, _r, wm_400 = _run_gate_control_step(
                rule=rule, connector=connector, fetch_cfg=fetch_cfg, dataset=dataset,
                active=active, resolved=resolved, watermark=wm_400, day=day, trace_id=f"http400-{day}",
            )
    cur_400 = parse_finmind_fundamental_cursor(wm_400)
    assert cur_400["incomplete"]["2454.TWSE"] == {
        "attempts": 3,
        "last_attempt_date": "2026-12-30",
        "deferred_until": "2027-01-29",
        "reason": "fetch_error",
    }
    assert "2454.TWSE" not in _plan_finmind_gate_rotation(
        rule=rule, active_symbols=active, resolved=resolved, watermark=wm_400, run_date="2026-12-31"
    )["page_symbols"]

    # 2. Plain FinMindFetchError with "HTTP 503 service unavailable timeout" text MUST still count as fetch_error.
    errors = [FinMindFetchError("HTTP 503 service unavailable timeout")]
    for status in (400, 499, 600, True, 503.0, 503.9, " 503", "+503", "0503", "5_03", "５０３", "unknown", [503], {}):
        errors.append(_parsed_finmind_error(status, "HTTP 503 service unavailable timeout"))
    for error in errors:
        fetch = _fake_finmind_fetch_with_errors(error_for={"2454": error})
        with patch.object(FinMindLiveFetcher, "fetch_dataset", fetch):
            _p, r_text, wm_text = _run_gate_control_step(
                rule=rule, connector=connector, fetch_cfg=fetch_cfg, dataset=dataset,
                active=active, resolved=resolved, watermark=seed_wm, day="2026-12-28", trace_id="text-not-relaxed",
            )
        assert r_text[0].metadata["refresh_coverage"]["per_symbol"]["2454"]["failure_reason"] == "fetch_error"
        assert parse_finmind_fundamental_cursor(wm_text)["incomplete"]["2454.TWSE"]["attempts"] == 1

    # 3. Empty rows (no_rows) still counts as a real strike.
    with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch(empty_for={"2454"})):
        _p, r_empty, wm_empty = _run_gate_control_step(
            rule=rule, connector=connector, fetch_cfg=fetch_cfg, dataset=dataset,
            active=active, resolved=resolved, watermark=seed_wm, day="2026-12-28", trace_id="empty-strike",
        )
    assert r_empty[0].metadata["refresh_coverage"]["per_symbol"]["2454"]["failure_reason"] == "no_rows"
    assert parse_finmind_fundamental_cursor(wm_empty)["incomplete"]["2454.TWSE"]["reason"] == "no_rows"

    # 4. Missing companion balance sheet on quarterly still counts as a real strike.
    if dataset == "tw_financial_statement":
        with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch(missing_balance_for={"2454"})):
            _p, _r_miss, wm_miss = _run_gate_control_step(
                rule=rule, connector=connector, fetch_cfg=fetch_cfg, dataset=dataset,
                active=active, resolved=resolved, watermark=seed_wm, day="2026-12-28", trace_id="missing-bs",
            )
        assert parse_finmind_fundamental_cursor(wm_miss)["incomplete"]["2454.TWSE"]["reason"] == (
            f"missing_datasets:{FINMIND_BALANCE_SHEET_DATASET}"
        )

    # 5. Quota error halts peer 2000 without adding incomplete strikes.
    calls_q: list[tuple[str, str | None]] = []
    with patch.object(
        FinMindLiveFetcher,
        "fetch_dataset",
        _fake_finmind_fetch_with_errors(error_for={"2454": _parsed_finmind_error(429)}, calls=calls_q),
    ):
        _p, r_q, wm_q = _run_gate_control_step(
            rule=rule, connector=connector, fetch_cfg=fetch_cfg, dataset=dataset,
            active=active, resolved=resolved, watermark=seed_wm, day="2026-12-28", trace_id="quota-halt",
        )
    assert "2000" not in {sym for _ds, sym in calls_q}
    assert r_q[0].metadata["refresh_coverage"]["per_symbol"]["2454"]["skipped_reason"] == "quota_exhausted"
    assert r_q[0].metadata["refresh_coverage"]["per_symbol"]["2000"]["skipped_reason"] == "quota_exhausted"
    assert parse_finmind_fundamental_cursor(wm_q)["incomplete"] == {}

    # 6. Credential error on non-active symbol propagates unchanged.
    with patch.object(
        FinMindLiveFetcher,
        "fetch_dataset",
        _fake_finmind_fetch_with_errors(error_for={"2454": _parsed_finmind_error(503, "Your level is insufficient")}),
    ):
        with pytest.raises(FinMindCredentialError):
            _run_gate_control_step(
                rule=rule, connector=connector, fetch_cfg=fetch_cfg, dataset=dataset,
                active=active, resolved=resolved, watermark=seed_wm, day="2026-12-28", trace_id="cred-fail",
            )

    # 7. Both active failures propagate with the original cause.
    for error in (FinMindTransientError("HTTP 503"), _parsed_finmind_error(503)):
        fetch = _fake_finmind_fetch_with_errors(error_for={"2330": error})
        with patch.object(FinMindLiveFetcher, "fetch_dataset", fetch):
            with pytest.raises(SourceEvidenceError) as active_exc:
                _run_gate_control_step(
                    rule=rule, connector=connector, fetch_cfg=fetch_cfg, dataset=dataset,
                    active=active, resolved=resolved, watermark=seed_wm, day="2026-12-28", trace_id="active-503",
                )
        assert active_exc.value.__cause__ is error

    # 8. max_records budget cap on non-active symbol skips without adding incomplete strike.
    tight_cap = (76 if dataset == "tw_monthly_revenue" else 18) + 1
    tight_fetch_cfg = {**fetch_cfg, "max_records": tight_cap}
    plan_tight = _plan_finmind_gate_rotation(
        rule=rule, active_symbols=active, resolved=resolved, watermark=seed_wm, run_date="2026-12-28", max_records=500
    )
    with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch()):
        r_cap = _execute_isolated_finmind_gate_fetch(
            connector=connector,
            fetch=tight_fetch_cfg,
            trace_id="cap-skip",
            job_parameters={
                "dataset": dataset,
                "symbols": list(plan_tight["job_symbols"]),
                "run_date": "2026-12-28",
                "symbol_history_starts": dict(plan_tight["symbol_history_starts"]),
                "gate_coverage_rotation": plan_tight["rotation"],
            },
            rotation=plan_tight["rotation"],
        )
    wm_cap = _advance_finmind_gate_cursor(watermark=seed_wm, records=r_cap, rotation=plan_tight["rotation"])
    assert r_cap[0].metadata["refresh_coverage"]["per_symbol"]["2454"]["skipped_reason"] == "over_max_records_budget"
    assert parse_finmind_fundamental_cursor(wm_cap)["incomplete"] == {}


@pytest.mark.parametrize("app_status", [None, 503])
def test_transient_error_runtime_write_before_cursor_and_peer_storage(
    app_status: int | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_universe_fixture: dict[str, Any],
) -> None:
    isolated_root = tmp_path / "isolated_transient" / "market_data_store"
    isolated_root.mkdir(parents=True)
    (isolated_root / "daily_bars").symlink_to(settled_universe_fixture["store_root"] / "daily_bars")
    shutil.copy2(
        settled_universe_fixture["base"] / HOSTED_STATE_FILENAME,
        isolated_root.parent / HOSTED_STATE_FILENAME,
    )
    rt, client = _setup_runtime(tmp_path, monkeypatch, isolated_root)
    headers = {"Authorization": f"Bearer {rt.controller_token}"}

    error = FinMindTransientError("HTTP 503") if app_status is None else _parsed_finmind_error(app_status)

    # Write failure MUST leave watermark as None (write-before-cursor preserved).
    rt_wfail, client_wfail = _setup_runtime(tmp_path / "write_fail", monkeypatch, isolated_root)
    headers_wfail = {"Authorization": f"Bearer {rt_wfail.controller_token}"}
    r_wf = client_wfail.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
        headers=headers_wfail,
    )
    assert r_wf.status_code == 200, r_wf.text
    assert "2454.TWSE" in r_wf.json()["jobs"][0]["gate_coverage"]["page_symbols"]
    with (
        patch.object(
            FinMindLiveFetcher,
            "fetch_dataset",
            _fake_finmind_fetch_with_errors(error_for={"2454": error}),
        ),
        patch.object(MarketDataStorageWriter, "write_run", side_effect=OSError("disk full")),
    ):
        sched_wfail = rt_wfail.run_scheduled_connectors(
            RunScheduledRequest(max_concurrency=1, force_connector_ids=[MONTHLY], exclusive_connector_ids=[MONTHLY])
        )
    assert sched_wfail["summary"]["total_failed"] == 1
    assert rt_wfail.store.get_watermark(MONTHLY) is None

    # Normal run with 2454 experiencing transient error -> healthy peers land, 2454 gets 0 strikes.
    r2 = client.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, RUN_DATE),
        headers=headers,
    )
    assert r2.status_code == 200, r2.text
    assert "2454.TWSE" in r2.json()["jobs"][0]["gate_coverage"]["page_symbols"]
    with patch.object(
        FinMindLiveFetcher,
        "fetch_dataset",
        _fake_finmind_fetch_with_errors(error_for={"2454": error}),
    ):
        sched_ok = rt.run_scheduled_connectors(
            RunScheduledRequest(max_concurrency=1, force_connector_ids=[MONTHLY], exclusive_connector_ids=[MONTHLY])
        )
    assert sched_ok["summary"]["total_ran"] == 1
    assert sched_ok["summary"]["total_failed"] == 0

    norm_dir = isolated_root / "normalized" / "tw_monthly_revenue"
    stored_symbols = {
        row["metadata"]["symbol"]
        for p in sorted(norm_dir.glob("date=*/*.jsonl*"))
        for row in _iter_normalized_rows(p)
    }
    assert {"2330", "2317", "2000"}.issubset(stored_symbols)
    assert "2454" not in stored_symbols

    cur1 = parse_finmind_fundamental_cursor(rt.store.get_watermark(MONTHLY).value)
    assert {"2330.TWSE", "2317.TWSE", "2000.TWSE"}.issubset(set(cur1["backfilled"]))
    assert "2454.TWSE" not in cur1["backfilled"]
    assert "2454.TWSE" not in cur1["incomplete"]

    # Next run with upstream healthy backfills 2454 and persists it to normalized storage.
    r3 = client.post(
        "/api/source-ingest/active-universe/schedule",
        json=_deploy_schedule_payload(MONTHLY, "tw_monthly_revenue", ACTIVE_INPUT, "2026-12-23"),
        headers=headers,
    )
    assert r3.status_code == 200, r3.text
    assert "2454.TWSE" in r3.json()["jobs"][0]["gate_coverage"]["page_symbols"]
    with patch.object(FinMindLiveFetcher, "fetch_dataset", _fake_finmind_fetch()):
        sched_rec = rt.run_scheduled_connectors(
            RunScheduledRequest(max_concurrency=1, force_connector_ids=[MONTHLY], exclusive_connector_ids=[MONTHLY])
        )
    assert sched_rec["summary"]["total_failed"] == 0

    stored_symbols_after = {
        row["metadata"]["symbol"]
        for p in sorted(norm_dir.glob("date=*/*.jsonl*"))
        for row in _iter_normalized_rows(p)
    }
    assert "2454" in stored_symbols_after
    cur2 = parse_finmind_fundamental_cursor(rt.store.get_watermark(MONTHLY).value)
    assert "2454.TWSE" in cur2["backfilled"]
    assert cur2["incomplete"] == {}
