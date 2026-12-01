"""Persona detail reports owner binding truth, including paused replacements."""
from __future__ import annotations

import copy

import pytest

from services.control_plane.bff.personas import service
from services.control_plane.bff.personas.routes import detail
from services.control_plane.bff.tests.test_persona_list_private_visibility import (
    _build_test_client, _make_trader_record, ADMIN_TEST_USER,
)

PERSONA = "persona-6507750312870d03a241"
RUNTIME = "rt-3252fa75"
OLD = "rb-7f3c1be55a224fdaa36bbdd7a7532b4b"
NEW = "rb-28dfd6af405540ed85facd331c2121c0"


@pytest.fixture
def paper_detail(monkeypatch):
    persona = _make_trader_record(PERSONA)
    persona["metadata"].update(runtime_id=RUNTIME, runtime_binding_id=OLD,
                               persona_capital_binding_id="pcb-paper", capital_pool_id="pool-paper")
    client, _ = _build_test_client(monkeypatch, [persona])
    # Restore the actual overlay; the visibility fixture stubs this boundary.
    monkeypatch.setattr(detail, "_resolve_active_runtime_binding_overlay", service._resolve_active_runtime_binding_overlay)
    return client, persona


def _binding(status="paused", **overrides):
    row = {
        "binding_id": NEW, "runtime_id": RUNTIME, "capital_pool_id": "pool-paper",
        "persona_capital_binding_id": "pcb-paper", "plan_id": "plan-pool-v2",
        "artifact_id": "envelope-v2", "artifact_version": "2.0.0",
        "deployment_mode": "paper", "execution_mode": "paper", "status": status,
        "effective_at": "2026-12-01T06:35:00Z", "metadata": {
            "tenant_id": "pantheon-dev", "persona_id": PERSONA,
            "replacement_parent_binding_id": OLD, "replacement_kind": "forward",
            "session_admission": {"reason_code": "operator_requested_pause",
                "paused_at": "2026-12-01T06:30:00Z", "paused_by": "pantheon-dev-operator-a",
                "pause_expires_at": None, "pause_policy": "until_resume"},
        },
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("status", ["active", "paused"])
def test_detail_reads_current_binding_and_pause_once(paper_detail, monkeypatch, status):
    client, _ = paper_detail
    rows = [_binding("retired", binding_id=OLD), _binding(status)]
    reads = []
    monkeypatch.setattr(service, "_fleet_runtime_bindings", lambda: reads.append(True) or copy.deepcopy(rows))
    response = client.get(f"/bff/personas/{PERSONA}", headers={"Authorization": "Bearer " + ADMIN_TEST_USER})
    assert response.status_code == 200, response.text
    dto = response.json()["data"]
    assert len(reads) == 1
    assert dto["runtimeBindingId"] == NEW
    assert dto["runtimeId"] == RUNTIME
    assert dto["paperRuntimeUnavailableReason"] is None
    paper = dto["paperRuntime"]
    assert paper["runtimeBindingId"] == NEW and paper["status"] == status
    assert paper["pauseReason"] == ("operator_requested_pause" if status == "paused" else None)
    assert paper["pausedBy"] == ("pantheon-dev-operator-a" if status == "paused" else None)
    assert paper["pausedAt"] == ("2026-12-01T06:30:00Z" if status == "paused" else None)
    assert paper["pausePolicy"] == ("until_resume" if status == "paused" else None)


@pytest.mark.parametrize("failure", [False, True])
def test_detail_missing_or_failed_read_never_claims_active(paper_detail, monkeypatch, failure):
    client, _ = paper_detail
    def read():
        if failure:
            raise RuntimeError("runtime-manager unavailable")
        return []
    monkeypatch.setattr(service, "_fleet_runtime_bindings", read)
    response = client.get(f"/bff/personas/{PERSONA}", headers={"Authorization": "Bearer " + ADMIN_TEST_USER})
    assert response.status_code == 200, response.text
    dto = response.json()["data"]
    assert dto["paperRuntime"] is None
    assert dto["paperRuntimeUnavailableReason"] == ("runtime_manager_read_failed" if failure else "no_paper_binding")


def test_owner_port_swallowed_failure_is_reported_and_read_is_reused(paper_detail, monkeypatch):
    from services.control_plane.bff.ports import create_in_memory_read_surface_ports
    client, _ = paper_detail
    store = create_in_memory_read_surface_ports()
    reads = []
    def unavailable():
        reads.append(True)
        raise RuntimeError("runtime-manager unavailable")
    store.persona_capital_runtime.runtime._runtime_bindings_provider = unavailable
    monkeypatch.setattr(service, "_get_active_read_store", lambda **kw: store)
    response = client.get(f"/bff/personas/{PERSONA}", headers={"Authorization": "Bearer " + ADMIN_TEST_USER})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["paperRuntime"] is None
    assert response.json()["data"]["paperRuntimeUnavailableReason"] == "runtime_manager_read_failed"
    assert len(reads) == 1


@pytest.mark.parametrize("change", ["market_pause", "foreign_tenant", "foreign_persona", "live"])
def test_overlay_never_reports_foreign_or_nonpaper_pause_as_paper(paper_detail, change):
    _, persona = paper_detail
    row = _binding()
    if change == "market_pause":
        row["metadata"]["session_admission"]["reason_code"] = "market_input_stale"
    elif change == "foreign_tenant":
        row["metadata"]["tenant_id"] = "other"
    elif change == "foreign_persona":
        row["metadata"]["persona_id"] = "other"
    else:
        row["deployment_mode"] = "live"
    result = service._resolve_active_runtime_binding_overlay(persona, all_runtime_bindings=[row])
    assert result["paperRuntime"] is None
