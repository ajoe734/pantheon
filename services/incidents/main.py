"""
services/incidents — Incident Evidence Service (BP5-SVC-011)

Deployable FastAPI service that exposes the canonical IncidentCase CRUD and
evidence-linkage read path.  Uses the INC-001 backbone (services/incident/)
as its domain layer.

This service is the authoritative HTTP surface for incident records.  All
runtime, governance, and evolution flows that need to create or query incidents
must go through these endpoints instead of direct in-process store access.

Route summary
-------------
POST  /api/incidents
    Create a new IncidentCase.
    Body: CreateIncidentRequest.
    Returns 201 on success, 422 on validation failure.

POST  /api/incidents/consume-threshold
    Consume a telemetry threshold-breach payload and create an IncidentCase.
    Returns 201 on first write, 200 when the payload is idempotently replayed.

POST  /api/incidents/consume-drift-report
    Consume a reconciliation DriftReport threshold breach into a deduped
    IncidentCase. Returns 201 on first write, 200 when the payload updates an
    existing binding/runtime/cluster incident.

POST  /api/incidents/consume-infrastructure-health
POST  /api/incidents/consume-agent-finding
    Consume a non-trading infrastructure-health incident payload and create a
    stable IncidentCase without caller-supplied RuntimeBinding evidence.
    Returns 201 on first write and 200 for exact idempotent replay.

GET   /api/incidents
    List incidents.  Optional query params:
      binding_id      — filter by RuntimeBinding
      capital_pool_id — filter by CapitalPool
      status          — filter by status (open | investigating | resolved | closed)
      severity        — filter by severity (critical | high | medium | low)
      open_only       — true → only open+investigating

GET   /api/incidents/{incident_id}
    Get a single IncidentCase.

POST  /api/incidents/{incident_id}/status
    Transition incident status.
    Body: UpdateIncidentStatusRequest.
    Returns 200 on success, 400 on invalid transition, 404 if not found.

GET   /api/incidents/{incident_id}/operator-payload
    Return the enriched OperatorIncidentPayload for this incident.  Includes
    postmortem linkage and evolution decision reference when present.

GET   /__health__
    Liveness probe.

Environment variables
---------------------
INCIDENTS_DATA_DIR
    Directory for the on-disk incident store.
    Defaults to /tmp/pantheon/incidents.

PORT
    HTTP listen port (default 8090).

Write authority (INC-001)
------------------------
Only this service (Incident domain) writes IncidentCase records.
Postmortem linkage (link_evolution_decision) is invoked by the
postmortem service via the dedicated route.
"""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
import secrets
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from fastapi import Body, FastAPI, Header, HTTPException, Query, Response
from services.foundation.health import register_fastapi_health_routes
from services.foundation.persistence_posture import require_persistence_posture
import asyncio
from services.foundation import (
    EventEnvelope,
    OutboxRecord,
    OutboxRecordStatus,
    TraceContext,
    EnvironmentScope,
    EnvironmentName,
)
from services.foundation.reliable_delivery import (
    ReliableOutboxRecord,
    ReliableOutboxStore,
    reconcile_prepared,
    sweep_locked_stale_temp_siblings,
)
from services.foundation.serialization import sha256_checksum
from services.foundation.outbox import describe_exception

# ---------------------------------------------------------------------------
# Bootstrap domain layer from sibling services/incident/ directory
# ---------------------------------------------------------------------------
_INC_DIR = Path(__file__).resolve().parent.parent / "incident"
if str(_INC_DIR) not in sys.path:
    sys.path.insert(0, str(_INC_DIR.parent))

try:
    from services.incident.incident import (  # type: ignore
        IncidentCase,
        IncidentConcurrencyError,
        IncidentError,
        IncidentStatus,
        IncidentStore,
        NOT_REOBSERVED_RESOLUTION_REASON,
        ORPHAN_RECOVERED_RESOLUTION_REASON,
        canonical_monitor_agent_finding_key,
        derive_incident_summary_fields,
        extract_infrastructure_incident_component,
        extract_infrastructure_incident_referenced_ids,
        extract_monitor_agent_finding_references,
        is_infrastructure_health_incident,
        is_monitor_agent_finding_incident,
        normalize_infrastructure_component,
        validate_incident_case,
    )
    from services.incident.pg_store import build_incident_store  # type: ignore
except ImportError:
    from incident.incident import (  # type: ignore
        IncidentCase,
        IncidentConcurrencyError,
        IncidentError,
        IncidentStatus,
        IncidentStore,
        NOT_REOBSERVED_RESOLUTION_REASON,
        ORPHAN_RECOVERED_RESOLUTION_REASON,
        canonical_monitor_agent_finding_key,
        derive_incident_summary_fields,
        extract_infrastructure_incident_component,
        extract_infrastructure_incident_referenced_ids,
        extract_monitor_agent_finding_references,
        is_infrastructure_health_incident,
        is_monitor_agent_finding_incident,
        normalize_infrastructure_component,
        validate_incident_case,
    )
    from incident.pg_store import build_incident_store  # type: ignore

try:
    from .models import (
        CreateIncidentRequest as _BaseCreateIncidentRequest,
        IncidentResponse as _BaseIncidentResponse,
        OperatorIncidentPayload as _BaseOperatorIncidentPayload,
        UpdateIncidentStatusRequest,
    )
    from .consumer import (
        DriftReportIncidentConsumer,
        DurableDeliveredIncidentsStore,
        DurableDownstreamWorkStore,
        InfrastructureHealthIncidentConsumer,
        IncidentConsumerError,
        IncidentConsumerRetryableError,
        ThresholdTelemetryIncidentConsumer,
        build_incident_from_agent_finding_payload,
        build_incident_from_infrastructure_health_payload,
    )
except ImportError:
    from models import (  # type: ignore
        CreateIncidentRequest as _BaseCreateIncidentRequest,
        IncidentResponse as _BaseIncidentResponse,
        OperatorIncidentPayload as _BaseOperatorIncidentPayload,
        UpdateIncidentStatusRequest,
    )
    from consumer import (  # type: ignore
        DriftReportIncidentConsumer,
        DurableDeliveredIncidentsStore,
        DurableDownstreamWorkStore,
        InfrastructureHealthIncidentConsumer,
        IncidentConsumerError,
        IncidentConsumerRetryableError,
        ThresholdTelemetryIncidentConsumer,
        build_incident_from_agent_finding_payload,
        build_incident_from_infrastructure_health_payload,
    )


class CreateIncidentRequest(_BaseCreateIncidentRequest):
    kind: Optional[str] = None
    metric: Optional[str] = None
    observed: Optional[Any] = None
    threshold: Optional[Any] = None
    comparator: Optional[str] = None
    occurrence_count: Optional[int] = None
    first_seen_at: Optional[str] = None
    last_seen_at: Optional[str] = None


class IncidentResponse(_BaseIncidentResponse):
    kind: Optional[str] = None
    metric: Optional[str] = None
    observed: Optional[Any] = None
    threshold: Optional[Any] = None
    comparator: Optional[str] = None
    occurrence_count: Optional[int] = None
    first_seen_at: Optional[str] = None
    last_seen_at: Optional[str] = None
    summary_key: Optional[str] = None
    summary_params: Optional[Dict[str, Any]] = None
    summary: Optional[str] = None
    evidence_refs: Optional[List[str]] = None
    timeline: Optional[List[Dict[str, Any]]] = None


class OperatorIncidentPayload(_BaseOperatorIncidentPayload):
    kind: Optional[str] = None
    metric: Optional[str] = None
    observed: Optional[Any] = None
    threshold: Optional[Any] = None
    comparator: Optional[str] = None
    occurrence_count: Optional[int] = None
    first_seen_at: Optional[str] = None
    last_seen_at: Optional[str] = None
    summary_key: Optional[str] = None
    summary_params: Optional[Dict[str, Any]] = None
    summary: Optional[str] = None
    evidence_refs: Optional[List[str]] = None
    timeline: Optional[List[Dict[str, Any]]] = None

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

DATA_DIR = os.getenv("INCIDENTS_DATA_DIR", "/tmp/pantheon/incidents")
os.makedirs(DATA_DIR, exist_ok=True)
STORE_PATH = Path(DATA_DIR) / "incidents.json"
STORE_BACKEND = (os.getenv("INCIDENT_STORE_BACKEND") or os.getenv("POSTMORTEM_STORE_BACKEND", "json")).strip().lower() or "json"
PERSISTENCE_POSTURE = require_persistence_posture("incidents")

store: IncidentStore = build_incident_store(STORE_PATH)
reference_validator = CanonicalReferenceValidator()

OUTBOX_BACKEND = STORE_BACKEND
OUTBOX_DSN = os.getenv("INCIDENT_STORE_DSN") or os.getenv("DATABASE_URL")
outbox_store = ReliableOutboxStore(
    backend=OUTBOX_BACKEND,
    dsn=OUTBOX_DSN,
    table_name="incident.incidents_outbox",
    json_path=Path(DATA_DIR) / "incidents_outbox.json",
    owner_service="incident-svc",
)

# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Pantheon Incident Evidence Service",
    version="0.1.0",
    description=(
        "Canonical IncidentCase evidence service (BP5-SVC-011).  "
        "All runtime, governance, and evolution flows cite this service "
        "as the single incident evidence surface."
    ),
)
register_fastapi_health_routes(
    app,
    "incidents",
    dependencies=lambda: {"persistence": PERSISTENCE_POSTURE.to_dict()},
    metrics=lambda: {"incident_count": store.count_incidents()},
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


DEFAULT_AGENT_FINDING_RESOLVE_AFTER_SECONDS = 7200
AGENT_FINDING_RESOLVE_AFTER_SECONDS = int(
    os.getenv("INCIDENTS_AGENT_FINDING_RESOLVE_AFTER_SECONDS")
    or os.getenv("MONITOR_AGENT_FINDING_RESOLVE_AFTER_SECONDS")
    or str(DEFAULT_AGENT_FINDING_RESOLVE_AFTER_SECONDS)
)


def _agent_finding_resolve_after_seconds() -> int:
    raw = (
        os.getenv("INCIDENTS_AGENT_FINDING_RESOLVE_AFTER_SECONDS")
        or os.getenv("MONITOR_AGENT_FINDING_RESOLVE_AFTER_SECONDS")
    )
    if raw is not None and str(raw).strip():
        try:
            return max(0, int(str(raw).strip()))
        except ValueError:
            pass
    return max(0, int(AGENT_FINDING_RESOLVE_AFTER_SECONDS))


def _parse_iso_utc_or_now(raw: Optional[str] = None) -> datetime:
    text = str(raw or _utc_now()).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def resolve_stale_agent_finding_incidents(
    *,
    now: Optional[datetime] = None,
    resolve_after_seconds: Optional[int] = None,
) -> List[IncidentCase]:
    """Resolve open monitor-agent finding incidents not re-observed within the window."""
    window = (
        _agent_finding_resolve_after_seconds()
        if resolve_after_seconds is None
        else int(resolve_after_seconds)
    )
    if window <= 0 or not hasattr(store, "resolve_stale_monitor_agent_findings"):
        return []
    effective_now = now or _parse_iso_utc_or_now()
    if hasattr(store, "has_stale_monitor_agent_findings") and not store.has_stale_monitor_agent_findings(
        resolve_after_seconds=window,
        now=effective_now,
    ):
        return []
    resolved = store.resolve_stale_monitor_agent_findings(
        resolve_after_seconds=window,
        now=effective_now,
    )
    for inc in resolved:
        log.info(
            "Resolved stale monitor-agent finding %s reason=%s window=%ds",
            inc.incident_id,
            NOT_REOBSERVED_RESOLUTION_REASON,
            window,
        )
    return resolved


def _match_open_agent_finding_incident(
    open_incidents: List[IncidentCase],
    *,
    incoming: IncidentCase,
    fingerprint: str,
    canonical_key: str,
    incident_id_ref: str = "",
) -> Optional[IncidentCase]:
    open_findings = sorted(
        (inc for inc in open_incidents if is_monitor_agent_finding_incident(inc)),
        key=lambda item: (item.created_at, item.incident_id),
    )
    if not open_findings:
        return None

    for candidate_ref in (incident_id_ref, fingerprint):
        ref = str(candidate_ref or "").strip()
        if not ref:
            continue
        ref_digest = uuid.uuid5(uuid.NAMESPACE_URL, ref).hex[:12]
        ref_prefix = f"agent-{ref_digest}-"
        for existing in open_findings:
            if (
                existing.incident_id == ref
                or existing.incident_id.startswith(ref_prefix)
                or ref in extract_monitor_agent_finding_references(existing)
            ):
                return existing

    for existing in open_findings:
        if existing.incident_cluster_id == incoming.incident_cluster_id:
            return existing
        refs = extract_monitor_agent_finding_references(existing)
        if canonical_key in refs:
            return existing
        existing_canonical = canonical_monitor_agent_finding_key(
            existing.incident_cluster_id or "",
            existing.title,
            existing.evidence_summary or "",
        )
        if existing_canonical == canonical_key:
            return existing
    return None


def _to_response(inc: IncidentCase) -> IncidentResponse:
    d = inc.to_dict()
    d.setdefault("telemetry_event_ids", [])
    d.setdefault("reconciliation_ids", [])
    derived = derive_incident_summary_fields(d)
    for key, value in derived.items():
        if d.get(key) is None and value is not None:
            d[key] = value
    return IncidentResponse(**d)


def _get_or_404(incident_id: str) -> IncidentCase:
    inc = store.get_incident(incident_id)
    if inc is None and hasattr(store, "find_infrastructure_incident_by_id_or_alias"):
        inc = store.find_infrastructure_incident_by_id_or_alias(incident_id)
    if inc is None:
        raise HTTPException(status_code=404, detail=f"IncidentCase '{incident_id}' not found")
    return inc


# ---------------------------------------------------------------------------
# Routes — create
# ---------------------------------------------------------------------------

@app.post(
    "/api/incidents",
    response_model=IncidentResponse,
    status_code=201,
    summary="Create a new IncidentCase",
)
def create_incident(body: CreateIncidentRequest) -> IncidentResponse:
    """Create a new IncidentCase.

    Enforces:
    - Required evidence fields (binding_id, deployment_stage, deployment_plan_id, …)
    - Enum validation (severity, status, deployment_stage)
    - Uniqueness (duplicate incident_id rejected with 409)

    Write authority: Incident domain only (INC-001).
    """
    incident_id = body.incident_id or f"inc-{uuid.uuid4().hex[:12]}"
    if store.get_incident(incident_id) is not None:
        raise HTTPException(status_code=409, detail=f"IncidentCase '{incident_id}' already exists")

    try:
        created_at = _utc_now()
        inc = IncidentCase(
            incident_id=incident_id,
            title=body.title,
            status=body.status,
            severity=body.severity,
            created_at=created_at,
            binding_id=body.binding_id,
            deployment_stage=body.deployment_stage,
            deployment_plan_id=body.deployment_plan_id,
            capital_pool_id=body.capital_pool_id,
            persona_capital_binding_id=body.persona_capital_binding_id,
            artifact_id=body.artifact_id,
            artifact_version=body.artifact_version,
            runtime_id=body.runtime_id,
            trace_id=body.trace_id,
            telemetry_event_ids=body.telemetry_event_ids,
            reconciliation_ids=body.reconciliation_ids,
            incident_cluster_id=body.incident_cluster_id,
            evidence_summary=body.evidence_summary,
            lineage_ref=body.lineage_ref,
            kind=body.kind,
            metric=body.metric,
            observed=body.observed,
            threshold=body.threshold,
            comparator=body.comparator,
            occurrence_count=body.occurrence_count,
            first_seen_at=body.first_seen_at,
            last_seen_at=body.last_seen_at,
        )
    except (IncidentError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    errors = validate_incident_case(inc)
    if errors:
        raise HTTPException(status_code=422, detail={"validation_errors": errors})
    try:
        reference_validator.validate_incident(inc)
    except CanonicalReferenceError as exc:
        raise HTTPException(status_code=422, detail={"reference_errors": exc.errors})

    try:
        store.create_incident(inc)
    except IncidentConcurrencyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IncidentError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    log.info("Created IncidentCase %s severity=%s binding=%s", incident_id, body.severity, body.binding_id)
    return _to_response(inc)


_SUGGESTION_CONSUMER: Optional[Any] = None
DELIVERED_SUGGESTIONS_PATH = Path(DATA_DIR) / "delivered_suggestions.json"
_DELIVERED_SUGGESTION_INCIDENT_IDS = DurableDeliveredIncidentsStore(DELIVERED_SUGGESTIONS_PATH)
DOWNSTREAM_WORK_PATH = Path(DATA_DIR) / "downstream_pending_work.json"
_DOWNSTREAM_WORK_STORE = DurableDownstreamWorkStore(DOWNSTREAM_WORK_PATH)


def attach_incident_suggestion_consumer(consumer_fn: Any) -> None:
    """Attach a downstream suggestion consumer callback (SD §6.4)."""
    global _SUGGESTION_CONSUMER
    _SUGGESTION_CONSUMER = consumer_fn


def get_incident_suggestion_consumer() -> Optional[Any]:
    return _SUGGESTION_CONSUMER


_DEFAULT_SUGGESTION_STORE: Optional[Any] = None


def _get_default_suggestion_store() -> Any:
    global _DEFAULT_SUGGESTION_STORE
    from services.control_plane.bff.agora.performance.store import PerformanceSuggestionStore
    store_path = os.environ.get("PANTHEON_BFF_AGORA_PERFORMANCE_STORE_PATH")
    if not store_path:
        store_path = str(Path(DATA_DIR) / "agora_performance.sqlite3")
    if _DEFAULT_SUGGESTION_STORE is None or getattr(_DEFAULT_SUGGESTION_STORE, "path", None) != Path(store_path):
        _DEFAULT_SUGGESTION_STORE = PerformanceSuggestionStore(store_path)
    return _DEFAULT_SUGGESTION_STORE


def _canonical_performance_read_model_receiver(topic: str, entity_id: str, payload: Dict[str, Any]) -> None:
    """Canonical production read-model event receiver for performance suggestion events."""
    log.info(
        "Delivered canonical performance read-model event: topic=%s entity_id=%s payload=%s",
        topic,
        entity_id,
        payload,
    )
    store = _get_default_suggestion_store()
    if store is not None and hasattr(store, "mark_event_published"):
        store.mark_event_published(topic, entity_id, payload)


def _wire_canonical_performance_subscriber() -> None:
    try:
        from services.control_plane.bff.agora.performance.consumer import (
            get_canonical_performance_transport,
            register_performance_subscriber,
        )
        transport = get_canonical_performance_transport()
        if _canonical_performance_read_model_receiver not in transport._subscribers:
            register_performance_subscriber(_canonical_performance_read_model_receiver)
    except Exception as exc:
        log.warning("Could not wire canonical performance subscriber: %s", exc)


_wire_canonical_performance_subscriber()


def _build_default_suggestion_consumer() -> Optional[Any]:
    try:
        from services.control_plane.bff.agora.performance.consumer import EvaluationTelemetryConsumer, canonical_performance_publisher
        perf_store = _get_default_suggestion_store()
        eval_consumer = EvaluationTelemetryConsumer(
            store=perf_store,
            publish_event_fn=canonical_performance_publisher,
        )
        return eval_consumer.consume
    except Exception as exc:
        log.exception("Failed building default suggestion consumer: %s", exc)
        return None


@app.post(
    "/api/incidents/consume-threshold",
    response_model=IncidentResponse,
    status_code=201,
    summary="Consume a telemetry threshold breach into an IncidentCase",
)
def consume_threshold_incident(
    response: Response,
    body: Dict[str, Any] = Body(...),
) -> IncidentResponse:
    """Consume a threshold telemetry payload through the Incident domain writer."""
    suggestion_cb = _SUGGESTION_CONSUMER or _build_default_suggestion_consumer()
    consumer = ThresholdTelemetryIncidentConsumer(
        incident_store=store,
        reference_validator=reference_validator,
        suggestion_consumer=suggestion_cb,
        delivered_incident_ids=_DELIVERED_SUGGESTION_INCIDENT_IDS,
        downstream_work_store=_DOWNSTREAM_WORK_STORE,
    )
    try:
        result = consumer.consume(body)
    except CanonicalReferenceError as exc:
        raise HTTPException(status_code=422, detail={"reference_errors": exc.errors})
    except IncidentConsumerRetryableError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except IncidentConsumerError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    if not result.created:
        response.status_code = 200

    log.info(
        "Consumed threshold telemetry into IncidentCase %s created=%s",
        result.incident.incident_id,
        result.created,
    )
    return _to_response(result.incident)


@app.post(
    "/api/incidents/consume-drift-report",
    response_model=IncidentResponse,
    status_code=201,
    summary="Consume a DriftReport threshold breach into a deduped IncidentCase",
)
def consume_drift_report_incident(
    response: Response,
    body: Dict[str, Any] = Body(...),
) -> IncidentResponse:
    """Consume a DriftReport through the Incident domain writer."""
    consumer = DriftReportIncidentConsumer(
        incident_store=store,
        reference_validator=reference_validator,
    )
    try:
        result = consumer.consume(body)
    except CanonicalReferenceError as exc:
        raise HTTPException(status_code=422, detail={"reference_errors": exc.errors})
    except IncidentConsumerRetryableError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except IncidentConsumerError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    if not result.created:
        response.status_code = 200

    log.info(
        "Consumed DriftReport into IncidentCase %s created=%s cluster=%s",
        result.incident.incident_id,
        result.created,
        result.incident_cluster_id,
    )
    return _to_response(result.incident)


@app.post(
    "/api/incidents/consume-infrastructure-health",
    response_model=IncidentResponse,
    status_code=201,
    summary="Consume a non-trading infrastructure-health event into an IncidentCase",
)
def consume_infrastructure_health_incident(
    response: Response,
    body: Dict[str, Any] = Body(...),
) -> IncidentResponse:
    """Consume BFF/downstream infrastructure health through Incident authority.

    This endpoint is deliberately separate from generic ``POST /api/incidents``:
    producers must send the strict infrastructure incident contract and must not
    provide fake RuntimeBinding fields to pass canonical runtime validation.
    """
    raw_status = str(body.get("status") or "open").strip().lower() if isinstance(body, dict) else "open"
    probe_kind = str(body.get("probe_kind") or "").strip().lower() if isinstance(body, dict) else ""
    open_ids_before: set[str] = set()
    if raw_status in {"resolved", "closed"} or probe_kind == "recovery":
        open_ids_before = {
            inc.incident_id
            for inc in store.find_open_incidents()
            if is_infrastructure_health_incident(inc)
        }

    consumer = InfrastructureHealthIncidentConsumer(incident_store=store)
    try:
        result = consumer.consume(body)
    except IncidentConsumerError as exc:
        detail = str(exc)
        status_code = 409 if "conflicts with an existing infrastructure incident" in detail else 422
        raise HTTPException(status_code=status_code, detail=detail)

    if open_ids_before:
        for inc_id in sorted(open_ids_before):
            inc_after = store.get_incident(inc_id)
            if inc_after is not None and inc_after.status in _TERMINAL_INCIDENT_STATUSES:
                try:
                    prepared = _prepare_postmortem_delivery(inc_id)
                    outbox_store.activate(prepared)
                except Exception:
                    log.exception("AUDIT: Could not activate outbox for recovered infrastructure incident %s", inc_id)

    if not result.created:
        response.status_code = 200

    log.info(
        "Consumed infrastructure health into IncidentCase %s created=%s",
        result.incident.incident_id,
        result.created,
    )
    return _to_response(result.incident)


@app.post(
    "/api/incidents/reconcile-infrastructure-health",
    summary="Resolve open infrastructure incidents whose component is healthy and unreferenced by the BFF ledger",
)
def reconcile_infrastructure_health_incidents(
    body: Dict[str, Any] = Body(default_factory=dict),
) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="reconcile payload must be an object")
    raw_components = body.get("healthy_components")
    if raw_components is None:
        raw_components = body.get("components") or []
    if not isinstance(raw_components, list):
        raise HTTPException(status_code=422, detail="healthy_components must be a list")
    raw_referenced = body.get("referenced_incident_ids") or []
    if not isinstance(raw_referenced, list):
        raise HTTPException(status_code=422, detail="referenced_incident_ids must be a list")

    resolved_at = str(body.get("resolved_at") or body.get("observed_at") or _utc_now()).strip() or _utc_now()
    source_event_id = str(body.get("source_event_id") or "").strip()
    resolution_reason = (
        str(body.get("resolution_reason") or ORPHAN_RECOVERED_RESOLUTION_REASON).strip()
        or ORPHAN_RECOVERED_RESOLUTION_REASON
    )
    resolved = reconcile_orphaned_infrastructure_incidents(
        healthy_components=[str(item) for item in raw_components if str(item or "").strip()],
        referenced_incident_ids=[str(item) for item in raw_referenced if str(item or "").strip()],
        resolved_at=resolved_at,
        telemetry_event_ids=[source_event_id] if source_event_id else [],
        resolution_reason=resolution_reason,
    )
    return {
        "resolved_count": len(resolved),
        "resolved_incident_ids": [inc.incident_id for inc in resolved],
        "resolution_reason": resolution_reason,
        "incidents": [_to_response(inc).model_dump() for inc in resolved],
    }


@app.post(
    "/api/incidents/consume-agent-finding",
    response_model=IncidentResponse,
    status_code=201,
    summary="Consume a monitor-agent finding, deduped by fingerprint or stable reference",
)
def consume_agent_finding_incident(
    response: Response,
    body: Dict[str, Any] = Body(...),
) -> IncidentResponse:
    """Open an incident for an agent finding, or merge into the open one.

    A finding that names the stable reference of an open monitor-agent finding
    incident (or matches its canonical finding cluster) merges into that
    incident's evidence and never opens a duplicate.
    """
    resolve_stale_agent_finding_incidents(
        now=_parse_iso_utc_or_now(body.get("observed_at") if isinstance(body, dict) else None)
    )
    try:
        fingerprint = str(body.get("fingerprint") or "").strip()
        incident_id_ref = str(body.get("incident_id") or body.get("ref") or "").strip()
        snapshot_ref = str(body.get("snapshot_ref") or "").strip()
        rationale = str(body.get("rationale") or "").strip()
        title = str(body.get("title") or "").strip()
        observed_at = str(body.get("observed_at") or _utc_now()).strip()
        if not (fingerprint and snapshot_ref and rationale and title):
            raise IncidentConsumerError(
                "fingerprint, snapshot_ref, rationale and title are required"
            )
        canonical_key = canonical_monitor_agent_finding_key(fingerprint, title, rationale)
        digest = uuid.uuid5(uuid.NAMESPACE_URL, canonical_key).hex[:12]
        finding_payload = {
            **body,
            "fingerprint": fingerprint,
            "canonical_key": canonical_key,
            "snapshot_ref": snapshot_ref,
            "rationale": rationale,
            "title": title,
            "observed_at": observed_at,
            "tenant_id": str(body.get("tenant_id") or os.getenv("PANTHEON_TENANT_ID") or "default"),
        }
        incoming = build_incident_from_agent_finding_payload(
            finding_payload,
            incident_id=f"agent-{digest}-0000",
        )
    except (IncidentConsumerError, IncidentError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    # Atomic dedupe: incident ids are sequential per canonical key, so two racing
    # creators pick the same id and the store's own create guard lets exactly one
    # win; the loser loops back and merges into the winner's open incident.
    prefix = f"agent-{digest}-"
    for _ in range(5):
        # Sequence is read before the open check: a creator that lost the race
        # either sees the winner's open incident or collides on the same id.
        seq = store.count_incidents_with_id_prefix(prefix)
        matched = _match_open_agent_finding_incident(
            store.find_open_incidents(),
            incoming=incoming,
            fingerprint=fingerprint,
            canonical_key=canonical_key,
            incident_id_ref=incident_id_ref,
        )
        if matched is not None:
            merged = store.merge_incident_evidence(matched.incident_id, incoming)
            response.status_code = 200
            log.info("Merged agent finding into IncidentCase %s", merged.incident_id)
            return _to_response(merged)
        candidate = build_incident_from_agent_finding_payload(
            finding_payload,
            incident_id=f"{prefix}{seq:04d}",
        )
        try:
            created = store.create_incident(candidate)
        except IncidentError:
            continue
        log.info("Created IncidentCase %s from agent finding", created.incident_id)
        return _to_response(created)
    raise HTTPException(status_code=409, detail="could not dedupe agent finding")


# ---------------------------------------------------------------------------
# Routes — list / lookup
# ---------------------------------------------------------------------------

LIST_INCIDENTS_DEFAULT_LIMIT = 1000


@app.get(
    "/api/incidents",
    response_model=List[IncidentResponse],
    summary="List incidents",
)
def list_incidents(
    binding_id: Optional[str] = Query(None, description="Filter by RuntimeBinding ID"),
    capital_pool_id: Optional[str] = Query(None, description="Filter by CapitalPool ID"),
    status: Optional[str] = Query(None, description="Filter by status"),
    severity: Optional[str] = Query(None, description="Filter by severity"),
    open_only: bool = Query(False, description="Return only open+investigating incidents"),
    limit: Optional[int] = Query(None, ge=1, le=5000, description="Page size; defaults to 1000 unless open_only"),
) -> List[IncidentResponse]:
    """List IncidentCases with optional filters.  Most-recent first."""
    resolve_stale_agent_finding_incidents()
    # Filters run in the store so memory is bounded by the match set (open
    # cases for open_only) or the page cap, never by total stored history.
    effective_limit = limit if limit is not None else (
        None if open_only else LIST_INCIDENTS_DEFAULT_LIMIT
    )
    incidents = store.query_incidents(
        binding_id=binding_id,
        capital_pool_id=capital_pool_id,
        status=status,
        severity=severity,
        open_only=open_only,
        limit=effective_limit,
    )
    return [_to_response(i) for i in incidents]


_SINGLE_READ_SWEEP_LOCK = threading.Lock()
_single_read_sweep_last: Optional[float] = None


def _resolve_stale_for_single_read() -> None:
    """Run the stale-finding pass for GET /api/incidents/{id} at most once per interval.

    The evolution journal reads up to 100 linked incidents per cold request; each
    GET used to repeat the whole-store stale scan.  Maximum delay: a stale
    monitor-agent finding may be returned as open by this single-record GET for at
    most INCIDENTS_SINGLE_READ_SWEEP_INTERVAL_SECONDS (default 5) after it becomes
    stale; list, operator-payload, consume and outbox paths still sweep every call,
    and the resolution result is identical.  0 restores a sweep on every GET.
    """
    global _single_read_sweep_last
    try:
        interval = float(os.getenv("INCIDENTS_SINGLE_READ_SWEEP_INTERVAL_SECONDS", "5"))
    except (TypeError, ValueError):
        interval = 5.0
    if interval > 0:
        with _SINGLE_READ_SWEEP_LOCK:
            now = time.monotonic()
            if _single_read_sweep_last is not None and 0 <= now - _single_read_sweep_last < interval:
                return
            _single_read_sweep_last = now
    resolve_stale_agent_finding_incidents()


@app.get(
    "/api/incidents/{incident_id}",
    response_model=IncidentResponse,
    summary="Get a single IncidentCase",
)
def get_incident(incident_id: str) -> IncidentResponse:
    _resolve_stale_for_single_read()
    return _to_response(_get_or_404(incident_id))


# ---------------------------------------------------------------------------
# Routes — status transitions
# ---------------------------------------------------------------------------

_TERMINAL_INCIDENT_STATUSES = {"resolved", "closed"}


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


def _incident_delivery_ids(incident_id: str) -> tuple[str, str, str]:
    digest = sha256_checksum({"incident_id": incident_id, "transition": "terminal"})[:24]
    return (
        f"evt-incident-terminal-{digest}",
        f"idmp-incident-terminal-{digest}",
        f"outbox-incident-terminal-{digest}",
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


def _is_legacy_direct_close_intent(
    existing: ReliableOutboxRecord,
    *,
    incoming_record: OutboxRecord,
    transition: Dict[str, Any],
) -> bool:
    """Recognize the inert direct-close intent emitted before normalization.

    PR #3682 used the same terminal-boundary IDs but copied the requested
    direct-close status into the event payload. A crash or losing domain CAS
    could leave that exact intent prepared while the Incident stayed open.
    Adopt only that historical shape; every other divergent identity still
    fails closed through ``ReliableOutboxStore.prepare``.
    """

    expected_payload = {
        "incident_id": incoming_record.event.aggregate_id,
        "terminal_status": "closed",
    }
    incoming_payload = {
        "incident_id": incoming_record.event.aggregate_id,
        "terminal_status": "resolved",
    }
    stable_event_fields = (
        "event_id",
        "event_type",
        "aggregate_type",
        "aggregate_id",
        "sequence_no",
        "idempotency_key",
        "causal_parent_id",
        "producer_service",
        "schema_ref",
        "schema_version",
    )
    return (
        existing.status == OutboxRecordStatus.PENDING
        and not existing.delivery_ready
        and existing.claim_token is None
        and existing.delivery_attempts == 0
        and existing.last_error is None
        and existing.next_attempt_at is None
        and existing.redrive_count == 0
        and existing.owner_service == incoming_record.owner_service
        and existing.record.schema_version == incoming_record.schema_version
        and dict(existing.transition or {}) == transition
        and dict(existing.event.payload) == expected_payload
        and dict(incoming_record.event.payload) == incoming_payload
        and all(
            getattr(existing.event, field) == getattr(incoming_record.event, field)
            for field in stable_event_fields
        )
    )


def _prepare_postmortem_delivery(incident_id: str) -> ReliableOutboxRecord:
    incident = store.get_incident(incident_id)
    if incident is None:
        raise ValueError(f"incident not found while preparing delivery: {incident_id}")
    event_id, idempotency_key, outbox_id = _incident_delivery_ids(incident_id)
    trace = TraceContext.new(
        environment=EnvironmentScope(name=_delivery_environment(incident.deployment_stage)),
        source_system="incident-svc",
        idempotency_key=idempotency_key,
    )
    event = EventEnvelope(
        event_id=event_id,
        event_type="incident.resolved",
        aggregate_type="incident",
        aggregate_id=incident_id,
        sequence_no=1,
        trace=trace,
        # The deterministic event represents the first terminal boundary, not
        # a request attempt.  Keep the legacy-compatible ``resolved`` value
        # stable so failed resolve and later direct-close attempts can reuse
        # one durable intent without an identity collision.
        payload={"incident_id": incident_id, "terminal_status": "resolved"},
        idempotency_key=idempotency_key,
        producer_service="incident-svc",
    )
    record = OutboxRecord(
        outbox_id=outbox_id,
        owner_service="incident-svc",
        event=event,
    )
    transition = {
        "aggregate_type": "incident",
        "aggregate_id": incident_id,
        "expected_statuses": sorted(_TERMINAL_INCIDENT_STATUSES),
    }
    try:
        prepared = outbox_store.prepare(record=record, transition=transition)
    except ValueError:
        existing = outbox_store.get(outbox_id)
        if existing is None or not _is_legacy_direct_close_intent(
            existing,
            incoming_record=record,
            transition=transition,
        ):
            raise
        prepared = existing
        log.warning(
            "AUDIT: Adopted legacy prepared direct-close intent %s for incident %s",
            outbox_id,
            incident_id,
        )
    log.info("AUDIT: Prepared resolved incident %s in outbox %s", incident_id, outbox_id)
    return prepared


def _incident_transition_applied(transition: Dict[str, Any]) -> bool:
    if transition.get("aggregate_type") != "incident":
        return False
    incident_id = str(transition.get("aggregate_id") or "")
    incident = store.get_incident(incident_id)
    expected = set(transition.get("expected_statuses") or [])
    return incident is not None and incident.status in expected


def reconcile_incidents_outbox() -> int:
    return reconcile_prepared(outbox_store, transition_applied=_incident_transition_applied)


def _repair_prepared_after_transition_conflict(record: ReliableOutboxRecord) -> None:
    """Activate a winning terminal transition or preserve its future intent.

    A nonterminal conflict cannot safely delete the deterministic record: a
    concurrent terminal winner may already have reused the exact prepared
    snapshot and be between its domain CAS and activation.  The transition-
    neutral intent stays inert until a later terminal commit activates it.
    """

    try:
        if _incident_transition_applied(dict(record.transition or {})):
            outbox_store.activate(record)
        else:
            log.info(
                "AUDIT: Preserved prepared incident intent %s after nonterminal CAS conflict",
                record.outbox_id,
            )
    except Exception:
        # Preserve the original domain conflict for the caller.  The exact
        # compare/activate operation above cannot regress a concurrently
        # advanced outbox record.
        log.exception(
            "AUDIT: Could not reconcile losing prepared incident intent %s",
            record.outbox_id,
        )


# background delivery loop for incidents
async def process_incidents_outbox():
    resolve_stale_agent_finding_incidents()
    reconcile_incidents_outbox()
    records = outbox_store.claim_due(
        worker_id="incidents-outbox-worker",
        lease_seconds=_positive_int_env("INCIDENTS_OUTBOX_CLAIM_SECONDS", 30),
    )
    if not records:
        return

    import httpx
    postmortems_url = os.getenv("POSTMORTEMS_URL", "http://localhost:8091").strip()
    url = f"{postmortems_url}/api/postmortems/consume-resolved-incident"
    max_attempts = _positive_int_env("INCIDENTS_OUTBOX_MAX_ATTEMPTS", 8)
    base_delay = _nonnegative_float_env("INCIDENTS_OUTBOX_BACKOFF_BASE_SECONDS", 1.0)

    async with httpx.AsyncClient(timeout=5.0) as client:
        for record in records:
            incident_id = record.event.payload.get("incident_id")
            log.info("AUDIT: Outbox worker attempting delivery of resolved incident %s to %s", incident_id, url)

            try:
                resp = await client.post(
                    url,
                    json={"incident_id": incident_id, "event": record.event.to_dict()},
                )
                if resp.status_code in {200, 201}:
                    log.info("AUDIT: Successfully delivered resolved incident %s to postmortems via outbox. Status: %d", incident_id, resp.status_code)
                    applied, canonical = outbox_store.complete_published(record)
                    if not applied:
                        log.warning(
                            "AUDIT: Ignored stale success completion for incident outbox %s; canonical status=%s",
                            record.outbox_id,
                            canonical.status,
                        )
                else:
                    err_msg = f"status_code={resp.status_code} body={resp.text}"
                    log.warning("AUDIT: Outbox delivery attempt %d for resolved incident %s returned error: %s", record.delivery_attempts + 1, incident_id, err_msg)
                    applied, canonical = outbox_store.complete_failed(
                        record,
                        err_msg,
                        max_attempts=max_attempts,
                        base_delay_seconds=base_delay,
                        permanent=resp.status_code in {400, 409, 422},
                    )
                    if not applied:
                        log.warning(
                            "AUDIT: Ignored stale failure completion for incident outbox %s; canonical status=%s",
                            record.outbox_id,
                            canonical.status,
                        )
            except Exception as exc:
                err_msg = describe_exception(exc)
                log.warning("AUDIT: Outbox delivery attempt %d for resolved incident %s failed with exception: %s", record.delivery_attempts + 1, incident_id, err_msg)
                applied, canonical = outbox_store.complete_failed(
                    record,
                    err_msg,
                    max_attempts=max_attempts,
                    base_delay_seconds=base_delay,
                )
                if not applied:
                    log.warning(
                        "AUDIT: Ignored stale exception completion for incident outbox %s; canonical status=%s",
                        record.outbox_id,
                        canonical.status,
                    )

async def incidents_outbox_loop():
    while True:
        try:
            await process_incidents_outbox()
        except Exception as exc:
            log.exception("Error in incidents outbox delivery loop: %s", exc)
        await asyncio.sleep(_nonnegative_float_env("INCIDENTS_OUTBOX_POLL_SECONDS", 2.0))

def sweep_legacy_store_stale_temps(data_dir: str | Path | None = None) -> List[Path]:
    """Remove stale temp siblings for incident JSON stores under their existing locks."""
    root = Path(data_dir) if data_dir is not None else Path(DATA_DIR)
    removed: List[Path] = []
    targets = (
        (root / "incidents_outbox.json", ()),
        (root / "incidents.json", ()),
        (root / "delivered_suggestions.json", ("delivered_suggestions.tmp",)),
        (root / "downstream_pending_work.json", ("downstream_pending_work.tmp",)),
    )
    for target, legacy_names in targets:
        try:
            removed.extend(
                sweep_locked_stale_temp_siblings(
                    target,
                    lock_path=target.with_name(f".{target.name}.lock"),
                    keep_newer=True,
                    legacy_names=legacy_names,
                )
            )
        except OSError as exc:
            log.warning("Failed sweeping stale temp siblings for %s: %s", target, exc)
    return removed


@app.on_event("startup")
def start_incidents_outbox_worker():
    _wire_canonical_performance_subscriber()
    sweep_legacy_store_stale_temps()
    import sys
    if "pytest" in sys.modules or os.getenv("PYTEST_CURRENT_TEST"):
        return
    asyncio.create_task(incidents_outbox_loop())


@app.post("/api/incidents/outbox/{outbox_id}/redrive")
def redrive_incident_outbox(
    outbox_id: str,
    body: Dict[str, Any] = Body(...),
    redrive_token: Optional[str] = Header(None, alias="X-Pantheon-Outbox-Redrive-Token"),
) -> Dict[str, Any]:
    expected_token = os.getenv("INCIDENTS_OUTBOX_REDRIVE_TOKEN", "").strip()
    if not expected_token:
        raise HTTPException(status_code=503, detail="incident outbox redrive is not configured")
    if not redrive_token or not secrets.compare_digest(redrive_token, expected_token):
        raise HTTPException(status_code=403, detail="invalid incident outbox redrive token")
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
    log.warning("AUDIT: Redrove incident outbox %s by %s:%s", outbox_id, actor_role, actor_id)
    return record.to_dict()


def _resolve_sibling_open_infrastructure_incidents(
    primary: IncidentCase,
    *,
    new_status: str,
    telemetry_event_ids: List[str],
    resolution_reason: str = ORPHAN_RECOVERED_RESOLUTION_REASON,
) -> List[IncidentCase]:
    if new_status not in _TERMINAL_INCIDENT_STATUSES:
        return []
    if not is_infrastructure_health_incident(primary):
        return []
    if not hasattr(store, "find_open_infrastructure_incidents_for_component"):
        return []
    component = extract_infrastructure_incident_component(primary) or ""
    siblings = store.find_open_infrastructure_incidents_for_component(
        component,
        cluster_id=primary.incident_cluster_id,
    )
    resolved_siblings: List[IncidentCase] = []
    for sibling in siblings:
        if sibling.incident_id == primary.incident_id:
            continue
        prepared_sib: ReliableOutboxRecord | None = None
        try:
            prepared_sib = _prepare_postmortem_delivery(sibling.incident_id)
            updated_sib = store.update_incident_status(
                sibling.incident_id,
                new_status,
                resolved_at=primary.resolved_at or sibling.resolved_at,
                telemetry_event_ids=telemetry_event_ids,
                resolution_reason=resolution_reason,
                expected_snapshot=sibling.to_dict(),
            )
            outbox_store.activate(prepared_sib)
            resolved_siblings.append(updated_sib)
            log.info(
                "Resolved sibling open infrastructure IncidentCase %s for component=%s reason=%s",
                sibling.incident_id,
                component,
                resolution_reason,
            )
        except Exception:
            if prepared_sib is not None:
                _repair_prepared_after_transition_conflict(prepared_sib)
            log.exception(
                "AUDIT: Could not resolve sibling infrastructure incident %s for component=%s",
                sibling.incident_id,
                component,
            )
    return resolved_siblings


def reconcile_orphaned_infrastructure_incidents(
    *,
    healthy_components: List[str],
    referenced_incident_ids: Optional[List[str]] = None,
    resolved_at: Optional[str] = None,
    telemetry_event_ids: Optional[List[str]] = None,
    resolution_reason: str = ORPHAN_RECOVERED_RESOLUTION_REASON,
) -> List[IncidentCase]:
    """Resolve open infrastructure incidents whose component is healthy and unreferenced by the BFF ledger."""
    healthy_set = {
        normalize_infrastructure_component(item)
        for item in (healthy_components or [])
        if normalize_infrastructure_component(item)
    }
    if not healthy_set:
        return []
    if hasattr(store, "has_orphaned_infrastructure_incidents") and not store.has_orphaned_infrastructure_incidents(
        healthy_components=healthy_components,
        referenced_incident_ids=referenced_incident_ids,
    ):
        return []
    referenced_set = {
        str(item or "").strip()
        for item in (referenced_incident_ids or [])
        if str(item or "").strip()
    }
    resolved_iso = str(resolved_at or _utc_now()).strip() or _utc_now()
    reason_clean = (
        str(resolution_reason or ORPHAN_RECOVERED_RESOLUTION_REASON).strip()
        or ORPHAN_RECOVERED_RESOLUTION_REASON
    )
    events = list(telemetry_event_ids or [])

    candidates = sorted(
        store.find_open_incidents(),
        key=lambda item: (item.created_at, item.incident_id),
    )
    resolved: List[IncidentCase] = []
    for inc in candidates:
        if not inc.is_open() or not is_infrastructure_health_incident(inc):
            continue
        comp = extract_infrastructure_incident_component(inc)
        if not comp or comp not in healthy_set:
            continue
        if extract_infrastructure_incident_referenced_ids(inc) & referenced_set:
            continue
        prepared: ReliableOutboxRecord | None = None
        try:
            prepared = _prepare_postmortem_delivery(inc.incident_id)
            updated = store.update_incident_status(
                inc.incident_id,
                IncidentStatus.RESOLVED.value,
                resolved_at=inc.resolved_at or resolved_iso,
                telemetry_event_ids=events,
                resolution_reason=reason_clean,
                expected_snapshot=inc.to_dict(),
            )
            outbox_store.activate(prepared)
            resolved.append(updated)
            log.info(
                "Resolved orphaned infrastructure IncidentCase %s component=%s reason=%s",
                inc.incident_id,
                comp,
                reason_clean,
            )
        except Exception:
            if prepared is not None:
                _repair_prepared_after_transition_conflict(prepared)
            log.exception(
                "AUDIT: Could not resolve orphaned infrastructure incident %s",
                inc.incident_id,
            )
    return resolved


@app.post(
    "/api/incidents/{incident_id}/status",
    response_model=IncidentResponse,
    summary="Transition incident status",
)
def update_status(
    incident_id: str,
    body: UpdateIncidentStatusRequest,
) -> IncidentResponse:
    """Transition an IncidentCase to a new status.

    Lifecycle: open → investigating → resolved → closed

    resolved_at is auto-set when transitioning to resolved or closed.
    """
    previous = _get_or_404(incident_id)
    target_incident_id = previous.incident_id
    crosses_terminal_boundary = (
        previous.status not in _TERMINAL_INCIDENT_STATUSES
        and body.status in _TERMINAL_INCIDENT_STATUSES
    )
    prepared: ReliableOutboxRecord | None = None
    if crosses_terminal_boundary:
        try:
            prepared = _prepare_postmortem_delivery(target_incident_id)
        except Exception as exc:
            log.exception("AUDIT: Could not prepare incident outbox for %s", target_incident_id)
            raise HTTPException(
                status_code=503,
                detail=f"incident status not changed because delivery intent could not be persisted: {exc}",
            ) from exc
    telemetry_events = [
        *([body.source_event_id] if body.source_event_id else []),
        *body.telemetry_event_ids,
    ]
    extra_reason = getattr(body, "resolution_reason", None) or (
        dict(getattr(body, "__pydantic_extra__", None) or {}).get("resolution_reason")
    )
    try:
        updated = store.update_incident_status(
            target_incident_id,
            body.status,
            resolved_at=body.resolved_at or previous.resolved_at,
            telemetry_event_ids=telemetry_events,
            resolution_reason=str(extra_reason).strip() if extra_reason else None,
            expected_snapshot=previous.to_dict(),
        )
    except IncidentError as exc:
        if prepared is not None:
            _repair_prepared_after_transition_conflict(prepared)
        status_code = 409 if "changed concurrently" in str(exc) else 400
        raise HTTPException(status_code=status_code, detail=str(exc))

    log.info("IncidentCase %s → status=%s", target_incident_id, body.status)

    if prepared is not None:
        try:
            outbox_store.activate(prepared)
        except Exception as exc:
            log.exception(
                "AUDIT: Incident %s transitioned but its durable prepared outbox could not be activated",
                target_incident_id,
            )
            raise HTTPException(
                status_code=503,
                detail=(
                    "incident status changed and durable delivery intent is awaiting reconciliation: "
                    f"{exc}"
                ),
            ) from exc

    if body.status in _TERMINAL_INCIDENT_STATUSES and is_infrastructure_health_incident(updated):
        _resolve_sibling_open_infrastructure_incidents(
            updated,
            new_status=body.status,
            telemetry_event_ids=telemetry_events,
            resolution_reason=str(extra_reason or ORPHAN_RECOVERED_RESOLUTION_REASON).strip()
            or ORPHAN_RECOVERED_RESOLUTION_REASON,
        )

    return _to_response(updated)


RUNTIME_BINDING_RETIRED_RESOLUTION_REASON = "runtime_binding_retired"


class ResolveRetiredBindingRequest(BaseModel):
    binding_id: str
    retired_at: Optional[str] = None


class _RetirementStatusRequest(UpdateIncidentStatusRequest):
    resolution_reason: Optional[str] = None


@app.post(
    "/api/incidents/resolve-retired-binding",
    summary="Resolve open drift incidents of a retired RuntimeBinding",
)
def resolve_retired_binding_drift_incidents(
    body: ResolveRetiredBindingRequest,
) -> Dict[str, Any]:
    """Resolve every open drift incident of a binding that runtime-manager retired.

    A retired binding can no longer drift, so its drift incidents must not stay
    on the human inbox. Only drift-cluster incidents are touched; the
    resolution reason names the retirement.
    """
    binding_id = body.binding_id.strip()
    if not binding_id:
        raise HTTPException(status_code=400, detail="binding_id is required")
    resolved_ids: List[str] = []
    for inc in store.query_incidents(binding_id=binding_id, open_only=True):
        if not str(inc.incident_cluster_id or "").startswith("drift:"):
            continue
        update_status(
            inc.incident_id,
            _RetirementStatusRequest(
                status="resolved",
                resolved_at=body.retired_at,
                resolution_reason=RUNTIME_BINDING_RETIRED_RESOLUTION_REASON,
            ),
        )
        resolved_ids.append(inc.incident_id)
    log.info("Resolved %d drift incidents of retired binding %s", len(resolved_ids), binding_id)
    return {
        "binding_id": binding_id,
        "resolution_reason": RUNTIME_BINDING_RETIRED_RESOLUTION_REASON,
        "resolved_incident_ids": resolved_ids,
    }


# ---------------------------------------------------------------------------
# Routes — operator payload
# ---------------------------------------------------------------------------

@app.get(
    "/api/incidents/{incident_id}/operator-payload",
    response_model=OperatorIncidentPayload,
    summary="Operator payload: enriched incident view with evidence and linkage",
)
def get_operator_payload(incident_id: str) -> OperatorIncidentPayload:
    """Return the enriched OperatorIncidentPayload for an incident.

    Includes all canonical evidence fields and, when available, postmortem
    linkage and evolution-decision reference so the operator console can render
    the full incident chain without cross-service joins.
    """
    resolve_stale_agent_finding_incidents()
    inc = _get_or_404(incident_id)

    # Look up postmortem linkage in the same store
    pm = store.find_postmortem_for_incident(incident_id)
    postmortem_id: Optional[str] = pm.postmortem_id if pm else None
    linked_evolution_decision_id: Optional[str] = (
        pm.linked_evolution_decision_id if pm else None
    )

    inc_dict = inc.to_dict()
    inc_dict.setdefault("telemetry_event_ids", [])
    inc_dict.setdefault("reconciliation_ids", [])
    derived = derive_incident_summary_fields(inc_dict)
    for key, value in derived.items():
        if inc_dict.get(key) is None and value is not None:
            inc_dict[key] = value

    return OperatorIncidentPayload(
        **inc_dict,
        is_open=inc.is_open(),
        postmortem_id=postmortem_id,
        linked_evolution_decision_id=linked_evolution_decision_id,
    )


# ---------------------------------------------------------------------------
# Routes — Agora performance suggestions (agora-chain-001)
# ---------------------------------------------------------------------------

@app.get(
    "/api/incidents/agora/performance/suggestions",
    summary="List Agora performance adjustment suggestions",
)
def list_agora_performance_suggestions(
    tenant_id: Optional[str] = Query(None),
    strategy_id: Optional[str] = Query(None),
    owner_user_id: Optional[str] = Query(None),
    period: Optional[str] = Query(None),
) -> Dict[str, Any]:
    store = _get_default_suggestion_store()
    suggestions = store.list_suggestions(
        tenant_id=tenant_id,
        strategy_id=strategy_id,
        owner_user_id=owner_user_id,
        period=period,
    )
    return {"suggestions": suggestions}


@app.get(
    "/api/incidents/agora/performance/suggestions/{suggestion_id}",
    summary="Get an Agora performance adjustment suggestion",
)
def get_agora_performance_suggestion(
    suggestion_id: str,
    tenant_id: Optional[str] = Query(None),
    strategy_id: Optional[str] = Query(None),
    owner_user_id: Optional[str] = Query(None),
) -> Dict[str, Any]:
    store = _get_default_suggestion_store()
    suggestion = store.get_suggestion(
        tenant_id=tenant_id or "",
        strategy_id=strategy_id,
        suggestion_id=suggestion_id,
        owner_user_id=owner_user_id,
    )
    if suggestion is None:
        raise HTTPException(status_code=404, detail="suggestion not found")
    return {"suggestion": suggestion}


@app.post(
    "/api/incidents/agora/performance/suggestions/{suggestion_id}/actions",
    summary="Act on an Agora performance adjustment suggestion",
)
def act_on_agora_performance_suggestion(
    suggestion_id: str,
    body: Dict[str, Any] = Body(...),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> Dict[str, Any]:
    from services.control_plane.bff.agora.performance.store import (
        PerformanceSuggestionConflict,
        PerformanceSuggestionNotFound,
    )
    key = idempotency_key or body.get("idempotency_key")
    if not key or len(str(key).strip()) < 8:
        raise HTTPException(
            status_code=400,
            detail="Idempotency-Key header or body field must contain at least 8 characters",
        )
    store = _get_default_suggestion_store()
    try:
        receipt, replayed = store.act(
            tenant_id=body.get("tenant_id", ""),
            owner_user_id=body.get("owner_user_id", ""),
            strategy_id=body.get("strategy_id", ""),
            suggestion_id=suggestion_id,
            action=body.get("action", ""),
            expected_version=int(body.get("expected_version", 1)),
            reason=body.get("reason"),
            actor_id=body.get("actor_id", "operator"),
            idempotency_key=str(key).strip(),
            recorded_at=body.get("recorded_at") or datetime.now(timezone.utc).isoformat(),
        )
    except PerformanceSuggestionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PerformanceSuggestionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return {"receipt": receipt, "idempotent_replay": replayed}


@app.get(
    "/api/incidents/agora/performance/action-receipts/{receipt_id}",
    summary="Get an Agora performance suggestion action receipt",
)
def get_agora_performance_action_receipt(
    receipt_id: str,
    tenant_id: Optional[str] = Query(None),
    owner_user_id: Optional[str] = Query(None),
) -> Dict[str, Any]:
    store = _get_default_suggestion_store()
    receipt = store.get_receipt(
        tenant_id=tenant_id or "",
        owner_user_id=owner_user_id or "",
        receipt_id=receipt_id,
    )
    if receipt is None:
        raise HTTPException(status_code=404, detail="suggestion action receipt not found")
    return {"receipt": receipt}


@app.get(
    "/api/incidents/agora/performance/suggestions/{suggestion_id}/audit-events",
    summary="List audit events for an Agora performance suggestion",
)
def list_agora_performance_audit_events(
    suggestion_id: str,
    tenant_id: Optional[str] = Query(None),
    owner_user_id: Optional[str] = Query(None),
) -> Dict[str, Any]:
    store = _get_default_suggestion_store()
    events = store.list_audit_events(
        tenant_id=tenant_id or "",
        owner_user_id=owner_user_id or "",
        suggestion_id=suggestion_id,
    )
    return {"audit_events": events}


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@app.get("/__health__", summary="Liveness probe")
def health():
    return {"status": "ok", "service": "incidents"}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8090"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
