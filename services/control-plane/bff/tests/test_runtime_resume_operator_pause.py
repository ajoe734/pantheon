"""Paper resume of an operator pause needs confirm token and memo only (operator decision 2026-12-02).

Shapes are the hosted facts read 2026-12-02 on persona-d64835a203ce276b8fbb
(runtime rt-49c1c3d1, binding rb-23c9d71a91c5420dae77ca14eea9f988) and the
409 HUMAN_GATE_PENDING / APPROVAL_EVIDENCE_MISSING envelope this replaces.
"""
from __future__ import annotations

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
