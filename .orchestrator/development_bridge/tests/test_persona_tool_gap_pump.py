"""PERSONA-TOOL-R1-MCP-RUNTIME-AND-PROBES-20261208 AC2: DEV-A production caller (pump) tests.

Real Persona FastAPI owner + real Governance FastAPI app + real Ed25519 bridge; the pump talks to them
only through the HTTP-shaped ``http`` seam (same routes the supervisor host would call).
"""
from __future__ import annotations

import json
from typing import Any
from urllib.error import HTTPError

import pytest

from .. import dev_bridge_inbox
from .. import persona_tool_gap_pump as pump
from ..dev_bridge_signer import public_key_environment
from .dev_bridge_test_support import authoritative_test_runtime_env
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


def _recording(inner, calls: list, fail=lambda method, url: False):
    def call(method: str, url: str, headers, body):
        calls.append((method, url))
        if fail(method, url):
            raise HTTPError(url, 503, "secret-upstream-detail", None, None)
        return inner(method, url, headers, body)
    return call


def _sync_posts(calls: list) -> list[str]:
    return [url for method, url in calls if method == "POST" and url.endswith("/engineering-sync")]


def _pump(stack: dict[str, Any], http) -> dict[str, Any]:
    return pump.pump_persona_tool_gaps(repo_root=stack["repo_root"], env=_env(stack), http=http,
                                       key_store=_KEY_STORE, now_fn=lambda: _FIXED_NOW)


def _drain(stack: dict[str, Any]) -> list[dict[str, Any]]:
    out = dev_bridge_inbox.drain_task_packet_inbox(repo_root=str(stack["repo_root"]), dispatch_env={
        **authoritative_test_runtime_env(stack["repo_root"]),
        "BRIDGE_SIGNING_PUBLIC_KEYS_JSON": public_key_environment(_KEY_STORE),
    })
    assert out["errorCount"] == 0, out
    return [item["personaToolGapReceipt"] for item in out["packets"]]


def _owner_record(stack: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    return stack["req_owner"].get(persona_id="persona-alpha", tenant_id="tenant-alpha",
                                  request_id=record["request_id"])


def _tasks(stack: dict[str, Any]) -> list[dict[str, Any]]:
    return json.loads((stack["repo_root"] / "ai-status.json").read_text(encoding="utf-8"))["tasks"]


def _submit_gap(stack: dict[str, Any], key: str, gap_type: str) -> dict[str, Any]:
    return _submit_via_http(stack, idem_key=key, gap_type=gap_type, operation=f"quant_research.{key}")


def _approve(stack: dict[str, Any], record: dict[str, Any]) -> None:
    _approve_in_governance(stack, record, decision_kind="engineering_approval",
                           allowed_scope=["services/research-worker-gateway/", "services/research/adapters/"])


@pytest.mark.parametrize("gap_type", ["adapter_gap", "missing_mcp_facade"])
def test_pending_requests_are_never_written_back_and_later_approval_is_admitted_once(
        tmp_path, monkeypatch, gap_type):
    stack = _build_service_stack(tmp_path, monkeypatch)
    first = _submit_gap(stack, "pending_first", gap_type)
    other = _submit_gap(stack, "pending_other", gap_type)
    before = [_owner_record(stack, first), _owner_record(stack, other)]
    calls: list = []
    http = _recording(_http(stack), calls)

    for _ in range(2):
        out = _pump(stack, http)
        assert (out["status"], out["rejected"], out["submitted"], out["synced"]) == ("ok", 2, 0, 0), out
    assert _sync_posts(calls) == []
    assert [_owner_record(stack, first), _owner_record(stack, other)] == before
    assert _tasks(stack) == []

    _approve(stack, first)
    out = _pump(stack, http)
    assert (out["status"], out["submitted"], out["rejected"], out["synced"]) == ("ok", 1, 1, 1), out
    receipts = _drain(stack)
    assert pump.sync_drained_receipts(receipts, env=_env(stack), http=http) == {
        "status": "ok", "synced": 1, "errors": []}
    assert len(_tasks(stack)) == 1
    assert all(first["request_id"] in url for url in _sync_posts(calls))
    assert _owner_record(stack, first)["status"] == "approved"
    assert _owner_record(stack, other) == before[1]


@pytest.mark.parametrize("failing_method", ["GET", "POST"])
@pytest.mark.parametrize("gap_type", ["adapter_gap", "missing_mcp_facade"])
def test_owner_http_failure_is_partial_and_recovers_without_redispatch(
        tmp_path, monkeypatch, gap_type, failing_method):
    stack = _build_service_stack(tmp_path, monkeypatch)
    broken = _submit_gap(stack, "http_broken", gap_type)
    healthy = _submit_gap(stack, "http_healthy", gap_type)
    for record in (broken, healthy):
        _approve(stack, record)
    suffix = "/engineering-sync" if failing_method == "POST" else ""

    def fail(method: str, url: str) -> bool:
        return method == failing_method and url.endswith(f"/{broken['request_id']}{suffix}")

    failing = _recording(_http(stack), [], fail)
    error = f"{broken['request_id']}:HTTPError"

    out = _pump(stack, failing)
    assert (out["status"], out["submitted"], out["synced"], out["errors"]) == ("partial", 2, 1, [error]), out
    assert "secret-upstream-detail" not in json.dumps(out)
    receipts = _drain(stack)
    drained = pump.sync_drained_receipts(receipts, env=_env(stack), http=failing)
    assert drained == {"status": "partial", "synced": 1, "errors": [error]}
    assert _owner_record(stack, broken)["status"] == "under_review"
    assert _owner_record(stack, healthy)["status"] == "approved"

    recovered = _pump(stack, _http(stack))
    assert (recovered["status"], recovered["submitted"], recovered["replayed"], recovered["synced"]) == (
        "ok", 0, 2, 2), recovered
    assert _owner_record(stack, broken)["status"] == "approved"
    assert _owner_record(stack, broken)["profile_changed"] is False
    assert _drain(stack) == []
    assert len(_tasks(stack)) == 2
