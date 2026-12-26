"""Memory and evaluation governance for Trade Lesson Candidates.

Implements the proposed/pending/endorsed/merged/quarantined/expired lifecycle,
evaluation gates (sample size, cross-regime), and fail-closed promotion checks
before merging into Persona Memory.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

try:
    import fcntl
except ImportError:
    fcntl = None

import jsonschema

from services.memory.persona_memory_store import (
    PersonaMemoryEntry,
    PersonaMemoryStore,
    PersonaMemoryType,
    PersonaRelevanceScope,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def validate_lesson_candidate_json(data: Dict[str, Any]) -> List[str]:
    """Validate raw dict against the canonical TradeLessonCandidate JSON schema."""
    schema_path = Path(__file__).parent / "trade_lesson_candidate.schema.json"
    if not schema_path.exists():
        return [f"Schema file not found: {schema_path}"]

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validator = jsonschema.Draft7Validator(schema)
    errors = []
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.path)):
        errors.append(f"{list(err.path)}: {err.message}")
    return errors


def is_expired(candidate: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """True when the candidate expiry is missing, unparsable, or not in the future (fail closed)."""
    raw = str(candidate.get("expiry") or "")
    try:
        expiry = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return True
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return expiry <= (now or datetime.now(timezone.utc))


def candidates_from_reflection(reflection: Dict[str, Any], tenant_id: str) -> List[Dict[str, Any]]:
    """Map every lesson candidate of a stored reflection to a memory-review registration payload."""
    version = reflection.get("reflection_version", 1)
    version_text = str(version) if str(version).startswith("v") else f"v{version}"
    now = utc_now()
    return [
        {
            "lesson_candidate_id": lesson["lesson_candidate_id"],
            "reflection_id": reflection["reflection_id"],
            "trade_episode_ids": list(lesson.get("supporting_episode_ids") or []),
            "persona_id": reflection["persona_id"],
            "tenant_id": tenant_id,
            "scope": lesson["scope"],
            "proposed_change": lesson["proposed_change"],
            "confidence": lesson["confidence"],
            "review_state": "proposed",
            "created_at": now,
            "updated_at": now,
            "expiry": lesson["expiry"],
            "reflection_version": version_text,
            "target_env": "paper",
        }
        for lesson in reflection.get("lesson_candidates") or ()
        if isinstance(lesson, dict)
    ]


def mint_memory_service_authorization(
    tenant_id: str, *, roles: Any, service: str, subject: Optional[str] = None
) -> str:
    """Short-lived (120s) tenant-bound JWT for the persona service path to the memory owner; never widens tenant."""
    import time

    from services.runtime_auth_inbound import encode_jwt_hs256

    secret = (os.getenv("PERSONA_JWT_SECRET") or os.getenv("PANTHEON_BFF_JWT_SECRET") or "").strip()
    if not secret:
        raise RuntimeError("memory lesson access requires PERSONA_JWT_SECRET for the service path")
    if not str(tenant_id or "").strip():
        raise RuntimeError("memory lesson access requires exactly one tenant")
    now = int(time.time())
    claims: Dict[str, Any] = {
        "sub": subject or os.getenv("PANTHEON_PERSONA_SERVICE_ACTOR_ID") or "persona-service",
        "service": service,
        "tenant_id": tenant_id,
        "allowed_tenants": [tenant_id],
        "roles": list(roles),
        "iat": now,
        "exp": now + 120,
    }
    issuer = (os.getenv("PERSONA_JWT_ISSUER") or os.getenv("PANTHEON_BFF_JWT_ISSUER") or "").strip()
    audience = (os.getenv("PERSONA_JWT_AUDIENCE") or os.getenv("PANTHEON_BFF_JWT_AUDIENCE") or "").strip()
    if issuer:
        claims["iss"] = issuer
    if audience:
        claims["aud"] = audience
    return "Bearer " + encode_jwt_hs256(claims, secret=secret)


class MemoryLessonRegistrar:
    """Registers lesson candidates in the memory service lesson review, once per candidate id."""

    def __init__(self, base_url: Optional[str] = None, urlopen_fn: Any = None) -> None:
        self.base_url = (base_url if base_url is not None else os.getenv("PANTHEON_MEMORY_API_URL", "")).rstrip("/")
        self._urlopen = urlopen_fn

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    @staticmethod
    def _is_jwt(authorization: Optional[str]) -> bool:
        token = str(authorization or "")
        token = token[7:].strip() if token.lower().startswith("bearer ") else ""
        return token.count(".") == 2

    @staticmethod
    def _mint_service_authorization(tenant_id: str) -> str:
        """Short-lived tenant-bound memory-writer JWT for the admitted persona service path (never widens tenant)."""
        return mint_memory_service_authorization(tenant_id, roles=("memory-writer",), service="persona-lesson-registrar")

    def register(self, candidates: List[Dict[str, Any]], authorization: Optional[str]) -> Dict[str, Any]:
        """Returns {"registered": [...], "already_registered": [...]}; raises RuntimeError on failure."""
        import urllib.error
        import urllib.request

        if candidates and not self._is_jwt(authorization):
            tenants = {str(c.get("tenant_id") or "") for c in candidates}
            if len(tenants) != 1 or "" in tenants:
                raise RuntimeError("memory lesson registration requires exactly one tenant")
            authorization = self._mint_service_authorization(tenants.pop())

        opener = self._urlopen or urllib.request.urlopen
        result: Dict[str, Any] = {"registered": [], "already_registered": []}
        for candidate in candidates:
            request = urllib.request.Request(
                f"{self.base_url}/api/memory/trade-lessons",
                data=json.dumps(candidate).encode("utf-8"),
                headers={"Content-Type": "application/json", **({"Authorization": authorization} if authorization else {})},
                method="POST",
            )
            try:
                with opener(request, timeout=10):
                    result["registered"].append(candidate["lesson_candidate_id"])
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace") if hasattr(exc, "read") else ""
                if exc.code == 422 and "already exists" in body:
                    result["already_registered"].append(candidate["lesson_candidate_id"])
                    continue
                raise RuntimeError(f"memory lesson registration failed: HTTP {exc.code}") from exc
            except OSError as exc:
                raise RuntimeError(f"memory lesson registration unavailable: {exc}") from exc
        return result


_SENSITIVE_KEYWORDS = (
    "policy", "risk", "capital", "live", "allocation", "allocat", "leverage", "limit", "position size",
    "position-size", "sizing", "equity", "margin", "exposure", "drawdown", "stop loss", "stop-loss",
    "notional", "portfolio", "budget", "guardrail", "kill switch", "production", "real money",
)
# Fail-closed allowlist: only these plain scope labels may use the paper-only shortcut.
PAPER_ONLY_SCOPES = frozenset({"strategy", "regime", "pattern", "execution"})


def canonical_scope(candidate: Dict[str, Any]) -> str:
    """Single scope normalization shared by eligibility and evaluation gates."""
    return str(candidate.get("scope", "")).strip().lower()


def is_paper_only_eligible(candidate: Dict[str, Any]) -> bool:
    """True only for an explicitly allowlisted, exact scope label with no sensitive wording anywhere."""
    scope = canonical_scope(candidate)
    if scope not in PAPER_ONLY_SCOPES:
        return False
    change = str(candidate.get("proposed_change", "")).lower()
    return not any(keyword in change for keyword in _SENSITIVE_KEYWORDS)


def is_sensitive_change(candidate: Dict[str, Any]) -> bool:
    """Fail closed: anything not explicitly paper-only eligible is treated as sensitive."""
    return not is_paper_only_eligible(candidate)


PATTERN_SCOPES = frozenset({"strategy", "regime", "pattern"})
MIN_PATTERN_EPISODES = 3
TRADE_LESSON_APPROVAL_TARGET_TYPE = "trade_lesson_candidate"
DEPLOYMENT_PLAN_APPROVAL_TARGET_TYPE = "registry_entry"
TRADE_LESSON_ENDORSEMENT_PURPOSE = "trade_lesson_endorsement"
HUMAN_APPROVAL_ROLES = frozenset({"governance_reviewer", "risk_owner", "governance_committee"})
HUMAN_APPROVAL_RISK_LEVELS = frozenset({"medium", "high", "critical"})
FORBIDDEN_APPROVAL_PLACEHOLDERS = frozenset({"gov-approval-default"})
APPROVED_DEPLOYMENT_PLAN_STATUSES = frozenset({"approved", "executing", "executed"})
DEPLOYMENT_PLAN_ALLOWED_CURRENT_STAGES = {
    "canary": frozenset({"paper", "canary"}),
    "live": frozenset({"canary", "live"}),
}
DEPLOYMENT_PLAN_DEFAULT_CAPITAL_SCALE_PCT = {
    "canary": 5.0,
    "live": 100.0,
}


def supporting_episode_minimum(candidate: Dict[str, Any]) -> int:
    """Supporting episodes a candidate must cite before it may be sent to endorsement (same rule as the gates)."""
    return MIN_PATTERN_EPISODES if canonical_scope(candidate) in PATTERN_SCOPES else 1


def requires_governance_approval(candidate: Mapping[str, Any], target_env: Optional[str] = None) -> bool:
    """True when endorsing this candidate requires a real human Governance ApprovalDecision."""
    env = str(target_env or candidate.get("target_env") or "paper").strip().lower()
    return is_sensitive_change(dict(candidate)) or env in {"canary", "live"}


def _parse_aware_timestamp(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _subject_matches_candidate(candidate: Mapping[str, Any], decision: Mapping[str, Any]) -> bool:
    metadata = decision.get("metadata")
    subject = metadata.get("subject") if isinstance(metadata, Mapping) else None
    if not isinstance(subject, Mapping) or not subject:
        return True
    if subject.get("purpose") is not None and str(subject.get("purpose")).strip() != TRADE_LESSON_ENDORSEMENT_PURPOSE:
        return False
    if subject.get("lesson_candidate_id") is not None and str(subject.get("lesson_candidate_id")).strip() != str(candidate.get("lesson_candidate_id") or ""):
        return False
    if subject.get("reflection_version") is not None and str(subject.get("reflection_version")).strip() != str(candidate.get("reflection_version") or ""):
        return False
    if subject.get("persona_id") is not None and str(subject.get("persona_id")).strip() != str(candidate.get("persona_id") or ""):
        return False
    return True


def matches_candidate_governance_decision(candidate: Mapping[str, Any], decision: Mapping[str, Any]) -> bool:
    """True only when *decision* binds this exact tenant, persona, target kind, candidate ID, version and subject."""
    if not isinstance(decision, Mapping):
        return False
    cand_tenant = str(candidate.get("tenant_id") or "").strip()
    if cand_tenant and str(decision.get("tenant_id") or "").strip() != cand_tenant:
        return False
    if str(decision.get("target_type") or "").strip() != TRADE_LESSON_APPROVAL_TARGET_TYPE:
        return False
    if str(decision.get("persona_id") or "").strip() != str(candidate.get("persona_id") or "").strip():
        return False
    if str(decision.get("target_id") or "").strip() != str(candidate.get("lesson_candidate_id") or "").strip():
        return False
    if str(decision.get("target_version") or "").strip() != str(candidate.get("reflection_version") or "").strip():
        return False
    return _subject_matches_candidate(candidate, decision)


def classify_governance_decision(
    candidate: Mapping[str, Any],
    decision: Mapping[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Classify one exact-target Governance decision into a canonical status summary."""
    from services.governance.approval_authority import ApprovalEvidence, ApprovalInvalid

    now_utc = now or datetime.now(timezone.utc)
    state = str(decision.get("decision_state") or "").strip().lower()
    outcome = str(decision.get("decision") or "").strip().lower() or None
    actor_role = str(decision.get("actor_role") or "").strip().lower() or None
    actor_id = str(decision.get("actor_id") or "").strip() or None
    risk_level = str(decision.get("risk_level") or "").strip().lower() or None
    expires_raw = decision.get("expires_at")
    expiry_dt = _parse_aware_timestamp(expires_raw)

    status = "invalid"
    reason: Optional[str] = None
    if state == "revoked" or decision.get("revoked_at"):
        status, reason = "revoked", "governance_decision_revoked"
    elif state == "superseded" or decision.get("superseded_by"):
        status, reason = "superseded", "governance_decision_superseded"
    elif state in {"proposed", "under_review"}:
        if expires_raw is not None and (expiry_dt is None or expiry_dt <= now_utc):
            status, reason = "expired", "governance_decision_expired"
        else:
            status, reason = "pending", None
    elif state == "decided":
        if outcome == "rejected":
            status, reason = "rejected", "governance_decision_rejected"
        elif outcome == "approved_with_conditions" or decision.get("conditions"):
            status, reason = "conditional", "governance_decision_conditional"
        elif outcome != "approved":
            status, reason = "rejected", "governance_decision_not_approved"
        elif expiry_dt is None or expiry_dt <= now_utc:
            status, reason = "expired", "governance_decision_expired"
        elif not actor_id or actor_role not in HUMAN_APPROVAL_ROLES or risk_level not in HUMAN_APPROVAL_RISK_LEVELS:
            status, reason = "unauthorized_actor", "governance_human_approval_required"
        else:
            expected: Dict[str, Any] = {
                "target_type": TRADE_LESSON_APPROVAL_TARGET_TYPE,
                "target_id": str(candidate.get("lesson_candidate_id") or ""),
                "target_version": str(candidate.get("reflection_version") or ""),
            }
            if candidate.get("tenant_id"):
                expected["tenant_id"] = str(candidate["tenant_id"])
            try:
                ApprovalEvidence.model_validate(dict(decision)).require_valid(expected=expected, now=now_utc)
                status, reason = "approved", None
            except (ValueError, ApprovalInvalid) as exc:
                status, reason = "invalid", str(exc)
    else:
        status, reason = "invalid", f"unsupported_decision_state:{state or 'missing'}"

    return {
        "required": True,
        "status": status,
        "source": "governance_approvals",
        "decision_id": decision.get("decision_id"),
        "decision_state": decision.get("decision_state"),
        "decision": decision.get("decision"),
        "target_type": decision.get("target_type"),
        "target_id": decision.get("target_id"),
        "target_version": decision.get("target_version"),
        "risk_level": decision.get("risk_level"),
        "actor_id": decision.get("actor_id"),
        "actor_role": decision.get("actor_role"),
        "created_at": decision.get("created_at"),
        "decided_at": decision.get("decided_at"),
        "expires_at": decision.get("expires_at"),
        "version": decision.get("version"),
        "endorsement_ready": status == "approved",
        "reason": reason,
    }


def select_candidate_governance_decision(
    candidate: Mapping[str, Any],
    decisions: List[Mapping[str, Any]],
    *,
    now: Optional[datetime] = None,
) -> tuple[Dict[str, Any], Optional[Dict[str, Any]], int]:
    """Return ``(summary, matched_raw_decision, matching_count)`` for one candidate version.

    Priority among exact matches: valid approved > active pending > most-recent historical decision.
    """
    matching = [dict(d) for d in (decisions or []) if matches_candidate_governance_decision(candidate, d)]
    matching.sort(key=lambda d: (str(d.get("created_at") or ""), int(d.get("version") or 0)), reverse=True)
    if not matching:
        return (
            {
                "required": True,
                "status": "not_requested",
                "source": "governance_approvals",
                "decision_id": None,
                "decision_state": None,
                "decision": None,
                "target_type": TRADE_LESSON_APPROVAL_TARGET_TYPE,
                "target_id": candidate.get("lesson_candidate_id"),
                "target_version": candidate.get("reflection_version"),
                "risk_level": None,
                "actor_id": None,
                "actor_role": None,
                "created_at": None,
                "decided_at": None,
                "expires_at": None,
                "version": None,
                "endorsement_ready": False,
                "reason": "no_governance_decision",
            },
            None,
            0,
        )
    classified = [(classify_governance_decision(candidate, d, now=now), d) for d in matching]
    for desired in ("approved", "pending"):
        for summary, raw in classified:
            if summary["status"] == desired:
                return summary, raw, len(matching)
    summary, raw = classified[0]
    return summary, raw, len(matching)


def governance_approval_errors(
    candidate: Mapping[str, Any],
    approval: Optional[Mapping[str, Any]],
    *,
    expected_decision_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> List[str]:
    """Language-independent owner-field verification of a Governance ApprovalDecision for a candidate."""
    if not isinstance(approval, Mapping):
        return [
            "Sensitive or promoted lesson endorsement requires a verified Governance approval decision "
            "matching this candidate and reflection version."
        ]
    errors: List[str] = []
    decision_id = str(approval.get("decision_id") or "").strip()
    if not decision_id or decision_id.lower() in FORBIDDEN_APPROVAL_PLACEHOLDERS:
        errors.append("Governance approval decision_id is missing or uses a disallowed placeholder.")
    elif expected_decision_id and decision_id != expected_decision_id:
        errors.append(f"Governance approval decision_id mismatch: expected {expected_decision_id}, got {decision_id}.")
    cand_tenant = str(candidate.get("tenant_id") or "").strip()
    if cand_tenant and str(approval.get("tenant_id") or "").strip() != cand_tenant:
        errors.append("Governance approval tenant_id does not match candidate tenant_id.")
    if str(approval.get("target_type") or "").strip() != TRADE_LESSON_APPROVAL_TARGET_TYPE:
        errors.append(
            f"Governance approval target_type must be '{TRADE_LESSON_APPROVAL_TARGET_TYPE}', "
            f"got '{approval.get('target_type')}'."
        )
    if str(approval.get("persona_id") or "").strip() != str(candidate.get("persona_id") or "").strip():
        errors.append("Governance approval persona_id does not match candidate persona_id.")
    if str(approval.get("target_id") or "").strip() != str(candidate.get("lesson_candidate_id") or "").strip():
        errors.append("Governance approval target_id does not match candidate lesson_candidate_id.")
    if str(approval.get("target_version") or "").strip() != str(candidate.get("reflection_version") or "").strip():
        errors.append("Governance approval target_version does not match candidate reflection_version.")
    if not _subject_matches_candidate(candidate, approval):
        errors.append("Governance approval subject metadata does not match candidate endorsement identity.")
    if errors:
        return errors
    summary = classify_governance_decision(candidate, approval, now=now)
    if summary["status"] != "approved":
        errors.append(
            f"Governance approval {decision_id} is not valid human approval authority "
            f"(status={summary['status']}, reason={summary['reason']})."
        )
    return errors


def _is_typed_deployment_plan_evidence(ref: Mapping[str, Any]) -> bool:
    """True only for genuinely typed deployment-plan owner evidence, never unrelated evaluation refs."""
    ref_type = str(ref.get("ref_type") or "").strip().lower()
    if ref_type == "deployment_plan":
        return True
    if ref_type == "service_handoff":
        storage_ref = ref.get("storage_ref")
        if isinstance(storage_ref, Mapping):
            kind = str(storage_ref.get("kind") or "").strip().lower()
            owner = str(storage_ref.get("owner") or "").strip().lower()
            return kind == "deployment_plan" and owner == "deployment"
    return False


def extract_deployment_plan_ref(
    governance_approval: Optional[Mapping[str, Any]],
    deployment_plan_ref: Optional[str] = None,
) -> tuple[Optional[str], List[str]]:
    """Extract a deployment plan ID from explicit request field or typed Governance owner evidence.

    Never accepts untyped or unrelated ``evidence_refs`` (such as evaluation results).
    Extracting a reference ID is never sufficient by itself; the resolved owner
    DeploymentPlan must still pass ``deployment_plan_errors``.
    """
    explicit = (
        deployment_plan_ref.strip()
        if isinstance(deployment_plan_ref, str) and deployment_plan_ref.strip()
        else None
    )
    gov_refs: List[str] = []
    if isinstance(governance_approval, Mapping):
        metadata = governance_approval.get("metadata")
        if isinstance(metadata, Mapping):
            meta_ref = metadata.get("deployment_plan_ref")
            if isinstance(meta_ref, str) and meta_ref.strip():
                gov_refs.append(meta_ref.strip())
            subject = metadata.get("subject")
            if isinstance(subject, Mapping):
                subj_ref = subject.get("deployment_plan_ref")
                if isinstance(subj_ref, str) and subj_ref.strip():
                    gov_refs.append(subj_ref.strip())
        refs = governance_approval.get("evidence_refs")
        if isinstance(refs, list):
            for ref in refs:
                if (
                    isinstance(ref, Mapping)
                    and _is_typed_deployment_plan_evidence(ref)
                    and isinstance(ref.get("ref_id"), str)
                    and ref["ref_id"].strip()
                ):
                    gov_refs.append(ref["ref_id"].strip())
    unique_gov_refs = list(dict.fromkeys(gov_refs))
    if len(unique_gov_refs) > 1:
        return None, [
            f"Governance approval cites conflicting deployment plan references: {unique_gov_refs}."
        ]
    gov_ref = unique_gov_refs[0] if unique_gov_refs else None
    if explicit and gov_ref and explicit != gov_ref:
        return None, [
            f"Requested deployment_plan_ref '{explicit}' does not match Governance-bound "
            f"deployment plan '{gov_ref}'."
        ]
    return explicit or gov_ref, []


def _distinct_declared_values(sources: List[Mapping[str, Any]], keys: tuple[str, ...]) -> List[str]:
    values: List[str] = []
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        for key in keys:
            raw = source.get(key)
            if isinstance(raw, str) and raw.strip():
                val = raw.strip()
                if val not in values:
                    values.append(val)
    return values


def _plan_capital_scale_pct(deployment_plan: Mapping[str, Any], target_env: str) -> float:
    scale = deployment_plan.get("scale")
    if isinstance(scale, Mapping):
        raw = scale.get("capital_scale_pct")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
    return DEPLOYMENT_PLAN_DEFAULT_CAPITAL_SCALE_PCT[target_env]


def deployment_plan_approval_errors(
    candidate: Mapping[str, Any],
    deployment_plan: Mapping[str, Any],
    deployment_approval: Optional[Mapping[str, Any]],
    *,
    target_env: Optional[str] = None,
    governance_approval: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> List[str]:
    """Verify the DeploymentPlan's distinct registry_entry Governance ApprovalDecision."""
    from services.governance.approval_authority import ApprovalEvidence, ApprovalInvalid
    from services.governance.paper_approval_scope import ApprovalUsageContext, current_environment

    env = str(target_env or deployment_plan.get("target_stage") or candidate.get("target_env") or "paper").strip().lower()
    if env not in {"canary", "live"}:
        return []
    if not isinstance(deployment_approval, Mapping) or not deployment_approval:
        return [
            f"DeploymentPlan for {env} promotion requires a verified {DEPLOYMENT_PLAN_APPROVAL_TARGET_TYPE} "
            "Governance approval decision matching DeploymentPlan.approval_decision_id."
        ]

    errors: List[str] = []
    plan_approval_id = str(deployment_plan.get("approval_decision_id") or "").strip()
    approval_id = str(deployment_approval.get("decision_id") or "").strip()
    if not approval_id or approval_id.lower() in FORBIDDEN_APPROVAL_PLACEHOLDERS:
        errors.append("DeploymentPlan Governance approval decision_id is missing or uses a disallowed placeholder.")
    elif plan_approval_id and approval_id != plan_approval_id:
        errors.append(
            f"DeploymentPlan Governance approval decision_id mismatch: plan cites '{plan_approval_id}', "
            f"got '{approval_id}'."
        )
    if isinstance(governance_approval, Mapping):
        lesson_gov_id = str(governance_approval.get("decision_id") or "").strip()
        if lesson_gov_id and approval_id == lesson_gov_id:
            errors.append(
                f"DeploymentPlan Governance approval '{approval_id}' must be distinct from the "
                f"trade_lesson_candidate approval '{lesson_gov_id}'."
            )

    target_type = str(deployment_approval.get("target_type") or "").strip()
    if target_type != DEPLOYMENT_PLAN_APPROVAL_TARGET_TYPE:
        errors.append(
            f"DeploymentPlan Governance approval target_type must be '{DEPLOYMENT_PLAN_APPROVAL_TARGET_TYPE}', "
            f"got '{target_type or '<missing>'}'."
        )

    metadata = deployment_plan.get("metadata") if isinstance(deployment_plan.get("metadata"), Mapping) else {}
    plan_tenant = str(metadata.get("tenant_id") or deployment_plan.get("tenant_id") or "").strip()
    cand_tenant = str(candidate.get("tenant_id") or "").strip()
    expected_tenant = cand_tenant or plan_tenant
    approval_tenant = str(deployment_approval.get("tenant_id") or "").strip()
    if not approval_tenant or (expected_tenant and approval_tenant != expected_tenant):
        errors.append("DeploymentPlan Governance approval tenant_id does not match candidate/plan tenant_id.")

    artifact_id = str(deployment_plan.get("artifact_id") or "").strip()
    artifact_ver = str(deployment_plan.get("artifact_version") or "").strip()
    if not artifact_id or str(deployment_approval.get("target_id") or "").strip() != artifact_id:
        errors.append(
            f"DeploymentPlan Governance approval target_id '{deployment_approval.get('target_id') or '<missing>'}' "
            f"does not match DeploymentPlan artifact_id '{artifact_id or '<missing>'}'."
        )
    if not artifact_ver or str(deployment_approval.get("target_version") or "").strip() != artifact_ver:
        errors.append(
            f"DeploymentPlan Governance approval target_version '{deployment_approval.get('target_version') or '<missing>'}' "
            f"does not match DeploymentPlan artifact_version '{artifact_ver or '<missing>'}'."
        )

    plan_pool = str(deployment_plan.get("capital_pool_id") or "").strip()
    approval_pool = str(deployment_approval.get("capital_pool_id") or "").strip()
    if approval_pool and plan_pool and approval_pool != plan_pool:
        errors.append(
            f"DeploymentPlan Governance approval capital_pool_id '{approval_pool}' does not match "
            f"DeploymentPlan capital_pool_id '{plan_pool}'."
        )

    plan_persona = str(deployment_plan.get("sponsor_persona_id") or metadata.get("persona_id") or "").strip()
    approval_persona = str(deployment_approval.get("persona_id") or "").strip()
    if approval_persona and plan_persona and approval_persona != plan_persona:
        errors.append(
            f"DeploymentPlan Governance approval persona_id '{approval_persona}' does not match "
            f"DeploymentPlan persona_id '{plan_persona}'."
        )

    actor_id = str(deployment_approval.get("actor_id") or "").strip()
    actor_role = str(deployment_approval.get("actor_role") or "").strip().lower()
    if not actor_id or actor_role not in HUMAN_APPROVAL_ROLES:
        errors.append(
            f"DeploymentPlan Governance approval {approval_id or '<missing>'} requires genuine human "
            f"governance authority for {env} promotion."
        )

    if errors:
        return errors

    now_utc = now or datetime.now(timezone.utc)
    expected: Dict[str, Any] = {
        "target_type": DEPLOYMENT_PLAN_APPROVAL_TARGET_TYPE,
        "target_id": artifact_id,
        "target_version": artifact_ver,
    }
    if expected_tenant:
        expected["tenant_id"] = expected_tenant
    usage_context = ApprovalUsageContext(
        environment=current_environment(),
        target_stage=env,
        capital_scale_pct=_plan_capital_scale_pct(deployment_plan, env),
    )
    try:
        ApprovalEvidence.model_validate(dict(deployment_approval)).require_valid(
            expected=expected,
            now=now_utc,
            usage_context=usage_context,
        )
    except (ValueError, ApprovalInvalid) as exc:
        errors.append(f"DeploymentPlan Governance approval {approval_id} is not valid authority: {exc}")
    return errors


def deployment_plan_errors(
    candidate: Mapping[str, Any],
    deployment_plan: Optional[Mapping[str, Any]],
    *,
    target_env: Optional[str] = None,
    governance_approval: Optional[Mapping[str, Any]] = None,
    deployment_approval: Optional[Mapping[str, Any]] = None,
    expected_plan_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> List[str]:
    """Verify an owner-resolved DeploymentPlan and its distinct registry_entry approval."""
    env = str(target_env or candidate.get("target_env") or "paper").strip().lower()
    if env not in {"canary", "live"}:
        return []
    if not isinstance(deployment_plan, Mapping) or not deployment_plan:
        return [
            f"Promotion to {env} requires a verified DeploymentPlan from the Deployment owner "
            "matching this candidate, tenant, persona, reflection version, and target environment."
        ]
    errors: List[str] = []
    plan_id = str(deployment_plan.get("plan_id") or "").strip()
    if not plan_id:
        errors.append("DeploymentPlan is missing plan_id.")
    elif expected_plan_id and plan_id != expected_plan_id:
        errors.append(f"DeploymentPlan plan_id mismatch: expected '{expected_plan_id}', got '{plan_id}'.")

    metadata = deployment_plan.get("metadata") if isinstance(deployment_plan.get("metadata"), Mapping) else {}

    top_tenant = str(deployment_plan.get("tenant_id") or "").strip()
    meta_tenant = str(metadata.get("tenant_id") or "").strip()
    if top_tenant and meta_tenant and top_tenant != meta_tenant:
        errors.append("DeploymentPlan has conflicting tenant_id values.")
    plan_tenant = meta_tenant or top_tenant
    cand_tenant = str(candidate.get("tenant_id") or "").strip()
    if not plan_tenant:
        errors.append("DeploymentPlan is missing authoritative tenant_id.")
    elif cand_tenant and plan_tenant != cand_tenant:
        errors.append("DeploymentPlan tenant_id does not match candidate tenant_id.")

    sponsor_persona = str(deployment_plan.get("sponsor_persona_id") or "").strip()
    meta_persona = str(metadata.get("persona_id") or "").strip()
    if sponsor_persona and meta_persona and sponsor_persona != meta_persona:
        errors.append("DeploymentPlan has conflicting persona_id values.")
    plan_persona = sponsor_persona or meta_persona
    cand_persona = str(candidate.get("persona_id") or "").strip()
    if not plan_persona or plan_persona != cand_persona:
        errors.append(
            f"DeploymentPlan persona_id '{plan_persona or '<missing>'}' does not match candidate persona_id '{cand_persona}'."
        )

    cand_id = str(candidate.get("lesson_candidate_id") or "").strip()
    cand_ver = str(candidate.get("reflection_version") or "").strip()
    artifact_type = str(deployment_plan.get("artifact_type") or "").strip().lower()
    artifact_id = str(deployment_plan.get("artifact_id") or "").strip()
    artifact_ver = str(deployment_plan.get("artifact_version") or "").strip()
    if not artifact_type:
        errors.append("DeploymentPlan is missing artifact_type.")
    elif artifact_type == TRADE_LESSON_APPROVAL_TARGET_TYPE:
        errors.append(
            "DeploymentPlan must target an approved Registry artifact, not a raw trade_lesson_candidate."
        )
    if not artifact_id:
        errors.append("DeploymentPlan is missing artifact_id.")
    if not artifact_ver:
        errors.append("DeploymentPlan is missing artifact_version.")

    meta_cand_id = str(metadata.get("lesson_candidate_id") or "").strip()
    if not meta_cand_id:
        errors.append(
            f"DeploymentPlan metadata.lesson_candidate_id is required and must link to candidate '{cand_id}'."
        )
    elif meta_cand_id != cand_id:
        errors.append(
            f"DeploymentPlan metadata.lesson_candidate_id '{meta_cand_id}' does not match candidate '{cand_id}'."
        )

    meta_ver = str(metadata.get("reflection_version") or "").strip()
    if not meta_ver:
        errors.append(
            f"DeploymentPlan metadata.reflection_version is required and must link to version '{cand_ver}'."
        )
    elif meta_ver != cand_ver:
        errors.append(
            f"DeploymentPlan metadata.reflection_version '{meta_ver}' does not match candidate '{cand_ver}'."
        )

    plan_lesson_links = _distinct_declared_values(
        [metadata], ("lesson_approval_decision_id", "trade_lesson_approval_decision_id")
    )
    if len(plan_lesson_links) > 1:
        errors.append(f"DeploymentPlan declares conflicting lesson approval references: {plan_lesson_links}.")
    elif plan_lesson_links and isinstance(governance_approval, Mapping):
        gov_id = str(governance_approval.get("decision_id") or "").strip()
        if gov_id and plan_lesson_links[0] != gov_id:
            errors.append(
                f"DeploymentPlan metadata lesson approval '{plan_lesson_links[0]}' does not match "
                f"verified trade_lesson_candidate approval '{gov_id}'."
            )

    target_stage = str(deployment_plan.get("target_stage") or "").strip().lower()
    if target_stage != env:
        errors.append(
            f"DeploymentPlan target_stage '{target_stage or '<missing>'}' does not match requested target_env '{env}'."
        )
    current_stage = str(deployment_plan.get("current_stage") or "").strip().lower()
    if current_stage and current_stage not in DEPLOYMENT_PLAN_ALLOWED_CURRENT_STAGES[env]:
        errors.append(
            f"DeploymentPlan current_stage '{current_stage}' is not valid for promotion to '{env}'."
        )

    plan_approval_id = str(deployment_plan.get("approval_decision_id") or "").strip()
    if not plan_approval_id or plan_approval_id.lower() in FORBIDDEN_APPROVAL_PLACEHOLDERS:
        errors.append("DeploymentPlan is missing a valid approval_decision_id.")
    elif isinstance(governance_approval, Mapping):
        gov_id = str(governance_approval.get("decision_id") or "").strip()
        if gov_id and plan_approval_id == gov_id:
            errors.append(
                f"DeploymentPlan approval_decision_id '{plan_approval_id}' must reference a distinct "
                f"{DEPLOYMENT_PLAN_APPROVAL_TARGET_TYPE} Governance approval, not the "
                f"{TRADE_LESSON_APPROVAL_TARGET_TYPE} decision '{gov_id}'."
            )

    if isinstance(governance_approval, Mapping):
        gov_meta = governance_approval.get("metadata") if isinstance(governance_approval.get("metadata"), Mapping) else {}
        gov_subj = gov_meta.get("subject") if isinstance(gov_meta.get("subject"), Mapping) else {}
        gov_sources = [gov_meta, gov_subj]
        bound_registry_ids = _distinct_declared_values(gov_sources, ("registry_id", "artifact_id"))
        if len(bound_registry_ids) > 1:
            errors.append(f"Governance approval declares conflicting registry/artifact references: {bound_registry_ids}.")
        elif bound_registry_ids and artifact_id and bound_registry_ids[0] != artifact_id:
            errors.append(
                f"DeploymentPlan artifact_id '{artifact_id}' does not match Governance-bound registry artifact "
                f"'{bound_registry_ids[0]}'."
            )
        bound_artifact_vers = _distinct_declared_values(gov_sources, ("artifact_version",))
        if len(bound_artifact_vers) > 1:
            errors.append(f"Governance approval declares conflicting artifact_version values: {bound_artifact_vers}.")
        elif bound_artifact_vers and artifact_ver and bound_artifact_vers[0] != artifact_ver:
            errors.append(
                f"DeploymentPlan artifact_version '{artifact_ver}' does not match Governance-bound artifact_version "
                f"'{bound_artifact_vers[0]}'."
            )
        bound_dep_approvals = _distinct_declared_values(gov_sources, ("deployment_approval_decision_id",))
        if len(bound_dep_approvals) > 1:
            errors.append(
                f"Governance approval declares conflicting deployment_approval_decision_id values: {bound_dep_approvals}."
            )
        elif bound_dep_approvals and plan_approval_id and bound_dep_approvals[0] != plan_approval_id:
            errors.append(
                f"DeploymentPlan approval_decision_id '{plan_approval_id}' does not match Governance-bound "
                f"deployment_approval_decision_id '{bound_dep_approvals[0]}'."
            )

    status = str(deployment_plan.get("status") or "").strip().lower()
    if status not in APPROVED_DEPLOYMENT_PLAN_STATUSES:
        errors.append(
            f"DeploymentPlan status '{status or '<missing>'}' is not approved for {env} promotion "
            f"(must be one of: {', '.join(sorted(APPROVED_DEPLOYMENT_PLAN_STATUSES))})."
        )

    if deployment_plan.get("superseded_by") or metadata.get("superseded_by"):
        errors.append("DeploymentPlan has been superseded and cannot authorize promotion.")

    schedule = deployment_plan.get("schedule_window")
    if isinstance(schedule, Mapping) and schedule.get("end_at") not in (None, ""):
        end_dt = _parse_aware_timestamp(schedule.get("end_at"))
        if end_dt is None or end_dt <= (now or datetime.now(timezone.utc)):
            errors.append("DeploymentPlan schedule_window.end_at is expired or invalid.")

    rollback = deployment_plan.get("rollback")
    if (
        not isinstance(rollback, Mapping)
        or not str(rollback.get("target_artifact_id") or "").strip()
        or not str(rollback.get("target_version") or "").strip()
    ):
        errors.append(
            f"DeploymentPlan for {env} promotion requires verified rollback linkage "
            "(rollback.target_artifact_id and rollback.target_version)."
        )

    errors.extend(
        deployment_plan_approval_errors(
            candidate,
            deployment_plan,
            deployment_approval,
            target_env=env,
            governance_approval=governance_approval,
            now=now,
        )
    )
    return errors


def check_evaluation_gates(
    candidate: Dict[str, Any],
    episodes: List[Dict[str, Any]],
    *,
    governance_approval: Optional[Mapping[str, Any]] = None,
    deployment_plan_ref: Optional[str] = None,
    deployment_plan: Optional[Mapping[str, Any]] = None,
    deployment_approval: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> List[str]:
    """Enforce sample size, cross-regime validation, and verifiable governance/promotion gates.

    Returns a list of validation errors; empty list means all gates passed.
    """
    errors = []
    scope = canonical_scope(candidate)

    # 1. Sample size gate (Pattern lessons require at least 3 supporting episodes)
    if scope in {"strategy", "regime", "pattern"}:
        min_sample = 3
        actual_sample = len({str(i) for i in candidate.get("trade_episode_ids", [])})
        if actual_sample < min_sample:
            errors.append(f"Pattern lesson requires at least {min_sample} supporting episodes, got {actual_sample}")

    # 2. Cross regime gate: only episodes that are the candidate's own (id, tenant, persona) count, once each
    if scope in {"strategy", "regime", "pattern"}:
        own_ids = {str(i) for i in candidate.get("trade_episode_ids", [])}
        seen: set[str] = set()
        regimes = set()
        for ep in episodes:
            ep_id = str(ep.get("trade_episode_id") or "")
            if (
                ep_id not in own_ids or ep_id in seen
                or ep.get("tenant_id") != candidate.get("tenant_id")
                or ep.get("persona_id") != candidate.get("persona_id")
            ):
                continue
            seen.add(ep_id)
            regime = ep.get("regime") or ep.get("market_regime") or (ep.get("metadata") or {}).get("regime")
            if regime:
                regimes.add(str(regime).strip().lower())
        if len(regimes) < 2:
            errors.append("Pattern lesson requires supporting episodes from at least 2 distinct market regimes")

    # 3. Sensitive scope and canary/live promotion gate (verifiable owner fields; language-independent rationale)
    target_env = candidate.get("target_env", "paper")
    if is_sensitive_change(candidate) or target_env in {"canary", "live"}:
        receipt = candidate.get("receipt")
        if not receipt:
            errors.append(
                "Sensitive or promoted lesson endorsement requires an endorsement receipt backed by a verified Governance approval decision."
            )
        else:
            reason = str(receipt.get("reason") or "").strip()
            audit_id = str(receipt.get("audit_receipt_id") or "").strip()
            if not reason:
                errors.append("Endorsement receipt requires a non-empty rationale.")
            if not audit_id or audit_id.lower() in FORBIDDEN_APPROVAL_PLACEHOLDERS:
                errors.append(
                    "Sensitive or promoted lesson endorsement requires a verified Governance approval decision ID in audit_receipt_id."
                )
            else:
                errors.extend(
                    governance_approval_errors(
                        candidate,
                        governance_approval,
                        expected_decision_id=audit_id,
                    )
                )
        if target_env in {"canary", "live"}:
            resolved_plan_ref, ref_errors = extract_deployment_plan_ref(
                governance_approval, deployment_plan_ref
            )
            errors.extend(ref_errors)
            if not ref_errors:
                errors.extend(
                    deployment_plan_errors(
                        candidate,
                        deployment_plan,
                        target_env=target_env,
                        governance_approval=governance_approval,
                        deployment_approval=deployment_approval,
                        expected_plan_id=resolved_plan_ref,
                        now=now,
                    )
                )

    # 4. Versioned lineage check
    reflection_version = candidate.get("reflection_version")
    if not reflection_version:
        errors.append("Missing reflection_version in candidate.")
    else:
        import re
        if not re.match(r"^v[0-9]+(\.[0-9]+)*$", str(reflection_version)):
            errors.append(f"Invalid reflection_version format: {reflection_version}")

    return errors


def episode_context_tags(candidate: Dict[str, Any], episodes: List[Dict[str, Any]]) -> List[str]:
    """Retrieval tags (family:/underlying:) from the candidate's own journal episodes, so the merged lesson
    is found by the cycle case-file query (``services.knowledge.case_file.lesson_query``). Nothing is invented."""
    own = {str(i) for i in candidate.get("trade_episode_ids", [])}
    tags: List[str] = []
    for ep in episodes:
        if (
            str(ep.get("trade_episode_id") or "") not in own
            or ep.get("tenant_id") != candidate.get("tenant_id")
            or ep.get("persona_id") != candidate.get("persona_id")
        ):
            continue
        strategy = str(ep.get("strategy_id") or "").strip().lower()
        instrument = str(ep.get("instrument_id") or "").strip().split(".")[0].strip().lower()
        for tag in ((f"family:{strategy}" if strategy else ""), (f"underlying:{instrument}" if instrument else "")):
            if tag and tag not in tags:
                tags.append(tag)
    return tags


class TradeLessonCandidateError(ValueError):
    """Raised when trade lesson candidate validation or store operations fail."""


class TradeLessonCandidateStore:
    """Thread-safe trade lesson candidate store with optional JSON persistence."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._lock = threading.RLock()
        self._candidates: Dict[str, Dict[str, Any]] = {}
        self._idempotency: Dict[str, Dict[str, Any]] = {}
        self._path = path
        if path and path.exists():
            self._load(path)

    def create(self, candidate_data: Dict[str, Any]) -> Dict[str, Any]:
        """Validate and insert a new trade lesson candidate."""
        candidate = deepcopy(candidate_data)
        # Ensure default fields
        if "review_state" not in candidate:
            candidate["review_state"] = "proposed"
        if "created_at" not in candidate:
            candidate["created_at"] = utc_now()
        if "updated_at" not in candidate:
            candidate["updated_at"] = candidate["created_at"]
        if "target_env" not in candidate:
            candidate["target_env"] = "paper"

        # Enforce fail-closed creation restriction: candidate can only be created with target_env="paper" and promotion_stage="proposed"
        target_env = candidate["target_env"]
        if target_env != "paper":
            raise TradeLessonCandidateError(
                f"Cannot create candidate with target_env '{target_env}'. New candidates must start with target_env='paper'."
            )

        if "promotion_stage" not in candidate:
            candidate["promotion_stage"] = "proposed"
        elif candidate["promotion_stage"] != "proposed":
            raise TradeLessonCandidateError(
                f"Cannot create candidate with promotion_stage '{candidate['promotion_stage']}'. New candidates must start with promotion_stage='proposed'."
            )

        json_errors = validate_lesson_candidate_json(candidate)
        if json_errors:
            raise TradeLessonCandidateError(f"Schema validation failed: {json_errors}")

        with self.locked():
            lc_id = candidate["lesson_candidate_id"]
            if lc_id in self._candidates:
                raise TradeLessonCandidateError(f"Candidate already exists: {lc_id}")
            self._candidates[lc_id] = candidate
            self._save()
            return deepcopy(candidate)

    def get(self, lesson_candidate_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve a candidate by ID."""
        with self._lock:
            candidate = self._candidates.get(lesson_candidate_id)
            return deepcopy(candidate) if candidate else None

    def update(self, candidate_data: Dict[str, Any]) -> Dict[str, Any]:
        """Validate and update an existing candidate."""
        candidate = deepcopy(candidate_data)
        candidate["updated_at"] = utc_now()

        env_to_stage = {
            "paper": "proposed",
            "canary": "canary_approved",
            "live": "live_approved"
        }
        target_env = candidate.get("target_env", "paper")
        if target_env not in env_to_stage:
            raise TradeLessonCandidateError(f"Invalid target environment: {target_env}")

        expected_stage = env_to_stage[target_env]
        if "promotion_stage" not in candidate:
            candidate["promotion_stage"] = expected_stage
        elif candidate["promotion_stage"] != expected_stage:
            raise TradeLessonCandidateError(
                f"promotion_stage '{candidate['promotion_stage']}' does not match target_env '{target_env}'."
            )

        json_errors = validate_lesson_candidate_json(candidate)
        if json_errors:
            raise TradeLessonCandidateError(f"Schema validation failed: {json_errors}")

        with self._lock:
            lc_id = candidate["lesson_candidate_id"]
            if lc_id not in self._candidates:
                raise TradeLessonCandidateError(f"Candidate not found: {lc_id}")
            prior = self._candidates[lc_id]
            self._candidates[lc_id] = candidate
            try:
                self._save()
            except Exception:
                self._candidates[lc_id] = prior
                raise
            return deepcopy(candidate)

    @contextmanager
    def locked(self, *, shared: bool = False):
        """Serialize candidate transitions across the per-request store instances."""
        with self._lock:
            if not self._path:
                yield
                return
            lock_path = self._path.with_name(f".{self._path.name}.lock")
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
                if self._path.exists():
                    self._load(self._path)
                else:
                    self._candidates.clear()
                    self._idempotency.clear()
                yield
            finally:
                os.close(fd)

    def peek_idempotency(
        self, idempotency_key: Optional[str], content: Optional[Dict[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        """Read-only check for an existing idempotency receipt; raises on content conflict."""
        clean_key = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
        if not clean_key:
            return None
        with self.locked(shared=True):
            prior = self._idempotency.get(clean_key)
            if prior is None:
                return None
            if prior.get("content") == content:
                return deepcopy(prior["response"])
            raise TradeLessonCandidateError("IDEMPOTENCY_CONFLICT: different request")

    def transition_with_idempotency(
        self,
        lc_id: str,
        mutate_fn: Any,
        *,
        idempotency_key: Optional[str] = None,
        content: Optional[Dict[str, Any]] = None,
        response_extras: Optional[Dict[str, Any]] = None,
    ) -> tuple[Dict[str, Any], bool]:
        clean_key = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
        with self.locked():
            if clean_key:
                prior = self._idempotency.get(clean_key)
                if prior is not None:
                    if prior.get("content") == content: return deepcopy(prior["response"]), True
                    raise TradeLessonCandidateError("IDEMPOTENCY_CONFLICT: different request")
            cand = self._candidates.get(lc_id)
            if not cand: raise TradeLessonCandidateError(f"Candidate not found: {lc_id}")
            up = mutate_fn(deepcopy(cand))
            up["updated_at"] = utc_now()
            errs = validate_lesson_candidate_json(up)
            if errs: raise TradeLessonCandidateError(f"Schema validation failed: {errs}")
            self._candidates[lc_id] = up
            response = {**deepcopy(up), **deepcopy(response_extras)} if response_extras else deepcopy(up)
            if clean_key and content: self._idempotency[clean_key] = {"content": content, "response": deepcopy(response)}
            self._save()
            return deepcopy(response), False

    def list(
        self,
        *,
        persona_id: Optional[str] = None,
        review_state: Optional[str] = None,
        scope: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List candidates filtered by attributes."""
        with self._lock:
            candidates = list(self._candidates.values())

        if persona_id:
            candidates = [c for c in candidates if c.get("persona_id") == persona_id]
        if review_state:
            candidates = [c for c in candidates if c.get("review_state") == review_state]
        if scope:
            candidates = [c for c in candidates if c.get("scope") == scope]

        return sorted(candidates, key=lambda c: c.get("created_at", ""), reverse=True)

    def _save(self) -> None:
        if not self._path:
            return
        payload = {"candidates": list(self._candidates.values()), "idempotency": self._idempotency} if self._idempotency else list(self._candidates.values())
        tmp = tempfile.NamedTemporaryFile("w", dir=self._path.parent, prefix=f".{self._path.name}.", suffix=".tmp", delete=False, encoding="utf-8")
        try:
            with tmp:
                json.dump(payload, tmp, indent=2)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, self._path)
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)

    def _load(self, path: Path) -> None:
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            self._candidates.clear()
            self._idempotency.clear()
            return
        data = json.loads(text)
        if isinstance(data, dict):
            records = data.get("candidates", [])
            self._idempotency = {str(k): dict(v) for k, v in data.get("idempotency", {}).items() if isinstance(v, dict)}
        elif isinstance(data, list):
            records = data
            self._idempotency = {}
        else:
            raise TradeLessonCandidateError(f"Expected JSON array or object in {path}")
        candidates = {}
        for record in records:
            json_errors = validate_lesson_candidate_json(record)
            if json_errors:
                lc_id = record.get("lesson_candidate_id", "<unknown>")
                raise TradeLessonCandidateError(
                    f"Schema validation failed for persisted candidate {lc_id}: {json_errors}"
                )
            candidates[record["lesson_candidate_id"]] = deepcopy(record)
        self._candidates = candidates


class LessonGovernanceService:
    """Governance service orchestrating the lesson candidate review lifecycle and evaluation gates."""

    def __init__(self, store: TradeLessonCandidateStore, risk_reviews: Optional[RiskReviewStore] = None) -> None:
        self.store = store
        self.risk_reviews = risk_reviews

    def _paper_review(
        self, candidate: Mapping[str, Any], *, operator_id: str,
        review_id: Optional[str] = None, approver: Optional[str] = None,
    ) -> Dict[str, Any]:
        if self.risk_reviews is None:
            raise TradeLessonCandidateError("risk_review_missing: no risk review store.")
        return self.risk_reviews.require_approval(
            candidate, operator_id=operator_id, review_id=review_id, approver=approver,
        )

    def submit_review(
        self,
        lesson_candidate_id: str,
        *,
        idempotency_key: Optional[str] = None,
        content: Optional[Dict[str, Any]] = None,
        return_replayed: bool = False,
        allow_pending: bool = False,
        response_extras: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Transition candidate state from proposed -> pending_review (or retain pending_review when recovering)."""
        def _mutate(candidate: Dict[str, Any]) -> Dict[str, Any]:
            current_state = candidate.get("review_state")
            allowed = {"proposed", "pending_review"} if allow_pending else {"proposed"}
            if current_state not in allowed:
                expected_msg = "'proposed' or 'pending_review'" if allow_pending else "'proposed'"
                raise TradeLessonCandidateError(
                    f"Cannot submit review for candidate in state '{current_state}'. Must be {expected_msg}."
                )
            candidate["review_state"] = "pending_review"
            return candidate

        updated, replayed = self.store.transition_with_idempotency(
            lesson_candidate_id,
            _mutate,
            idempotency_key=idempotency_key,
            content=content,
            response_extras=response_extras,
        )
        return (updated, replayed) if return_replayed else updated

    def decide(
        self,
        lesson_candidate_id: str,
        *,
        action: str,
        operator_id: str,
        reason: str,
        audit_receipt_id: str,
        episodes: List[Dict[str, Any]] = None,
        target_env: Optional[str] = None,
        promotion_stage: Optional[str] = None,
        governance_approval: Optional[Mapping[str, Any]] = None,
        deployment_plan_ref: Optional[str] = None,
        deployment_plan: Optional[Mapping[str, Any]] = None,
        deployment_approval: Optional[Mapping[str, Any]] = None,
        idempotency_key: Optional[str] = None,
        content: Optional[Dict[str, Any]] = None,
        response_extras: Optional[Dict[str, Any]] = None,
        return_replayed: bool = False,
    ) -> Any:
        """Transition candidate state to endorsed, rejected, quarantined, or expired."""
        if action not in {"endorse", "reject", "quarantine", "expire"}:
            raise TradeLessonCandidateError(f"Invalid decision action: {action}")

        def _mutate(candidate: Dict[str, Any]) -> Dict[str, Any]:
            current_state = candidate.get("review_state")
            if current_state not in {"proposed", "pending_review", "endorsed"}:
                raise TradeLessonCandidateError(f"Cannot make decision for candidate in state '{current_state}'. Must be 'proposed', 'pending_review', or 'endorsed'.")
            if current_state == "endorsed":
                if action != "endorse": raise TradeLessonCandidateError(f"Cannot perform action '{action}' on an already endorsed candidate.")
                if not target_env: raise TradeLessonCandidateError("Target environment must be specified when updating endorsement.")
            candidate["receipt"] = {"operator_id": operator_id, "decided_at": utc_now(), "action": action, "reason": reason, "audit_receipt_id": audit_receipt_id}
            if action == "endorse":
                old_env, old_stage = candidate.get("target_env", "paper"), candidate.get("promotion_stage", "proposed")
                new_env = target_env or old_env
                env_to_stage = {"paper": "proposed", "canary": "canary_approved", "live": "live_approved"}
                if new_env not in env_to_stage: raise TradeLessonCandidateError(f"Invalid target environment: {new_env}")
                new_stage = env_to_stage[new_env]
                if promotion_stage and promotion_stage != new_stage:
                    raise TradeLessonCandidateError(f"Invalid promotion_stage '{promotion_stage}' for target_env '{new_env}'. Must be '{new_stage}'.")
                if new_env == "live" and (old_env != "canary" or old_stage != "canary_approved"):
                    raise TradeLessonCandidateError(f"Promotion to live is blocked: candidate must transition from canary (canary_approved), but current state is {old_env} ({old_stage}).")
                if new_env == "canary" and (old_env != "paper" or old_stage != "proposed"):
                    raise TradeLessonCandidateError(f"Promotion to canary is blocked: candidate must transition from paper (proposed), but current state is {old_env} ({old_stage}).")
                candidate["target_env"], candidate["promotion_stage"] = new_env, new_stage
                gate_errors = check_evaluation_gates(
                    candidate,
                    episodes or [],
                    governance_approval=governance_approval,
                    deployment_plan_ref=deployment_plan_ref,
                    deployment_plan=deployment_plan,
                    deployment_approval=deployment_approval,
                )
                if gate_errors:
                    candidate["target_env"], candidate["promotion_stage"] = old_env, old_stage
                    raise TradeLessonCandidateError(f"Endorsement blocked by evaluation gates: {gate_errors}")
                candidate["review_state"] = "endorsed"
            elif action in {"reject", "quarantine", "expire"}:
                candidate["review_state"] = "rejected" if action == "reject" else ("quarantined" if action == "quarantine" else "expired")
            return candidate

        updated, replayed = self.store.transition_with_idempotency(
            lesson_candidate_id,
            _mutate,
            idempotency_key=idempotency_key,
            content=content,
            response_extras=response_extras,
        )
        return (updated, replayed) if return_replayed else updated

    def merge_to_memory(
        self, lesson_candidate_id: str, memory_store: PersonaMemoryStore | Callable[[], PersonaMemoryStore], *,
        expected_candidate: Optional[Dict[str, Any]] = None,
        episodes: Optional[List[Dict[str, Any]]] = None,
        governance_approval: Optional[Mapping[str, Any]] = None,
        deployment_plan_ref: Optional[str] = None,
        deployment_plan: Optional[Mapping[str, Any]] = None,
        deployment_approval: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Check the owner's evidence against the locked row before writing or adopting memory."""
        with self.store.locked():
            candidate = self.store.get(lesson_candidate_id)
            if not candidate or candidate.get("lesson_candidate_id") != lesson_candidate_id:
                raise TradeLessonCandidateError(f"Candidate not found: {lesson_candidate_id}")
            if expected_candidate is not None and candidate != expected_candidate:
                # Another request may have finished this very endorsement while
                # the owner was reading evidence. Only its state and time may differ.
                replay = {**expected_candidate, "review_state": "merged", "updated_at": candidate["updated_at"]}
                if candidate != replay or expected_candidate.get("review_state") != "endorsed":
                    raise TradeLessonCandidateError("Candidate changed during merge verification.")
            if candidate["review_state"] not in {"endorsed", "merged"}:
                raise TradeLessonCandidateError("Cannot merge candidate. Must be 'endorsed' first.")
            if is_expired(candidate):
                raise TradeLessonCandidateError(f"Cannot merge expired candidate {lesson_candidate_id}.")
            env = candidate.get("target_env", "paper")
            stages = {"paper": "proposed", "canary": "canary_approved", "live": "live_approved"}
            if env not in stages or candidate.get("promotion_stage", "proposed") != stages[env]:
                raise TradeLessonCandidateError("Candidate target and promotion stage do not match.")
            receipt = candidate.get("receipt") or {}
            audit_id = receipt.get("audit_receipt_id", "").strip()
            decided = _parse_aware_timestamp(receipt.get("decided_at"))
            identity = ("tenant_id", "persona_id", "lesson_candidate_id", "reflection_id", "reflection_version")
            if (
                not all(candidate.get(key, "").strip() for key in identity)
                or receipt.get("action") != "endorse" or not receipt.get("operator_id", "").strip()
                or not receipt.get("reason", "").strip() or not decided or decided > datetime.now(timezone.utc)
                or not audit_id or audit_id != receipt["audit_receipt_id"]
                or audit_id.lower() in FORBIDDEN_APPROVAL_PLACEHOLDERS
            ):
                raise TradeLessonCandidateError("Invalid original endorsement receipt or candidate identity.")

            tags = []
            if env == "paper":
                support = episodes or []
                ids = set(candidate["trade_episode_ids"])
                if (
                    not ids or any(not i.strip() for i in ids) or len(support) != len(ids)
                    or {ep.get("trade_episode_id") for ep in support} != ids
                    or any(ep.get("tenant_id") != candidate["tenant_id"]
                           or ep.get("persona_id") != candidate["persona_id"] for ep in support)
                ):
                    raise TradeLessonCandidateError("Missing or mismatched supporting episodes.")
                errors = check_evaluation_gates(candidate, support, governance_approval=governance_approval)
                if errors:
                    raise TradeLessonCandidateError(f"Merge blocked by evaluation gates: {errors}")
                # The paper shortcut stores the review id. A sensitive lesson stores
                # the Governance decision id and needs a separate version-bound review.
                self._paper_review(
                    candidate, operator_id=receipt["operator_id"],
                    review_id=None if requires_governance_approval(candidate) else audit_id,
                    approver=(governance_approval or {}).get("actor_id"),
                )
                tags = episode_context_tags(candidate, support)
            else:
                errors = governance_approval_errors(candidate, governance_approval, expected_decision_id=audit_id)
                plan_id, ref_errors = extract_deployment_plan_ref(governance_approval, deployment_plan_ref)
                errors.extend(ref_errors)
                errors.extend(deployment_plan_errors(
                    candidate, deployment_plan, target_env=env, governance_approval=governance_approval,
                    deployment_approval=deployment_approval, expected_plan_id=plan_id,
                ))
                if errors:
                    raise TradeLessonCandidateError(f"Merge blocked by promotion gates: {errors}")

            # Open the JSON-backed owner only after taking the candidate lock.
            memory = memory_store() if callable(memory_store) else memory_store
            return self._write_or_adopt(candidate, memory, tags)

    def _write_or_adopt(self, candidate: Dict[str, Any], memory_store: PersonaMemoryStore,
                        context_tags: List[str]) -> Dict[str, Any]:
        # Create persona memory entry
        memory_id = f"pmem-lesson-{candidate['lesson_candidate_id']}"
        entry = PersonaMemoryEntry(
            memory_id=memory_id,
            persona_id=candidate["persona_id"],
            memory_type=PersonaMemoryType.STRATEGY_LESSON.value,
            content={
                "summary": f"Scope: {candidate['scope']}. Proposed Change: {candidate['proposed_change']}",
                "structured_payload": {
                    "lesson_candidate_id": candidate["lesson_candidate_id"],
                    "reflection_id": candidate["reflection_id"],
                    "reflection_version": candidate["reflection_version"],
                    "trade_episode_ids": candidate["trade_episode_ids"],
                    "scope": candidate["scope"],
                    "proposed_change": candidate["proposed_change"],
                    "confidence": candidate["confidence"],
                    "receipt": candidate.get("receipt"),
                    "target_env": candidate.get("target_env"),
                    "promotion_stage": candidate.get("promotion_stage"),
                },
                "tags": list(dict.fromkeys(
                    ["strategy_lesson", candidate["scope"], candidate["persona_id"], *context_tags]
                )),
            },
            source_event_type="operator_feedback",
            source_event_id=candidate["reflection_id"],
            written_at=utc_now(),
            write_authority="persona-memory-svc",
            relevance_scope=PersonaRelevanceScope.PERSONA_AND_COMMITTEE.value,
            tenant_id=candidate.get("tenant_id"),
        )

        # Store in memory store. A run that stopped between this write and the state update left the
        # entry behind: the retry adopts that exact entry and never writes a second one.
        existing = memory_store.get(memory_id)
        if existing is None:
            if candidate["review_state"] == "merged":
                raise TradeLessonCandidateError("Merged lesson is missing its memory entry.")
            memory_store.create(entry)
        elif (not existing.is_active or existing.is_expired() or any(
            getattr(existing, field) != getattr(entry, field) for field in (
                "memory_id", "persona_id", "tenant_id", "memory_type", "content", "source_event_type",
                "source_event_id", "write_authority", "relevance_scope",
            )
        )):
            raise TradeLessonCandidateError(f"Memory entry {memory_id} exists with different content.")
        if candidate["review_state"] == "merged":
            return candidate

        # Update candidate state to merged
        candidate["review_state"] = "merged"
        return self.store.update(candidate)

    def paper_endorse_and_merge(
        self,
        lesson_candidate_id: str,
        *,
        operator_id: str,
        review_id: str,
        episodes: List[Dict[str, Any]],
        memory_store: PersonaMemoryStore | Callable[[], PersonaMemoryStore],
    ) -> Dict[str, Any]:
        """Paper-scope endorsement rule: gates pass + risk persona review recorded, then merge.

        Anything touching risk/capital/policy/live, any non-paper target, and any
        expired or quarantined candidate is refused and stays as-is.
        """
        candidate = self.store.get(lesson_candidate_id)
        if not candidate:
            raise TradeLessonCandidateError(f"Candidate not found: {lesson_candidate_id}")
        if candidate.get("review_state") not in {"proposed", "pending_review"}:
            raise TradeLessonCandidateError(
                f"Paper endorsement requires 'proposed' or 'pending_review', got '{candidate.get('review_state')}'."
            )
        if is_expired(candidate):
            raise TradeLessonCandidateError("Expired candidates are never endorsed or merged.")
        if is_sensitive_change(candidate) or candidate.get("target_env", "paper") != "paper":
            raise TradeLessonCandidateError(
                "Lessons touching risk/capital/policy/live stay pending human endorsement."
            )
        review = self._paper_review(candidate, operator_id=operator_id, review_id=review_id)
        reviewer = review["reviewer_persona_id"]
        if candidate["review_state"] == "proposed":
            self.submit_review(lesson_candidate_id)
        endorsed = self.decide(
            lesson_candidate_id,
            action="endorse",
            operator_id=operator_id,
            reason=f"paper-scope endorsement; risk persona review {review_id} by {reviewer}: approve",
            audit_receipt_id=review_id,
            episodes=episodes,
        )
        return self.merge_to_memory(
            lesson_candidate_id, memory_store, expected_candidate=endorsed, episodes=episodes
        )


class RiskReviewStore:
    """Durable, server-minted risk persona reviews bound to tenant + candidate + reflection version."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.RLock()

    def _read(self) -> Dict[str, Dict[str, Any]]:
        if not self._path.exists():
            return {}
        text = self._path.read_text(encoding="utf-8")
        return json.loads(text) if text.strip() else {}

    def record(self, *, review_id: str, candidate: Dict[str, Any], reviewer_persona_id: str, verdict: str) -> Dict[str, Any]:
        record = {
            "review_id": review_id, "tenant_id": candidate["tenant_id"], "lesson_candidate_id": candidate["lesson_candidate_id"],
            "reflection_version": candidate.get("reflection_version"), "reviewer_persona_id": reviewer_persona_id,
            "reviewer_role": "risk", "verdict": verdict, "recorded_at": utc_now(),
        }
        with self._lock:
            data = self._read()
            data[review_id] = record
            tmp = self._path.with_name(f".{self._path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, self._path)
        return record

    def get(self, review_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._read().get(review_id)

    def require_approval(
        self, candidate: Mapping[str, Any], *, operator_id: str,
        review_id: Optional[str] = None, approver: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Use the latest verdict, never an older approval superseded by a rejection."""
        try:
            with self._lock:
                records = self._read()
        except (OSError, ValueError) as exc:
            raise TradeLessonCandidateError("risk_review_unavailable: cannot read risk evidence.") from exc
        if not isinstance(records, dict):
            raise TradeLessonCandidateError("risk_review_invalid: unreadable review records.")
        matching = []
        now = datetime.now(timezone.utc)
        for key, row in records.items():
            if not isinstance(row, dict):
                raise TradeLessonCandidateError("risk_review_invalid: malformed review.")
            if any(row.get(k) != candidate.get(k) for k in ("tenant_id", "lesson_candidate_id", "reflection_version")):
                continue
            recorded = _parse_aware_timestamp(row.get("recorded_at"))
            if not key.strip() or row.get("review_id") != key or recorded is None or recorded > now:
                raise TradeLessonCandidateError("risk_review_invalid: invalid review identity or timestamp.")
            matching.append((recorded, row))
        if not matching:
            raise TradeLessonCandidateError("risk_review_missing: no review for this tenant, lesson and version.")
        latest = max(stamp for stamp, _ in matching)
        current = [row for stamp, row in matching if stamp == latest]
        if len(current) != 1:
            raise TradeLessonCandidateError("risk_review_invalid: ambiguous latest verdict.")
        review = current[0]
        reviewer = review.get("reviewer_persona_id")
        if (not isinstance(reviewer, str) or not reviewer.strip()
                or reviewer.strip() in {candidate["persona_id"].strip(), operator_id.strip(), approver}
                or review.get("reviewer_role") != "risk" or review.get("verdict") != "approve"
                or (review_id is not None and review["review_id"] != review_id)):
            raise TradeLessonCandidateError("risk_review_invalid: a distinct approving risk persona is required.")
        return review
