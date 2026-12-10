"""Deterministic event-driven proofs for shared owner read deadline isolation.

Exact roster-loss path recorded in
docs/deployment/evidence/BFF-COCKPIT-DIRECTORY-TIMEOUT-NOT-EMPTY-ROSTER-20261203/evidence.json:
  1. ReadSurfacePorts.list_personas -> PersonaCapitalRuntimeDomainPort.list_personas
     -> PersonaFleetPort.list_personas
  2. PersonaFleetPort._get_raw_records -> _cached_port_records
     -> _cached_port_records_with_error: source exception retained as
     ("unavailable", [], exc) under pcr_personas request key
  3. _cached_port_records discards exception; PersonaFleetPort.list_personas
     discards source and returns []
  4. shared_persona_directory_list -> cached_owner_call: retains this [] as a
     successful persona_directory_list_shared result, shared by concurrent sections
  5. _pulse_operator_scope / _build_cockpit_today_section / get_operator_health_status
     admit no runtime from the empty/unavailable directory

Parallel runtime-bindings path under the same shared request cache:
  1. ReadSurfacePorts.list_runtime_bindings -> PersonaCapitalRuntimeDomainPort.list_runtime_bindings
     -> RuntimePort.list_runtime_bindings
  2. RuntimePort._get_raw_bindings -> _cached_port_records
     -> _cached_port_records_with_error: source exception retained as
     ("unavailable", [], exc) under pcr_runtime_bindings request key
  3. _cached_port_records discards exception; RuntimePort.list_runtime_bindings
     discards source and returns []
  4. _cockpit_shared_runtime_bindings -> cached_owner_call: retains this [] as a
     successful cockpit_req_runtime_bindings result, shared by concurrent sections

COCKPIT_EXPECT_SHARED_DEADLINE_BUG=1 runs the pre-change baseline reproduction
against unmodified dev; the default asserts the fixed post-change contract.
No test here uses a wall-clock sleep or wall-clock assertion.
"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
import os
import threading
from types import SimpleNamespace
from typing import Any, Dict, List
import weakref

import pytest

from services.control_plane.bff.core import owner_reads as reads
from services.control_plane.bff.governance import service as governance_service
from services.control_plane.bff.management_read_models import router as management_router
from services.control_plane.bff.management_read_models import service as management
from services.control_plane.bff.management_read_models.service import ManagementService
from services.control_plane.bff.personas import cycle_views
from services.control_plane.bff.ports.persona_capital_runtime import (
    CapitalPoolPort,
    DeploymentPlanPort,
    PersonaCapitalRuntimeDomainPort,
    PersonaFleetPort,
    RuntimePort,
)
from services.control_plane.bff.ports.read_surface_ports import ReadSurfacePorts
from services.control_plane.bff.tests.test_cockpit_hosted_scale_routes import (
    TRADERS,
    hosted_scale_dataset,
)

SNAP = "2026-12-03T14:02:08Z"
TENANT = "tenant-dev"
COCKPIT_DEADLINE_SECONDS = 3.0
INBOX_DEADLINE_SECONDS = 1.0
# The eight-request test freezes the logical clock at 0.0, so product waits
# derived from remaining_management_read_budget() (ReadSnapshots event.wait,
# cached_owner_call lock.acquire, _futures_wait, future.result) use the raw
# deadline values as real timeouts. Keep them above the test's 15s wait bounds
# while preserving the inbox < cockpit ordering.
EIGHT_REQUEST_INBOX_DEADLINE_SECONDS = 20.0
EIGHT_REQUEST_COCKPIT_DEADLINE_SECONDS = 60.0
EXPECTED_RUNTIME_IDS = {t["runtime_id"] for t in TRADERS}

# Exact path strings recorded in BFF-COCKPIT-DIRECTORY-TIMEOUT-NOT-EMPTY-ROSTER-20261203 evidence.
RECORDED_DIRECTORY_LOSS_PATH = (
    "ReadSurfacePorts.list_personas -> PersonaCapitalRuntimeDomainPort.list_personas -> PersonaFleetPort.list_personas",
    "PersonaFleetPort._get_raw_records -> _cached_port_records -> _cached_port_records_with_error: source exception retained as (unavailable, [], exc) under pcr_personas request key",
    "_cached_port_records discards exception; PersonaFleetPort.list_personas discards source and returns []",
    "shared_persona_directory_list -> cached_owner_call: retains this [] as a successful persona_directory_list_shared result, shared by concurrent sections",
)


def _stub_cycle_health(_store: Any, _tenant: str, persona_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    return {
        pid: {
            "status": "completed",
            "updated_at": SNAP,
            "failure_reason": None,
            "stage": "post_trade",
            "last_packet_id": f"pkt-{pid}",
        }
        for pid in persona_ids
    }


def _build_store_with_narrow_ports(
    dataset: Dict[str, Any],
    *,
    persona_owner: Any,
    runtime_owner: Any,
    use_narrow_facade: bool = False,
) -> Any:
    persona_port = PersonaFleetPort(records_provider=persona_owner)
    runtime_port = RuntimePort(runtime_bindings_provider=runtime_owner)
    fake_ooda = SimpleNamespace(ooda=object())
    if use_narrow_facade:
        return SimpleNamespace(
            list_personas=persona_port.list_personas,
            list_runtime_bindings=runtime_port.list_runtime_bindings,
            list_telemetry_summaries=lambda: list(dataset["telemetry_summaries"]),
            list_incidents=lambda: [],
            list_approval_queue_items=lambda: [],
            list_governance_review_queue_items=lambda: [],
            list_bindings=lambda: list(dataset["bindings"]),
            list_capital_pools=lambda: list(dataset["capital_pools"]),
            list_deployment_plans=lambda: list(dataset["deployment_plans"]),
            get_kill_switch_status=lambda: {"status": "armed", "active": False},
            ooda_management=fake_ooda,
        )
    pcr = PersonaCapitalRuntimeDomainPort(
        persona_port=persona_port,
        runtime_port=runtime_port,
        capital_port=CapitalPoolPort(
            pools_provider=lambda: list(dataset["capital_pools"]),
            bindings_provider=lambda: list(dataset["bindings"]),
        ),
        deployment_port=DeploymentPlanPort(
            plans_provider=lambda: list(dataset["deployment_plans"]),
        ),
    )
    return ReadSurfacePorts(persona_capital_runtime=pcr, ooda_management=fake_ooda)


@pytest.mark.parametrize(
    "scenario",
    [
        "persona_directory_read_surface_ports",
        "runtime_bindings_read_surface_ports",
        "runtime_bindings_narrow_facade",
    ],
)
def test_short_inbox_deadline_never_poisons_cockpit_trading_pulse_roster(
    monkeypatch, scenario: str
) -> None:
    """In one cockpit request, human_inbox runs under its shorter 1.0 s contributor
    deadline while trading_pulse runs under the cockpit's 3.0 s deadline.

    Uses a logical clock and threading.Event barriers (no wall-clock sleep/bound).
    """
    dataset = hosted_scale_dataset(retired=5)
    clock = [0.0]
    clock_lock = threading.Lock()

    def now_monotonic() -> float:
        with clock_lock:
            return clock[0]

    monkeypatch.setattr(reads, "time", SimpleNamespace(monotonic=now_monotonic))
    monkeypatch.setattr(management, "time", SimpleNamespace(monotonic=now_monotonic))
    monkeypatch.setattr(
        management, "human_inbox_surface_timeout_seconds", lambda: INBOX_DEADLINE_SECONDS
    )
    monkeypatch.setattr(cycle_views, "read_fleet_cycle_health", _stub_cycle_health)

    short_read_entered = threading.Event()
    short_read_release = threading.Event()
    calls: Dict[str, List[Dict[str, Any]]] = {"personas": [], "runtime_bindings": []}
    calls_lock = threading.Lock()

    fault_is_personas = scenario == "persona_directory_read_surface_ports"
    use_narrow_facade = scenario == "runtime_bindings_narrow_facade"

    def _make_owner(kind: str, records: List[Dict[str, Any]], should_timeout_under_short: bool):
        def _owner() -> List[Dict[str, Any]]:
            deadline = reads.management_read_deadline.get()
            remaining = reads.remaining_management_read_budget()
            with calls_lock:
                calls[kind].append({"deadline": deadline, "remaining": remaining})
            if should_timeout_under_short and deadline is not None and deadline <= INBOX_DEADLINE_SECONDS:
                short_read_entered.set()
                assert short_read_release.wait(15), "test must release short-deadline owner read"
                with clock_lock:
                    clock[0] = max(clock[0], INBOX_DEADLINE_SECONDS)
                raise TimeoutError(f"{kind} exceeded {INBOX_DEADLINE_SECONDS}s human_inbox deadline")
            return list(records)

        return _owner

    store = _build_store_with_narrow_ports(
        dataset,
        persona_owner=_make_owner("personas", dataset["personas"], fault_is_personas),
        runtime_owner=_make_owner(
            "runtime_bindings", dataset["runtime_bindings"], not fault_is_personas
        ),
        use_narrow_facade=use_narrow_facade,
    )
    svc = ManagementService(read_store=store)

    def _fake_readiness_items(snapshot_at: str, read_store: Any = None, **_kwargs: Any):
        target = read_store or store
        reads.shared_persona_directory_list(target, lambda: target.list_personas())
        management._cockpit_shared_runtime_bindings(target)
        return []

    monkeypatch.setattr(management, "_build_persona_readiness_items", _fake_readiness_items)

    tenant_tok = reads.selected_tenant.set(TENANT)
    deadline_tok = reads.management_read_deadline.set(COCKPIT_DEADLINE_SECONDS)
    try:
        with reads.request_read_scope():
            # Step 1: human_inbox runs first under its shorter 1.0 s deadline.
            with ThreadPoolExecutor(max_workers=1) as inbox_pool:
                inbox_fut = inbox_pool.submit(
                    copy_context().run,
                    svc.get_human_inbox,
                    contributors=("persona_readiness",),
                    compact=True,
                )
                try:
                    assert short_read_entered.wait(15), f"short-deadline read never started for {scenario}"
                finally:
                    short_read_release.set()
                inbox_fut.result(timeout=15)

            # Cockpit still has 2.0 s of its 3.0 s deadline left (logical clock == 1.0).
            assert reads.management_read_deadline.get() == COCKPIT_DEADLINE_SECONDS
            assert reads.remaining_management_read_budget() == pytest.approx(2.0)

            # Step 2: trading_pulse, today, and runtime_health run in the SAME
            # cockpit request under the 3.0 s cockpit deadline.
            pulse = svc.get_trading_pulse(snapshot_at=SNAP, include_outcomes=True)
            today = svc._build_cockpit_today_section(trading_pulse=pulse, snapshot_at=SNAP)
            health = svc.get_operator_health_status(snapshot_at=SNAP)
    finally:
        reads.management_read_deadline.reset(deadline_tok)
        reads.selected_tenant.reset(tenant_tok)

    scope = pulse["data"]["summary"]["operator_scope"]
    runtime_rows = pulse["data"]["runtime_rows"]
    runtime_group = next(g for g in health["groups"] if g["group_id"] == "runtime")
    fault_kind = "personas" if fault_is_personas else "runtime_bindings"

    if os.getenv("COCKPIT_EXPECT_SHARED_DEADLINE_BUG") == "1":
        assert runtime_rows == [], (scenario, scope, calls)
        assert len(calls[fault_kind]) == 1, (scenario, calls[fault_kind])
        assert calls[fault_kind][0]["deadline"] == INBOX_DEADLINE_SECONDS
        if use_narrow_facade:
            assert scope["status"] == "verified"
            assert scope["verified_runtime_count"] == 0
            assert today["meta"]["surfaces"]["today"]["status"] == "ok"
            assert today["summary"]["persona_count"] == 0
        else:
            assert scope["status"] == "unavailable"
        print(
            f"baseline_repro[{scenario}]: path={RECORDED_DIRECTORY_LOSS_PATH[0]} | "
            f"calls={calls[fault_kind]} | scope={scope} | today={today['meta']['surfaces']['today']} "
            f"persona_count={today['summary']['persona_count']}"
        )
        return

    assert len(calls[fault_kind]) == 2, (scenario, calls[fault_kind])
    assert calls[fault_kind][0]["deadline"] == INBOX_DEADLINE_SECONDS
    assert calls[fault_kind][1]["deadline"] == COCKPIT_DEADLINE_SECONDS
    assert scope["status"] == "verified", (scenario, scope)
    assert scope["persona_count"] == len(TRADERS), (scenario, scope)
    assert scope["verified_runtime_count"] == len(TRADERS), (scenario, scope)
    assert {row["runtime_id"] for row in runtime_rows} == EXPECTED_RUNTIME_IDS
    assert today["meta"]["surfaces"]["today"]["status"] == "ok"
    assert today["summary"]["persona_count"] == len(TRADERS)
    assert runtime_group["status"] in {"ok", "degraded"}
    assert runtime_group["details"]["total_runtimes"] == len(TRADERS)


@pytest.mark.parametrize("fault_kind", ["personas", "runtime_bindings"])
def test_cockpit_parallel_human_inbox_timeout_does_not_poison_same_request_trading_pulse(
    monkeypatch, fault_kind: str
) -> None:
    """Inside real parallel get_management_cockpit, force human_inbox (1.0 s) to
    enter and time out on the shared owner read before trading_pulse / runtime_health
    (3.0 s) read it; verify trading_pulse still admits the complete fake roster.
    """
    dataset = hosted_scale_dataset(retired=5)
    clock = [0.0]
    clock_lock = threading.Lock()

    def now_monotonic() -> float:
        with clock_lock:
            return clock[0]

    monkeypatch.setattr(reads, "time", SimpleNamespace(monotonic=now_monotonic))
    monkeypatch.setattr(management, "time", SimpleNamespace(monotonic=now_monotonic))
    monkeypatch.setattr(
        management, "human_inbox_surface_timeout_seconds", lambda: INBOX_DEADLINE_SECONDS
    )
    monkeypatch.setattr(cycle_views, "read_fleet_cycle_health", _stub_cycle_health)

    short_done = threading.Event()
    calls: Dict[str, List[float]] = {"personas": [], "runtime_bindings": []}
    calls_lock = threading.Lock()

    def _make_owner(kind: str, records: List[Dict[str, Any]]):
        def _owner() -> List[Dict[str, Any]]:
            deadline = reads.management_read_deadline.get()
            with calls_lock:
                calls[kind].append(deadline)
            if kind == fault_kind and deadline is not None and deadline <= INBOX_DEADLINE_SECONDS:
                try:
                    with clock_lock:
                        clock[0] = max(clock[0], INBOX_DEADLINE_SECONDS)
                    raise TimeoutError(f"{kind} timed out under 1.0s human_inbox deadline")
                finally:
                    short_done.set()
            return list(records)

        return _owner

    store = _build_store_with_narrow_ports(
        dataset,
        persona_owner=_make_owner("personas", dataset["personas"]),
        runtime_owner=_make_owner("runtime_bindings", dataset["runtime_bindings"]),
        use_narrow_facade=True,
    )
    svc = ManagementService(read_store=store)

    # Gate runtime_health and trading_pulse BEFORE they acquire the shared key
    # lock so human_inbox deterministically starts and times out the shared read
    # first under its 1.0 s deadline without lock-inversion in the test harness.
    orig_health = svc.get_operator_health_status
    orig_pulse = svc.get_trading_pulse

    def _gated_health(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        assert short_done.wait(15), "human_inbox must exercise short deadline first"
        return orig_health(*args, **kwargs)

    def _gated_pulse(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        assert short_done.wait(15), "human_inbox must exercise short deadline first"
        return orig_pulse(*args, **kwargs)

    monkeypatch.setattr(svc, "get_operator_health_status", _gated_health)
    monkeypatch.setattr(svc, "get_trading_pulse", _gated_pulse)

    def _readiness_under_short(snapshot_at: str, read_store: Any = None, **_kwargs: Any):
        target = read_store or store
        if fault_kind == "personas":
            reads.shared_persona_directory_list(target, lambda: target.list_personas())
        else:
            management._cockpit_shared_runtime_bindings(target)
        return []

    monkeypatch.setattr(management, "_build_persona_readiness_items", _readiness_under_short)
    monkeypatch.setattr(svc, "get_operator_alerts", lambda **kw: {"alerts": [], "summary": {}, "meta": {"surfaces": {"alerts": {"status": "ok"}}}})
    monkeypatch.setattr(svc, "get_management_anomalies", lambda **kw: {"items": [], "summary": {}, "meta": {"surfaces": {"management_anomalies": {"status": "ok"}}}})

    tenant_tok = reads.selected_tenant.set(TENANT)
    deadline_tok = reads.management_read_deadline.set(COCKPIT_DEADLINE_SECONDS)
    try:
        body = svc.get_management_cockpit(snapshot_at=SNAP)
    finally:
        reads.management_read_deadline.reset(deadline_tok)
        reads.selected_tenant.reset(tenant_tok)

    assert not body["data"]["incomplete_sections"]
    pulse = body["data"]["trading_pulse"]
    scope = pulse["summary"]["operator_scope"]
    assert scope["status"] == "verified", scope
    assert scope["persona_count"] == len(TRADERS)
    assert scope["verified_runtime_count"] == len(TRADERS)
    assert {row["runtime_id"] for row in pulse["runtime_rows"]} == EXPECTED_RUNTIME_IDS
    assert body["data"]["today"]["meta"]["surfaces"]["today"]["status"] == "ok"
    assert body["data"]["today"]["summary"]["persona_count"] == len(TRADERS)
    # One call under 1.0 s (timed out), one call under 3.0 s (reused across all cockpit sections).
    assert calls[fault_kind] == [INBOX_DEADLINE_SECONDS, COCKPIT_DEADLINE_SECONDS]


def test_shared_owner_read_deadline_isolation_and_single_flight(monkeypatch) -> None:
    """Direct unit proofs for AC 2 across cached_owner_call, narrow ports, and ReadSnapshots."""
    clock = [0.0]
    monkeypatch.setattr(reads, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    # 1. TimeoutError under shorter deadline is NOT reused by longer deadline;
    #    complete read under longer deadline IS single-flighted for later callers.
    attempts: List[Any] = []

    def flaky_owner() -> List[Dict[str, str]]:
        dl = reads.management_read_deadline.get()
        attempts.append(dl)
        if dl is not None and dl <= 1.0:
            raise TimeoutError("short deadline timeout")
        return [{"persona_id": "p1"}]

    with reads.request_read_scope():
        t_short = reads.management_read_deadline.set(1.0)
        try:
            with pytest.raises(TimeoutError):
                reads.cached_owner_call(("unit_key", "exc"), flaky_owner)
        finally:
            reads.management_read_deadline.reset(t_short)

        t_long = reads.management_read_deadline.set(3.0)
        try:
            assert reads.cached_owner_call(("unit_key", "exc"), flaky_owner) == [{"persona_id": "p1"}]
            # Second call with same 3.0 s deadline reuses cached complete read.
            assert reads.cached_owner_call(("unit_key", "exc"), flaky_owner) == [{"persona_id": "p1"}]
        finally:
            reads.management_read_deadline.reset(t_long)

        # Shorter caller arriving after complete read also reuses it.
        t_short2 = reads.management_read_deadline.set(1.0)
        try:
            assert reads.cached_owner_call(("unit_key", "exc"), flaky_owner) == [{"persona_id": "p1"}]
        finally:
            reads.management_read_deadline.reset(t_short2)
    assert attempts == [1.0, 3.0]

    # 2. Empty list returned under shorter deadline is NOT reused by longer deadline.
    empty_attempts: List[Any] = []

    def empty_when_short() -> List[Dict[str, str]]:
        dl = reads.management_read_deadline.get()
        empty_attempts.append(dl)
        return [] if (dl is not None and dl <= 1.0) else [{"id": "ok"}]

    with reads.request_read_scope():
        t_short = reads.management_read_deadline.set(1.0)
        try:
            assert reads.cached_owner_call(("unit_key", "empty"), empty_when_short) == []
        finally:
            reads.management_read_deadline.reset(t_short)
        t_long = reads.management_read_deadline.set(3.0)
        try:
            assert reads.cached_owner_call(("unit_key", "empty"), empty_when_short) == [{"id": "ok"}]
            assert reads.cached_owner_call(("unit_key", "empty"), empty_when_short) == [{"id": "ok"}]
        finally:
            reads.management_read_deadline.reset(t_long)
    assert empty_attempts == [1.0, 3.0]

    # 3. Narrow port unavailable read is NEVER cached as [] in shared wrappers.
    port_calls = 0

    def failing_persona_owner() -> List[Dict[str, Any]]:
        nonlocal port_calls
        port_calls += 1
        if reads.management_read_deadline.get() == 1.0:
            raise TimeoutError("directory timeout")
        return [{"persona_id": "p1", "tenant_id": TENANT}]

    persona_port = PersonaFleetPort(records_provider=failing_persona_owner)
    runtime_port = RuntimePort(
        runtime_bindings_provider=lambda: (_ for _ in ()).throw(TimeoutError("bindings timeout"))
    )
    fake_store = SimpleNamespace(
        list_personas=persona_port.list_personas,
        list_runtime_bindings=runtime_port.list_runtime_bindings,
    )
    tenant_tok = reads.selected_tenant.set(TENANT)
    try:
        with reads.request_read_scope():
            cache = reads.request_read_cache.get()
            t_short = reads.management_read_deadline.set(1.0)
            try:
                assert reads.shared_persona_directory_list(fake_store, fake_store.list_personas) == []
                assert ("persona_directory_list_shared", id(fake_store), TENANT) not in cache
                with pytest.raises(TimeoutError):
                    management._cockpit_shared_runtime_bindings(fake_store)
                assert ("cockpit_req_runtime_bindings", id(fake_store), TENANT) not in cache
            finally:
                reads.management_read_deadline.reset(t_short)

            t_long = reads.management_read_deadline.set(3.0)
            try:
                res = reads.shared_persona_directory_list(fake_store, fake_store.list_personas)
                assert res == [{"persona_id": "p1", "tenant_id": TENANT}]
                assert ("persona_directory_list_shared", id(fake_store), TENANT) in cache
                assert reads.shared_persona_directory_list(fake_store, fake_store.list_personas) == res
            finally:
                reads.management_read_deadline.reset(t_long)
    finally:
        reads.selected_tenant.reset(tenant_tok)
    assert port_calls == 2

    # 4. Complete read finished under shorter deadline IS single-flighted once per request.
    fast_calls = 0

    def fast_owner() -> List[Dict[str, str]]:
        nonlocal fast_calls
        fast_calls += 1
        return [{"persona_id": "fast-p1"}]

    with reads.request_read_scope():
        t_short = reads.management_read_deadline.set(1.0)
        try:
            assert reads.cached_owner_call(("unit_key", "fast"), fast_owner) == [{"persona_id": "fast-p1"}]
        finally:
            reads.management_read_deadline.reset(t_short)
        t_long = reads.management_read_deadline.set(3.0)
        try:
            assert reads.cached_owner_call(("unit_key", "fast"), fast_owner) == [{"persona_id": "fast-p1"}]
        finally:
            reads.management_read_deadline.reset(t_long)
    assert fast_calls == 1

    # 5. Concurrent ReadSnapshots in-flight leader (1.0 s) fails -> waiter (3.0 s)
    #    retries with its own budget and succeeds without inheriting the 1.0 s failure.
    pool_snapshots = reads.ReadSnapshots(clock=lambda: clock[0])
    leader_entered = threading.Event()
    leader_release = threading.Event()
    snap_calls: List[Any] = []

    def snap_compute() -> Any:
        dl = reads.management_read_deadline.get()
        snap_calls.append(dl)
        if dl == 1.0:
            leader_entered.set()
            assert leader_release.wait(15)
            return ("unavailable", [], TimeoutError("1.0s snapshot timeout"))
        return ("service", [{"persona_id": "p1"}], None)

    def run_snap(dl: float) -> Any:
        tok = reads.management_read_deadline.set(dl)
        try:
            return pool_snapshots.read(("caller", TENANT, ("pcr_personas", 1, TENANT)), snap_compute)
        finally:
            reads.management_read_deadline.reset(tok)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_short = pool.submit(run_snap, 1.0)
        assert leader_entered.wait(15)
        f_long = pool.submit(run_snap, 3.0)
        # Wait deterministically until f_long is waiting on the inflight entry
        # (only 1 leader call happened while leader is held).
        leader_release.set()
        res_short = f_short.result(timeout=15)
        res_long = f_long.result(timeout=15)
    assert res_short[0] == "unavailable"
    assert res_long == ("service", [{"persona_id": "p1"}], None)
    assert snap_calls == [1.0, 3.0]


@pytest.mark.parametrize(
    "mode",
    [
        "inbox_short_deadline_only",
        "persona_directory_timeout",
        "runtime_bindings_timeout_empty",
    ],
)
def test_eight_concurrent_cockpit_requests_roster_isolation_and_no_self_wait(
    monkeypatch, mode: str
) -> None:
    """AC 4: Eight concurrent cockpit requests against hosted-shaped slow fake owners.

    Proves:
      - In every request, trading_pulse operator_scope is verified with the full
        fake roster OR the affected sections declare unavailable/partial with a reason.
      - No section ever reports status ok with zero personas.
      - Timed-out persona directory AND timed-out runtime bindings returning empty []
        never cause trading_pulse to report operator_scope verified with zero runtimes.
      - No owner-read executor thread ever waits on a future of its own executor.
    """
    dataset = hosted_scale_dataset(retired=10)
    clock = [0.0]
    clock_lock = threading.Lock()

    def now_monotonic() -> float:
        with clock_lock:
            return clock[0]

    monkeypatch.setattr(reads, "time", SimpleNamespace(monotonic=now_monotonic))
    monkeypatch.setattr(management, "time", SimpleNamespace(monotonic=now_monotonic))
    monkeypatch.setattr(
        management,
        "human_inbox_surface_timeout_seconds",
        lambda: EIGHT_REQUEST_INBOX_DEADLINE_SECONDS,
    )
    monkeypatch.setattr(cycle_views, "read_fleet_cycle_health", _stub_cycle_health)
    reads.cockpit_snapshots.clear()

    # Guard: no _HEALTH_OWNER_READ_EXECUTOR thread may ever wait on a Future of
    # its own executor, and no _COCKPIT_SECTION_EXECUTOR thread may wait on its own.
    violations: List[str] = []
    original_result, original_wait = Future.result, management._futures_wait
    leaf_futures: weakref.WeakSet[Future] = weakref.WeakSet()
    section_futures: weakref.WeakSet[Future] = weakref.WeakSet()
    fut_lock = threading.Lock()

    def _track_submit(pool_obj: ThreadPoolExecutor, bucket: weakref.WeakSet[Future]):
        orig_submit = pool_obj.submit

        def _wrapped(*args: Any, **kwargs: Any) -> Future:
            fut = orig_submit(*args, **kwargs)
            with fut_lock:
                bucket.add(fut)
            return fut

        return _wrapped

    def _check_wait(futures: Any) -> None:
        tname = threading.current_thread().name
        if tname.startswith("test-ac4-leaf"):
            with fut_lock:
                if any(f in leaf_futures for f in futures):
                    violations.append(f"{tname} waited on a future of its own leaf executor")
                    raise AssertionError(violations[-1])
        if tname.startswith("bff-cockpit-section"):
            with fut_lock:
                if any(f in section_futures for f in futures):
                    violations.append(f"{tname} waited on a future of its own section executor")
                    raise AssertionError(violations[-1])

    def guarded_result(self_fut: Future, *args: Any, **kwargs: Any) -> Any:
        _check_wait((self_fut,))
        return original_result(self_fut, *args, **kwargs)

    def guarded_wait(fs: Any, *args: Any, **kwargs: Any) -> Any:
        _check_wait(fs)
        return original_wait(fs, *args, **kwargs)

    monkeypatch.setattr(Future, "result", guarded_result)
    monkeypatch.setattr(management, "_futures_wait", guarded_wait)
    monkeypatch.setattr(
        management._COCKPIT_SECTION_EXECUTOR,
        "submit",
        _track_submit(management._COCKPIT_SECTION_EXECUTOR, section_futures),
    )

    all_requests_entered = threading.Event()
    release_all = threading.Event()
    entered_callers: set[str] = set()
    entered_lock = threading.Lock()
    per_caller_inbox_done = {f"caller-{i}": threading.Event() for i in range(8)}

    def _note_entered(caller: str) -> None:
        with entered_lock:
            entered_callers.add(caller)
            if len(entered_callers) == 8:
                all_requests_entered.set()

    def _make_request_store(caller: str) -> Any:
        def persona_owner() -> List[Dict[str, Any]]:
            dl = reads.management_read_deadline.get()
            _note_entered(caller)
            assert release_all.wait(15), "test must release all 8 concurrent requests"
            if mode == "persona_directory_timeout":
                raise TimeoutError("persona directory owner timed out")
            if (
                mode == "inbox_short_deadline_only"
                and dl is not None
                and dl <= EIGHT_REQUEST_INBOX_DEADLINE_SECONDS
            ):
                raise TimeoutError(
                    f"persona directory timed out under {EIGHT_REQUEST_INBOX_DEADLINE_SECONDS}s inbox deadline"
                )
            return list(dataset["personas"])

        def runtime_owner() -> List[Dict[str, Any]]:
            dl = reads.management_read_deadline.get()
            _note_entered(caller)
            assert release_all.wait(15), "test must release all 8 concurrent requests"
            if mode == "runtime_bindings_timeout_empty":
                # RuntimePort catches this TimeoutError and converts it into
                # ("unavailable", []) -> list_runtime_bindings() returns [].
                raise TimeoutError("runtime bindings owner timed out")
            if (
                mode == "inbox_short_deadline_only"
                and dl is not None
                and dl <= EIGHT_REQUEST_INBOX_DEADLINE_SECONDS
            ):
                raise TimeoutError(
                    f"runtime bindings timed out under {EIGHT_REQUEST_INBOX_DEADLINE_SECONDS}s inbox deadline"
                )
            return list(dataset["runtime_bindings"])

        return _build_store_with_narrow_ports(
            dataset,
            persona_owner=persona_owner,
            runtime_owner=runtime_owner,
            use_narrow_facade=(mode == "runtime_bindings_timeout_empty"),
        )

    def _readiness_items(snapshot_at: str, read_store: Any = None, **_kwargs: Any):
        reads.shared_persona_directory_list(read_store, lambda: read_store.list_personas())
        management._cockpit_shared_runtime_bindings(read_store)
        return []

    monkeypatch.setattr(management, "_build_persona_readiness_items", _readiness_items)

    def run_cockpit(index: int) -> Dict[str, Any]:
        caller = f"caller-{index}"
        auth_tok = reads.authorization.set(None)
        tenant_tok = reads.selected_tenant.set(TENANT)
        deadline_tok = reads.management_read_deadline.set(EIGHT_REQUEST_COCKPIT_DEADLINE_SECONDS)
        try:
            store = _make_request_store(caller)
            svc = ManagementService(read_store=store)
            if mode == "inbox_short_deadline_only":
                orig_health = svc.get_operator_health_status
                orig_pulse = svc.get_trading_pulse
                orig_inbox = svc.get_human_inbox

                def _gated_health(*args: Any, _orig=orig_health, _ev=per_caller_inbox_done[caller], **kwargs: Any):
                    assert _ev.wait(15), (
                        f"inbox short read must finish before {EIGHT_REQUEST_COCKPIT_DEADLINE_SECONDS}s health read"
                    )
                    return _orig(*args, **kwargs)

                def _gated_pulse(*args: Any, _orig=orig_pulse, _ev=per_caller_inbox_done[caller], **kwargs: Any):
                    assert _ev.wait(15), (
                        f"inbox short read must finish before {EIGHT_REQUEST_COCKPIT_DEADLINE_SECONDS}s pulse read"
                    )
                    return _orig(*args, **kwargs)

                def _signalled_inbox(*args: Any, _orig=orig_inbox, _ev=per_caller_inbox_done[caller], **kwargs: Any):
                    try:
                        return _orig(*args, **kwargs)
                    finally:
                        _ev.set()

                svc.get_human_inbox = _signalled_inbox  # type: ignore[method-assign]
                svc.get_operator_health_status = _gated_health  # type: ignore[method-assign]
                svc.get_trading_pulse = _gated_pulse  # type: ignore[method-assign]
            monkeypatch.setattr(
                svc,
                "get_operator_alerts",
                lambda **kw: {"alerts": [], "summary": {}, "meta": {"surfaces": {"alerts": {"status": "ok"}}}},
            )
            monkeypatch.setattr(
                svc,
                "get_management_anomalies",
                lambda **kw: {"items": [], "summary": {}, "meta": {"surfaces": {"management_anomalies": {"status": "ok"}}}},
            )
            completed: Dict[str, Any] = {}
            try:
                return svc.get_management_cockpit(snapshot_at=SNAP, completed_sections=completed)
            except TimeoutError:
                return svc.get_management_cockpit_degraded_payload(
                    snapshot_at=SNAP, reason="read_timeout", completed_sections=dict(completed)
                )
        finally:
            reads.management_read_deadline.reset(deadline_tok)
            reads.selected_tenant.reset(tenant_tok)
            reads.authorization.reset(auth_tok)

    # 8 concurrent cockpit requests can each hold up to 8 leaf owner reads at once
    # (3 cockpit warm reads + 5 runtime_health group reads) while blocked on
    # release_all; 8 * 8 = 64 lets all 8 requests hold their reads without starving.
    leaf_workers = 8 * 8
    with ThreadPoolExecutor(max_workers=leaf_workers, thread_name_prefix="test-ac4-leaf") as leaf:
        monkeypatch.setattr(leaf, "submit", _track_submit(leaf, leaf_futures))
        monkeypatch.setattr(management, "_HEALTH_OWNER_READ_EXECUTOR", leaf)
        with ThreadPoolExecutor(max_workers=8) as callers:
            futures = [callers.submit(run_cockpit, i) for i in range(8)]
            try:
                assert all_requests_entered.wait(15), f"only {len(entered_callers)}/8 entered"
            finally:
                release_all.set()
            bodies = [f.result(timeout=15) for f in futures]

    assert not violations, violations
    assert len(bodies) == 8

    for idx, body in enumerate(bodies):
        data = body["data"]
        pulse = data["trading_pulse"]
        scope = pulse["summary"]["operator_scope"]
        today = data["today"]
        today_surface = today["meta"]["surfaces"]["today"]
        runtime_group = next(g for g in data["runtime_health"]["groups"] if g["group_id"] == "runtime")

        # Global invariant: NO section may ever report status ok with zero personas.
        if today["summary"]["persona_count"] == 0:
            assert today_surface["status"] != "ok", (mode, idx, today_surface)
            assert today_surface.get("reason"), (mode, idx, today_surface)

        if mode == "inbox_short_deadline_only":
            assert not data["incomplete_sections"], (idx, data["incomplete_sections"])
            assert scope["status"] == "verified", (idx, scope)
            assert scope["persona_count"] == len(TRADERS), (idx, scope)
            assert scope["verified_runtime_count"] == len(TRADERS), (idx, scope)
            assert {row["runtime_id"] for row in pulse["runtime_rows"]} == EXPECTED_RUNTIME_IDS
            assert today_surface["status"] == "ok", (idx, today_surface)
            assert today["summary"]["persona_count"] == len(TRADERS)
            assert runtime_group["details"]["total_runtimes"] == len(TRADERS)
        elif mode == "persona_directory_timeout":
            assert scope["status"] in {"unavailable", "partial"}, (idx, scope)
            assert scope.get("reason") == "persona_directory_unavailable", (idx, scope)
            assert today_surface["status"] in {"unavailable", "degraded"}, (idx, today_surface)
            assert today_surface.get("reason") == "persona_directory_unavailable"
            assert runtime_group["status"] in {"unavailable", "degraded"}, (idx, runtime_group)
            assert runtime_group["details"]["total_runtimes"] is None
            assert data["system_health"]["status"] != "ok"
        elif mode == "runtime_bindings_timeout_empty":
            # Critical invariant from AC 4: a timed-out runtime binding read that
            # comes back empty from RuntimePort NEVER produces verified/0 runtimes.
            assert not (scope["status"] == "verified" and (scope.get("verified_runtime_count") or 0) == 0), (
                idx,
                scope,
            )
            assert scope["status"] == "unavailable", (idx, scope)
            assert scope.get("reason") == "runtime_bindings_unavailable", (idx, scope)
            assert today_surface["status"] == "unavailable", (idx, today_surface)
            assert today_surface.get("reason") == "runtime_bindings_unavailable", (idx, today_surface)
            assert runtime_group["status"] in {"unavailable", "degraded"}, (idx, runtime_group)
            assert runtime_group["details"]["total_runtimes"] is None
            assert data["system_health"]["status"] != "ok"


def test_read_snapshots_replacement_accounting_expiry_discard_lru_and_retries(monkeypatch) -> None:
    """Regression proofs for ReadSnapshots.read replacing shorter-deadline empty entries.

    Verifies exact byte accounting, deadline metadata cleanup, LRU/cap behavior,
    TTL expiry, explicit discard, unretainable replacement, and repeated retries
    using a deterministic logical clock with no wall-clock sleeps.
    """
    clock = [0.0]
    monkeypatch.setattr(reads, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def _assert_invariants(pool: reads.ReadSnapshots) -> None:
        expected_bytes = sum(charge for _, _, charge in pool.entries.values())
        assert pool.bytes == expected_bytes, (pool.bytes, expected_bytes, pool.entries)
        assert pool.bytes >= 0
        assert pool.bytes <= pool.bytes_limit
        assert len(pool.entries) <= pool.limit
        assert set(pool._entry_deadlines.keys()) == set(pool.entries.keys())

    def _read_at(pool: reads.ReadSnapshots, key: Any, dl: Any, value: Any) -> Any:
        tok = reads.management_read_deadline.set(dl)
        try:
            return pool.read(key, lambda: value)
        finally:
            reads.management_read_deadline.reset(tok)

    # 1. Exact reproduction: read k at deadline 1.0 -> [], reread at 3.0 -> ["complete"],
    #    then advance clock past TTL and lookup(k).
    pool = reads.ReadSnapshots(entries=4, bytes_limit=4096, ttl=10.0, clock=lambda: clock[0])
    assert _read_at(pool, "k", 1.0, []) == []
    _assert_invariants(pool)
    assert pool._entry_deadlines["k"] == 1.0
    assert pool.bytes > 0

    assert _read_at(pool, "k", 3.0, ["complete"]) == ["complete"]
    _assert_invariants(pool)
    assert pool._entry_deadlines["k"] == 3.0
    assert pool.entries["k"][1] == ["complete"]

    clock[0] = 20.0
    assert pool.lookup("k") is None
    _assert_invariants(pool)
    assert len(pool.entries) == 0
    assert pool.bytes == 0

    # 2. Replacement followed by explicit discard() zeroes bytes and clears metadata.
    clock[0] = 25.0
    assert _read_at(pool, "k_discard", 26.0, []) == []
    _assert_invariants(pool)
    assert _read_at(pool, "k_discard", 28.0, ["complete"]) == ["complete"]
    _assert_invariants(pool)
    pool.discard("k_discard")
    _assert_invariants(pool)
    assert len(pool.entries) == 0
    assert pool.bytes == 0

    # 3. Replacing a shorter-deadline empty entry with an unretainable or oversized
    #    result removes the stale entry and subtracts its charge cleanly.
    clock[0] = 30.0
    assert _read_at(pool, "k_unret", 31.0, []) == []
    _assert_invariants(pool)
    assert _read_at(pool, "k_unret", 33.0, ("unavailable", [], TimeoutError("down")))[0] == "unavailable"
    _assert_invariants(pool)
    assert "k_unret" not in pool.entries
    assert pool.bytes == 0

    # 4. LRU order and entry cap: replacing the LRU entry at entries==limit must NOT
    #    spuriously evict the other valid entry and must promote the replaced key to MRU.
    clock[0] = 40.0
    lru_pool = reads.ReadSnapshots(entries=2, bytes_limit=4096, ttl=10.0, clock=lambda: clock[0])
    assert _read_at(lru_pool, "k1", 41.0, []) == []
    assert _read_at(lru_pool, "k2", 43.0, ["keep"]) == ["keep"]
    _assert_invariants(lru_pool)
    assert list(lru_pool.entries.keys()) == ["k1", "k2"]

    assert _read_at(lru_pool, "k1", 43.0, ["complete"]) == ["complete"]
    _assert_invariants(lru_pool)
    assert list(lru_pool.entries.keys()) == ["k2", "k1"]
    assert lru_pool._entry_deadlines == {"k2": 43.0, "k1": 43.0}

    assert _read_at(lru_pool, "k3", 43.0, ["third"]) == ["third"]
    _assert_invariants(lru_pool)
    assert list(lru_pool.entries.keys()) == ["k1", "k3"]
    assert "k2" not in lru_pool._entry_deadlines

    # 5. Tight bytes_limit eviction on replacement: replacing k1 with a larger value
    #    that fits alone but not alongside k2 evicts k2 and maintains exact bytes.
    clock[0] = 60.0
    empty_size = reads._snapshot_size(("k1", []))
    small_other_size = reads._snapshot_size(("k2", ["x"]))
    big_val = ["payload-" + ("a" * 200)]
    big_size = reads._snapshot_size(("k1", big_val))
    tight_limit = max(empty_size + small_other_size, big_size)
    assert big_size + small_other_size > tight_limit
    cap_pool = reads.ReadSnapshots(entries=4, bytes_limit=tight_limit, ttl=10.0, clock=lambda: clock[0])
    assert _read_at(cap_pool, "k1", 61.0, []) == []
    assert _read_at(cap_pool, "k2", 63.0, ["x"]) == ["x"]
    _assert_invariants(cap_pool)
    assert set(cap_pool.entries.keys()) == {"k1", "k2"}

    assert _read_at(cap_pool, "k1", 63.0, big_val) == big_val
    _assert_invariants(cap_pool)
    assert list(cap_pool.entries.keys()) == ["k1"]
    assert cap_pool.bytes == big_size
    clock[0] = 80.0
    assert cap_pool.lookup("k1") is None
    _assert_invariants(cap_pool)
    assert cap_pool.bytes == 0

    # 6. Repeated escalating deadline retries over many cycles with a tight bytes_limit
    #    never leak byte accounting or disable future retention.
    complete_size = reads._snapshot_size(("k_retry", ["ok"]))
    retry_pool = reads.ReadSnapshots(
        entries=2,
        bytes_limit=complete_size * 2,
        ttl=10.0,
        clock=lambda: clock[0],
    )
    for cycle in range(20):
        base_t = 100.0 + cycle * 20.0
        clock[0] = base_t
        for offset in (1.0, 2.0, 3.0, 4.0):
            assert _read_at(retry_pool, "k_retry", base_t + offset, []) == []
            _assert_invariants(retry_pool)
            assert retry_pool._entry_deadlines["k_retry"] == base_t + offset
        assert _read_at(retry_pool, "k_retry", None, ["ok"]) == ["ok"]
        _assert_invariants(retry_pool)
        assert retry_pool._entry_deadlines["k_retry"] is None
        # Subsequent hit reuses retained entry without recomputing.
        calls = 0

        def _should_not_run() -> Any:
            nonlocal calls
            calls += 1
            return ["unexpected"]

        tok = reads.management_read_deadline.set(base_t + 5.0)
        try:
            assert retry_pool.read("k_retry", _should_not_run) == ["ok"]
        finally:
            reads.management_read_deadline.reset(tok)
        assert calls == 0
        clock[0] = base_t + 15.0
        assert retry_pool.lookup("k_retry") is None
        _assert_invariants(retry_pool)
        assert retry_pool.bytes == 0


def test_runtime_budget_defaults_and_bounded_executors(monkeypatch) -> None:
    """AC 5: Verify read budgets remain at canonical defaults and executors are bounded."""
    monkeypatch.delenv("PANTHEON_BFF_COCKPIT_READ_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("PANTHEON_BFF_HUMAN_INBOX_SURFACE_TIMEOUT_SECONDS", raising=False)
    assert management_router._get_management_cockpit_read_timeout() == 3.0
    assert governance_service.human_inbox_surface_timeout_seconds() == 1.0
    assert management._COCKPIT_SECTION_EXECUTOR._max_workers == 40
    assert management._HEALTH_OWNER_READ_EXECUTOR._max_workers == 16
    assert management._HUMAN_INBOX_CONTRIBUTOR_EXECUTOR._max_workers == 8
