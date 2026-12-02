"""Paper resume of an operator pause needs confirm token and memo only (operator decision 2026-12-02).

Shapes are the hosted facts read 2026-12-02 on persona-d64835a203ce276b8fbb
(runtime rt-49c1c3d1, binding rb-23c9d71a91c5420dae77ca14eea9f988) and the
409 HUMAN_GATE_PENDING / APPROVAL_EVIDENCE_MISSING envelope this replaces.
"""
from __future__ import annotations

import copy
import uuid

import pytest
from fastapi import HTTPException

from services.control_plane.bff.action_catalog import _CATALOG_ENTRIES, get_catalog_entry
from services.control_plane.bff.command_adapters import preconditions as pre
from services.control_plane.bff.models import (
    AuditContext, CommandType, ObjectType, OperatorCommand, OperatorIdentity, TargetObject,
)

RUNTIME_ID = "rt-49c1c3d1"
BINDING_ID = "rb-23c9d71a91c5420dae77ca14eea9f988"
MEMO = "Resume release-probe test persona after hosted pause acceptance check"
assert len(MEMO) >= 40


def _binding(status="paused", reason="operator_requested_pause", stage="paper"):
    return {
        "binding_id": BINDING_ID, "runtime_id": RUNTIME_ID, "deployment_mode": stage, "status": status,
        "metadata": {"tenant_id": "tenant-dev", "session_admission": {
            "reason_code": reason, "paused_at": "2026-12-02T03:06:23.284798Z",
            "paused_by": "pantheon-dev-admin-test", "pause_expires_at": None, "pause_policy": "until_resume"}},
    }


class _Store:
    def __init__(self, binding):
        self.binding = binding
        self.reads = []

    def get_runtime_binding_by_runtime_id(self, runtime_id):
        self.reads.append(runtime_id)
        return self.binding


def _cmd(command="ResumePaperRuntime"):
    return OperatorCommand(
        command=CommandType(command), target=TargetObject(type=ObjectType.RUNTIME, id=RUNTIME_ID),
        action=command, params={"runtime_id": RUNTIME_ID, "reason": MEMO},
        audit_context=AuditContext(reason=MEMO, ticket_id="T-1") if "ticket_id" in AuditContext.model_fields
        else AuditContext(reason=MEMO),
    )


IDENT = OperatorIdentity(operator_id="pantheon-dev-admin-test", roles=["operator", "admin"])


def _run(binding, monkeypatch, token="tok-1", cmd=None):
    monkeypatch.setattr(pre, "require_final_command_confirm_token", lambda **kw: kw["confirm_token"])
    return pre.require_final_command_preconditions(
        cmd=cmd or _cmd(), payload={}, confirm_token=token, identity=IDENT,
        correlation_id="corr-1", read_store=_Store(binding))


def test_operator_paused_paper_resume_needs_no_approval(monkeypatch):
    evidence = _run(_binding(), monkeypatch)
    assert evidence == {"confirm_token_id": "tok-1"}


@pytest.mark.parametrize("binding", [
    _binding(reason="market_input_stale"),
    _binding(reason="market_input_unavailable"),
    _binding(reason="risk_breach"),
    _binding(status="active"),
    _binding(stage="live"),
    {**_binding(), "metadata": {"tenant_id": "tenant-dev"}},
    None,
])
def test_every_other_resume_keeps_approval_rule(monkeypatch, binding):
    with pytest.raises(HTTPException) as exc:
        _run(binding, monkeypatch)
    detail = exc.value.detail
    err = detail.get("error", detail)
    assert exc.value.status_code == 409
    assert err["code"] == "HUMAN_GATE_PENDING"
    assert err["details"]["reason"] == "APPROVAL_EVIDENCE_MISSING"
    assert err["details"]["actionId"] == "ResumePaperRuntime"


def test_no_confirm_token_is_still_428():
    with pytest.raises(HTTPException) as exc:
        pre.require_final_command_preconditions(
            cmd=_cmd(), payload={}, confirm_token=None, identity=IDENT,
            correlation_id="corr-1", read_store=_Store(_binding()))
    assert exc.value.status_code == 428


def test_resume_role_check_unchanged():
    with pytest.raises(HTTPException) as exc:
        pre._validate_resume_paper_runtime(
            {"runtime_id": RUNTIME_ID}, OperatorIdentity(operator_id="viewer-1", roles=["viewer"]))
    assert exc.value.status_code == 403


def test_pause_unaffected_and_exemption_reads_resume_only():
    store = _Store(_binding())
    assert pre._is_operator_paused_paper_resume(_cmd("PausePaperRuntime"), store) is False
    assert store.reads == []
    assert pre._is_operator_paused_paper_resume(_cmd(), store) is True
    assert store.reads == [RUNTIME_ID]


def test_catalog_requires_approval_set_is_pinned():
    pinned = {
        "ActivateKillSwitch", "AdvanceLifecycle", "ApproveDecision", "ApproveDeployment",
        "ApproveEvolutionDecision", "ApproveMutation", "ApprovedApply", "EmergencyContainment",
        "ExecuteEvolutionAction", "ExecuteMutation", "ExecuteRollback", "FreezeEvolutionGeneration",
        "HardRollback", "LiquidateAll", "PromoteEvolutionCandidatePaper", "ResumePaperRuntime",
        "RetireEvolutionProgram", "ReviewMutation",
    }
    assert {e.action_id for e in _CATALOG_ENTRIES if e.requires_approval} == pinned
    assert get_catalog_entry("PausePaperRuntime").requires_approval is False
    assert get_catalog_entry("ResumePaperRuntime").requires_confirm_token is True
    assert "2026-12-02" in get_catalog_entry("ResumePaperRuntime").description


# --- Mounted POST /bff/v1/commands end-to-end (real confirm token, memo, no approval) ---
from fastapi.testclient import TestClient

from services.control_plane.bff.command_adapters import runtime_adapter
from services.control_plane.bff.command_adapters.service import process_command
from services.control_plane.bff.command_queue import CommandStore
from services.control_plane.bff.tests.conftest import build_command_security_app
from services.control_plane.bff.tests.test_runtime_pause_operator_expiry import (  # noqa: F401
    pause_world, owners, login,
)

from services.control_plane.bff.personas import service as persona_service
from services.control_plane.bff.personas.routes import detail
from services.control_plane.bff.tests.test_persona_list_private_visibility import (
    _build_test_client, _make_trader_record, ADMIN_TEST_USER,
)

PERSONA = "persona-6507750312870d03a241"
AUTH = {"Authorization": "Bearer tester:operator:tenant-dev"}


class _MountedStore:
    """Read surface with the owner port's first-match get_runtime_binding_by_runtime_id."""

    def __init__(self, client):
        self.client = client

    def list_runtime_bindings(self, **kw):
        return copy.deepcopy(self.client.list_all())

    def get_runtime_binding_by_runtime_id(self, runtime_id):
        for row in self.list_runtime_bindings():
            if row.get("runtime_id") == runtime_id:
                return row
        return None


@pytest.fixture
def world(pause_world, monkeypatch, tmp_path):
    w = pause_world
    store = _MountedStore(w.client)
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    monkeypatch.setattr(pre, "_OPS_CONSOLE_READ_SURFACE_RESOLVER", lambda: store)
    command_store = CommandStore(str(tmp_path / "commands.jsonl"))
    app = build_command_security_app(
        command_store=command_store, read_store=store,
        validators=pre.build_default_validators(),
        process_command_task=lambda cmd_id: process_command(
            cmd_id, command_store=command_store, read_store=store))
    client = TestClient(app, raise_server_exceptions=False)
    monkeypatch.setattr(runtime_adapter, "_get_read_store", lambda: store)
    real_http = runtime_adapter.http_request_json
    monkeypatch.setattr(runtime_adapter, "http_request_json",
                        lambda url, **kw: real_http(url, **{**kw, "auth_token": w.token}))
    w.http = client
    w.rows = lambda: [dict(r) for r in w.client.list_all()]
    return w


def _token(w, runtime_id):
    token_id = "ct-" + uuid.uuid4().hex[:8]
    r = w.http.post("/bff/confirm-tokens", headers={**AUTH, "Idempotency-Key": str(uuid.uuid4())}, json={
        "tokenId": token_id, "command": "ResumePaperRuntime",
        "target": {"type": "Runtime", "id": runtime_id}, "operator_id": "tester", "reason": MEMO})
    assert r.status_code == 201, r.text
    return token_id


def _resume(w, runtime_id, *, memo=MEMO, token=True):
    headers = {**AUTH, "Idempotency-Key": str(uuid.uuid4())}
    if token:
        headers["X-Confirm-Token"] = _token(w, runtime_id)
    return w.http.post("/bff/v1/commands", headers=headers, json={
        "command": "ResumePaperRuntime", "target": {"type": "Runtime", "id": runtime_id},
        "action": "ResumePaperRuntime", "params": {"runtime_id": runtime_id, "reason": memo},
        "audit_context": {"reason": memo}})


def _replace(w):
    return w.service.replace(w.helpers._valid_replace_request(
        w.binding.binding_id, runtime_id=w.binding.runtime_id, metadata={
            "tenant_id": "tenant-dev", "symbol": "2330.TW",
            "market_data_policy": {"owner": "source-ingest", "contract": "latest_stored_normalized"},
            "object_store": {"openclaw/registry/strategy-alpha/1.0.0/metadata.json": {
                "registry_id": "artifact-beta", "strategy_id": "strategy-alpha",
                "version": "1.0.0", "checksum": "sha256:" + "a" * 64}}}))["new_binding"]


@pytest.mark.parametrize("replaced", [False, True])
def test_operator_pause_resume_needs_only_confirm_and_memo(world, replaced, monkeypatch):
    w = world
    runtime_adapter.RuntimeCommandAdapter().execute(
        "cmd-pause", "PausePaperRuntime", {"runtime_id": w.binding.runtime_id}, auth_token=w.token)
    current = _replace(w) if replaced else w.binding.__dict__ | {}
    current_id = current["binding_id"] if replaced else w.binding.binding_id
    if replaced:
        assert [r["status"] for r in w.rows()][0] == "retired"
    assert w.client.get(current_id)["status"] == "paused"
    response = _resume(w, w.binding.runtime_id)
    assert response.status_code in (200, 202), response.text
    assert "APPROVAL_EVIDENCE_MISSING" not in response.text
    assert w.client.get(current_id)["status"] == "active"
    tracked = w.http.get(response.json()["data"]["tracking_url"], headers=AUTH)
    assert tracked.status_code == 200, tracked.text
    body = tracked.json()
    result = body["result"]
    assert body["status"] == "executed"
    assert result["domain_receipt"]["status_before"] == "paused" and result["domain_receipt"]["status_after"] == "active"
    assert result["authoritative_readback"]["status"] == "active"
    assert result["authoritative_readback"]["binding_id"] == current_id
    # persona detail paperRuntime readback from the same binding store
    persona = _make_trader_record(PERSONA)
    persona["metadata"].update(runtime_id=w.binding.runtime_id, runtime_binding_id=w.binding.binding_id,
                               persona_capital_binding_id="pcb-paper", capital_pool_id="pool-paper")
    client, _ = _build_test_client(monkeypatch, [persona])
    monkeypatch.setattr(detail, "_resolve_active_runtime_binding_overlay", persona_service._resolve_active_runtime_binding_overlay)
    rows = [{**r, "capital_pool_id": "pool-paper", "persona_capital_binding_id": "pcb-paper",
             "metadata": {**r.get("metadata", {}), "persona_id": PERSONA, "tenant_id": "pantheon-dev"}} for r in w.rows()]
    monkeypatch.setattr(persona_service, "_fleet_runtime_bindings", lambda: copy.deepcopy(rows))
    page = client.get(f"/bff/personas/{PERSONA}", headers={"Authorization": "Bearer " + ADMIN_TEST_USER})
    assert page.status_code == 200, page.text
    paper = page.json()["data"]["paperRuntime"]
    assert paper, page.json()["data"].get("paperRuntimeUnavailableReason")
    assert paper["status"] == "active" and paper["runtimeBindingId"] == current_id


def test_resume_without_confirm_token_is_428(world):
    assert _resume(world, world.binding.runtime_id, token=False).status_code == 428


def test_other_pause_reason_still_needs_approval(world):
    w = world
    w.service.transition(w.binding.binding_id, "pending_pause", metadata_patch={
        "session_admission": {"reason_code": "risk_breach", "paused_at": "2026-12-01T06:30:00Z"}})
    w.service.transition(w.binding.binding_id, "paused")
    response = _resume(w, w.binding.runtime_id)
    assert response.status_code == 409 and "APPROVAL_EVIDENCE_MISSING" in response.text
    assert w.client.get(w.binding.binding_id)["status"] == "paused"


def test_empty_memo_rejected(world):
    w = world
    runtime_adapter.RuntimeCommandAdapter().execute(
        "cmd-pause", "PausePaperRuntime", {"runtime_id": w.binding.runtime_id}, auth_token=w.token)
    response = _resume(w, w.binding.runtime_id, memo="")
    assert response.status_code == 400, response.text
    assert w.client.get(w.binding.binding_id)["status"] == "paused"


def test_non_paper_stage_refused(world):
    w = world
    runtime_adapter.RuntimeCommandAdapter().execute(
        "cmd-pause", "PausePaperRuntime", {"runtime_id": w.binding.runtime_id}, auth_token=w.token)
    real = w.client.list_all
    live = lambda: [{**r, "deployment_mode": "live"} for r in real()]
    w.client.list_all = live
    response = _resume(w, w.binding.runtime_id)
    assert response.status_code == 422, response.text
    assert "stage_mismatch" in response.text
