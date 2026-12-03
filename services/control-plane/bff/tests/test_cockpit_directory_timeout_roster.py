"""Event-driven reproduction of RC6 R1; fake owners, real cockpit sections."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import os
import threading
from types import SimpleNamespace

import pytest

from services.control_plane.bff.core import owner_reads as reads
from services.control_plane.bff.management_read_models import service as management
from services.control_plane.bff.management_read_models.service import ManagementService
from services.control_plane.bff.ports.persona_capital_runtime import PersonaFleetPort

SNAP = "2026-12-03T14:02:08Z"
TENANT = "tenant-dev"


def cockpit(monkeypatch, directory, bindings=None):
    started, release = threading.Event(), threading.Event()
    calls = []
    bindings = bindings if bindings is not None else [
        {"persona_id": "p1", "tenant_id": TENANT, "runtime_id": "r1",
         "runtime_binding_id": "rb1", "deployment_stage": "paper", "status": "active"},
        *[{"runtime_id": f"old-{i}", "status": "retired"} for i in range(174)],
    ]

    def owner():
        calls.append("directory")
        started.set()
        release.wait()
        if isinstance(directory, Exception):
            raise directory
        return directory

    # Exercise the real narrow port's error -> [] conversion. The injected
    # facade has the same list contract without an unrelated whole-store probe.
    persona = PersonaFleetPort(records_provider=owner)
    store = SimpleNamespace(list_personas=persona.list_personas,
                            list_runtime_bindings=lambda: bindings,
                            list_telemetry_summaries=lambda: [],
                            list_incidents=lambda: [],
                            list_approval_queue_items=lambda: [],
                            get_kill_switch_status=lambda: {"status": "armed", "active": False})
    svc = ManagementService(read_store=store)
    if any(b.get("persona_id") for b in bindings):
        # Both real sections reach the shared directory before either owner
        # read proceeds; no assertion depends on scheduling or elapsed time.
        entered = threading.Barrier(2)
        shared = reads.shared_persona_directory_list

        def concurrent_directory(*args):
            entered.wait()
            return shared(*args)

        monkeypatch.setattr(management, "shared_persona_directory_list", concurrent_directory)
    for method in ("get_human_inbox", "get_operator_alerts", "get_management_anomalies",
                   "_build_cockpit_attention_section"):
        monkeypatch.setattr(svc, method, lambda **kw: {})
    token = reads.selected_tenant.set(TENANT)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(copy_context().run, svc.get_management_cockpit, snapshot_at=SNAP)
            try:
                started.wait()
            finally:
                release.set()
            body = future.result()
    finally:
        reads.selected_tenant.reset(token)
    assert calls == ["directory"]  # both concurrent sections share the read
    return body


@pytest.mark.parametrize("directory", [[], TimeoutError("owner deadline"), RuntimeError("owner failed")],
                         ids=["empty", "timeout", "error"])
def test_directory_loss_never_becomes_a_healthy_empty_roster(monkeypatch, directory):
    body = cockpit(monkeypatch, directory)
    data = body["data"]
    scope = data["trading_pulse"]["summary"]["operator_scope"]
    today = data["today"]
    runtime = next(g for g in data["runtime_health"]["groups"] if g["group_id"] == "runtime")
    if os.getenv("COCKPIT_EXPECT_DIRECTORY_BUG") == "1":
        assert scope["status"] == "partial"
        assert scope["reason"] == "binding_identity_unverified"
        assert scope["verified_runtime_count"] == 0
        assert today["meta"]["surfaces"]["today"]["status"] == "ok"
        assert today["summary"]["persona_count"] == 0
        assert runtime["status"] == "ok"
        assert runtime["details"]["total_runtimes"] == 175
        assert data["system_health"]["status"] == "ok"
        print("baseline: partial/0, today ok/0, runtime ok/175")
        return
    assert scope["status"] == "unavailable"
    assert scope["reason"] == "persona_directory_unavailable"
    assert scope["persona_count"] is None and scope["runtime_count"] is None
    assert today["items"] == []
    assert today["meta"]["surfaces"]["today"]["status"] == "unavailable"
    assert today["meta"]["surfaces"]["today"]["reason"] == "persona_directory_unavailable"
    assert runtime["status"] == "degraded"
    assert runtime["details"]["total_runtimes"] is None
    assert runtime["details"]["active_runtimes"] is None
    assert runtime["details"]["unavailable_reason"] == "persona_directory_unavailable"
    assert data["system_health"]["status"] == "degraded"
    assert data["system_health"]["trading_runtimes_total"] is None


def test_genuine_empty_tenant_remains_healthy(monkeypatch):
    body = cockpit(monkeypatch, [], bindings=[])
    data = body["data"]
    assert data["trading_pulse"]["summary"]["operator_scope"]["status"] == "verified"
    assert data["today"]["summary"]["persona_count"] == 0
    assert body["meta"]["surfaces"]["today"]["status"] == "ok"
    assert data["system_health"]["status"] == "ok"
    assert data["system_health"]["trading_runtimes_total"] == 0


def test_successful_directory_keeps_all_three_sections_byte_identical(monkeypatch):
    import hashlib
    import json

    body = cockpit(monkeypatch, [{"persona_id": "p1", "tenant_id": TENANT,
                                 "name": "Trader", "lifecycle_state": "active"}])
    # Captured on e501fc167 before service.py changes, fixed snapshot timestamp.
    expected = {
        "trading_pulse": "512200b0e0e21ad20dc18b8fe7fd9da78f35b842f3c23513b46eb4d534bbaa04",
        "today": "354840ce406149e212a7bf44817d3fba1f489ef44cb3c808abe18d9d32bdf2b8",
        "runtime_health": "5c17da9c963b7187281903b6c7fa4fd3c6ff3909cdf447b4f42ca88e544346ee",
        "system_health": "adfd762ab3803910516656081b1699af2973c55d05b33c5f6103a4ad1cf3352f",
    }
    for section, digest in expected.items():
        raw = json.dumps(body["data"][section], sort_keys=True, separators=(",", ":")).encode()
        assert hashlib.sha256(raw).hexdigest() == digest, section
