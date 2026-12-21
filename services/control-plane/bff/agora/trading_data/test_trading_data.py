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
import os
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


def _identity(_authorization):
    return {"user_id": "u1", "tenant_id": "t1", "roles": ["operator"]}


def _asgi_app(rules, data, executor=None, extract_identity=_identity):
    from .factor_series import FactorSeriesWidgetAdapter
    from .service import TradingDataService
    svc = TradingDataService(factor_rule_provider=rules, factor_dataset_provider=data,
                             is_live_profile=False)
    if executor is not None:
        svc.registry.get("factor_series").executor.shutdown()
        svc.registry.register(FactorSeriesWidgetAdapter(rules, data, executor=executor))
    app = FastAPI()
    app.include_router(create_trading_data_router(
        extract_identity=extract_identity,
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


async def _wait_for(predicate):
    for _ in range(600):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not reached")


def _spy(obj, name, calls):
    inner = getattr(obj, name)

    def spy(*a, **kw):
        calls.append(name)
        return inner(*a, **kw)

    setattr(obj, name, spy)


@pytest.mark.parametrize("mode", ["none", "task_cancel", "client_disconnect"])
def test_v2_http_cancel_with_held_provider_no_late_compute_or_cache(mode):
    """Release 5ms after the cancel signal, well inside the provider deadline. Assertions
    run before any retry; ``none`` is the control proving the spies see compute and publish."""
    from .test_factor_series import Data, Rules
    case = _case()
    entered, release = threading.Event(), threading.Event()
    release.set()
    app, svc = _asgi_app(Rules(case), _HeldData(Data(), entered, release))
    adapter = svc.registry.get("factor_series")
    calls = []
    _spy(adapter.executor, "execute", calls)
    _spy(adapter, "_cache_put", calls)
    body = _factor_body(case)

    async def run():
        # warm up the thread pools and child worker under a different cache key
        st, d = await _asgi_post(app, _factor_body(case, cutoff="2026-11-13T00:00:00+00:00"))
        assert st == 200 and d["data"]["status"] == "ok", d
        cached = len(adapter._cache)
        calls.clear()
        entered.clear()
        release.clear()
        disc = asyncio.Event()
        task = asyncio.ensure_future(_asgi_post(app, body, disconnect=disc))
        await _wait_for(entered.is_set)
        if mode == "task_cancel":
            task.cancel()
        elif mode == "client_disconnect":
            disc.set()
        await asyncio.sleep(0.005)
        release.set()
        if mode == "task_cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
        await _wait_for(lambda: adapter.executor._provider_in_flight == 0)
        assert _no_leaked_tasks() == []
        if mode == "none":
            assert calls == ["execute", "_cache_put"]
            return
        assert calls == [] and len(adapter._cache) == cached
        st, d = await _asgi_post(app, body)
        assert st == 200 and d["data"]["status"] == "ok", d
        assert calls == ["execute", "_cache_put"]

    try:
        asyncio.run(run())
    finally:
        release.set()
        adapter.close()


def test_v2_http_identity_verification_runs_off_the_event_loop_in_request_context():
    import contextvars

    from .test_factor_series import Data, Rules
    principal = contextvars.ContextVar("principal", default=None)
    verified, seen = threading.Event(), []

    def extract(authorization):
        assert verified.wait(5), "identity verification blocked the event loop"
        principal.set("u1")
        return _identity(authorization)

    class Recording(Data):
        def get_inputs(self, **kw):
            seen.append(principal.get())
            return super().get_inputs(**kw)

    case = _case()
    app, svc = _asgi_app(Rules(case), Recording(), extract_identity=extract)

    async def run():
        task = asyncio.ensure_future(_asgi_post(app, _factor_body(case)))
        await asyncio.sleep(0.02)  # only fires while the loop is free
        verified.set()
        return await task

    try:
        st, d = asyncio.run(run())
        assert st == 200 and d["data"]["status"] == "ok", d
        assert seen == ["u1"]
    finally:
        verified.set()
        svc.registry.get("factor_series").close()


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
        await _wait_for(lambda: set(ex._all_workers) - set(ex._idle_workers))
        (worker,) = set(ex._all_workers) - set(ex._idle_workers)
        assert ex.stats()["in_flight_count"] == 1 and worker.proc.poll() is None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _no_leaked_tasks() == []
        await _wait_for(lambda: ex.stats()["in_flight_count"] == 0)
        assert ex.stats()["cancelled_count"] == 1
        assert worker.proc.returncode is not None and worker.pid in ex._reaped_pids
        with pytest.raises(ChildProcessError):
            os.waitpid(worker.pid, os.WNOHANG)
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
        ex.shutdown()


@pytest.mark.parametrize("mode", ["task_cancel", "client_disconnect"])
@pytest.mark.parametrize("window", ["inspect_ast_and_cost", "try_acquire_queue"])
def test_v2_http_cancel_before_executor_registration_does_not_wedge(window, mode, monkeypatch):
    """Cancellation during validation or fairness acquisition must release all reservations."""
    from . import factor_executor
    from .test_factor_series import Data, Rules
    case = _case()
    app, svc = _asgi_app(Rules(case), Data())
    adapter = svc.registry.get("factor_series")
    ex = adapter.executor
    target = factor_executor if window == "inspect_ast_and_cost" else ex._fairness
    inner = getattr(target, window)
    entered, release = threading.Event(), threading.Event()

    def held(*a, **kw):
        out = inner(*a, **kw)
        entered.set()
        release.wait(10)
        return out

    monkeypatch.setattr(target, window, held)
    body = _factor_body(case)

    async def run():
        disc = asyncio.Event()
        task = asyncio.ensure_future(_asgi_post(app, body, disconnect=disc))
        await _wait_for(entered.is_set)
        if mode == "task_cancel":
            task.cancel()
        else:
            disc.set()
        await asyncio.sleep(0.05)
        release.set()
        done, _ = await asyncio.wait([task], timeout=5)
        if not done:
            ex._lock.release()  # unwedge the self-deadlocked worker so the test can fail
            await asyncio.wait([task], timeout=5)
            pytest.fail("request wedged holding the executor admission lock")
        assert task.cancelled() == (mode == "task_cancel")
        assert _no_leaked_tasks() == []
        stats = ex.stats()
        assert (stats["queued_count"], stats["queued_bytes"], stats["in_flight_count"]) == (0, 0, 0)
        fair = ex._fairness
        assert not (fair._tenant_queued or fair._user_queued or fair._tenant_queued_cost
                    or fair._user_queued_cost or fair._tenant_in_flight or fair._user_in_flight)
        assert len(adapter._cache) == 0
        monkeypatch.undo()
        st, d = await _asgi_post(app, body)
        assert st == 200 and d["data"]["status"] == "ok", d

    try:
        asyncio.run(run())
    finally:
        release.set()
        adapter.close()


@pytest.mark.parametrize("mode", ["none", "task_cancel", "client_disconnect"])
def test_v2_http_cancel_during_cache_publication_writes_nothing(mode, monkeypatch):
    """Cancel after ``_cache_put`` sized the response, while it is entering the cache lock."""
    from .factor_executor import CancellationToken
    from .models import WidgetDataQueryResponse
    from .test_factor_series import Data, Rules
    case = _case()
    app, svc = _asgi_app(Rules(case), Data())
    adapter = svc.registry.get("factor_series")
    body = _factor_body(case, cutoff="2026-11-13T00:00:00+00:00")
    tokens = []
    sized, waiting, resume = threading.Event(), threading.Event(), threading.Event()
    lock = adapter._lock

    class Gate:
        def __enter__(self):
            if sized.is_set():  # only the publication acquire follows sizing
                waiting.set()
                resume.wait(10)
            return lock.__enter__()

        def __exit__(self, *exc):
            return lock.__exit__(*exc)

    cache_put = adapter._cache_put

    def observe_publication(*args, **kwargs):
        tokens.append(kwargs["cancel_token"])
        return cache_put(*args, **kwargs)

    dump = WidgetDataQueryResponse.model_dump_json

    def signalling_dump(self, *a, **kw):
        sized.set()
        return dump(self, *a, **kw)

    monkeypatch.setattr(adapter, "_lock", Gate())
    monkeypatch.setattr(adapter, "_cache_put", observe_publication)
    monkeypatch.setattr(WidgetDataQueryResponse, "model_dump_json", signalling_dump)

    async def run():
        disc = asyncio.Event()
        try:
            task = asyncio.ensure_future(_asgi_post(app, body, disconnect=disc))
            await _wait_for(waiting.is_set)
            assert type(tokens[0]) is CancellationToken
            if mode == "task_cancel":
                task.cancel()
            elif mode == "client_disconnect":
                disc.set()
            if mode != "none":
                await _wait_for(lambda: tokens[0].cancelled)
            assert len(adapter._cache) == 0
        finally:
            resume.set()
        if mode == "task_cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
        assert _no_leaked_tasks() == []
        expected = 1 if mode == "none" else 0
        assert len(adapter._cache) == expected and (adapter._cache_bytes > 0) == bool(expected)
        hits = adapter._cache_hits
        st, d = await _asgi_post(app, body)
        assert st == 200 and d["data"]["status"] == "ok", d
        assert adapter._cache_hits == hits + expected and len(adapter._cache) == 1

    try:
        asyncio.run(run())
    finally:
        adapter.close()


@pytest.mark.parametrize("mode", ["repeated_cancel", "client_disconnect"])
def test_v2_http_waits_for_single_reap_before_releasing_capacity(mode, monkeypatch):
    from . import factor_executor
    from .test_factor_series import Data, Rules, _STALLED_WORKER, _assert_released

    ex = factor_executor.BoundedFactorExecutor(worker_command=_STALLED_WORKER)
    case = _case()
    app, svc = _asgi_app(Rules(case), Data(), executor=ex)
    reaping, release = threading.Event(), threading.Event()
    reap = factor_executor._terminate_and_reap

    def hold_reap(proc, grace):
        reaping.set()
        release.wait(5)
        reap(proc, grace)

    monkeypatch.setattr(factor_executor, "_terminate_and_reap", hold_reap)

    async def run():
        disconnect = asyncio.Event()
        task = asyncio.create_task(_asgi_post(app, _factor_body(case), disconnect))
        try:
            await _wait_for(lambda: ex.stats()["live_worker_count"] == 1)
            (pid,) = ex.stats()["live_worker_pids"]
            if mode == "repeated_cancel":
                task.cancel()
            else:
                disconnect.set()
            await _wait_for(reaping.is_set)
            if mode == "repeated_cancel":
                task.cancel()
            done, _ = await asyncio.wait([task], timeout=0.05)
            assert not done
            assert ex.stats()["in_flight_count"] == 1
        finally:
            release.set()
        if mode == "repeated_cancel":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=3)
        else:
            status, payload = await asyncio.wait_for(task, timeout=3)
            assert status == 200 and payload["data"]["unavailable_reason"] == "COMPUTE_BUSY"
        _assert_released(ex, pid)
        assert ex.stats()["cancelled_count"] == 1
        assert svc.registry.get("factor_series").cache_stats()["entries"] == 0
        assert _no_leaked_tasks() == []

    try:
        asyncio.run(run())
    finally:
        release.set()
        ex.shutdown()


def test_v2_http_drain_uses_factor_profile_when_request_thread_stalls():
    from .factor_executor import BoundedFactorExecutor, FactorExecutionProfile
    from .test_factor_series import Data, Rules

    entered, release = threading.Event(), threading.Event()

    def held_identity(authorization):
        entered.set()
        release.wait(5)
        return _identity(authorization)

    profile = FactorExecutionProfile(total_deadline_seconds=0.05, terminate_grace_seconds=0.01)
    ex = BoundedFactorExecutor(profile=profile)
    case = _case()
    app, svc = _asgi_app(Rules(case), Data(), executor=ex, extract_identity=held_identity)

    async def run():
        task = asyncio.create_task(_asgi_post(app, _factor_body(case)))
        try:
            await _wait_for(entered.is_set)
            task.cancel()
            done, _ = await asyncio.wait([task], timeout=2)
            assert task in done and task.cancelled()
            # The watcher has exited. Only the shielded threadpool work remains.
            (owner,) = _no_leaked_tasks()
        finally:
            release.set()
        await asyncio.wait_for(owner, timeout=3)
        assert _no_leaked_tasks() == []
        assert ex.stats()["restarted_worker_count"] == 0
        assert svc.registry.get("factor_series").cache_stats()["entries"] == 0

    try:
        asyncio.run(run())
    finally:
        release.set()
        ex.shutdown()
