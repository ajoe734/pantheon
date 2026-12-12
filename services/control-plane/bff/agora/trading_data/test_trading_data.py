"""Tests for Agora trading data widget query adapters, registry, and security rules."""
from __future__ import annotations

from datetime import datetime, timezone
import pytest

from .adapters import (
    AccountPositionsWidgetAdapter,
    RiskMetricsWidgetAdapter,
    StrategyPerformanceWidgetAdapter,
    WidgetAdapterRegistry,
)
from .models import WidgetDataQueryRequest, WidgetDataStatus, WidgetUnavailableReason
from .service import TradingDataService


class MockDataProvider:
    """Mock authoritative data provider for testing adapter contracts."""

    def __init__(
        self,
        strategy_records=None,
        positions=None,
        risk_data=None,
        is_stale=False,
        as_of="2026-08-13T12:00:00Z",
    ) -> None:
        self._strategy_records = strategy_records or [
            {"id": "rec-1", "timestamp": "2026-08-13T11:00:00Z", "return": 0.05},
            {"id": "rec-2", "timestamp": "2026-08-13T13:00:00Z", "return": 0.08},
        ]
        self._positions = positions or [
            {"symbol": "AAPL", "qty": 100, "as_of": "2026-08-13T11:30:00Z"}
        ]
        self._risk_data = risk_data if risk_data is not None else {
            "max_drawdown": 0.04,
            "risk_score": 0.12,
            "risk_passed": True,
        }
        self._is_stale = is_stale
        self._as_of = as_of

    def get_strategy_performance(self, tenant_id: str, user_id: str, strategy_id: str = None):
        return self._strategy_records, self._as_of, self._is_stale

    def get_account_positions(self, tenant_id: str, user_id: str):
        return self._positions, self._as_of, self._is_stale

    def get_risk_metrics(self, tenant_id: str, user_id: str):
        return self._risk_data, self._as_of, self._is_stale


def test_widget_query_contract_and_allowlist():
    provider = MockDataProvider()
    registry = WidgetAdapterRegistry()
    registry.register(StrategyPerformanceWidgetAdapter(provider))
    service = TradingDataService(registry=registry, is_live_profile=False)

    req = WidgetDataQueryRequest(
        tenant_id="tenant-1",
        user_id="user-1",
        widget_type="strategy_performance",
        cutoff="2026-08-13T14:00:00Z",
    )

    res = service.query_widget_data(req, scope_tenant_id="tenant-1", scope_user_id="user-1")
    assert res.widget_type == "strategy_performance"
    assert res.status == WidgetDataStatus.OK.value
    assert res.source == "agora.trading_data.strategy_performance"
    assert res.as_of == "2026-08-13T12:00:00Z"
    assert res.cutoff == "2026-08-13T14:00:00Z"
    assert len(res.lineage) == 1
    assert res.unavailable_reason is None
    assert "records" in res.data


def test_unwired_widget_type_fails_closed():
    registry = WidgetAdapterRegistry()
    service = TradingDataService(registry=registry, is_live_profile=False)

    req = WidgetDataQueryRequest(
        tenant_id="tenant-1",
        user_id="user-1",
        widget_type="unwired_custom_widget",
    )

    res = service.query_widget_data(req, scope_tenant_id="tenant-1", scope_user_id="user-1")
    assert res.status == WidgetDataStatus.UNAVAILABLE.value
    assert res.source == "unwired"
    assert res.unavailable_reason == WidgetUnavailableReason.UNWIRED_WIDGET_TYPE.value
    assert res.data == {}


def test_two_tenant_isolation_negative():
    provider = MockDataProvider()
    registry = WidgetAdapterRegistry()
    registry.register(StrategyPerformanceWidgetAdapter(provider))
    service = TradingDataService(registry=registry, is_live_profile=False)

    req = WidgetDataQueryRequest(
        tenant_id="tenant-A",
        user_id="user-A",
        widget_type="strategy_performance",
    )

    # Attempting to query with scope of tenant-B / user-B
    res = service.query_widget_data(req, scope_tenant_id="tenant-B", scope_user_id="user-B")
    assert res.status == WidgetDataStatus.UNAVAILABLE.value
    assert res.unavailable_reason == WidgetUnavailableReason.TENANT_MISMATCH.value
    assert res.data == {}


def test_point_in_time_cutoff():
    provider = MockDataProvider(
        strategy_records=[
            {"id": "rec-1", "timestamp": "2026-08-13T10:00:00Z", "return": 0.02},
            {"id": "rec-2", "timestamp": "2026-08-13T15:00:00Z", "return": 0.09},
        ]
    )
    adapter = StrategyPerformanceWidgetAdapter(provider)
    registry = WidgetAdapterRegistry()
    registry.register(adapter)
    service = TradingDataService(registry=registry, is_live_profile=False)

    req = WidgetDataQueryRequest(
        tenant_id="tenant-1",
        user_id="user-1",
        widget_type="strategy_performance",
        cutoff="2026-08-13T12:00:00Z",
    )

    res = service.query_widget_data(req, scope_tenant_id="tenant-1", scope_user_id="user-1")
    assert res.status == WidgetDataStatus.OK.value
    # Second record at 15:00:00Z must be filtered out by 12:00:00Z cutoff
    records = res.data["records"]
    assert len(records) == 1
    assert records[0]["id"] == "rec-1"


def test_stale_and_unavailable_source():
    # Strategy performance returns degraded when stale
    stale_provider = MockDataProvider(is_stale=True)
    registry = WidgetAdapterRegistry()
    registry.register(StrategyPerformanceWidgetAdapter(stale_provider))
    registry.register(RiskMetricsWidgetAdapter(stale_provider))
    service = TradingDataService(registry=registry, is_live_profile=False)

    req_strat = WidgetDataQueryRequest(
        tenant_id="t-1", user_id="u-1", widget_type="strategy_performance"
    )
    res_strat = service.query_widget_data(req_strat, scope_tenant_id="t-1", scope_user_id="u-1")
    assert res_strat.status == WidgetDataStatus.DEGRADED.value
    assert res_strat.unavailable_reason == WidgetUnavailableReason.STALE_DATA.value

    # Risk metrics fail closed (unavailable) when stale!
    req_risk = WidgetDataQueryRequest(
        tenant_id="t-1", user_id="u-1", widget_type="risk_metrics"
    )
    res_risk = service.query_widget_data(req_risk, scope_tenant_id="t-1", scope_user_id="u-1")
    assert res_risk.status == WidgetDataStatus.UNAVAILABLE.value
    assert res_risk.unavailable_reason == WidgetUnavailableReason.STALE_DATA.value


def test_live_profile_fixture_guard():
    registry = WidgetAdapterRegistry()
    registry.register(StrategyPerformanceWidgetAdapter(data_provider=None))
    registry.register(AccountPositionsWidgetAdapter(data_provider=None))
    registry.register(RiskMetricsWidgetAdapter(data_provider=None))

    # Live profile enabled
    service = TradingDataService(registry=registry, is_live_profile=True)

    for w_type in ["strategy_performance", "account_positions", "risk_metrics"]:
        req = WidgetDataQueryRequest(tenant_id="t-1", user_id="u-1", widget_type=w_type)
        res = service.query_widget_data(req, scope_tenant_id="t-1", scope_user_id="u-1")
        assert res.status == WidgetDataStatus.UNAVAILABLE.value
        assert res.unavailable_reason == WidgetUnavailableReason.LIVE_PROFILE_NO_FIXTURES.value
        assert res.data == {}

from fastapi import FastAPI, HTTPException

from .router import create_trading_data_router
from .test_p0_wiring import NOW, URL, _case, _factor_body


# ---- Data V2 HTTP cancellation reaches the Factor executor (AGORA-VIZ-R2-DATA-V2-HTTP-CANCEL) ----

import asyncio
import json as _json
import threading
import time


class _HeldData:
    """Wraps the governed Data double; ``get_inputs`` blocks until released."""

    def __new__(cls, inner, entered, release):
        class _H(type(inner)):
            def get_inputs(self, **kw):
                entered.set()
                release.wait(10)
                return inner.get_inputs(**kw)
        h = _H.__new__(_H)
        h.__dict__.update(inner.__dict__)
        return h


def _asgi_app(rules, data, executor=None):
    from .factor_series import FactorSeriesWidgetAdapter
    from .service import TradingDataService
    svc = TradingDataService(factor_rule_provider=rules, factor_dataset_provider=data,
                             is_live_profile=False)
    if executor is not None:
        svc.registry.get("factor_series").executor.shutdown()
        svc.registry.register(FactorSeriesWidgetAdapter(rules, data, executor=executor))
    app = FastAPI()
    app.include_router(create_trading_data_router(
        extract_identity=lambda a: {"user_id": "u1", "tenant_id": "t1", "roles": ["operator"]},
        require_read_role=lambda _i: None,
        bff_error=lambda st, _c, m, r, **_k: HTTPException(st, detail={"message": m, "reason": r}),
        utc_now=lambda: NOW, service=svc))
    return app, svc


async def _asgi_post(app, body, disconnect=None):
    """Drive the real ASGI app; ``disconnect`` (asyncio.Event) emits http.disconnect."""
    raw = _json.dumps(body).encode()
    sent, state = [], {"body": False}

    async def receive():
        if not state["body"]:
            state["body"] = True
            return {"type": "http.request", "body": raw, "more_body": False}
        if disconnect is None:
            await asyncio.Event().wait()
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(m):
        sent.append(m)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
             "path": URL, "raw_path": URL.encode(), "query_string": b"", "scheme": "http",
             "server": ("t", 80), "client": ("c", 1), "root_path": "",
             "headers": [(b"authorization", b"Bearer x"), (b"content-type", b"application/json")]}
    await app(scope, receive, send)
    status = next((m["status"] for m in sent if m["type"] == "http.response.start"), None)
    payload = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, (_json.loads(payload) if payload else None)


def _no_leaked_tasks():
    me = asyncio.current_task()
    return [t for t in asyncio.all_tasks() if t is not me and not t.done()]


@pytest.mark.parametrize("mode", ["task_cancel", "client_disconnect"])
def test_v2_http_cancel_with_held_provider_no_late_compute_or_cache(mode):
    from .test_factor_series import Data, Rules
    case = _case()
    entered, release = threading.Event(), threading.Event()
    app, svc = _asgi_app(Rules(case), _HeldData(Data(), entered, release))
    adapter = svc.registry.get("factor_series")
    body = _factor_body(case)

    async def run():
        disc = asyncio.Event()
        task = asyncio.ensure_future(_asgi_post(app, body, disconnect=disc))
        for _ in range(200):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert entered.is_set()
        if mode == "task_cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            disc.set()
            await asyncio.sleep(0.5)  # watcher (0.1s poll) cancels the token while held
            release.set()
            await asyncio.wait_for(task, 10)
        release.set()
        await asyncio.sleep(0.3)
        assert _no_leaked_tasks() == []
        # a next request after cancellation is served normally on the same executor
        st, d = await _asgi_post(app, body)
        return st, d

    try:
        # task_cancel path: release only after cancel to prove no late publication
        st, d = asyncio.run(run())
        assert st == 200 and d["data"]["status"] == "ok"
        ex = adapter.executor.stats()
        assert ex["in_flight_count"] == 0 and ex["queued_count"] == 0
        assert ex["cancelled_count"] + ex["completed_count"] >= 1
        # exactly the follow-up request published; the cancelled one never did
        assert len(adapter._cache) == 1
    finally:
        release.set()
        adapter.close()


def test_v2_http_cancel_kills_active_child_frees_permits_and_unversioned_unaffected():
    from .factor_executor import BoundedFactorExecutor, FactorExecutionProfile
    from .test_factor_series import Data, Rules, _heavy_case_and_data
    case, stamps, closes, start_z, end_z, cut_z = _heavy_case_and_data(n_bars=2500)
    prof = FactorExecutionProfile(
        max_workers=1, aggregate_tenant_max_in_flight=1, max_weighted_cost=20_000_000,
        aggregate_tenant_cost_per_minute=200_000_000, aggregate_user_cost_per_minute=200_000_000,
        execution_deadline_seconds=8.0, total_deadline_seconds=12.0)
    ex = BoundedFactorExecutor(profile=prof)
    app, svc = _asgi_app(Rules(case), Data(stamps=stamps, closes=closes), executor=ex)
    adapter = svc.registry.get("factor_series")
    body = _factor_body(case, cutoff=cut_z, window={"start": start_z, "end": end_z})

    async def run():
        task = asyncio.ensure_future(_asgi_post(app, body))
        for _ in range(300):
            if ex.stats()["in_flight_count"] >= 1:
                break
            await asyncio.sleep(0.005)
        assert ex.stats()["in_flight_count"] >= 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _no_leaked_tasks() == []
        s = ex.stats()
        for _ in range(100):
            if s["in_flight_count"] == 0:
                break
            await asyncio.sleep(0.05)
            s = ex.stats()
        assert s["in_flight_count"] == 0 and s["cancelled_count"] >= 1
        assert len(adapter._cache) == 0
        # permits freed: the very next request is admitted and completes
        st, d = await _asgi_post(app, body)
        assert st == 200 and d["data"]["status"] == "ok", d
        # ordinary legacy request: unaffected, still validated
        st, d = await _asgi_post(app, {"widget_type": "strategy_performance", "tenant_id": "t1",
                                       "user_id": "u1", "params": {"bogus": 1}})
        assert st == 200 and d["data"]["unavailable_reason"] == "INVALID_REQUEST"
        st, _ = await _asgi_post(app, {"widget_type": "strategy_performance", "tenant_id": "t1",
                                       "user_id": "u1", "data_source_id": "x"})
        assert st == 422

    try:
        asyncio.run(run())
        assert ex.stats()["live_worker_count"] <= 1
    finally:
        adapter.close()
