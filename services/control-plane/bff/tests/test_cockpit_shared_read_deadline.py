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

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import os
import threading
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from services.control_plane.bff.core import owner_reads as reads
from services.control_plane.bff.management_read_models import service as management
from services.control_plane.bff.management_read_models.service import ManagementService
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
EXPECTED_RUNTIME_IDS = {t["runtime_id"] for t in TRADERS}

# Exact path strings recorded in BFF-COCKPIT-DIRECTORY-TIMEOUT-NOT-EMPTY-ROSTER-20261203 evidence.
RECORDED_DIRECTORY_LOSS_PATH = (
    "ReadSurfacePorts.list_personas -> PersonaCapitalRuntimeDomainPort.list_personas -> PersonaFleetPort.list_personas",
    "PersonaFleetPort._get_raw_records -> _cached_port_records -> _cached_port_records_with_error: source exception retained as (unavailable, [], exc) under pcr_personas request key",
    "_cached_port_records discards exception; PersonaFleetPort.list_personas discards source and returns []",
    "shared_persona_directory_list -> cached_owner_call: retains this [] as a successful persona_directory_list_shared result, shared by concurrent sections",
)


def _build_store_with_narrow_ports(
    dataset: Dict[str, Any],
    *,
    persona_owner: Any,
    runtime_owner: Any,
    use_narrow_facade: bool = False,
) -> Any:
    persona_port = PersonaFleetPort(records_provider=persona_owner)
    runtime_port = RuntimePort(runtime_bindings_provider=runtime_owner)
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
    return ReadSurfacePorts(persona_capital_runtime=pcr)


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

    # Keep persona_readiness deterministic: it reads personas and runtime_bindings
    # under human_inbox's 1.0 s deadline through the real store/narrow ports.
    def _fake_readiness_items(snapshot_at: str, read_store: Any = None, **_kwargs: Any):
        target = read_store or store
        # Exercise the exact shared directory & runtime binding reads under the
        # human_inbox 1.0 s contributor deadline.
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
        # Pre-change baseline: the 1.0 s inbox timeout/empty result poisoned the
        # shared request cache so trading_pulse admits 0 runtimes without ever
        # retrying under its 3.0 s cockpit deadline.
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

    # Post-change contract: the longer 3.0 s cockpit caller never reuses the
    # 1.0 s failure/unavailable/empty result; it reads once with its own budget
    # and admits the full fake roster across trading_pulse, today, and health.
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
