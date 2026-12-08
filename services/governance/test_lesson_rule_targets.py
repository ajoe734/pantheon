"""Lesson-derived rule proposals are pending decision records that never act on their own."""
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
from pathlib import Path

import pytest

os.environ.setdefault("GOVERNANCE_DATA_DIR", tempfile.mkdtemp(prefix="lrt_gov_"))

from services.governance import main  # noqa: E402
from services.governance.models import ProposeApprovalRequest, TargetType  # noqa: E402

_path = Path(__file__).resolve().parents[1] / "control-plane" / "governance" / "approval_decision.py"
_spec = importlib.util.spec_from_file_location("approval_decision_lesson_targets_under_test", _path)
ad = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ad
_spec.loader.exec_module(ad)

TYPES = {"lesson_gate_check_proposal": "gate_check", "pool_policy_parameter_proposal": "pool_policy"}


def body(target_type, **over):
    data = {"expected_version": 0, "tenant_id": "t1", "owner_user_id": "persona-svc", "target_type": target_type,
            "target_id": "target-1", "target_version": "v1", "risk_level": "high", "persona_id": "p1",
            "subject": {"proposal_kind": TYPES[target_type], "lesson_ids": "l1,l2", "case_file_id": "casefile-x",
                        "proposal_digest": "d" * 64}}
    data.update(over)
    return ProposeApprovalRequest.model_validate(data)


@pytest.mark.parametrize("target_type", TYPES)
def test_target_types_exist_on_wire_and_platform_models(target_type):
    assert TargetType(target_type).value == target_type == ad.TargetType(target_type).value


@pytest.mark.parametrize("target_type", TYPES)
def test_valid_proposal_is_pending_and_not_decided_by_an_automated_gate(target_type):
    request = body(target_type)
    assert main.lesson_rule_proposal_errors(request) == []
    fields = request.model_dump(mode="json", exclude={"expected_version", "decision_id"})
    decision = ad.ApprovalDecision.create_proposed(decision_id="d1", **fields)
    assert not decision.validate()
    assert decision.decision_state.value == "proposed" and decision.decision is None
    with pytest.raises(ValueError):
        decision.accept_review("automated_gate", "bot")
    decision.accept_review("risk_owner", "operator-1")
    decision.decide("approved", "reviewed", actor_role="risk_owner", actor_id="operator-1")
    # a decision record only: nothing in it executes, sizes or limits anything
    assert set(decision.metadata) <= {"subject"}


@pytest.mark.parametrize("target_type", TYPES)
@pytest.mark.parametrize("missing", ["proposal_kind", "lesson_ids", "case_file_id", "proposal_digest"])
def test_missing_citation_fails_closed(target_type, missing):
    subject = dict(body(target_type).subject)
    subject.pop(missing)
    errors = main.lesson_rule_proposal_errors(body(target_type, subject=subject))
    assert any(missing in e for e in errors)


@pytest.mark.parametrize("target_type", TYPES)
def test_low_or_medium_risk_and_wrong_kind_are_refused(target_type):
    for risk in ("low", "medium"):
        assert any("risk_level" in e for e in main.lesson_rule_proposal_errors(body(target_type, risk_level=risk)))
    other = next(k for k in TYPES.values() if k != TYPES[target_type])
    subject = {**body(target_type).subject, "proposal_kind": other}
    assert any("proposal_kind" in e for e in main.lesson_rule_proposal_errors(body(target_type, subject=subject)))


def test_other_targets_are_unaffected():
    request = ProposeApprovalRequest.model_validate({
        "expected_version": 0, "tenant_id": "t1", "owner_user_id": "u", "target_type": "registry_entry",
        "target_id": "a", "target_version": "v1", "risk_level": "low"})
    assert main.lesson_rule_proposal_errors(request) == []
    assert main.tool_capability_request_proposal_errors(request) == []


def test_tool_capability_request_target_validation_and_human_authority():
    assert TargetType.TOOL_CAPABILITY_REQUEST.value == "tool_capability_request"
    assert ad.TargetType.TOOL_CAPABILITY_REQUEST.value == "tool_capability_request"
    digest = "c" * 64
    valid = ProposeApprovalRequest.model_validate({
        "expected_version": 0,
        "tenant_id": "t1",
        "owner_user_id": "persona-svc",
        "target_type": "tool_capability_request",
        "target_id": "tcr-1234567890abcdef12345678",
        "target_version": "1",
        "risk_level": "high",
        "persona_id": "p1",
        "proposal_id": "tcr-1234567890abcdef12345678",
        "proposal_revision": 1,
        "proposal_content_digest": digest,
        "subject": {
            "request_id": "tcr-1234567890abcdef12345678",
            "persona_id": "p1",
            "capability_gap_type": "source_or_entitlement_gap",
            "requested_operation": "corporate_events_read",
            "content_digest": digest,
            "run_purpose": "daily_cycle",
        },
    })
    assert main.tool_capability_request_proposal_errors(valid) == []
    fields = valid.model_dump(mode="json", exclude={"expected_version", "decision_id"})
    decision = ad.ApprovalDecision.create_proposed(decision_id="toolcap-1", **fields)
    assert decision.validate() == []
    assert decision.decision_state.value == "proposed" and decision.decision is None
    with pytest.raises(ValueError):
        decision.accept_review("automated_gate", "bot")
    decision.accept_review("risk_owner", "operator-1")
    decision.decide("approved", "scoped review complete", actor_role="risk_owner", actor_id="operator-1")

    # Low risk, unknown gap type, non-daily purpose, and digest mismatch fail closed.
    bad_low = valid.model_copy(update={"risk_level": "low"})
    assert any("risk_level" in e for e in main.tool_capability_request_proposal_errors(bad_low))
    bad_gap = valid.model_copy(update={"subject": {**valid.subject, "capability_gap_type": "unknown_gap"}})
    assert any("capability_gap_type" in e for e in main.tool_capability_request_proposal_errors(bad_gap))
    bad_purpose = valid.model_copy(update={"subject": {**valid.subject, "run_purpose": "consultation"}})
    assert any("run_purpose" in e for e in main.tool_capability_request_proposal_errors(bad_purpose))
    bad_digest = valid.model_copy(update={"subject": {**valid.subject, "content_digest": "f" * 64}})
    assert any("content_digest" in e for e in main.tool_capability_request_proposal_errors(bad_digest))


def test_tool_capability_grant_scope_separation_and_forbidden_surface():
    from services.governance import approval_targets

    digest = "a" * 64
    base_subject = {
        "request_id": "tcr-abc123",
        "persona_id": "p1",
        "capability_gap_type": "existing_tool_permission",
        "requested_operation": "tool_search",
        "content_digest": digest,
        "run_purpose": "daily_cycle",
        "read_write_behavior": "read_only",
        "data_classes": ["market_ohlcv"],
    }
    good_scope = {
        "decision_kind": "tool_use_grant",
        "tenant_id": "t1",
        "persona_id": "p1",
        "request_id": "tcr-abc123",
        "request_version": "1",
        "content_digest": digest,
        "run_purpose": "daily_cycle",
        "granted_tools": ["tool_search", "tool_describe"],
        "tool_version": "2026.7.1",
        "schema_digest": "sha256:" + "b" * 64,
        "server_id": "openclaw-gateway-core",
        "data_classes": ["market_ohlcv"],
        "read_write_behavior": "read_only",
    }
    assert approval_targets.grant_scope_errors(
        good_scope,
        subject=base_subject,
        tenant_id="t1",
        persona_id="p1",
        target_id="tcr-abc123",
        target_version="1",
        content_digest=digest,
    ) == []

    # Engineering / worker_activation / data_entitlement decisions cannot carry granted_tools.
    eng_subject = {**base_subject, "capability_gap_type": "adapter_gap"}
    assert approval_targets.grant_scope_errors(
        {**good_scope, "decision_kind": "engineering_approval", "granted_tools": []},
        subject=eng_subject,
        tenant_id="t1",
        persona_id="p1",
        target_id="tcr-abc123",
        target_version="1",
        content_digest=digest,
    ) == []
    assert any(
        "must be empty" in e
        for e in approval_targets.grant_scope_errors(
            {**good_scope, "decision_kind": "engineering_approval"},
            subject=eng_subject,
        )
    )
    assert any(
        "existing_tool_permission" in e
        for e in approval_targets.grant_scope_errors(good_scope, subject=eng_subject)
    )

    # Forbidden tools, unknown version/digest, scope widening, and mismatched persona/tenant fail closed.
    for bad_tool in ("exec", "shell_run", "place_order", "runtime_binding_write", "admin_secret"):
        errs = approval_targets.grant_scope_errors({**good_scope, "granted_tools": [bad_tool]}, subject=base_subject)
        assert any("forbidden capability" in e for e in errs)
    assert any(
        "cannot widen read_only" in e
        for e in approval_targets.grant_scope_errors(
            {**good_scope, "read_write_behavior": "staged_artifact_write"}, subject=base_subject
        )
    )
    assert any(
        "cannot widen beyond" in e
        for e in approval_targets.grant_scope_errors(
            {**good_scope, "data_classes": ["market_ohlcv", "private_secrets"]}, subject=base_subject
        )
    )
    assert any(
        "tool_version" in e
        for e in approval_targets.grant_scope_errors(
            {**good_scope, "tool_version": "unknown"}, subject=base_subject
        )
    )


def test_p3c_tool_replace_and_tool_revoke_grant_scope_contracts() -> None:
    """P3-C: tool_replace enforces pinned replacement identity & non-widening; tool_revoke forbids granted_tools."""
    from services.governance import approval_targets
    base_subject = {
        "request_id": "tcr-p3c-001",
        "persona_id": "persona-alpha",
        "capability_gap_type": "existing_tool_permission",
        "requested_operation": "replace quant_research_run_diagnostics v1 with pricing_run_analytics v2",
        "content_digest": "b" * 64,
        "run_purpose": "daily_cycle",
        "read_write_behavior": "read_only",
        "data_classes": ["market_ohlcv", "yield_curves"],
    }
    good_replace = {
        "decision_kind": "tool_replace",
        "tenant_id": "tenant-alpha",
        "persona_id": "persona-alpha",
        "request_id": "tcr-p3c-001",
        "request_version": "1",
        "content_digest": "b" * 64,
        "run_purpose": "daily_cycle",
        "granted_tools": ["pricing_run_analytics"],
        "tool_version": "2.0.0",
        "schema_digest": "sha256:" + ("c" * 64),
        "server_id": "pantheon-research-authority-mcp",
        "data_classes": ["market_ohlcv"],
        "read_write_behavior": "read_only",
        "replaces_tool": "quant_research_run_diagnostics",
        "replaces_version": "1.0.0",
        "replaces_decision_id": "dec-old-1",
        "canary_comparison_ref": "sha256:" + ("d" * 64),
    }
    assert approval_targets.grant_scope_errors(
        good_replace,
        subject=base_subject,
        tenant_id="tenant-alpha",
        persona_id="persona-alpha",
        target_id="tcr-p3c-001",
        target_version="1",
        content_digest="b" * 64,
    ) == []

    # Same tool & same version replacement is rejected as no-op.
    assert any(
        "must change" in e
        for e in approval_targets.grant_scope_errors(
            {
                **good_replace,
                "granted_tools": ["quant_research_run_diagnostics"],
                "tool_version": "1.0.0",
                "replaces_tool": "quant_research_run_diagnostics",
                "replaces_version": "1.0.0",
            },
            subject=base_subject,
        )
    )
    # Missing replaces_decision_id or unknown replaces_version rejected.
    assert any(
        "replaces_decision_id" in e
        for e in approval_targets.grant_scope_errors(
            {**good_replace, "replaces_decision_id": ""}, subject=base_subject
        )
    )
    assert any(
        "replaces_version" in e
        for e in approval_targets.grant_scope_errors(
            {**good_replace, "replaces_version": "unknown"}, subject=base_subject
        )
    )
    # Forbidden candidate tool rejected.
    assert any(
        "forbidden" in e
        for e in approval_targets.grant_scope_errors(
            {**good_replace, "granted_tools": ["broker_place_order"]}, subject=base_subject
        )
    )

    # tool_revoke MUST have empty granted_tools (zero permission amplification) and non-empty revoked_tools + target_decision_id.
    good_revoke = {
        "decision_kind": "tool_revoke",
        "tenant_id": "tenant-alpha",
        "persona_id": "persona-alpha",
        "request_id": "tcr-p3c-001",
        "request_version": "1",
        "content_digest": "b" * 64,
        "run_purpose": "daily_cycle",
        "granted_tools": [],
        "revoked_tools": ["quant_research_run_diagnostics"],
        "target_decision_id": "dec-old-1",
        "revocation_reason": "reliability_below_threshold",
    }
    assert approval_targets.grant_scope_errors(
        good_revoke,
        subject=base_subject,
        tenant_id="tenant-alpha",
        persona_id="persona-alpha",
        target_id="tcr-p3c-001",
        target_version="1",
        content_digest="b" * 64,
    ) == []
    assert any(
        "granted_tools must be empty" in e
        for e in approval_targets.grant_scope_errors(
            {**good_revoke, "granted_tools": ["pricing_run_analytics"]}, subject=base_subject
        )
    )
    assert any(
        "target_decision_id" in e
        for e in approval_targets.grant_scope_errors(
            {**good_revoke, "target_decision_id": ""}, subject=base_subject
        )
    )


def test_r3_strict_brokered_tool_allowlist_capability_binding_and_engineering_scope_allowlist() -> None:
    """R3: strict brokered-tool allowlist blocks OpenClaw admin/remote tools, binds grants to requested capability, and enforces DEV-A scope allowlist."""
    from services.governance import approval_targets

    digest = "c" * 64
    base_subject = {
        "request_id": "tcr-r3-001",
        "persona_id": "persona-alpha",
        "capability_gap_type": "existing_tool_permission",
        "requested_operation": "tool_search",
        "content_digest": digest,
        "run_purpose": "daily_cycle",
        "read_write_behavior": "read_only",
        "data_classes": ["market_ohlcv"],
    }
    base_scope = {
        "decision_kind": "tool_use_grant",
        "tenant_id": "tenant-alpha",
        "persona_id": "persona-alpha",
        "request_id": "tcr-r3-001",
        "request_version": "1",
        "content_digest": digest,
        "run_purpose": "daily_cycle",
        "granted_tools": ["tool_search"],
        "tool_version": "2026.7.1",
        "schema_digest": "sha256:" + ("e" * 64),
        "server_id": "openclaw-gateway-core",
        "data_classes": ["market_ohlcv"],
        "read_write_behavior": "read_only",
    }
    assert approval_targets.grant_scope_errors(base_scope, subject=base_subject) == []

    # OpenClaw admin/remote/group tools and arbitrary unregistered names MUST be rejected fail-closed.
    for admin_or_unknown in (
        "gateway",
        "nodes",
        "message",
        "sessions_send",
        "canvas",
        "group:*",
        "group:runtime",
        "group:nodes",
        "group:messaging",
        "*",
        "corporate_events_read",
        "custom_unregistered_tool",
    ):
        assert approval_targets.is_allowed_grant_tool(admin_or_unknown) is False
        errs = approval_targets.grant_scope_errors(
            {**base_scope, "granted_tools": [admin_or_unknown]},
            subject=base_subject,
        )
        assert any("forbidden capability" in e for e in errs), (admin_or_unknown, errs)

    # Granted tools MUST bind strictly to the requested capability (unrelated allowlisted tools rejected!).
    for unrelated_tool in (
        "market_data_get_snapshot",
        "pricing_run_analytics",
        "research_run_backtest",
        "quant_research_run_diagnostics",
        "sessions_spawn",
        "read_action_evidence_segment",
    ):
        assert approval_targets.is_allowed_grant_tool(unrelated_tool) is True
        errs = approval_targets.grant_scope_errors(
            {**base_scope, "granted_tools": [unrelated_tool]},
            subject=base_subject,
        )
        assert any("does not match requested capability" in e for e in errs), (unrelated_tool, errs)

    # Matching requested capability passes for each allowlisted research/evidence tool.
    for tool_id in (
        "read_action_evidence_segment",
        "market_data_get_snapshot",
        "quant_research_run_diagnostics",
        "research_run_backtest",
        "pricing_run_analytics",
    ):
        subj = {**base_subject, "requested_operation": tool_id}
        assert approval_targets.grant_scope_errors(
            {**base_scope, "granted_tools": [tool_id]},
            subject=subj,
        ) == []

    # DEV-A strict path allowlist blocks governance/tooling/deploy/archive/persona/broker/compose paths.
    for blocked in (
        "scripts/ai_status.py",
        "scripts/human-ops-status.sh",
        "scripts/deploy_nonprod_vm.sh",
        "ai-task-archive/",
        "ai-task-archive/tasks/T1.json",
        "services/persona/",
        "services/persona/write_owner.py",
        "services/openclaw-gateway-adapter/persona_tool_broker.py",
        "persona_tool_broker.py",
        "docker-compose.yml",
        "docs/operations/problem-register.md",
    ):
        assert approval_targets.is_forbidden_engineering_scope_path(blocked) is True, blocked
    for allowed in (
        "services/research-worker-gateway/",
        "services/research-worker-gateway/main.py",
        "services/research/adapters/",
        "services/research/adapters/statsmodels_adapter.py",
        "services/source_ingestion/",
        "docs/deployment/evidence/PERSONA-TOOL-GAP-ABC123-V1/evidence.json",
    ):
        assert approval_targets.is_forbidden_engineering_scope_path(allowed) is False, allowed
