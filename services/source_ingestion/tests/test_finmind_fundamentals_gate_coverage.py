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
from services.source_ingestion import daily_bars_store as dbs
from services.source_ingestion.active_universe import (
    DEFAULT_SOURCE_UPDATE_RULES,
    build_active_universe_job_fanout,
    build_active_universe_update_plan,
    canonical_tw_fundamental_symbol,
)
from services.source_ingestion.api_models import RunScheduledRequest
from services.source_ingestion.chip_publication_schedule import expected_finmind_fundamental_period_ends
from services.source_ingestion.configured import ConfiguredConnectorFetcher, JsonlConfiguredConnectorStore
from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES
from services.source_ingestion.connectors.base import SourceEvidenceError
from services.source_ingestion.connectors.finmind_taiwan import (
    FINMIND_BALANCE_SHEET_DATASET,
    FINMIND_FINANCIAL_STATEMENTS_DATASET,
    FINMIND_FUNDAMENTALS_VALUE_REVISION,
    FINMIND_MONTH_REVENUE_DATASET,
    FinMindLiveFetcher,
    FinMindTaiwanFundamentalsAdapter,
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
