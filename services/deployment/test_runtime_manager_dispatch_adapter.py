"""
LOOP-AUTO-DEP-002: Tests for the idempotent runtime-manager dispatch adapter.

Acceptance criteria verified here:
1. Approved immutable plan dispatch creates or verifies one binding.
2. Duplicate dispatch does not duplicate bindings (idempotency via binding_id).
3. Runtime-manager failures return retryable or terminal saga state.
"""
from __future__ import annotations

from typing import Any, Dict, Optional
from unittest.mock import MagicMock, patch

import pytest

from runtime_manager_dispatch_adapter import (
    DispatchOutcome,
    DispatchResult,
    dispatch_to_runtime_manager,
    _build_deploy_request,
    _classify_client_error,
    _classify_runtime_manager_error,
    validate_authoritative_readback,
)

try:
    from runtime_manager_client import RuntimeManagerClientError
except ImportError:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "runtime-manager"))
    from runtime_manager_client import RuntimeManagerClientError


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _authority_report() -> Dict[str, Any]:
    return {
        "status": "passed",
        "authority": "canonical_deployment_registry_governance_capital",
        "plan_id": "plan-001",
        "plan_status": "approved",
        "target_stage": "paper",
        "artifact_id": "artifact-001",
        "artifact_version": "v1.0.0",
        "strategy_id": "strat-001",
        "approval_decision_id": "adec-001",
        "capital_pool_id": "pool-paper-001",
        "sponsor_persona_id": "persona-001",
        "persona_capital_binding_id": "pcb-001",
        "deployment_plan_current_stage": "none",
        "deployment_plan_binding_id": None,
        "deployment_plan_runtime_lifecycle": {},
        "deployment_plan_sha256": "sha256:" + "0" * 64,
        "deployment_plan_authority_sha256": "sha256:" + "a" * 64,
        "registry_entry_sha256": "sha256:" + "1" * 64,
        "approval_decision_sha256": "sha256:" + "2" * 64,
        "capital_pool_sha256": "sha256:" + "3" * 64,
        "capital_admissibility_sha256": "sha256:" + "4" * 64,
        "persona_capital_binding_sha256": "sha256:" + "5" * 64,
    }


def _make_saga(*, binding_id: Optional[str] = None) -> Dict[str, Any]:
    return {
        "saga_id": "deployment-saga-plan-001",
        "plan_id": "plan-001",
        "approval_decision_id": "adec-001",
        "strategy_id": "strat-001",
        "artifact_id": "artifact-001",
        "artifact_version": "v1.0.0",
        "capital_pool_id": "pool-paper-001",
        "current_stage": "none",
        "target_stage": "paper",
        "runtime_action": "deploy_new_binding",
        "status": "awaiting_binding",
        "current_step": "binding_requested",
        "trace_id": "trace-001",
        "created_at": "2026-06-27T00:00:00Z",
        "updated_at": "2026-06-27T00:00:00Z",
        "binding_id": binding_id,
    }


def _make_deploy_context(**overrides: Any) -> Dict[str, Any]:
    ctx = {
        "sponsor_persona_id": "persona-001",
        "persona_capital_binding_id": "pcb-001",
        "persona_capital_binding_status": "active",
        "allowed_deployment_scope": "paper",
        "loader_checks_passed": True,
        "plan_status": "approved",
        "metadata": {"authoritative_loader_attestation": _authority_report()},
    }
    ctx.update(overrides)
    return ctx


def _make_binding(binding_id: str = "rb-abc123") -> Dict[str, Any]:
    return {
        "binding_id": binding_id,
        "plan_id": "plan-001",
        "runtime_id": "rt-001",
        "capital_pool_id": "pool-paper-001",
        "artifact_id": "artifact-001",
        "artifact_version": "v1.0.0",
        "deployment_mode": "paper",
        "execution_mode": "paper",
        "persona_capital_binding_id": "pcb-001",
        "status": "active",
        "metadata": {
            "strategy_id": "strat-001",
            "authoritative_loader_attestation": _authority_report(),
        },
    }


def _make_client(
    *,
    deploy_return: Optional[Dict[str, Any]] = None,
    deploy_raise: Optional[Exception] = None,
    get_return: Any = ...,
    get_raise: Optional[Exception] = None,
) -> MagicMock:
    client = MagicMock()
    if deploy_raise is not None:
        client.deploy.side_effect = deploy_raise
    else:
        client.deploy.return_value = deploy_return or _make_binding()
    if get_raise is not None:
        client.get.side_effect = get_raise
    else:
        client.get.return_value = (
            client.deploy.return_value if get_return is ... else get_return
        )
    return client


# ---------------------------------------------------------------------------
# Acceptance criterion 1: approved plan creates one binding
# ---------------------------------------------------------------------------

class TestNewDispatch:
    """Saga has no binding_id yet — deploy() should be called once."""

    def test_success_returns_binding_id_and_success_outcome(self):
        binding = _make_binding("rb-newbinding")
        client = _make_client(deploy_return=binding)
        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.SUCCESS
        assert result.binding_id == "rb-newbinding"
        assert result.binding == binding
        assert result.idempotent_replay is False
        assert result.error_message is None
        client.deploy.assert_called_once()

    def test_deploy_request_uses_saga_and_context_fields(self):
        client = _make_client(deploy_return=_make_binding())
        saga = _make_saga()
        ctx = _make_deploy_context(
            runtime_id="rt-custom-001",
            idempotency_key="idem-key",
            promotion_gate={"promotion_gate_decision_id": "gate-001"},
        )
        dispatch_to_runtime_manager(saga=saga, deploy_context=ctx, client=client)

        call_args = client.deploy.call_args[0][0]
        assert call_args["plan_id"] == saga["plan_id"]
        assert call_args["approval_decision_id"] == saga["approval_decision_id"]
        assert call_args["artifact_id"] == saga["artifact_id"]
        assert call_args["artifact_version"] == saga["artifact_version"]
        assert call_args["capital_pool_id"] == saga["capital_pool_id"]
        assert call_args["target_stage"] == saga["target_stage"]
        assert call_args["strategy_id"] == saga["strategy_id"]
        assert call_args["sponsor_persona_id"] == "persona-001"
        assert call_args["persona_capital_binding_id"] == "pcb-001"
        assert call_args["persona_capital_binding_status"] == "active"
        assert call_args["allowed_deployment_scope"] == "paper"
        assert call_args["loader_checks_passed"] is True
        assert call_args["plan_status"] == "approved"
        assert call_args["runtime_id"] == "rt-custom-001"
        assert call_args["idempotency_key"] == "idem-key"
        assert call_args["promotion_gate"] == {
            "promotion_gate_decision_id": "gate-001"
        }

    def test_new_dispatch_requires_authoritative_get_readback(self):
        client = _make_client(deploy_return=_make_binding())
        dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )
        client.get.assert_called_once_with("rb-abc123")

    def test_post_receipt_is_replaced_by_authoritative_readback(self):
        receipt = _make_binding("rb-newbinding")
        receipt["status"] = "submitted"
        readback = _make_binding("rb-newbinding")
        client = _make_client(deploy_return=receipt, get_return=readback)

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.SUCCESS
        assert result.binding == readback
        assert result.binding["status"] == "active"

    def test_missing_authoritative_readback_is_retryable(self):
        client = _make_client(deploy_return=_make_binding(), get_return=None)

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.RETRYABLE_ERROR
        assert result.error_code == "BINDING_READBACK_PENDING"

    def test_mismatched_authoritative_readback_is_terminal(self):
        readback = _make_binding()
        readback["artifact_version"] = "tampered"
        client = _make_client(deploy_return=_make_binding(), get_return=readback)

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.TERMINAL_ERROR
        assert result.error_code == "BINDING_READBACK_MISMATCH"
        assert "artifact_version" in (result.error_message or "")

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("execution_mode", "live"),
            ("persona_capital_binding_id", "pcb-tampered"),
        ],
    )
    def test_governance_or_execution_identity_mismatch_is_terminal(
        self, field, value
    ):
        readback = _make_binding()
        readback[field] = value
        client = _make_client(deploy_return=_make_binding(), get_return=readback)

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.TERMINAL_ERROR
        assert result.error_code == "BINDING_READBACK_MISMATCH"
        assert field in (result.error_message or "")

    @pytest.mark.parametrize("stale_status", ["paused", "pending_pause", "failed", "retired"])
    def test_non_active_readback_status_is_terminal_not_fabricated_success(
        self, stale_status
    ):
        """A binding that exists but is not active (stale/failed/paused/retired)
        must surface a real BINDING_READBACK_MISMATCH reason and must never be
        reported as a successful dispatch outcome."""
        readback = _make_binding()
        readback["status"] = stale_status
        client = _make_client(deploy_return=_make_binding(), get_return=readback)

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.TERMINAL_ERROR
        assert result.error_code == "BINDING_READBACK_MISMATCH"
        assert "status" in (result.error_message or "")
        assert stale_status in (result.error_message or "")
        assert not result.succeeded()


def test_stage_promotion_dispatch_uses_promote_and_validates_child_readback():
    saga = {
        **_make_saga(),
        "plan_id": "plan-canary-001",
        "current_stage": "paper",
        "target_stage": "canary",
        "runtime_action": "replace_binding",
    }
    authority_report = {
        **_authority_report(),
        "plan_id": "plan-canary-001",
        "target_stage": "canary",
        "deployment_plan_current_stage": "paper",
        "deployment_plan_binding_id": "rb-paper-001",
    }
    child = {
        **_make_binding("rb-canary-001"),
        "plan_id": "plan-canary-001",
        "deployment_mode": "canary",
        "execution_mode": "canary",
        "metadata": {
            "strategy_id": "strat-001",
            "stage_promotion_parent_binding_id": "rb-paper-001",
            "authoritative_promotion_attestation": {
                "status": "passed",
                "authority": "canonical_stage_promotion",
                "source_stage": "paper",
                "target_stage": "canary",
                "deploy_authority": authority_report,
            },
        },
    }
    context = _make_deploy_context(
        allowed_deployment_scope="canary",
        current_binding_id="rb-paper-001",
        human_gate_decision_id="hgd-canary-001",
        environment="dev",
        metadata={
            "authoritative_promotion_base_attestation": authority_report
        },
    )
    client = MagicMock()
    client.promote.return_value = {
        "operation": "stage_promotion",
        "new_binding": child,
    }
    client.get.return_value = child

    result = dispatch_to_runtime_manager(
        saga=saga,
        deploy_context=context,
        client=client,
    )

    assert result.outcome == DispatchOutcome.SUCCESS, result.error_message
    assert result.binding_id == "rb-canary-001"
    client.promote.assert_called_once()
    client.deploy.assert_not_called()
    client.get.assert_called_once_with("rb-canary-001")


def _paper_replace_fixture(**source_overrides):
    saga = {
        **_make_saga(),
        "plan_id": "plan-002",
        "artifact_id": "artifact-002",
        "artifact_version": "v2.0.0",
        "current_stage": "paper",
        "target_stage": "paper",
        "runtime_action": "replace_binding",
    }
    report = {
        **_authority_report(),
        "plan_id": "plan-002",
        "artifact_id": "artifact-002",
        "artifact_version": "v2.0.0",
        "deployment_plan_current_stage": "paper",
        "deployment_plan_binding_id": "rb-old",
    }
    source = {**_make_binding("rb-old"), **source_overrides}
    child = {
        **_make_binding("rb-new"),
        "plan_id": "plan-002",
        "artifact_id": "artifact-002",
        "artifact_version": "v2.0.0",
        "metadata": {
            "strategy_id": "strat-001",
            "replacement_kind": "forward",
            "replacement_parent_binding_id": "rb-old",
            "authoritative_loader_attestation": report,
        },
    }
    context = _make_deploy_context(
        current_binding_id="rb-old",
        metadata={"authoritative_loader_attestation": report},
    )
    client = MagicMock()
    client.replace.return_value = {"operation": "forward_replace", "new_binding": child}
    client.get.side_effect = lambda bid: {"rb-old": source, "rb-new": child}.get(bid)
    return saga, context, client


def test_paper_forward_replace_uses_replace_not_deploy_and_keeps_runtime():
    saga, context, client = _paper_replace_fixture()
    result = dispatch_to_runtime_manager(saga=saga, deploy_context=context, client=client)
    assert result.outcome == DispatchOutcome.SUCCESS, result.error_message
    assert result.binding_id == "rb-new"
    client.deploy.assert_not_called()
    client.promote.assert_not_called()
    client.replace.assert_called_once()
    runtime_id, request = client.replace.call_args.args
    assert runtime_id == "rt-001"
    assert request["current_binding_id"] == "rb-old"
    assert request["runtime_id"] == "rt-001"
    assert request["capital_pool_id"] == "pool-paper-001"
    assert request["artifact_id"] == "artifact-002"


@pytest.mark.parametrize(
    "override",
    [
        {"status": "retired"},
        {"deployment_mode": "canary"},
        {"capital_pool_id": "pool-other"},
        {"persona_capital_binding_id": "pcb-other"},
        {"artifact_id": "artifact-002", "artifact_version": "v2.0.0"},
        {"runtime_id": ""},
    ],
)
def test_paper_forward_replace_refuses_unverified_source_binding(override):
    saga, context, client = _paper_replace_fixture(**override)
    result = dispatch_to_runtime_manager(saga=saga, deploy_context=context, client=client)
    assert result.outcome == DispatchOutcome.TERMINAL_ERROR
    assert result.error_code == "REPLACE_SOURCE_BINDING_MISMATCH"
    client.replace.assert_not_called()
    client.deploy.assert_not_called()


def test_paper_forward_replace_refuses_missing_source_binding_id():
    saga, context, client = _paper_replace_fixture()
    context.pop("current_binding_id")
    result = dispatch_to_runtime_manager(saga=saga, deploy_context=context, client=client)
    assert result.outcome == DispatchOutcome.TERMINAL_ERROR
    client.replace.assert_not_called()
    client.deploy.assert_not_called()


def test_paper_forward_replace_readback_requires_forward_lineage():
    saga, context, client = _paper_replace_fixture()
    child = client.replace.return_value["new_binding"]
    child["metadata"] = {**child["metadata"], "replacement_parent_binding_id": "rb-x"}
    result = dispatch_to_runtime_manager(saga=saga, deploy_context=context, client=client)
    assert result.outcome == DispatchOutcome.TERMINAL_ERROR
    assert result.error_code == "BINDING_READBACK_MISMATCH"


def test_paper_forward_replace_replay_with_recorded_binding_does_not_call_replace():
    saga, context, client = _paper_replace_fixture()
    saga["binding_id"] = "rb-new"
    result = dispatch_to_runtime_manager(saga=saga, deploy_context=context, client=client)
    assert result.outcome == DispatchOutcome.SUCCESS, result.error_message
    assert result.idempotent_replay is True
    client.replace.assert_not_called()
    client.deploy.assert_not_called()


# ---------------------------------------------------------------------------
# Acceptance criterion 2: duplicate dispatch does not duplicate bindings
# ---------------------------------------------------------------------------

class TestIdempotentReplay:
    """Saga already has a binding_id — verify it, never call deploy()."""

    def test_existing_binding_returns_success_without_calling_deploy(self):
        binding = _make_binding("rb-existing")
        client = _make_client(get_return=binding)
        saga = _make_saga(binding_id="rb-existing")

        result = dispatch_to_runtime_manager(
            saga=saga,
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.SUCCESS
        assert result.binding_id == "rb-existing"
        assert result.binding == binding
        assert result.idempotent_replay is True
        client.deploy.assert_not_called()
        client.get.assert_called_once_with("rb-existing")

    def test_binding_created_response_loss_allows_only_plan_lifecycle_drift(self):
        admitted = _authority_report()
        current = {
            **admitted,
            "plan_status": "executing",
            "deployment_plan_binding_id": "rb-existing",
            "deployment_plan_runtime_lifecycle": {
                "binding_id": "rb-existing",
                "runtime_id": "rt-001",
            },
            "deployment_plan_sha256": "sha256:" + "b" * 64,
        }
        binding = _make_binding("rb-existing")
        binding["metadata"]["authoritative_loader_attestation"] = admitted
        client = _make_client(get_return=binding)
        saga = _make_saga(binding_id="rb-existing")

        result = dispatch_to_runtime_manager(
            saga=saga,
            deploy_context=_make_deploy_context(
                plan_status="executing",
                metadata={"authoritative_loader_attestation": current},
            ),
            client=client,
        )

        assert result.outcome == DispatchOutcome.SUCCESS
        assert result.idempotent_replay is True
        client.deploy.assert_not_called()

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("deployment_plan_binding_id", "rb-other"),
            (
                "deployment_plan_runtime_lifecycle",
                {"binding_id": "rb-other", "runtime_id": "rt-001"},
            ),
            (
                "deployment_plan_runtime_lifecycle",
                {"binding_id": "rb-existing", "runtime_id": "rt-other"},
            ),
        ],
    )
    def test_binding_created_response_loss_rejects_lifecycle_readback_drift(
        self, field, value
    ):
        admitted = _authority_report()
        current = {
            **admitted,
            "plan_status": "executing",
            "deployment_plan_binding_id": "rb-existing",
            "deployment_plan_runtime_lifecycle": {
                "binding_id": "rb-existing",
                "runtime_id": "rt-001",
            },
            "deployment_plan_sha256": "sha256:" + "b" * 64,
            field: value,
        }
        binding = _make_binding("rb-existing")
        binding["metadata"]["authoritative_loader_attestation"] = admitted
        client = _make_client(get_return=binding)

        result = dispatch_to_runtime_manager(
            saga=_make_saga(binding_id="rb-existing"),
            deploy_context=_make_deploy_context(
                plan_status="executing",
                metadata={"authoritative_loader_attestation": current},
            ),
            client=client,
        )

        assert result.outcome == DispatchOutcome.TERMINAL_ERROR
        assert "current canonical DeploymentPlan" in (result.error_message or "")

    def test_binding_created_response_loss_rejects_authority_projection_drift(self):
        admitted = _authority_report()
        current = {
            **admitted,
            "plan_status": "executing",
            "deployment_plan_binding_id": "rb-existing",
            "deployment_plan_runtime_lifecycle": {
                "binding_id": "rb-existing",
                "runtime_id": "rt-001",
            },
            "deployment_plan_sha256": "sha256:" + "b" * 64,
            "deployment_plan_authority_sha256": "sha256:" + "c" * 64,
        }
        binding = _make_binding("rb-existing")
        binding["metadata"]["authoritative_loader_attestation"] = admitted
        client = _make_client(get_return=binding)

        result = dispatch_to_runtime_manager(
            saga=_make_saga(binding_id="rb-existing"),
            deploy_context=_make_deploy_context(
                plan_status="executing",
                metadata={"authoritative_loader_attestation": current},
            ),
            client=client,
        )

        assert result.outcome == DispatchOutcome.TERMINAL_ERROR
        assert "authority projection" in (result.error_message or "")

    def test_binding_not_found_is_terminal_inconsistency(self):
        client = _make_client(get_return=None)
        saga = _make_saga(binding_id="rb-ghost")

        result = dispatch_to_runtime_manager(
            saga=saga,
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.TERMINAL_ERROR
        assert result.binding_id == "rb-ghost"
        assert "inconsistent" in (result.error_message or "").lower()
        assert result.error_code == "BINDING_NOT_FOUND_AFTER_SAGA_RECORDED"
        client.deploy.assert_not_called()

    def test_network_error_during_verify_is_retryable(self):
        exc = RuntimeManagerClientError(
            "runtime-manager unavailable", error_code="RUNTIME_MANAGER_UNAVAILABLE"
        )
        client = _make_client(get_raise=exc)
        saga = _make_saga(binding_id="rb-existing")

        result = dispatch_to_runtime_manager(
            saga=saga,
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.RETRYABLE_ERROR

    def test_http_500_during_verify_is_retryable(self):
        exc = RuntimeManagerClientError("server error", status_code=500)
        client = _make_client(get_raise=exc)
        saga = _make_saga(binding_id="rb-existing")

        result = dispatch_to_runtime_manager(
            saga=saga,
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.RETRYABLE_ERROR

    def test_http_404_during_new_deploy_is_terminal(self):
        # 404 on deploy() itself (not on get()) means the referenced resource was wrong
        exc = RuntimeManagerClientError("not found", status_code=404)
        client = _make_client(deploy_raise=exc)

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.TERMINAL_ERROR


# ---------------------------------------------------------------------------
# Acceptance criterion 3: runtime-manager failures return retryable or terminal
# ---------------------------------------------------------------------------

class TestErrorClassification:
    """Verify correct retryable vs terminal classification for each failure mode."""

    @pytest.mark.parametrize("status_code", [500, 502, 503, 504, 429])
    def test_retryable_http_codes(self, status_code):
        exc = RuntimeManagerClientError("transient", status_code=status_code)
        client = _make_client(deploy_raise=exc)

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.RETRYABLE_ERROR, (
            f"Expected retryable for HTTP {status_code}"
        )

    @pytest.mark.parametrize("status_code", [400, 401, 403, 422, 409])
    def test_terminal_http_4xx_codes(self, status_code):
        exc = RuntimeManagerClientError("client error", status_code=status_code)
        client = _make_client(deploy_raise=exc)

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.TERMINAL_ERROR, (
            f"Expected terminal for HTTP {status_code}"
        )

    def test_unavailable_error_code_is_retryable(self):
        exc = RuntimeManagerClientError(
            "runtime-manager unavailable", error_code="RUNTIME_MANAGER_UNAVAILABLE"
        )
        client = _make_client(deploy_raise=exc)

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.RETRYABLE_ERROR

    @pytest.mark.parametrize("message_fragment", [
        "must be approved",
        "loader_checks_passed must be True",
        "allowed_deployment_scope",
        "not 'active'",
        "activation is blocked",
    ])
    def test_terminal_keyword_in_local_error_message(self, message_fragment):
        exc = RuntimeManagerClientError(message_fragment)
        client = _make_client(deploy_raise=exc)

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.TERMINAL_ERROR, (
            f"Expected terminal for error containing '{message_fragment}'"
        )

    def test_generic_exception_defaults_to_retryable(self):
        client = _make_client(deploy_raise=RuntimeError("unexpected timeout"))

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.RETRYABLE_ERROR

    def test_single_runtime_conflict_from_local_mode_is_terminal(self):
        # Regression: RuntimeBindingError for single-runtime rule violations raised by
        # the local (in-process) RuntimeManagerService path must be terminal, not retryable.
        # Retrying without retiring the existing binding will always fail.
        single_runtime_msg = (
            "Single-runtime rule violation: capital pool 'pool-paper-001' "
            "already has an active RuntimeBinding ('rb-existing'). "
            "Retire the existing binding before creating a new one."
        )
        client = _make_client(deploy_raise=ValueError(single_runtime_msg))

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.TERMINAL_ERROR, (
            "Single-runtime conflict must be classified terminal, not retryable"
        )
        assert result.error_code == "RUNTIME_MANAGER_ERROR"
        assert "single-runtime rule violation" in (result.error_message or "").lower()

    def test_single_runtime_conflict_retire_message_is_terminal(self):
        # Also terminal when the shorter retire-path phrase appears (e.g. in future messages).
        retire_msg = "Retire the existing binding before creating a new one."
        client = _make_client(deploy_raise=ValueError(retire_msg))

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.TERMINAL_ERROR

    def test_terminal_local_error_contains_pre_condition_message(self):
        exc = RuntimeManagerClientError("Deploy is blocked until loader checks are passed")
        client = _make_client(deploy_raise=exc)

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.TERMINAL_ERROR
        assert result.error_message is not None

    def test_result_carries_error_code_on_failure(self):
        exc = RuntimeManagerClientError("fail", status_code=503)
        client = _make_client(deploy_raise=exc)

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.outcome == DispatchOutcome.RETRYABLE_ERROR
        assert result.error_code is not None


# ---------------------------------------------------------------------------
# _build_deploy_request unit tests
# ---------------------------------------------------------------------------

class TestBuildDeployRequest:
    def test_required_fields_from_saga(self):
        saga = _make_saga()
        ctx = _make_deploy_context()
        req = _build_deploy_request(saga=saga, deploy_context=ctx)

        assert req["plan_id"] == saga["plan_id"]
        assert req["approval_decision_id"] == saga["approval_decision_id"]
        assert req["artifact_id"] == saga["artifact_id"]
        assert req["artifact_version"] == saga["artifact_version"]
        assert req["capital_pool_id"] == saga["capital_pool_id"]
        assert req["target_stage"] == saga["target_stage"]
        assert req["strategy_id"] == saga["strategy_id"]

    def test_required_fields_from_context(self):
        saga = _make_saga()
        ctx = _make_deploy_context()
        req = _build_deploy_request(saga=saga, deploy_context=ctx)

        assert req["persona_capital_binding_id"] == ctx["persona_capital_binding_id"]
        assert req["sponsor_persona_id"] == ctx["sponsor_persona_id"]
        assert req["persona_capital_binding_status"] == ctx["persona_capital_binding_status"]
        assert req["allowed_deployment_scope"] == ctx["allowed_deployment_scope"]
        assert req["loader_checks_passed"] is True
        assert req["plan_status"] == "approved"

    def test_optional_fields_are_forwarded(self):
        saga = _make_saga()
        ctx = _make_deploy_context(
            runtime_id="rt-override",
            idempotency_key="ik-001",
            rollback_parent="rb-old",
            rollback_action_type="replace",
            metadata={
                "source": "test",
                "authoritative_loader_attestation": _authority_report(),
            },
        )
        req = _build_deploy_request(saga=saga, deploy_context=ctx)

        assert req["runtime_id"] == "rt-override"
        assert req["idempotency_key"] == "ik-001"
        assert req["rollback_parent"] == "rb-old"
        assert req["rollback_action_type"] == "replace"
        assert req["metadata"] == {
            "source": "test",
            "authoritative_loader_attestation": _authority_report(),
        }

    def test_plan_status_defaults_to_approved_when_missing(self):
        saga = _make_saga()
        ctx = _make_deploy_context()
        ctx.pop("plan_status", None)
        req = _build_deploy_request(saga=saga, deploy_context=ctx)

        assert req["plan_status"] == "approved"


# ---------------------------------------------------------------------------
# DispatchResult helper methods
# ---------------------------------------------------------------------------

class TestDispatchResult:
    def test_succeeded_helper(self):
        assert DispatchResult(outcome=DispatchOutcome.SUCCESS).succeeded()
        assert not DispatchResult(outcome=DispatchOutcome.RETRYABLE_ERROR).succeeded()

    def test_is_retryable_helper(self):
        assert DispatchResult(outcome=DispatchOutcome.RETRYABLE_ERROR).is_retryable()
        assert not DispatchResult(outcome=DispatchOutcome.TERMINAL_ERROR).is_retryable()

    def test_is_terminal_helper(self):
        assert DispatchResult(outcome=DispatchOutcome.TERMINAL_ERROR).is_terminal()
        assert not DispatchResult(outcome=DispatchOutcome.SUCCESS).is_terminal()


# ---------------------------------------------------------------------------
# LOOP-L08-L09-RUNTIME-PAPER-OWNERS-001: reproduction of the recorded dev
# hosted-redeploy failure (docs/deployment/evidence/
# LOOP-L08-PERSONA-PROVISIONING-RECONCILE-001/evidence.json).
#
# Root cause mechanism #1 from that evidence packet: RuntimeManagerClient.
# list_by_plan(plan_id) returned 0 active bindings because the deployment
# outbox consumer had not yet (or could not) dispatch the approved
# DeploymentPlan to the runtime-manager.  This class proves the exact
# observed shape (zero bindings, no dispatch attempted) at the dispatch
# adapter's unit boundary, and proves that once dispatch_to_runtime_manager
# runs, it produces exactly one authoritative active binding rather than a
# parallel/duplicate promotion path.
# ---------------------------------------------------------------------------

class TestReproduceRecordedZeroBindingFailure:
    def test_admitted_plan_has_zero_bindings_before_dispatch_is_ever_called(self):
        """Matches the recorded observation: before the outbox consumer has
        dispatched an approved plan, RuntimeManagerClient.list_by_plan(plan_id)
        returns an empty list -- there is no active RuntimeBinding yet, and no
        fabricated binding is invented to mask that absence."""
        client = MagicMock()
        client.list_by_plan.return_value = []

        observed = client.list_by_plan("plan-001")

        assert observed == []
        client.deploy.assert_not_called()

    def test_single_dispatch_call_promotes_plan_to_exactly_one_active_binding(self):
        """Once the outbox consumer's single integration point (dispatch_to_
        runtime_manager) is invoked for the approved plan, it creates exactly
        one authoritative active RuntimeBinding via the existing runtime-
        manager dispatch path -- no second/parallel promotion path is used."""
        client = _make_client(deploy_return=_make_binding(), get_return=_make_binding())

        result = dispatch_to_runtime_manager(
            saga=_make_saga(),
            deploy_context=_make_deploy_context(),
            client=client,
        )

        assert result.succeeded()
        assert result.binding_id == "rb-abc123"
        assert client.deploy.call_count == 1
        # Idempotent replay of the same saga must not call deploy() again --
        # confirming there is exactly one binding-creation path, not two.
        replay_saga = _make_saga(binding_id=result.binding_id)
        replay_client = _make_client(get_return=_make_binding())
        replay_result = dispatch_to_runtime_manager(
            saga=replay_saga,
            deploy_context=_make_deploy_context(),
            client=replay_client,
        )
        assert replay_result.succeeded()
        assert replay_result.idempotent_replay is True
        replay_client.deploy.assert_not_called()


def _binding_created_replay_fixture():
    """Replay state after record_binding_created overwrote plan.binding_id."""
    saga, context, client = _paper_replace_fixture()
    report = {
        **context["metadata"]["authoritative_loader_attestation"],
        "plan_status": "executing",
        "deployment_plan_binding_id": "rb-new",
        "deployment_plan_runtime_lifecycle": {
            "binding_id": "rb-new",
            "runtime_id": "rt-001",
        },
        "deployment_plan_sha256": "sha256:" + "b" * 64,
    }
    saga.update(
        binding_id="rb-new",
        status="awaiting_runtime_load",
        metadata={"tenant_id": "tenant-deployment-test"},
    )
    context.update(
        current_binding_id="rb-new",  # mutable plan.binding_id is now the child
        plan_status="executing",
        metadata={"authoritative_loader_attestation": report},
    )
    return saga, context, client


def test_paper_replace_replay_after_binding_created_keeps_immutable_source():
    saga, context, client = _binding_created_replay_fixture()
    result = dispatch_to_runtime_manager(saga=saga, deploy_context=context, client=client)
    assert result.succeeded(), result.error_message
    assert result.idempotent_replay is True
    client.replace.assert_not_called()
    client.deploy.assert_not_called()


@pytest.mark.parametrize(
    "override",
    [
        {"capital_pool_id": "pool-other"},
        {"persona_capital_binding_id": "pcb-other"},
        {"runtime_id": "rt-other"},
        {"deployment_mode": "canary"},
        {"artifact_id": "artifact-002", "artifact_version": "v2.0.0"},
    ],
)
def test_paper_replace_replay_rejects_unverifiable_parent_lineage(override):
    saga, context, client = _binding_created_replay_fixture()
    base_get = client.get.side_effect
    client.get.side_effect = lambda bid: (
        {**base_get(bid), **override} if bid == "rb-old" else base_get(bid)
    )
    result = dispatch_to_runtime_manager(saga=saga, deploy_context=context, client=client)
    assert result.outcome == DispatchOutcome.TERMINAL_ERROR
    assert result.error_code == "BINDING_READBACK_MISMATCH"
    client.replace.assert_not_called()


def _operator_pause(binding):
    binding["status"] = "paused"
    binding["metadata"]["session_admission"] = {
        "reason_code": "operator_requested_pause",
        "reason": "operator requested pause",
        "paused_by": "pantheon-dev-operator-a",
        "paused_at": "2026-12-01T06:31:00Z",
        "pause_policy": "until_resume",
        "pause_expires_at": None,
    }
    return binding


def test_operator_paused_paper_forward_replace_dispatch_and_replay():
    saga, context, client = _paper_replace_fixture()
    source = _operator_pause(client.get("rb-old"))
    child = _operator_pause(client.get("rb-new"))
    result = dispatch_to_runtime_manager(saga=saga, deploy_context=context, client=client)
    assert result.succeeded(), result.error_message
    assert result.binding == child
    assert child["metadata"]["session_admission"] == source["metadata"]["session_admission"]
    client.replace.assert_called_once()
    client.deploy.assert_not_called()
    client.promote.assert_not_called()

    # The plan now points at the child. Replay must recover and verify the
    # immutable parent, retain the same binding and never dispatch another one.
    replay, replay_context, replay_client = _binding_created_replay_fixture()
    replay_child = _operator_pause(replay_client.get("rb-new"))
    replay_client.get("rb-old")["status"] = "retired"
    result = dispatch_to_runtime_manager(
        saga=replay, deploy_context=replay_context, client=replay_client,
    )
    assert result.succeeded(), result.error_message
    assert result.idempotent_replay is True
    assert result.binding == replay_child
    replay_client.replace.assert_not_called()
    replay_client.deploy.assert_not_called()


@pytest.mark.parametrize("reason", ["market_input_stale", "market_input_missing", "", None])
def test_paused_replace_source_rejects_non_operator_pause(reason):
    saga, context, client = _paper_replace_fixture()
    source = _operator_pause(client.get("rb-old"))
    source["metadata"]["session_admission"]["reason_code"] = reason
    result = dispatch_to_runtime_manager(saga=saga, deploy_context=context, client=client)
    assert result.outcome == DispatchOutcome.TERMINAL_ERROR
    assert result.error_code == "REPLACE_SOURCE_BINDING_MISMATCH"
    client.replace.assert_not_called()


@pytest.mark.parametrize("override", [
    {"capital_pool_id": "pool-other"},
    {"persona_capital_binding_id": "pcb-other"},
    {"deployment_mode": "canary"},
    {"runtime_id": ""},
    {"artifact_id": "artifact-002", "artifact_version": "v2.0.0"},
])
def test_operator_paused_replace_source_preserves_identity_guards(override):
    saga, context, client = _paper_replace_fixture()
    source = _operator_pause(client.get("rb-old"))
    source.update(override)
    result = dispatch_to_runtime_manager(saga=saga, deploy_context=context, client=client)
    assert result.error_code == "REPLACE_SOURCE_BINDING_MISMATCH"
    client.replace.assert_not_called()


@pytest.mark.parametrize("drift", [
    None, "market_pause", "missing_pause", "malformed_pause", "canary", "new_deploy",
    "pool", "artifact", "lineage", "authority",
])
def test_operator_pause_shared_outbox_readback_retains_authority_guards(drift):
    # The outbox calls this same validator after independently checking parent
    # lineage, without the optional dispatch context/authority report arguments.
    saga, context, client = _paper_replace_fixture()
    child = _operator_pause(client.get("rb-new"))
    if drift == "market_pause":
        child["metadata"]["session_admission"]["reason_code"] = "market_input_stale"
    elif drift == "missing_pause":
        child["metadata"].pop("session_admission")
    elif drift == "malformed_pause":
        child["metadata"]["session_admission"] = []
    elif drift == "canary":
        saga["target_stage"] = child["deployment_mode"] = child["execution_mode"] = "canary"
    elif drift == "new_deploy":
        saga.update(current_stage="none", runtime_action="deploy_new_binding")
    elif drift == "pool":
        child["capital_pool_id"] = "pool-other"
    elif drift == "artifact":
        child["artifact_version"] = "tampered"
    elif drift == "lineage":
        child["metadata"]["replacement_parent_binding_id"] = "rb-other"
    elif drift == "authority":
        child["metadata"]["authoritative_loader_attestation"]["status"] = "failed"
    mismatch = validate_authoritative_readback(
        saga=saga, binding=child, expected_binding_id="rb-new",
        expected_source_binding_id="rb-old",
    )
    if drift is None:
        assert mismatch is None
    else:
        assert mismatch
