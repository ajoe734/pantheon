"""Stateless command contracts, normalization, and foundation context building.

This module defines deterministic transformations and mappings for operator
commands, ensuring single-owner admission and projection contracts without
reverse dependencies on ``main.py``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any, Callable, Dict, Optional

from pydantic import ValidationError

from services.foundation import (
    ActorRef,
    ActorType,
    AuditAction,
    AuthorityScope,
    CommandEnvelope,
    EnvironmentName,
    EnvironmentScope,
    IdempotencyRecord,
    PolicyDecision,
    PolicyDecisionValue,
    TraceContext,
)
try:
    from ..auth.policy import bff_error as _bff_error
    from ..models import (
        ApproveMutationCommandPayload,
        AuditContext,
        CancelMutationCommandPayload,
        CommandType,
        ErrorCode,
        ExecuteMutationCommandPayload,
        ObjectType,
        OperatorCommand,
        OperatorIdentity,
        RecordSponsorDecisionCommandPayload,
        RejectMutationCommandPayload,
        ReviewMutationCommandPayload,
        TargetObject,
    )
except (ImportError, ValueError):
    from auth.policy import bff_error as _bff_error
    from models import (
        ApproveMutationCommandPayload,
        AuditContext,
        CancelMutationCommandPayload,
        CommandType,
        ErrorCode,
        ExecuteMutationCommandPayload,
        ObjectType,
        OperatorCommand,
        OperatorIdentity,
        RecordSponsorDecisionCommandPayload,
        RejectMutationCommandPayload,
        ReviewMutationCommandPayload,
        TargetObject,
    )

_BFF_FOUNDATION_POLICY_VERSION = "2026-04-27"
_FOUNDATION_COMMAND_ROUTE = "POST /api/v1/operator/commands"
_FINAL_COMMAND_ROUTE = "POST /bff/v1/commands"

_HUMAN_GATE_DECISIONS_BY_COMMAND: Dict[CommandType, str] = {
    CommandType.HUMAN_GATE_REVOKE: "revoke",
}


def stable_json_hash(payload: Any) -> str:
    """Compute a deterministic SHA-256 hash for JSON-serializable payloads."""
    try:
        encoded = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()
    except Exception:
        return hashlib.sha256(str(payload).encode("utf-8")).hexdigest()


compute_request_hash = stable_json_hash


def resolve_final_idempotency_key(
    idempotency_key: Optional[str] = None,
    *_ignored: Any,
    bff_error_fn: Optional[Callable[..., Exception]] = None,
) -> str:
    """Require canonical Idempotency-Key (RFC) header."""
    canonical = str(idempotency_key or "").strip()
    if canonical:
        return canonical
    raise (bff_error_fn or _bff_error)(
        400,
        ErrorCode.VALIDATION_FAILED,
        "Idempotency-Key is required for operator commands",
        "Final contract routes require a non-empty Idempotency-Key header",
        precondition_failed="idempotency_key",
        suggestion="Retry with Idempotency-Key set to a stable client retry key",
    )


def _human_gate_clean_text(value: Any) -> str:
    return str(value or "").strip()


def _human_gate_source_type(item_id: str) -> Optional[str]:
    prefix = item_id.split(":", 1)[0].strip().lower() if ":" in item_id else ""
    if prefix == "approval":
        return prefix
    return None


def normalize_human_gate_command(cmd: OperatorCommand) -> OperatorCommand:
    decision = _HUMAN_GATE_DECISIONS_BY_COMMAND.get(cmd.command)
    if decision is None:
        return cmd

    params = dict(cmd.params or {})
    item_id = str(cmd.target.id or "").strip()
    provided_item_ids = [
        _human_gate_clean_text(params.get(alias))
        for alias in ("human_gate_item_id", "humanGateItemId", "item_id", "itemId")
        if _human_gate_clean_text(params.get(alias))
    ]
    for provided_item_id in provided_item_ids:
        if provided_item_id != item_id:
            raise _bff_error(
                422,
                ErrorCode.VALIDATION_FAILED,
                "HumanGate params target id does not match the command target",
                "HUMAN_GATE_TARGET_MISMATCH",
                precondition_failed="human_gate_item_id",
                suggestion="Use target.id as the authoritative HumanGate item id",
                details_extra={
                    "targetId": item_id,
                    "providedHumanGateItemId": provided_item_id,
                },
            )
    params["human_gate_item_id"] = item_id
    params["humanGateItemId"] = item_id
    params["item_id"] = item_id
    params["itemId"] = item_id
    source_type = str(params.get("source_type") or params.get("sourceType") or "").strip()
    if not source_type:
        source_type = _human_gate_source_type(item_id) or ""
    if source_type:
        params["source_type"] = source_type
        params["sourceType"] = source_type
    params["decision"] = decision
    params["action_id"] = decision
    params["actionId"] = decision
    params.setdefault("audit_event", f"human_gate.{decision}")
    params.setdefault("auditEvent", f"human_gate.{decision}")
    params.setdefault("entity_type", "human_gate_item")
    params.setdefault("entity_id", item_id)
    cmd.params = params
    return cmd


def normalize_b5_command_payload(cmd: OperatorCommand) -> OperatorCommand:
    if cmd.command == CommandType.ADVANCE_LIFECYCLE:
        params = dict(cmd.params)
        target_state = params.get("target_state")
        target_aliases = ("persona_id", "personaId", "entity_id", "entityId")
        if (
            cmd.target.type != ObjectType.PERSONA
            or not cmd.target.id.strip()
            or not isinstance(target_state, str)
            or not target_state.strip()
            or any(str(params[key]) != cmd.target.id for key in target_aliases if key in params)
        ):
            raise _bff_error(
                422, ErrorCode.VALIDATION_FAILED, "Invalid lifecycle target",
                "Provide an explicit target_state and matching Persona target",
            )
        params.update(
            persona_id=cmd.target.id, target_state=target_state.strip(),
            entity_type="Persona", action_id="AdvanceLifecycle", actionId="AdvanceLifecycle",
        )
        cmd.action = "AdvanceLifecycle"
        cmd.params = params
    if cmd.command == CommandType.EVOLUTION_PROGRAM_ACTION:
        sub_params = cmd.params.get("payload") if isinstance(cmd.params.get("payload"), dict) else {}
        raw_carriers = [
            cmd.action,
            *(cmd.params.get(k) for k in ("action_id", "actionId", "action", "verb")),
            *(sub_params.get(k) for k in ("action_id", "actionId", "action", "verb")),
        ]
        resolved_actions = []
        for raw_act in raw_carriers:
            if raw_act is None or (isinstance(raw_act, str) and not raw_act.strip()):
                continue
            if not isinstance(raw_act, str):
                raise _bff_error(
                    422,
                    ErrorCode.VALIDATION_FAILED,
                    "Invalid evolution program action",
                    "Evolution action carrier must be a string",
                )
            norm_act = re.sub(r"[^a-z0-9]", "", raw_act.lower())
            if norm_act == "evolutionprogramaction":
                continue
            canonical_act = _EVOLUTION_ACTION_ALIASES.get(norm_act)
            if canonical_act is None:
                raise _bff_error(
                    422,
                    ErrorCode.VALIDATION_FAILED,
                    f"Invalid evolution program action: {raw_act}",
                    f"Unsupported evolution action {raw_act}",
                )
            if canonical_act not in resolved_actions:
                resolved_actions.append(canonical_act)
        if len(resolved_actions) > 1:
            raise _bff_error(
                422,
                ErrorCode.VALIDATION_FAILED,
                "Conflicting evolution program action",
                "EvolutionProgramAction carriers contain conflicting actions",
            )
        if resolved_actions:
            canonical_act = resolved_actions[0]
            cmd.action = canonical_act
            params = dict(cmd.params)
            params["action_id"] = canonical_act
            for k in ("actionId", "action", "verb"):
                if k in params:
                    params[k] = canonical_act
            if isinstance(params.get("payload"), dict):
                sub_cleaned = dict(params["payload"])
                for k in ("action_id", "actionId", "action", "verb"):
                    if k in sub_cleaned:
                        sub_cleaned[k] = canonical_act
                params["payload"] = sub_cleaned
            cmd.params = params
    return normalize_human_gate_command(cmd)


def normalize_operator_command_payload(payload: Dict[str, Any]) -> OperatorCommand:
    if payload.get("command") == "AdvanceLifecycle" and isinstance(payload.get("params", {}), dict):
        params = dict(payload.get("params", {}))
        decision_fields = (
            "governance_decision_id", "approval_id", "approvalId",
            "approval_decision_id", "approvalDecisionId",
        )
        refs = [
            source[key] for source in (payload, params) for key in decision_fields
            if key in source and source[key] is not None
        ]
        if any(not isinstance(ref, str) or not ref.strip() for ref in refs) or len(set(refs)) > 1:
            raise _bff_error(
                422, ErrorCode.VALIDATION_FAILED, "Invalid governance decision reference",
                "Provide one consistent decision id; Persona verifies its authority",
            )
        if refs:
            params["governance_decision_id"] = refs[0]
        payload = {**payload, "params": params}
    command_type = payload.get("command_type")
    if command_type:
        try:
            if command_type == CommandType.APPROVE_MUTATION.value:
                mutation = ApproveMutationCommandPayload.model_validate(payload)
                note = str(mutation.note or "").strip() or None
                params: Dict[str, Any] = {"decision_id": mutation.decision_id}
                if note:
                    params["note"] = note
                return OperatorCommand(
                    command=CommandType.APPROVE_MUTATION,
                    target=TargetObject(type=ObjectType.EVOLUTION_DECISION, id=mutation.decision_id),
                    action="approve_mutation",
                    params=params,
                    audit_context=AuditContext(reason=note or mutation.command_type),
                )
            if command_type == CommandType.REJECT_MUTATION.value:
                mutation = RejectMutationCommandPayload.model_validate(payload)
                note = str(mutation.note or "").strip() or None
                params = {"decision_id": mutation.decision_id}
                if note:
                    params["note"] = note
                return OperatorCommand(
                    command=CommandType.REJECT_MUTATION,
                    target=TargetObject(type=ObjectType.EVOLUTION_DECISION, id=mutation.decision_id),
                    action="reject_mutation",
                    params=params,
                    audit_context=AuditContext(reason=note or mutation.command_type),
                )
            if command_type == CommandType.CANCEL_MUTATION.value:
                mutation = CancelMutationCommandPayload.model_validate(payload)
                note = mutation.note.strip()
                if not note:
                    raise ValueError("CancelMutation requires a non-empty note.")
                return OperatorCommand(
                    command=CommandType.CANCEL_MUTATION,
                    target=TargetObject(type=ObjectType.EVOLUTION_DECISION, id=mutation.decision_id),
                    action="cancel_mutation",
                    params={"decision_id": mutation.decision_id, "note": note},
                    audit_context=AuditContext(reason=note),
                )
            if command_type == CommandType.REVIEW_MUTATION.value:
                mutation = ReviewMutationCommandPayload.model_validate(payload)
                note = str(mutation.note or "").strip() or None
                params = {
                    "decision_id": mutation.decision_id,
                    "approval_decision_id": mutation.approval_decision_id,
                }
                if note:
                    params["note"] = note
                return OperatorCommand(
                    command=CommandType.REVIEW_MUTATION,
                    target=TargetObject(type=ObjectType.EVOLUTION_DECISION, id=mutation.decision_id),
                    action="review_mutation",
                    params=params,
                    audit_context=AuditContext(reason=note or mutation.command_type),
                )
            if command_type == CommandType.EXECUTE_MUTATION.value:
                mutation = ExecuteMutationCommandPayload.model_validate(payload)
                note = str(mutation.note or "").strip() or None
                params = {
                    "decision_id": mutation.decision_id,
                    "has_active_runtime": mutation.has_active_runtime,
                    "freeze_mode": mutation.freeze_mode,
                    "force_stage_freeze": mutation.force_stage_freeze,
                }
                if mutation.active_binding_id:
                    params["active_binding_id"] = mutation.active_binding_id
                if mutation.rollback_action_type:
                    params["rollback_action_type"] = mutation.rollback_action_type
                if mutation.fallback_artifact_id:
                    params["fallback_artifact_id"] = mutation.fallback_artifact_id
                if mutation.fallback_artifact_version:
                    params["fallback_artifact_version"] = mutation.fallback_artifact_version
                if note:
                    params["note"] = note
                return OperatorCommand(
                    command=CommandType.EXECUTE_MUTATION,
                    target=TargetObject(type=ObjectType.EVOLUTION_DECISION, id=mutation.decision_id),
                    action="execute_mutation",
                    params=params,
                    audit_context=AuditContext(reason=note or mutation.command_type),
                )
            if command_type == CommandType.RECORD_SPONSOR_DECISION.value:
                decision = RecordSponsorDecisionCommandPayload.model_validate(payload)
                note = str(decision.note or "").strip() or None
                params = {
                    "committee_id": decision.committee_id,
                    "sponsor_decision": decision.sponsor_decision,
                    "rationale_ref": decision.rationale_ref,
                }
                if note:
                    params["note"] = note
                return OperatorCommand(
                    command=CommandType.RECORD_SPONSOR_DECISION,
                    target=TargetObject(type=ObjectType.COMMITTEE_BOARD, id=decision.committee_id),
                    action="record_sponsor_decision",
                    params=params,
                    audit_context=AuditContext(reason=note or decision.command_type),
                )
        except ValidationError as exc:
            raise _bff_error(
                422,
                ErrorCode.VALIDATION_FAILED,
                f"Invalid {command_type} payload",
                str(exc),
            ) from exc
        raise _bff_error(
            400,
            ErrorCode.VALIDATION_FAILED,
            "Unknown command_type",
            f"Unsupported command_type: {command_type}",
        )

    try:
        return normalize_b5_command_payload(OperatorCommand.model_validate(payload))
    except ValidationError as exc:
        raise _bff_error(
            422,
            ErrorCode.VALIDATION_FAILED,
            "Invalid operator command payload",
            str(exc),
        ) from exc


# wrapper -> {canonical command: extra short verbs}; the canonical name itself is always accepted.
_WRAPPER_CANONICALS = {
    "RuntimeAction": {
        "PauseRuntime": ("pause",),
        "PauseExecution": (),
        "PausePaperRuntime": (),
        "ResumePaperRuntime": ("resume", "unpause"),
        "ExecuteRollback": ("rollback",),
        "HardRollback": (),
        "ActivateKillSwitch": ("killswitch",),
        "IssueRiskOff": (),
        "IssueSafeMode": (),
        "ApproveRollback": (),
        "RejectRollback": (),
    },
    "RebalanceAction": {"ApprovedApply": ("apply",), "RebalanceProposal": ("propose", "create"), "EmergencyContainment": ()},
    "DeploymentAction": {
        "ApproveDeployment": ("approve",),
        "EscalateDiff": (),
        "PatchDeployment": ("patch", "update"),
    },
    "PersonaAction": {
        "AdvanceLifecycle": ("promote", "PromoteCandidate", "demote"),
        "EmergencyContainment": (),
        "RetirePaperPersonaCase": ("retire", "retire_case"),
    },
    "ReviewAction": {
        "RequestReview": ("review",),
        "ApproveDecision": ("approve", "approved", "approved_with_conditions", "approve_with_conditions"),
        "RejectDecision": ("reject",),
        "RecordSponsorDecision": ("sponsordecision",),
        "HumanGateApprove": (),
        "HumanGateReject": (),
        "HumanGateRequestMoreEvidence": (),
        "HumanGateRevoke": (),
        "HumanGateExtendTtl": (),
    },
    "RiskAlertAction": {"AlertAcknowledge": ("acknowledge", "ack")},
}
_WRAPPER_VERB_ALIASES = {
    (wrapper, re.sub(r"[^a-z0-9]", "", verb.lower())): canonical
    for wrapper, commands in _WRAPPER_CANONICALS.items()
    for canonical, verbs in commands.items()
    for verb in (canonical, *verbs)
}

_EVOLUTION_ACTION_ALIASES: Dict[str, str] = {
    "submitevolutionreview": "submit_evolution_review",
    "submit_evolution_review": "submit_evolution_review",
    "approveprogram": "approve_program",
    "approve_program": "approve_program",
    "approveevolutionprogram": "approve_program",
    "approve_evolution_program": "approve_program",
    "rejectprogram": "reject_program",
    "reject_program": "reject_program",
    "rejectevolutionprogram": "reject_program",
    "reject_evolution_program": "reject_program",
    "pauseprogram": "pause_program",
    "pause_program": "pause_program",
    "pauseevolutionprogram": "pause_program",
    "pause_evolution_program": "pause_program",
    "resumeprogram": "resume_program",
    "resume_program": "resume_program",
    "resumeevolutionprogram": "resume_program",
    "resume_evolution_program": "resume_program",
    "completeprogram": "complete_program",
    "complete_program": "complete_program",
    "completeevolutionprogram": "complete_program",
    "complete_evolution_program": "complete_program",
    "retireprogram": "retire_program",
    "retire_program": "retire_program",
    "retireevolutionprogram": "retire_program",
    "retire_evolution_program": "retire_program",
    "stop": "stop",
    "stopevolutionprogram": "stop",
    "stop_program": "stop",
    "stopprogram": "stop",
    "freezegeneration": "freeze_generation",
    "freeze_generation": "freeze_generation",
    "freezeevolutiongeneration": "freeze_generation",
    "freeze_evolution_generation": "freeze_generation",
    "unfreezegeneration": "unfreeze_generation",
    "unfreeze_generation": "unfreeze_generation",
    "unfreezeevolutiongeneration": "unfreeze_generation",
    "unfreeze_evolution_generation": "unfreeze_generation",
    "promotecandidatepaper": "promote_candidate_paper",
    "promote_candidate_paper": "promote_candidate_paper",
    "promoteevolutioncandidatepaper": "promote_candidate_paper",
    "promote_evolution_candidate_paper": "promote_candidate_paper",
    "promotecandidatelive": "promote_candidate_live",
    "promote_candidate_live": "promote_candidate_live",
    "promoteevolutioncandidatelive": "promote_candidate_live",
    "promote_evolution_candidate_live": "promote_candidate_live",
    "createconstraint": "create_constraint",
    "create_constraint": "create_constraint",
    "createfitnessformula": "create_fitness_formula",
    "create_fitness_formula": "create_fitness_formula",
    "createmutationrule": "create_mutation_rule",
    "create_mutation_rule": "create_mutation_rule",
}


def canonicalize_wrapped_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Replace a wrapper command by the canonical command its verb maps to."""
    from .retired import reject_retired_command
    command = payload.get("command")
    if isinstance(command, str):
        reject_retired_command(command)
    action = payload.get("action")
    # Leave invalid action types intact for OperatorCommand's schema rejection.
    if not isinstance(command, str) or (action is not None and not isinstance(action, str)):
        return payload
    params = payload.get("params", {})
    action_params = params if isinstance(params, dict) else {}
    for k in ("action_id", "actionId", "action", "verb", "decision", "outcome"):
        for src in (action_params, payload if k != "action" else {}):
            v = src.get(k)
            if v is not None and not isinstance(v, str):
                raise _bff_error(422, ErrorCode.VALIDATION_FAILED, f"Invalid {k} carrier type", f"Carrier {k} must be a string")
    raw_candidates = [command, action] + [s.get(k) for s in (payload, action_params) for k in ("decision", "verb", "action_id", "actionId", "outcome")] + [action_params.get("action")]
    if (
        any(re.sub(r"[^a-z0-9]", "", str(v or "").lower()) in {"requestrevision", "requestapprovalrevision", "requestchanges", "requestchange"} for v in raw_candidates if isinstance(v, str))
        or bool(action_params.get("revision_notes") or action_params.get("revisionNotes") or payload.get("revision_notes") or payload.get("revisionNotes"))
    ):
        raise _bff_error(410, ErrorCode.VALIDATION_FAILED, "RequestApprovalRevision is retired", "Use RejectDecision with notes")
    raw_verbs = [re.sub(r"[^a-z0-9]", "", str(v).lower()) for v in raw_candidates[1:] if isinstance(v, str) and v.strip()]
    norm_c = re.sub(r"[^a-z0-9]", "", str(command or "").lower())
    target = payload.get("target") if isinstance(payload.get("target"), dict) else {}
    target_type = re.sub(r"[^a-z0-9]", "", str(target.get("type") or action_params.get("entity_type") or "").lower())
    is_appr_target = target_type in {"approvaldecision", "approval"}
    is_appr_cmd = norm_c in {"approvedecision", "rejectdecision"}
    has_appr_verb = any(v in {"approve", "approved", "approvedecision", "approvedwithconditions", "approvewithconditions", "conditional", "reject", "rejected", "rejectdecision"} for v in raw_verbs)
    act_verbs = [re.sub(r"[^a-z0-9]", "", str(v).lower()) for v in (action, action_params.get("action_id"), action_params.get("actionId"), action_params.get("action"), action_params.get("verb")) if isinstance(v, str) and v.strip()]
    has_hg_act = any(v.startswith("humangate") for v in act_verbs) and not any(v in {"approve", "approved", "approvedecision", "approvedwithconditions", "approvewithconditions", "conditional", "reject", "rejected", "rejectdecision"} for v in act_verbs)
    is_hg = not is_appr_cmd and (norm_c.startswith("humangate") or (norm_c == "reviewaction" and has_hg_act))
    is_gov = not is_hg and (is_appr_cmd or is_appr_target or (norm_c == "reviewaction" and (has_appr_verb or not any(v.startswith("humangate") or v in {"requestreview", "review", "recordsponsordecision", "sponsordecision"} for v in raw_verbs))))
    if is_gov:
        if any(v.startswith("humangate") or v in {"requestreview", "recordsponsordecision", "sponsordecision"} for v in raw_verbs):
            raise _bff_error(422, ErrorCode.VALIDATION_FAILED, "Conflicting action and decision", f"{command} carriers contain conflicting domain operations")
        if any(action_params.get(k) or payload.get(k) for k in ("stage_name", "stageName", "stage_id", "stageId", "stage")):
            raise _bff_error(501, ErrorCode.NOT_IMPLEMENTED, "named stage approvals are unsupported", "Unsupported approval action")
        for v in (v for v in raw_candidates[1:] if isinstance(v, str) and v.strip()):
            nv = re.sub(r"[^a-z0-9]", "", v.lower())
            if nv in {"stage", "freeze", "escalate"}:
                raise _bff_error(501, ErrorCode.NOT_IMPLEMENTED, f"unsupported approval action: {v}", "Unsupported approval action")
            if nv not in {"approve", "approved", "approvedecision", "approvedwithconditions", "approvewithconditions", "conditional", "reject", "rejected", "rejectdecision"}:
                raise _bff_error(422, ErrorCode.VALIDATION_FAILED, f"Unknown approval action: {v}", f"Carrier contains unsupported or unknown action: {v}")
        has_app = (norm_c == "approvedecision") or any(v in {"approve", "approved", "approvedecision"} for v in raw_verbs)
        has_cond = any(v in {"approvedwithconditions", "approvewithconditions", "conditional"} for v in raw_verbs)
        has_rej = (norm_c == "rejectdecision") or any(v in {"reject", "rejected", "rejectdecision"} for v in raw_verbs)
        if (has_app or has_cond) and has_rej:
            raise _bff_error(422, ErrorCode.VALIDATION_FAILED, "Conflicting action and decision", f"{command} carriers contain conflicting verbs")
        if (is_appr_cmd or has_app or has_cond or has_rej) and (target_type in {"humangateitem", "humangate"} or (target_type and target_type not in {"approvaldecision", "approval", "review"})):
            raise _bff_error(422, ErrorCode.VALIDATION_FAILED, "Incompatible target and command", f"{command} cannot target {target.get('type') or action_params.get('entity_type')}")
        verb = "approved_with_conditions" if has_cond else ("approve" if has_app else ("reject" if has_rej else action))
        verb = re.sub(r"[^a-z0-9]", "", str(verb or "").lower())
    else:
        if (norm_c.startswith("humangate") or any(v.startswith("humangate") for v in raw_verbs)) and is_appr_target:
            raise _bff_error(422, ErrorCode.VALIDATION_FAILED, "Incompatible target and command", f"{command} cannot target {target.get('type') or action_params.get('entity_type')}")
        has_cond = False
        verb = action or action_params.get("action_id") or action_params.get("actionId") or next((v for v in raw_verbs if v), None)
        verb = re.sub(r"[^a-z0-9]", "", str(verb or "").lower())
    if command == "Observe" or (command == "PersonaAction" and verb == "observe"):
        raise _bff_error(410, ErrorCode.VALIDATION_FAILED, "Observe is retired", "Use Persona read routes")
    if norm_c == "evolutionprogramaction" or (norm_c in _EVOLUTION_ACTION_ALIASES and norm_c != "evolutionprogramaction"):
        sub_params = action_params.get("payload") if isinstance(action_params.get("payload"), dict) else {}
        for k in ("action_id", "actionId", "action", "verb"):
            v = sub_params.get(k)
            if v is not None and not isinstance(v, str):
                raise _bff_error(422, ErrorCode.VALIDATION_FAILED, f"Invalid {k} carrier type", f"Carrier {k} must be a string")
        evo_carriers = []
        if norm_c in _EVOLUTION_ACTION_ALIASES and norm_c != "evolutionprogramaction":
            evo_carriers.append((command, norm_c))
        for src in (payload, action_params):
            for k in ("action", "action_id", "actionId", "verb", "decision", "outcome"):
                raw_v = src.get(k)
                if isinstance(raw_v, str) and raw_v.strip():
                    norm_v = re.sub(r"[^a-z0-9]", "", raw_v.lower())
                    if norm_v and norm_v != "evolutionprogramaction":
                        evo_carriers.append((raw_v, norm_v))
        for k in ("action_id", "actionId", "action", "verb"):
            raw_v = sub_params.get(k)
            if isinstance(raw_v, str) and raw_v.strip():
                norm_v = re.sub(r"[^a-z0-9]", "", raw_v.lower())
                if norm_v and norm_v != "evolutionprogramaction":
                    evo_carriers.append((raw_v, norm_v))
        if evo_carriers:
            resolved_actions = []
            for raw_v, norm_v in evo_carriers:
                mapped = _EVOLUTION_ACTION_ALIASES.get(norm_v)
                if mapped is None:
                    raise _bff_error(422, ErrorCode.VALIDATION_FAILED, f"Unknown evolution program action: {norm_v}", f"Carrier contains unsupported or unknown action: {raw_v}")
                if mapped not in resolved_actions:
                    resolved_actions.append(mapped)
            if len(resolved_actions) > 1:
                raise _bff_error(422, ErrorCode.VALIDATION_FAILED, "Conflicting evolution program action", f"{command} carriers contain conflicting evolution program actions")
            canonical_act = resolved_actions[0]
            cleaned = dict(params) if isinstance(params, dict) else {}
            cleaned["action_id"] = canonical_act
            for k in ("actionId", "action", "verb"):
                if k in cleaned:
                    cleaned[k] = canonical_act
            if isinstance(cleaned.get("payload"), dict):
                sub_cleaned = dict(cleaned["payload"])
                for k in ("action_id", "actionId", "action", "verb"):
                    if k in sub_cleaned:
                        sub_cleaned[k] = canonical_act
                cleaned["payload"] = sub_cleaned
            return {**payload, "command": "EvolutionProgramAction", "action": canonical_act, "params": cleaned}
    canonical = "AdvanceLifecycle" if command in {"PromoteCandidate", "Demote"} else (command if norm_c in {"approvedecision", "rejectdecision"} else _WRAPPER_VERB_ALIASES.get((command, verb)))
    if canonical is not None:
        reject_retired_command(canonical)
    if canonical is None:
        return payload
    cleaned = {k: v for k, v in params.items() if k not in ("action_id", "actionId")} if isinstance(params, dict) else params
    if has_cond and isinstance(cleaned, dict):
        cleaned["outcome"] = "approved_with_conditions"
    return {**{k: v for k, v in payload.items() if k not in ("action", "action_id", "actionId")}, "command": canonical, "params": cleaned}


def foundation_environment_scope() -> EnvironmentScope:
    raw = os.getenv("PANTHEON_ENV", "dev").strip().lower()
    if "live" in raw:
        name = EnvironmentName.LIVE
    elif "canary" in raw:
        name = EnvironmentName.CANARY
    elif "paper" in raw:
        name = EnvironmentName.PAPER
    elif "sandbox" in raw:
        name = EnvironmentName.SANDBOX
    else:
        name = EnvironmentName.DEV
    return EnvironmentScope(
        name=name,
        region=os.getenv("PANTHEON_REGION") or None,
        timezone=os.getenv("PANTHEON_TIMEZONE", "UTC"),
    )


def foundation_actor_ref(identity: OperatorIdentity) -> ActorRef:
    return ActorRef(
        actor_type=ActorType.USER,
        actor_id=identity.operator_id,
        roles=identity.roles,
    )


def foundation_route_metadata(route: str, source_route: Optional[str] = None) -> Dict[str, Any]:
    metadata: Dict[str, Any] = {"route": route}
    if source_route:
        metadata["source_route"] = source_route
    return metadata


def foundation_request_payload(
    cmd: OperatorCommand,
    raw_payload: Dict[str, Any],
    *,
    route: str = _FOUNDATION_COMMAND_ROUTE,
    source_route: Optional[str] = None,
) -> Dict[str, Any]:
    payload = {
        "route": route,
        "command": cmd.command.value,
        "target": cmd.target.model_dump(),
        "params": dict(cmd.params),
        "audit_context": cmd.audit_context.model_dump(),
        "raw_payload": raw_payload,
    }
    if source_route:
        payload["source_route"] = source_route
    return payload


def foundation_idempotency_payload(request_payload: Dict[str, Any]) -> Dict[str, Any]:
    payload = json.loads(json.dumps(request_payload))
    payload.pop("route", None)
    payload.pop("source_route", None)
    audit_context = payload.get("audit_context")
    if isinstance(audit_context, dict):
        audit_context.pop("timestamp", None)
    raw_payload = payload.get("raw_payload")
    if isinstance(raw_payload, dict):
        raw_audit_context = raw_payload.get("audit_context")
        if isinstance(raw_audit_context, dict):
            raw_audit_context.pop("timestamp", None)
    return payload


def build_foundation_trace(
    *,
    environment: EnvironmentScope,
    actor_ref: ActorRef,
    trace_id: Optional[str],
    correlation_id: Optional[str],
    request_id: Optional[str],
    idempotency_key: Optional[str],
) -> TraceContext:
    clean_trace_id = str(trace_id or "").strip()
    if clean_trace_id:
        return TraceContext(
            trace_id=clean_trace_id,
            correlation_id=str(correlation_id or clean_trace_id).strip(),
            environment=environment,
            actor_ref=actor_ref,
            source_system="pantheon-bff",
            request_id=str(request_id or "").strip() or None,
            idempotency_key=str(idempotency_key or "").strip() or None,
        )
    return TraceContext.new(
        environment=environment,
        actor_ref=actor_ref,
        source_system="pantheon-bff",
        correlation_id=str(correlation_id or "").strip() or None,
        request_id=str(request_id or "").strip() or None,
        idempotency_key=str(idempotency_key or "").strip() or None,
    )


def build_foundation_command_context(
    *,
    cmd: OperatorCommand,
    identity: OperatorIdentity,
    raw_payload: Dict[str, Any],
    trace_id: Optional[str],
    correlation_id: Optional[str],
    request_id: Optional[str],
    idempotency_key: Optional[str],
    route: str = _FOUNDATION_COMMAND_ROUTE,
    source_route: Optional[str] = None,
) -> Dict[str, Any]:
    environment = foundation_environment_scope()
    actor_ref = foundation_actor_ref(identity)
    route_metadata = foundation_route_metadata(route, source_route)
    authority_scope = AuthorityScope(
        action=cmd.command.value,
        target_type=cmd.target.type.value,
        target_id=cmd.target.id,
        environment=environment,
        runtime_id=cmd.target.id if cmd.target.type == ObjectType.RUNTIME else None,
        attributes=route_metadata,
    )
    claims = getattr(identity, "claims", None) or {}
    tenant_id = str(claims.get("tenant_id") or claims.get("tenantId") or claims.get("tid") or "").strip()
    if cmd.command == CommandType.ADVANCE_LIFECYCLE:
        if not tenant_id:
            raise _bff_error(
                403, ErrorCode.FORBIDDEN, "Authenticated tenant required",
                "Persona lifecycle requires the caller's tenant claim",
            )
        cmd.params["actor_id"] = identity.operator_id
    req_payload = foundation_request_payload(
        cmd,
        raw_payload,
        route=route,
        source_route=source_route,
    )
    if tenant_id:
        req_payload["tenant_id"] = tenant_id
    trace = build_foundation_trace(
        environment=environment,
        actor_ref=actor_ref,
        trace_id=trace_id,
        correlation_id=correlation_id,
        request_id=request_id,
        idempotency_key=idempotency_key,
    )
    command_envelope = CommandEnvelope.new(
        command_type=cmd.command.value,
        actor_ref=actor_ref,
        authority_scope=authority_scope,
        payload=req_payload,
        trace=trace,
        idempotency_key=str(idempotency_key or "").strip() or None,
    )
    idempotency_record = IdempotencyRecord.reserve(
        idempotency_key=command_envelope.idempotency_key,
        operation_type=f"bff.{cmd.command.value}",
        target_ref=authority_scope.target_ref,
        request_payload=foundation_idempotency_payload(req_payload),
        trace_id=command_envelope.trace.trace_id,
    )
    policy_decision = PolicyDecision.make(
        policy_id="bff.command.admission",
        policy_version=_BFF_FOUNDATION_POLICY_VERSION,
        decision=PolicyDecisionValue.ALLOW,
        actor_ref=actor_ref,
        action=cmd.command.value,
        target_ref=authority_scope.target_ref,
        environment=environment,
        trace_id=command_envelope.trace.trace_id,
    )
    audit_action = AuditAction.record(
        actor_ref=actor_ref,
        action_type="bff.command.accepted",
        target_ref=authority_scope.target_ref,
        environment=environment,
        reason=cmd.audit_context.reason or "operator command admission",
        trace=command_envelope.trace,
        payload=req_payload,
        policy_decision_ref=policy_decision.decision_id,
        metadata=route_metadata,
    )
    return {
        "admission_route": route,
        "source_route": source_route,
        "command_envelope": command_envelope,
        "trace_context": command_envelope.trace,
        "idempotency_record": idempotency_record,
        "policy_decision": policy_decision,
        "audit_action": audit_action,
        "request_payload": req_payload,
    }


def serialize_foundation_context(context: Dict[str, Any]) -> Dict[str, Any]:
    serialized = {
        "admission_route": context.get("admission_route"),
        "trace_context": context["trace_context"].to_dict(),
        "command_envelope": context["command_envelope"].to_dict(),
        "idempotency_record": context["idempotency_record"].to_dict(),
        "policy_decision": context["policy_decision"].to_dict(),
        "audit_action": context["audit_action"].to_dict(),
    }
    if context.get("source_route"):
        serialized["source_route"] = context.get("source_route")
    return serialized
