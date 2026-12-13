"""
Governance Service — ApprovalDecision API

Deployable FastAPI service that exposes the canonical ApprovalDecision
governance API, write-authority matrix, and audit log read path.

Promotion, deployment, and evolution flows cite this service as the single
canonical approval surface instead of maintaining local fallbacks.

Depends on
----------
  services/control-plane/governance/approval_decision.py   (platform objects)

Routes
------
  POST   /api/governance/approvals                          propose
  GET    /api/governance/approvals                          list (filterable)
  GET    /api/governance/approvals/latest-approved          latest approved for a target
  GET    /api/governance/approvals/{decision_id}            get single decision
  POST   /api/governance/approvals/{decision_id}/review     accept review
  POST   /api/governance/approvals/{decision_id}/decide     record outcome
  POST   /api/governance/approvals/{decision_id}/revoke     revoke decided decision
  POST   /api/governance/human-gates                        create promotion gate
  GET    /api/governance/human-gates/{decision_id}          read promotion gate
  POST   /api/governance/human-gates/{decision_id}/signatures append MFA-bound signature
  POST   /api/governance/human-gates/{decision_id}/revoke     revoke promotion gate
  GET    /api/governance/freeze-orders                      list freeze orders
  GET    /api/governance/freeze-orders/{freeze_order_id}    get freeze order
  GET    /api/governance/rollbacks                          list rollback records
  GET    /api/governance/rollbacks/{rollback_id}            get rollback record
  GET    /api/governance/write-authority                    write-authority matrix
  GET    /api/governance/audit                              audit log read path
  GET    /health                                            liveness probe
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import threading
from contextlib import nullcontext
from datetime import datetime, timezone
from pydantic import BaseModel, ConfigDict, Field
from fastapi import FastAPI, Header, HTTPException, Query, Body, Response
from services.foundation.health import register_fastapi_health_routes
from services.foundation.persistence_posture import require_persistence_posture
from services.runtime_auth_inbound import (
    AuthContext,
    AuthError,
    has_claim_bound_mfa,
    validate_request_auth,
)
from services.governance.human_gate.decision_model import HumanGateDecisionError
from services.governance.promotion_readiness.signoff_api import (
    SignoffAPI,
    SignoffApiError,
)
from services.governance.paper_approval_scope import (
    PaperApprovalDenied,
    RISK_POLICY_TARGET,
    PaperCandidateUnavailable,
    configured_paper_registry_reader,
    configured_persona_paper_binding_verifier,
    is_persona_lifecycle_decision,
    is_risk_policy_decision,
    require_paper_risk_policy_decision,
    require_superseded_risk_policy_close,
    risk_policy_candidate_failure,
    require_paper_lifecycle_decision,
    require_card_admission_decision,
    require_paper_owned_decision,
    resolve_dev_paper_grant,
    validate_paper_decide_body,
    validate_paper_proposal,
    verify_paper_candidate_for_decision,
)

# ---------------------------------------------------------------------------
# Platform objects — resolve relative to repo layout
# ---------------------------------------------------------------------------
_CP_GOV = Path(__file__).resolve().parent.parent / "control-plane" / "governance"
if str(_CP_GOV) not in sys.path:
    sys.path.insert(0, str(_CP_GOV))

from approval_decision import (  # type: ignore
    ActorRole,
    ApprovalDecision,
    ApprovalDecisionStore,
    DecisionOutcome,
    DecisionState,
    EvidenceRef,
    OwnerMatrix,
    RiskLevel,
    TargetType,
)

# ---------------------------------------------------------------------------
# Local modules
# ---------------------------------------------------------------------------
try:
    from .models import (
        AcceptReviewRequest,
        ApprovalDecisionResponse,
        AuthzCheckRequest,
        AuthzCheckResponse,
        DecideRequest,
        ProposeApprovalRequest,
        RevokeRequest,
        WriteAuthorityEntry,
        WriteAuthorityResponse,
    )
    from .authz import evaluate_authz_request
    from .pg_store import build_approval_decision_store, build_governance_audit_store
    from .record_store import GovernanceRecordStore, build_governance_record_store
    from .human_gate_store import GovernanceHumanGateDecisionStore
    from .write_authority import is_authorized_to_decide, matrix_as_list
except ImportError:
    from models import (  # type: ignore
        AcceptReviewRequest,
        ApprovalDecisionResponse,
        AuthzCheckRequest,
        AuthzCheckResponse,
        DecideRequest,
        ProposeApprovalRequest,
        RevokeRequest,
        WriteAuthorityEntry,
        WriteAuthorityResponse,
    )
    from authz import evaluate_authz_request  # type: ignore
    from pg_store import build_approval_decision_store, build_governance_audit_store  # type: ignore
    from record_store import GovernanceRecordStore, build_governance_record_store  # type: ignore
    from human_gate_store import GovernanceHumanGateDecisionStore  # type: ignore
    from write_authority import is_authorized_to_decide, matrix_as_list  # type: ignore

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DATA_DIR = os.getenv("GOVERNANCE_DATA_DIR", "/tmp/pantheon/governance")
os.makedirs(DATA_DIR, exist_ok=True)

AUDIT_LOG_PATH = os.path.join(DATA_DIR, "audit.jsonl")
STORE_PATH     = os.path.join(DATA_DIR, "approval_decisions.json")
FREEZE_ORDER_STORE_PATH = os.path.join(DATA_DIR, "freeze_orders.json")
ROLLBACK_STORE_PATH = os.path.join(DATA_DIR, "rollbacks.json")
HUMAN_GATE_STORE_PATH = os.path.join(DATA_DIR, "human_gate_decisions.json")
CONSULTATION_HANDOFF_STORE_PATH = os.path.join(
    DATA_DIR, "consultation_handoffs.json"
)

STORE_BACKEND = os.getenv("GOVERNANCE_STORE_BACKEND", "json").strip().lower() or "json"
PERSISTENCE_POSTURE = require_persistence_posture("governance")
store = build_approval_decision_store(STORE_PATH)
audit_store = build_governance_audit_store(AUDIT_LOG_PATH)
freeze_order_store: GovernanceRecordStore = build_governance_record_store(
    FREEZE_ORDER_STORE_PATH,
    table=os.getenv("GOVERNANCE_FREEZE_ORDER_STORE_TABLE", "governance.freeze_orders"),
    id_fields=("freeze_order_id", "id"),
)
rollback_store: GovernanceRecordStore = build_governance_record_store(
    ROLLBACK_STORE_PATH,
    table=os.getenv("GOVERNANCE_ROLLBACK_STORE_TABLE", "governance.rollbacks"),
    id_fields=("rollback_id", "id"),
)
human_gate_record_store: GovernanceRecordStore = build_governance_record_store(
    HUMAN_GATE_STORE_PATH,
    table=os.getenv(
        "GOVERNANCE_HUMAN_GATE_STORE_TABLE",
        "governance.human_gate_decisions",
    ),
    id_fields=("decision_id",),
)
consultation_handoff_store: GovernanceRecordStore = build_governance_record_store(
    CONSULTATION_HANDOFF_STORE_PATH,
    table=os.getenv(
        "GOVERNANCE_CONSULTATION_HANDOFF_STORE_TABLE",
        "governance.consultation_handoffs",
    ),
    id_fields=("handoff_id",),
)
human_gate_api = SignoffAPI(
    store=GovernanceHumanGateDecisionStore(human_gate_record_store)
)

# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Pantheon Governance Service",
    version="0.1.0",
    description=(
        "Canonical ApprovalDecision governance API.  "
        "Promotion, deployment, and evolution flows reference this service "
        "instead of local fallbacks."
    ),
)
register_fastapi_health_routes(
    app,
    "governance",
    dependencies=lambda: {"persistence": PERSISTENCE_POSTURE.to_dict()},
    metrics=lambda: {
        "approval_count": len(store.list_all()),
        "freeze_order_count": len(freeze_order_store.list_all()),
        "rollback_count": len(rollback_store.list_all()),
        "human_gate_count": len(human_gate_record_store.list_all()),
        "consultation_handoff_count": len(consultation_handoff_store.list_all()),
    },
    details=lambda: {
        "data_dir": DATA_DIR,
        "store_path": STORE_PATH,
        "freeze_order_store_path": FREEZE_ORDER_STORE_PATH,
        "rollback_store_path": ROLLBACK_STORE_PATH,
        "human_gate_store_path": HUMAN_GATE_STORE_PATH,
        "consultation_handoff_store_path": CONSULTATION_HANDOFF_STORE_PATH,
        "store_backend": STORE_BACKEND,
        "persistence_posture": PERSISTENCE_POSTURE.to_dict(),
    },
)

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _to_response(d: ApprovalDecision) -> ApprovalDecisionResponse:
    return ApprovalDecisionResponse(**d.to_dict())


def _record_or_404(
    record_store: GovernanceRecordStore,
    record_id: str,
    *,
    label: str,
) -> Dict[str, Any]:
    record = record_store.get(record_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"{label} '{record_id}' not found")
    return record


def _record_time(record: Dict[str, Any], *fields: str) -> str:
    for field in fields:
        value = record.get(field)
        if value not in (None, ""):
            return str(value)
    return ""


# ---------------------------------------------------------------------------
# Routes — freeze-order and rollback read models
# ---------------------------------------------------------------------------

@app.get(
    "/api/governance/freeze-orders",
    response_model=List[Dict[str, Any]],
    summary="List canonical freeze orders",
)
def list_freeze_orders(
    status: Optional[str] = Query(None),
    scope: Optional[str] = Query(None),
) -> List[Dict[str, Any]]:
    """List governance quarantine records, most-recent first."""
    records = freeze_order_store.list_all()
    if status:
        records = [record for record in records if record.get("status") == status]
    if scope:
        records = [record for record in records if record.get("scope") == scope]
    return sorted(
        records,
        key=lambda record: _record_time(record, "created_at", "issued_at", "updated_at"),
        reverse=True,
    )


@app.get(
    "/api/governance/freeze-orders/{freeze_order_id}",
    response_model=Dict[str, Any],
    summary="Get a canonical freeze order",
)
def get_freeze_order(freeze_order_id: str) -> Dict[str, Any]:
    return _record_or_404(freeze_order_store, freeze_order_id, label="Freeze order")


@app.get(
    "/api/governance/rollbacks",
    response_model=List[Dict[str, Any]],
    summary="List canonical rollback records",
)
def list_rollbacks(
    runtime_id: Optional[str] = Query(None),
    action_type: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
) -> List[Dict[str, Any]]:
    """List rollback request/outcome read models, most-recent first."""
    records = rollback_store.list_all()
    if runtime_id:
        records = [record for record in records if record.get("runtime_id") == runtime_id]
    if action_type:
        records = [record for record in records if record.get("action_type") == action_type]
    if status:
        records = [record for record in records if record.get("status") == status]
    return sorted(
        records,
        key=lambda record: _record_time(record, "initiated_at", "requested_at", "created_at", "updated_at"),
        reverse=True,
    )


@app.get(
    "/api/governance/rollbacks/{rollback_id}",
    response_model=Dict[str, Any],
    summary="Get a canonical rollback record",
)
def get_rollback(rollback_id: str) -> Dict[str, Any]:
    return _record_or_404(rollback_store, rollback_id, label="Rollback")


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Routes — Consultation advisory handoff intake
# ---------------------------------------------------------------------------

def _validated_panel_gate(body: Dict[str, Any]) -> Dict[str, Any]:
    """Persist the gated decision and gate a panel handoff carries.

    A risk-persona veto yields a pending operator decision at the owning gate;
    adoption of that decision through the approval ``decide`` command is then
    refused unless a human operator decides (see ``_consultation_veto_block``).
    """

    decision = body.get("gated_decision")
    gate = body.get("gate")
    if not isinstance(decision, dict) or not isinstance(gate, dict):
        raise HTTPException(
            status_code=422,
            detail="panel handoff requires gated_decision and gate",
        )
    decision_type = _required_string(decision.get("type"), "gated_decision.type")
    decision_id = _required_string(decision.get("id"), "gated_decision.id")
    outcome = _required_string(gate.get("outcome"), "gate.outcome")
    operator_required = gate.get("operator_decision_required")
    if not isinstance(operator_required, bool):
        raise HTTPException(
            status_code=422,
            detail="gate.operator_decision_required must be a boolean",
        )
    if operator_required != (outcome == "operator_decision"):
        raise HTTPException(status_code=422, detail="gate outcome is inconsistent")
    gated: Dict[str, Any] = {"type": decision_type, "id": decision_id}
    for key in ("target_version", "candidate_digest"):
        raw = decision.get(key)
        if raw is None or raw == "":
            continue
        if not isinstance(raw, str) or not raw.strip():
            raise HTTPException(
                status_code=422,
                detail=f"gated_decision.{key} must be a non-empty string",
            )
        gated[key] = raw.strip()
    return {
        "gated_decision": gated,
        "gate": dict(gate),
        "operator_decision": {
            "status": "pending" if operator_required else "not_required",
            "vetoed_by": gate.get("vetoed_by"),
        },
    }


@app.post(
    "/api/governance/consultation-handoffs",
    response_model=Dict[str, Any],
    summary="Durably acknowledge a reviewed Consultation handoff",
)
def accept_consultation_handoff(
    response: Response,
    body: Dict[str, Any] = Body(...),
    authorization: Optional[str] = Header(None),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    service_actor: Optional[str] = Header(
        None,
        alias="X-Pantheon-Service-Actor",
    ),
    tenant_header: Optional[str] = Header(None, alias="X-Pantheon-Tenant-Id"),
) -> Dict[str, Any]:
    actor, authorized_tenant = _authenticate_consultation_handoff_service(
        authorization=authorization,
        service_actor=service_actor,
        tenant_id=tenant_header,
    )
    tenant_id = _required_string(body.get("tenant_id"), "tenant_id")
    request_id = _required_string(body.get("request_id"), "request_id")
    handoff = body.get("handoff")
    if tenant_id != authorized_tenant:
        raise HTTPException(
            status_code=403,
            detail="Consultation handoff payload tenant does not match authority",
        )
    if not isinstance(handoff, dict):
        raise HTTPException(status_code=422, detail="handoff must be an object")
    handoff_id = _required_string(handoff.get("handoff_id"), "handoff.handoff_id")
    handoff_request_id = _required_string(
        handoff.get("request_id"),
        "handoff.request_id",
    )
    handoff_tenant = str(handoff.get("tenant_id") or tenant_id).strip()
    target_gate = _required_string(handoff.get("target_gate"), "handoff.target_gate")
    if (
        handoff_request_id != request_id
        or handoff_tenant != tenant_id
    ):
        raise HTTPException(status_code=422, detail="Invalid Consultation handoff identity")
    if not (
        target_gate.startswith("consultation.")
        and target_gate.endswith(".reviewed")
    ):
        raise HTTPException(
            status_code=422,
            detail="handoff.target_gate must be a reviewed Consultation gate",
        )
    expected_idempotency_key = (
        f"consultation-handoff:{tenant_id}:{handoff_id}"
    )
    if str(idempotency_key or "") != expected_idempotency_key:
        raise HTTPException(
            status_code=422,
            detail="Consultation handoff idempotency key is invalid",
        )

    panel_gate: Optional[Dict[str, Any]] = None
    if target_gate.startswith("consultation.panel."):
        panel_gate = _validated_panel_gate(body)
    request_digest = hashlib.sha256(
        json.dumps(
            body,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    record = {
        **(panel_gate or {}),
        "handoff_id": handoff_id,
        "tenant_id": tenant_id,
        "request_id": request_id,
        "source_actor": actor,
        "idempotency_key": expected_idempotency_key,
        "request_digest": request_digest,
        "target_gate": target_gate,
        "memo_ids": _string_list(
            handoff.get("memo_ids"),
            "handoff.memo_ids",
            required=True,
        ),
        "evidence_refs": _string_list(
            handoff.get("evidence_refs", []),
            "handoff.evidence_refs",
        ),
        "audit_refs": _string_list(
            handoff.get("audit_refs", []),
            "handoff.audit_refs",
        ),
        "trace_id": _required_string(handoff.get("trace_id"), "handoff.trace_id"),
        "handoff": dict(handoff),
        "acknowledged_at": _utc_now(),
        "consumer_ref": "governance-consultation-handoff",
    }
    inserted, canonical = consultation_handoff_store.insert_if_absent(record)
    if not inserted and (
        canonical.get("request_digest") != request_digest
        or canonical.get("idempotency_key") != expected_idempotency_key
        or canonical.get("tenant_id") != tenant_id
        or canonical.get("source_actor") != actor
    ):
        raise HTTPException(
            status_code=409,
            detail="Consultation handoff identity already has different content",
        )
    response.status_code = 201 if inserted else 200
    if inserted:
        _emit_consultation_handoff_event(canonical)
    return {
        "acknowledged": True,
        "handoff_id": handoff_id,
        "consumer_ref": str(canonical["consumer_ref"]),
        "idempotent": not inserted,
    }


@app.get(
    "/api/governance/consultation-handoffs/{handoff_id}",
    response_model=Dict[str, Any],
    summary="Read the durable Governance receipt for a Consultation handoff",
)
def get_consultation_handoff(
    handoff_id: str,
    authorization: Optional[str] = Header(None),
    service_actor: Optional[str] = Header(None, alias="X-Pantheon-Service-Actor"),
    tenant_header: Optional[str] = Header(None, alias="X-Pantheon-Tenant-Id"),
) -> Dict[str, Any]:
    _, tenant_id = _authenticate_consultation_handoff_service(
        authorization=authorization,
        service_actor=service_actor,
        tenant_id=tenant_header,
    )
    record = consultation_handoff_store.get(handoff_id)
    if record is None or record.get("tenant_id") != tenant_id:
        raise HTTPException(status_code=404, detail="Consultation handoff not found")
    return record


# ---------------------------------------------------------------------------
# Routes — freeze-order and rollback write models
# ---------------------------------------------------------------------------

_freeze_order_lock = threading.Lock()
_rollback_lock = threading.Lock()
_human_gate_lock = threading.Lock()

# Any authenticated caller holding one of these roles may write a freeze
# order / rollback record at all (create or transition). Statuses that carry
# real authority (approve/reject/activate) are further restricted below to
# _GOVERNANCE_AUTHORITY_ROLES. Test-only aliases ("approver-role",
# "rejecter-role") that used to satisfy the self-declared check are removed —
# real callers authenticate with the roles they actually hold.
_GOVERNANCE_WRITE_ROLES = (
    "operator",
    "admin",
    "approver",
    "governance_reviewer",
    "risk_owner",
    "governance_committee",
)
_GOVERNANCE_AUTHORITY_ROLES = frozenset(
    {"governance_reviewer", "risk_owner", "governance_committee", "admin", "approver"}
)

# Freeze orders have a legitimate first-class "create as active" path (kill
# switch, evolution-mutation freeze) that the BFF already gates at operator
# level (see _MUTATION_EXECUTION_ROLES / ActivateKillSwitch's admin check) —
# unlike an approve/reject *transition*, which always requires a
# _GOVERNANCE_AUTHORITY_ROLES-level role regardless of who created the order.
_FREEZE_CREATE_AUTHORITY_ROLES = _GOVERNANCE_AUTHORITY_ROLES | {"operator"}
_FREEZE_AUTHORITY_STATUSES = frozenset({"approved", "rejected", "active"})
_ROLLBACK_AUTHORITY_STATUSES = frozenset({"approved", "rejected"})
_PROMOTION_HUMAN_GATE_ROLES = frozenset(
    {"approver", "risk_owner", "operator"}
)
_PROMOTION_HUMAN_GATE_EVIDENCE = {
    "canary": frozenset(
        {
            "promotion_readiness_packet",
            "paper_observation",
            "paper_performance",
            "reconciliation",
            "incident_clearance",
            "rollback_target",
            "broker_sandbox_smoke",
            "broker_entitlement",
            "capital_authorization",
            "kill_switch_drill",
        }
    ),
    "live": frozenset(
        {
            "promotion_readiness_packet",
            "canary_observation",
            "canary_performance",
            "execution_quality",
            "reconciliation",
            "incident_clearance",
            "rollback_target",
            "broker_sandbox_smoke",
            "broker_entitlement",
            "capital_authorization",
            "kill_switch_drill",
        }
    ),
}


def _governance_auth_env() -> Dict[str, str]:
    return {
        "PANTHEON_RUNTIME_AUTH_MODE": os.getenv("PANTHEON_GOVERNANCE_AUTH_MODE") or os.getenv("PANTHEON_BFF_AUTH_MODE") or os.getenv("PANTHEON_RUNTIME_AUTH_MODE") or "permissive",
        "PANTHEON_RUNTIME_JWT_SECRET": os.getenv("PANTHEON_GOVERNANCE_JWT_SECRET") or os.getenv("PANTHEON_BFF_JWT_SECRET") or os.getenv("PANTHEON_RUNTIME_JWT_SECRET", ""),
        "PANTHEON_RUNTIME_JWT_ISSUER": os.getenv("PANTHEON_GOVERNANCE_JWT_ISSUER") or os.getenv("PANTHEON_BFF_JWT_ISSUER") or os.getenv("PANTHEON_RUNTIME_JWT_ISSUER", ""),
        "PANTHEON_RUNTIME_JWT_AUDIENCE": os.getenv("PANTHEON_GOVERNANCE_JWT_AUDIENCE") or os.getenv("PANTHEON_BFF_JWT_AUDIENCE") or os.getenv("PANTHEON_RUNTIME_JWT_AUDIENCE", ""),
        "PANTHEON_RUNTIME_DEFAULT_ROLE": os.getenv("PANTHEON_GOVERNANCE_DEFAULT_ROLE") or os.getenv("PANTHEON_BFF_DEFAULT_ROLE") or os.getenv("PANTHEON_RUNTIME_DEFAULT_ROLE", "operator"),
        "PANTHEON_RUNTIME_MFA_REQUIRED": os.getenv("PANTHEON_GOVERNANCE_MFA_REQUIRED") or os.getenv("PANTHEON_BFF_MFA_REQUIRED") or os.getenv("PANTHEON_RUNTIME_MFA_REQUIRED", "false"),
        "PANTHEON_RUNTIME_JWKS_URI": os.getenv("PANTHEON_GOVERNANCE_JWKS_URI") or os.getenv("PANTHEON_BFF_JWKS_URI") or os.getenv("PANTHEON_RUNTIME_JWKS_URI", ""),
        "PANTHEON_RUNTIME_OIDC_DISCOVERY_URL": os.getenv("PANTHEON_GOVERNANCE_OIDC_DISCOVERY_URL") or os.getenv("PANTHEON_BFF_OIDC_DISCOVERY_URL") or os.getenv("PANTHEON_RUNTIME_OIDC_DISCOVERY_URL", ""),
        "PANTHEON_RUNTIME_OIDC_ISSUER": os.getenv("PANTHEON_GOVERNANCE_OIDC_ISSUER") or os.getenv("PANTHEON_BFF_OIDC_ISSUER") or os.getenv("PANTHEON_RUNTIME_OIDC_ISSUER", ""),
        "PANTHEON_RUNTIME_OIDC_AUDIENCE": os.getenv("PANTHEON_GOVERNANCE_OIDC_AUDIENCE") or os.getenv("PANTHEON_BFF_OIDC_AUDIENCE") or os.getenv("PANTHEON_RUNTIME_OIDC_AUDIENCE", ""),
        "PANTHEON_RUNTIME_ROLE_CLAIMS": os.getenv("PANTHEON_GOVERNANCE_ROLE_CLAIMS") or os.getenv("PANTHEON_BFF_ROLE_CLAIMS") or os.getenv("PANTHEON_RUNTIME_ROLE_CLAIMS", ""),
        "PANTHEON_RUNTIME_ROLE_MAP": os.getenv("PANTHEON_GOVERNANCE_ROLE_MAP") or os.getenv("PANTHEON_BFF_ROLE_MAP") or os.getenv("PANTHEON_RUNTIME_ROLE_MAP", ""),
        "PANTHEON_RUNTIME_ROLE_MAP_MODE": os.getenv("PANTHEON_GOVERNANCE_ROLE_MAP_MODE") or os.getenv("PANTHEON_BFF_ROLE_MAP_MODE") or os.getenv("PANTHEON_RUNTIME_ROLE_MAP_MODE", ""),
        "PANTHEON_RUNTIME_MFA_CLAIMS": os.getenv("PANTHEON_GOVERNANCE_MFA_CLAIMS") or os.getenv("PANTHEON_BFF_MFA_CLAIMS") or os.getenv("PANTHEON_RUNTIME_MFA_CLAIMS", ""),
        "PANTHEON_RUNTIME_MFA_VALUES": os.getenv("PANTHEON_GOVERNANCE_MFA_VALUES") or os.getenv("PANTHEON_BFF_MFA_VALUES") or os.getenv("PANTHEON_RUNTIME_MFA_VALUES", ""),
        "PANTHEON_RUNTIME_REQUIRE_EMAIL_VERIFIED": os.getenv("PANTHEON_GOVERNANCE_REQUIRE_EMAIL_VERIFIED") or os.getenv("PANTHEON_BFF_REQUIRE_EMAIL_VERIFIED") or os.getenv("PANTHEON_RUNTIME_REQUIRE_EMAIL_VERIFIED", ""),
    }


def _authenticate_governance_write(
    authorization: Optional[str], mfa_token: Optional[str]
) -> AuthContext:
    """Resolve and authenticate the caller for a freeze/rollback write.

    Previously these endpoints trusted self-declared ``actor``/``identity``
    body fields with no bearer-token check at all, so an unauthenticated
    caller could POST a brand-new rollback with ``status: "approved"`` (or a
    freeze order with ``status: "active"``) and get a 201. Require a valid
    bearer token here and derive identity/roles from it instead.
    """
    gov_env = _governance_auth_env()
    mfa_required = gov_env["PANTHEON_RUNTIME_MFA_REQUIRED"].lower() == "true"
    try:
        return validate_request_auth(
            authorization=authorization,
            mfa_header=mfa_token,
            required_roles=_GOVERNANCE_WRITE_ROLES,
            mfa_required=mfa_required,
            env=gov_env,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


def _authenticate_consultation_handoff_service(
    *,
    authorization: Optional[str],
    service_actor: Optional[str],
    tenant_id: Optional[str],
) -> tuple[str, str]:
    """Authenticate the narrow machine-to-machine handoff boundary.

    Consultation delivery is not a browser/user operation and must not depend
    on BFF or Governance user JWT configuration.  The dedicated credential is
    accepted only on these handoff routes and is additionally bound to an exact
    service actor and an explicit tenant allowlist.
    """

    expected_token = str(os.getenv("CONSULTATION_HANDOFF_TOKEN") or "").strip()
    expected_actor = str(
        os.getenv("CONSULTATION_HANDOFF_ALLOWED_SERVICE_ACTOR")
        or "consultation-workflow-executor"
    ).strip()
    allowed_tenants = {
        item.strip()
        for item in str(
            os.getenv("CONSULTATION_HANDOFF_ALLOWED_TENANTS") or ""
        ).split(",")
        if item.strip()
    }
    if (
        not expected_token
        or not expected_actor
        or not allowed_tenants
        or (
            PERSISTENCE_POSTURE.enforced
            and expected_token
            in {
                "pantheon-local-consultation-handoff-token",
                "replace-me-consultation-handoff-token",
            }
        )
    ):
        raise HTTPException(
            status_code=503,
            detail="Consultation handoff service boundary is not safely configured",
        )
    scheme, _, supplied_token = str(authorization or "").partition(" ")
    if (
        scheme.lower() != "bearer"
        or not supplied_token
        or not hmac.compare_digest(supplied_token, expected_token)
    ):
        raise HTTPException(
            status_code=401,
            detail="Consultation handoff service credential is invalid",
        )
    actor = str(service_actor or "").strip()
    if actor != expected_actor:
        raise HTTPException(
            status_code=403,
            detail="Consultation handoff service actor is outside authority",
        )
    tenant = str(tenant_id or "").strip()
    if not tenant or tenant not in allowed_tenants:
        raise HTTPException(
            status_code=403,
            detail="Consultation handoff tenant is outside service authority",
        )
    return actor, tenant


def _resolve_trusted_actor(
    body: Dict[str, Any],
    ctx: AuthContext,
    *,
    actor_field: str,
    identity_field: str,
) -> None:
    """Overwrite actor/identity fields in-place with server-trusted values.

    ``identity`` always comes from the authenticated token — a caller cannot
    claim to be someone else. ``actor`` (the role label) may be declared by
    the caller, but only if it is one of the roles the token actually
    carries; otherwise it is rejected rather than silently trusted.
    """
    declared_actor = body.get(actor_field)
    if declared_actor:
        if declared_actor not in ctx.roles:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Authenticated role set {sorted(ctx.roles)} does not include "
                    f"declared role '{declared_actor}' for '{actor_field}'."
                ),
            )
    else:
        for candidate in (
            "governance_committee",
            "risk_owner",
            "approver",
            "governance_reviewer",
            "admin",
            "operator",
        ):
            if candidate in ctx.roles:
                declared_actor = candidate
                break
        else:
            declared_actor = sorted(ctx.roles)[0] if ctx.roles else None
    body[actor_field] = declared_actor
    body[identity_field] = ctx.actor_id


def _emit_human_gate_event(
    event_type: str,
    decision: Dict[str, Any],
    *,
    actor_id: str,
    actor_role: str,
) -> None:
    try:
        audit_store.append_event(
            event_type=event_type,
            decision_id=str(decision["decision_id"]),
            actor_id=actor_id,
            actor_role=actor_role,
            target_type=str(decision["target_type"]),
            target_id=str(decision["target_id"]),
            detail={
                "target_environment": decision["target_environment"],
                "target_stage": decision.get("target_stage"),
                "source_binding_id": decision.get("source_binding_id"),
                "status": decision["status"],
                "evidence_hash": decision["evidence_hash"],
            },
        )
    except Exception as exc:
        log.warning("Human-gate audit write failed: %s", exc)


def _required_string(value: Any, field: str) -> str:
    result = str(value or "").strip()
    if not result:
        raise HTTPException(status_code=422, detail=f"{field} is required")
    return result


def _string_list(value: Any, field: str, *, required: bool = False) -> List[str]:
    if not isinstance(value, list):
        raise HTTPException(status_code=422, detail=f"{field} must be a list")
    result = [str(item).strip() for item in value]
    if any(not item for item in result):
        raise HTTPException(
            status_code=422,
            detail=f"{field} cannot contain empty values",
        )
    if required and not result:
        raise HTTPException(status_code=422, detail=f"{field} must not be empty")
    return result


def _emit_consultation_handoff_event(record: Dict[str, Any]) -> None:
    try:
        audit_store.append_event(
            event_type="consultation_handoff_acknowledged",
            decision_id=str(record["handoff_id"]),
            actor_id=str(record["source_actor"]),
            actor_role="consultation_handoff",
            target_type="consultation_gate",
            target_id=str(record["target_gate"]),
            detail={
                "tenant_id": record["tenant_id"],
                "request_id": record["request_id"],
                "memo_ids": record["memo_ids"],
                "evidence_refs": record["evidence_refs"],
                "audit_refs": record["audit_refs"],
                "trace_id": record["trace_id"],
            },
        )
    except Exception as exc:
        log.warning("Consultation handoff audit write failed: %s", exc)


# ---------------------------------------------------------------------------
# Routes — target-bound promotion human gates
# ---------------------------------------------------------------------------

@app.post(
    "/api/governance/human-gates",
    response_model=Dict[str, Any],
    status_code=201,
    summary="Create a target-bound runtime promotion human gate",
)
def create_human_gate(
    body: Dict[str, Any] = Body(...),
    authorization: Optional[str] = Header(default=None),
    x_mfa_token: Optional[str] = Header(default=None, alias="X-MFA-Token"),
) -> Dict[str, Any]:
    ctx = _authenticate_governance_write(authorization, x_mfa_token)
    target_type = str(body.get("target_type") or "").strip()
    if target_type != "runtime_binding_promotion":
        raise HTTPException(
            status_code=422,
            detail="target_type must be 'runtime_binding_promotion'",
        )

    metadata = dict(body.get("metadata") or {}) if isinstance(body.get("metadata"), dict) else {}
    unsupported_metadata = sorted(
        set(metadata).difference({"target_stage", "source_binding_id"})
    )
    if unsupported_metadata:
        raise HTTPException(
            status_code=422,
            detail=(
                "unsupported human-gate metadata fields: "
                + ", ".join(unsupported_metadata)
            ),
        )
    target_stage = str(metadata.get("target_stage") or "").strip().lower()
    required_evidence = _PROMOTION_HUMAN_GATE_EVIDENCE.get(target_stage)
    if required_evidence is None:
        raise HTTPException(
            status_code=422,
            detail="metadata.target_stage must be 'canary' or 'live'",
        )
    if not str(metadata.get("source_binding_id") or "").strip():
        raise HTTPException(
            status_code=422,
            detail="metadata.source_binding_id is required",
        )

    requested_roles = body.get("required_roles")
    if requested_roles is not None and (
        not isinstance(requested_roles, list)
        or frozenset(str(role) for role in requested_roles) != _PROMOTION_HUMAN_GATE_ROLES
        or len(requested_roles) != len(_PROMOTION_HUMAN_GATE_ROLES)
    ):
        raise HTTPException(
            status_code=422,
            detail="required_roles must contain exactly approver, risk_owner, and operator",
        )

    can_proceed_input = body.get("can_proceed_input")
    if not isinstance(can_proceed_input, dict):
        raise HTTPException(status_code=422, detail="can_proceed_input must be an object")
    declared_evidence_items = can_proceed_input.get("required_evidence", [])
    declared_evidence = frozenset(
        str(key) for key in declared_evidence_items
    ) if isinstance(declared_evidence_items, list) else frozenset()
    if (
        not isinstance(declared_evidence_items, list)
        or declared_evidence != required_evidence
        or len(declared_evidence_items) != len(required_evidence)
    ):
        raise HTTPException(
            status_code=422,
            detail=(
                f"can_proceed_input.required_evidence for {target_stage} must contain exactly "
                + ", ".join(sorted(required_evidence))
            ),
        )

    reviewed_evidence = body.get("evidence_reviewed")
    reviewed_keys = (
        [str(item.get("key") or "") for item in reviewed_evidence]
        if isinstance(reviewed_evidence, list)
        and all(isinstance(item, dict) for item in reviewed_evidence)
        else []
    )
    if (
        frozenset(reviewed_keys) != required_evidence
        or len(reviewed_keys) != len(required_evidence)
    ):
        raise HTTPException(
            status_code=422,
            detail=(
                f"evidence_reviewed for {target_stage} must contain exactly "
                + ", ".join(sorted(required_evidence))
            ),
        )

    decision_id = str(body.get("decision_id") or f"hgd-{uuid.uuid4().hex[:12]}").strip()
    metadata["target_stage"] = target_stage
    metadata["created_by_actor_id"] = ctx.actor_id
    payload = {
        "decision_id": decision_id,
        "target_type": target_type,
        "target_id": body.get("target_id"),
        "target_environment": body.get("target_environment"),
        "required_roles": sorted(_PROMOTION_HUMAN_GATE_ROLES),
        "evidence_reviewed": body.get("evidence_reviewed"),
        "can_proceed_input": can_proceed_input,
    }
    payload.update(metadata)
    try:
        with _human_gate_lock:
            created = human_gate_api.create_decision(payload).to_dict()
    except SignoffApiError as exc:
        code = 409 if "already exists" in str(exc) else 422
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    except HumanGateDecisionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    acting_role = next(
        (role for role in ("admin", "approver", "risk_owner", "operator") if role in ctx.roles),
        sorted(ctx.roles)[0],
    )
    _emit_human_gate_event(
        "human_gate_created",
        created,
        actor_id=ctx.actor_id,
        actor_role=acting_role,
    )
    return created


@app.get(
    "/api/governance/human-gates/{decision_id}",
    response_model=Dict[str, Any],
    summary="Read a canonical promotion human gate",
)
def get_human_gate(decision_id: str) -> Dict[str, Any]:
    try:
        return human_gate_api.read_decision(decision_id).to_dict()
    except SignoffApiError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post(
    "/api/governance/human-gates/{decision_id}/signatures",
    response_model=Dict[str, Any],
    summary="Append an MFA-bound human-gate signature",
)
def sign_human_gate(
    decision_id: str,
    body: Dict[str, Any] = Body(...),
    authorization: Optional[str] = Header(default=None),
    x_mfa_token: Optional[str] = Header(default=None, alias="X-MFA-Token"),
) -> Dict[str, Any]:
    ctx = _authenticate_governance_write(authorization, x_mfa_token)
    if not has_claim_bound_mfa(ctx, env=_governance_auth_env()):
        raise HTTPException(
            status_code=401,
            detail="A verified JWT with claim-bound MFA is required to sign a human gate",
        )

    requested_role = str(body.get("role") or "").strip()
    eligible_roles = _PROMOTION_HUMAN_GATE_ROLES.intersection(ctx.roles)
    if not requested_role and len(eligible_roles) == 1:
        requested_role = next(iter(eligible_roles))
    if requested_role not in eligible_roles:
        raise HTTPException(
            status_code=403,
            detail=(
                f"Authenticated role set {sorted(ctx.roles)} cannot sign required role "
                f"{requested_role!r}"
            ),
        )

    meaning = str(body.get("meaning") or "approved").strip().lower()
    if meaning not in {"approved", "rejected"}:
        raise HTTPException(
            status_code=422,
            detail="human-gate signature meaning must be approved or rejected",
        )
    if body.get("conditions"):
        raise HTTPException(
            status_code=422,
            detail="conditional signatures are not admitted for runtime promotion",
        )

    try:
        with _human_gate_lock:
            current = human_gate_api.read_decision(decision_id)
            if any(signature.actor_id == ctx.actor_id for signature in current.signatures):
                raise HTTPException(
                    status_code=409,
                    detail="one authenticated actor may sign only one role on a human gate",
                )
            signature_payload = {
                "role": requested_role,
                "actor_id": ctx.actor_id,
                "meaning": meaning,
                "authn_token_kind": ctx.token_kind,
                "mfa_proof": "jwt_claim",
            }
            if body.get("signature_id"):
                signature_payload["signature_id"] = body["signature_id"]
            if body.get("source_ref"):
                signature_payload["source_ref"] = body["source_ref"]
            signed = human_gate_api.append_signature(
                decision_id, signature_payload
            ).to_dict()
    except HTTPException:
        raise
    except SignoffApiError as exc:
        code = 404 if "not found" in str(exc) else 409
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    except HumanGateDecisionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    _emit_human_gate_event(
        "human_gate_signed",
        signed,
        actor_id=ctx.actor_id,
        actor_role=requested_role,
    )
    return signed


@app.post(
    "/api/governance/human-gates/{decision_id}/revoke",
    response_model=Dict[str, Any],
    summary="Revoke a promotion human gate",
)
def revoke_human_gate(
    decision_id: str,
    body: Dict[str, Any] = Body(...),
    authorization: Optional[str] = Header(default=None),
    x_mfa_token: Optional[str] = Header(default=None, alias="X-MFA-Token"),
) -> Dict[str, Any]:
    ctx = _authenticate_governance_write(authorization, x_mfa_token)
    revoke_roles = frozenset({"approver", "risk_owner", "admin"})
    eligible_roles = revoke_roles.intersection(ctx.roles)
    if not eligible_roles:
        raise HTTPException(
            status_code=403,
            detail="human-gate revocation requires approver, risk_owner, or admin",
        )
    if not has_claim_bound_mfa(ctx, env=_governance_auth_env()):
        raise HTTPException(
            status_code=401,
            detail="A verified JWT with claim-bound MFA is required to revoke a human gate",
        )
    reason = str(body.get("reason") or "").strip()
    if not reason:
        raise HTTPException(status_code=422, detail="reason is required")
    acting_role = next(
        role for role in ("admin", "risk_owner", "approver") if role in eligible_roles
    )
    try:
        with _human_gate_lock:
            revoked = human_gate_api.revoke_decision(
                decision_id,
                reason=reason,
                metadata={
                    "revoked_by_actor_id": ctx.actor_id,
                    "revoked_by_role": acting_role,
                    "revocation_mfa_proof": "jwt_claim",
                },
            ).to_dict()
    except SignoffApiError as exc:
        code = 404 if "not found" in str(exc) else 409
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    except HumanGateDecisionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _emit_human_gate_event(
        "human_gate_revoked",
        revoked,
        actor_id=ctx.actor_id,
        actor_role=acting_role,
    )
    return revoked


@app.post(
    "/api/governance/freeze-orders",
    response_model=Dict[str, Any],
    status_code=201,
    summary="Record or update a canonical freeze order",
)
def record_freeze_order(
    body: Dict[str, Any] = Body(...),
    response: Response = None,
    authorization: Optional[str] = Header(default=None),
    x_mfa_token: Optional[str] = Header(default=None, alias="X-MFA-Token"),
) -> Dict[str, Any]:
    """Create or update a FreezeOrder in the canonical store."""
    ctx = _authenticate_governance_write(authorization, x_mfa_token)

    freeze_order_id = body.get("freeze_order_id") or body.get("id")
    if not freeze_order_id:
        freeze_order_id = f"freeze-{uuid.uuid4().hex[:12]}"
        body["freeze_order_id"] = freeze_order_id
        body["id"] = freeze_order_id

    if not body.get("created_at") and not body.get("issued_at"):
        body["created_at"] = _utc_now()
        body["issued_at"] = body["created_at"]

    lock_cm = getattr(freeze_order_store, "lock", None)
    with _freeze_order_lock, (lock_cm() if callable(lock_cm) else nullcontext()):
        existing = freeze_order_store.get(freeze_order_id)
        is_transition = False
        if existing:
            is_transition = True
            if response:
                response.status_code = 200

            # Enforce legal status transitions
            existing_status = existing.get("status")
            new_status = body.get("status")
            if existing_status in ("released", "rejected"):
                raise HTTPException(
                    status_code=400,
                    detail=f"Cannot transition from terminal freeze order status '{existing_status}'.",
                )
            if existing_status == "active" and new_status not in ("released", "active"):
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid transition from active to '{new_status}'.",
                )
            if existing_status == "requested" and new_status not in ("active", "rejected", "requested"):
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid transition from requested to '{new_status}'.",
                )

            inc_source_cmd = body.get("transition_source_command_id") or body.get("source_command_id")
            if not inc_source_cmd:
                raise HTTPException(
                    status_code=400,
                    detail="Missing required transition audit field: source_command_id",
                )
            if not body.get("transition_actor") and body.get("actor"):
                body["transition_actor"] = body.get("actor")
            _resolve_trusted_actor(
                body, ctx, actor_field="transition_actor", identity_field="transition_identity"
            )
            inc_actor = body["transition_actor"]
            inc_identity = body["transition_identity"]

            merged = dict(existing)
            for k, v in body.items():
                if v is not None:
                    merged[k] = v

            # Set transition audit fields explicitly
            merged["transition_actor"] = inc_actor
            merged["transition_identity"] = inc_identity
            merged["transition_source_command_id"] = inc_source_cmd

            # Preserve original fields and audit origin on transitions
            for field in ["scope", "target_id", "created_at", "issued_at", "actor", "identity", "source_command_id"]:
                if field in existing and existing[field] not in (None, ""):
                    merged[field] = existing[field]
            body = merged
        else:
            _resolve_trusted_actor(body, ctx, actor_field="actor", identity_field="identity")

        body["updated_at"] = _utc_now()

        # Enforce required audit fields on final payload
        for field in ["status", "actor", "identity", "source_command_id", "scope", "target_id"]:
            if not body.get(field):
                raise HTTPException(status_code=400, detail=f"Missing required audit field: {field}")

        # Enforce write authority for authority-gated statuses on BOTH create and
        # transition — a brand-new record can no longer walk straight in as
        # "active" without an authority role, same as a transition can't.
        new_status = body.get("status")
        if new_status in _FREEZE_AUTHORITY_STATUSES:
            acting_role = body.get("transition_actor") if is_transition else body.get("actor")
            allowed_roles = _GOVERNANCE_AUTHORITY_ROLES if is_transition else _FREEZE_CREATE_AUTHORITY_ROLES
            if acting_role not in allowed_roles:
                raise HTTPException(
                    status_code=403,
                    detail=f"Role '{acting_role}' is not authorized to set freeze order status to '{new_status}'.",
                )

        freeze_order_store.put(body)

    log.info("Recorded freeze order %s: %s", freeze_order_id, body)

    # Append audit event
    try:
        audit_store.append_event(
            event_type="freeze_order_state_changed" if is_transition else "freeze_order_created",
            decision_id=freeze_order_id,
            actor_id=body.get("transition_identity") or body.get("identity"),
            actor_role=body.get("transition_actor") or body.get("actor"),
            target_type="freeze_scope",
            target_id=body.get("scope"),
            detail={
                "status": body.get("status"),
                "target_id": body.get("target_id"),
                "source_command_id": body.get("source_command_id"),
                "transition_source_command_id": body.get("transition_source_command_id"),
            }
        )
    except Exception as exc:
        log.warning("Audit write failed: %s", exc)

    return body


@app.post(
    "/api/governance/rollbacks",
    response_model=Dict[str, Any],
    status_code=201,
    summary="Record or update a canonical rollback record",
)
def record_rollback(
    body: Dict[str, Any] = Body(...),
    response: Response = None,
    authorization: Optional[str] = Header(default=None),
    x_mfa_token: Optional[str] = Header(default=None, alias="X-MFA-Token"),
) -> Dict[str, Any]:
    """Create or update a Rollback record in the canonical store."""
    ctx = _authenticate_governance_write(authorization, x_mfa_token)

    rollback_id = body.get("rollback_id") or body.get("id")
    if not rollback_id:
        rollback_id = f"rollback-{uuid.uuid4().hex[:12]}"
        body["rollback_id"] = rollback_id
        body["id"] = rollback_id

    if not body.get("created_at") and not body.get("initiated_at"):
        body["created_at"] = _utc_now()
        body["initiated_at"] = body["created_at"]
        body["requested_at"] = body["created_at"]

    lock_cm = getattr(rollback_store, "lock", None)
    with _rollback_lock, (lock_cm() if callable(lock_cm) else nullcontext()):
        existing = rollback_store.get(rollback_id)
        is_transition = False
        if existing:
            is_transition = True
            if response:
                response.status_code = 200

            # Enforce legal status transitions
            existing_status = existing.get("status")
            new_status = body.get("status")
            if existing_status in ("completed", "rejected", "aborted"):
                raise HTTPException(
                    status_code=400,
                    detail=f"Cannot transition from terminal rollback status '{existing_status}'.",
                )
            if existing_status == "approved" and new_status not in ("completed", "failed", "aborted", "approved", "rejected"):
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid transition from approved to '{new_status}'.",
                )
            if existing_status == "initiated" and new_status not in ("approved", "rejected", "completed", "failed", "aborted", "initiated"):
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid transition from initiated to '{new_status}'.",
                )

            inc_source_cmd = body.get("transition_source_command_id") or body.get("source_command_id")
            if not inc_source_cmd:
                raise HTTPException(
                    status_code=400,
                    detail="Missing required transition audit field: source_command_id",
                )
            if not body.get("transition_actor") and body.get("actor"):
                body["transition_actor"] = body.get("actor")
            _resolve_trusted_actor(
                body, ctx, actor_field="transition_actor", identity_field="transition_identity"
            )
            inc_actor = body["transition_actor"]
            inc_identity = body["transition_identity"]

            merged = dict(existing)
            for k, v in body.items():
                if v is not None:
                    merged[k] = v

            # Set transition audit fields explicitly
            merged["transition_actor"] = inc_actor
            merged["transition_identity"] = inc_identity
            merged["transition_source_command_id"] = inc_source_cmd

            # Preserve original fields and audit origin on transitions
            for field in ["runtime_id", "runtime_binding_id", "action_type", "target_artifact_id", "created_at", "initiated_at", "requested_at", "actor", "identity", "source_command_id"]:
                if field in existing and existing[field] not in (None, ""):
                    merged[field] = existing[field]
            body = merged
        else:
            _resolve_trusted_actor(body, ctx, actor_field="actor", identity_field="identity")

        body["updated_at"] = _utc_now()

        # Enforce required audit fields on final payload
        for field in ["status", "actor", "identity", "source_command_id", "runtime_id", "action_type"]:
            if not body.get(field):
                raise HTTPException(status_code=400, detail=f"Missing required audit field: {field}")

        # Enforce write authority for authority-gated statuses on BOTH create and
        # transition — a brand-new record can no longer walk straight in as
        # "approved" without an authority role, same as a transition can't.
        new_status = body.get("status")
        if new_status in _ROLLBACK_AUTHORITY_STATUSES:
            acting_role = body.get("transition_actor") if is_transition else body.get("actor")
            if acting_role not in _GOVERNANCE_AUTHORITY_ROLES:
                raise HTTPException(
                    status_code=403,
                    detail=f"Role '{acting_role}' is not authorized to set rollback status to '{new_status}'.",
                )

        rollback_store.put(body)

    log.info("Recorded rollback %s: %s", rollback_id, body)

    # Append audit event
    try:
        audit_store.append_event(
            event_type="rollback_state_changed" if is_transition else "rollback_created",
            decision_id=rollback_id,
            actor_id=body.get("transition_identity") or body.get("identity"),
            actor_role=body.get("transition_actor") or body.get("actor"),
            target_type="runtime_binding",
            target_id=body.get("runtime_binding_id") or body.get("runtime_id"),
            detail={
                "status": body.get("status"),
                "action_type": body.get("action_type"),
                "source_command_id": body.get("source_command_id"),
                "transition_source_command_id": body.get("transition_source_command_id"),
            }
        )
    except Exception as exc:
        log.warning("Audit write failed: %s", exc)

    return body


def _approval_principal(authorization: Optional[str]) -> AuthContext:
    """Strict approval admission; no synthesized actor, tenant or role."""
    import math
    env = {key: os.getenv(key.replace('PANTHEON_RUNTIME_', 'PANTHEON_GOVERNANCE_'), '')
           for key in _governance_auth_env()}
    env['PANTHEON_RUNTIME_AUTH_MODE'] = 'strict'
    env['PANTHEON_RUNTIME_DEFAULT_ROLE'] = '__missing_approval_role__'
    issuer = env.get('PANTHEON_RUNTIME_OIDC_ISSUER') or env.get('PANTHEON_RUNTIME_JWT_ISSUER')
    audience = env.get('PANTHEON_RUNTIME_OIDC_AUDIENCE') or env.get('PANTHEON_RUNTIME_JWT_AUDIENCE')
    if not issuer or not audience:
        raise HTTPException(503, 'Governance expected issuer and audience must be configured')
    try:
        ctx = validate_request_auth(authorization=authorization, mfa_header=None,
                                    required_roles=(), mfa_required=False, env=env,
                                    allow_shared_secret=True)
        claims = ctx.claims
        exp = claims.get('exp')
        if (ctx.token_kind != 'jwt' or not isinstance(claims.get('sub'), str)
                or not claims['sub'].strip() or ctx.actor_id != claims['sub']
                or not isinstance(claims.get('tenant_id'), str) or not claims['tenant_id'].strip()
                or not ctx.roles or "__missing_approval_role__" in ctx.roles or isinstance(exp, bool) or not isinstance(exp, (int, float))
                or not math.isfinite(exp) or exp <= datetime.now(timezone.utc).timestamp()):
            raise AuthError('AUTH_APPROVAL_CLAIMS_REQUIRED', 'Verified subject, tenant, roles and expiry required', 401)
        return ctx
    except AuthError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(401, 'Invalid approval claims') from exc


def _dev_paper_grant(ctx: AuthContext):
    """Dedicated dev paper principal admission; None for every other subject.

    The dedicated subject never reaches generic role handling: it is either
    admitted with its exact tenant/scope/role bundle or rejected here.
    """
    try:
        return resolve_dev_paper_grant(ctx)
    except PaperApprovalDenied as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


def _paper_registry_reader():
    """Exact Registry owner reader for the dev paper candidate recheck."""
    return configured_paper_registry_reader()


def _persona_paper_binding_verifier():
    """Capital + Runtime Manager owner readers for the paper-ladder lifecycle grant."""
    return configured_persona_paper_binding_verifier()


def _approval_reader(authorization: Optional[str]) -> AuthContext:
    ctx = _approval_principal(authorization)
    _dev_paper_grant(ctx)
    from services.governance.write_authority import WRITE_AUTHORITY_MATRIX
    roles = {role for values in WRITE_AUTHORITY_MATRIX.values() for role in values}
    if not ctx.roles.intersection(roles | {'approval_reader', 'approval_proposer', 'operator'}):
        raise HTTPException(403, 'Approval read role required')
    return ctx


def _tenant_approval(decision_id: str, ctx: AuthContext) -> ApprovalDecision:
    decision = store.get(decision_id)
    if decision is None or decision.tenant_id != ctx.claims['tenant_id']:
        raise HTTPException(404, 'Approval decision not found')
    return decision


# Explicit owner mapping: which approval target types are the adoption path of
# each consult-gated decision type. A veto is only ever matched or consumed by
# an approval of a mapped target type with the same id (and, when the panel
# bound one, the same version/candidate digest).
CONSULT_GATED_APPROVAL_TARGETS: Dict[str, frozenset] = {
    "trial_admission": frozenset({"registry_entry", "paper_canary_candidacy"}),
    "envelope_publication": frozenset({"allocation_policy", "registry_entry"}),
    "harness_patch": frozenset(
        {"persona_training_target", "evolution_proposal", "evolution_execute"}
    ),
}


def _consultation_veto_block(
    tenant_id: str, target_id: str, target_type: str = "",
    target_version: str = "", candidate_digest: str = "",
) -> Optional[Dict[str, Any]]:
    """Return a pending vetoed panel handoff bound to this exact approval."""

    for item in consultation_handoff_store.list_all():
        gate = item.get("gate") or {}
        op = item.get("operator_decision") or {}
        gated = item.get("gated_decision") or {}
        mapped = CONSULT_GATED_APPROVAL_TARGETS.get(str(gated.get("type") or ""), frozenset())
        bound_version = str(gated.get("target_version") or "")
        bound_digest = str(gated.get("candidate_digest") or "")
        if (
            item.get("tenant_id") == tenant_id
            and gated.get("id") == target_id
            and str(target_type) in mapped
            and (not bound_version or bound_version == str(target_version or ""))
            and (not bound_digest or bound_digest == str(candidate_digest or ""))
            and gate.get("operator_decision_required")
            and op.get("status") == "pending"
        ):
            return item
    return None


def _resolve_consultation_veto(
    handoff: Dict[str, Any], *, actor_id: str, decision_id: str, outcome: str
) -> None:
    """Durably record the human operator decision on a vetoed panel handoff."""

    resolved = {
        **handoff,
        "operator_decision": {
            **(handoff.get("operator_decision") or {}),
            "status": "decided",
            "decided_by": actor_id,
            "approval_decision_id": decision_id,
            "outcome": outcome,
            "decided_at": _utc_now(),
        },
    }
    consultation_handoff_store.compare_and_set(handoff, resolved)


# Endorsed-lesson conversions that need a human or committee decision. They are
# pure decision records: approving one never changes a gate, pool policy,
# execution, risk or capital limit by itself; the owning service applies it
# through its own route afterwards.
LESSON_RULE_TARGETS: Dict[str, str] = {
    "lesson_gate_check_proposal": "gate_check",
    "pool_policy_parameter_proposal": "pool_policy",
}
LESSON_RULE_SUBJECT_FIELDS = ("proposal_kind", "lesson_ids", "case_file_id", "proposal_digest")
TRADE_LESSON_CANDIDATE_TARGET = "trade_lesson_candidate"
TRADE_LESSON_ENDORSEMENT_PURPOSE = "trade_lesson_endorsement"
TOOL_CAPABILITY_REQUEST_TARGET = "tool_capability_request"


def tool_capability_request_proposal_errors(body: Any) -> List[str]:
    """Fail-closed shape check for Persona ToolCapabilityRequest governance proposals."""
    from services.governance import approval_targets
    target = str(getattr(body.target_type, "value", body.target_type))
    if target != TOOL_CAPABILITY_REQUEST_TARGET:
        return []
    errors: List[str] = []
    if not str(body.persona_id or "").strip():
        errors.append("persona_id is required")
    if str(getattr(body.risk_level, "value", body.risk_level)) not in ("medium", "high", "critical"):
        errors.append("risk_level must be medium, high, or critical so an automated gate cannot decide")
    if not str(body.proposal_content_digest or "").strip():
        errors.append("proposal_content_digest is required")
    subject = body.subject if isinstance(body.subject, dict) else {}
    errors.extend(approval_targets.subject_errors(body.target_type, {"subject": subject}))
    if subject.get("request_id") and str(subject.get("request_id")).strip() != body.target_id:
        errors.append("subject.request_id must match target_id")
    if subject.get("persona_id") and str(subject.get("persona_id")).strip() != str(body.persona_id or ""):
        errors.append("subject.persona_id must match persona_id")
    if (subject.get("content_digest")
            and str(subject.get("content_digest")).strip() != str(body.proposal_content_digest or "")):
        errors.append("subject.content_digest must match proposal_content_digest")
    if body.proposal_id is not None and body.proposal_id != body.target_id:
        errors.append("proposal_id must match target_id")
    return errors


def lesson_candidate_proposal_errors(body: Any) -> List[str]:
    """Fail-closed shape check for sensitive trade-lesson endorsement proposals."""
    target = str(getattr(body.target_type, "value", body.target_type))
    if target != TRADE_LESSON_CANDIDATE_TARGET:
        return []
    errors: List[str] = []
    if not str(body.persona_id or "").strip():
        errors.append("persona_id is required")
    if str(getattr(body.risk_level, "value", body.risk_level)) not in ("medium", "high", "critical"):
        errors.append("risk_level must be medium, high, or critical so an automated gate cannot decide")
    subject = body.subject or {}
    if subject:
        if subject.get("purpose") is not None and str(subject.get("purpose")).strip() != TRADE_LESSON_ENDORSEMENT_PURPOSE:
            errors.append(f"subject.purpose must be {TRADE_LESSON_ENDORSEMENT_PURPOSE}")
        if subject.get("lesson_candidate_id") is not None and str(subject.get("lesson_candidate_id")).strip() != body.target_id:
            errors.append("subject.lesson_candidate_id must match target_id")
        if subject.get("reflection_version") is not None and str(subject.get("reflection_version")).strip() != body.target_version:
            errors.append("subject.reflection_version must match target_version")
        if subject.get("persona_id") is not None and str(subject.get("persona_id")).strip() != str(body.persona_id or ""):
            errors.append("subject.persona_id must match persona_id")
    return errors


def lesson_rule_proposal_errors(body: Any) -> List[str]:
    """Fail-closed shape check for lesson-derived proposals (empty for other targets)."""
    target = str(getattr(body.target_type, "value", body.target_type))
    if target not in LESSON_RULE_TARGETS:
        return []
    subject = body.subject or {}
    errors = [f"subject.{name} is required" for name in LESSON_RULE_SUBJECT_FIELDS
              if not str(subject.get(name) or "").strip()]
    if subject.get("proposal_kind") and subject["proposal_kind"] != LESSON_RULE_TARGETS[target]:
        errors.append(f"subject.proposal_kind must be {LESSON_RULE_TARGETS[target]}")
    if str(getattr(body.risk_level, "value", body.risk_level)) not in ("high", "critical"):
        errors.append("risk_level must be high or critical so an automated gate cannot decide")
    if not str(body.persona_id or "").strip():
        errors.append("persona_id is required")
    return errors


def _approval_command(operation, decision_id, body, authorization, idempotency_key):
    from services.governance.pg_store import ApprovalCommandConflict, ApprovalCommandNotFound
    ctx = _approval_principal(authorization)
    grant = _dev_paper_grant(ctx)
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise HTTPException(422, 'Idempotency-Key required')
    declared_role = getattr(body, 'actor_role', None)
    role = declared_role.value if declared_role else 'approval_proposer'
    if operation == 'propose':
        from services.governance.write_authority import WRITE_AUTHORITY_MATRIX
        allowed = {'approval_proposer', 'operator'} | {r for rs in WRITE_AUTHORITY_MATRIX.values() for r in rs}
        if not ctx.roles.intersection(allowed):
            raise HTTPException(403, 'Approval propose role required')
        if body.tenant_id != ctx.claims['tenant_id'] or body.owner_user_id != ctx.actor_id:
            raise HTTPException(403, 'Proposal owner and tenant must match verified principal')
        if body.expected_version != 0:
            raise HTTPException(409, 'Proposal expected_version must be zero')
        rule_errors = (
            lesson_rule_proposal_errors(body)
            + lesson_candidate_proposal_errors(body)
            + tool_capability_request_proposal_errors(body)
        )
        if rule_errors:
            raise HTTPException(422, '; '.join(rule_errors))
    elif role not in ctx.roles or body.actor_id != ctx.actor_id:
        raise HTTPException(403, 'Body actor and role must match verified principal')
    if operation == 'close_superseded' and (grant is None or role != 'automated_gate'):
        raise HTTPException(403, 'Only the paper automated gate may close a superseded proposal')
    now = datetime.now(timezone.utc)
    if grant is not None:
        if operation == 'revoke':
            raise HTTPException(403, 'Dev paper principal may not revoke decisions')
        if operation == 'propose':
            try:
                validate_paper_proposal(body.model_dump(mode='json'), grant=grant, now=now)
            except PaperApprovalDenied as exc:
                raise HTTPException(exc.status_code, str(exc)) from exc
    command = {
        # The close shares the review audit/receipt shape (state change, actor = the gate); `close_superseded`
        # keeps its command identity distinct from a review.
        'operation': 'review' if operation == 'close_superseded' else operation,
        **({'close_superseded': True} if operation == 'close_superseded' else {}),
        'decision_id': decision_id,
        'tenant_id': ctx.claims['tenant_id'], 'actor_id': ctx.actor_id, 'actor_role': role,
        'expected_version': body.expected_version, 'idempotency_key': idempotency_key,
        'body': body.model_dump(mode='json'),
    }
    if grant is not None:
        # The owner-stamped scope is part of the command identity, so a replay
        # under a different scope can never match the original receipt.
        command['authorization_scope'] = grant.authorization_scope
    vetoed_handoff: List[Dict[str, Any]] = []

    def mutate(decision):
        lifecycle_evidence = None
        if operation == 'propose':
            if decision is not None:
                raise ApprovalCommandConflict('Approval decision already exists')
            fields = body.model_dump(mode='json', exclude={'expected_version', 'decision_id'})
            proposed = ApprovalDecision.create_proposed(
                decision_id=decision_id,
                authorization_scope=grant.authorization_scope if grant is not None else None,
                **fields,
            )
            errors = proposed.validate()
            if errors:
                raise ValueError('; '.join(errors))
            return proposed
        if decision is None:
            raise ApprovalCommandNotFound('Approval decision not found')
        if operation == 'close_superseded':
            # Close-only authority: every precondition is read from Governance's own records here.
            current = decision.to_dict()
            evidence = require_superseded_risk_policy_close(
                current, grant=grant, now=now,
                pool_decisions=[d.to_dict() for d in store.list_all(
                    tenant_id=ctx.claims['tenant_id'], target_type=RISK_POLICY_TARGET, target_id=decision.target_id)])
            decision.superseded_by = evidence['superseded_by']
            decision.decision_state = DecisionState.SUPERSEDED
            decision.rationale = evidence['reason']
            decision.actor_role = ActorRole.AUTOMATED_GATE
            decision.actor_id = ctx.actor_id
            decision.authorization_scope = grant.authorization_scope
            errors = decision.validate()
            if errors:
                raise ValueError('; '.join(errors))
            return decision
        if grant is not None:
            # Owner reads run inside the CAS mutate callback: after auth/claim
            # admission and after the durable replay short-circuit, so an
            # original receipt is replayed exactly while a fresh transition
            # always rechecks the actual candidate.
            current = decision.to_dict()
            if is_persona_lifecycle_decision(current):
                # Paper-ladder persona lifecycle widening (operator decision
                # 2026-11-15): proposer, transition and owner-verified paper
                # bindings are rechecked on every review/decide.
                lifecycle_evidence = require_paper_lifecycle_decision(
                    current, grant=grant, now=now, binding_verifier=_persona_paper_binding_verifier())
                # The dedicated subject never holds an unscoped decision: stamp
                # the exact grant scope on the lifecycle decision it acts on.
                decision.authorization_scope = grant.authorization_scope
                if operation == 'decide':
                    validate_paper_decide_body(body.model_dump(mode='json'), decision=current, now=now)
            elif is_risk_policy_decision(current, grant) and grant.risk_policy is not None:
                # Pool risk-policy widening (operator decision P-4): identity is rechecked on every
                # review/decide; approval additionally needs the policy inside the outer bounds, so an
                # out-of-bounds candidate can only be rejected, with the named failing field.
                lifecycle_evidence = require_paper_risk_policy_decision(current, grant=grant, now=now)
                decision.authorization_scope = grant.authorization_scope
                if operation == 'decide':
                    validate_paper_decide_body(body.model_dump(mode='json'), decision=current, now=now)
                    if str(getattr(body.outcome, 'value', body.outcome)) == 'approved':
                        failure = risk_policy_candidate_failure(current)
                        if failure is not None:
                            raise PaperApprovalDenied('Paper risk policy outside bounds or unverified: ' + failure, 422)
            else:
                require_paper_owned_decision(current, grant=grant, now=now)
                widening = grant.card_admission
                if (widening is not None and current.get('owner_user_id') == widening.proposer_subject
                        and current.get('owner_user_id') != grant.subject):
                    # Card admission widening (design 6A): the research-owned decision is admitted by the
                    # widened grant content only; stamp the exact grant scope as for the lifecycle target.
                    decision.authorization_scope = grant.authorization_scope
                    lifecycle_evidence = require_card_admission_decision(current, grant=grant, now=now)
                if operation == 'decide':
                    validate_paper_decide_body(body.model_dump(mode='json'), decision=current, now=now)
                verify_paper_candidate_for_decision(current, reader=_paper_registry_reader())
        if operation == 'decide' and str(getattr(body.outcome, 'value', body.outcome)) in (
                'approved', 'approved_with_conditions'):
            veto_block = _consultation_veto_block(
                ctx.claims['tenant_id'], decision.target_id,
                str(getattr(decision.target_type, 'value', decision.target_type)),
                str(getattr(decision, 'target_version', '') or ''),
                str(getattr(decision, 'candidate_digest', '') or ''))
            if veto_block is not None:
                if role == 'automated_gate' or 'operator' not in ctx.roles:
                    raise ApprovalCommandConflict(
                        'risk persona opposed in consultation panel '
                        + str(veto_block.get('handoff_id'))
                        + '; adoption refused, human operator decision required')
                vetoed_handoff.append(veto_block)
        if operation == 'decide' and decision.decision_state == DecisionState.PROPOSED:
            decision.accept_review(actor_role=role, actor_id=ctx.actor_id)
        if operation == 'review':
            decision.accept_review(actor_role=role, actor_id=ctx.actor_id)
        elif operation == 'revoke':
            decision.revoke(actor_role=role, actor_id=ctx.actor_id)
        else:
            from services.governance import approval_targets
            fields = body.model_dump(
                mode='json',
                exclude={'expected_version', 'actor_role', 'actor_id', 'evidence_refs', 'grant_scope'},
            )
            refs = [EvidenceRef(**ref.model_dump()) for ref in (body.evidence_refs or [])]
            if lifecycle_evidence is not None:
                # The decision record carries the grant id and verified bindings.
                refs.append(EvidenceRef(
                    ref_type='audit_log_entry', ref_id=lifecycle_evidence['grant_id'],
                    note=json.dumps(lifecycle_evidence, sort_keys=True, separators=(',', ':'))))
            target_str = str(getattr(decision.target_type, 'value', decision.target_type))
            outcome_str = str(getattr(body.outcome, 'value', body.outcome))
            if body.grant_scope is not None and target_str != TOOL_CAPABILITY_REQUEST_TARGET:
                raise ValueError('grant_scope is only supported for tool_capability_request')
            if target_str == TOOL_CAPABILITY_REQUEST_TARGET and outcome_str in ('approved', 'approved_with_conditions'):
                is_tool_revoke = (
                    isinstance(body.grant_scope, dict)
                    and str(body.grant_scope.get('decision_kind') or '').strip() == 'tool_revoke'
                )
                effective_exp = body.expires_at or decision.expires_at
                if not is_tool_revoke and not effective_exp:
                    raise ValueError('tool_capability_request approval requires expires_at')
                if effective_exp:
                    try:
                        exp_instant = approval_targets.parse_expiry(effective_exp)
                    except ValueError as exc:
                        raise ValueError('tool_capability_request expires_at must be a valid timezone-aware timestamp') from exc
                    if exp_instant <= now:
                        raise ValueError('tool_capability_request expires_at must be in the future')
                if body.grant_scope is None:
                    raise ValueError('tool_capability_request approval requires grant_scope')
                scope_errs = approval_targets.grant_scope_errors(
                    body.grant_scope,
                    subject=approval_targets.subject_of(decision.metadata),
                    tenant_id=decision.tenant_id,
                    persona_id=decision.persona_id,
                    target_id=decision.target_id,
                    target_version=decision.target_version,
                    content_digest=decision.proposal_content_digest,
                )
                if scope_errs:
                    raise ValueError('; '.join(scope_errs))
                decision.metadata = {
                    **(decision.metadata or {}),
                    'grant_scope': json.loads(json.dumps(body.grant_scope)),
                }
            decision.decide(actor_role=role, actor_id=ctx.actor_id, evidence_refs=refs or None, **fields)
        errors = decision.validate()
        if errors:
            raise ValueError('; '.join(errors))
        return decision
    if not hasattr(store, 'execute_command'):
        raise HTTPException(503, 'Approval commands require PostgreSQL decision and audit stores')
    try:
        result = store.execute_command(command=command, mutate=mutate, audit_store=audit_store)
        if vetoed_handoff:
            _resolve_consultation_veto(
                vetoed_handoff[-1], actor_id=ctx.actor_id, decision_id=decision_id,
                outcome=str(getattr(body.outcome, 'value', body.outcome)))
        return ApprovalDecisionResponse(**result)
    except ApprovalCommandNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except ApprovalCommandConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except PaperApprovalDenied as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    except PaperCandidateUnavailable as exc:
        raise HTTPException(503, 'Candidate or binding owner read unavailable') from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        # No database text or credentials in API response/logs.
        raise HTTPException(503, 'Approval transaction unavailable') from exc


# ---------------------------------------------------------------------------
# Routes — proposals
# ---------------------------------------------------------------------------

@app.post(
    "/api/governance/approvals",
    response_model=ApprovalDecisionResponse,
    status_code=201,
    summary="Propose a new ApprovalDecision",
)
def propose_approval(body: ProposeApprovalRequest,
                     authorization: Optional[str] = Header(None),
                     idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")) -> ApprovalDecisionResponse:
    # Deterministic generated ID permits response-loss replay without knowing the ID.
    ctx = _approval_principal(authorization)
    identity = json.dumps([ctx.claims['tenant_id'], ctx.actor_id, idempotency_key])
    decision_id = body.decision_id or 'apv-' + hashlib.sha256(identity.encode()).hexdigest()
    return _approval_command('propose', decision_id, body, authorization, idempotency_key)


# ---------------------------------------------------------------------------
# Routes — list / lookup
# ---------------------------------------------------------------------------

@app.get(
    "/api/governance/approvals/latest-approved",
    response_model=Optional[ApprovalDecisionResponse],
    summary="Latest approved decision for a target",
)
def get_latest_approved(
    target_type: str = Query(..., description="TargetType value"),
    target_id: str  = Query(..., description="Target artifact / object ID"),
    authorization: Optional[str] = Header(None),
) -> Optional[ApprovalDecisionResponse]:
    """Return the most recent *decided* + *approved* decision for a target.

    Returns null (HTTP 200 with null body) when no approved decision exists.

    Used by deployment planner, runtime manager, and evolution controller to
    verify canonical approval before proceeding.
    """
    ctx = _approval_reader(authorization)
    from services.governance.approval_authority import ApprovalEvidence, ApprovalInvalid
    candidates = []
    for decision in store.find_by_target(target_type, target_id):
        if decision.tenant_id != ctx.claims['tenant_id']:
            continue
        try:
            ApprovalEvidence.model_validate(decision.to_dict()).require_valid()
        except (ValueError, ApprovalInvalid):
            continue
        candidates.append(decision)
    return _to_response(max(candidates, key=lambda d: d.decided_at)) if candidates else None


_LIST_APPROVALS_MAX_LIMIT = 500
_LIST_APPROVALS_MAX_TARGETS = 256


def _parse_multi_query(values: Optional[Any], *, allow_csv: bool = True) -> Optional[List[str]]:
    if values is None:
        return None
    raw_items = [values] if isinstance(values, str) else list(values)
    parsed: List[str] = []
    seen: set[str] = set()
    for item in raw_items:
        parts = str(item).split(",") if allow_csv else [str(item)]
        for part in parts:
            clean = part.strip()
            if clean and clean not in seen:
                seen.add(clean)
                parsed.append(clean)
    return parsed


def _parse_target_refs(values: Optional[Any]) -> Optional[List[tuple[str, str]]]:
    raw_refs = _parse_multi_query(values, allow_csv=False)
    if raw_refs is None:
        return None
    if len(raw_refs) > _LIST_APPROVALS_MAX_TARGETS:
        raise HTTPException(
            status_code=422,
            detail=f"target_ref filter exceeds maximum of {_LIST_APPROVALS_MAX_TARGETS} entries",
        )
    parsed: List[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for entry in raw_refs:
        if "@" not in entry:
            raise HTTPException(
                status_code=422,
                detail="Invalid target_ref; expected <target_id>@<target_version>",
            )
        tid, tver = entry.rsplit("@", 1)
        tid = tid.strip()
        tver = tver.strip()
        if not tid or not tver:
            raise HTTPException(
                status_code=422,
                detail="Invalid target_ref; expected <target_id>@<target_version>",
            )
        pair = (tid, tver)
        if pair not in seen:
            seen.add(pair)
            parsed.append(pair)
    return parsed


def _list_approvals_postgres_bounded(
    pg_store: Any,
    *,
    tenant_id: str,
    decision_states: Optional[List[str]],
    decision_ids: Optional[List[str]],
    target_type: Optional[str],
    target_ids: Optional[List[str]],
    target_versions: Optional[List[str]],
    target_refs: Optional[List[tuple[str, str]]],
    persona_id: Optional[str],
    risk_level: Optional[str],
    limit: Optional[int],
) -> tuple[List[ApprovalDecision], bool]:
    records = pg_store._records
    clauses: List[str] = [
        "coalesce(nullif(btrim(payload->>'tenant_id'), ''), 'pantheon-system') = %s"
    ]
    params: List[Any] = [str(tenant_id)]
    if decision_states is not None:
        if not decision_states:
            return [], False
        clauses.append("coalesce(payload->>'decision_state', '') = ANY(%s)")
        params.append(decision_states)
    if decision_ids is not None:
        if not decision_ids:
            return [], False
        clauses.append("coalesce(payload->>'decision_id', record_id) = ANY(%s)")
        params.append(decision_ids)
    if target_type:
        clauses.append("coalesce(payload->>'target_type', '') = %s")
        params.append(str(target_type))
    if target_ids is not None:
        if not target_ids:
            return [], False
        clauses.append("coalesce(payload->>'target_id', '') = ANY(%s)")
        params.append(target_ids)
    if target_versions is not None:
        if not target_versions:
            return [], False
        clauses.append("coalesce(payload->>'target_version', '') = ANY(%s)")
        params.append(target_versions)
    if target_refs is not None:
        if not target_refs:
            return [], False
        pair_keys = [f"{tid}\x1f{tver}" for tid, tver in target_refs]
        clauses.append(
            "concat_ws(chr(31), coalesce(payload->>'target_id', ''), coalesce(payload->>'target_version', '')) = ANY(%s)"
        )
        params.append(pair_keys)
    if persona_id:
        clauses.append("coalesce(payload->>'persona_id', '') = %s")
        params.append(str(persona_id))
    if risk_level:
        clauses.append("coalesce(payload->>'risk_level', '') = %s")
        params.append(str(risk_level))

    where_sql = " AND ".join(clauses)
    limit_sql = ""
    if limit is not None:
        limit_sql = " LIMIT %s"
        params.append(int(limit) + 1)
    sql = (
        "SELECT payload FROM ("
        "SELECT record_id, updated_at, "
        "CASE WHEN jsonb_typeof(u) = 'array' THEN "
        "(CASE WHEN jsonb_typeof(payload) = 'string' THEN (payload #>> '{}')::jsonb ELSE u END) "
        "ELSE u END AS payload "
        f"FROM (SELECT record_id, updated_at, payload, payload || '{{}}'::jsonb AS u FROM {records.table}) AS raw"
        ") AS rows "
        f"WHERE jsonb_typeof(payload) = 'object' AND {where_sql} "
        "ORDER BY coalesce(payload->>'created_at', '') DESC, updated_at DESC"
        f"{limit_sql}"
    )
    with records.transaction() as conn:
        cursor = conn.execute(sql, params)
        rows = cursor.fetchall()
    truncated = limit is not None and len(rows) > limit
    kept = rows[:limit] if limit is not None else rows
    decisions: List[ApprovalDecision] = []
    for row in kept:
        raw_payload = row[0] if isinstance(row, tuple) else row["payload"]
        decoded = records._decode_payload(raw_payload)
        if decoded is not None:
            decisions.append(ApprovalDecision.from_dict(decoded))
    return decisions, truncated


@app.get(
    "/api/governance/approvals",
    response_model=List[ApprovalDecisionResponse],
    summary="List approval decisions",
)
def list_approvals(
    response: Response,
    target_type:    Optional[str] = Query(None),
    target_id:      Optional[List[str]] = Query(None),
    target_version: Optional[List[str]] = Query(None),
    target_ref:     Optional[List[str]] = Query(None),
    persona_id:     Optional[str] = Query(None),
    decision_state: Optional[str] = Query(None),
    decision_id:    Optional[str] = Query(None),
    risk_level:     Optional[str] = Query(None),
    limit:          Optional[int] = Query(None, ge=1, le=_LIST_APPROVALS_MAX_LIMIT),
    authorization: Optional[str] = Header(None),
) -> List[ApprovalDecisionResponse]:
    """List decisions with optional exact-target, persona, and row-cap filters. Most-recent first."""
    ctx = _approval_reader(authorization)
    tenant_id = ctx.claims["tenant_id"]
    parsed_states: Optional[List[str]] = _parse_multi_query(decision_state, allow_csv=True)
    parsed_ids: Optional[List[str]] = _parse_multi_query(decision_id, allow_csv=True)
    parsed_target_ids: Optional[List[str]] = _parse_multi_query(target_id, allow_csv=True)
    parsed_target_versions: Optional[List[str]] = _parse_multi_query(target_version, allow_csv=True)
    parsed_target_refs: Optional[List[tuple[str, str]]] = _parse_target_refs(target_ref)
    if parsed_target_ids is not None and len(parsed_target_ids) > _LIST_APPROVALS_MAX_TARGETS:
        raise HTTPException(
            status_code=422,
            detail=f"target_id filter exceeds maximum of {_LIST_APPROVALS_MAX_TARGETS} entries",
        )
    if parsed_target_versions is not None and len(parsed_target_versions) > _LIST_APPROVALS_MAX_TARGETS:
        raise HTTPException(
            status_code=422,
            detail=f"target_version filter exceeds maximum of {_LIST_APPROVALS_MAX_TARGETS} entries",
        )
    clean_persona_id = persona_id.strip() if isinstance(persona_id, str) and persona_id.strip() else None

    def _match_str(val, expected: str) -> bool:
        return val == expected or (hasattr(val, "value") and val.value == expected)

    truncated = False
    if hasattr(store, "_records") and hasattr(store._records, "transaction"):
        decisions, truncated = _list_approvals_postgres_bounded(
            store,
            tenant_id=tenant_id,
            decision_states=parsed_states,
            decision_ids=parsed_ids,
            target_type=target_type or None,
            target_ids=parsed_target_ids,
            target_versions=parsed_target_versions,
            target_refs=parsed_target_refs,
            persona_id=clean_persona_id,
            risk_level=risk_level or None,
            limit=limit,
        )
    else:
        single_target_id = (
            parsed_target_ids[0]
            if parsed_target_ids is not None and len(parsed_target_ids) == 1
            else None
        )
        try:
            decisions = store.list_all(
                tenant_id=tenant_id,
                decision_states=parsed_states,
                decision_ids=parsed_ids,
                target_type=target_type or None,
                target_id=single_target_id,
                target_ids=parsed_target_ids,
                target_versions=parsed_target_versions,
                target_refs=parsed_target_refs,
                persona_id=clean_persona_id,
                risk_level=risk_level or None,
            )
        except TypeError:
            decisions = [d for d in store.list_all() if d.tenant_id == tenant_id]
            if target_type:
                decisions = [d for d in decisions if _match_str(d.target_type, target_type)]
            if parsed_target_ids is not None:
                tid_set = set(parsed_target_ids)
                decisions = [d for d in decisions if d.target_id in tid_set]
            if parsed_target_versions is not None:
                tver_set = set(parsed_target_versions)
                decisions = [d for d in decisions if str(d.target_version or "") in tver_set]
            if parsed_target_refs is not None:
                tref_set = set(parsed_target_refs)
                decisions = [
                    d for d in decisions
                    if (str(d.target_id or ""), str(d.target_version or "")) in tref_set
                ]
            if clean_persona_id:
                decisions = [d for d in decisions if str(d.persona_id or "") == clean_persona_id]
            if parsed_states is not None:
                decisions = [d for d in decisions if any(_match_str(d.decision_state, s) for s in parsed_states)]
            if parsed_ids is not None:
                id_set = set(parsed_ids)
                decisions = [d for d in decisions if d.decision_id in id_set]
            if risk_level:
                decisions = [d for d in decisions if _match_str(d.risk_level, risk_level)]
        decisions.sort(key=lambda d: d.created_at, reverse=True)
        if limit is not None:
            truncated = len(decisions) > limit
            decisions = decisions[:limit]

    if limit is not None:
        response.headers["X-Pantheon-Approvals-Truncated"] = "true" if truncated else "false"
        response.headers["X-Pantheon-Approvals-Limit"] = str(limit)
    return [_to_response(d) for d in decisions]


@app.get(
    "/api/governance/approvals/{decision_id}",
    response_model=ApprovalDecisionResponse,
    summary="Get a single approval decision",
)
def get_approval(decision_id: str, authorization: Optional[str] = Header(None)) -> ApprovalDecisionResponse:
    return _to_response(_tenant_approval(decision_id, _approval_reader(authorization)))


# ---------------------------------------------------------------------------
# Routes — lifecycle transitions
# ---------------------------------------------------------------------------

@app.post(
    "/api/governance/approvals/{decision_id}/review",
    response_model=ApprovalDecisionResponse,
    summary="Accept review (proposed → under_review)",
)
def accept_review(decision_id: str, body: AcceptReviewRequest,
                 authorization: Optional[str] = Header(None),
                 idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")) -> ApprovalDecisionResponse:
    return _approval_command('review', decision_id, body, authorization, idempotency_key)



@app.post(
    "/api/governance/approvals/{decision_id}/decide",
    response_model=ApprovalDecisionResponse,
    summary="Record outcome (under_review → decided)",
)
def record_decision(decision_id: str, body: DecideRequest,
                 authorization: Optional[str] = Header(None),
                 idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")) -> ApprovalDecisionResponse:
    return _approval_command('decide', decision_id, body, authorization, idempotency_key)



class CloseSupersededRequest(BaseModel):
    """Close-only command: the superseding decision and the reason are derived by Governance, never supplied."""
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=0)
    actor_role: ActorRole
    actor_id: str


@app.post(
    "/api/governance/approvals/{decision_id}/close-superseded",
    response_model=ApprovalDecisionResponse,
    summary="Close a paper risk-policy proposal superseded by the pool's bound gate-approved policy",
)
def close_superseded_proposal(decision_id: str, body: CloseSupersededRequest,
                 authorization: Optional[str] = Header(None),
                 idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")) -> ApprovalDecisionResponse:
    return _approval_command('close_superseded', decision_id, body, authorization, idempotency_key)


@app.post(
    "/api/governance/approvals/{decision_id}/revoke",
    response_model=ApprovalDecisionResponse,
    summary="Revoke a decided decision",
)
def revoke_decision(decision_id: str, body: RevokeRequest,
                 authorization: Optional[str] = Header(None),
                 idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")) -> ApprovalDecisionResponse:
    return _approval_command('revoke', decision_id, body, authorization, idempotency_key)



# ---------------------------------------------------------------------------
# Routes — write-authority matrix
# ---------------------------------------------------------------------------

@app.get(
    "/api/governance/write-authority",
    response_model=WriteAuthorityResponse,
    summary="Write-authority matrix",
)
def get_write_authority() -> WriteAuthorityResponse:
    """Return the canonical write-authority matrix.

    Specifies which actor roles may write an ApprovalDecision at each risk
    level.  Callers can consult this before submitting a decision to verify
    they hold a permitted role.
    """
    return WriteAuthorityResponse(
        matrix=[WriteAuthorityEntry(**entry) for entry in matrix_as_list()],
        description=(
            "Risk-level → authorized_roles: only these roles may record "
            "an ApprovalDecision at the given risk level.  "
            "revoke_roles may revoke any decided decision."
        ),
    )


# ---------------------------------------------------------------------------
# Routes — AuthZ check
# ---------------------------------------------------------------------------

@app.post(
    "/api/governance/authz/check",
    response_model=AuthzCheckResponse,
    summary="Evaluate a narrow service authorization request",
)
def check_authz(body: AuthzCheckRequest) -> AuthzCheckResponse:
    """Return allow/deny for service-to-service policy checks.

    The first consumer is memory retrieval. Unsupported actions deny instead
    of falling back to implicit allow.
    """
    decision = evaluate_authz_request(
        action=body.action,
        actor_id=body.actor_id,
        actor_roles=body.actor_roles,
        resource=body.resource,
        context=body.context,
    )
    return AuthzCheckResponse(
        allowed=bool(decision.get("allowed")),
        reason=str(decision.get("reason") or "unknown"),
        policy_version="governance-authz.v1",
    )


# ---------------------------------------------------------------------------
# Routes — audit log read path
# ---------------------------------------------------------------------------

@app.get(
    "/api/governance/audit",
    summary="Audit log read path",
)
def get_audit_events(
    decision_id: Optional[str] = Query(None, description="Filter by decision_id"),
    limit:       int           = Query(100, ge=1, le=1000),
) -> List[Dict[str, Any]]:
    """Return recent audit events from the governance audit log.

    Events are returned most-recent first.  Filter by decision_id to trace a
    single approval object through its lifecycle.
    """
    return audit_store.list_events(decision_id=decision_id, limit=limit)


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@app.get("/health", summary="Liveness probe")
def health() -> Dict[str, str]:
    return {"status": "ok", "service": "governance"}
