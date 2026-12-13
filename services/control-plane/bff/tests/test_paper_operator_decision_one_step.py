"""BFF tests for one-step paper-only operator decisions (operator decision 2026-12-11).

Verifies:
- Unit precondition checks in preconditions.py (in-scope approve/reject with memo and
  no approval id, missing memo refused, role enforcement, out-of-scope still gets
  409 HUMAN_GATE_PENDING / APPROVAL_EVIDENCE_MISSING, owner read failure fails closed,
  client-forged paper_operator_decision stripped, catalog unchanged).
- End-to-end mounted POST /bff/v1/commands -> real command_executor -> real Evolution
  owner FastAPI app (with OwnerReadContextMiddleware + EVOLUTION_AUTH_TOKEN) ->
  GET /api/evolution/proposals/{id} + persona pool_publish_port.read_operator_decision.
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import urllib.error
import uuid
from typing import Any, Dict, Optional

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

_TMP_DIR = tempfile.mkdtemp(prefix="bff_paper_op_one_step_")
os.environ.setdefault("EVOLUTION_DATA_DIR", _TMP_DIR)
os.environ.setdefault("INCIDENT_DATA_DIR", _TMP_DIR)

from services.control_plane.bff.action_catalog import get_catalog_entry  # noqa: E402
from services.control_plane.bff.auth.policy import bff_error, extract_identity  # noqa: E402
from services.control_plane.bff.command_adapters import preconditions as pre  # noqa: E402
from services.control_plane.bff.command_adapters.router import create_command_adapters_router  # noqa: E402
from services.control_plane.bff.command_adapters.service import (  # noqa: E402
    CommandAdapterService,
    pop_command_auth_context,
)
from services.control_plane.bff.command_executor import execute_command_with_status  # noqa: E402
from services.control_plane.bff.command_queue import CommandStore  # noqa: E402
from services.control_plane.bff.core.errors import register_error_handlers  # noqa: E402
from services.control_plane.bff.core.owner_reads import OwnerReadContextMiddleware  # noqa: E402
from services.control_plane.bff.models import (  # noqa: E402
    AuditContext,
    CommandStatus,
    CommandType,
    ObjectType,
    OperatorCommand,
    OperatorIdentity,
    TargetObject,
    utc_now,
)
from services.evolution import main as evo_main  # noqa: E402
from services.persona.pool_publish_port import (  # noqa: E402
    OPERATOR_APPROVED,
    OPERATOR_CLOSED,
    read_operator_decision,
)

PAPER_OPERATOR_DECISION_MARKER = evo_main.PAPER_OPERATOR_DECISION_MARKER

TENANT = "tenant-dev"
PERSONA_ID = "persona-qinghe-001"
CONSULT_ID = "envelope-publication-consult-1211"
SERVICE_TOKEN = "test-bff-evo-paper-op-token"
MEMO = "Approve paper pool envelope publication after inspecting risk memo"


def _decision_record(
    *,
    decision_id: str = "pool-publication-op-c171b74b29ddc91bb1f85602",
    action_type: str = "flag_for_review",
    created_by_id: str = "persona-svc",
    created_by_role: str = "evolution_controller",
    decision_state: str = "proposed",
    target_stage: Optional[str] = None,
    operator_required: Any = True,
    paper_only: Any = True,
    decision_kind: Any = "pool_envelope_publication",
) -> Dict[str, Any]:
    metadata: Dict[str, Any] = {
        "consultation_decision_id": CONSULT_ID,
        "reason": "risk_panel_abstained",
    }
    if operator_required is not None:
        metadata["operator_required"] = operator_required
    if paper_only is not None:
        metadata["paper_only"] = paper_only
    if decision_kind is not None:
        metadata["decision_kind"] = decision_kind
    rec: Dict[str, Any] = {
        "decision_id": decision_id,
        "tenant_id": TENANT,
        "target_type": "persona",
        "target_id": PERSONA_ID,
        "persona_id": PERSONA_ID,
        "target_version": "4",
        "action_type": action_type,
        "decision_state": decision_state,
        "risk_level": "low",
        "created_by_id": created_by_id,
        "created_by_role": created_by_role,
        "rationale": "Paper pool envelope publication awaits operator decision",
        "metadata": metadata,
    }
    if target_stage is not None:
        rec["target_stage"] = target_stage
    return rec


class _FakeReadStore:
    def __init__(self, record: Optional[Dict[str, Any]] = None, *, error: Optional[Exception] = None):
        self.record = record
        self.error = error
        self.reads: list[str] = []

    def get_evolution_decision_by_id(self, decision_id: str) -> Optional[Dict[str, Any]]:
        self.reads.append(decision_id)
        if self.error is not None:
            raise self.error
        return self.record


def _cmd(
    *,
    decision_id: str = "pool-publication-op-c171b74b29ddc91bb1f85602",
    target_id: Optional[str] = None,
    approval_action: str = "approve",
    memo: Optional[str] = MEMO,
    audit_reason: str = MEMO,
    extra_params: Optional[Dict[str, Any]] = None,
) -> OperatorCommand:
    params: Dict[str, Any] = {
        "evolution_decision_id": decision_id,
        "approval_action": approval_action,
    }
    if memo is not None:
        params["memo"] = memo
    if extra_params:
        params.update(extra_params)
    return OperatorCommand(
        command=CommandType.APPROVE_EVOLUTION_DECISION,
        target=TargetObject(type=ObjectType.EVOLUTION_DECISION, id=target_id or decision_id),
        action=approval_action,
        params=params,
        audit_context=AuditContext(reason=audit_reason),
    )


def _err_reason(exc: HTTPException) -> str:
    detail = exc.detail
    err = detail.get("error", detail) if isinstance(detail, dict) else {}
    return str((err.get("details") or {}).get("reason") or "")


def _err_code(exc: HTTPException) -> str:
    detail = exc.detail
    err = detail.get("error", detail) if isinstance(detail, dict) else {}
    code = err.get("code")
    return str(getattr(code, "value", code) or "")


# ---------------------------------------------------------------------------
# Unit tests: preconditions.py
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("decision_kind", ["pool_envelope_publication", "trial_admission"])
@pytest.mark.parametrize("state", ["proposed", "reviewed"])
@pytest.mark.parametrize("action", ["approve", "reject"])
@pytest.mark.parametrize("roles", [["operator"], ["approver"], ["admin", "operator", "approver"]])
def test_preconditions_accept_in_scope_paper_operator_decision_without_approval_id(
    decision_kind: str, state: str, action: str, roles: list[str]
):
    store = _FakeReadStore(_decision_record(decision_kind=decision_kind, decision_state=state))
    identity = OperatorIdentity(operator_id="chloe", roles=roles)
    evidence = pre.require_final_command_preconditions(
        cmd=_cmd(approval_action=action),
        payload={},
        confirm_token=None,
        identity=identity,
        correlation_id="corr-paper-op",
        read_store=store,
    )
    assert evidence["paper_operator_decision"] == "true"
    assert evidence["paper_operator_decision_memo"] == MEMO
    assert "approval_decision_id" not in evidence
    assert store.reads == ["pool-publication-op-c171b74b29ddc91bb1f85602"]


def test_preconditions_accept_memo_in_audit_context_reason_or_approval_rationale():
    store = _FakeReadStore(_decision_record())
    identity = OperatorIdentity(operator_id="chloe", roles=["operator"])

    ev1 = pre.require_final_command_preconditions(
        cmd=_cmd(memo=None, audit_reason="Audit memo only"),
        payload={},
        confirm_token=None,
        identity=identity,
        correlation_id="corr-1",
        read_store=store,
    )
    assert ev1["paper_operator_decision_memo"] == "Audit memo only"

    ev2 = pre.require_final_command_preconditions(
        cmd=_cmd(memo=None, audit_reason="fallback", extra_params={"approval_rationale": "Rationale memo"}),
        payload={},
        confirm_token=None,
        identity=identity,
        correlation_id="corr-2",
        read_store=store,
    )
    assert ev2["paper_operator_decision_memo"] == "Rationale memo"


@pytest.mark.parametrize(
    "memo,audit_reason",
    [
        (None, ""),
        (None, "   "),
        ("", "fallback audit reason"),
        ("   ", "fallback audit reason"),
    ],
)
def test_preconditions_refuse_in_scope_decision_without_memo(memo: Optional[str], audit_reason: str):
    store = _FakeReadStore(_decision_record())
    identity = OperatorIdentity(operator_id="chloe", roles=["operator"])
    with pytest.raises(HTTPException) as exc:
        pre.require_final_command_preconditions(
            cmd=_cmd(memo=memo, audit_reason=audit_reason),
            payload={},
            confirm_token=None,
            identity=identity,
            correlation_id="corr-no-memo",
            read_store=store,
        )
    assert exc.value.status_code == 422
    assert _err_reason(exc.value) == "PAPER_OPERATOR_MEMO_REQUIRED"


@pytest.mark.parametrize("roles", [["viewer"], ["reviewer"], ["admin"]])
def test_preconditions_refuse_caller_without_operator_or_approver_role(roles: list[str]):
    store = _FakeReadStore(_decision_record())
    identity = OperatorIdentity(operator_id="user-1", roles=roles)
    with pytest.raises(HTTPException) as exc:
        pre.require_final_command_preconditions(
            cmd=_cmd(),
            payload={},
            confirm_token=None,
            identity=identity,
            correlation_id="corr-role",
            read_store=store,
        )
    assert exc.value.status_code == 403
    assert _err_reason(exc.value) == "PAPER_OPERATOR_ROLE_REQUIRED"


@pytest.mark.parametrize(
    "record",
    [
        _decision_record(paper_only=False),
        _decision_record(paper_only=None),
        _decision_record(paper_only="true"),
        _decision_record(target_stage="live"),
        _decision_record(target_stage="canary"),
        _decision_record(operator_required=False),
        _decision_record(operator_required=None),
        _decision_record(decision_kind="harness_adoption"),
        _decision_record(decision_kind=None),
        _decision_record(created_by_id="evolution-controller"),
        _decision_record(created_by_role="operator"),
        _decision_record(action_type="freeze", target_stage="paper"),
        _decision_record(action_type="freeze", target_stage="live"),
        _decision_record(decision_state="approved"),
        _decision_record(decision_state="rejected"),
        _decision_record(decision_state="superseded"),
        _decision_record(decision_id="other-id"),
        None,
    ],
)
def test_preconditions_out_of_scope_still_gets_approval_evidence_missing(record: Optional[Dict[str, Any]]):
    store = _FakeReadStore(record)
    identity = OperatorIdentity(operator_id="chloe", roles=["operator", "approver"])
    with pytest.raises(HTTPException) as exc:
        pre.require_final_command_preconditions(
            cmd=_cmd(),
            payload={},
            confirm_token=None,
            identity=identity,
            correlation_id="corr-oos",
            read_store=store,
        )
    assert exc.value.status_code == 409
    assert _err_code(exc.value) == "HUMAN_GATE_PENDING"
    assert _err_reason(exc.value) == "APPROVAL_EVIDENCE_MISSING"


def test_preconditions_owner_read_failure_fails_closed():
    store = _FakeReadStore(error=RuntimeError("evolution owner unreachable"))
    identity = OperatorIdentity(operator_id="chloe", roles=["operator", "approver"])
    with pytest.raises(HTTPException) as exc:
        pre.require_final_command_preconditions(
            cmd=_cmd(),
            payload={},
            confirm_token=None,
            identity=identity,
            correlation_id="corr-err",
            read_store=store,
        )
    assert exc.value.status_code == 409
    assert _err_reason(exc.value) == "APPROVAL_EVIDENCE_MISSING"


def test_preconditions_target_id_mismatch_fails_closed():
    store = _FakeReadStore(_decision_record())
    identity = OperatorIdentity(operator_id="chloe", roles=["operator", "approver"])
    with pytest.raises(HTTPException) as exc:
        pre.require_final_command_preconditions(
            cmd=_cmd(target_id="different-target-id"),
            payload={},
            confirm_token=None,
            identity=identity,
            correlation_id="corr-mismatch",
            read_store=store,
        )
    assert exc.value.status_code == 409
    assert _err_reason(exc.value) == "APPROVAL_EVIDENCE_MISSING"
    assert store.reads == []


def test_canonicalize_strips_client_forged_paper_operator_flag():
    stored = {
        "evolution_decision_id": "evo-1",
        "paper_operator_decision": True,
        "paperOperatorDecision": True,
        "paper_operator_decision_memo": "forged",
    }
    pre.canonicalize_validated_precondition_evidence(stored, {})
    assert "paper_operator_decision" not in stored
    assert "paperOperatorDecision" not in stored
    assert "paper_operator_decision_memo" not in stored


def test_catalog_entry_for_approve_evolution_decision_unchanged():
    entry = get_catalog_entry("ApproveEvolutionDecision")
    assert entry is not None
    assert entry.requires_approval is True


# ---------------------------------------------------------------------------
# End-to-end mounted BFF -> command_executor -> Evolution owner FastAPI app
# ---------------------------------------------------------------------------

class _FakeHTTPResp:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture
def mounted_stack(tmp_path, monkeypatch):
    monkeypatch.setenv("PANTHEON_BFF_AUTH_STUB", "true")
    monkeypatch.setenv("PANTHEON_BFF_AUTH_MODE", "permissive")
    monkeypatch.setenv("PANTHEON_EVOLUTION_API_URL", "http://evolution.test")
    monkeypatch.setenv("EVOLUTION_AUTH_MODE", "token")
    monkeypatch.setenv("EVOLUTION_AUTH_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("EVOLUTION_AUTH_ALLOWED_TENANTS", TENANT)

    evo_store = evo_main.EvolutionDecisionStore(storage_path=str(tmp_path / "decisions.json"))
    evo_inbox = evo_main._EvolutionProposalInbox(tmp_path / "inbox.json")
    evo_outbox = evo_main.EvolutionDispatchOutbox(
        evo_main.build_dispatch_outbox_store(data_dir=str(tmp_path))
    )
    monkeypatch.setattr(evo_main, "store", evo_store)
    monkeypatch.setattr(evo_main, "proposal_inbox", evo_inbox)
    monkeypatch.setattr(evo_main, "dispatch_outbox", evo_outbox)
    owner = TestClient(evo_main.app)

    seen_http: list[Dict[str, Any]] = []
    fail_reads = {"enabled": False}

    def fake_urlopen(req, timeout=None):
        url = req.full_url
        method = req.get_method().upper()
        headers = dict(req.header_items())
        raw = req.data
        payload = json.loads(raw.decode("utf-8")) if raw else None
        path = "/" + url.split("://", 1)[1].split("/", 1)[1]
        seen_http.append({"method": method, "path": path, "headers": headers, "payload": payload})
        if method == "GET" and fail_reads["enabled"]:
            raise urllib.error.HTTPError(url, 503, "unavailable", hdrs=None, fp=io.BytesIO(b'{"detail":"down"}'))
        resp = owner.request(method, path, headers=headers, json=payload)
        if resp.status_code >= 400:
            raise urllib.error.HTTPError(
                url, resp.status_code, resp.reason_phrase, hdrs=None, fp=io.BytesIO(resp.content)
            )
        return _FakeHTTPResp(resp.status_code, resp.content)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    commands = CommandStore(str(tmp_path / "commands.jsonl"))

    def process_sync(command_id: str) -> None:
        record = commands.get_command(command_id)
        assert record is not None
        runtime_auth = pop_command_auth_context(command_id)
        status, result, error = execute_command_with_status(
            command_id,
            CommandType(record["type"]),
            dict(record.get("params") or {}),
            auth_token=runtime_auth.get("auth_token"),
            mfa_token=runtime_auth.get("mfa_token"),
        )
        commands.update_status(command_id, status, result=result, error=error)

    service = CommandAdapterService(
        command_store=commands,
        read_surface=None,
        extract_identity=extract_identity,
        bff_error=bff_error,
        utc_now_fn=utc_now,
        validators=pre.build_default_validators(),
        process_command_task=process_sync,
    )
    app = FastAPI()
    register_error_handlers(app)
    app.add_middleware(OwnerReadContextMiddleware)
    app.include_router(create_command_adapters_router(service=service))
    bff_client = TestClient(app, raise_server_exceptions=False)

    class _Stack:
        def __init__(self):
            self.bff = bff_client
            self.owner = owner
            self.commands = commands
            self.seen = seen_http
            self.fail_reads = fail_reads

        def propose(self, **overrides: Any) -> Dict[str, Any]:
            did = overrides.pop("decision_id", f"pool-publication-op-{uuid.uuid4().hex[:16]}")
            pid = overrides.pop("persona_id", f"{PERSONA_ID}-{uuid.uuid4().hex[:6]}")
            meta: Dict[str, Any] = {
                "operator_required": overrides.pop("operator_required", True),
                "paper_only": overrides.pop("paper_only", True),
                "decision_kind": overrides.pop("decision_kind", "pool_envelope_publication"),
                "consultation_decision_id": CONSULT_ID,
                "reason": "risk_panel_abstained",
            }
            if "extra_metadata" in overrides:
                meta.update(overrides.pop("extra_metadata"))
            body: Dict[str, Any] = {
                "decision_id": did,
                "tenant_id": TENANT,
                "target_type": overrides.pop("target_type", "persona"),
                "target_id": overrides.pop("target_id", pid),
                "target_version": "4",
                "action_type": overrides.pop("action_type", "flag_for_review"),
                "created_by_id": overrides.pop("created_by_id", "persona-svc"),
                "created_by_role": overrides.pop("created_by_role", "evolution_controller"),
                "persona_id": pid,
                "rationale": "Paper pool decision awaiting operator",
                "evidence_refs": [
                    {
                        "ref_type": "service_handoff",
                        "ref_id": "consult-req-e2e",
                        "storage_ref": {"owner": "consultation-svc", "kind": "envelope_publication_consultation"},
                    }
                ],
                "metadata": meta,
            }
            if "target_stage" in overrides:
                body["target_stage"] = overrides.pop("target_stage")
            r = self.owner.post(
                "/api/evolution/proposals",
                headers={"Authorization": f"Bearer {SERVICE_TOKEN}", "X-Tenant-Id": TENANT},
                json=body,
            )
            assert r.status_code == 201, r.text
            return r.json()

        def submit(
            self,
            did: str,
            *,
            token: str,
            approval_action: str = "approve",
            memo: Optional[str] = MEMO,
            audit_reason: str = MEMO,
            extra_params: Optional[Dict[str, Any]] = None,
        ):
            params: Dict[str, Any] = {
                "evolution_decision_id": did,
                "approval_action": approval_action,
            }
            if memo is not None:
                params["memo"] = memo
            if extra_params:
                params.update(extra_params)
            return self.bff.post(
                "/bff/v1/commands",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Idempotency-Key": str(uuid.uuid4()),
                    "X-Tenant-Id": TENANT,
                },
                json={
                    "command": "ApproveEvolutionDecision",
                    "target": {"type": "EvolutionDecision", "id": did},
                    "action": approval_action,
                    "params": params,
                    "audit_context": {"reason": audit_reason},
                },
            )

    return _Stack()


@pytest.mark.parametrize(
    "token,expected_role,decision_kind,action,expected_state",
    [
        (f"op-user:operator:{TENANT}", "operator", "pool_envelope_publication", "approve", "approved"),
        (f"apv-user:approver,governance_reviewer:{TENANT}", "approver", "trial_admission", "reject", "rejected"),
        (f"admin-user:admin,operator,approver,reviewer,risk_owner:{TENANT}", "operator", "pool_envelope_publication", "approve", "approved"),
    ],
)
def test_e2e_bff_one_step_paper_operator_decision_reaches_owner_and_reads_back(
    mounted_stack, token, expected_role, decision_kind, action, expected_state
):
    candidate = {"artifact_ref": "strat://gamma/v1", "checksum": "sha256:" + "c" * 64}
    proposed = mounted_stack.propose(
        decision_kind=decision_kind,
        extra_metadata={"candidate": candidate} if decision_kind == "trial_admission" else {},
    )
    did = proposed["decision_id"]

    resp = mounted_stack.submit(did, token=token, approval_action=action, memo=MEMO)
    assert resp.status_code == 202, resp.text
    cmd_id = resp.json()["data"]["command_id"]
    rec = mounted_stack.commands.get_command(cmd_id)
    assert rec["status"] == CommandStatus.EXECUTED.value, rec.get("error")
    assert rec["result"]["decision_state"] == expected_state
    assert rec["result"]["approval_decision_id"] is None

    # Confirm the Evolution owner route /paper-operator-decision was invoked with service auth.
    posts = [c for c in mounted_stack.seen if c["method"] == "POST"]
    assert len(posts) == 1
    assert posts[0]["path"] == f"/api/evolution/proposals/{did}/paper-operator-decision"
    assert posts[0]["payload"]["approval_action"] == action
    assert posts[0]["payload"]["actor_role"] == expected_role
    assert posts[0]["payload"]["memo"] == MEMO

    # Owner GET readback and persona pool_publish_port.read_operator_decision readback.
    def _owner_call(method, service, path, persona):
        r = mounted_stack.owner.get(
            path, headers={"Authorization": f"Bearer {SERVICE_TOKEN}", "X-Tenant-Id": TENANT}
        )
        assert r.status_code == 200, r.text
        return r.json()

    readback = read_operator_decision(
        _owner_call,
        lambda exc: False,
        {"tenant_id": TENANT, "persona_id": proposed["persona_id"]},
        did,
        CONSULT_ID,
        candidate=candidate if decision_kind == "trial_admission" else None,
    )
    assert readback is not None
    assert readback["decision_state"] == expected_state
    assert readback["note"] == MEMO
    assert readback["approval_decision_id"] is None
    if expected_state == "approved":
        assert readback["decision_state"] in OPERATOR_APPROVED
    else:
        assert readback["decision_state"] in OPERATOR_CLOSED

    owner_rec = _owner_call("GET", "evolution", f"/api/evolution/proposals/{did}", {})
    assert owner_rec["review_chain"][-1]["decision_mode"] == PAPER_OPERATOR_DECISION_MARKER
    assert owner_rec["review_chain"][-1]["actor_role"] == expected_role


def test_e2e_bff_refuses_in_scope_decision_without_memo(mounted_stack):
    proposed = mounted_stack.propose()
    did = proposed["decision_id"]
    token = f"op-user:operator:{TENANT}"

    # Empty audit_context.reason and no memo -> 400 VALIDATION_FAILED
    r1 = mounted_stack.submit(did, token=token, memo=None, audit_reason="")
    assert r1.status_code == 400, r1.text

    # Explicit blank memo param even when audit_context.reason is non-empty -> 422
    r2 = mounted_stack.submit(did, token=token, memo="   ", audit_reason="fallback")
    assert r2.status_code == 422, r2.text
    assert "PAPER_OPERATOR_MEMO_REQUIRED" in r2.text

    assert not [c for c in mounted_stack.seen if c["method"] == "POST"]
    owner_rec = mounted_stack.owner.get(
        f"/api/evolution/proposals/{did}",
        headers={"Authorization": f"Bearer {SERVICE_TOKEN}", "X-Tenant-Id": TENANT},
    ).json()
    assert owner_rec["decision_state"] == "proposed"


@pytest.mark.parametrize(
    "overrides",
    [
        {"paper_only": False},
        {"action_type": "freeze", "target_stage": "live"},
        {"decision_kind": "other_kind"},
        {"created_by_id": "evolution-controller"},
    ],
)
def test_e2e_bff_out_of_scope_decision_still_gets_approval_evidence_missing(mounted_stack, overrides):
    proposed = mounted_stack.propose(**overrides)
    did = proposed["decision_id"]
    token = f"apv-user:approver,operator:{TENANT}"

    resp = mounted_stack.submit(did, token=token, memo=MEMO)
    assert resp.status_code == 409, resp.text
    err = resp.json()["error"]
    assert err["code"] == "HUMAN_GATE_PENDING"
    assert err["details"]["reason"] == "APPROVAL_EVIDENCE_MISSING"
    assert not [c for c in mounted_stack.seen if c["method"] == "POST"]


def test_e2e_bff_owner_read_failure_fails_closed(mounted_stack):
    proposed = mounted_stack.propose()
    did = proposed["decision_id"]
    mounted_stack.fail_reads["enabled"] = True

    resp = mounted_stack.submit(did, token=f"apv-user:approver,operator:{TENANT}", memo=MEMO)
    assert resp.status_code == 409, resp.text
    assert resp.json()["error"]["details"]["reason"] == "APPROVAL_EVIDENCE_MISSING"
    assert not [c for c in mounted_stack.seen if c["method"] == "POST"]


def test_e2e_bff_second_decision_after_approve_is_refused(mounted_stack):
    proposed = mounted_stack.propose()
    did = proposed["decision_id"]
    token = f"apv-user:approver,operator:{TENANT}"

    first = mounted_stack.submit(did, token=token, approval_action="approve", memo=MEMO)
    assert first.status_code == 202, first.text
    second = mounted_stack.submit(did, token=token, approval_action="reject", memo="Try to flip")
    assert second.status_code == 409, second.text
    owner_rec = mounted_stack.owner.get(
        f"/api/evolution/proposals/{did}",
        headers={"Authorization": f"Bearer {SERVICE_TOKEN}", "X-Tenant-Id": TENANT},
    ).json()
    assert owner_rec["decision_state"] == "approved"
    assert len(owner_rec["review_chain"]) == 1


@pytest.mark.parametrize("token", [f"v:viewer:{TENANT}", f"r:reviewer:{TENANT}", f"a:admin:{TENANT}"])
def test_e2e_bff_unauthorized_roles_refused_with_403(mounted_stack, token: str):
    proposed = mounted_stack.propose()
    did = proposed["decision_id"]
    resp = mounted_stack.submit(did, token=token, memo=MEMO)
    assert resp.status_code == 403, resp.text
    assert not [c for c in mounted_stack.seen if c["method"] == "POST"]
