"""PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208 AC2: DEV-A production caller (pump) tests.

Real Persona FastAPI owner + real Governance FastAPI app + real Ed25519 bridge; the pump talks to them
only through the HTTP-shaped ``http`` seam (same routes the supervisor host would call).
"""
from __future__ import annotations

import json
from typing import Any

from .. import persona_tool_gap_pump as pump
from .test_persona_tool_gap_intake import (
    _FIXED_NOW,
    _KEY_STORE,
    _approve_in_governance,
    _build_service_stack,
    _submit_via_http,
)


def _env(stack: dict[str, Any]) -> dict[str, str]:
    return {
        "PANTHEON_PERSONA_API_URL": "http://persona.test",
        "PANTHEON_GOVERNANCE_API_URL": "http://gov.test",
        "PANTHEON_PERSONA_TOOL_GAP_TENANT_ID": "tenant-alpha",
        "PANTHEON_PERSONA_TOOL_GAP_PERSONA_IDS": "persona-alpha",
        "PANTHEON_PERSONA_TOOL_GAP_PERSONA_TOKEN": stack["admin_token"],
        "PANTHEON_PERSONA_TOOL_GAP_GOVERNANCE_TOKEN": stack["reviewer_token"],
    }


def _http(stack: dict[str, Any]):
    def call(method: str, url: str, headers, body):
        client = stack["persona_client"] if url.startswith("http://persona.test") else stack["gov_client"]
        path = url.split(".test", 1)[1]
        resp = client.request(method, path, headers=dict(headers), json=body) if body is not None \
            else client.request(method, path, headers=dict(headers))
        if resp.status_code >= 400:
            from urllib.error import HTTPError
            raise HTTPError(url, resp.status_code, resp.text, None, None)
        return resp.json()
    return call


def test_pump_unconfigured_is_never_ok(tmp_path):
    out = pump.pump_persona_tool_gaps(repo_root=tmp_path, env={})
    assert out["status"] == "unconfigured"
    assert "PANTHEON_PERSONA_API_URL" in out["missing"]
    assert out["submitted"] == 0


def test_pump_submits_approved_gap_and_syncs_receipt_back_to_owner(tmp_path, monkeypatch):
    stack = _build_service_stack(tmp_path, monkeypatch)
    record = _submit_via_http(stack, idem_key="pump-ok-1", gap_type="missing_mcp_facade",
                              operation="quant_research.run_diagnostics")
    _approve_in_governance(stack, record, decision_kind="engineering_approval",
                           allowed_scope=["services/research-worker-gateway/", "services/research/adapters/"])
    first = pump.pump_persona_tool_gaps(repo_root=stack["repo_root"], env=_env(stack), http=_http(stack),
                                        key_store=_KEY_STORE, now_fn=lambda: _FIXED_NOW)
    assert first["status"] == "ok", first
    assert first["submitted"] == 1 and first["synced"] == 1
    pending = list((stack["repo_root"] / ".orchestrator" / "assistant-dev-packets" / "pending").glob("*.json"))
    assert len(pending) == 1
    # The persona can now read the engineering outcome back from its own owner record; profile untouched.
    owner_view = stack["req_owner"].get(persona_id="persona-alpha", tenant_id="tenant-alpha",
                                        request_id=record["request_id"])
    assert owner_view["profile_changed"] is False
    assert owner_view["status"] == "approved"
    assert "engineering_outcome=pending_engineering_pickup" in owner_view["persona_summary"]
    # Replays reuse the exact signed bytes (no second packet).
    second = pump.pump_persona_tool_gaps(repo_root=stack["repo_root"], env=_env(stack), http=_http(stack),
                                         key_store=_KEY_STORE, now_fn=lambda: _FIXED_NOW)
    assert second["submitted"] == 0 and second["replayed"] == 1
    assert len(list((stack["repo_root"] / ".orchestrator" / "assistant-dev-packets" / "pending").glob("*.json"))) == 1


def test_pump_never_admits_unapproved_gap(tmp_path, monkeypatch):
    stack = _build_service_stack(tmp_path, monkeypatch)
    _submit_via_http(stack, idem_key="pump-unapproved-1", gap_type="adapter_gap",
                     operation="quant_research.run_diagnostics")
    out = pump.pump_persona_tool_gaps(repo_root=stack["repo_root"], env=_env(stack), http=_http(stack),
                                      key_store=_KEY_STORE, now_fn=lambda: _FIXED_NOW)
    assert out["submitted"] == 0
    assert out["rejected"] == 1
    pend = stack["repo_root"] / ".orchestrator" / "assistant-dev-packets" / "pending"
    assert not pend.exists() or list(pend.glob("*.json")) == []
    state = json.loads((stack["repo_root"] / "ai-status.json").read_text(encoding="utf-8"))
    assert state["tasks"] == []


def test_engineering_sync_route_is_digest_bound_and_never_regresses_terminal(tmp_path, monkeypatch):
    stack = _build_service_stack(tmp_path, monkeypatch)
    record = _submit_via_http(stack, idem_key="pump-sync-1", gap_type="missing_mcp_facade",
                              operation="quant_research.run_diagnostics")
    headers = {"Authorization": f"Bearer {stack['admin_token']}", "X-Tenant-Id": "tenant-alpha"}
    url = f"/api/personas/persona-alpha/tool-capability-requests/{record['request_id']}/engineering-sync"
    bad = stack["persona_client"].post(url, headers=headers, json={"status": "approved", "content_digest": "0" * 64})
    assert bad.status_code == 409
    viewer = stack["persona_client"].post(
        url, headers={"Authorization": f"Bearer {stack['viewer_token']}", "X-Tenant-Id": "tenant-alpha"},
        json={"status": "approved", "content_digest": record["content_digest"]})
    assert viewer.status_code in (401, 403)
    revoked = stack["persona_client"].post(url, headers=headers, json={
        "status": "revoked", "content_digest": record["content_digest"], "persona_summary": "revoked"})
    assert revoked.status_code == 200 and revoked.json()["status"] == "revoked"
    after = stack["persona_client"].post(url, headers=headers, json={
        "status": "approved", "content_digest": record["content_digest"], "persona_summary": "again"})
    assert after.status_code == 200 and after.json()["status"] == "revoked"
    assert after.json()["profile_changed"] is False


def test_pump_never_relabels_declined_or_rejected_requests_as_revoked():
    """Terminal declined/rejected owner records are skipped, not turned into a revoked receipt."""
    from unittest import mock

    record = {"request_id": "req-1", "status": "declined", "governance_decision_id": "dec-1",
              "request": {"capability_gap_type": "missing_tool_permission"}}

    class _Owner:
        def __init__(self, *a, **k):
            pass

        def list_for_persona(self, **k):
            return [record]

    env = {
        "PANTHEON_PERSONA_API_URL": "http://persona.test", "PANTHEON_GOVERNANCE_API_URL": "http://gov.test",
        "PANTHEON_PERSONA_TOOL_GAP_TENANT_ID": "t", "PANTHEON_PERSONA_TOOL_GAP_PERSONA_IDS": "p",
        "PANTHEON_PERSONA_TOOL_GAP_PERSONA_TOKEN": "a", "PANTHEON_PERSONA_TOOL_GAP_GOVERNANCE_TOKEN": "b",
    }
    with mock.patch.object(pump, "HttpPersonaRequestOwner", _Owner), \
            mock.patch.object(pump, "classify_persona_tool_gap", lambda _g: {"engineering_eligible": True}), \
            mock.patch.object(pump, "reconcile_persona_tool_gap_revocation") as reconcile:
        out = pump.pump_persona_tool_gaps(
            env=env, http=lambda *a: {"decision_state": "decided"}, repo_root="/tmp", inbox_dir=None, key_store={})
    reconcile.assert_not_called()
    assert out["skipped"] == 1 and out["synced"] == 0
