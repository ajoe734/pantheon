"""PM-12 Portfolio and Allocation surface domain service.

Owns allocation equality semantics, ranking snapshot assertion hashing,
portfolio book exposure projection, holding entry projection, recommendation
resolution, and performance attribution integration.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple, Set
import urllib.parse

from fastapi import HTTPException

try:
    from ..auth.policy import bff_error as _default_bff_error
    from ..models import ErrorCode, utc_now as _default_utc_now
except (ImportError, ValueError):
    from auth.policy import bff_error as _default_bff_error
    from models import ErrorCode, utc_now as _default_utc_now

from . import evaluator_results
from ..persona_provisioning_coordinator import TERMINAL_RUNTIME_BINDING_STATUSES
from ..governance.promotion_review import (
    _promotion_review_clean_id,
    _promotion_review_decision_projection,
    _promotion_review_revision_id,
    _promotion_review_stage_path,
    _promotion_review_stored_source,
    _promotion_review_submission_projection,
    _raise_if_promotion_review_direct_mutation_requested,
)

_NUMERIC_TYPES = (int, float, Decimal)

from services.execution.lean_runtime.performance_telemetry import (
    is_portfolio_mark_fresh,
)
from services.rankings.snapshots import (
    FORMULA_VERSION as _PM12_LEAGUE_FORMULA_VERSION,
    SUPPORTED_FORMULA_VERSIONS,
)
_PM12_RANKING_SNAPSHOT_DEFAULT_TTL_SECONDS = 3600
_PM12_RANKING_SNAPSHOT_MAX_TTL_SECONDS = 86400 * 7
_PM12_QUARTER_PATTERN = re.compile(r"^(?P<year>\d{4})-Q(?P<quarter>[1-4])$", re.IGNORECASE)

_PM12_ALLOCATION_LINE_DIGEST_FIELDS = (
    "persona_id",
    "target_weight",
    "current_weight",
    "delta",
    "stage",
    "capital_pool_id",
    "binding_id",
    "sleeve_id",
    "paper_ledger_id",
)

_PM12_QUARTERLY_RECOMMENDATION_ACTION_ORDER = (
    "promote_to_canary_candidate",
    "increase_research_budget",
    "grant_tool_access",
    "reduce_capital_access",
    "require_retraining",
    "freeze_persona",
    "suspend_persona",
    "retire_persona",
)

_PM12_QUARTERLY_RECOMMENDATION_ACTIONS = {
    "promote_to_canary_candidate": {
        "label": "Promote to canary candidate",
        "title": "Promote to Canary Candidate",
        "priority": "high",
        "riskLevel": "medium",
        "risk_level": "medium",
        "description": "Meets promotion criteria; request canary staging.",
    },
    "increase_research_budget": {
        "label": "Increase research budget",
        "title": "Increase Research Budget",
        "priority": "medium",
        "riskLevel": "low",
        "risk_level": "low",
        "description": "High search efficiency; grant additional budget.",
    },
    "grant_tool_access": {
        "label": "Grant tool access",
        "title": "Grant Tool Access",
        "priority": "medium",
        "riskLevel": "low",
        "risk_level": "low",
        "description": "Eligible for expanded tooling permissions.",
    },
    "reduce_capital_access": {
        "label": "Reduce capital access",
        "title": "Reduce Capital Access",
        "priority": "high",
        "riskLevel": "high",
        "risk_level": "high",
        "description": "Drawdown or performance degradation detected.",
    },
    "require_retraining": {
        "label": "Require retraining",
        "title": "Require Retraining",
        "priority": "medium",
        "riskLevel": "medium",
        "risk_level": "medium",
        "description": "Execution score below threshold; queue fine-tuning.",
    },
    "freeze_persona": {
        "label": "Freeze persona",
        "title": "Freeze Persona",
        "priority": "critical",
        "riskLevel": "critical",
        "risk_level": "critical",
        "description": "Temporary operational pause for audit.",
    },
    "suspend_persona": {
        "label": "Suspend persona",
        "title": "Suspend Persona",
        "priority": "critical",
        "riskLevel": "critical",
        "risk_level": "critical",
        "description": "Persistent poor performance; revoke execution rights.",
    },
    "retire_persona": {
        "label": "Retire persona",
        "title": "Retire Persona",
        "priority": "critical",
        "riskLevel": "critical",
        "risk_level": "critical",
        "description": "Terminal state; initiate formal decommissioning.",
    },
}


def _stable_json_hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


# ---------------------------------------------------------------------------
# 1. Numeric semantic equality and hashing
# ---------------------------------------------------------------------------

def _pm12_semantic_json_value(value: Any) -> Any:
    """Canonicalize JSON values without treating booleans as numbers."""
    if value is None:
        return ["null"]
    if isinstance(value, bool):
        return ["boolean", value]
    if isinstance(value, str):
        return ["string", value]
    if isinstance(value, (int, float, Decimal)):
        try:
            numeric = (
                value
                if isinstance(value, Decimal)
                else Decimal(str(value))
            )
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError("allocation line contains an invalid number") from exc
        if not numeric.is_finite():
            raise ValueError("allocation line contains a non-finite number")
        if numeric == 0:
            numeric = Decimal(0)
        return ["number", format(numeric.normalize(), "f")]
    if isinstance(value, list):
        return ["array", [_pm12_semantic_json_value(item) for item in value]]
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("allocation line contains a non-string object key")
        return [
            "object",
            [
                [key, _pm12_semantic_json_value(value[key])]
                for key in sorted(value)
            ],
        ]
    raise ValueError(
        f"allocation line contains unsupported JSON value {type(value).__name__}"
    )


def _pm12_semantic_values_match(asserted: Any, authoritative: Any) -> bool:
    try:
        return (
            _pm12_semantic_json_value(asserted)
            == _pm12_semantic_json_value(authoritative)
        )
    except ValueError:
        return False


def _pm12_allocation_line_assertion_hash(line: Dict[str, Any]) -> str:
    canonical = _pm12_semantic_json_value(line)
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 2. Allocation line digest and snapshot records
# ---------------------------------------------------------------------------

def _pm12_allocation_line_digest(line: Dict[str, Any]) -> str:
    basis = {
        field: line.get(field)
        for field in _PM12_ALLOCATION_LINE_DIGEST_FIELDS
    }
    basis["capital_scope"] = line.get("capital_scope") or "pool"
    basis["cap_reasons"] = list(line.get("cap_reasons") or [])
    basis["evidence_refs"] = list(line.get("evidence_refs") or [])
    return _stable_json_hash(basis)


def _pm12_ranking_snapshot_ttl_seconds() -> int:
    raw = os.getenv(
        "PANTHEON_PM12_RANKING_SNAPSHOT_TTL_SECONDS",
        str(_PM12_RANKING_SNAPSHOT_DEFAULT_TTL_SECONDS),
    ).strip()
    try:
        configured = int(raw)
    except (TypeError, ValueError):
        return 0
    if configured <= 0 or configured > _PM12_RANKING_SNAPSHOT_MAX_TTL_SECONDS:
        return 0
    return configured


def _pm12_allocation_snapshot_record(
    snapshot_id: str,
    read_store: Any = None,
    bff_error_fn: Any = None,
) -> Dict[str, Any]:
    err = bff_error_fn or _default_bff_error
    if read_store is None:
        from ..main import read_store as _main_read_store
        read_store = _main_read_store

    snapshot = read_store.get_ranking_snapshot(snapshot_id) if hasattr(read_store, "get_ranking_snapshot") else None
    if not isinstance(snapshot, dict):
        raise err(
            422,
            ErrorCode.VALIDATION_FAILED,
            "unknown ranking snapshot",
            "Allocation evaluation requires an evaluator-admitted quarterly ranking snapshot.",
            precondition_failed="ranking_snapshot_id",
        )
    expected_content_digest = _stable_json_hash({
        "surface": snapshot.get("surface"),
        "period": snapshot.get("period"),
        "formula_version": snapshot.get("formula_version"),
        "items": snapshot.get("items") or [],
    })
    if str(snapshot.get("content_digest") or "") != expected_content_digest:
        raise err(
            422,
            ErrorCode.VALIDATION_FAILED,
            "ranking snapshot integrity check failed",
            "The durable snapshot content no longer matches its admitted digest.",
            precondition_failed="ranking_snapshot_id",
        )
    if (
        str(snapshot.get("surface") or "") != "quarterly"
        or str(snapshot.get("formula_version") or "") not in SUPPORTED_FORMULA_VERSIONS
    ):
        raise err(
            422,
            ErrorCode.VALIDATION_FAILED,
            "ranking snapshot is not allocation eligible",
            "Only admitted PM-12 quarterly snapshots can feed allocation evaluation.",
            precondition_failed="ranking_snapshot_id",
        )
    return snapshot


def _audit_datetime(val: Any) -> Optional[datetime]:
    if not val:
        return None
    try:
        s = str(val).replace("Z", "+00:00")
        return datetime.fromisoformat(s)
    except Exception:
        return None


def _pm12_recommendation_snapshot_record(
    snapshot_id: str,
    read_store: Any = None,
    bff_error_fn: Any = None,
) -> Dict[str, Any]:
    err = bff_error_fn or _default_bff_error
    snapshot = _pm12_allocation_snapshot_record(snapshot_id, read_store=read_store, bff_error_fn=bff_error_fn)
    created_at = _audit_datetime(snapshot.get("created_at"))
    now = datetime.now(timezone.utc)
    ttl_seconds = _pm12_ranking_snapshot_ttl_seconds()
    if created_at is None or now is None or ttl_seconds <= 0:
        raise err(
            422,
            ErrorCode.VALIDATION_FAILED,
            "ranking snapshot admission window is invalid",
            "Recommendation submission requires a timestamped snapshot and a valid bounded TTL.",
            precondition_failed="ranking_snapshot_id",
        )
    age_seconds = (now - created_at).total_seconds()
    if age_seconds < -300 or age_seconds > ttl_seconds:
        raise err(
            409,
            ErrorCode.PRECONDITION_FAILED,
            "ranking snapshot admission window expired",
            "Fetch a current recommendation and submit its immutable admitted snapshot.",
            precondition_failed="ranking_snapshot_id",
        )
    return snapshot


def _pm12_allocation_evaluation_record(
    evaluation_id: str,
    read_store: Any = None,
    bff_error_fn: Any = None,
) -> Dict[str, Any]:
    err = bff_error_fn or _default_bff_error
    if read_store is None:
        from ..main import read_store as _main_read_store
        read_store = _main_read_store

    evaluation = read_store.get_allocation_evaluation(evaluation_id) if hasattr(read_store, "get_allocation_evaluation") else None
    if not isinstance(evaluation, dict):
        raise err(
            422,
            ErrorCode.VALIDATION_FAILED,
            "unknown allocation evaluation",
            "The proposal must join to a durable server-side allocation evaluation.",
            precondition_failed="allocation_evaluation_id",
        )
    lines = evaluation.get("lines")
    if not isinstance(lines, list) or not lines:
        raise err(
            422,
            ErrorCode.VALIDATION_FAILED,
            "allocation evaluation integrity check failed",
            "The durable allocation evaluation has no admitted lines.",
            precondition_failed="allocation_evaluation_id",
        )
    for index, line in enumerate(lines):
        if not isinstance(line, dict):
            raise err(
                422,
                ErrorCode.VALIDATION_FAILED,
                "allocation evaluation integrity check failed",
                f"The durable allocation line at index {index} is invalid.",
                precondition_failed="allocation_line_digest",
            )
        supplied_digest = str(line.get("allocation_line_digest") or "").strip()
        if not supplied_digest or _pm12_allocation_line_digest(line) != supplied_digest:
            raise err(
                422,
                ErrorCode.VALIDATION_FAILED,
                "allocation evaluation integrity check failed",
                f"The durable allocation line at index {index} no longer matches its digest.",
                precondition_failed="allocation_line_digest",
            )
    content_basis = {
        "ranking_snapshot_id": evaluation.get("ranking_snapshot_id"),
        "allocation_evaluation_id": evaluation.get("allocation_evaluation_id"),
        "allocation_policy_version": evaluation.get("allocation_policy_version"),
        "lines": lines,
    }
    for optional_field in ("authority_mode", "promotion_review_id"):
        if evaluation.get(optional_field) not in (None, ""):
            content_basis[optional_field] = evaluation.get(optional_field)
    expected_content_digest = _stable_json_hash(content_basis)
    if str(evaluation.get("content_digest") or "") != expected_content_digest:
        raise err(
            422,
            ErrorCode.VALIDATION_FAILED,
            "allocation evaluation integrity check failed",
            "The durable allocation evaluation no longer matches its admitted digest.",
            precondition_failed="allocation_evaluation_id",
        )
    return evaluation


# ---------------------------------------------------------------------------
# 3. Quarter & Recommendation helpers
# ---------------------------------------------------------------------------

def _pm12_current_quarter_id(snapshot_at: str) -> str:
    timestamp = _audit_datetime(snapshot_at) or datetime.now(timezone.utc)
    quarter = ((timestamp.month - 1) // 3) + 1
    return f"{timestamp.year}-Q{quarter}"


def _pm12_iso_z(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _pm12_quarter_window(quarter: Optional[str], snapshot_at: str) -> Dict[str, Any]:
    raw_quarter = str(quarter or "").strip().upper() or _pm12_current_quarter_id(snapshot_at)
    match = _PM12_QUARTER_PATTERN.match(raw_quarter)
    if not match:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "invalid_quarter",
                "message": "quarter must use YYYY-Qn format, for example 2026-Q2.",
                "field": "quarter",
            },
        )
    year = int(match.group("year"))
    quarter_number = int(match.group("quarter"))
    start_month = ((quarter_number - 1) * 3) + 1
    start_at = datetime(year, start_month, 1, tzinfo=timezone.utc)
    if quarter_number == 4:
        end_exclusive_at = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end_exclusive_at = datetime(year, start_month + 3, 1, tzinfo=timezone.utc)
    quarter_id = f"{year}-Q{quarter_number}"
    return {
        "quarter": quarter_id,
        "quarter_id": quarter_id,
        "year": year,
        "quarter_number": quarter_number,
        "label": f"{year} Q{quarter_number}",
        "start_at": _pm12_iso_z(start_at),
        "end_exclusive_at": _pm12_iso_z(end_exclusive_at),
        "timezone": "UTC",
    }


def _management_number(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _pm12_quarterly_recommendation_item(
    item: Dict[str, Any],
    *,
    action_id: str,
    quarter_window: Dict[str, Any],
    evidence_refs: List[Dict[str, Any]],
    saved: Dict[str, Any],
    command_store: Any = None,
) -> Dict[str, Any]:
    action = _PM12_QUARTERLY_RECOMMENDATION_ACTIONS[action_id]
    persona_id = str(item.get("persona_id") or item.get("personaId") or item.get("id") or "")
    score = _management_number(item.get("score")) or _management_number(item.get("overall_score")) or 0.0
    evidence_sample = list(item.get("evidence_refs") or evidence_refs or [])[:5]
    evidence_ref_ids = list(saved.get("evidence_ref_ids") or [])
    recommendation_id = f"pm12-{quarter_window['quarter'].lower()}-{persona_id}-{action_id}"
    review_id = _promotion_review_revision_id(
        recommendation_id,
        item.get("ranking_snapshot_id"),
    )
    submission = _promotion_review_submission_projection(review_id, command_store=command_store)
    decision = _promotion_review_decision_projection(review_id, command_store=command_store)

    if decision:
        review_status = "decision_accepted"
        decision_status = str((decision or {}).get("decision_status") or "accepted")
    elif submission:
        review_status = "pending_human_gate"
        decision_status = "pending"
    else:
        review_status = "recommended_not_submitted"
        decision_status = "pending"

    human_review_state = {
        "status": review_status,
        "decision_status": decision_status,
        "submitted": bool(submission),
        "submit_status": (submission or {}).get("submit_status") if submission else "not_submitted",
        "decision": (decision or {}).get("decision") if decision else None,
        "decided_at": (decision or {}).get("decided_at") if decision else None,
        "decided_by": (decision or {}).get("decided_by") if decision else None,
    }

    governance = {
        "requires_human_gate_decision": True,
        "destinations": ["human_inbox", "governance_queue", "human_gate_decision"],
        "human_inbox_route": "/bff/management/human-inbox",
        "governance_queue_route": "/api/v1/operator/governance/approval-queue",
        "decision_type": "HumanGateDecision",
        "live_capital_mutation": False,
    }
    return {
        "id": recommendation_id,
        "recommendation_id": recommendation_id,
        "review_id": review_id,
        "promotion_review_id": review_id,
        "quarter": quarter_window["quarter"],
        "quarter_window": quarter_window,
        "persona_id": persona_id,
        "ranking_snapshot_id": item.get("ranking_snapshot_id"),
        "ranking_evidence_ref": (
            f"ranking-snapshot:{item.get('ranking_snapshot_id')}"
            if item.get("ranking_snapshot_id")
            else f"ranking-evidence:{quarter_window['quarter'].lower()}-{persona_id}"
        ),
        "human_review_state": human_review_state,
        "name": item.get("name"),
        "owner": item.get("owner"),
        "archetype": item.get("archetype"),
        "state": item.get("state"),
        "stage": item.get("stage"),
        "deployment_stage": item.get("deployment_stage"),
        "capital_mode": item.get("capital_mode"),
        "capital_scope": item.get("capital_scope"),
        "capital_scope_id": item.get("capital_scope_id"),
        "capital_pool_id": item.get("capital_pool_id"),
        "capital_sleeve_id": item.get("capital_sleeve_id"),
        "paper_ledger_id": item.get("paper_ledger_id"),
        "current_weight": item.get("current_weight"),
        "target_weight": item.get("target_weight"),
        "delta": item.get("delta"),
        "current_weight_source": item.get("current_weight_source"),
        "binding_state": item.get("binding_state"),
        "binding_resolution": item.get("binding_resolution"),
        "runtime_resolution": item.get("runtime_resolution"),
        "session_resolution": item.get("session_resolution"),
        "telemetry_resolution": item.get("telemetry_resolution"),
        "binding_ids": list(item.get("binding_ids") or []),
        "strategy_ids": list(item.get("strategy_ids") or []),
        "runtime_ids": list(item.get("runtime_ids") or []),
        "capital_pool_ids": list(item.get("capital_pool_ids") or []),
        "sleeve_ids": list(item.get("sleeve_ids") or []),
        "artifact_ids": list(item.get("artifact_ids") or []),
        "broker_ids": list(item.get("broker_ids") or []),
        "eligible": item.get("eligible"),
        "exclusion_reason": item.get("exclusion_reason"),
        "exclusion_reasons": list(item.get("exclusion_reasons") or []),
        "exclusion_codes": list(item.get("exclusion_codes") or []),
        "evidence_coverage": item.get("evidence_coverage"),
        "source_confidence": item.get("source_confidence"),
        "risk": item.get("risk"),
        "rank": item.get("rank"),
        "score": score,
        "tier": item.get("tier"),
        "tier_id": item.get("tier_id"),
        "tier_label": item.get("tier_label"),
        "allocation_policy_input": json.loads(
            json.dumps(item.get("allocation_policy_input") or {})
        ),
        "formula_version": item.get("formula_version") or _PM12_LEAGUE_FORMULA_VERSION,
        "action_id": action_id,
        "action_label": action.get("label") or action.get("title") or action_id,
        "action_description": action.get("description") or "",
        "recommendation_type": "governance_advisory",
        "status": "recommended",
        "priority": action.get("priority") or "medium",
        "risk_level": action.get("risk_level") or "medium",
        "target": {"type": "persona", "id": persona_id},
        "rationale": saved["rationale"],
        "recommendation_source": "persona_evaluator_agent",
        "evaluator_run_id": saved.get("evaluator_run_id"),
        "evaluated_at": saved.get("evaluated_at"),
        "governance_request": saved.get("governance_request"),
        "rationale_codes": [
            f"tier:{item.get('tier') or 'unknown'}",
            f"action:{action_id}",
            "policy:no_direct_live_capital",
        ],
        "metrics": item.get("metrics") or {},
        "components": item.get("components") or {},
        "evidence_refs": evidence_sample,
        "evidence_ref_ids": evidence_ref_ids,
        "governance": governance,
        "requires_human_gate_decision": True,
        "live_capital_mutation": False,
        "policy": "read_only_governance_advisory",
        "links": {
            "persona": f"/bff/personas/{persona_id}",
            "human_inbox": "/bff/management/human-inbox",
            "governance_queue": "/api/v1/operator/governance/approval-queue",
        },
    }


def _pm12_resolve_quarterly_recommendation_submit_params(
    params: Dict[str, Any],
    read_store: Any = None,
    command_store: Any = None,
    bff_error_fn: Any = None,
) -> Dict[str, Any]:
    err = bff_error_fn or _default_bff_error
    _raise_if_promotion_review_direct_mutation_requested(params)

    recommendation_id = str(
        params.get("recommendation_id") or params.get("recommendationId") or ""
    ).strip()
    snapshot_id = str(params.get("ranking_snapshot_id") or "").strip()
    quarter = str(params.get("quarter") or "").strip().upper()
    if not recommendation_id or not snapshot_id or not quarter:
        return dict(params)
    snapshot = _pm12_recommendation_snapshot_record(snapshot_id, read_store=read_store, bff_error_fn=err)
    snapshot_quarter = str(snapshot.get("period") or "").strip().upper()
    if snapshot_quarter != quarter:
        raise err(
            422,
            ErrorCode.VALIDATION_FAILED,
            "quarter does not match the admitted ranking snapshot",
            "The submitted quarter must be the immutable snapshot period.",
            precondition_failed="quarter",
        )

    saved = evaluator_results.saved_recommendation(quarter, snapshot_id, recommendation_id)
    matched_item = next(
        (
            i for i in snapshot.get("items") or []
            if isinstance(i, dict) and str(i.get("persona_id") or "").strip() == (saved or {}).get("persona_id")
        ),
        None,
    )
    if saved is None or saved.get("ranking_snapshot_id") != snapshot_id or matched_item is None:
        raise err(
            422,
            ErrorCode.VALIDATION_FAILED,
            "recommendation is not in the admitted ranking snapshot",
            "The recommendation was not saved by the persona evaluator for this snapshot.",
            precondition_failed="recommendation_id",
        )
    matched_action_id = saved["action_id"]
    review_revision_id = _promotion_review_revision_id(
        recommendation_id,
        snapshot_id,
    )
    for field in ("review_id", "promotion_review_id"):
        asserted_review_id = str(params.get(field) or "").strip()
        if (
            asserted_review_id
            and _promotion_review_clean_id(asserted_review_id)
            != review_revision_id
        ):
            raise err(
                422,
                ErrorCode.VALIDATION_FAILED,
                "promotion review revision assertion mismatch",
                f"{field} does not match the admitted recommendation snapshot.",
                precondition_failed=field,
            )

    asserted_action_id = str(
        params.get("recommendation_action_id")
        or params.get("recommendationActionId")
        or ""
    ).strip()
    if asserted_action_id and asserted_action_id != matched_action_id:
        raise err(
            422,
            ErrorCode.VALIDATION_FAILED,
            "recommendation action does not match the admitted snapshot",
            "The caller-supplied recommendation action is not authoritative.",
            precondition_failed="recommendation_action_id",
        )

    item = {
        **json.loads(json.dumps(matched_item)),
        "ranking_snapshot_id": snapshot_id,
        "evidence_refs": [],
    }
    utc_now_str = _default_utc_now()
    quarter_window = _pm12_quarter_window(quarter, utc_now_str)
    source_recommendation = _pm12_quarterly_recommendation_item(
        item,
        action_id=matched_action_id,
        quarter_window=quarter_window,
        evidence_refs=[],
        saved=saved,
        command_store=command_store,
    )
    source_recommendation["human_review_state"] = {
        "status": "recommended_not_submitted",
        "decision_status": "pending",
        "submitted": False,
        "submit_status": "not_submitted",
        "decision": None,
        "decided_at": None,
        "decided_by": None,
    }
    stored_source = _promotion_review_stored_source(source_recommendation)
    stage_path = _promotion_review_stage_path(source_recommendation)
    canonical_assertions = {
        "persona_id": item.get("persona_id"),
        "stage": item.get("stage"),
        "deployment_stage": item.get("deployment_stage"),
        "stage_from": stage_path.get("from_stage"),
        "stage_to": stage_path.get("target_stage"),
        "review_kind": stage_path.get("review_kind"),
        "current_weight": item.get("current_weight"),
        "target_weight": item.get("target_weight"),
        "delta": item.get("delta"),
        "capital_scope": item.get("capital_scope"),
        "capital_pool_id": item.get("capital_pool_id"),
        "capital_sleeve_id": item.get("capital_sleeve_id"),
        "evidence_ref_ids": sorted(item.get("evidence_ref_ids") or []),
    }
    for field, authoritative_value in canonical_assertions.items():
        if field not in params:
            continue
        asserted_value = params.get(field)
        if field == "evidence_ref_ids":
            asserted_value = sorted(asserted_value or [])
        if not _pm12_semantic_values_match(asserted_value, authoritative_value):
            raise err(
                422,
                ErrorCode.VALIDATION_FAILED,
                "quarterly recommendation assertion mismatch",
                f"{field} does not match the admitted ranking snapshot.",
                precondition_failed=field,
            )
    if params.get("evidence_refs") not in (None, []):
        raise err(
            422,
            ErrorCode.VALIDATION_FAILED,
            "evidence_refs cannot be overridden during recommendation submission",
            "Evidence references are populated exclusively from server-side assertions.",
            precondition_failed="evidence_refs",
        )

    resolved = dict(params)
    resolved["recommendation_id"] = recommendation_id
    resolved["ranking_snapshot_id"] = snapshot_id
    resolved["quarter"] = quarter
    resolved["review_id"] = review_revision_id
    resolved["promotion_review_id"] = review_revision_id
    resolved["recommendation_action_id"] = matched_action_id
    resolved["source_recommendation"] = stored_source
    resolved["stage_from"] = stage_path.get("from_stage")
    resolved["stage_to"] = stage_path.get("target_stage")
    resolved["review_kind"] = stage_path.get("review_kind")
    resolved["persona_id"] = item.get("persona_id")
    resolved["current_weight"] = item.get("current_weight")
    resolved["target_weight"] = item.get("target_weight")
    resolved["delta"] = item.get("delta")
    resolved["capital_scope"] = item.get("capital_scope")
    resolved["capital_pool_id"] = item.get("capital_pool_id")
    resolved["capital_sleeve_id"] = item.get("capital_sleeve_id")
    resolved["evidence_refs"] = []
    resolved["evidence_ref_ids"] = canonical_assertions["evidence_ref_ids"]
    return resolved


# ---------------------------------------------------------------------------
# 4. Performance Attribution delegations
# ---------------------------------------------------------------------------

def _pm12_attribution_metrics(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    from ..agora.performance import service as _agora_perf
    return _agora_perf.pm12_attribution_metrics(entries)


def _pm12_performance_attribution_facts(sources: Dict[str, Any]) -> List[Dict[str, Any]]:
    from ..agora.performance import service as _agora_perf
    return _agora_perf.pm12_performance_attribution_facts(sources)


def _pm12_performance_attribution_rows(
    entries: List[Dict[str, Any]],
    *,
    period_key: str,
    sources: Dict[str, Any],
) -> List[Dict[str, Any]]:
    from ..agora.performance import service as _agora_perf
    return _agora_perf.pm12_performance_attribution_rows(
        entries,
        period_key=period_key,
        sources=sources,
    )


def _pm12_performance_attribution_sources(
    tenant_id: Optional[str] = None,
    read_store: Optional[Any] = None,
    list_persona_records: Optional[Any] = None,
    list_strategy_summaries: Optional[Any] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    from ..agora.performance import service as _agora_perf
    resolved_store = read_store
    if resolved_store is None:
        try:
            from ..main import read_store as _main_read_store
            resolved_store = _main_read_store
        except Exception:
            pass
    return _agora_perf.pm12_performance_attribution_sources(
        tenant_id=tenant_id,
        read_store=resolved_store,
        list_persona_records=list_persona_records,
        list_strategy_summaries=list_strategy_summaries,
    )


def _pm12_performance_attribution_response(
    *args: Any,
    read_store: Optional[Any] = None,
    sources_fn: Optional[Callable[..., Any]] = None,
    rows_fn: Optional[Callable[..., Any]] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    from ..agora.performance import service as _agora_perf
    resolved_store = read_store
    if resolved_store is None:
        try:
            from ..main import read_store as _main_read_store
            resolved_store = _main_read_store
        except Exception:
            pass
    resolved_sources_fn = (
        sources_fn
        if sources_fn is not None
        else (lambda t: _pm12_performance_attribution_sources(t, read_store=resolved_store))
    )
    return _agora_perf.pm12_performance_attribution_response(
        *args,
        read_store=resolved_store,
        sources_fn=resolved_sources_fn,
        rows_fn=rows_fn or _pm12_performance_attribution_rows,
        **kwargs,
    )


_pm12_performance_attribution_response_impl = _pm12_performance_attribution_response


# ---------------------------------------------------------------------------
# 5. Portfolio Book Exposure & Holding Entry helpers
# ---------------------------------------------------------------------------

def _management_as_float(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _management_first_non_empty(*values: Any) -> Any:
    for value in values:
        if value not in (None, ""):
            return value
    return None


def _management_dict_value(record: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = record.get(key)
        if value not in (None, ""):
            return value
    return None


def _management_nested_dict(record: Dict[str, Any], *keys: str) -> Dict[str, Any]:
    for key in keys:
        value = record.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _management_record_id(record: Dict[str, Any], *keys: str) -> str:
    for key in keys:
        val = record.get(key)
        if val not in (None, ""):
            return str(val).strip()
    return ""


def _management_exposure_risk_state(utilization: Optional[float]) -> str:
    if utilization is None:
        return "unknown"
    if utilization > 1:
        return "over_budget"
    if utilization >= 0.8:
        return "near_limit"
    return "within_budget"


def _management_portfolio_book_exposure_item(entry: Dict[str, Any]) -> Dict[str, Any]:
    pool_id = str(entry.get("capital_pool_id") or entry.get("pool_id") or entry.get("id") or "").strip()
    risk_budget = _management_as_float(entry.get("risk_budget"))
    current_exposure = _management_as_float(entry.get("current_exposure"))
    utilization = _management_as_float(entry.get("risk_budget_utilization"))
    if utilization is None and current_exposure is not None and risk_budget not in (None, 0):
        utilization = round(current_exposure / risk_budget, 6)
    runtime_ids = [
        str(value)
        for value in (entry.get("runtime_ids") or [])
        if str(value).strip()
    ]
    risk_state = _management_exposure_risk_state(utilization)
    available_budget = (
        round(risk_budget - current_exposure, 6)
        if risk_budget is not None and current_exposure is not None
        else None
    )
    return {
        "id": f"portfolio-book-exposure-{pool_id or 'unassigned'}",
        "pool_id": pool_id,
        "capital_pool_id": pool_id,
        "name": entry.get("name") or pool_id,
        "status": entry.get("status") or "unknown",
        "currency": entry.get("currency"),
        "risk_budget": risk_budget,
        "current_exposure": current_exposure,
        "available_budget": available_budget,
        "risk_budget_utilization": utilization,
        "risk_state": risk_state,
        "pnl": entry.get("pnl"),
        "runtime_count": entry.get("runtime_count", 0),
        "active_runtime_count": entry.get("active_runtime_count", 0),
        "paper_runtime_count": entry.get("paper_runtime_count", 0),
        "live_runtime_count": entry.get("live_runtime_count", 0),
        "telemetry": entry.get("telemetry") or {},
        "source_refs": {
            "runtime_ids": runtime_ids,
            "strategy_ids": entry.get("strategy_ids") or [],
            "persona_ids": entry.get("persona_ids") or [],
        },
    }


def _management_portfolio_holding_entry(
    runtime: Dict[str, Any],
    position: Dict[str, Any],
    *,
    position_index: int = 0,
    plan: Optional[Dict[str, Any]] = None,
    persona_binding: Optional[Dict[str, Any]] = None,
    capital_pool: Optional[Dict[str, Any]] = None,
    telemetry: Optional[Dict[str, Any]] = None,
    position_source_count: int = 1,
    explicit_flat: bool = False,
    **kwargs: Any,
) -> Dict[str, Any]:
    plan_dict = plan or {}
    binding_dict = persona_binding or {}
    pool_dict = capital_pool or {}
    telemetry_dict = telemetry or {}
    summary = telemetry_dict.get("summary") if isinstance(telemetry_dict.get("summary"), dict) else {}
    positions_status, positions_reason, _ = _management_portfolio_positions_state(telemetry_dict)
    instrument = _management_nested_dict(position, "instrument", "asset", "contract")
    mark = _management_nested_dict(position, "mark", "mark_price", "market_price")

    runtime_id = _management_record_id(runtime, "runtime_id", "id", "binding_id")
    runtime_binding_id = _management_record_id(runtime, "runtime_binding_id", "binding_id", "id")
    plan_id = _management_record_id(runtime, "plan_id", "deployment_plan_id") or _management_record_id(plan_dict, "plan_id", "id")
    persona_binding_id = (
        _management_record_id(runtime, "persona_capital_binding_id")
        or _management_record_id(binding_dict, "binding_id", "id", "persona_capital_binding_id")
    )
    capital_pool_id = str(
        _management_first_non_empty(
            _management_dict_value(position, "capital_pool_id", "pool_id"),
            _management_dict_value(runtime, "capital_pool_id", "pool_id"),
            _management_dict_value(plan_dict, "capital_pool_id", "target_pool_id", "pool_id"),
            _management_dict_value(binding_dict, "capital_pool_id", "pool_id"),
        )
        or ""
    )
    runtime_metadata = _management_nested_dict(runtime, "metadata")
    persona_id = str(
        _management_first_non_empty(
            _management_dict_value(position, "persona_id"),
            _management_dict_value(runtime, "persona_id"),
            _management_dict_value(plan_dict, "persona_id"),
            _management_dict_value(binding_dict, "persona_id"),
            _management_dict_value(runtime_metadata, "persona_id"),
        )
        or ""
    )
    strategy_id = str(
        _management_first_non_empty(
            _management_dict_value(position, "strategy_id", "strategy_ref"),
            _management_dict_value(runtime, "strategy_id", "strategy_ref"),
            _management_dict_value(plan_dict, "strategy_id", "strategy_ref"),
            _management_dict_value(binding_dict, "strategy_id"),
            _management_dict_value(runtime_metadata, "strategy_id", "strategy_ref"),
        )
        or ""
    )
    artifact_id = str(
        _management_first_non_empty(
            _management_dict_value(position, "artifact_id"),
            _management_dict_value(runtime, "artifact_id"),
            _management_dict_value(plan_dict, "artifact_id"),
        )
        or ""
    )
    artifact_version = str(
        _management_first_non_empty(
            _management_dict_value(position, "artifact_version", "version"),
            _management_dict_value(runtime, "artifact_version", "version"),
            _management_dict_value(plan_dict, "artifact_version", "version"),
        )
        or ""
    )
    broker_id = str(
        _management_first_non_empty(
            _management_dict_value(position, "broker_id", "broker"),
            _management_dict_value(telemetry_dict, "broker_id", "broker"),
            _management_dict_value(runtime, "broker_id", "broker"),
            _management_dict_value(plan_dict, "broker_id", "broker"),
        )
        or ""
    )
    paper_ledger_id = str(
        _management_first_non_empty(
            _management_dict_value(position, "paper_ledger_id"),
            _management_dict_value(runtime, "paper_ledger_id"),
            _management_dict_value(plan_dict, "paper_ledger_id"),
            _management_dict_value(binding_dict, "paper_ledger_id"),
        )
        or ""
    )
    sleeve_id = str(
        _management_first_non_empty(
            _management_dict_value(position, "capital_sleeve_id", "sleeve_id"),
            _management_dict_value(runtime, "capital_sleeve_id", "sleeve_id"),
            _management_dict_value(plan_dict, "capital_sleeve_id", "sleeve_id"),
            _management_dict_value(binding_dict, "capital_sleeve_id", "sleeve_id"),
        )
        or ""
    )
    symbol = str(
        _management_first_non_empty(
            _management_dict_value(position, "symbol", "instrument_id", "asset_id", "contract_id"),
            _management_dict_value(instrument, "symbol", "instrument_id", "asset_id", "contract_id"),
            _management_dict_value(telemetry_dict, "symbol", "instrument_id", "asset_id", "contract_id"),
        )
        or ""
    )
    instrument_id = str(
        _management_first_non_empty(
            _management_dict_value(position, "instrument_id"),
            _management_dict_value(instrument, "instrument_id"),
        )
        or ""
    )
    instrument_kind = str(
        _management_first_non_empty(
            _management_dict_value(position, "kind", "instrument_kind"),
            _management_dict_value(instrument, "kind", "instrument_kind"),
        )
        or ""
    )
    contract_month = str(
        _management_first_non_empty(
            _management_dict_value(position, "contract_month"),
            _management_dict_value(instrument, "contract_month"),
        )
        or ""
    )
    raw_multiplier = _management_as_float(
        _management_first_non_empty(
            _management_dict_value(position, "multiplier"),
            _management_dict_value(instrument, "multiplier"),
        )
    )
    # A cash share (or a row that never reported one) is valued one for one.
    multiplier = raw_multiplier if raw_multiplier is not None and raw_multiplier > 0 else 1.0
    margin_reserved = _management_as_float(
        _management_dict_value(position, "margin_reserved", "initial_margin_reserved")
    )
    asset_class = _management_first_non_empty(
        _management_dict_value(position, "asset_class"),
        _management_dict_value(instrument, "asset_class"),
        _management_dict_value(telemetry_dict, "asset_class"),
        {"stock_future": "future", "cash_share": "equity"}.get(instrument_kind),
    )
    currency = _management_first_non_empty(
        _management_dict_value(position, "currency"),
        _management_dict_value(instrument, "currency"),
        _management_dict_value(telemetry_dict, "currency"),
    )
    quantity = _management_as_float(
        _management_first_non_empty(
            _management_dict_value(position, "quantity", "qty", "net_quantity", "position_quantity"),
            _management_dict_value(telemetry_dict, "quantity", "position_quantity"),
            _management_dict_value(summary, "quantity", "position_quantity"),
        )
    )
    mark_price = _management_as_float(
        _management_first_non_empty(
            _management_dict_value(position, "mark_price", "market_price", "last_price"),
            _management_dict_value(mark, "price", "mark_price", "market_price", "last_price"),
            _management_dict_value(telemetry_dict, "mark_price", "market_price", "last_price"),
            _management_dict_value(summary, "mark_price", "market_price", "last_price"),
        )
    )
    average_price = _management_as_float(
        _management_first_non_empty(
            _management_dict_value(position, "average_price", "avg_price", "cost_basis"),
            _management_dict_value(telemetry_dict, "average_price", "avg_price", "cost_basis"),
            _management_dict_value(summary, "average_price", "avg_price", "cost_basis"),
        )
    )
    market_value = _management_as_float(
        _management_first_non_empty(
            _management_dict_value(position, "market_value", "value"),
            _management_dict_value(telemetry_dict, "market_value"),
            _management_dict_value(summary, "market_value"),
        )
    )
    if market_value is None and quantity is not None and mark_price is not None:
        market_value = round(quantity * multiplier * mark_price, 6)
    notional = _management_as_float(
        _management_first_non_empty(
            _management_dict_value(position, "notional", "gross_notional"),
            _management_dict_value(telemetry_dict, "notional", "gross_notional"),
            _management_dict_value(summary, "notional", "gross_notional"),
        )
    )
    if notional is None and market_value is not None:
        notional = abs(market_value)
    exposure = _management_as_float(
        _management_first_non_empty(
            _management_dict_value(position, "exposure", "gross_exposure"),
            _management_dict_value(telemetry_dict, "exposure", "gross_exposure"),
            _management_dict_value(summary, "exposure", "gross_exposure"),
        )
    )
    weight = _management_as_float(
        _management_first_non_empty(
            _management_dict_value(position, "weight", "portfolio_weight"),
            _management_dict_value(telemetry_dict, "weight", "portfolio_weight"),
            _management_dict_value(summary, "weight", "portfolio_weight"),
        )
    )
    runtime_pnl = _management_as_float(
        _management_first_non_empty(
            _management_dict_value(telemetry_dict, "pnl"),
            _management_dict_value(summary, "total_pnl"),
        )
    )
    total_pnl = _management_as_float(
        _management_first_non_empty(
            _management_dict_value(position, "total_pnl", "pnl"),
            runtime_pnl,
        )
    )
    unrealized_pnl = _management_as_float(
        _management_first_non_empty(
            _management_dict_value(position, "unrealized_pnl", "unrealized"),
            _management_dict_value(telemetry_dict, "unrealized_pnl"),
            _management_dict_value(summary, "unrealized_pnl"),
        )
    )
    realized_pnl = _management_as_float(
        _management_first_non_empty(
            _management_dict_value(position, "realized_pnl", "realized"),
            _management_dict_value(telemetry_dict, "realized_pnl"),
            _management_dict_value(summary, "realized_pnl"),
        )
    )
    side = str(
        _management_first_non_empty(
            _management_dict_value(position, "side", "direction"),
            _management_dict_value(telemetry_dict, "side", "direction"),
        )
        or ""
    ).lower()
    if not side and quantity is not None:
        side = "long" if quantity > 0 else "short" if quantity < 0 else "flat"
    if not side:
        side = "unknown"

    holding_key = str(
        _management_first_non_empty(
            _management_dict_value(position, "holding_id", "position_id", "id"),
            # A derivative shares its underlying's symbol, so its own
            # instrument_id keeps it from colliding with the cash share row.
            instrument_id if instrument_kind not in ("", "cash_share") else None,
            symbol,
            artifact_id,
            position_index,
        )
    )
    holding_id = f"{runtime_id}:{holding_key}" if runtime_id else holding_key
    deployment_stage = str(
        _management_first_non_empty(
            position.get("deployment_stage"),
            runtime.get("deployment_stage"),
            runtime.get("deployment_mode"),
            plan_dict.get("deployment_stage"),
            plan_dict.get("target_stage"),
            "paper",
        )
    )
    status = str(_management_first_non_empty(position.get("status"), runtime.get("status"), "unknown") or "unknown")

    # A summary-backed position carries its own quote as-of. Without one the
    # mark is unavailable: the summary collected_at/heartbeat time is not a
    # quote time and must not make a missing mark look fresh.
    position_mark_as_of = _management_dict_value(position, "mark_as_of")
    mark_status = "available" if mark_price is not None else "unavailable"
    mark_unavailable_reason = None
    last_mark_at = ""
    if _management_dict_value(position, "mark_unavailable_reason"):
        # Failed valuation: the last known quote is provenance only.
        mark_status = "unavailable"
        mark_unavailable_reason = _management_optional_text(position.get("mark_unavailable_reason"))
        last_mark_at = str(_management_dict_value(position, "last_known_mark_as_of") or "")
    elif position.get("mark_stale") is True:
        mark_status = "stale"
        last_mark_at = str(
            _management_dict_value(position, "mark_as_of", "last_known_mark_as_of") or ""
        )
    elif position_mark_as_of:
        last_mark_at = str(position_mark_as_of)
        raw_now = kwargs.get("snapshot_at") or _default_utc_now()
        try:
            now_dt = datetime.fromisoformat(str(raw_now).replace("Z", "+00:00"))
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=timezone.utc)
            else:
                now_dt = now_dt.astimezone(timezone.utc)
        except ValueError:
            now_dt = datetime.now(timezone.utc)
        try:
            quote_at = datetime.fromisoformat(last_mark_at.replace("Z", "+00:00"))
            if quote_at.tzinfo is None:
                quote_at = None
            else:
                quote_at = quote_at.astimezone(timezone.utc)
        except ValueError:
            quote_at = None

        def _resolve_mark_provenance(
            field_names: Tuple[str, ...],
            *,
            mark_field: str,
        ) -> Any:
            for name in field_names:
                if name in position:
                    return position.get(name)
            for name in field_names:
                if name in mark:
                    return mark.get(name)
            marks_by_symbol = telemetry_dict.get("_marks_by_symbol")
            mark_key = (
                instrument_id
                if instrument_kind == "stock_future" and instrument_id.startswith("ssf:")
                else symbol
            )
            if isinstance(marks_by_symbol, dict) and mark_key:
                sym_mark = marks_by_symbol.get(mark_key)
                if isinstance(sym_mark, dict):
                    telemetry_binding = str(telemetry_dict.get("binding_id") or "").strip()
                    mark_binding = str(sym_mark.get("binding_id") or "").strip()
                    if (
                        not telemetry_binding
                        or not mark_binding
                        or telemetry_binding == mark_binding
                    ) and str(sym_mark.get("as_of") or "") == last_mark_at:
                        if mark_field in sym_mark:
                            return sym_mark.get(mark_field)
            return None

        obs_val = _resolve_mark_provenance(
            ("mark_observed_at", "observed_at"),
            mark_field="observed_at",
        )
        lin_val = _resolve_mark_provenance(
            ("mark_lineage", "lineage"),
            mark_field="lineage",
        )
        cal_val = _resolve_mark_provenance(
            ("mark_calendar_evidence", "calendar_evidence"),
            mark_field="calendar_evidence",
        )
        # A stock future is keyed and aged by its contract instrument id (ssf:),
        # not the underlying cash symbol, as telemetry runtime_summary does.
        freshness_symbol = (
            instrument_id
            if instrument_kind == "stock_future" and instrument_id.startswith("ssf:")
            else symbol
        )
        if quote_at is None or not is_portfolio_mark_fresh(
            symbol=freshness_symbol,
            mark_as_of=quote_at,
            now_dt=now_dt,
            max_mark_age_seconds=172800.0,
            observed_at=obs_val,
            lineage=lin_val,
            calendar_evidence=cal_val,
        ):
            mark_status = "stale"
    elif mark_price is not None:
        last_mark_at = str(
            _management_first_non_empty(
                _management_dict_value(position, "marked_at", "mark_time", "updated_at", "collected_at"),
                _management_dict_value(mark, "marked_at", "mark_time", "updated_at", "collected_at"),
                _management_dict_value(telemetry_dict, "collected_at", "updated_at"),
                _management_dict_value(summary, "collected_at", "updated_at"),
            )
            or ""
        )
    last_known_mark_price = None
    if mark_status != "available":
        last_known_mark_price = _management_as_float(
            _management_first_non_empty(
                _management_dict_value(position, "last_known_mark_price"),
                mark_price if mark_status == "stale" else None,
            )
        )
        mark_price = None
        market_value = None
        # Unrealized PnL is mark minus cost; without a usable mark it is unknown.
        unrealized_pnl = None
        if (
            _management_first_non_empty(
                _management_dict_value(position, "notional", "gross_notional"),
                _management_dict_value(telemetry_dict, "notional", "gross_notional"),
                _management_dict_value(summary, "notional", "gross_notional"),
            )
            is None
        ):
            notional = None
    if positions_status == "unavailable" and position_source_count <= 0:
        # Runtime-level financial totals are not an instrument holding. Keep
        # the coverage row without borrowing a symbol, quantity or valuation.
        symbol = ""
        instrument_id = ""
        quantity = average_price = mark_price = market_value = notional = None
        weight = unrealized_pnl = realized_pnl = total_pnl = None
        margin_reserved = last_known_mark_price = None
        last_mark_at = None
        side = "unknown"
        mark_status = "unavailable"

    source_issues = _management_portfolio_source_issues(
        runtime_id=runtime_id,
        persona_id=persona_id,
        persona_binding_id=persona_binding_id,
        telemetry=telemetry_dict,
        position_source_count=position_source_count,
        explicit_flat=explicit_flat,
    )
    source_status = _management_portfolio_source_status(source_issues)
    risk_state = _management_portfolio_risk_state(
        source_status=source_status,
        source_issues=source_issues,
        deployment_stage=deployment_stage,
    )
    capital_scope = _management_portfolio_capital_scope(
        deployment_stage=deployment_stage,
        capital_pool_id=capital_pool_id,
        sleeve_id=sleeve_id,
        paper_ledger_id=paper_ledger_id,
    )
    links: Dict[str, Any] = {
        "runtime": f"/bff/runtimes/{runtime_id}" if runtime_id else None,
        "capital_pool": f"/bff/capital-pools/{capital_pool_id}" if capital_pool_id else None,
    }
    if persona_id:
        links["persona_fleet"] = f"/management/persona-fleet?persona_id={urllib.parse.quote(persona_id)}"
    link_query: Dict[str, str] = {}
    if persona_id:
        link_query["persona_id"] = persona_id
    if runtime_id:
        link_query["runtime_id"] = runtime_id
    if link_query:
        qs = urllib.parse.urlencode(link_query)
        links["performance_attribution"] = f"/management/performance-attribution?{qs}"
        links["human_review"] = f"/management/human-inbox?{qs}&target_type=portfolio_holding&target_id={urllib.parse.quote(holding_id)}"

    return {
        "id": holding_id,
        "holding_id": holding_id,
        "capital_pool_id": capital_pool_id,
        "broker_id": broker_id,
        "broker_account_ref": broker_id,
        "runtime_id": runtime_id,
        "strategy_id": strategy_id,
        "persona_id": persona_id,
        "symbol": symbol,
        "instrument_id": instrument_id or None,
        "instrument_kind": instrument_kind or None,
        "contract_month": contract_month or None,
        "multiplier": multiplier,
        "margin_reserved": margin_reserved,
        "asset_class": asset_class or "other",
        "side": side,
        "quantity": quantity,
        "average_price": average_price,
        "mark_price": mark_price,
        "market_value": market_value,
        "notional": notional,
        "weight_pct": weight,
        "unrealized_pnl": unrealized_pnl,
        "realized_pnl": realized_pnl,
        "total_pnl": total_pnl,
        "pnl_pct": round(unrealized_pnl / notional * 100, 4) if unrealized_pnl is not None and notional not in (None, 0) else None,
        "exposure_pct": weight,
        "currency": currency,
        "deployment_stage": deployment_stage,
        "positions_status": positions_status,
        "positions_unavailable_reason": positions_reason,
        "source_status": source_status,
        "source_row_count": position_source_count,
        "source_issues": source_issues,
        "telemetry_available": bool(telemetry_dict),
        "telemetry_stale": any(issue.get("code") == "STALE_TELEMETRY" for issue in source_issues),
        "risk_state": risk_state,
        "capital_scope": capital_scope,
        "last_mark_at": last_mark_at or None,
        "mark_source_ref": _management_dict_value(
            position, "mark_source_ref", "last_known_mark_source_ref"
        ),
        "mark_status": mark_status,
        "mark_unavailable_reason": mark_unavailable_reason,
        "last_known_mark_price": last_known_mark_price,
        "reason_code": _management_optional_text(position.get("reason_code")),
        "decision_id": _management_optional_text(position.get("decision_id")),
        "links": links,
    }


def _management_optional_text(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _management_portfolio_positions_state(
    telemetry: Dict[str, Any],
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    summary = telemetry.get("summary") if isinstance(telemetry.get("summary"), dict) else {}
    status = _management_optional_text(
        _management_first_non_empty(telemetry.get("positions_status"), summary.get("positions_status"))
    )
    detail = _management_first_non_empty(
        telemetry.get("positions_unavailable_reason"), summary.get("positions_unavailable_reason")
    )
    detail = detail if isinstance(detail, str) else None
    reason = detail.split(":", 1)[0] if detail else None
    return status.lower() if status else None, reason, detail


def _management_portfolio_source_issues(
    *,
    runtime_id: str,
    persona_id: str,
    persona_binding_id: str,
    telemetry: Dict[str, Any],
    position_source_count: int,
    explicit_flat: bool = False,
) -> List[Dict[str, Any]]:
    issues: List[Dict[str, Any]] = []
    positions_status, positions_reason, positions_detail = _management_portfolio_positions_state(telemetry)
    if not persona_id or not persona_binding_id:
        issues.append({
            "source_name": "persona_bindings",
            "code": "MISSING_PERSONA_BINDING",
            "message": f"Runtime {runtime_id or 'unknown'} does not resolve to a persona capital binding.",
        })
    if not telemetry:
        issues.append({
            "source_name": "telemetry_summaries",
            "code": "MISSING_TELEMETRY",
            "message": f"Telemetry summary is unavailable for runtime {runtime_id or 'unknown'}.",
        })
    elif positions_status == "unavailable":
        issues.append({
            "source_name": "portfolio_holdings",
            "code": "POSITIONS_UNAVAILABLE",
            "reason": positions_reason,
            "detail": positions_detail,
            "message": f"Positions for runtime {runtime_id or 'unknown'} are unavailable.",
        })
    elif position_source_count <= 0 and not explicit_flat and not positions_status:
        issues.append({
            "source_name": "portfolio_holdings",
            "code": "MISSING_HOLDING_ROW",
            "message": f"Telemetry for runtime {runtime_id or 'unknown'} did not include a holding or position row.",
        })

    freshness = str(
        _management_first_non_empty(
            telemetry.get("source_status"),
            telemetry.get("source_state"),
            telemetry.get("data_status"),
            telemetry.get("freshness_status"),
        )
        or ""
    ).strip().lower()
    if bool(telemetry.get("stale")) or freshness in {"stale", "expired", "lagging"}:
        issues.append({
            "source_name": "telemetry_summaries",
            "code": "STALE_TELEMETRY",
            "message": f"Telemetry for runtime {runtime_id or 'unknown'} is stale.",
        })
    elif freshness in {"degraded", "missing", "partial", "timeout", "unavailable", "unhealthy"}:
        issues.append({
            "source_name": "telemetry_summaries",
            "code": "DEGRADED_TELEMETRY",
            "message": f"Telemetry for runtime {runtime_id or 'unknown'} is degraded.",
        })
    return issues


def _management_portfolio_source_status(issues: List[Dict[str, Any]]) -> str:
    codes = {str(issue.get("code") or "") for issue in issues}
    if "STALE_TELEMETRY" in codes:
        return "stale"
    if codes:
        return "degraded"
    return "ok"


def _management_portfolio_risk_state(
    *,
    source_status: str,
    source_issues: List[Dict[str, Any]],
    deployment_stage: str,
) -> str:
    codes = {str(issue.get("code") or "") for issue in source_issues}
    if "MISSING_PERSONA_BINDING" in codes:
        return "missing_binding"
    if "STALE_TELEMETRY" in codes:
        return "stale_telemetry"
    if source_status == "degraded":
        return "degraded_source"
    if deployment_stage == "live":
        return "live_exposure"
    if deployment_stage == "canary":
        return "canary_exposure"
    if deployment_stage == "paper":
        return "paper_exposure"
    return "unknown"


def _management_portfolio_capital_scope(
    *,
    deployment_stage: str,
    capital_pool_id: str,
    sleeve_id: str,
    paper_ledger_id: str,
) -> Dict[str, Any]:
    if deployment_stage == "paper":
        scope_kind = "paper_ledger"
        scope_id = paper_ledger_id
    elif deployment_stage == "canary":
        scope_kind = "canary_sleeve"
        scope_id = sleeve_id
    elif deployment_stage == "live":
        scope_kind = "live_capital_pool"
        scope_id = capital_pool_id
    else:
        scope_kind = "unclassified"
        scope_id = capital_pool_id or sleeve_id or paper_ledger_id
    return {
        "stage": deployment_stage or "unknown",
        "scope_kind": scope_kind,
        "scope_id": scope_id or None,
    }


def _management_portfolio_incident(metadata: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    issues = metadata.get("source_issues") if isinstance(metadata.get("source_issues"), list) else []
    if not issues:
        return None
    runtime_id = str(metadata.get("runtime_id") or "")
    holding_id = str(metadata.get("holding_id") or metadata.get("id") or runtime_id or "unassigned")
    risk_state = str(metadata.get("risk_state") or "degraded_source")
    severity = "high" if risk_state in {"missing_binding", "degraded_source"} else "medium"
    review_href = f"/management/human-inbox?target_type=portfolio_holding&target_id={urllib.parse.quote(holding_id)}"
    return {
        "id": f"portfolio-risk-{risk_state}-{holding_id}",
        "kind": risk_state,
        "status": "open",
        "severity": severity,
        "message": "; ".join(str(issue.get("message") or issue.get("code") or "") for issue in issues if issue),
        "risk_state": risk_state,
        "source_status": metadata.get("source_status"),
        "source_issues": issues,
        "identity": {"portfolio_id": holding_id},
        "links": {"human_review": review_href},
    }


def _management_normalized_status(record: Optional[Dict[str, Any]]) -> str:
    if not isinstance(record, dict):
        return "unknown"
    val = (
        record.get("status")
        or record.get("state")
        or record.get("lifecycle_state")
        or record.get("validity")
        or "unknown"
    )
    return str(val).strip().lower()


def _management_first_float(record: Dict[str, Any], *keys: str) -> Optional[float]:
    for key in keys:
        parts = key.split(".")
        cur: Any = record
        for part in parts:
            if isinstance(cur, dict):
                cur = cur.get(part)
            else:
                cur = None
                break
        f = _management_as_float(cur)
        if f is not None:
            return f
    return None



def _management_telemetry_rollup(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    pnl_values: List[float] = []
    unrealized_values: List[float] = []
    daily_pnl_values: List[float] = []
    drawdown_values: List[float] = []
    fill_rates: List[float] = []
    total_trades = 0
    latest_collected_at: Optional[str] = None
    for record in records:
        pnl = _management_first_float(record, "pnl", "summary.total_pnl", "summary.pnl")
        unrealized = _management_first_float(record, "unrealized_pnl", "summary.unrealized_pnl", "metrics.unrealized_pnl")
        daily = _management_first_float(record, "daily_pnl", "pnl_today", "summary.daily_pnl", "summary.pnl_today", "metrics.daily_pnl")
        drawdown = _management_first_float(record, "drawdown", "max_drawdown", "summary.max_drawdown")
        fill_rate = _management_first_float(record, "fill_rate", "summary.fill_rate")
        trades = _management_first_float(record, "total_trades", "summary.total_trades")
        collected_at = str(record.get("collected_at") or record.get("collectedAt") or record.get("updated_at") or "").strip()
        if pnl is not None:
            pnl_values.append(pnl)
        if unrealized is not None:
            unrealized_values.append(unrealized)
        if daily is not None:
            daily_pnl_values.append(daily)
        if drawdown is not None:
            drawdown_values.append(drawdown)
        if fill_rate is not None:
            fill_rates.append(fill_rate)
        if trades is not None:
            total_trades += int(trades)
        if collected_at and (latest_collected_at is None or collected_at > latest_collected_at):
            latest_collected_at = collected_at
    return {
        "runtime_count": len(records),
        "total_pnl": round(sum(pnl_values), 6) if pnl_values else None,
        "unrealized_pnl": round(sum(unrealized_values), 6) if unrealized_values else None,
        "daily_pnl": round(sum(daily_pnl_values), 6) if daily_pnl_values else None,
        "max_drawdown": max(drawdown_values) if drawdown_values else None,
        "average_fill_rate": round(sum(fill_rates) / len(fill_rates), 6) if fill_rates else None,
        "total_trades": total_trades,
        "latest_collected_at": latest_collected_at,
    }


def _management_portfolio_book_index_relations(
    bindings: List[Dict[str, Any]],
    deployment_plans: List[Dict[str, Any]],
    runtime_bindings: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Pre-index bindings, deployment plans, and runtime bindings once in O(N)."""
    bindings_by_pool: Dict[str, List[Dict[str, Any]]] = {}
    for b in bindings:
        if not isinstance(b, dict):
            continue
        pid = str(b.get("capital_pool_id") or b.get("pool_id") or "").strip()
        if pid:
            bindings_by_pool.setdefault(pid, []).append(b)

    plans_by_pool: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
    plans_by_binding: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
    for idx, p in enumerate(deployment_plans):
        if not isinstance(p, dict):
            continue
        pid = str(p.get("capital_pool_id") or p.get("target_pool_id") or p.get("pool_id") or "").strip()
        if pid:
            plans_by_pool.setdefault(pid, []).append((idx, p))
        for raw_bid in (p.get("binding_ids") or []):
            bid = str(raw_bid)
            if bid:
                plans_by_binding.setdefault(bid, []).append((idx, p))

    runtimes_by_pool: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
    runtimes_by_plan: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
    for idx, r in enumerate(runtime_bindings):
        if not isinstance(r, dict):
            continue
        pid = str(r.get("capital_pool_id") or r.get("pool_id") or "").strip()
        if pid:
            runtimes_by_pool.setdefault(pid, []).append((idx, r))
        plan_id = str(r.get("plan_id") or r.get("deployment_plan_id") or "").strip()
        if plan_id:
            runtimes_by_plan.setdefault(plan_id, []).append((idx, r))

    return {
        "bindings_by_pool": bindings_by_pool,
        "plans_by_pool": plans_by_pool,
        "plans_by_binding": plans_by_binding,
        "runtimes_by_pool": runtimes_by_pool,
        "runtimes_by_plan": runtimes_by_plan,
    }


def _management_portfolio_book_entry(
    pool: Dict[str, Any],
    *,
    bindings: List[Dict[str, Any]],
    deployment_plans: List[Dict[str, Any]],
    runtime_bindings: List[Dict[str, Any]],
    telemetry_by_runtime_id: Dict[str, Dict[str, Any]],
    relation_index: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    pool_id = str(pool.get("pool_id") or pool.get("id") or "").strip()
    if relation_index is not None:
        pool_bindings = list(relation_index["bindings_by_pool"].get(pool_id, ()))
        pool_binding_ids = {
            str(b.get("binding_id") or b.get("id") or b.get("persona_capital_binding_id") or "").strip()
            for b in pool_bindings
        }
        pool_binding_ids.discard("")
        matched_plans: Dict[int, Dict[str, Any]] = {}
        for idx, p in relation_index["plans_by_pool"].get(pool_id, ()):
            matched_plans[idx] = p
        plans_by_binding = relation_index["plans_by_binding"]
        for bid in pool_binding_ids:
            for idx, p in plans_by_binding.get(bid, ()):
                matched_plans[idx] = p
        pool_plans = [matched_plans[idx] for idx in sorted(matched_plans)]
        pool_plan_ids = {str(p.get("plan_id") or p.get("id") or "").strip() for p in pool_plans}
        pool_plan_ids.discard("")
        matched_runtimes: Dict[int, Dict[str, Any]] = {}
        for idx, r in relation_index["runtimes_by_pool"].get(pool_id, ()):
            matched_runtimes[idx] = r
        runtimes_by_plan = relation_index["runtimes_by_plan"]
        for plan_id in pool_plan_ids:
            for idx, r in runtimes_by_plan.get(plan_id, ()):
                matched_runtimes[idx] = r
        pool_runtimes = [matched_runtimes[idx] for idx in sorted(matched_runtimes)]
    else:
        pool_bindings = [
            b for b in bindings
            if str(b.get("capital_pool_id") or b.get("pool_id") or "").strip() == pool_id
        ]
        pool_binding_ids = {
            str(b.get("binding_id") or b.get("id") or b.get("persona_capital_binding_id") or "").strip()
            for b in pool_bindings
        }
        pool_binding_ids.discard("")
        pool_plans = [
            p for p in deployment_plans
            if str(p.get("capital_pool_id") or p.get("target_pool_id") or p.get("pool_id") or "").strip() == pool_id
            or bool(pool_binding_ids.intersection(str(v) for v in (p.get("binding_ids") or [])))
        ]
        pool_plan_ids = {str(p.get("plan_id") or p.get("id") or "").strip() for p in pool_plans}
        pool_plan_ids.discard("")

        pool_runtimes = [
            r for r in runtime_bindings
            if str(r.get("capital_pool_id") or r.get("pool_id") or "").strip() == pool_id
            or str(r.get("plan_id") or r.get("deployment_plan_id") or "").strip() in pool_plan_ids
        ]
    pool_runtime_ids = list(
        dict.fromkeys(
            str(r.get("runtime_id") or r.get("id") or r.get("binding_id") or "").strip()
            for r in pool_runtimes
            if str(r.get("runtime_id") or r.get("id") or r.get("binding_id") or "").strip()
        )
    )
    telemetry_records = [
        telemetry_by_runtime_id[rid]
        for rid in pool_runtime_ids
        if rid in telemetry_by_runtime_id
    ]
    telemetry = _management_telemetry_rollup(telemetry_records)

    risk_budget = _management_as_float(pool.get("risk_budget"))
    current_exposure = _management_as_float(pool.get("current_exposure"))
    utilization = round(current_exposure / risk_budget, 6) if current_exposure is not None and risk_budget not in (None, 0) else None

    runtime_ids_set = {
        str(r.get("runtime_id") or r.get("id") or r.get("binding_id") or "").strip()
        for r in pool_runtimes
        if str(r.get("runtime_id") or r.get("id") or r.get("binding_id") or "").strip()
    }
    if pool.get("runtime_id"):
        runtime_ids_set.add(str(pool["runtime_id"]).strip())
    runtime_ids = sorted(runtime_ids_set)

    persona_ids_set = {str(b.get("persona_id") or "").strip() for b in pool_bindings}
    if pool.get("persona_id"):
        persona_ids_set.add(str(pool["persona_id"]).strip())
    persona_ids_set.discard("")

    strategy_ids_set = {
        str(x.get("strategy_id") or "").strip()
        for x in pool_bindings + pool_plans + pool_runtimes
    }
    if pool.get("strategy_id"):
        strategy_ids_set.add(str(pool["strategy_id"]).strip())
    strategy_ids_set.discard("")

    sleeve_ids_set = {str(x.get("sleeve_id") or "").strip() for x in pool_bindings + pool_plans + pool_runtimes}
    if pool.get("sleeve_id"):
        sleeve_ids_set.add(str(pool["sleeve_id"]).strip())
    sleeve_ids_set.discard("")

    artifact_ids_set = {str(x.get("artifact_id") or "").strip() for x in pool_plans + pool_runtimes}
    if pool.get("artifact_id"):
        artifact_ids_set.add(str(pool["artifact_id"]).strip())
    artifact_ids_set.discard("")

    broker_ids_set = {str(x.get("broker_id") or "").strip() for x in pool_bindings + pool_plans + pool_runtimes}
    if pool.get("broker_id"):
        broker_ids_set.add(str(pool["broker_id"]).strip())
    broker_ids_set.discard("")

    active_bindings = [b for b in pool_bindings if _management_normalized_status(b) == "active" or str(b.get("validity") or "").strip().lower() == "active"]
    approved_plans = [p for p in pool_plans if _management_normalized_status(p) in {"approved", "executing", "executed", "active"}]
    active_runtimes = [r for r in pool_runtimes if _management_normalized_status(r) in {"active", "running", "healthy"}]

    return {
        "id": pool_id,
        "pool_id": pool_id,
        "capital_pool_id": pool_id,
        "name": pool.get("name") or pool_id,
        "status": pool.get("status") or "unknown",
        "risk_policy_ref": pool.get("risk_policy_ref"),
        "currency": pool.get("currency"),
        "risk_budget": risk_budget,
        "current_exposure": current_exposure,
        "risk_budget_utilization": utilization,
        "risk_state": _management_exposure_risk_state(utilization),
        "exposure": {
            "amount": current_exposure,
            "risk_budget": risk_budget,
            "risk_budget_utilization": utilization,
            "source": "capital_pool",
        },
        "pnl": telemetry["total_pnl"],
        "total_pnl": telemetry["total_pnl"],
        "binding_count": len(pool_bindings),
        "active_binding_count": len(active_bindings),
        "deployment_count": len(pool_plans),
        "runtime_count": len(pool_runtimes),
        "active_runtime_count": len(active_runtimes),
        "paper_runtime_count": len([r for r in pool_runtimes if str(r.get("deployment_stage") or r.get("deployment_mode") or "").lower() == "paper"]),
        "live_runtime_count": len([r for r in pool_runtimes if str(r.get("deployment_stage") or r.get("deployment_mode") or "").lower() == "live"]),
        "binding_ids": sorted(pool_binding_ids),
        "deployment_ids": sorted(pool_plan_ids),
        "runtime_ids": runtime_ids,
        "persona_ids": sorted(persona_ids_set),
        "strategy_ids": sorted(strategy_ids_set),
        "telemetry": telemetry,
    }


def _management_portfolio_telemetry_snapshot_with_raw(
    read_store: Any, runtime_bindings: List[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """Read one owner telemetry collection for this portfolio projection, returning indexed + raw lists."""
    runtime_ids = list(
        dict.fromkeys(
            rid
            for rid in (
                _management_record_id(runtime, "runtime_id", "id", "binding_id")
                for runtime in runtime_bindings
            )
            if rid
        )
    )
    if not runtime_ids:
        return {}, []
    list_summaries = getattr(read_store, "list_telemetry_summaries", None)
    if callable(list_summaries):
        wanted = set(runtime_ids)
        raw_summaries = list_summaries() or []
        summary_iter = [
            s for s in (list(raw_summaries.values()) if isinstance(raw_summaries, dict) else list(raw_summaries))
            if isinstance(s, dict)
        ]
        first_match: Dict[str, Dict[str, Any]] = {}
        for summary in summary_iter:
            for key in ("runtime_id", "id"):
                runtime_id = summary.get(key)
                if isinstance(runtime_id, str) and runtime_id in wanted:
                    first_match.setdefault(runtime_id, summary)
        indexed = {runtime_id: first_match[runtime_id] for runtime_id in runtime_ids if runtime_id in first_match}
        return indexed, summary_iter
    # Existing get-only read surfaces retain their original lookup contract.
    get_summary = getattr(read_store, "get_telemetry_summary", None)
    if get_summary is None:
        return {}, []
    result: Dict[str, Dict[str, Any]] = {}
    raw_list: List[Dict[str, Any]] = []
    for runtime_id in runtime_ids:
        summary = get_summary(runtime_id)
        if summary is not None:
            result[runtime_id] = summary
            if isinstance(summary, dict):
                raw_list.append(summary)
    return result, raw_list


def _management_portfolio_telemetry_snapshot(
    read_store: Any, runtime_bindings: List[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Read one owner collection for this portfolio projection, preserving lookup order."""
    indexed, _ = _management_portfolio_telemetry_snapshot_with_raw(read_store, runtime_bindings)
    return indexed


def _management_portfolio_book_pool_sources(
    read_store: Any,
    *,
    status: Optional[str] = None,
    risk_policy_ref: Optional[str] = None,
    build_entries: bool = True,
) -> Dict[str, Any]:
    capital_pools = (read_store.list_capital_pools(status=status, risk_policy_ref=risk_policy_ref) or []) if hasattr(read_store, "list_capital_pools") else []
    bindings = (read_store.list_bindings() or []) if hasattr(read_store, "list_bindings") else []
    deployment_plans = (read_store.list_deployment_plans() or []) if hasattr(read_store, "list_deployment_plans") else []
    runtime_bindings = (read_store.list_runtime_bindings() or []) if hasattr(read_store, "list_runtime_bindings") else []

    telemetry_by_runtime_id, telemetry_summaries = _management_portfolio_telemetry_snapshot_with_raw(read_store, runtime_bindings)
    relation_index = _management_portfolio_book_index_relations(bindings, deployment_plans, runtime_bindings)

    entries: List[Dict[str, Any]] = []
    if build_entries:
        entries = sorted(
            (
                _management_portfolio_book_entry(
                    pool,
                    bindings=bindings,
                    deployment_plans=deployment_plans,
                    runtime_bindings=runtime_bindings,
                    telemetry_by_runtime_id=telemetry_by_runtime_id,
                    relation_index=relation_index,
                )
                for pool in capital_pools
            ),
            key=lambda entry: str(entry.get("pool_id") or ""),
        )
    return {
        "capital_pools": capital_pools,
        "bindings": bindings,
        "deployment_plans": deployment_plans,
        "runtime_bindings": runtime_bindings,
        "telemetry_by_runtime_id": telemetry_by_runtime_id,
        "telemetry_summaries": telemetry_summaries,
        "relation_index": relation_index,
        "entries": entries,
    }


def _management_trading_tenant_scope(
    raw_personas: List[Dict[str, Any]],
    all_runtimes: List[Dict[str, Any]],
    caller_tenant: Optional[str],
) -> Dict[str, Any]:
    """Tenant arguments for ``admit_trading_scope``, shared by every portfolio-book view."""
    any_binding_has_tenant = any(
        isinstance(r, dict)
        and (
            r.get("tenant_id") not in (None, "")
            or (isinstance(r.get("metadata"), dict) and r["metadata"].get("tenant_id") not in (None, ""))
        )
        for r in all_runtimes
    )
    any_persona_matches_tenant = bool(caller_tenant) and any(
        str(p.get("tenant_id") or "").strip() == str(caller_tenant)
        for p in raw_personas
    )
    effective_tenant = (
        str(caller_tenant)
        if (caller_tenant and (any_persona_matches_tenant or any_binding_has_tenant))
        else None
    )
    return {
        "tenant_id": effective_tenant,
        "require_binding_tenant": bool(effective_tenant and any_binding_has_tenant),
    }


def _management_trading_directory(read_store: Any) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Persona directory and caller tenant (reusing request-scoped snapshots)."""
    from ..core.owner_reads import (
        authorization as _owner_authorization,
        selected_tenant as _owner_selected_tenant,
        shared_persona_directory_list as _shared_persona_directory_list,
        verified_caller_tenant as _verified_caller_tenant,
    )

    raw_personas: List[Dict[str, Any]] = []
    if hasattr(read_store, "list_personas"):
        try:
            fetched_personas = _shared_persona_directory_list(read_store, lambda: read_store.list_personas())
            if isinstance(fetched_personas, list):
                raw_personas = [p for p in fetched_personas if isinstance(p, dict)]
        except Exception:
            raw_personas = []

    caller_tenant = _owner_selected_tenant.get()
    if _owner_authorization.get():
        try:
            caller_tenant = _verified_caller_tenant()
        except Exception:
            pass
    return raw_personas, caller_tenant


def _management_trading_pool_ids(
    trading_scope: Dict[str, Any],
    all_plans: List[Dict[str, Any]],
    all_bindings: List[Dict[str, Any]],
    all_pools: List[Dict[str, Any]],
) -> Set[str]:
    admitted_persona_ids = trading_scope["admitted_persona_ids"]
    admitted_plan_ids = {
        str(b.get("plan_id") or b.get("deployment_plan_id") or "").strip()
        for b in trading_scope["admitted_bindings"]
        if str(b.get("plan_id") or b.get("deployment_plan_id") or "").strip()
    }
    trading_pool_ids: Set[str] = set(trading_scope["admitted_pool_ids"])
    for plan in all_plans:
        if not isinstance(plan, dict):
            continue
        plan_id = str(plan.get("plan_id") or plan.get("id") or "").strip()
        if plan_id and plan_id in admitted_plan_ids:
            pid_pool = str(plan.get("capital_pool_id") or plan.get("target_pool_id") or plan.get("pool_id") or "").strip()
            if pid_pool:
                trading_pool_ids.add(pid_pool)
    for cb in all_bindings:
        if not isinstance(cb, dict):
            continue
        if _management_runtime_is_terminal(cb):
            continue
        if str(cb.get("persona_id") or "").strip() in admitted_persona_ids:
            cb_pool = str(cb.get("capital_pool_id") or cb.get("pool_id") or "").strip()
            if cb_pool:
                trading_pool_ids.add(cb_pool)
    for pool in all_pools:
        if not isinstance(pool, dict):
            continue
        if str(pool.get("persona_id") or "").strip() in admitted_persona_ids:
            pool_id = str(pool.get("pool_id") or pool.get("id") or "").strip()
            if pool_id:
                trading_pool_ids.add(pool_id)
    return trading_pool_ids


def _management_trading_capital_snapshot(
    raw_personas: List[Dict[str, Any]],
    all_runtimes: List[Dict[str, Any]],
    telemetry_summaries: List[Dict[str, Any]],
    telemetry_by_runtime_id: Dict[str, Dict[str, Any]],
    *,
    caller_tenant: Optional[str],
    snapshot_at: str,
) -> Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]]]:
    """Shared portfolio-book/control-room trading scope and ledger valuation."""
    from ..management_read_models.trading_performance import (
        admit_trading_scope as _admit_trading_scope,
        binding_id_of as _trading_binding_id_of,
        compute_trading_portfolio_totals as _compute_trading_portfolio_totals,
        extract_binding_ledger_performance as _extract_binding_ledger_performance,
        normalize_trading_stage as _normalize_trading_stage,
        runtime_id_of as _trading_runtime_id_of,
    )

    trading_scope = _admit_trading_scope(
        raw_personas,
        all_runtimes,
        **_management_trading_tenant_scope(raw_personas, all_runtimes, caller_tenant),
    )
    admitted_bindings = trading_scope["admitted_bindings"]
    personas_by_id = trading_scope["personas_by_id"]
    # Match telemetry by (runtime_id, binding_id) from the single collection already read.
    telemetry_by_rb_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for rec in telemetry_summaries:
        if isinstance(rec, dict):
            r_rid = str(rec.get("runtime_id") or rec.get("id") or "").strip()
            r_bid = str(rec.get("runtime_binding_id") or rec.get("binding_id") or "").strip()
            if r_rid and r_bid:
                telemetry_by_rb_key[(r_rid, r_bid)] = rec

    perf_rows: List[Dict[str, Any]] = []
    admitted_telemetry_records: List[Dict[str, Any]] = []
    for binding in admitted_bindings:
        rid = _trading_runtime_id_of(binding)
        bid = _trading_binding_id_of(binding)
        pid = str(binding.get("persona_id") or "").strip()
        matched_tel = telemetry_by_rb_key.get((rid, bid)) if (rid and bid) else None
        if matched_tel is None and rid:
            matched_tel = telemetry_by_runtime_id.get(rid)
        if isinstance(matched_tel, dict):
            admitted_telemetry_records.append(matched_tel)
        perf_rows.append(
            _extract_binding_ledger_performance(
                binding,
                matched_tel if isinstance(matched_tel, dict) else None,
                snapshot_at=snapshot_at,
                persona=personas_by_id.get(pid),
            )
        )
    trading_totals = _compute_trading_portfolio_totals(perf_rows)

    return trading_scope, trading_totals, admitted_telemetry_records


def _capital_degraded_reasons(totals: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Keep member causes that the portfolio's first-reason summary cannot show."""
    member_fields = {
        "totalNav": ("nav", "portfolio_value"),
        "totalCash": ("cash",),
        "grossExposure": ("gross_exposure",),
        "unrealizedPnl": ("unrealized_pnl",),
        "pnlToday": ("pnl_today",),
        "total_pnl": ("pnl",),
        "leverage": ("gross_exposure", "nav", "portfolio_value"),
    }
    expected_pnl = {"not_a_trading_day", "session_not_open"}
    rows = totals["persona_breakdown"]
    mixed_currencies = len({row["currency"] for row in rows if row.get("currency")}) > 1
    degraded = []
    for field, summary in totals["unavailable_reasons"].items():
        members = []
        keys = (*member_fields.get(field, ()), field)
        for row in rows:
            reasons = row["unavailable_reasons"]
            cause = next((reasons[key] for key in keys if reasons.get(key)), None)
            if field == "pnlToday" and cause in expected_pnl:
                cause = None
            # Currency verification gates every sum, including otherwise valued rows.
            if summary in {"missing_currency", "mixed_currency_without_fx"}:
                if not row.get("currency") or mixed_currencies:
                    cause = cause or reasons.get("currency") or summary
            if not cause:
                continue
            members.append({"persona_id": row["persona_id"], "persona_name": row["persona_name"], "reason": cause})
        if field == "pnlToday" and summary in expected_pnl:
            if not members:
                continue
            # An expected first gap can hide a later member's real failure.
            summary = members[0]["reason"]
        degraded.append({"field": field, "reason": summary, "members": members})
    return degraded


def _control_room_capital_snapshot(read_store: Any, *, snapshot_at: str) -> Dict[str, Any]:
    """Read only inputs used by the capital card; share portfolio-book valuation."""
    from ..core.owner_reads import (
        shared_persona_directory_list, selected_tenant, authorization, verified_caller_tenant,
    )
    from ..management_read_models.trading_performance import trading_scope_bindings
    runtimes = read_store.list_runtime_bindings() or []
    scoped_runtimes = trading_scope_bindings(runtimes)
    personas = shared_persona_directory_list(read_store, lambda: read_store.list_personas(), scoped_runtimes)
    if not personas and scoped_runtimes:
        raise ValueError("persona_directory_unavailable")
    telemetry, raw = _management_portfolio_telemetry_snapshot_with_raw(read_store, runtimes)
    tenant = verified_caller_tenant() if authorization.get() else selected_tenant.get()
    _, totals, _ = _management_trading_capital_snapshot(
        personas or [], runtimes, raw, telemetry, caller_tenant=tenant, snapshot_at=snapshot_at,
    )
    degraded = _capital_degraded_reasons(totals)
    fields = ("totalNav", "totalCash", "grossExposure", "pnlToday", "total_pnl",
              "currency", "as_of", "last_fill_at", "unavailable_reasons", "persona_breakdown")
    data = {key: totals[key] for key in fields}
    data["persona_breakdown"] = [
        {key: row.get(key) for key in ("persona_id", "persona_name", "nav", "cash", "gross_exposure", "pnl", "pnl_today")}
        for row in totals["persona_breakdown"]
    ]
    surface: Dict[str, Any] = {
        "status": "degraded" if degraded else "ok",
        "source": "portfolio_book_valuation", "snapshot_at": snapshot_at,
    }
    if degraded:
        surface["degraded_reasons"] = degraded
    return {"data": data, "meta": {"surfaces": {"capital_snapshot": surface}}}


def _pm12_portfolio_book_response(
    read_store: Any,
    *,
    query_params: Optional[Dict[str, Any]] = None,
    page_token: Optional[str] = None,
    page_size: int = 50,
    utc_now_fn: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    from ..personas.service import _filter_by_common_identifiers
    from ..agora.performance.service import _pm12_page_slice
    qp = query_params or {}
    snapshot_at = utc_now_fn() if utc_now_fn else _default_utc_now()
    sources = _management_portfolio_book_pool_sources(
        read_store,
        status=qp.get("status"),
        risk_policy_ref=qp.get("risk_policy_ref"),
        build_entries=False,
    )
    all_pools = sources["capital_pools"]
    all_bindings = sources["bindings"]
    all_plans = sources["deployment_plans"]
    all_runtimes = sources["runtime_bindings"]
    telemetry_by_runtime_id = sources["telemetry_by_runtime_id"]
    telemetry_summaries = sources.get("telemetry_summaries") or []
    relation_index = sources.get("relation_index")

    raw_personas, caller_tenant = _management_trading_directory(read_store)

    from ..management_read_models.trading_performance import (
        admit_trading_scope as _admit_trading_scope,
        binding_id_of as _trading_binding_id_of,
        compute_trading_portfolio_totals as _compute_trading_portfolio_totals,
        extract_binding_ledger_performance as _extract_binding_ledger_performance,
        normalize_trading_stage as _normalize_trading_stage,
        runtime_id_of as _trading_runtime_id_of,
    )

    has_persona_scope = bool(raw_personas) and any(
        isinstance(r, dict) and r.get("persona_id") for r in all_runtimes
    )
    all_pop_active_pools = [p for p in all_pools if _management_normalized_status(p) in {"active", "ready"}]
    all_pop_active_pool_count = len(all_pop_active_pools)
    all_pop_runtime_count = len(all_runtimes)
    all_pop_active_runtime_count = len([r for r in all_runtimes if _management_normalized_status(r) in {"active", "running", "healthy"}])
    all_pop_paper_runtime_count = len([r for r in all_runtimes if _normalize_trading_stage(r) == "paper"])
    all_pop_live_runtime_count = len([r for r in all_runtimes if _normalize_trading_stage(r) == "live"])

    if has_persona_scope:
        trading_scope, trading_totals, admitted_telemetry_records = _management_trading_capital_snapshot(
            raw_personas, all_runtimes, telemetry_summaries, telemetry_by_runtime_id,
            caller_tenant=caller_tenant, snapshot_at=snapshot_at,
        )
        admitted_bindings = trading_scope["admitted_bindings"]
        personas_by_id = trading_scope["personas_by_id"]
        admitted_persona_ids = trading_scope["admitted_persona_ids"]
        admitted_plan_ids = {
            str(b.get("plan_id") or b.get("deployment_plan_id") or "").strip()
            for b in admitted_bindings
            if str(b.get("plan_id") or b.get("deployment_plan_id") or "").strip()
        }
        trading_pool_ids = _management_trading_pool_ids(trading_scope, all_plans, all_bindings, all_pools)

        explicit_pool_filter = qp.get("capitalPoolId") or qp.get("capital_pool_id") or qp.get("pool")
        target_pools = (
            all_pools
            if explicit_pool_filter
            else [
                pool for pool in all_pools
                if isinstance(pool, dict)
                and str(pool.get("pool_id") or pool.get("id") or "").strip() in trading_pool_ids
            ]
        )
        entries = sorted(
            (
                _management_portfolio_book_entry(
                    pool,
                    bindings=all_bindings,
                    deployment_plans=all_plans,
                    runtime_bindings=all_runtimes,
                    telemetry_by_runtime_id=telemetry_by_runtime_id,
                    relation_index=relation_index,
                )
                for pool in target_pools
            ),
            key=lambda entry: str(entry.get("pool_id") or ""),
        )

        entries = _filter_by_common_identifiers(
            entries,
            persona_id=qp.get("personaId") or qp.get("persona_id"),
            persona=qp.get("persona"),
            runtime_id=qp.get("runtimeId") or qp.get("runtime_id"),
            runtime=qp.get("runtime"),
            strategy_id=qp.get("strategyId") or qp.get("strategy_id"),
            strategy=qp.get("strategy"),
            capital_pool_id=explicit_pool_filter,
            pool=qp.get("pool"),
            sleeve_id=qp.get("sleeveId") or qp.get("sleeve_id"),
            sleeve=qp.get("sleeve"),
            artifact_id=qp.get("artifactId") or qp.get("artifact_id"),
            artifact=qp.get("artifact"),
            broker_id=qp.get("brokerId") or qp.get("broker_id"),
            broker=qp.get("broker"),
            stage=qp.get("stage"),
            period=qp.get("period"),
            as_of=qp.get("asOf") or qp.get("as_of"),
        )
        total = len(entries)
        page_items, next_page_token = _pm12_page_slice(entries, page_token, page_size)
        portfolio_telemetry = _management_telemetry_rollup(admitted_telemetry_records)

        dataset_source = getattr(read_store, "dataset_source", None) or (lambda ds: "canonical")
        tel_src = dataset_source("telemetry_summaries")
        tel_status = "unavailable" if tel_src in ("missing", "unavailable") or not admitted_telemetry_records else "ok"

        trading_pools = [
            p for p in all_pools
            if str(p.get("pool_id") or p.get("id") or "").strip() in trading_pool_ids
        ]
        trading_active_pools = [
            p for p in trading_pools if _management_normalized_status(p) in {"active", "ready"}
        ]
        active_capital_pools = len(trading_active_pools) if trading_pools else len(trading_pool_ids)

        highest_risk_pool_id = None
        max_util = -1.0
        for e in entries:
            u = e.get("risk_budget_utilization")
            if u is not None and u > max_util:
                max_util = u
                highest_risk_pool_id = e.get("capital_pool_id") or e.get("id")

        trading_active_runtimes = len([r for r in admitted_bindings if _management_normalized_status(r) in {"active", "running", "healthy"}])
        trading_paused_runtimes = len([r for r in admitted_bindings if _management_normalized_status(r) in {"paused", "pending_pause"}])
        trading_paper_runtimes = len([r for r in admitted_bindings if _normalize_trading_stage(r) == "paper"])
        trading_live_runtimes = len([r for r in admitted_bindings if _normalize_trading_stage(r) == "live"])
        trading_bindings = [
            b for b in all_bindings
            if isinstance(b, dict) and str(b.get("persona_id") or "").strip() in admitted_persona_ids
        ]

        summary = {
            "active_capital_pools": active_capital_pools,
            "active_capital_pool_count": active_capital_pools,
            "trading_pool_count": len(trading_pool_ids),
            "trading_persona_count": len(admitted_persona_ids),
            "binding_count": len(trading_bindings),
            "active_binding_count": len([b for b in trading_bindings if _management_normalized_status(b) == "active" or str(b.get("validity") or "").strip().lower() == "active"]),
            "deployment_count": len(admitted_plan_ids),
            "runtime_count": len(admitted_bindings),
            "active_runtime_count": trading_active_runtimes,
            "paused_runtime_count": trading_paused_runtimes,
            "paper_runtime_count": trading_paper_runtimes,
            "live_runtime_count": trading_live_runtimes,
            # Preserve all-population counts under separate names so no other page silently changes meaning.
            "all_population_active_capital_pools": all_pop_active_pool_count,
            "all_population_active_capital_pool_count": all_pop_active_pool_count,
            "all_population_pool_count": len(all_pools),
            "all_population_binding_count": len(all_bindings),
            "all_population_deployment_count": len(all_plans),
            "all_population_runtime_count": all_pop_runtime_count,
            "all_population_active_runtime_count": all_pop_active_runtime_count,
            "all_population_paper_runtime_count": all_pop_paper_runtime_count,
            "all_population_live_runtime_count": all_pop_live_runtime_count,
            "telemetry_runtime_count": len(admitted_telemetry_records),
            "total_nav": trading_totals["totalNav"],
            "total_cash": trading_totals["totalCash"],
            "gross_exposure": trading_totals["grossExposure"],
            "leverage": trading_totals["leverage"],
            "unrealized_pnl": trading_totals["unrealizedPnl"],
            "pnl_today": trading_totals["pnlToday"],
            "total_pnl": trading_totals["total_pnl"],
            "currency": trading_totals["currency"],
            "pnl_currency": trading_totals["currency"],
            "as_of": trading_totals["as_of"],
            "unavailable_reasons": trading_totals["unavailable_reasons"],
            "max_drawdown": portfolio_telemetry["max_drawdown"],
            "average_fill_rate": portfolio_telemetry["average_fill_rate"],
            "total_trades": portfolio_telemetry["total_trades"],
            "latest_telemetry_at": trading_totals["as_of"] or portfolio_telemetry["latest_collected_at"],
        }
        surfaces = {
            "portfolio_book": {"status": "degraded" if tel_status == "unavailable" else "ok", "source": "bff_composed", "snapshot_at": snapshot_at},
            "capital_pools": {"status": "ok", "source": dataset_source("capital_pools"), "snapshot_at": snapshot_at},
            "persona_bindings": {"status": "ok", "source": dataset_source("persona_bindings"), "snapshot_at": snapshot_at},
            "deployment_plans": {"status": "ok", "source": dataset_source("deployment_plans"), "snapshot_at": snapshot_at},
            "runtime_bindings": {"status": "ok", "source": dataset_source("runtime_bindings"), "snapshot_at": snapshot_at},
            "telemetry_summaries": {"status": tel_status, "source": tel_src, "snapshot_at": snapshot_at},
        }
        data: Dict[str, Any] = {
            "totalNav": trading_totals["totalNav"],
            "totalCash": trading_totals["totalCash"],
            "grossExposure": trading_totals["grossExposure"],
            "leverage": trading_totals["leverage"],
            "unrealizedPnl": trading_totals["unrealizedPnl"],
            "pnlToday": trading_totals["pnlToday"],
            "total_pnl": trading_totals["total_pnl"],
            "currency": trading_totals["currency"],
            "as_of": trading_totals["as_of"],
            "unavailable_reasons": trading_totals["unavailable_reasons"],
            "persona_breakdown": trading_totals["persona_breakdown"],
            "activeCapitalPools": active_capital_pools,
            "highestRiskPoolId": highest_risk_pool_id,
            "summary": summary,
            "items": page_items,
        }
        return {
            "data": data,
            "page_info": {"next_page_token": next_page_token, "total": total},
            "meta": {
                "snapshot_at": snapshot_at,
                "surfaces": surfaces,
                "total": total,
            },
        }

    entries = sorted(
        (
            _management_portfolio_book_entry(
                pool,
                bindings=all_bindings,
                deployment_plans=all_plans,
                runtime_bindings=all_runtimes,
                telemetry_by_runtime_id=telemetry_by_runtime_id,
                relation_index=relation_index,
            )
            for pool in all_pools
        ),
        key=lambda entry: str(entry.get("pool_id") or ""),
    )
    entries = _filter_by_common_identifiers(
        entries,
        persona_id=qp.get("personaId") or qp.get("persona_id"),
        persona=qp.get("persona"),
        runtime_id=qp.get("runtimeId") or qp.get("runtime_id"),
        runtime=qp.get("runtime"),
        strategy_id=qp.get("strategyId") or qp.get("strategy_id"),
        strategy=qp.get("strategy"),
        capital_pool_id=qp.get("capitalPoolId") or qp.get("capital_pool_id") or qp.get("pool"),
        pool=qp.get("pool"),
        sleeve_id=qp.get("sleeveId") or qp.get("sleeve_id"),
        sleeve=qp.get("sleeve"),
        artifact_id=qp.get("artifactId") or qp.get("artifact_id"),
        artifact=qp.get("artifact"),
        broker_id=qp.get("brokerId") or qp.get("broker_id"),
        broker=qp.get("broker"),
        stage=qp.get("stage"),
        period=qp.get("period"),
        as_of=qp.get("asOf") or qp.get("as_of"),
    )
    total = len(entries)
    page_items, next_page_token = _pm12_page_slice(entries, page_token, page_size)
    portfolio_telemetry = _management_telemetry_rollup(list(sources["telemetry_by_runtime_id"].values()))

    dataset_source = getattr(read_store, "dataset_source", None) or (lambda ds: "canonical")
    tel_src = dataset_source("telemetry_summaries")
    tel_status = "unavailable" if tel_src in ("missing", "unavailable") or not sources["telemetry_by_runtime_id"] else "ok"

    active_pools = [p for p in sources["capital_pools"] if _management_normalized_status(p) in {"active", "ready"}]
    active_capital_pools = len(active_pools)

    highest_risk_pool_id = None
    max_util = -1.0
    for e in entries:
        u = e.get("risk_budget_utilization")
        if u is not None and u > max_util:
            max_util = u
            highest_risk_pool_id = e.get("capital_pool_id") or e.get("id")

    pools = sources["capital_pools"]
    pool_by_id = {str(p.get("pool_id") or p.get("id") or "").strip(): p for p in pools}
    contributing_entries = entries
    contributing_pools = [
        pool_by_id.get(str(e.get("pool_id") or e.get("id") or "").strip()) or {}
        for e in contributing_entries
    ] if contributing_entries else []

    nav_values = [_management_as_float(p.get("nav")) for p in contributing_pools]
    total_nav = round(sum(nav_values), 6) if (contributing_pools and all(v is not None for v in nav_values)) else None

    cash_values = [_management_as_float(p.get("cash")) for p in contributing_pools]
    total_cash = round(sum(cash_values), 6) if (contributing_pools and all(v is not None for v in cash_values)) else None

    exposure_values = [_management_as_float(e.get("current_exposure")) for e in contributing_entries]
    gross_exposure = round(sum(exposure_values), 6) if (contributing_entries and all(v is not None for v in exposure_values)) else None

    leverage = round(gross_exposure / total_nav, 2) if gross_exposure is not None and total_nav is not None and total_nav > 0 else None

    unrealized_values = []
    pnl_today_values = []
    for p, e in zip(contributing_pools, contributing_entries):
        unrealized = _management_as_float(p.get("unrealized_pnl"))
        if unrealized is None:
            tel = e.get("telemetry") or {}
            unrealized = _management_as_float(tel.get("unrealized_pnl"))
        unrealized_values.append(unrealized)

        daily = _management_as_float(p.get("pnl_today") if p.get("pnl_today") is not None else p.get("daily_pnl"))
        if daily is None:
            tel = e.get("telemetry") or {}
            daily = _management_as_float(tel.get("daily_pnl") if tel.get("daily_pnl") is not None else tel.get("pnl_today"))
        pnl_today_values.append(daily)

    unrealized_pnl = round(sum(unrealized_values), 6) if (contributing_pools and all(v is not None for v in unrealized_values)) else None
    pnl_today = round(sum(pnl_today_values), 6) if (contributing_pools and all(v is not None for v in pnl_today_values)) else None

    summary = {
        "active_capital_pools": active_capital_pools,
        "active_capital_pool_count": active_capital_pools,
        "all_population_active_capital_pools": all_pop_active_pool_count,
        "all_population_active_capital_pool_count": all_pop_active_pool_count,
        "all_population_pool_count": len(all_pools),
        "all_population_runtime_count": all_pop_runtime_count,
        "all_population_active_runtime_count": all_pop_active_runtime_count,
        "all_population_paper_runtime_count": all_pop_paper_runtime_count,
        "all_population_live_runtime_count": all_pop_live_runtime_count,
        "binding_count": len(sources["bindings"]),
        "active_binding_count": len([b for b in sources["bindings"] if _management_normalized_status(b) == "active" or str(b.get("validity") or "").strip().lower() == "active"]),
        "deployment_count": len(sources["deployment_plans"]),
        "runtime_count": len(sources["runtime_bindings"]),
        "active_runtime_count": len([r for r in sources["runtime_bindings"] if _management_normalized_status(r) in {"active", "running", "healthy"}]),
        "paper_runtime_count": len([r for r in sources["runtime_bindings"] if str(r.get("deployment_stage") or r.get("deployment_mode") or "").lower() == "paper"]),
        "live_runtime_count": len([r for r in sources["runtime_bindings"] if str(r.get("deployment_stage") or r.get("deployment_mode") or "").lower() == "live"]),
        "telemetry_runtime_count": portfolio_telemetry["runtime_count"],
        "total_pnl": portfolio_telemetry["total_pnl"],
        "max_drawdown": portfolio_telemetry["max_drawdown"],
        "average_fill_rate": portfolio_telemetry["average_fill_rate"],
        "total_trades": portfolio_telemetry["total_trades"],
        "latest_telemetry_at": portfolio_telemetry["latest_collected_at"],
    }
    surfaces = {
        "portfolio_book": {"status": "degraded" if tel_status == "unavailable" else "ok", "source": "bff_composed", "snapshot_at": snapshot_at},
        "capital_pools": {"status": "ok", "source": dataset_source("capital_pools"), "snapshot_at": snapshot_at},
        "persona_bindings": {"status": "ok", "source": dataset_source("persona_bindings"), "snapshot_at": snapshot_at},
        "deployment_plans": {"status": "ok", "source": dataset_source("deployment_plans"), "snapshot_at": snapshot_at},
        "runtime_bindings": {"status": "ok", "source": dataset_source("runtime_bindings"), "snapshot_at": snapshot_at},
        "telemetry_summaries": {"status": tel_status, "source": tel_src, "snapshot_at": snapshot_at},
    }
    data: Dict[str, Any] = {
        "totalCash": total_cash,
        "grossExposure": gross_exposure,
        "leverage": leverage,
        "unrealizedPnl": unrealized_pnl,
        "pnlToday": pnl_today,
        "activeCapitalPools": active_capital_pools,
        "highestRiskPoolId": highest_risk_pool_id,
        "summary": summary,
        "items": page_items,
    }
    if total_nav is not None:
        data["totalNav"] = total_nav

    return {
        "data": data,
        "page_info": {"next_page_token": next_page_token, "total": total},
        "meta": {
            "snapshot_at": snapshot_at,
            "surfaces": surfaces,
            "total": total,
        },
    }


def _pm12_portfolio_book_pools_response(
    read_store: Any,
    *,
    query_params: Optional[Dict[str, Any]] = None,
    page_token: Optional[str] = None,
    page_size: int = 50,
    utc_now_fn: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    from ..personas.service import _filter_by_common_identifiers
    from ..agora.performance.service import _pm12_page_slice
    qp = query_params or {}
    snapshot_at = utc_now_fn() if utc_now_fn else _default_utc_now()
    sources = _management_portfolio_book_pool_sources(
        read_store,
        status=qp.get("status"),
        risk_policy_ref=qp.get("risk_policy_ref"),
    )
    entries = sources["entries"]
    entries = _filter_by_common_identifiers(
        entries,
        persona_id=qp.get("personaId") or qp.get("persona_id"),
        persona=qp.get("persona"),
        runtime_id=qp.get("runtimeId") or qp.get("runtime_id"),
        runtime=qp.get("runtime"),
        strategy_id=qp.get("strategyId") or qp.get("strategy_id"),
        strategy=qp.get("strategy"),
        capital_pool_id=qp.get("capitalPoolId") or qp.get("capital_pool_id") or qp.get("pool"),
        pool=qp.get("pool"),
        sleeve_id=qp.get("sleeveId") or qp.get("sleeve_id"),
        sleeve=qp.get("sleeve"),
        artifact_id=qp.get("artifactId") or qp.get("artifact_id"),
        artifact=qp.get("artifact"),
        broker_id=qp.get("brokerId") or qp.get("broker_id"),
        broker=qp.get("broker"),
        stage=qp.get("stage"),
        period=qp.get("period"),
        as_of=qp.get("asOf") or qp.get("as_of"),
    )
    total = len(entries)
    page_items, next_page_token = _pm12_page_slice(entries, page_token, page_size)
    portfolio_telemetry = _management_telemetry_rollup(list(sources["telemetry_by_runtime_id"].values()))

    dataset_source = getattr(read_store, "dataset_source", None) or (lambda ds: "canonical")
    tel_src = dataset_source("telemetry_summaries")
    tel_status = "unavailable" if tel_src in ("missing", "unavailable") or not sources["telemetry_by_runtime_id"] else "ok"

    risk_budgets = [item["risk_budget"] for item in entries if item.get("risk_budget") is not None]
    current_exposures = [item["current_exposure"] for item in entries if item.get("current_exposure") is not None]
    rb_total = round(sum(risk_budgets), 6) if risk_budgets else None
    ce_total = round(sum(current_exposures), 6) if current_exposures else None
    util = round(ce_total / rb_total, 6) if ce_total is not None and rb_total not in (None, 0) else None

    summary = {
        "total_pools": total,
        "returned_pools": len(page_items),
        "risk_budget_total": rb_total,
        "current_exposure_total": ce_total,
        "risk_budget_utilization": util,
        "telemetry_runtime_count": portfolio_telemetry["runtime_count"],
        "total_pnl": portfolio_telemetry["total_pnl"],
    }
    return {
        "data": {
            "summary": summary,
            "items": page_items,
        },
        "page_info": {"next_page_token": next_page_token, "total": total, "page_size": page_size},
        "meta": {
            "snapshot_at": snapshot_at,
            "surfaces": {
                "portfolio_book_pools": {"status": "degraded" if tel_status == "unavailable" else "ok", "source": "bff_composed", "snapshot_at": snapshot_at},
                "capital_pools": {"status": "ok", "source": dataset_source("capital_pools"), "snapshot_at": snapshot_at},
            },
            "composition_sources": ["GET /bff/capital-pools"],
            "total": total,
        },
    }


def _pm12_portfolio_book_exposure_response(
    read_store: Any,
    *,
    query_params: Optional[Dict[str, Any]] = None,
    page_token: Optional[str] = None,
    page_size: int = 50,
    utc_now_fn: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    from ..personas.service import _filter_by_common_identifiers
    from ..agora.performance.service import _pm12_page_slice
    qp = query_params or {}
    snapshot_at = utc_now_fn() if utc_now_fn else _default_utc_now()
    sources = _management_portfolio_book_pool_sources(read_store)
    entries = sources["entries"]
    raw_personas, caller_tenant = _management_trading_directory(read_store)
    has_persona_bindings = any(
        isinstance(r, dict) and r.get("persona_id") for r in sources["runtime_bindings"]
    )
    directory_unavailable = (
        has_persona_bindings and not raw_personas and hasattr(read_store, "list_personas")
    )
    trading_totals: Optional[Dict[str, Any]] = None
    rows_by_runtime_id: Dict[str, List[Dict[str, Any]]] = {}
    if raw_personas and has_persona_bindings:
        from ..management_read_models.trading_performance import compute_trading_portfolio_totals
        trading_scope, trading_totals, _ = _management_trading_capital_snapshot(
            raw_personas, sources["runtime_bindings"], sources["telemetry_summaries"],
            sources["telemetry_by_runtime_id"], caller_tenant=caller_tenant, snapshot_at=snapshot_at,
        )
        for row in trading_totals["persona_breakdown"]:
            rows_by_runtime_id.setdefault(str(row.get("runtime_id") or ""), []).append(row)
        pools = sources["capital_pools"]
        if not (qp.get("capitalPoolId") or qp.get("capital_pool_id") or qp.get("pool")):
            trading_pool_ids = _management_trading_pool_ids(
                trading_scope, sources["deployment_plans"], sources["bindings"], pools
            )
            pools = [p for p in pools if str(p.get("pool_id") or p.get("id") or "").strip() in trading_pool_ids]
        admitted = trading_scope["admitted_bindings"]
        relation_index = _management_portfolio_book_index_relations(
            sources["bindings"], sources["deployment_plans"], admitted
        )
        entries = []
        for pool in sorted(pools, key=lambda p: str(p.get("pool_id") or p.get("id") or "")):
            entry = _management_portfolio_book_entry(
                pool,
                bindings=sources["bindings"],
                deployment_plans=sources["deployment_plans"],
                runtime_bindings=admitted,
                telemetry_by_runtime_id=sources["telemetry_by_runtime_id"],
                relation_index=relation_index,
            )
            # Same ledger valuation as the cockpit; an unvalued member leaves no sum.
            rows = [row for rid in entry["runtime_ids"] for row in rows_by_runtime_id.get(rid, [])]
            entry["pnl"] = compute_trading_portfolio_totals(rows)["total_pnl"]
            currencies = {row.get("currency") for row in rows}
            if len(currencies - {None}) > 1:
                entry["currency"] = None
            elif not entry.get("currency") and len(currencies) == 1:
                entry["currency"] = next(iter(currencies))
            entries.append(entry)
    exposure_items = [_management_portfolio_book_exposure_item(entry) for entry in entries]
    identifier_filters = dict(
        persona_id=qp.get("personaId") or qp.get("persona_id"),
        persona=qp.get("persona"),
        runtime_id=qp.get("runtimeId") or qp.get("runtime_id"),
        runtime=qp.get("runtime"),
        strategy_id=qp.get("strategyId") or qp.get("strategy_id"),
        strategy=qp.get("strategy"),
        capital_pool_id=qp.get("capitalPoolId") or qp.get("capital_pool_id") or qp.get("pool"),
        pool=qp.get("pool"),
        sleeve_id=qp.get("sleeveId") or qp.get("sleeve_id"),
        sleeve=qp.get("sleeve"),
        artifact_id=qp.get("artifactId") or qp.get("artifact_id"),
        artifact=qp.get("artifact"),
        broker_id=qp.get("brokerId") or qp.get("broker_id"),
        broker=qp.get("broker"),
        stage=qp.get("stage"),
        period=qp.get("period"),
        as_of=qp.get("asOf") or qp.get("as_of"),
    )
    exposure_items = _filter_by_common_identifiers(exposure_items, **identifier_filters)
    total = len(exposure_items)
    page_items, next_page_token = _pm12_page_slice(exposure_items, page_token, page_size)

    dataset_source = getattr(read_store, "dataset_source", None) or (lambda ds: "canonical")
    tel_src = dataset_source("telemetry_summaries")
    tel_status = "unavailable" if tel_src in ("missing", "unavailable") or not sources["telemetry_by_runtime_id"] else "ok"

    risk_budgets = [item["risk_budget"] for item in exposure_items if item.get("risk_budget") is not None]
    current_exposures = [item["current_exposure"] for item in exposure_items if item.get("current_exposure") is not None]
    available_budgets = [item["available_budget"] for item in exposure_items if item.get("available_budget") is not None]
    pnls = [item["pnl"] for item in exposure_items if item.get("pnl") is not None]
    rb_total = round(sum(risk_budgets), 6) if risk_budgets else None
    ce_total = round(sum(current_exposures), 6) if current_exposures else None
    av_total = round(sum(available_budgets), 6) if available_budgets else None
    util = round(ce_total / rb_total, 6) if ce_total is not None and rb_total not in (None, 0) else None

    matched_runtime_ids = {rid for it in exposure_items for rid in (it.get("source_refs") or {}).get("runtime_ids", [])}
    tel_runtime_count = len([rid for rid in matched_runtime_ids if rid in sources["telemetry_by_runtime_id"]])

    summary = {
        "exposure_count": total,
        "risk_budget_total": rb_total,
        "current_exposure_total": ce_total,
        "available_budget_total": av_total,
        "risk_budget_utilization": util,
        "over_budget_count": sum(1 for it in exposure_items if it.get("risk_state") == "over_budget"),
        "near_limit_count": sum(1 for it in exposure_items if it.get("risk_state") == "near_limit"),
        "unknown_exposure_count": sum(1 for it in exposure_items if it.get("risk_state") == "unknown"),
        "telemetry_runtime_count": tel_runtime_count,
        "total_pnl": round(sum(pnls), 6) if pnls else None,
        "latest_telemetry_at": max([str(it.get("telemetry", {}).get("latest_collected_at") or "") for it in exposure_items if str(it.get("telemetry", {}).get("latest_collected_at") or "")], default=None) or None,
        "currency": None,
        "unavailable_reasons": {},
    }
    if trading_totals is not None:
        totals = trading_totals
        # Unfiltered, this is the cockpit total, including runtimes with no pool.
        if any(identifier_filters.values()):
            totals = compute_trading_portfolio_totals(
                [row for rid in sorted(matched_runtime_ids) for row in rows_by_runtime_id.get(rid, [])]
            )
        summary["total_pnl"] = totals["total_pnl"]
        summary["currency"] = totals["currency"]
        summary["unavailable_reasons"] = {
            key: value for key, value in totals["unavailable_reasons"].items() if key in ("total_pnl", "currency")
        }
    else:
        currencies = {it.get("currency") for it in exposure_items}
        if len(currencies) == 1:
            summary["currency"] = next(iter(currencies))
    if directory_unavailable:
        summary["total_pnl"] = summary["currency"] = None
        summary["unavailable_reasons"] = dict.fromkeys(("total_pnl", "currency"), "persona_directory_unavailable")
    return {
        "data": {
            "id": "pm12-portfolio-book-exposure",
            "items": page_items,
            "summary": summary,
        },
        "page_info": {"next_page_token": next_page_token, "total": total, "page_size": page_size},
        "meta": {
            "snapshot_at": snapshot_at,
            "surfaces": {
                "portfolio_book_exposure": {"status": "degraded" if tel_status == "unavailable" or directory_unavailable else "ok", "source": "bff_composed", "snapshot_at": snapshot_at},
                "capital_pools": {"status": "ok", "source": dataset_source("capital_pools"), "snapshot_at": snapshot_at},
            },
            "policy": "read_only_portfolio_exposure",
            "composition_sources": ["GET /api/v1/telemetry/{runtime_id}/summary"],
            "total": total,
        },
    }


def _management_telemetry_is_explicit_flat(telemetry: Dict[str, Any]) -> bool:
    """True only when the projection positively reports an empty book.

    Requires both an empty ``positions`` list and an integer ``position_count``
    of zero; a missing field (heartbeat-only or unavailable telemetry) is not
    evidence of a flat book.
    """
    positions = telemetry.get("positions")
    count = telemetry.get("position_count")
    return (
        isinstance(positions, list)
        and not positions
        and isinstance(count, int)
        and not isinstance(count, bool)
        and count == 0
    )


_SERVING_RUNTIME_BINDING_STATUSES = frozenset({"active", "running", "healthy", "bound"})
_EXTRA_TERMINAL_RUNTIME_BINDING_STATUSES = frozenset(
    {
        "terminated",
        "stopped",
        "decommissioned",
        "superseded",
        "cancelled",
        "archived",
        "expired",
        "revoked",
    }
)
_TERMINAL_RUNTIME_BINDING_TIMESTAMP_FIELDS = (
    "retired_at",
    "ended_at",
    "terminated_at",
    "deleted_at",
)


def _management_runtime_is_terminal(runtime: Dict[str, Any]) -> bool:
    """Authoritative lifecycle: the telemetry owner intentionally omits these runtimes."""
    if not isinstance(runtime, dict):
        return False
    status = _management_normalized_status(runtime)
    if (
        status in TERMINAL_RUNTIME_BINDING_STATUSES
        or status in _EXTRA_TERMINAL_RUNTIME_BINDING_STATUSES
    ):
        return True
    return any(
        runtime.get(field) not in (None, "")
        for field in _TERMINAL_RUNTIME_BINDING_TIMESTAMP_FIELDS
    )


def _management_runtime_binding_selection_key(
    runtime: Dict[str, Any],
    telemetry: Optional[Dict[str, Any]] = None,
) -> Tuple[int, int, float]:
    telemetry_dict = telemetry if isinstance(telemetry, dict) else {}
    telemetry_summary = (
        telemetry_dict.get("summary")
        if isinstance(telemetry_dict.get("summary"), dict)
        else {}
    )
    runtime_binding_id = _management_record_id(runtime, "runtime_binding_id", "binding_id", "id")
    telemetry_retired_binding_ids = {
        str(val).strip()
        for val in (telemetry_dict.get("_retired_binding_ids") or [])
        if str(val or "").strip()
    }
    retired_single = _management_record_id(telemetry_dict, "retired_binding_id")
    if retired_single:
        telemetry_retired_binding_ids.add(retired_single)

    status = _management_normalized_status(runtime)
    if _management_runtime_is_terminal(runtime):
        lifecycle_rank = 3
    elif runtime_binding_id and runtime_binding_id in telemetry_retired_binding_ids:
        lifecycle_rank = 2
    elif status in _SERVING_RUNTIME_BINDING_STATUSES:
        lifecycle_rank = 0
    else:
        lifecycle_rank = 1

    telemetry_binding_id = (
        _management_record_id(telemetry_dict, "binding_id", "runtime_binding_id")
        or _management_record_id(telemetry_summary, "binding_id", "runtime_binding_id")
    )
    binding_mismatch = (
        0
        if telemetry_binding_id
        and (
            runtime_binding_id == telemetry_binding_id
            or _management_record_id(runtime, "persona_capital_binding_id") == telemetry_binding_id
        )
        else 1
    )

    stamp = _audit_datetime(
        _management_first_non_empty(
            runtime.get("effective_at"),
            runtime.get("updated_at"),
            runtime.get("created_at"),
            runtime.get("retired_at"),
        )
    )
    recency = -stamp.timestamp() if stamp is not None else 0.0
    return (lifecycle_rank, binding_mismatch, recency)


def _management_select_serving_runtime_bindings(
    runtime_bindings: List[Dict[str, Any]],
    telemetry_by_runtime_id: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Select one serving RuntimeBinding per runtime_id using owner lifecycle semantics."""
    telemetry_map = telemetry_by_runtime_id or {}
    selected_by_rid: Dict[str, Dict[str, Any]] = {}
    ordered_keys: List[Tuple[str, Optional[Dict[str, Any]]]] = []
    for runtime in runtime_bindings:
        if not isinstance(runtime, dict):
            continue
        rid = _management_record_id(runtime, "runtime_id", "id", "binding_id")
        if not rid:
            ordered_keys.append(("", runtime))
            continue
        telemetry = telemetry_map.get(rid)
        if rid not in selected_by_rid:
            selected_by_rid[rid] = runtime
            ordered_keys.append((rid, None))
            continue
        current = selected_by_rid[rid]
        if _management_runtime_binding_selection_key(runtime, telemetry) < _management_runtime_binding_selection_key(current, telemetry):
            selected_by_rid[rid] = runtime
    return [
        selected_by_rid[rid] if rid else (fallback or {})
        for rid, fallback in ordered_keys
    ]


def _management_call_store_list(
    read_store: Any,
    method_name: str,
    **kwargs: Any,
) -> List[Dict[str, Any]]:
    fn = getattr(read_store, method_name, None)
    if not callable(fn):
        return []
    if kwargs:
        try:
            return list(fn(**kwargs) or [])
        except TypeError:
            pass
    return list(fn() or [])


def _pm12_portfolio_book_holdings_response(
    read_store: Any,
    *,
    query_params: Optional[Dict[str, Any]] = None,
    page_token: Optional[str] = None,
    page_size: int = 50,
    utc_now_fn: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    from ..agora.performance.service import _pm12_page_slice
    qp = query_params or {}
    snapshot_at = utc_now_fn() if utc_now_fn else _default_utc_now()

    runtime_bindings = _management_call_store_list(
        read_store, "list_runtime_bindings", include_market_persona_defaults=True
    )
    deployment_plans = _management_call_store_list(read_store, "list_deployment_plans")
    bindings = _management_call_store_list(
        read_store, "list_bindings", include_market_persona_defaults=True
    )
    capital_pools = _management_call_store_list(
        read_store, "list_capital_pools", include_market_persona_defaults=True
    )

    plans_by_id = {str(p.get("plan_id") or p.get("id") or "").strip(): p for p in deployment_plans}
    bindings_by_id = {str(b.get("binding_id") or b.get("id") or b.get("persona_capital_binding_id") or "").strip(): b for b in bindings}
    pools_by_id = {str(p.get("pool_id") or p.get("id") or "").strip(): p for p in capital_pools}

    telemetry_by_runtime_id = _management_portfolio_telemetry_snapshot(read_store, runtime_bindings)
    serving_runtime_bindings = _management_select_serving_runtime_bindings(
        runtime_bindings,
        telemetry_by_runtime_id,
    )

    # The default view lists trading personas only, by the cockpit's identity rules.
    # Lifecycle fields are withheld so a trading persona's retired or terminal
    # runtime that still carries a residual position stays visible. Naming a
    # persona or runtime returns it regardless.
    directory_unavailable = False
    excluded_runtime_count = 0
    if not any(qp.get(k) for k in ("persona_id", "personaId", "runtime_id", "runtimeId")):
        raw_personas, caller_tenant = _management_trading_directory(read_store)
        has_persona_bindings = any(r.get("persona_id") for r in serving_runtime_bindings)
        directory_unavailable = (
            has_persona_bindings and not raw_personas and hasattr(read_store, "list_personas")
        )
        if raw_personas and has_persona_bindings:
            from ..management_read_models.trading_performance import admit_trading_scope
            candidates = [
                {**{k: v for k, v in r.items() if k not in ("status", "state", "retired_at")}, "_position": i}
                for i, r in enumerate(serving_runtime_bindings)
            ]
            scope = admit_trading_scope(
                raw_personas, candidates,
                **_management_trading_tenant_scope(raw_personas, serving_runtime_bindings, caller_tenant),
            )
            visible = {row["_position"] for row in scope["admitted_bindings"]}
            excluded_runtime_count = len(serving_runtime_bindings) - len(visible)
            serving_runtime_bindings = [r for i, r in enumerate(serving_runtime_bindings) if i in visible]

    holding_items: List[Dict[str, Any]] = []
    # Runtimes with an explicitly flat book contribute coverage/diagnostics
    # but never a holding row; they are filtered exactly like holdings.
    flat_runtime_items: List[Dict[str, Any]] = []
    for runtime in serving_runtime_bindings:
        rid = str(runtime.get("runtime_id") or runtime.get("id") or runtime.get("binding_id") or "").strip()
        telemetry = telemetry_by_runtime_id.get(rid, {})
        # Terminal runtimes are omitted from current telemetry by contract; that
        # omission is not a current holding or a missing-telemetry incident.
        # Any telemetry still reported for one keeps flowing through unchanged.
        if not telemetry and _management_runtime_is_terminal(runtime):
            continue
        plan = plans_by_id.get(str(runtime.get("plan_id") or runtime.get("deployment_plan_id") or "").strip(), {})
        plan_binding_ids = [str(v).strip() for v in (plan.get("binding_ids") or []) if str(v).strip()]
        preferred_plan_binding_id = next(
            (
                bid
                for bid in plan_binding_ids
                if bid in bindings_by_id
                and not _management_runtime_is_terminal(bindings_by_id[bid])
                and _management_normalized_status(bindings_by_id[bid]) in _SERVING_RUNTIME_BINDING_STATUSES
            ),
            plan_binding_ids[0] if plan_binding_ids else "",
        )
        persona_binding_id = str(runtime.get("persona_capital_binding_id") or preferred_plan_binding_id).strip()
        persona_binding = bindings_by_id.get(persona_binding_id, {})
        pool_id = str(runtime.get("capital_pool_id") or plan.get("capital_pool_id") or plan.get("target_pool_id") or persona_binding.get("capital_pool_id") or "").strip()
        capital_pool = pools_by_id.get(pool_id, {})
        position_records = telemetry.get("positions") if isinstance(telemetry.get("positions"), list) else []
        positions_status, _, _ = _management_portfolio_positions_state(telemetry)
        explicit_flat = (
            positions_status != "unavailable" and _management_telemetry_is_explicit_flat(telemetry)
        )
        positions = position_records or [{}]
        position_source_count = len(position_records)
        for index, position in enumerate(positions):
            entry = _management_portfolio_holding_entry(
                runtime,
                position,
                position_index=index,
                plan=plan,
                persona_binding=persona_binding,
                capital_pool=capital_pool,
                telemetry=telemetry,
                position_source_count=position_source_count,
                explicit_flat=explicit_flat,
                snapshot_at=snapshot_at,
            )
            (flat_runtime_items if explicit_flat else holding_items).append(entry)

    flat_item_ids = {id(it) for it in flat_runtime_items}
    holding_items = holding_items + flat_runtime_items
    capital_pool_id = qp.get("capital_pool_id") or qp.get("pool")
    if capital_pool_id:
        req = {x.strip() for x in str(capital_pool_id).split(",") if x.strip()}
        holding_items = [it for it in holding_items if str(it.get("capital_pool_id") or "") in req]
    persona_id = qp.get("persona_id") or qp.get("personaId")
    if persona_id:
        req = {x.strip() for x in str(persona_id).split(",") if x.strip()}
        holding_items = [it for it in holding_items if str(it.get("persona_id") or "") in req]
    runtime_id = qp.get("runtime_id") or qp.get("runtimeId")
    if runtime_id:
        req = {x.strip() for x in str(runtime_id).split(",") if x.strip()}
        holding_items = [it for it in holding_items if str(it.get("runtime_id") or "") in req]
    deployment_stage = qp.get("deployment_stage") or qp.get("stage")
    if deployment_stage:
        req = {x.strip().lower() for x in str(deployment_stage).split(",") if x.strip()}
        holding_items = [it for it in holding_items if str(it.get("deployment_stage") or "").lower() in req]
    broker_id = qp.get("broker_id") or qp.get("brokerId")
    if broker_id:
        req = {x.strip() for x in str(broker_id).split(",") if x.strip()}
        holding_items = [it for it in holding_items if str(it.get("broker_id") or "") in req]
    status = qp.get("status")
    if status:
        req = {x.strip().lower() for x in str(status).split(",") if x.strip()}
        holding_items = [it for it in holding_items if str(it.get("status") or "").lower() in req]
    source_status = qp.get("source_status")
    if source_status:
        req = {x.strip().lower() for x in str(source_status).split(",") if x.strip()}
        holding_items = [it for it in holding_items if str(it.get("source_status") or "").lower() in req]
    stale_telemetry = qp.get("stale_telemetry")
    if stale_telemetry is not None:
        val = str(stale_telemetry).strip().lower() in ("true", "1")
        holding_items = [it for it in holding_items if bool(it.get("telemetry_stale")) is val]
    risk_state = qp.get("risk_state")
    if risk_state:
        req = {x.strip().lower() for x in str(risk_state).split(",") if x.strip()}
        holding_items = [it for it in holding_items if str(it.get("risk_state") or "").lower() in req]
    q = qp.get("q")
    if q:
        needle = str(q).strip().lower()
        holding_items = [it for it in holding_items if needle in " ".join(str(it.get(k) or "").lower() for k in ("holding_id", "symbol", "runtime_id", "capital_pool_id", "persona_id", "strategy_id"))]

    flat_runtime_items = [it for it in holding_items if id(it) in flat_item_ids]
    holding_items = sorted(
        (it for it in holding_items if id(it) not in flat_item_ids),
        key=lambda item: (
            str(item.get("capital_pool_id") or ""),
            str(item.get("runtime_id") or ""),
            str(item.get("symbol") or ""),
            str(item.get("holding_id") or ""),
        ),
    )
    total = sum(bool(item.get("symbol") or item.get("instrument_id")) for item in holding_items)
    page_items, next_page_token = _pm12_page_slice(holding_items, page_token, page_size)
    coverage_items = holding_items + flat_runtime_items
    incidents = [
        incident for incident in (_management_portfolio_incident(item) for item in coverage_items)
        if incident is not None
    ]
    source_coverage = {
        "source_row_count": sum(int(item.get("source_row_count") or 0) for item in coverage_items),
        "runtime_count": len({str(item.get("runtime_id") or "") for item in coverage_items if str(item.get("runtime_id") or "")}),
        "telemetry_runtime_count": len({str(item.get("runtime_id") or "") for item in coverage_items if item.get("telemetry_available")}),
        "stale_row_count": len([item for item in coverage_items if item.get("telemetry_stale")]),
        "missing_binding_count": len([item for item in coverage_items if any(issue.get("code") == "MISSING_PERSONA_BINDING" for issue in (item.get("source_issues") or []))]),
        "degraded_source_count": len([item for item in coverage_items if str(item.get("source_status") or "").lower() in {"degraded", "stale", "unavailable"}]),
    }
    summary = {
        "holding_count": total,
        "positions_unavailable_runtime_count": len({
            str(item.get("runtime_id")) for item in holding_items
            if item.get("runtime_id") and not (item.get("symbol") or item.get("instrument_id"))
        }),
        "incident_count": len(incidents),
        "source_coverage": source_coverage,
        "source_row_count": source_coverage["source_row_count"],
        "stale_row_count": source_coverage["stale_row_count"],
        "runtime_count": source_coverage["runtime_count"],
        "telemetry_runtime_count": source_coverage["telemetry_runtime_count"],
        "degraded_source_count": source_coverage["degraded_source_count"],
        "missing_binding_count": source_coverage["missing_binding_count"],
        "excluded_non_trading_runtime_count": excluded_runtime_count,
    }
    dataset_source = getattr(read_store, "dataset_source", None) or (lambda ds: "canonical")
    tel_src = dataset_source("telemetry_summaries")
    tel_status = "unavailable" if tel_src in ("missing", "unavailable") or not telemetry_by_runtime_id else "ok"
    holdings_status = (
        "unavailable" if tel_status == "unavailable"
        else "degraded" if source_coverage["degraded_source_count"] or directory_unavailable else "ok"
    )

    surfaces = {
        "portfolio_book_holdings": {"status": holdings_status, "source": "bff_composed", "snapshot_at": snapshot_at},
        "runtime_bindings": {"status": "ok", "source": dataset_source("runtime_bindings"), "snapshot_at": snapshot_at},
        "telemetry_summaries": {"status": tel_status, "source": tel_src, "snapshot_at": snapshot_at},
    }
    filters_dict = {k: v for k, v in qp.items() if v is not None}
    return {
        "data": {
            "summary": summary,
            "items": page_items,
        },
        "page_info": {"next_page_token": next_page_token, "total": total},
        "meta": {
            "snapshot_at": snapshot_at,
            "surfaces": surfaces,
            "total": total,
            "incidents": incidents,
            "filters": filters_dict,
            "composition_sources": ["GET /api/v1/telemetry/{runtime_id}/summary"],
        },
    }
