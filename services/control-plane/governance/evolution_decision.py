"""
EvolutionDecision — First-Class Evolution Governance Contract

Formalizes the canonical evolution-governance object that turns telemetry,
drift, incident, and operator evidence into a governed decision with explicit
review ownership, approval linkage, cooldown windows, and execution metadata.

Public API
----------
EvolutionDecision        — first-class evolution-governance object
EvolutionDecisionStore   — in-memory, JSON, or Postgres owner store
ReviewStep               — reviewer-chain entry for review / approval / execute
ThresholdSnapshot        — normalized threshold breach snapshot
ExecutionResult          — downstream execution result envelope
validate_evolution_decision()
validate_evolution_decision_json()
to_audit_event()

Schema
------
The canonical JSON schema lives at:
    services/control-plane/governance/evolution_decision.schema.json
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional

try:  # pragma: no cover - Linux production and CI provide fcntl.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

from approval_decision import EvidenceRef, EvidenceRefType, RiskLevel
from services.foundation.postgres_json_store import PostgresJsonOwnerStore


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class EvolutionDecisionError(ValueError):
    """Raised when an evolution decision is invalid or violates invariants."""


class PaperOperatorScopeError(EvolutionDecisionError):
    """Raised when a decision or actor is outside the paper-only operator decision scope."""


class PaperOperatorConflictError(EvolutionDecisionError):
    """Raised when a paper-only operator decision has already been decided."""


class EvolutionDecisionState(str, Enum):
    PROPOSED = "proposed"
    REVIEWED = "reviewed"
    APPROVED = "approved"
    EXECUTED = "executed"
    REJECTED = "rejected"
    CANCELED = "canceled"
    SUPERSEDED = "superseded"


class EvolutionActionType(str, Enum):
    OBSERVE = "observe"
    REVALIDATE = "revalidate"
    RETRAIN = "retrain"
    # Structural child of a factor_rule_v1 discovery artifact (design §12.2).
    MUTATE = "mutate"
    REQUIRE_MORE_DATA = "require_more_data"
    FLAG_FOR_REVIEW = "flag_for_review"
    REDUCE_BUDGET = "reduce_budget"
    TIGHTEN_RISK_POLICY = "tighten_risk_policy"
    MUTATE_PERSONA_ROUTE_POLICY = "mutate_persona_route_policy"
    MUTATE_CONSULT_POLICY = "mutate_consult_policy"
    FREEZE = "freeze"
    RETIRE = "retire"
    SPLIT_PERSONA = "split_persona"
    MERGE_PERSONA = "merge_persona"
    REMOVE_LIVE_OWNER_ROLE = "remove_live_owner_role"
    RESTRICT_POOL_ELIGIBILITY = "restrict_pool_eligibility"
    FORCE_RISK_OFF = "force_risk_off"
    REVIVE = "revive"


class EvolutionActorRole(str, Enum):
    EVOLUTION_CONTROLLER = "evolution_controller"
    REVIEWER_ON_DUTY = "reviewer_on_duty"
    REVIEWER = "reviewer"
    RISK_OWNER = "risk_owner"
    GOVERNANCE_COMMITTEE = "governance_committee"
    OPERATOR = "operator"
    AUTOMATED_GATE = "automated_gate"


class EvolutionTargetType(str, Enum):
    STRATEGY_SPEC = "strategy_spec"
    ALPHA_TEMPLATE = "alpha_template"
    CANDIDATE_ARTIFACT = "candidate_artifact"
    ALLOCATION_POLICY_ARTIFACT = "allocation_policy_artifact"
    PERSONA = "persona"
    PERSONA_CAPITAL_BINDING = "persona_capital_binding"
    CAPITAL_POOL = "capital_pool"


class ThresholdSignalType(str, Enum):
    PERFORMANCE_DEGRADATION = "performance_degradation"
    EXECUTION_DRIFT = "execution_drift"
    FEATURE_DRIFT = "feature_drift"
    HUMAN_CORRECTION = "human_correction"
    GOVERNANCE_INCIDENT = "governance_incident"
    MANUAL_REVIEW = "manual_review"


class ComparisonOperator(str, Enum):
    GT = "gt"
    GTE = "gte"
    LT = "lt"
    LTE = "lte"
    EQ = "eq"
    NEQ = "neq"


class ReviewStepType(str, Enum):
    REVIEWED = "reviewed"
    APPROVED = "approved"
    REJECTED = "rejected"
    CANCELED = "canceled"
    EXECUTED = "executed"


class ExecutionPlane(str, Enum):
    GOVERNANCE = "governance"
    DEPLOYMENT = "deployment"
    RUNTIME = "runtime"
    RESEARCH = "research"


class ExecutionStatus(str, Enum):
    SUBMITTED = "submitted"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    NOOP = "noop"


# ``submitted`` records an accepted dispatch intent, not an outcome.  Only a
# real downstream terminal readback may move an EvolutionDecision to
# ``executed`` (L12-EVO-001 acceptance: "Decision becomes executed only after
# real downstream terminal receipt"); a synthetic/stub ``submitted`` result is
# rejected by ``EvolutionDecision.execute()``.
TERMINAL_EXECUTION_STATUSES = {
    ExecutionStatus.SUCCEEDED,
    ExecutionStatus.FAILED,
    ExecutionStatus.NOOP,
}

# Tenant that owns every EvolutionDecision written before tenant identity was
# authoritative.  Legacy rows resolve here so single-active uniqueness, actor
# authority, and cooldown scoping have one non-null tenant to key on rather
# than a null that silently matches everything.
DEFAULT_TENANT_ID = "pantheon-default"


def normalize_tenant_id(value: Any) -> str:
    """Resolve any tenant input to the authoritative tenant identifier.

    ``None``/blank resolves to :data:`DEFAULT_TENANT_ID` so a legacy record and
    a caller that never learned about tenants land in the same tenant instead
    of forming a null tenant that compares unequal to itself.
    """
    text = "" if value is None else str(value).strip()
    return text or DEFAULT_TENANT_ID


REVIEW_OWNER_MATRIX: dict[RiskLevel, set[EvolutionActorRole]] = {
    RiskLevel.LOW: {
        EvolutionActorRole.REVIEWER_ON_DUTY,
        EvolutionActorRole.AUTOMATED_GATE,
    },
    RiskLevel.MEDIUM: {
        EvolutionActorRole.REVIEWER,
        EvolutionActorRole.RISK_OWNER,
    },
    RiskLevel.HIGH: {
        EvolutionActorRole.GOVERNANCE_COMMITTEE,
    },
}

APPROVAL_OWNER_MATRIX: dict[RiskLevel, set[EvolutionActorRole]] = {
    RiskLevel.LOW: {
        EvolutionActorRole.REVIEWER_ON_DUTY,
        EvolutionActorRole.AUTOMATED_GATE,
    },
    RiskLevel.MEDIUM: {
        # Policy (EVOLUTION_REVIEW_AND_THRESHOLDS.md §6.2): Risk Owner is the
        # required approval owner for medium-risk decisions. Operator may be
        # added as a *supplementary* approver when explicitly necessary, but
        # must not be listed here as a standalone approval path — doing so
        # would allow operator to approve without Risk Owner sign-off.
        EvolutionActorRole.RISK_OWNER,
    },
    RiskLevel.HIGH: {
        EvolutionActorRole.GOVERNANCE_COMMITTEE,
    },
}

PROPOSER_ROLES = {
    EvolutionActorRole.EVOLUTION_CONTROLLER,
    EvolutionActorRole.OPERATOR,
}
EXECUTION_ROLES = {
    EvolutionActorRole.EVOLUTION_CONTROLLER,
    EvolutionActorRole.OPERATOR,
}
CANCEL_ROLES = {
    EvolutionActorRole.OPERATOR,
    EvolutionActorRole.RISK_OWNER,
    EvolutionActorRole.GOVERNANCE_COMMITTEE,
}

LOW_RISK_ACTIONS = {
    EvolutionActionType.OBSERVE,
    EvolutionActionType.REVALIDATE,
    EvolutionActionType.RETRAIN,
    EvolutionActionType.MUTATE,
    EvolutionActionType.REQUIRE_MORE_DATA,
    EvolutionActionType.FLAG_FOR_REVIEW,
}
MEDIUM_RISK_ACTIONS = {
    EvolutionActionType.REDUCE_BUDGET,
    EvolutionActionType.TIGHTEN_RISK_POLICY,
    EvolutionActionType.MUTATE_PERSONA_ROUTE_POLICY,
    EvolutionActionType.MUTATE_CONSULT_POLICY,
}
HIGH_RISK_ACTIONS = {
    EvolutionActionType.RETIRE,
    EvolutionActionType.SPLIT_PERSONA,
    EvolutionActionType.MERGE_PERSONA,
    EvolutionActionType.REMOVE_LIVE_OWNER_ROLE,
    EvolutionActionType.RESTRICT_POOL_ELIGIBILITY,
    EvolutionActionType.FORCE_RISK_OFF,
    EvolutionActionType.REVIVE,
}
VALID_TARGET_STAGES = {"paper", "canary", "live", "frozen"}

# Discovery-persona paper scope (design §12.2 / §11 envelope).  Retiring a
# discovery strategy that only ever ran in paper moves no capital and no live
# runtime, so it is LOW risk and the automated gate may own it.  The marker
# lowers risk only for a paper-stage retire; the automated consumer still
# re-verifies the target against the persona/registry owners before acting,
# and everything outside the scope keeps its normal risk level and owners.
DISCOVERY_AUTO_SCOPE_METADATA_KEY = "discovery_auto_scope"
DISCOVERY_AUTO_RETIRE_TARGET_TYPES = {
    EvolutionTargetType.PERSONA,
    EvolutionTargetType.CANDIDATE_ARTIFACT,
    EvolutionTargetType.STRATEGY_SPEC,
}


def is_discovery_paper_retire(
    action_type: EvolutionActionType | str,
    *,
    target_type: EvolutionTargetType | str | None,
    target_stage: str | None,
    metadata: Mapping[str, Any] | None,
) -> bool:
    try:
        action = EvolutionActionType(action_type)
        target = EvolutionTargetType(target_type) if target_type is not None else None
    except ValueError:
        return False
    return bool(
        action == EvolutionActionType.RETIRE
        and target in DISCOVERY_AUTO_RETIRE_TARGET_TYPES
        and target_stage == "paper"
        and isinstance(metadata, Mapping)
        and metadata.get(DISCOVERY_AUTO_SCOPE_METADATA_KEY) is True
    )


# Operator decision 2026-12-11: paper-only operator decisions created by
# persona-svc (pool_envelope_publication or trial_admission) may be decided in
# one step with an operator memo and no governance approval_decision_id.
PAPER_OPERATOR_DECISION_KINDS = frozenset({
    "pool_envelope_publication",
    "trial_admission",
})
PAPER_OPERATOR_DECISION_ROLES = frozenset({"operator", "approver"})
PAPER_OPERATOR_DECISION_MARKER = "paper_operator_decision_without_governance_approval"
PAPER_OPERATOR_DECISION_CREATOR_ID = "persona-svc"
PAPER_AUTO_POLICY = "paper_auto_policy"
PAPER_AUTO_ACTOR = "paper-pool-operator-policy-2026-12-12"


def is_paper_operator_decision_scope(
    *,
    action_type: EvolutionActionType | str | None,
    created_by_id: str | None,
    created_by_role: EvolutionActorRole | str | None,
    metadata: Mapping[str, Any] | None,
    target_stage: str | None = None,
) -> bool:
    """Return True iff the record matches the 2026-12-11 paper-only operator scope."""
    action_val = (
        action_type.value
        if isinstance(action_type, EvolutionActionType)
        else str(action_type or "").strip()
    )
    role_val = (
        created_by_role.value
        if isinstance(created_by_role, EvolutionActorRole)
        else str(created_by_role or "").strip()
    )
    stage_val = str(target_stage or "").strip().lower()
    if stage_val and stage_val != "paper":
        return False
    if (
        action_val != EvolutionActionType.FLAG_FOR_REVIEW.value
        or str(created_by_id or "").strip() != PAPER_OPERATOR_DECISION_CREATOR_ID
        or role_val != EvolutionActorRole.EVOLUTION_CONTROLLER.value
        or not isinstance(metadata, Mapping)
    ):
        return False
    return (
        metadata.get("operator_required") is True
        and metadata.get("paper_only") is True
        and metadata.get("decision_kind") in PAPER_OPERATOR_DECISION_KINDS
    )


def infer_risk_level(
    action_type: EvolutionActionType | str,
    *,
    target_stage: str | None = None,
    discovery_paper_retire: bool = False,
) -> RiskLevel:
    action = EvolutionActionType(action_type)
    if action == EvolutionActionType.RETIRE and discovery_paper_retire:
        return RiskLevel.LOW
    if action in LOW_RISK_ACTIONS:
        return RiskLevel.LOW
    if action in MEDIUM_RISK_ACTIONS:
        return RiskLevel.MEDIUM
    if action == EvolutionActionType.FREEZE:
        if target_stage not in {"paper", "canary", "live"}:
            raise EvolutionDecisionError(
                "freeze requires target_stage to be one of: paper, canary, live"
            )
        if target_stage == "live":
            return RiskLevel.HIGH
        return RiskLevel.MEDIUM
    if action in HIGH_RISK_ACTIONS:
        return RiskLevel.HIGH
    raise EvolutionDecisionError(f"Unsupported action_type: {action_type}")


def _ensure_role_allowed(
    role: EvolutionActorRole | str,
    allowed: set[EvolutionActorRole],
    message: str,
) -> EvolutionActorRole:
    try:
        normalized = EvolutionActorRole(role)
    except ValueError as exc:
        allowed_labels = ", ".join(sorted(item.value for item in allowed))
        raise EvolutionDecisionError(
            f"{message}. '{role}' is not a recognized actor role. Allowed roles: {allowed_labels}"
        ) from exc
    if normalized not in allowed:
        allowed_labels = ", ".join(sorted(item.value for item in allowed))
        raise EvolutionDecisionError(f"{message}. Allowed roles: {allowed_labels}")
    return normalized


@dataclass
class ThresholdSnapshot:
    policy_source: str
    signal_type: ThresholdSignalType | str
    metric_name: str
    comparator: ComparisonOperator | str
    observed_value: Any
    threshold_value: Any
    window: Optional[str] = None
    breached: bool = True
    note: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["signal_type"] = (
            self.signal_type.value
            if isinstance(self.signal_type, ThresholdSignalType)
            else self.signal_type
        )
        payload["comparator"] = (
            self.comparator.value
            if isinstance(self.comparator, ComparisonOperator)
            else self.comparator
        )
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ThresholdSnapshot":
        return cls(
            policy_source=str(data["policy_source"]),
            signal_type=str(data["signal_type"]),
            metric_name=str(data["metric_name"]),
            comparator=str(data["comparator"]),
            observed_value=data.get("observed_value"),
            threshold_value=data.get("threshold_value"),
            window=data.get("window"),
            breached=bool(data.get("breached", True)),
            note=data.get("note"),
        )


@dataclass
class ReviewStep:
    step_type: ReviewStepType | str
    actor_role: EvolutionActorRole | str
    actor_id: str
    timestamp: str
    note: Optional[str] = None
    decision_mode: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "step_type": (
                self.step_type.value
                if isinstance(self.step_type, ReviewStepType)
                else self.step_type
            ),
            "actor_role": (
                self.actor_role.value
                if isinstance(self.actor_role, EvolutionActorRole)
                else self.actor_role
            ),
            "actor_id": self.actor_id,
            "timestamp": self.timestamp,
            "note": self.note,
        }
        if self.decision_mode is not None:
            payload["decision_mode"] = self.decision_mode
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ReviewStep":
        return cls(
            step_type=str(data["step_type"]),
            actor_role=str(data["actor_role"]),
            actor_id=str(data["actor_id"]),
            timestamp=str(data["timestamp"]),
            note=data.get("note"),
            decision_mode=data.get("decision_mode"),
        )


@dataclass
class ExecutionResult:
    status: ExecutionStatus | str
    plane: ExecutionPlane | str
    executed_at: str
    execution_ref_id: Optional[str] = None
    outcome_summary: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["status"] = self.status.value if isinstance(self.status, ExecutionStatus) else self.status
        payload["plane"] = self.plane.value if isinstance(self.plane, ExecutionPlane) else self.plane
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ExecutionResult":
        return cls(
            status=str(data["status"]),
            plane=str(data["plane"]),
            executed_at=str(data["executed_at"]),
            execution_ref_id=data.get("execution_ref_id"),
            outcome_summary=data.get("outcome_summary"),
        )


@dataclass
class EvolutionDecision:
    decision_id: str
    target_type: EvolutionTargetType | str
    target_id: str
    target_version: str
    action_type: EvolutionActionType | str
    decision_state: EvolutionDecisionState | str
    risk_level: RiskLevel | str
    created_at: str
    created_by_role: EvolutionActorRole | str
    created_by_id: str
    rationale: str
    approval_decision_id: Optional[str] = None
    evidence_refs: List[EvidenceRef] = field(default_factory=list)
    threshold_snapshots: List[ThresholdSnapshot] = field(default_factory=list)
    review_chain: List[ReviewStep] = field(default_factory=list)
    linked_postmortem_id: Optional[str] = None
    linked_incident_id: Optional[str] = None
    capital_pool_id: Optional[str] = None
    persona_id: Optional[str] = None
    target_stage: Optional[str] = None
    cooldown_started_at: Optional[str] = None
    cooldown_ends_at: Optional[str] = None
    observation_window_started_at: Optional[str] = None
    observation_window_ends_at: Optional[str] = None
    execution_result: Optional[ExecutionResult] = None
    superseded_by: Optional[str] = None
    supersedes_decision_id: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    # Authoritative owning tenant.  Declared last so existing positional
    # construction keeps working; normalized in __post_init__ so no in-memory
    # decision can carry a null/blank tenant.
    tenant_id: str = DEFAULT_TENANT_ID

    def __post_init__(self) -> None:
        self.tenant_id = normalize_tenant_id(self.tenant_id)

    def assert_actor_tenant(self, actor_tenant_id: Any) -> str:
        """Fail closed when an actor from another tenant acts on this decision.

        The actor's tenant is normalized the same way the decision's is, so a
        caller that supplies no tenant is treated as the default tenant.  That
        keeps single-tenant callers working while making a cross-tenant actor
        on a non-default decision an explicit authority error rather than a
        silent write.
        """
        resolved = normalize_tenant_id(actor_tenant_id)
        if resolved != self.tenant_id:
            raise EvolutionDecisionError(
                f"actor tenant '{resolved}' is not authorized to act on EvolutionDecision "
                f"{self.decision_id} owned by tenant '{self.tenant_id}'"
            )
        return resolved

    @classmethod
    def create_proposed(
        cls,
        *,
        decision_id: str,
        target_type: EvolutionTargetType | str,
        target_id: str,
        target_version: str,
        action_type: EvolutionActionType | str,
        rationale: str,
        created_by_id: str,
        created_by_role: EvolutionActorRole | str = EvolutionActorRole.EVOLUTION_CONTROLLER,
        risk_level: RiskLevel | str | None = None,
        evidence_refs: List[EvidenceRef] | None = None,
        threshold_snapshots: List[ThresholdSnapshot] | None = None,
        linked_postmortem_id: str | None = None,
        linked_incident_id: str | None = None,
        capital_pool_id: str | None = None,
        persona_id: str | None = None,
        target_stage: str | None = None,
        metadata: Dict[str, Any] | None = None,
        tenant_id: str | None = None,
    ) -> "EvolutionDecision":
        proposer = _ensure_role_allowed(
            created_by_role,
            PROPOSER_ROLES,
            "created_by_role is not allowed to propose EvolutionDecision",
        )
        resolved_risk = risk_level or infer_risk_level(
            action_type,
            target_stage=target_stage,
            discovery_paper_retire=is_discovery_paper_retire(
                action_type,
                target_type=target_type,
                target_stage=target_stage,
                metadata=metadata,
            ),
        )
        return cls(
            decision_id=decision_id,
            target_type=target_type,
            target_id=target_id,
            target_version=target_version,
            action_type=action_type,
            decision_state=EvolutionDecisionState.PROPOSED,
            risk_level=resolved_risk,
            created_at=utc_now(),
            created_by_role=proposer,
            created_by_id=created_by_id,
            rationale=rationale,
            evidence_refs=list(evidence_refs or []),
            threshold_snapshots=list(threshold_snapshots or []),
            linked_postmortem_id=linked_postmortem_id,
            linked_incident_id=linked_incident_id,
            capital_pool_id=capital_pool_id,
            persona_id=persona_id,
            target_stage=target_stage,
            metadata=metadata,
            tenant_id=normalize_tenant_id(tenant_id),
        )

    def mark_reviewed(
        self,
        actor_role: EvolutionActorRole | str,
        actor_id: str,
        approval_decision_id: str,
        *,
        note: str | None = None,
        reviewed_at: str | None = None,
        actor_tenant_id: str | None = None,
    ) -> None:
        self.assert_actor_tenant(actor_tenant_id)
        if self.decision_state != EvolutionDecisionState.PROPOSED:
            raise EvolutionDecisionError(
                f"Can only mark reviewed from proposed, got {self.decision_state!r}"
            )
        role = _ensure_role_allowed(
            actor_role,
            REVIEW_OWNER_MATRIX[RiskLevel(self.risk_level)],
            "actor_role is not authorized to review this risk level",
        )
        self.decision_state = EvolutionDecisionState.REVIEWED
        self.approval_decision_id = approval_decision_id
        self.review_chain.append(
            ReviewStep(
                step_type=ReviewStepType.REVIEWED,
                actor_role=role,
                actor_id=actor_id,
                timestamp=reviewed_at or utc_now(),
                note=note,
            )
        )

    def approve(
        self,
        actor_role: EvolutionActorRole | str,
        actor_id: str,
        *,
        approval_decision_id: str | None = None,
        note: str | None = None,
        approved_at: str | None = None,
        actor_tenant_id: str | None = None,
    ) -> None:
        self.assert_actor_tenant(actor_tenant_id)
        if self.decision_state != EvolutionDecisionState.REVIEWED:
            raise EvolutionDecisionError(
                f"Can only approve from reviewed, got {self.decision_state!r}"
            )
        role = _ensure_role_allowed(
            actor_role,
            APPROVAL_OWNER_MATRIX[RiskLevel(self.risk_level)],
            "actor_role is not authorized to approve this risk level",
        )
        if approval_decision_id:
            self.approval_decision_id = approval_decision_id
        self.decision_state = EvolutionDecisionState.APPROVED
        self.review_chain.append(
            ReviewStep(
                step_type=ReviewStepType.APPROVED,
                actor_role=role,
                actor_id=actor_id,
                timestamp=approved_at or utc_now(),
                note=note,
            )
        )

    def reject(
        self,
        actor_role: EvolutionActorRole | str,
        actor_id: str,
        *,
        approval_decision_id: str | None = None,
        note: str,
        rejected_at: str | None = None,
        actor_tenant_id: str | None = None,
    ) -> None:
        self.assert_actor_tenant(actor_tenant_id)
        if self.decision_state != EvolutionDecisionState.REVIEWED:
            raise EvolutionDecisionError(
                f"Can only reject from reviewed, got {self.decision_state!r}"
            )
        allowed = REVIEW_OWNER_MATRIX[RiskLevel(self.risk_level)] | APPROVAL_OWNER_MATRIX[RiskLevel(self.risk_level)]
        role = _ensure_role_allowed(
            actor_role,
            allowed,
            "actor_role is not authorized to reject this risk level",
        )
        if approval_decision_id:
            self.approval_decision_id = approval_decision_id
        self.decision_state = EvolutionDecisionState.REJECTED
        self.review_chain.append(
            ReviewStep(
                step_type=ReviewStepType.REJECTED,
                actor_role=role,
                actor_id=actor_id,
                timestamp=rejected_at or utc_now(),
                note=note,
            )
        )

    def is_paper_operator_decision(self) -> bool:
        return is_paper_operator_decision_scope(
            action_type=self.action_type,
            created_by_id=self.created_by_id,
            created_by_role=self.created_by_role,
            metadata=self.metadata,
            target_stage=self.target_stage,
        )

    def _paper_policy_note(self) -> str:
        metadata = self.metadata or {}
        return " ".join(
            f"{key}={metadata[key]}"
            for key in ("reason", "consultation_request_id", "consultation_memo_id")
            if metadata.get(key)
        )

    def apply_paper_operator_policy(self, *, actor_tenant_id: str) -> None:
        """Approve only an untouched paper escalation, using the stored consultation evidence."""
        self.assert_actor_tenant(actor_tenant_id)
        if not self.is_paper_operator_decision():
            raise PaperOperatorScopeError("Outside the paper operator policy scope")
        if (self.decision_state != EvolutionDecisionState.PROPOSED
                or self.review_chain or self.approval_decision_id):
            raise PaperOperatorConflictError("Paper policy requires an untouched proposal")
        if not self.metadata.get("reason") or not self.metadata.get("consultation_request_id"):
            raise EvolutionDecisionError("Paper policy requires the consultation reason and request id")
        self.review_chain.append(ReviewStep(
            step_type=ReviewStepType.APPROVED,
            actor_role=EvolutionActorRole.EVOLUTION_CONTROLLER,
            actor_id=PAPER_AUTO_ACTOR,
            timestamp=utc_now(),
            note=self._paper_policy_note(),
            decision_mode=PAPER_AUTO_POLICY,
        ))
        self.decision_state = EvolutionDecisionState.APPROVED

    def decide_paper_operator(
        self,
        action: str,
        actor_role: EvolutionActorRole | str,
        actor_id: str,
        *,
        memo: str,
        decided_at: str | None = None,
        actor_tenant_id: str | None = None,
    ) -> None:
        """Record a one-step paper-only operator approve/reject decision without governance approval."""
        self.assert_actor_tenant(actor_tenant_id)
        if not self.is_paper_operator_decision():
            raise PaperOperatorScopeError(
                f"EvolutionDecision {self.decision_id} is outside the paper-only operator decision scope"
            )
        current_state = EvolutionDecisionState(self.decision_state)
        if current_state not in {
            EvolutionDecisionState.PROPOSED,
            EvolutionDecisionState.REVIEWED,
        }:
            raise PaperOperatorConflictError(
                f"Paper operator decision {self.decision_id} is already {current_state.value}; "
                "only proposed or reviewed decisions can be decided"
            )
        normalized_action = str(action or "").strip().lower()
        if normalized_action not in {"approve", "reject"}:
            raise EvolutionDecisionError(
                f"Paper operator decision action must be 'approve' or 'reject', got {action!r}"
            )
        role_value = (
            actor_role.value
            if isinstance(actor_role, EvolutionActorRole)
            else str(actor_role or "").strip()
        )
        if role_value not in PAPER_OPERATOR_DECISION_ROLES:
            allowed_labels = ", ".join(sorted(PAPER_OPERATOR_DECISION_ROLES))
            raise PaperOperatorScopeError(
                f"actor_role '{role_value}' is not authorized for paper operator decisions. "
                f"Allowed roles: {allowed_labels}"
            )
        clean_actor_id = str(actor_id or "").strip()
        if not clean_actor_id:
            raise EvolutionDecisionError("actor_id is required for paper operator decision")
        clean_memo = str(memo or "").strip()
        if not clean_memo:
            raise EvolutionDecisionError("memo is required for paper operator decision")

        # Never invent an approval_decision_id: keep whatever is already stored (None if proposed).
        if normalized_action == "approve":
            self.decision_state = EvolutionDecisionState.APPROVED
            step_type = ReviewStepType.APPROVED
        else:
            self.decision_state = EvolutionDecisionState.REJECTED
            step_type = ReviewStepType.REJECTED

        self.review_chain.append(
            ReviewStep(
                step_type=step_type,
                actor_role=role_value,
                actor_id=clean_actor_id,
                timestamp=decided_at or utc_now(),
                note=clean_memo,
                decision_mode=PAPER_OPERATOR_DECISION_MARKER,
            )
        )

    def execute(
        self,
        actor_role: EvolutionActorRole | str,
        actor_id: str,
        execution_result: ExecutionResult,
        *,
        cooldown_started_at: str | None = None,
        cooldown_ends_at: str,
        observation_window_started_at: str | None = None,
        observation_window_ends_at: str,
        note: str | None = None,
        actor_tenant_id: str | None = None,
    ) -> None:
        self.assert_actor_tenant(actor_tenant_id)
        if self.decision_state != EvolutionDecisionState.APPROVED:
            raise EvolutionDecisionError(
                f"Can only execute from approved, got {self.decision_state!r}"
            )
        role = _ensure_role_allowed(
            actor_role,
            EXECUTION_ROLES,
            "actor_role is not allowed to execute EvolutionDecision",
        )
        try:
            status = ExecutionStatus(execution_result.status)
        except ValueError as exc:
            raise EvolutionDecisionError(
                f"Invalid execution_result.status: {execution_result.status!r}"
            ) from exc
        if status not in TERMINAL_EXECUTION_STATUSES:
            raise EvolutionDecisionError(
                "EvolutionDecision cannot be executed on a non-terminal execution result: "
                f"status={status.value!r} records a dispatch intent, not a downstream outcome. "
                "Supply a real downstream terminal receipt "
                f"(one of {sorted(item.value for item in TERMINAL_EXECUTION_STATUSES)})."
            )
        if not str(execution_result.execution_ref_id or "").strip():
            raise EvolutionDecisionError(
                "execution_result.execution_ref_id is required to execute: a terminal receipt "
                "must cite the downstream record it was read back from"
            )
        executed_at = execution_result.executed_at
        self.decision_state = EvolutionDecisionState.EXECUTED
        self.execution_result = execution_result
        self.cooldown_started_at = cooldown_started_at or executed_at
        self.cooldown_ends_at = cooldown_ends_at
        self.observation_window_started_at = observation_window_started_at or executed_at
        self.observation_window_ends_at = observation_window_ends_at
        self.review_chain.append(
            ReviewStep(
                step_type=ReviewStepType.EXECUTED,
                actor_role=role,
                actor_id=actor_id,
                timestamp=executed_at,
                note=note,
            )
        )

    def cancel(
        self,
        actor_role: EvolutionActorRole | str,
        actor_id: str,
        *,
        note: str,
        canceled_at: str | None = None,
        actor_tenant_id: str | None = None,
    ) -> None:
        self.assert_actor_tenant(actor_tenant_id)
        if self.decision_state not in {
            EvolutionDecisionState.PROPOSED,
            EvolutionDecisionState.REVIEWED,
            EvolutionDecisionState.APPROVED,
        }:
            raise EvolutionDecisionError(
                f"Can only cancel from proposed/reviewed/approved, got {self.decision_state!r}"
            )
        role = _ensure_role_allowed(
            actor_role,
            CANCEL_ROLES,
            "actor_role is not allowed to cancel EvolutionDecision",
        )
        self.decision_state = EvolutionDecisionState.CANCELED
        self.review_chain.append(
            ReviewStep(
                step_type=ReviewStepType.CANCELED,
                actor_role=role,
                actor_id=actor_id,
                timestamp=canceled_at or utc_now(),
                note=note,
            )
        )

    def supersede(self, superseded_by: str) -> None:
        if self.decision_state == EvolutionDecisionState.SUPERSEDED:
            raise EvolutionDecisionError("Decision is already superseded")
        if superseded_by == self.decision_id:
            raise EvolutionDecisionError("superseded_by cannot equal decision_id")
        self.superseded_by = superseded_by
        self.decision_state = EvolutionDecisionState.SUPERSEDED

    def active_until(self) -> datetime | None:
        bounds = [
            _parse_timestamp(self.cooldown_ends_at),
            _parse_timestamp(self.observation_window_ends_at),
        ]
        active_bounds = [bound for bound in bounds if bound is not None]
        if not active_bounds:
            return None
        return max(active_bounds)

    def is_active(self, *, as_of: str | None = None) -> bool:
        state = EvolutionDecisionState(self.decision_state)
        # A policy disposition has no Evolution execution phase. Keeping it active
        # would permanently block the next escalation for the same persona.
        if (state == EvolutionDecisionState.APPROVED and self.is_paper_operator_decision()
                and len(self.review_chain) == 1 and self.review_chain[0].decision_mode == PAPER_AUTO_POLICY):
            return False
        if state in {
            EvolutionDecisionState.PROPOSED,
            EvolutionDecisionState.REVIEWED,
            EvolutionDecisionState.APPROVED,
        }:
            return True
        if state != EvolutionDecisionState.EXECUTED:
            return False
        active_end = self.active_until()
        if active_end is None:
            return False
        compare_at = _parse_timestamp(as_of) or datetime.now(timezone.utc)
        return compare_at <= active_end

    def validate(self) -> List[str]:
        errors: List[str] = []
        required = {
            "decision_id": self.decision_id,
            "target_id": self.target_id,
            "target_version": self.target_version,
            "created_at": self.created_at,
            "created_by_id": self.created_by_id,
            "rationale": self.rationale,
        }
        for field_name, value in required.items():
            if value in (None, ""):
                errors.append(f"{field_name} is required")

        if not isinstance(self.tenant_id, str) or not self.tenant_id.strip():
            errors.append("tenant_id is required and must be a non-empty string")
        elif self.tenant_id != self.tenant_id.strip():
            errors.append("tenant_id must not carry leading or trailing whitespace")

        try:
            EvolutionTargetType(self.target_type)
        except ValueError:
            errors.append(f"Invalid target_type: {self.target_type}")

        action: EvolutionActionType | None
        try:
            action = EvolutionActionType(self.action_type)
        except ValueError:
            errors.append(f"Invalid action_type: {self.action_type}")
            action = None

        state: EvolutionDecisionState | None
        try:
            state = EvolutionDecisionState(self.decision_state)
        except ValueError:
            errors.append(f"Invalid decision_state: {self.decision_state}")
            state = None

        try:
            risk = RiskLevel(self.risk_level)
        except ValueError:
            errors.append(f"Invalid risk_level: {self.risk_level}")
            risk = None

        try:
            proposer_role = EvolutionActorRole(self.created_by_role)
        except ValueError:
            errors.append(f"Invalid created_by_role: {self.created_by_role}")
            proposer_role = None
        else:
            if proposer_role not in PROPOSER_ROLES:
                errors.append(
                    f"created_by_role '{proposer_role.value}' is not allowed to propose EvolutionDecision"
                )

        if self.target_stage:
            if self.target_stage not in VALID_TARGET_STAGES:
                errors.append(
                    f"Invalid target_stage: {self.target_stage}. Must be one of {sorted(VALID_TARGET_STAGES)}"
                )
            if action == EvolutionActionType.FREEZE and self.target_stage == "frozen":
                errors.append("freeze target_stage must be paper, canary, or live")

        if action == EvolutionActionType.FREEZE and not self.target_stage:
            errors.append("freeze action_type requires target_stage")

        if action is not None and risk is not None:
            try:
                inferred = infer_risk_level(
                    action,
                    target_stage=self.target_stage,
                    discovery_paper_retire=is_discovery_paper_retire(
                        action,
                        target_type=self.target_type,
                        target_stage=self.target_stage,
                        metadata=self.metadata,
                    ),
                )
            except EvolutionDecisionError as exc:
                errors.append(str(exc))
            else:
                if inferred != risk:
                    errors.append(
                        f"risk_level mismatch: expected {inferred.value} for action_type '{action.value}', got {risk.value}"
                    )

        if not (
            self.evidence_refs
            or self.threshold_snapshots
            or self.linked_postmortem_id
            or self.linked_incident_id
        ):
            errors.append(
                "At least one evidence link is required: evidence_refs, threshold_snapshots, linked_postmortem_id, or linked_incident_id"
            )

        for idx, ref in enumerate(self.evidence_refs):
            if not ref.ref_id:
                errors.append(f"evidence_refs[{idx}].ref_id is required")
            try:
                EvidenceRefType(ref.ref_type)
            except ValueError:
                errors.append(f"evidence_refs[{idx}].ref_type is invalid: {ref.ref_type}")

        for idx, snap in enumerate(self.threshold_snapshots):
            if not snap.policy_source:
                errors.append(f"threshold_snapshots[{idx}].policy_source is required")
            if not snap.metric_name:
                errors.append(f"threshold_snapshots[{idx}].metric_name is required")
            try:
                ThresholdSignalType(snap.signal_type)
            except ValueError:
                errors.append(
                    f"threshold_snapshots[{idx}].signal_type is invalid: {snap.signal_type}"
                )
            try:
                ComparisonOperator(snap.comparator)
            except ValueError:
                errors.append(
                    f"threshold_snapshots[{idx}].comparator is invalid: {snap.comparator}"
                )

        in_paper_op_scope = self.is_paper_operator_decision()
        has_paper_operator_step = False
        seen_steps: list[ReviewStepType] = []
        for idx, step in enumerate(self.review_chain):
            step_type: ReviewStepType | None = None
            try:
                step_type = ReviewStepType(step.step_type)
                seen_steps.append(step_type)
            except ValueError:
                errors.append(f"review_chain[{idx}].step_type is invalid: {step.step_type}")
            if step.decision_mode is not None:
                role_str = (
                    step.actor_role.value
                    if isinstance(step.actor_role, EvolutionActorRole)
                    else str(step.actor_role or "").strip()
                )
                if step.decision_mode == PAPER_AUTO_POLICY:
                    if (not in_paper_op_scope or step_type != ReviewStepType.APPROVED
                            or role_str != EvolutionActorRole.EVOLUTION_CONTROLLER.value
                            or step.actor_id != PAPER_AUTO_ACTOR or idx != 0
                            or (state == EvolutionDecisionState.APPROVED and len(self.review_chain) != 1)
                            or state in {EvolutionDecisionState.PROPOSED, EvolutionDecisionState.REVIEWED,
                                         EvolutionDecisionState.REJECTED}
                            or not self.metadata.get("reason") or not self.metadata.get("consultation_request_id")
                            or step.note != self._paper_policy_note()):
                        errors.append(f"review_chain[{idx}] invalid paper auto policy approval")
                    elif state == EvolutionDecisionState.APPROVED:
                        has_paper_operator_step = True
                elif step.decision_mode != PAPER_OPERATOR_DECISION_MARKER:
                    errors.append(
                        f"review_chain[{idx}].decision_mode is invalid: {step.decision_mode}"
                    )
                elif not in_paper_op_scope:
                    errors.append(
                        f"review_chain[{idx}].decision_mode '{PAPER_OPERATOR_DECISION_MARKER}' "
                        "is only allowed for in-scope paper operator decisions"
                    )
                elif step_type not in {ReviewStepType.APPROVED, ReviewStepType.REJECTED}:
                    errors.append(
                        f"review_chain[{idx}].step_type must be approved or rejected for paper operator decision"
                    )
                elif role_str not in PAPER_OPERATOR_DECISION_ROLES:
                    errors.append(
                        f"review_chain[{idx}].actor_role '{role_str}' is not allowed for paper operator decision"
                    )
                elif not str(step.note or "").strip():
                    errors.append(
                        f"review_chain[{idx}].note is required for paper operator decision"
                    )
                else:
                    has_paper_operator_step = True
            else:
                try:
                    role = EvolutionActorRole(step.actor_role)
                except ValueError:
                    errors.append(f"review_chain[{idx}].actor_role is invalid: {step.actor_role}")
                else:
                    if risk is not None and step_type == ReviewStepType.REVIEWED:
                        if role not in REVIEW_OWNER_MATRIX[risk]:
                            errors.append(
                                f"review_chain[{idx}].actor_role '{role.value}' cannot review risk '{risk.value}'"
                            )
                    if risk is not None and step_type == ReviewStepType.APPROVED:
                        if role not in APPROVAL_OWNER_MATRIX[risk]:
                            errors.append(
                                f"review_chain[{idx}].actor_role '{role.value}' cannot approve risk '{risk.value}'"
                            )
            if not step.actor_id:
                errors.append(f"review_chain[{idx}].actor_id is required")
            if not step.timestamp:
                errors.append(f"review_chain[{idx}].timestamp is required")

        has_reviewed = ReviewStepType.REVIEWED in seen_steps
        has_approved = ReviewStepType.APPROVED in seen_steps
        has_rejected = ReviewStepType.REJECTED in seen_steps
        has_executed = ReviewStepType.EXECUTED in seen_steps

        if state in {
            EvolutionDecisionState.REVIEWED,
            EvolutionDecisionState.APPROVED,
            EvolutionDecisionState.REJECTED,
            EvolutionDecisionState.EXECUTED,
        }:
            paper_op_bypass = (
                in_paper_op_scope
                and has_paper_operator_step
                and state in {EvolutionDecisionState.APPROVED, EvolutionDecisionState.REJECTED}
            )
            if not paper_op_bypass:
                if not self.approval_decision_id:
                    errors.append("approval_decision_id is required once review has started")
                if not has_reviewed:
                    errors.append("review_chain must contain a reviewed step once state reaches reviewed or beyond")

        if state == EvolutionDecisionState.APPROVED and not has_approved:
            errors.append("approved state requires an approved step in review_chain")

        if state == EvolutionDecisionState.REJECTED and not has_rejected:
            errors.append("rejected state requires a rejected step in review_chain")

        if state == EvolutionDecisionState.EXECUTED:
            if not has_approved:
                errors.append("executed state requires an approved step in review_chain")
            if not has_executed:
                errors.append("executed state requires an executed step in review_chain")
            if self.execution_result is None:
                errors.append("execution_result is required for executed state")
            if not self.cooldown_started_at or not self.cooldown_ends_at:
                errors.append("executed state requires cooldown_started_at and cooldown_ends_at")
            if not self.observation_window_started_at or not self.observation_window_ends_at:
                errors.append(
                    "executed state requires observation_window_started_at and observation_window_ends_at"
                )

        if state != EvolutionDecisionState.EXECUTED and self.execution_result is not None:
            errors.append("execution_result is only allowed when decision_state == executed")

        if self.execution_result is not None:
            try:
                execution_status = ExecutionStatus(self.execution_result.status)
            except ValueError:
                errors.append(f"Invalid execution_result.status: {self.execution_result.status}")
            else:
                if (
                    state == EvolutionDecisionState.EXECUTED
                    and execution_status not in TERMINAL_EXECUTION_STATUSES
                ):
                    errors.append(
                        "executed state requires a terminal downstream execution_result.status "
                        f"(one of {sorted(item.value for item in TERMINAL_EXECUTION_STATUSES)}), "
                        f"got '{execution_status.value}'"
                    )
                if state == EvolutionDecisionState.EXECUTED and not str(
                    self.execution_result.execution_ref_id or ""
                ).strip():
                    errors.append(
                        "executed state requires execution_result.execution_ref_id citing the "
                        "downstream record the terminal receipt was read back from"
                    )
            try:
                ExecutionPlane(self.execution_result.plane)
            except ValueError:
                errors.append(f"Invalid execution_result.plane: {self.execution_result.plane}")
            if not self.execution_result.executed_at:
                errors.append("execution_result.executed_at is required")

        if any(
            value is not None
            for value in (
                self.cooldown_started_at,
                self.cooldown_ends_at,
                self.observation_window_started_at,
                self.observation_window_ends_at,
            )
        ):
            cooldown_start = _parse_timestamp(self.cooldown_started_at)
            cooldown_end = _parse_timestamp(self.cooldown_ends_at)
            observation_start = _parse_timestamp(self.observation_window_started_at)
            observation_end = _parse_timestamp(self.observation_window_ends_at)
            if cooldown_start is None or cooldown_end is None:
                errors.append("cooldown window must include valid start and end timestamps")
            elif cooldown_end <= cooldown_start:
                errors.append("cooldown_ends_at must be after cooldown_started_at")
            if observation_start is None or observation_end is None:
                errors.append("observation window must include valid start and end timestamps")
            elif observation_end <= observation_start:
                errors.append("observation_window_ends_at must be after observation_window_started_at")

        if state == EvolutionDecisionState.SUPERSEDED and not self.superseded_by:
            errors.append("superseded state requires superseded_by")

        return errors

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["target_type"] = (
            self.target_type.value if isinstance(self.target_type, EvolutionTargetType) else self.target_type
        )
        payload["action_type"] = (
            self.action_type.value if isinstance(self.action_type, EvolutionActionType) else self.action_type
        )
        payload["decision_state"] = (
            self.decision_state.value
            if isinstance(self.decision_state, EvolutionDecisionState)
            else self.decision_state
        )
        payload["risk_level"] = self.risk_level.value if isinstance(self.risk_level, RiskLevel) else self.risk_level
        payload["created_by_role"] = (
            self.created_by_role.value
            if isinstance(self.created_by_role, EvolutionActorRole)
            else self.created_by_role
        )
        payload["evidence_refs"] = [
            ref.to_dict() if isinstance(ref, EvidenceRef) else ref for ref in self.evidence_refs
        ]
        payload["threshold_snapshots"] = [
            snap.to_dict() if isinstance(snap, ThresholdSnapshot) else snap
            for snap in self.threshold_snapshots
        ]
        payload["review_chain"] = [
            step.to_dict() if isinstance(step, ReviewStep) else step for step in self.review_chain
        ]
        if self.execution_result:
            payload["execution_result"] = (
                self.execution_result.to_dict()
                if isinstance(self.execution_result, ExecutionResult)
                else self.execution_result
            )
        return payload

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EvolutionDecision":
        return cls(
            decision_id=str(data["decision_id"]),
            target_type=str(data["target_type"]),
            target_id=str(data["target_id"]),
            target_version=str(data["target_version"]),
            action_type=str(data["action_type"]),
            decision_state=str(data["decision_state"]),
            risk_level=str(data["risk_level"]),
            created_at=str(data["created_at"]),
            created_by_role=str(data["created_by_role"]),
            created_by_id=str(data["created_by_id"]),
            rationale=str(data["rationale"]),
            approval_decision_id=data.get("approval_decision_id"),
            evidence_refs=[
                EvidenceRef.from_dict(item) if isinstance(item, Mapping) else item
                for item in data.get("evidence_refs", [])
            ],
            threshold_snapshots=[
                ThresholdSnapshot.from_dict(item) if isinstance(item, Mapping) else item
                for item in data.get("threshold_snapshots", [])
            ],
            review_chain=[
                ReviewStep.from_dict(item) if isinstance(item, Mapping) else item
                for item in data.get("review_chain", [])
            ],
            linked_postmortem_id=data.get("linked_postmortem_id"),
            linked_incident_id=data.get("linked_incident_id"),
            capital_pool_id=data.get("capital_pool_id"),
            persona_id=data.get("persona_id"),
            target_stage=data.get("target_stage"),
            cooldown_started_at=data.get("cooldown_started_at"),
            cooldown_ends_at=data.get("cooldown_ends_at"),
            observation_window_started_at=data.get("observation_window_started_at"),
            observation_window_ends_at=data.get("observation_window_ends_at"),
            execution_result=ExecutionResult.from_dict(data["execution_result"])
            if isinstance(data.get("execution_result"), Mapping)
            else None,
            superseded_by=data.get("superseded_by"),
            supersedes_decision_id=data.get("supersedes_decision_id"),
            metadata=data.get("metadata"),
            tenant_id=normalize_tenant_id(data.get("tenant_id")),
        )

    @classmethod
    def from_json(cls, payload: str) -> "EvolutionDecision":
        return cls.from_dict(json.loads(payload))


_SCHEMA_PATH = Path(__file__).parent / "evolution_decision.schema.json"


def validate_evolution_decision_json(data: Mapping[str, Any]) -> List[str]:
    errors: List[str] = []
    required = [
        "decision_id",
        "target_type",
        "target_id",
        "target_version",
        "action_type",
        "decision_state",
        "risk_level",
        "created_at",
        "created_by_role",
        "created_by_id",
        "rationale",
    ]
    for key in required:
        if not data.get(key):
            errors.append(f"Missing required field: {key}")
    if errors:
        return errors
    try:
        decision = EvolutionDecision.from_dict(data)
    except Exception as exc:  # pragma: no cover - defensive parse guard
        errors.append(str(exc))
        return errors
    return decision.validate()


def validate_evolution_decision(decision: EvolutionDecision) -> List[str]:
    return decision.validate()


def _target_type_value(decision: EvolutionDecision) -> str:
    target_type = decision.target_type
    return target_type.value if isinstance(target_type, EvolutionTargetType) else target_type


class EvolutionDecisionStore:
    """EvolutionDecision store with authoritative JSON/Postgres persistence.

    JSON-backed instances coordinate through a path-scoped thread lock and an
    advisory file lock.  Every write reloads the latest durable snapshot while
    holding both locks, applies the mutation, and atomically replaces the data
    file only after it has been flushed.  This makes two workers pointing at
    the same file a serialized read-modify-write sequence instead of a
    last-snapshot-wins race.

    Postgres-backed instances take a table lock around the complete
    read/validate/upsert transaction.  The single-active invariant is therefore
    authoritative across service replicas, not an in-process preflight check.
    """

    _path_locks_guard = threading.Lock()
    _path_locks: Dict[str, threading.RLock] = {}

    def __init__(
        self,
        storage_path: Optional[str] = None,
        *,
        incident_store: Any | None = None,
        backend: str | None = None,
        dsn: str | None = None,
        table_name: str = "evolution.decisions",
    ) -> None:
        normalized_backend = str(
            backend or ("json" if storage_path else "memory")
        ).strip().lower()
        if normalized_backend not in {"memory", "json", "postgres"}:
            raise ValueError("EvolutionDecisionStore backend must be memory, json, or postgres")
        if normalized_backend == "json" and not storage_path:
            raise ValueError("EvolutionDecisionStore JSON backend requires storage_path")
        if normalized_backend == "postgres" and not str(dsn or "").strip():
            raise ValueError("EvolutionDecisionStore Postgres backend requires a DSN")

        self.backend = normalized_backend
        self._storage_path = (
            Path(storage_path) if normalized_backend == "json" and storage_path else None
        )
        self._incident_store = incident_store
        self._postgres_store = (
            PostgresJsonOwnerStore(
                dsn=str(dsn),
                table=table_name,
                owner_service="evolution-svc",
                bootstrap=True,
            )
            if normalized_backend == "postgres"
            else None
        )
        self._decisions: Dict[str, EvolutionDecision] = {}
        # Stat signature of the durable JSON file that ``_decisions`` mirrors.
        self._loaded_signature: tuple[int, int, int] | None = None
        self._memory_lock = threading.RLock()
        self._thread_lock = self._lock_for_path(self._storage_path)
        self._lock_path = (
            self._storage_path.with_name(f".{self._storage_path.name}.lock")
            if self._storage_path
            else None
        )
        if self._storage_path and self._storage_path.exists():
            self._load()

    @classmethod
    def _lock_for_path(cls, path: Path | None) -> threading.RLock:
        if path is None:
            return threading.RLock()
        key = str(path.expanduser().resolve())
        with cls._path_locks_guard:
            lock = cls._path_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                cls._path_locks[key] = lock
            return lock

    @contextmanager
    def _locked(self, *, exclusive: bool) -> Iterator[None]:
        if self._storage_path is None or self._lock_path is None:
            with self._memory_lock:
                yield
            return

        with self._thread_lock:
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                if fcntl is not None:
                    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
                    fcntl.flock(descriptor, mode)
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)

    @staticmethod
    def _fingerprint(decision: EvolutionDecision) -> str:
        return json.dumps(
            decision.to_dict(),
            sort_keys=True,
            separators=(",", ":"),
        )

    @classmethod
    def _copy_for_caller(cls, decision: EvolutionDecision) -> EvolutionDecision:
        copied = EvolutionDecision.from_dict(decision.to_dict())
        setattr(copied, "_store_snapshot", cls._fingerprint(decision))
        return copied

    def put(self, decision: EvolutionDecision) -> None:
        errors = validate_evolution_decision(decision)
        if errors:
            raise EvolutionDecisionError(f"Invalid EvolutionDecision: {errors}")
        if self._postgres_store is not None:
            self._put_postgres(decision)
            self._sync_postmortem_link(decision)
            return

        expected_snapshot = getattr(decision, "_store_snapshot", None)
        with self._locked(exclusive=True):
            if self._storage_path is not None:
                self._load_unlocked()
            durable_before = dict(self._decisions)
            try:
                current = self._decisions.get(decision.decision_id)
                if current is None and expected_snapshot is not None:
                    raise EvolutionDecisionError(
                        "concurrent modification detected: EvolutionDecision was removed"
                    )
                if current is not None:
                    current_snapshot = self._fingerprint(current)
                    if expected_snapshot is None:
                        if self._fingerprint(decision) != current_snapshot:
                            raise EvolutionDecisionError(
                                "decision_id already exists; blind overwrite is not allowed"
                            )
                    elif expected_snapshot != current_snapshot:
                        raise EvolutionDecisionError(
                            "concurrent modification detected for EvolutionDecision "
                            f"{decision.decision_id}"
                        )
                self._enforce_single_active_rule(decision)
                durable_copy = EvolutionDecision.from_dict(decision.to_dict())
                self._decisions[decision.decision_id] = durable_copy
                self._save_unlocked()
            except Exception:
                # The atomic replace leaves the prior file intact.  Mirror that
                # durable state in memory as well so a failed write cannot look
                # committed to subsequent callers in this process.
                self._decisions = durable_before
                raise
            snapshot = self._fingerprint(durable_copy)
            setattr(durable_copy, "_store_snapshot", snapshot)
            setattr(decision, "_store_snapshot", snapshot)
        self._sync_postmortem_link(decision)

    def get(self, decision_id: str) -> Optional[EvolutionDecision]:
        if self._postgres_store is not None:
            payload = self._postgres_store.get(decision_id)
            if payload is None:
                return None
            return self._copy_for_caller(EvolutionDecision.from_dict(payload))
        with self._locked(exclusive=False):
            if self._storage_path is not None:
                self._load_unlocked()
            decision = self._decisions.get(decision_id)
            return self._copy_for_caller(decision) if decision is not None else None

    def list_all(
        self,
        *,
        tenant_id: str | None = None,
        target_id: str | None = None,
        target_type: EvolutionTargetType | str | None = None,
        decision_states: List[EvolutionDecisionState | str] | tuple[EvolutionDecisionState | str, ...] | None = None,
        risk_level: EvolutionRiskLevel | str | None = None,
        active_only: bool = False,
    ) -> List[EvolutionDecision]:
        scope = normalize_tenant_id(tenant_id) if tenant_id is not None else None
        state_values: set[str] | None = None
        if decision_states is not None:
            state_values = {
                str(s.value if hasattr(s, "value") else s).strip().lower()
                for s in decision_states
                if str(s.value if hasattr(s, "value") else s).strip()
            }
            if not state_values:
                return []
        tt_value = (target_type.value if hasattr(target_type, "value") else str(target_type)) if target_type is not None else None
        rl_value = (risk_level.value if hasattr(risk_level, "value") else str(risk_level)) if risk_level is not None else None

        def _matches(decision: EvolutionDecision) -> bool:
            if scope is not None and decision.tenant_id != scope:
                return False
            if target_id is not None and decision.target_id != target_id:
                return False
            if tt_value is not None and _target_type_value(decision) != tt_value:
                return False
            if state_values is not None:
                ds_val = decision.decision_state.value if hasattr(decision.decision_state, "value") else str(decision.decision_state)
                if ds_val.strip().lower() not in state_values:
                    return False
            if rl_value is not None:
                rl_val = decision.risk_level.value if hasattr(decision.risk_level, "value") else str(decision.risk_level)
                if rl_val != rl_value:
                    return False
            if active_only and not decision.is_active():
                return False
            return True

        if self._postgres_store is not None:
            clauses: list[str] = []
            params: list[Any] = []
            if scope is not None:
                clauses.append("coalesce(nullif(btrim(payload->>'tenant_id'), ''), 'pantheon-system') = %s")
                params.append(scope)
            if target_id is not None:
                clauses.append("coalesce(payload->>'target_id', '') = %s")
                params.append(str(target_id))
            if tt_value is not None:
                clauses.append("coalesce(payload->>'target_type', '') = %s")
                params.append(str(tt_value))
            if state_values is not None:
                clauses.append("lower(coalesce(payload->>'decision_state', '')) = ANY(%s)")
                params.append(sorted(state_values))
            if rl_value is not None:
                clauses.append("coalesce(payload->>'risk_level', '') = %s")
                params.append(str(rl_value))
            visible_sql = " AND ".join(clauses) if clauses else None
            rows = self._postgres_store.list_all_selected(
                "payload",
                visible_sql=visible_sql,
                keep_params=params,
            )
            matched: List[EvolutionDecision] = []
            for row in rows:
                decision = EvolutionDecision.from_dict(self._postgres_store._decode_payload(row[0]))
                if _matches(decision):
                    matched.append(self._copy_for_caller(decision))
            return matched

        return self._select(_matches)

    def _select(
        self, predicate: Callable[[EvolutionDecision], bool]
    ) -> List[EvolutionDecision]:
        """Return caller copies of only the decisions matching ``predicate``."""
        if self._postgres_store is not None:
            matched = []
            for payload in self._postgres_store.list_all():
                decision = EvolutionDecision.from_dict(payload)
                if predicate(decision):
                    matched.append(self._copy_for_caller(decision))
            return matched
        with self._locked(exclusive=False):
            if self._storage_path is not None:
                self._load_unlocked()
            return [
                self._copy_for_caller(item)
                for item in self._decisions.values()
                if predicate(item)
            ]

    def find_by_target(
        self,
        target_type: EvolutionTargetType | str,
        target_id: str,
        *,
        tenant_id: str | None = None,
    ) -> List[EvolutionDecision]:
        """Return decisions for one target.

        ``tenant_id`` scopes the read to a single tenant.  ``None`` keeps the
        historical cross-tenant read for callers that genuinely need the whole
        target history (audit/report surfaces); authority checks must always
        pass an explicit tenant.
        """
        target_type_value = (
            target_type.value if isinstance(target_type, EvolutionTargetType) else target_type
        )
        scope = normalize_tenant_id(tenant_id) if tenant_id is not None else None
        return self._select(
            lambda decision: decision.target_id == target_id
            and _target_type_value(decision) == target_type_value
            and (scope is None or decision.tenant_id == scope)
        )

    def find_by_linked_incident(
        self, incident_id: str, *, tenant_id: str | None = None
    ) -> List[EvolutionDecision]:
        scope = normalize_tenant_id(tenant_id) if tenant_id is not None else None
        return self._select(
            lambda decision: decision.linked_incident_id == incident_id
            and (scope is None or decision.tenant_id == scope)
        )

    def find_active_by_target(
        self,
        target_type: EvolutionTargetType | str,
        target_id: str,
        *,
        as_of: str | None = None,
        tenant_id: str | None = None,
    ) -> List[EvolutionDecision]:
        return [
            decision
            for decision in self.find_by_target(target_type, target_id, tenant_id=tenant_id)
            if decision.is_active(as_of=as_of)
        ]

    def find_by_postmortem(self, postmortem_id: str) -> List[EvolutionDecision]:
        return self._select(
            lambda decision: decision.linked_postmortem_id == postmortem_id
        )

    def _put_postgres(self, decision: EvolutionDecision) -> None:
        """Commit one decision under a cross-replica single-active fence."""

        assert self._postgres_store is not None
        expected_snapshot = getattr(decision, "_store_snapshot", None)
        durable_copy = EvolutionDecision.from_dict(decision.to_dict())

        with self._memory_lock:
            with self._postgres_store._connect() as conn:
                # A single service-owned table lock makes the read of every
                # competing active decision and this upsert one transaction.
                # Row-only locking cannot fence a concurrent insert for a new
                # decision_id, so the table-level lock is intentional.
                conn.execute(
                    f"LOCK TABLE {self._postgres_store.table} "
                    "IN SHARE ROW EXCLUSIVE MODE"
                )
                cursor = conn.execute(
                    f"SELECT record_id, payload FROM {self._postgres_store.table}"
                )
                loaded: Dict[str, EvolutionDecision] = {}
                for row in cursor.fetchall():
                    record_id = row[0] if isinstance(row, tuple) else row.get("record_id")
                    payload = row[1] if isinstance(row, tuple) else row.get("payload")
                    decoded = self._postgres_store._decode_payload(payload)
                    if decoded is None:
                        raise EvolutionDecisionError(
                            f"Invalid Postgres EvolutionDecision record: {record_id}"
                        )
                    loaded[str(record_id)] = EvolutionDecision.from_dict(decoded)

                current = loaded.get(decision.decision_id)
                self._assert_expected_snapshot(
                    decision=decision,
                    current=current,
                    expected_snapshot=expected_snapshot,
                )
                self._decisions = loaded
                self._enforce_single_active_rule(decision)

                encoded = json.dumps(
                    durable_copy.to_dict(),
                    ensure_ascii=True,
                    sort_keys=True,
                )
                conn.execute(
                    f"""
                    INSERT INTO {self._postgres_store.table}
                        (record_id, payload, updated_at)
                    VALUES (%s, %s::jsonb, now())
                    ON CONFLICT (record_id) DO UPDATE SET
                        payload = EXCLUDED.payload,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (decision.decision_id, encoded),
                )
                self._decisions[decision.decision_id] = durable_copy

        snapshot = self._fingerprint(durable_copy)
        setattr(durable_copy, "_store_snapshot", snapshot)
        setattr(decision, "_store_snapshot", snapshot)

    def _assert_expected_snapshot(
        self,
        *,
        decision: EvolutionDecision,
        current: EvolutionDecision | None,
        expected_snapshot: str | None,
    ) -> None:
        if current is None and expected_snapshot is not None:
            raise EvolutionDecisionError(
                "concurrent modification detected: EvolutionDecision was removed"
            )
        if current is None:
            return
        current_snapshot = self._fingerprint(current)
        if expected_snapshot is None:
            if self._fingerprint(decision) != current_snapshot:
                raise EvolutionDecisionError(
                    "decision_id already exists; blind overwrite is not allowed"
                )
        elif expected_snapshot != current_snapshot:
            raise EvolutionDecisionError(
                "concurrent modification detected for EvolutionDecision "
                f"{decision.decision_id}"
            )

    def _enforce_single_active_rule(self, candidate: EvolutionDecision) -> None:
        """One active decision per (tenant, target_type, target_id).

        The uniqueness key is tenant-scoped: two tenants that legitimately
        govern the same ``target_id`` must not block each other, while a second
        active decision inside one tenant is still refused.  Callers reach this
        under the store's exclusive lock after a fresh durable reload, so two
        racing approvers serialize here and exactly one wins.
        """
        if not candidate.is_active():
            return
        candidate_target_type = _target_type_value(candidate)
        for other in self._decisions.values():
            if other.decision_id == candidate.decision_id:
                continue
            if other.tenant_id != candidate.tenant_id:
                continue
            if other.target_id != candidate.target_id:
                continue
            if _target_type_value(other) != candidate_target_type:
                continue
            if other.is_active():
                raise EvolutionDecisionError(
                    "single-active-rule violated: tenant "
                    f"'{candidate.tenant_id}' already has an active EvolutionDecision for this "
                    f"target ({other.decision_id})"
                )

    def _sync_postmortem_link(self, decision: EvolutionDecision) -> None:
        if self._incident_store is None or not decision.linked_postmortem_id:
            return
        self._incident_store.link_evolution_decision(
            decision.linked_postmortem_id,
            decision.decision_id,
        )

    def _save(self) -> None:
        """Persist the current snapshot under the store lock.

        Kept as a public-ish compatibility hook for existing callers.  Normal
        mutations should use :meth:`put`, which performs the locked reload and
        rollback around this write.
        """
        with self._locked(exclusive=True):
            self._save_unlocked()

    def _save_unlocked(self) -> None:
        if not self._storage_path:
            return
        self._storage_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            decision_id: decision.to_dict()
            for decision_id, decision in self._decisions.items()
        }
        handle = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=self._storage_path.parent,
            prefix=f".{self._storage_path.name}.",
            suffix=".tmp",
            delete=False,
        )
        temporary_path = Path(handle.name)
        try:
            with handle:
                json.dump(data, handle, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, self._storage_path)
            directory_fd = os.open(self._storage_path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if temporary_path.exists():
                temporary_path.unlink()
        self._loaded_signature = self._file_signature()

    def _file_signature(self) -> tuple[int, int, int] | None:
        try:
            stat = self._storage_path.stat()  # type: ignore[union-attr]
        except OSError:
            return None
        return (stat.st_ino, stat.st_size, stat.st_mtime_ns)

    def _load(self) -> None:
        with self._locked(exclusive=False):
            self._load_unlocked()

    def _load_unlocked(self) -> None:
        if not self._storage_path or not self._storage_path.exists():
            self._decisions = {}
            self._loaded_signature = None
            return
        # Writers replace the file atomically while holding the exclusive lock,
        # so under our lock an unchanged inode/size/mtime means the in-memory
        # mirror is still the durable state.
        signature = self._file_signature()
        if signature is not None and signature == self._loaded_signature:
            return
        text = self._storage_path.read_text(encoding="utf-8")
        if not text.strip():
            self._decisions = {}
            self._loaded_signature = signature
            return
        raw = json.loads(text)
        if not isinstance(raw, Mapping):
            raise EvolutionDecisionError(
                "EvolutionDecisionStore JSON must contain an object"
            )
        loaded: Dict[str, EvolutionDecision] = {}
        for decision_id, data in raw.items():
            if not isinstance(data, Mapping):
                raise EvolutionDecisionError(
                    f"Invalid EvolutionDecision record: {decision_id}"
                )
            decision = EvolutionDecision.from_dict(data)
            setattr(decision, "_store_snapshot", self._fingerprint(decision))
            loaded[str(decision_id)] = decision
        self._decisions = loaded
        self._loaded_signature = signature


def to_audit_event(decision: EvolutionDecision, event_type: str) -> Dict[str, Any]:
    latest_actor = decision.created_by_id
    latest_role = (
        decision.created_by_role.value
        if isinstance(decision.created_by_role, EvolutionActorRole)
        else decision.created_by_role
    )
    if decision.review_chain:
        last = decision.review_chain[-1]
        latest_actor = last.actor_id
        latest_role = last.actor_role.value if isinstance(last.actor_role, EvolutionActorRole) else last.actor_role
    return {
        "event_type": event_type,
        "decision_id": decision.decision_id,
        "tenant_id": decision.tenant_id,
        "target_type": (
            decision.target_type.value
            if isinstance(decision.target_type, EvolutionTargetType)
            else decision.target_type
        ),
        "target_id": decision.target_id,
        "action_type": (
            decision.action_type.value
            if isinstance(decision.action_type, EvolutionActionType)
            else decision.action_type
        ),
        "decision_state": (
            decision.decision_state.value
            if isinstance(decision.decision_state, EvolutionDecisionState)
            else decision.decision_state
        ),
        "approval_decision_id": decision.approval_decision_id,
        "actor_id": latest_actor,
        "actor_role": latest_role,
        "timestamp": utc_now(),
    }
