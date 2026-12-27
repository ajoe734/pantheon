"""
services/postmortems — Postmortem Evidence Service (BP5-SVC-011)

Deployable FastAPI service that exposes the canonical Postmortem CRUD and
evidence-linkage read path.  Uses the INC-001 backbone (services/incident/)
as its domain layer.

This service is the authoritative HTTP surface for postmortem records.  All
governance and evolution flows that need to create or query postmortems must
go through these endpoints.

Route summary
-------------
POST  /api/postmortems
    Create a new Postmortem for an IncidentCase.
    Body: CreatePostmortemRequest.
    Enforces referential integrity: the referenced incident_id must exist.
    Returns 201 on success, 422 on validation failure, 409 if already exists.

POST  /api/postmortems/consume-resolved-incident
    Consume a resolved IncidentCase event and create or refresh an idempotent
    Postmortem draft. Returns 201 on first draft, 200 on duplicate/update.

GET   /api/postmortems
    List postmortems.  Optional query params:
      incident_id  — filter by IncidentCase
      binding_id   — filter by RuntimeBinding
      status       — filter by status (draft | review | approved | published)

GET   /api/postmortems/{postmortem_id}
    Get a single Postmortem.

POST  /api/postmortems/{postmortem_id}/status
    Transition postmortem status one step: draft -> review -> approved -> published.
    Body: UpdatePostmortemStatusRequest.
    Requires a signed Bearer token with a tenant claim plus X-Tenant-Id, also when
    POSTMORTEMS_READ_AUTH=legacy_anonymous. draft->review needs a submit role,
    approve and publish need a review role. The actor is taken from the token.
    published_at is auto-set when transitioning to published.

POST  /api/postmortems/{postmortem_id}/link-evolution-decision
    Set linked_evolution_decision_id (called by evolution controller, EVO-003).
    Body: LinkEvolutionDecisionRequest.

GET   /api/incidents/{incident_id}/postmortem
    Convenience read: find the postmortem for an incident (at most one).

GET   /__health__
    Liveness probe.

Environment variables
---------------------
POSTMORTEMS_DATA_DIR
    Directory for the shared on-disk incident+postmortem store.
    Defaults to /tmp/pantheon/incidents (shared with incident service in
    single-process mode; in production each service has its own Postgres schema).

PORT
    HTTP listen port (default 8091).

Referential integrity
---------------------
create_postmortem() requires the referenced incident_id to exist in the store.
All propagated evidence fields (binding_id, deployment_stage, …) must exactly
match the referenced IncidentCase.
"""
from __future__ import annotations

import dataclasses
import logging
import os
import secrets
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from services.deployment.auth import (
    AUTHENTICATED_SERVICE_ROLES, AuthenticatedTenant, AuthError, TenantBoundaryError,
    authenticate_tenant, claimed_tenants, service_auth_env,
)
from services.runtime_auth_inbound import validate_request_auth
from services.foundation.health import register_fastapi_health_routes
from services.foundation.persistence_posture import require_persistence_posture
import asyncio
from services.foundation import (
    EventEnvelope,
    OutboxRecord,
    TraceContext,
    EnvironmentScope,
    EnvironmentName,
)
from services.foundation.reliable_delivery import (
    ReliableInboxStore,
    ReliableOutboxRecord,
    ReliableOutboxStore,
    reconcile_prepared,
)
from services.foundation.serialization import sha256_checksum

# ---------------------------------------------------------------------------
# Bootstrap domain layer
# ---------------------------------------------------------------------------
_INC_DIR = Path(__file__).resolve().parent.parent / "incident"
if str(_INC_DIR.parent) not in sys.path:
    sys.path.insert(0, str(_INC_DIR.parent))

try:
    from services.incident.incident import (  # type: ignore
        IncidentCase,
        IncidentConcurrencyError,
        IncidentError,
        IncidentStore,
        Postmortem,
        PostmortemStatus,
        PostmortemTransitionError,
        check_postmortem_transition,
        is_infrastructure_health_incident,
        is_infrastructure_postmortem,
        is_monitor_agent_finding_incident,
        validate_postmortem,
    )
    from services.incident.pg_store import build_incident_store  # type: ignore
except ImportError:
    from incident.incident import (  # type: ignore
        IncidentCase,
        IncidentConcurrencyError,
        IncidentError,
        IncidentStore,
        Postmortem,
        PostmortemStatus,
        PostmortemTransitionError,
        check_postmortem_transition,
        is_infrastructure_health_incident,
        is_infrastructure_postmortem,
        is_monitor_agent_finding_incident,
        validate_postmortem,
    )
    from incident.pg_store import build_incident_store  # type: ignore

try:
    from .models import (
        CreatePostmortemRequest,
        LinkEvolutionDecisionRequest,
        OperatorPostmortemPayload,
        PostmortemResponse,
        UpdatePostmortemStatusRequest,
    )
    from .consumer import (
        PostmortemDraftConsumerError,
        PostmortemDraftConsumerRetryableError,
        ResolvedIncidentPostmortemDraftConsumer,
        postmortem_id_for_incident,
    )
except ImportError:
    from models import (  # type: ignore
        CreatePostmortemRequest,
        LinkEvolutionDecisionRequest,
        OperatorPostmortemPayload,
        PostmortemResponse,
        UpdatePostmortemStatusRequest,
    )
    from consumer import (  # type: ignore
        PostmortemDraftConsumerError,
        PostmortemDraftConsumerRetryableError,
        ResolvedIncidentPostmortemDraftConsumer,
        postmortem_id_for_incident,
    )

try:
    from services.incident.reference_validation import (  # type: ignore
        CanonicalReferenceError,
        CanonicalReferenceValidator,
    )
except ImportError:
    from incident.reference_validation import (  # type: ignore
        CanonicalReferenceError,
        CanonicalReferenceValidator,
    )

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration & store bootstrap
# ---------------------------------------------------------------------------

DATA_DIR = os.getenv("POSTMORTEMS_DATA_DIR", os.getenv("INCIDENTS_DATA_DIR", "/tmp/pantheon/incidents"))
os.makedirs(DATA_DIR, exist_ok=True)
STORE_PATH = Path(DATA_DIR) / "incidents.json"
STORE_BACKEND = (os.getenv("POSTMORTEM_STORE_BACKEND") or os.getenv("INCIDENT_STORE_BACKEND", "json")).strip().lower() or "json"
PERSISTENCE_POSTURE = require_persistence_posture("postmortems")

# Shared IncidentStore — postmortem service uses the same backing store so that
# referential integrity (postmortem references incident) is enforced in-process.
# In production, both services connect to the shared Pantheon incidents DB schema.
store: IncidentStore = build_incident_store(STORE_PATH)

OUTBOX_BACKEND = (os.getenv("POSTMORTEM_STORE_BACKEND") or os.getenv("INCIDENT_STORE_BACKEND", "json")).strip().lower()
OUTBOX_DSN = os.getenv("POSTMORTEM_STORE_DSN") or os.getenv("INCIDENT_STORE_DSN") or os.getenv("DATABASE_URL")
outbox_store = ReliableOutboxStore(
    backend=OUTBOX_BACKEND,
    dsn=OUTBOX_DSN,
    table_name="incident.postmortems_outbox",
    json_path=Path(DATA_DIR) / "postmortems_outbox.json",
    owner_service="postmortem-svc",
)
inbox_store = ReliableInboxStore(
    backend=OUTBOX_BACKEND,
    dsn=OUTBOX_DSN,
    table_name="incident.postmortems_inbox",
    json_path=Path(DATA_DIR) / "postmortems_inbox.json",
    owner_service="postmortem-svc",
    consumer_name="postmortem-resolved-incident-consumer",
)
reference_validator = CanonicalReferenceValidator()

# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Pantheon Postmortem Evidence Service",
    version="0.1.0",
    description=(
        "Canonical Postmortem evidence service (BP5-SVC-011).  "
        "All governance and evolution flows cite this service as the single "
        "postmortem evidence surface.  Referential integrity against "
        "IncidentCase is enforced at write time."
    ),
)
register_fastapi_health_routes(
    app,
    "postmortems",
    dependencies=lambda: {
        "persistence": PERSISTENCE_POSTURE.to_dict(),
        "incidents": {"status": "ok", "store_path": str(STORE_PATH)},
    },
    metrics=lambda: {"postmortem_count": len(store.list_postmortems())},
    details=lambda: {
        "data_dir": DATA_DIR,
        "store_path": str(STORE_PATH),
        "store_backend": STORE_BACKEND,
        "persistence_posture": PERSISTENCE_POSTURE.to_dict(),
    },
)

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _utc_now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _to_response(pm: Postmortem) -> PostmortemResponse:
    d = pm.to_dict()
    for list_field in (
        "contributing_factors",
        "timeline",
        "action_items",
        "author_ids",
        "telemetry_event_ids",
        "reconciliation_ids",
    ):
        d.setdefault(list_field, [])
    return PostmortemResponse(**d)



# ---------------------------------------------------------------------------
# Tenant scope and read authorization
# ---------------------------------------------------------------------------

_READ_ROLES = (
    "viewer", "view_only", "reviewer", "operator", "approver", "admin", "governance_reviewer",
    "risk_owner", "governance_committee", "automated_gate", "service", "deployment_consumer", "runtime_writer",
)


# Writes never accept the read-only roles: a viewer/reviewer token may read but not stamp records.
_WRITE_ROLES = AUTHENTICATED_SERVICE_ROLES

# Lifecycle changes are narrower than record writes: submitting a draft for review is
# operator work, approving and publishing are review decisions.
_REVIEW_ROLES = ("approver", "admin", "governance_reviewer", "risk_owner", "governance_committee")
_SUBMIT_ROLES = ("operator", "service", *_REVIEW_ROLES)


def _read_auth_required() -> bool:
    """Anonymous reads are refused by default. ``POSTMORTEMS_READ_AUTH=legacy_anonymous`` is the explicit,
    deployment-chosen opt-out for in-cluster callers that predate tenant scoping."""
    return os.getenv("POSTMORTEMS_READ_AUTH", "").strip().lower() not in {"legacy_anonymous", "legacy", "anonymous"}


def _verified_caller(
    authorization: Optional[str], x_tenant_id: Optional[str], roles
) -> AuthenticatedTenant:
    try:
        verified = authenticate_tenant(
            authorization=authorization,
            tenant_id=x_tenant_id,
            service_prefix="POSTMORTEMS",
            required_roles=roles,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    except TenantBoundaryError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    if not claimed_tenants(verified.auth.claims):
        # Covers the permissive mode's unsigned ``actor:role`` bearer: with no tenant claim the
        # tenant would be whatever the caller typed in X-Tenant-Id.
        raise HTTPException(status_code=403, detail="Bearer token carries no tenant claim")
    return verified


# Stands in for the role the shared validator would otherwise invent; it grants nothing.
_NO_GRANTED_ROLE = "no-granted-role"
_MAX_ACTOR_CHARS = 256  # bounds the timeline entry each status change appends


def _lifecycle_caller(
    authorization: Optional[str], x_tenant_id: Optional[str]
) -> tuple[AuthenticatedTenant, frozenset[str]]:
    """A verified caller of a status change, plus the lifecycle roles its token grants.

    The shared validator fills in a default actor and role for a token that names
    neither. A status change is attributed and authorized only by what the token says.
    """
    caller = _verified_caller(authorization, x_tenant_id, _SUBMIT_ROLES)
    claims = caller.auth.claims
    named = {
        claims[key].strip()
        for key in ("sub", "actor_id", "preferred_username")
        if isinstance(claims.get(key), str)
    }
    if not caller.actor_id or caller.actor_id not in named or len(caller.actor_id) > _MAX_ACTOR_CHARS:
        raise HTTPException(
            status_code=403,
            detail=f"Bearer token must name its actor in at most {_MAX_ACTOR_CHARS} characters",
        )
    granted = validate_request_auth(
        authorization=authorization,
        env={**service_auth_env("POSTMORTEMS"), "PANTHEON_RUNTIME_DEFAULT_ROLE": _NO_GRANTED_ROLE},
        allow_shared_secret=os.getenv("PANTHEON_ENV", "").strip().lower() == "dev",
    ).roles.intersection(_SUBMIT_ROLES)
    if not granted:
        raise HTTPException(
            status_code=403,
            detail=f"Bearer token must grant one of the roles {sorted(_SUBMIT_ROLES)}",
        )
    return caller, granted


def _verified_tenant(authorization: Optional[str], x_tenant_id: Optional[str], roles=_READ_ROLES) -> str:
    return _verified_caller(authorization, x_tenant_id, roles).tenant_id


def read_tenant(
    authorization: Optional[str] = Header(default=None),
    x_tenant_id: Optional[str] = Header(default=None),
) -> Optional[str]:
    """The verified tenant a read is scoped to.

    A bearer always engages verification and scoping: the caller then sees only
    postmortems stamped with its tenant. Anonymous reads are refused unless the deployment explicitly sets
    ``POSTMORTEMS_READ_AUTH=legacy_anonymous`` for in-cluster callers that predate tenant scoping.
    """
    if authorization is None:
        if _read_auth_required():
            raise HTTPException(status_code=401, detail="Unauthorized: missing Bearer token")
        return None  # an unverified X-Tenant-Id alone never scopes (or attests) anything
    return _verified_tenant(authorization, x_tenant_id)


def _write_tenant(authorization: Optional[str], x_tenant_id: Optional[str]) -> Optional[str]:
    """Stamp new records with the verified writer tenant; anonymous writers (legacy) stamp nothing."""
    if authorization is None:
        return None
    return _verified_tenant(authorization, x_tenant_id, _WRITE_ROLES)


def _visible(pm: Postmortem, tenant: Optional[str]) -> bool:
    return tenant is None or getattr(pm, "tenant_id", None) == tenant


def _legacy_unscoped(payload: Any, tenant: Optional[str], response: Optional[Response] = None) -> Any:
    """A tenant-scoped read attests ``tenant_id``; a legacy anonymous read keeps the pre-scoping shape
    (no tenant_id key) and never invents a tenant."""
    if tenant is not None:
        if response is not None:
            response.headers["X-Tenant-Id"] = tenant
        return payload
    if payload is None:
        return None
    def _dump(item: Any) -> Any:
        d = item.model_dump()
        d.pop("tenant_id", None)
        return d
    headers = {
        k: v for k, v in (response.headers.items() if response is not None else ())
        if k.lower() not in {"content-length", "content-type"}
    }
    if isinstance(payload, list):
        return JSONResponse([_dump(i) for i in payload], headers=headers)
    return JSONResponse(_dump(payload), headers=headers)


def _get_or_404(postmortem_id: str, tenant: Optional[str] = None) -> Postmortem:
    pm = store.get_postmortem(postmortem_id)
    if pm is None or not _visible(pm, tenant):
        raise HTTPException(status_code=404, detail=f"Postmortem '{postmortem_id}' not found")
    return pm


def _get_incident_for_postmortem_or_404(postmortem_id: str, tenant: Optional[str] = None) -> IncidentCase:
    pm = _get_or_404(postmortem_id, tenant)
    incident = store.get_incident(pm.incident_id)
    if incident is None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Postmortem '{postmortem_id}' points to IncidentCase "
                f"{pm.incident_id!r}, but the incident record is unavailable"
            ),
        )
    return incident


# ---------------------------------------------------------------------------
# Routes — create
# ---------------------------------------------------------------------------

@app.post(
    "/api/postmortems",
    response_model=PostmortemResponse,
    status_code=201,
    summary="Create a new Postmortem",
)
def create_postmortem(
    body: CreatePostmortemRequest,
    authorization: Optional[str] = Header(default=None),
    x_tenant_id: Optional[str] = Header(default=None),
) -> PostmortemResponse:
    """Create a new Postmortem for an IncidentCase.

    Referential integrity rules (INC-001):
    - incident_id must reference an existing IncidentCase in the store.
    - All propagated evidence fields (binding_id, deployment_stage, …) must
      exactly match the referenced IncidentCase.  This prevents forensically
      inconsistent postmortems.

    Write authority: Incident domain only.
    """
    writer_tenant = _write_tenant(authorization, x_tenant_id)
    postmortem_id = body.postmortem_id or f"pm-{uuid.uuid4().hex[:12]}"
    if store.get_postmortem(postmortem_id) is not None:
        raise HTTPException(status_code=409, detail=f"Postmortem '{postmortem_id}' already exists")

    try:
        pm = Postmortem(
            postmortem_id=postmortem_id,
            title=body.title,
            status=body.status,
            created_at=_utc_now(),
            incident_id=body.incident_id,
            binding_id=body.binding_id,
            deployment_stage=body.deployment_stage,
            deployment_plan_id=body.deployment_plan_id,
            capital_pool_id=body.capital_pool_id,
            persona_capital_binding_id=body.persona_capital_binding_id,
            artifact_id=body.artifact_id,
            artifact_version=body.artifact_version,
            runtime_id=body.runtime_id,
            trace_id=body.trace_id,
            root_cause=body.root_cause,
            contributing_factors=body.contributing_factors,
            timeline=body.timeline,
            action_items=body.action_items,
            author_ids=body.author_ids,
            telemetry_event_ids=body.telemetry_event_ids,
            reconciliation_ids=body.reconciliation_ids,
            incident_cluster_id=body.incident_cluster_id,
            incident_evidence_summary=body.incident_evidence_summary,
            lineage_ref=body.lineage_ref,
            tenant_id=writer_tenant,
        )
    except (IncidentError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    errors = validate_postmortem(pm)
    if errors:
        raise HTTPException(status_code=422, detail={"validation_errors": errors})
    parent_incident = store.get_incident(body.incident_id)
    if parent_incident is not None:
        try:
            reference_validator.validate_incident(parent_incident)
        except CanonicalReferenceError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "reference_errors": exc.errors,
                    "message": (
                        f"Referenced IncidentCase {body.incident_id!r} failed canonical "
                        "reference validation"
                    ),
                },
            )

    try:
        store.create_postmortem(pm)
    except IncidentConcurrencyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IncidentError as exc:
        # Covers: orphaned incident_id, evidence mismatch, duplicate
        raise HTTPException(status_code=422, detail=str(exc))

    log.info(
        "Created Postmortem %s for incident=%s binding=%s",
        postmortem_id, body.incident_id, body.binding_id,
    )
    return _to_response(pm)


SKIP_INFRASTRUCTURE_REASON = "infrastructure_incident"


def _is_skipped_infrastructure_incident(incident: Optional[IncidentCase]) -> bool:
    return incident is not None and (
        is_infrastructure_health_incident(incident)
        or is_monitor_agent_finding_incident(incident)
    )


@app.post(
    "/api/postmortems/consume-resolved-incident",
    status_code=201,
    summary="Consume a resolved IncidentCase into an idempotent Postmortem draft",
)
def consume_resolved_incident(
    response: Response,
    body: Dict[str, Any] = Body(...),
    authorization: Optional[str] = Header(default=None),
    x_tenant_id: Optional[str] = Header(default=None),
) -> Any:
    """Create or refresh a draft Postmortem from a resolved IncidentCase.

    Infrastructure-health and monitor-agent incidents are skipped: no draft,
    no inbox row, HTTP 200 ``{"skipped": true, "reason": "infrastructure_incident"}``
    (the producer treats 200 as delivered). An existing postmortem is untouched.
    """
    event: EventEnvelope | None = None
    reservation: Dict[str, Any] | None = None
    raw_event = body.get("event")
    if raw_event is not None:
        try:
            event = EventEnvelope.from_dict(raw_event)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"invalid incident delivery event: {exc}") from exc
        incident_id = str(body.get("incident_id") or "").strip()
        if (
            event.event_type != "incident.resolved"
            or event.aggregate_type != "incident"
            or event.aggregate_id != incident_id
            or str(event.payload.get("incident_id") or "") != incident_id
            or event.producer_service != "incident-svc"
            or str(event.payload.get("terminal_status") or "")
            not in {"resolved", "closed"}
        ):
            raise HTTPException(
                status_code=422,
                detail="incident delivery envelope does not match the requested incident_id",
            )
        if _is_skipped_infrastructure_incident(store.get_incident(incident_id)):
            response.status_code = 200
            return {
                "skipped": True,
                "reason": SKIP_INFRASTRUCTURE_REASON,
                "incident_id": incident_id,
            }
        existing_result = store.find_postmortem_for_incident(incident_id)
        result_ref = (
            existing_result.postmortem_id
            if existing_result is not None
            else postmortem_id_for_incident(incident_id)
        )
        inbox_state, reservation = inbox_store.reserve(
            event,
            result_ref=result_ref,
            lease_seconds=_positive_int_env("POSTMORTEMS_INBOX_CLAIM_SECONDS", 30),
        )
        if inbox_state == "conflict":
            raise HTTPException(status_code=409, detail="divergent incident delivery replay")
        if inbox_state == "in_progress":
            raise HTTPException(
                status_code=503,
                detail="incident delivery is already claimed and awaiting an applied receipt",
            )
        if inbox_state == "applied":
            applied_result_ref = str(reservation.get("result_ref") or "")
            existing = store.get_postmortem(applied_result_ref)
            if existing is None:
                raise HTTPException(
                    status_code=503,
                    detail="incident delivery receipt is applied but its postmortem result is not visible",
                )
            if existing.incident_id != incident_id:
                raise HTTPException(
                    status_code=409,
                    detail="incident delivery result identity is occupied by another incident",
                )
            response.status_code = 200
            return _to_response(existing)

    if event is None:
        plain_id = str(body.get("incident_id") or "").strip()
        if not plain_id and isinstance(body.get("incident"), dict):
            plain_id = str(body["incident"].get("incident_id") or "").strip()
        if plain_id and _is_skipped_infrastructure_incident(store.get_incident(plain_id)):
            response.status_code = 200
            return {
                "skipped": True,
                "reason": SKIP_INFRASTRUCTURE_REASON,
                "incident_id": plain_id,
            }

    # Incidents carry no tenant: stamp the verified writer, else the deployment's single configured tenant.
    draft_tenant = _write_tenant(authorization, x_tenant_id) or (
        os.getenv("POSTMORTEMS_DEFAULT_TENANT_ID", "").strip() or None
    )
    consumer = ResolvedIncidentPostmortemDraftConsumer(incident_store=store)
    try:
        result = consumer.consume(body)
    except PostmortemDraftConsumerRetryableError as exc:
        if event is not None and reservation is not None:
            inbox_store.release_reservation(event, reservation)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except PostmortemDraftConsumerError as exc:
        if event is not None and reservation is not None:
            inbox_store.release_reservation(event, reservation)
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception:
        if event is not None and reservation is not None:
            inbox_store.release_reservation(event, reservation)
        raise

    if not result.created:
        response.status_code = 200
    if draft_tenant and result.postmortem.tenant_id is None and result.postmortem.status == PostmortemStatus.DRAFT.value:
        # Stamp an unstamped draft so tenant-scoped reads can see it (drafts are the only mutable state).
        try:
            stamped = store.update_postmortem_draft(
                dataclasses.replace(result.postmortem, tenant_id=draft_tenant),
                expected_snapshot=result.postmortem.to_dict(),
            )
        except (IncidentConcurrencyError, IncidentError) as exc:
            if event is not None and reservation is not None:
                inbox_store.release_reservation(event, reservation)
            raise HTTPException(status_code=503, detail="postmortem tenant stamp awaiting retry") from exc
        result = dataclasses.replace(result, postmortem=stamped)

    if event is not None:
        try:
            inbox_store.record_applied(
                event,
                result_ref=result.postmortem.postmortem_id,
                notes=f"created={result.created}; updated={result.updated}",
                reservation=reservation,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            log.exception("AUDIT: Postmortem inbox receipt write failed for %s", event.event_id)
            raise HTTPException(
                status_code=503,
                detail=f"postmortem applied; inbox receipt awaiting retry: {exc}",
            ) from exc

    log.info(
        "Consumed resolved incident into Postmortem %s created=%s updated=%s",
        result.postmortem.postmortem_id,
        result.created,
        result.updated,
    )
    return _to_response(result.postmortem)


# ---------------------------------------------------------------------------
# Routes — list / lookup
# ---------------------------------------------------------------------------

def _postmortem_attr(pm: Any, field: str, default: Any = None) -> Any:
    if isinstance(pm, dict):
        return pm.get(field, default)
    return getattr(pm, field, default)


def _postmortem_matches_query(pm: Any, needle: str) -> bool:
    for field in (
        "postmortem_id",
        "incident_id",
        "title",
        "root_cause",
        "incident_evidence_summary",
        "status",
        "binding_id",
        "persona_capital_binding_id",
        "capital_pool_id",
        "artifact_id",
        "runtime_id",
        "deployment_plan_id",
        "incident_cluster_id",
        "trace_id",
    ):
        val = _postmortem_attr(pm, field)
        if val and needle in str(val).lower():
            return True
    for list_field in ("contributing_factors", "action_items", "author_ids"):
        items = _postmortem_attr(pm, list_field) or []
        for item in items:
            if item and needle in str(item).lower():
                return True
    return False


@app.get(
    "/api/postmortems",
    summary="List postmortems",
)
def list_postmortems(
    response: Response,
    incident_id: Optional[str] = Query(None, description="Filter by IncidentCase ID"),
    binding_id: Optional[str] = Query(None, description="Filter by RuntimeBinding ID"),
    status: Optional[str] = Query(None, description="Filter by status"),
    q: Optional[str] = Query(None, description="Case-insensitive text search across postmortem fields"),
    page_size: Optional[int] = Query(None, ge=1, le=200, description="Bounded page size (1..200)"),
    page_token: Optional[str] = Query(None, description="Pagination offset token"),
    include_infrastructure: bool = Query(
        False,
        description="Include draft infrastructure/monitor-agent postmortems (hidden by default)",
    ),
    tenant: Optional[str] = Depends(read_tenant),
) -> Any:
    """List Postmortems with optional filters and bounded paging.  Most-recent first.

    Draft postmortems of infrastructure-health / monitor-agent incidents are
    hidden unless include_infrastructure=true or incident_id is given; the
    hidden count is reported. Reviewed/approved/published rows are never hidden.
    ``total`` is exact: it comes from the uncapped store read.
    """
    requested_statuses = (
        {s.strip().lower() for s in status.split(",") if s.strip()} if status else set()
    )
    needle = q.strip().lower() if q is not None and q.strip() else None
    hide_infrastructure = not include_infrastructure and not incident_id

    paged = page_size is not None or page_token is not None
    start = 0
    if paged:
        if page_token is not None and str(page_token).strip() != "":
            raw_token = str(page_token).strip()
            if raw_token.startswith("offset:"):
                raw_token = raw_token.split(":", 1)[1].strip()
            try:
                start = int(raw_token)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"Invalid page_token: {page_token!r}") from exc
            if start < 0:
                raise HTTPException(status_code=400, detail="page_token must be non-negative")
    effective_page_size = (page_size if page_size is not None else 50) if paged else None

    # The store filters, counts (total and hidden) and pages exactly; the
    # Postgres store does so over a streamed narrow projection and loads only
    # the page's payloads (no HISTORY_READ_ROW_CAP, no full-table load).
    postmortems, total, hidden_infrastructure_count = store.list_postmortem_page(
        incident_id=incident_id or None,
        binding_id=binding_id or None,
        statuses=requested_statuses or None,
        matcher=(lambda p: _postmortem_matches_query(p, needle)) if needle else None,
        q_sql_needle=needle,
        hide_infrastructure=hide_infrastructure,
        offset=start,
        limit=effective_page_size,
        tenant_id=tenant,
    )
    if tenant is not None:
        response.headers["X-Tenant-Id"] = tenant
    response.headers["X-Total-Count"] = str(total)
    response.headers["X-Hidden-Infrastructure-Count"] = str(hidden_infrastructure_count)

    if paged:
        page_slice = postmortems
        next_page_token = str(start + effective_page_size) if (start + effective_page_size) < total else None
        if next_page_token is not None:
            response.headers["X-Next-Page-Token"] = next_page_token
        items = [
            (_to_response(p).model_dump() if isinstance(p, Postmortem) else PostmortemResponse(**p).model_dump())
            for p in page_slice
        ]
        if tenant is None:
            # Legacy unscoped read: no tenant attestation on the page or its rows.
            for item in items:
                item.pop("tenant_id", None)
        return {
            "items": items,
            "data": items,
            "total": total,
            **({"tenant_id": tenant} if tenant is not None else {}),
            "hidden_infrastructure_count": hidden_infrastructure_count,
            "page_size": effective_page_size,
            "next_page_token": next_page_token,
            "page_info": {
                "total": total,
                "page_size": effective_page_size,
                "next_page_token": next_page_token,
            },
        }

    return _legacy_unscoped(
        [_to_response(p) if isinstance(p, Postmortem) else PostmortemResponse(**p) for p in postmortems],
        tenant,
        response,
    )


@app.get(
    "/api/postmortems/{postmortem_id}",
    response_model=PostmortemResponse,
    summary="Get a single Postmortem",
)
def get_postmortem(
    postmortem_id: str, response: Response, tenant: Optional[str] = Depends(read_tenant)
) -> Any:
    return _legacy_unscoped(_to_response(_get_or_404(postmortem_id, tenant)), tenant, response)


@app.get(
    "/api/postmortems/{postmortem_id}/operator-payload",
    response_model=OperatorPostmortemPayload,
    summary="Operator payload: enriched postmortem view with incident context",
)
def get_operator_payload(
    postmortem_id: str, response: Response, tenant: Optional[str] = Depends(read_tenant)
) -> Any:
    """Return a postmortem payload shaped for operator post-incident review."""
    pm = _get_or_404(postmortem_id, tenant)
    incident = _get_incident_for_postmortem_or_404(postmortem_id, tenant)

    pm_dict = pm.to_dict()
    for list_field in (
        "contributing_factors",
        "timeline",
        "action_items",
        "author_ids",
        "telemetry_event_ids",
        "reconciliation_ids",
    ):
        pm_dict.setdefault(list_field, [])

    return _legacy_unscoped(
        OperatorPostmortemPayload(
            **pm_dict,
            incident_status=incident.status,
            incident_severity=incident.severity,
            incident_created_at=incident.created_at,
            incident_resolved_at=incident.resolved_at,
        ),
        tenant,
        response,
    )


# ---------------------------------------------------------------------------
# Routes — status transitions
# ---------------------------------------------------------------------------

def _positive_int_env(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _nonnegative_float_env(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


def _postmortem_delivery_ids(
    postmortem_id: str,
    intent_checksum: str,
) -> tuple[str, str, str]:
    digest = sha256_checksum(
        {
            "postmortem_id": postmortem_id,
            "transition": "published",
            "intent_checksum": intent_checksum,
        }
    )[:24]
    return (
        f"evt-postmortem-published-{digest}",
        f"idmp-postmortem-published-{digest}",
        f"outbox-postmortem-published-{digest}",
    )


def _delivery_environment(deployment_stage: str | None) -> EnvironmentName:
    normalized = str(deployment_stage or "").strip().lower()
    if normalized == "frozen":
        normalized = EnvironmentName.LIVE.value
    try:
        return EnvironmentName(normalized)
    except ValueError:
        configured = os.getenv("PANTHEON_EVENT_ENVIRONMENT", EnvironmentName.DEV.value)
        try:
            return EnvironmentName(configured.strip().lower())
        except ValueError:
            return EnvironmentName.DEV


def _bridge_proposal(
    postmortem: Dict[str, Any],
    incident: Dict[str, Any],
    *,
    publish_event_id: str,
) -> Dict[str, Any] | None:
    from services.evolution.postmortem_bridge import (
        build_published_postmortem_proposal_request,
        on_postmortem_published,
    )

    bridge_input = {
        **postmortem,
        "severity": incident.get("severity"),
        "corrective_action_required": bool(postmortem.get("action_items")),
    }
    bridge_result = on_postmortem_published(bridge_input)
    if bridge_result is None:
        return None

    proposal = build_published_postmortem_proposal_request(
        postmortem,
        incident,
        publish_event_id=publish_event_id,
    )
    bridge_action = str(bridge_result["proposed_action"])
    stage = str(postmortem.get("deployment_stage") or incident.get("deployment_stage") or "").strip().lower()
    if bridge_action == "rollback":
        proposal["action_type"] = "flag_for_review"
    elif bridge_action == "freeze" and stage == "frozen":
        proposal["action_type"] = "flag_for_review"
    else:
        proposal["action_type"] = bridge_action
    proposal["rationale"] = str(bridge_result["rationale"])
    metadata = dict(proposal.get("metadata") or {})
    metadata.update(
        {
            "bridge_contract": "on_postmortem_published",
            "bridge_proposed_action": bridge_action,
            "bridge_cooldown_window_hours": bridge_result["cooldown_window_hours"],
            "bridge_action_normalized": proposal["action_type"] != bridge_action,
        }
    )
    proposal["metadata"] = metadata
    return proposal


def _prepare_evolution_delivery(
    postmortem: Dict[str, Any],
    incident: Dict[str, Any],
) -> ReliableOutboxRecord:
    postmortem_id = str(postmortem["postmortem_id"])
    intent_postmortem = dict(postmortem)
    intent_postmortem.pop("published_event_id", None)
    intent_checksum = sha256_checksum(
        {"postmortem": intent_postmortem, "incident": incident}
    )
    event_id, idempotency_key, outbox_id = _postmortem_delivery_ids(
        postmortem_id,
        intent_checksum,
    )
    published_snapshot = {**intent_postmortem, "published_event_id": event_id}
    proposal = _bridge_proposal(
        published_snapshot,
        incident,
        publish_event_id=event_id,
    )
    trace = TraceContext.new(
        environment=EnvironmentScope(
            name=_delivery_environment(str(incident.get("deployment_stage") or ""))
        ),
        source_system="postmortem-svc",
        correlation_id=str(postmortem.get("trace_id") or "") or None,
        idempotency_key=idempotency_key,
    )
    event = EventEnvelope(
        event_id=event_id,
        event_type="postmortem.published",
        aggregate_type="postmortem",
        aggregate_id=postmortem_id,
        sequence_no=1,
        trace=trace,
        payload={
            "postmortem_id": postmortem_id,
            "incident_id": incident["incident_id"],
            "decision_id": proposal.get("decision_id") if proposal else None,
            "proposal": proposal,
            "postmortem": published_snapshot,
            "incident": incident,
        },
        idempotency_key=idempotency_key,
        producer_service="postmortem-svc",
    )
    record = OutboxRecord(
        outbox_id=outbox_id,
        owner_service="postmortem-svc",
        event=event,
    )
    prepared = outbox_store.prepare(
        record=record,
        transition={
            "aggregate_type": "postmortem",
            "aggregate_id": postmortem_id,
            "expected_statuses": ["published"],
            "expected_snapshot_checksum": sha256_checksum(published_snapshot),
            "source_incident_checksum": sha256_checksum(incident),
            "published_event_id": event_id,
        },
    )
    log.info(
        "AUDIT: Prepared postmortem %s bridge event in outbox %s proposal=%s",
        postmortem_id,
        outbox_id,
        bool(proposal),
    )
    return prepared


def _postmortem_transition_applied(transition: Dict[str, Any]) -> bool:
    if transition.get("aggregate_type") != "postmortem":
        return False
    postmortem = store.get_postmortem(str(transition.get("aggregate_id") or ""))
    expected = set(transition.get("expected_statuses") or [])
    if postmortem is None or postmortem.status not in expected:
        return False
    expected_event_id = str(transition.get("published_event_id") or "")
    if expected_event_id and postmortem.published_event_id != expected_event_id:
        return False
    return True


def _discard_unwritten_delivery(postmortem_id: str, prepared: ReliableOutboxRecord) -> None:
    """Drop the intent of a refused publish unless a concurrent twin committed the same event."""
    try:
        current = store.get_postmortem(postmortem_id)
        if current is None or current.published_event_id != prepared.event.event_id:
            outbox_store.discard_prepared(prepared)
    except Exception:
        # The intent stays inert: reconciliation only activates a committed event.
        log.exception("AUDIT: Could not discard unwritten intent for %s", postmortem_id)


def reconcile_postmortems_outbox() -> int:
    return reconcile_prepared(outbox_store, transition_applied=_postmortem_transition_applied)


def _publish_postmortem_to_evolution_if_needed(postmortem_id: str) -> None:
    """Compatibility helper for direct callers; status routes use prepare/activate."""
    postmortem = store.get_postmortem(postmortem_id)
    if postmortem is None or postmortem.status != "published":
        raise ValueError(f"published postmortem not found: {postmortem_id}")
    incident = store.get_incident(postmortem.incident_id)
    if incident is None:
        raise ValueError(f"parent incident not found: {postmortem.incident_id}")
    outbox_store.activate(_prepare_evolution_delivery(postmortem.to_dict(), incident.to_dict()))


# background delivery loop for postmortems
async def process_postmortems_outbox():
    reconcile_postmortems_outbox()
    records = outbox_store.claim_due(
        worker_id="postmortems-outbox-worker",
        lease_seconds=_positive_int_env("POSTMORTEMS_OUTBOX_CLAIM_SECONDS", 30),
    )
    if not records:
        return

    import httpx
    evolution_url = os.getenv("EVOLUTION_URL", "http://localhost:8093").strip()
    url = f"{evolution_url}/api/evolution/proposals"
    max_attempts = _positive_int_env("POSTMORTEMS_OUTBOX_MAX_ATTEMPTS", 8)
    base_delay = _nonnegative_float_env("POSTMORTEMS_OUTBOX_BACKOFF_BASE_SECONDS", 1.0)

    from services.evolution.client import (
        EvolutionAuthenticationError,
        EvolutionClient,
        EvolutionClientError,
        EvolutionReadbackError,
    )

    evo_client = EvolutionClient(
        base_url=evolution_url,
        auth_token=os.getenv("EVOLUTION_AUTH_TOKEN"),
        tenant_id=os.getenv("EVOLUTION_DEFAULT_TENANT_ID") or os.getenv("PANTHEON_TENANT_ID") or "pantheon-default",
    )

    async with httpx.AsyncClient(timeout=5.0) as http_client:
        evo_client._async_client = http_client
        for record in records:
            postmortem_id = record.event.payload.get("postmortem_id")
            log.info("AUDIT: Outbox worker attempting delivery of postmortem %s proposal to %s", postmortem_id, url)

            proposal_payload = record.event.payload.get("proposal")
            if proposal_payload is None:
                log.info("AUDIT: Bridge produced no proposal for postmortem %s", postmortem_id)
                applied, canonical = outbox_store.complete_published(record)
                if not applied:
                    log.warning(
                        "AUDIT: Ignored stale no-op completion for postmortem outbox %s; canonical status=%s",
                        record.outbox_id,
                        canonical.status,
                    )
                continue
            request_payload = {**dict(proposal_payload), "delivery_event": record.event.to_dict()}

            try:
                data, readback = await evo_client.submit_proposal(
                    request_payload,
                    idempotency_key=record.event.idempotency_key,
                    verify_readback=True,
                )
                log.info("AUDIT: Successfully delivered proposal for postmortem %s to evolution. Readback verified: %s", postmortem_id, bool(readback))
                applied, canonical = outbox_store.complete_published(record)
                if not applied:
                    log.warning(
                        "AUDIT: Ignored stale success completion for postmortem outbox %s; canonical status=%s",
                        record.outbox_id,
                        canonical.status,
                    )
            except EvolutionAuthenticationError as exc:
                err_msg = f"status_code={exc.status_code} body={exc.response_body}"
                log.warning("AUDIT: Outbox delivery attempt %d for postmortem %s auth failed: %s", record.delivery_attempts + 1, postmortem_id, err_msg)
                applied, canonical = outbox_store.complete_failed(
                    record,
                    err_msg,
                    max_attempts=max_attempts,
                    base_delay_seconds=base_delay,
                    permanent=(exc.status_code in {400, 401, 403, 409, 422}),
                )
            except (EvolutionClientError, EvolutionReadbackError) as exc:
                err_msg = f"status_code={exc.status_code} body={exc.response_body or str(exc)}"
                log.warning("AUDIT: Outbox delivery attempt %d for postmortem %s returned error: %s", record.delivery_attempts + 1, postmortem_id, err_msg)
                applied, canonical = outbox_store.complete_failed(
                    record,
                    err_msg,
                    max_attempts=max_attempts,
                    base_delay_seconds=base_delay,
                    permanent=(exc.status_code in {400, 409, 422}),
                )
            except Exception as exc:
                err_msg = str(exc)
                log.warning("AUDIT: Outbox delivery attempt %d for postmortem %s failed with exception: %s", record.delivery_attempts + 1, postmortem_id, err_msg)
                applied, canonical = outbox_store.complete_failed(
                    record,
                    err_msg,
                    max_attempts=max_attempts,
                    base_delay_seconds=base_delay,
                )
                if not applied:
                    log.warning(
                        "AUDIT: Ignored stale exception completion for postmortem outbox %s; canonical status=%s",
                        record.outbox_id,
                        canonical.status,
                    )

async def postmortems_outbox_loop():
    while True:
        try:
            await process_postmortems_outbox()
        except Exception as exc:
            log.exception("Error in postmortems outbox delivery loop: %s", exc)
        await asyncio.sleep(_nonnegative_float_env("POSTMORTEMS_OUTBOX_POLL_SECONDS", 2.0))

@app.on_event("startup")
def start_postmortems_outbox_worker():
    import sys
    if "pytest" in sys.modules or os.getenv("PYTEST_CURRENT_TEST"):
        return
    asyncio.create_task(postmortems_outbox_loop())


@app.post("/api/postmortems/outbox/{outbox_id}/redrive")
def redrive_postmortem_outbox(
    outbox_id: str,
    body: Dict[str, Any] = Body(...),
    redrive_token: Optional[str] = Header(None, alias="X-Pantheon-Outbox-Redrive-Token"),
) -> Dict[str, Any]:
    expected_token = os.getenv("POSTMORTEMS_OUTBOX_REDRIVE_TOKEN", "").strip()
    if not expected_token:
        raise HTTPException(status_code=503, detail="postmortem outbox redrive is not configured")
    if not redrive_token or not secrets.compare_digest(redrive_token, expected_token):
        raise HTTPException(status_code=403, detail="invalid postmortem outbox redrive token")
    actor_id = str(body.get("actor_id") or "").strip()
    actor_role = str(body.get("actor_role") or "").strip()
    approval_ref = str(body.get("approval_ref") or "").strip()
    reason = str(body.get("reason") or "").strip()
    if actor_role not in {"operator", "risk_owner"} or not actor_id or not approval_ref or not reason:
        raise HTTPException(
            status_code=422,
            detail="actor_id, operator/risk_owner actor_role, approval_ref, and reason are required",
        )
    try:
        record = outbox_store.redrive(
            outbox_id,
            actor=f"{actor_role}:{actor_id}",
            note=f"approval_ref={approval_ref}; {reason}",
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"outbox record not found: {outbox_id}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    log.warning("AUDIT: Redrove postmortem outbox %s by %s:%s", outbox_id, actor_role, actor_id)
    return record.to_dict()


@app.post(
    "/api/postmortems/{postmortem_id}/status",
    response_model=PostmortemResponse,
    summary="Transition postmortem status",
)
def update_status(
    postmortem_id: str,
    body: UpdatePostmortemStatusRequest,
    authorization: Optional[str] = Header(default=None),
    x_tenant_id: Optional[str] = Header(default=None),
) -> PostmortemResponse:
    """Transition a Postmortem to the next status.

    Lifecycle: draft → review → approved → published

    The caller, tenant and role come from the verified token, which must name an
    actor and grant a role; defaults are never applied. Records of other
    tenants, and unstamped legacy records, are reported as not found. Each change
    appends the actor to the postmortem timeline.

    published_at is auto-set when transitioning to published.
    """
    # Authenticate before the lookup so an unauthorized caller learns nothing.
    caller, roles = _lifecycle_caller(authorization, x_tenant_id)
    pm = _get_or_404(postmortem_id, caller.tenant_id)
    if body.status in (PostmortemStatus.APPROVED.value, PostmortemStatus.PUBLISHED.value):
        if not roles.intersection(_REVIEW_ROLES):
            raise HTTPException(
                status_code=403,
                detail=f"Transition to {body.status} requires one of the roles {sorted(_REVIEW_ROLES)}",
            )
    # Refuse out-of-order requests before any delivery intent is persisted.
    try:
        check_postmortem_transition(pm.status, body.status)
    except PostmortemTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IncidentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    timeline_entry = None
    if pm.status != body.status:
        timeline_entry = {
            "ts": _utc_now(),
            "actor": caller.actor_id,
            "description": (
                f"Postmortem status {pm.status} -> {body.status} "
                f"(tenant={caller.tenant_id}, roles={','.join(sorted(roles))})"
            ),
        }
    incident = store.get_incident(pm.incident_id)
    if incident is None:
        raise HTTPException(
            status_code=404,
            detail=f"Parent IncidentCase '{pm.incident_id}' not found for postmortem '{postmortem_id}'"
        )

    crosses_published_boundary = pm.status != "published" and body.status == "published"
    prepared: ReliableOutboxRecord | None = None
    published_at = body.published_at or pm.published_at
    # The record that passed the tenant and lifecycle checks; the write requires it unchanged.
    source_snapshot = pm.to_dict()
    if crosses_published_boundary:
        from services.evolution.postmortem_bridge import PostmortemBridgeError

        published_at = published_at or _utc_now()
        prospective = pm.to_dict()
        prospective["status"] = "published"
        prospective["published_at"] = published_at
        prospective["timeline"] = [*pm.timeline, timeline_entry]
        try:
            prepared = _prepare_evolution_delivery(prospective, incident.to_dict())
        except PostmortemBridgeError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Bridge precondition validation failed: {exc}"
            ) from exc
        except Exception as exc:
            log.exception("AUDIT: Could not prepare postmortem outbox for %s", postmortem_id)
            raise HTTPException(
                status_code=503,
                detail=f"postmortem status not changed because delivery intent could not be persisted: {exc}",
            ) from exc

    try:
        updated = store.update_postmortem_status(
            postmortem_id,
            body.status,
            published_at=published_at,
            published_event_id=(prepared.event.event_id if prepared is not None else None),
            expected_snapshot=source_snapshot,
            expected_incident_snapshot=(
                incident.to_dict() if prepared is not None else None
            ),
            timeline_entry=timeline_entry,
        )
    except IncidentError as exc:
        if prepared is not None:
            _discard_unwritten_delivery(postmortem_id, prepared)
        conflict = isinstance(exc, PostmortemTransitionError) or "changed concurrently" in str(exc)
        status_code = 409 if conflict else 400
        raise HTTPException(status_code=status_code, detail=str(exc))

    log.info(
        "AUDIT: Postmortem %s → status=%s actor=%s tenant=%s",
        postmortem_id, body.status, caller.actor_id, caller.tenant_id,
    )

    if prepared is not None:
        try:
            outbox_store.activate(prepared)
        except Exception as exc:
            log.exception(
                "AUDIT: Postmortem %s published but its durable prepared outbox could not be activated",
                postmortem_id,
            )
            raise HTTPException(
                status_code=503,
                detail=(
                    "postmortem status changed and durable delivery intent is awaiting reconciliation: "
                    f"{exc}"
                ),
            ) from exc

    return _to_response(updated)


# ---------------------------------------------------------------------------
# Routes — evolution linkage
# ---------------------------------------------------------------------------

@app.post(
    "/api/postmortems/{postmortem_id}/link-evolution-decision",
    response_model=PostmortemResponse,
    summary="Link an EvolutionDecision to a Postmortem (called by EVO-003)",
)
def link_evolution_decision(
    postmortem_id: str,
    body: LinkEvolutionDecisionRequest,
) -> PostmortemResponse:
    """Set the linked_evolution_decision_id on a Postmortem.

    Called by the evolution controller (EVO-003) after an EvolutionDecision
    is created that references this postmortem.  Establishes the reverse edge
    for the evolution_decision.postmortem lineage link.
    """
    _get_or_404(postmortem_id)
    try:
        updated = store.link_evolution_decision(postmortem_id, body.evolution_decision_id)
    except IncidentError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    log.info(
        "Postmortem %s linked to evolution decision %s",
        postmortem_id, body.evolution_decision_id,
    )
    return _to_response(updated)


# ---------------------------------------------------------------------------
# Routes — incident-scoped convenience endpoint
# ---------------------------------------------------------------------------

@app.get(
    "/api/incidents/{incident_id}/postmortem",
    response_model=Optional[PostmortemResponse],
    summary="Find the postmortem for an incident (at most one)",
)
def get_postmortem_for_incident(
    incident_id: str, response: Response, tenant: Optional[str] = Depends(read_tenant)
) -> Any:
    """Return the Postmortem associated with an IncidentCase, or null.

    At most one Postmortem may exist per incident.  Returns HTTP 200 with
    null body when no postmortem exists yet.
    """
    pm = store.find_postmortem_for_incident(incident_id)
    visible = pm is not None and _visible(pm, tenant)
    return _legacy_unscoped(_to_response(pm) if visible else None, tenant, response)


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@app.get("/__health__", summary="Liveness probe")
def health():
    return {"status": "ok", "service": "postmortems"}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8091"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
