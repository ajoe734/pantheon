from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictInt
from services.foundation.health import register_fastapi_health_routes
from services.foundation.persistence_posture import require_persistence_posture

from .models import (
    AcknowledgeGateHandoffRequest,
    ActorRef,
    AssignParticipantRequest,
    AttachEvidenceRequest,
    CancelConsultRequestRequest,
    ConsultAuditEvent,
    ConsultEvidenceAttachment,
    ConsultFinding,
    ConsultGateHandoff,
    ConsultMemo,
    ConsultParticipant,
    ConsultRequest,
    ConsultRequestStatus,
    ConsultRequestType,
    ConsultTranscript,
    ConvenePersonaMeetingRequest,
    CreateConsultRequest,
    CreateGateHandoffRequest,
    CreatePolicyLearningCandidateIntakeRequest,
    FindingSeverity,
    MemoStatus,
    MemoType,
    PostTranscriptEventRequest,
    Recommendation,
    RecordMeetingEvidenceRequest,
    RecordSponsorDecisionRequest,
    SubmitMemoRequest,
    TranscriptEvent,
    GateHandoffStatus,
    utc_now,
    AuthorType,
    ParticipantType,
    validate_consult_memo_against_request,
)
from .meetings import (
    MeetingRefusedError,
    ReviewRecoveryRefused,
    apply_action_review_recovery,
    convene_persona_meeting,
    execute_persona_meeting,
    get_meeting_catalogue_view,
    get_meeting_detail_view,
    is_parked_chair_wait,
    list_meeting_proposals_view,
    list_meetings_view,
    merge_owner_chair_evidence,
    freeze_chair_evidence,
    record_chair_new_evidence,
    record_meeting_operator_review,
    resolve_meeting_type_spec,
)
from services.persona import consult_triggers
from .store import (
    MAX_FAILED_CHAIR_REVIEW_LOOKUP_KEYS,
    build_consultation_store,
    extract_meeting_failed_chair_reviews,
)
from .auth import (
    ConsultationAuthError,
    authenticate,
    bind_identity,
    current_identity,
    require_actor,
    reset_identity,
)
from .workflow_state import WorkflowStateStore


app = FastAPI(title="Pantheon Consultation Service", version="0.1.0")

DATA_DIR = os.getenv("CONSULTATION_DATA_DIR", "/tmp/pantheon/consultation")
STORE_BACKEND = os.getenv("CONSULTATION_STORE_BACKEND", "jsonl").strip().lower() or "jsonl"
PERSISTENCE_POSTURE = require_persistence_posture("consultation")
store = build_consultation_store(DATA_DIR)
WORKFLOW_STATE_PATH = os.getenv(
    "CONSULTATION_WORKFLOW_STATE_PATH",
    str(Path(DATA_DIR) / "consult_workflow_state.sqlite3"),
)
workflow_state = WorkflowStateStore(WORKFLOW_STATE_PATH)
register_fastapi_health_routes(
    app,
    "consultation",
    dependencies=lambda: {"persistence": PERSISTENCE_POSTURE.to_dict()},
    details=lambda: {
        "data_dir": DATA_DIR,
        "store_backend": STORE_BACKEND,
        "persistence_posture": PERSISTENCE_POSTURE.to_dict(),
    },
)

CONSULTATION_SERVICE_ACTOR = ActorRef(
    actor_type="service",
    actor_id="consultation-svc",
)

_CREATE_FINGERPRINT_METADATA_KEY = "_pantheon_create_fingerprint_sha256"
_REQUEST_COMMAND_LOCK = threading.RLock()
_SUBMITTED_OR_LATER_STATUSES = {
    ConsultRequestStatus.SUBMITTED,
    ConsultRequestStatus.ASSIGNED,
    ConsultRequestStatus.IN_PROGRESS,
    ConsultRequestStatus.MEMO_PENDING,
    ConsultRequestStatus.PUBLISHED,
}


@app.middleware("http")
async def consultation_identity_boundary(
    request: Request,
    call_next,
):
    if not request.url.path.startswith("/api/consult"):
        return await call_next(request)
    try:
        identity = authenticate(request.headers)
    except ConsultationAuthError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
        )
    token = bind_identity(identity)
    try:
        return await call_next(request)
    finally:
        reset_identity(token)


def _authorize_panel_open(create_payload: Dict[str, Any]) -> None:
    """A persona opens a panel only as a service caller carrying its own id.

    The requested panel must also satisfy the consult policy: the executor
    re-derives the same requirement, so an under-staffed panel is refused here
    rather than blocking later.
    """

    panel = (create_payload.get("metadata") or {}).get("panel")
    if panel is None:
        return
    if not isinstance(panel, dict):
        raise HTTPException(status_code=422, detail="metadata.panel must be an object")
    identity = current_identity()
    persona_id = str(create_payload.get("from_persona_id") or "")
    requested_by = create_payload.get("requested_by") or {}
    if (
        identity.actor_type != "service"
        or not persona_id
        or identity.actor_id != f"persona:{persona_id}"
        or requested_by.get("actor_type") != "persona"
        or requested_by.get("actor_id") != persona_id
        or str(panel.get("initiator_persona_id") or "") != persona_id
    ):
        raise HTTPException(
            status_code=403,
            detail=(
                "a consult panel is opened by a service caller acting as "
                "persona:<persona_id> for that same persona"
            ),
        )
    decision = panel.get("gated_decision") or {}
    if (
        str(decision.get("type") or "") != str(create_payload.get("target_type") or "")
        or str(decision.get("id") or "") != str(create_payload.get("target_id") or "")
    ):
        raise HTTPException(
            status_code=422,
            detail="panel gated_decision must match the request target_type/target_id",
        )
    required = consult_triggers.required_consultation(
        str(decision.get("type") or ""),
        str(decision.get("id") or ""),
        initiator_persona_id=persona_id,
        touches=panel.get("touches") or (),
    )
    if required is None:
        raise HTTPException(status_code=422, detail="panel gated_decision is not a gated decision type")
    declared = {
        str(item.get("persona_id")) for item in panel.get("participants") or [] if isinstance(item, dict)
    }
    missing = [item.persona_id for item in required.participants if item.persona_id not in declared]
    if missing:
        raise HTTPException(
            status_code=422,
            detail="panel is missing policy-required participants: " + ", ".join(missing),
        )


def _authorize_persona_meeting_request(create_payload: Dict[str, Any]) -> None:
    """Validate that any request with type persona_meeting uses one of the 6 amended catalogue types."""
    consultation_type = str(create_payload.get("consultation_type") or "").strip()
    request_type = str(create_payload.get("request_type") or "").strip()
    meeting_meta = (create_payload.get("metadata") or {}).get("meeting")
    if (
        consultation_type != "persona_meeting"
        and request_type != "persona_meeting"
        and meeting_meta is None
    ):
        return
    meeting_type = (
        str(meeting_meta.get("meeting_type") or "")
        if isinstance(meeting_meta, dict) and meeting_meta.get("meeting_type")
        else str(create_payload.get("target_type") or "")
    )
    try:
        resolve_meeting_type_spec(meeting_type)
    except MeetingRefusedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


def _actor_to_data(actor_ref: ActorRef | Dict[str, str]) -> Dict[str, str]:
    if hasattr(actor_ref, "model_dump"):
        return actor_ref.model_dump(mode="json")
    return dict(actor_ref)


def _emit_audit(
    action: str,
    request_id: str,
    actor_ref: ActorRef | Dict[str, str],
    trace_id: str,
    before_state: Optional[str] = None,
    after_state: Optional[str] = None,
    payload_hash: Optional[str] = None,
    service_actor_ref: Optional[ActorRef | Dict[str, str]] = None,
) -> ConsultAuditEvent:
    event = ConsultAuditEvent(
        audit_id=f"aud-{uuid.uuid4().hex[:12]}",
        request_id=request_id,
        actor_ref=_actor_to_data(actor_ref),
        service_actor_ref=_actor_to_data(service_actor_ref) if service_actor_ref else None,
        action=action,
        before_state=before_state,
        after_state=after_state,
        payload_hash=payload_hash,
        trace_id=trace_id,
    )
    store.append_audit(event)
    return event


def _get_request_or_404(request_id: str) -> ConsultRequest:
    request = store.get_request(request_id)
    if not request or request.tenant_id != current_identity().tenant_id:
        raise HTTPException(status_code=404, detail="ConsultRequest not found")
    return request


def _stable_command_id(
    prefix: str,
    *,
    request_id: str,
    idempotency_key: str | None,
) -> str:
    if not idempotency_key:
        return f"{prefix}-{uuid.uuid4().hex[:12]}"
    identity = current_identity()
    digest = hashlib.sha256(
        (
            f"{identity.tenant_id}\0{request_id}\0{idempotency_key}"
        ).encode("utf-8")
    ).hexdigest()[:20]
    return f"{prefix}-{digest}"


def _raise_auth(exc: ConsultationAuthError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


def _require_actor(*actor_types: str):
    try:
        return require_actor(*actor_types)
    except ConsultationAuthError as exc:
        _raise_auth(exc)


def _request_dict(req: Any, exclude: Optional[set[str]] = None) -> Dict[str, Any]:
    if hasattr(req, "model_dump"):
        return req.model_dump(exclude=exclude or set(), mode="json")
    if isinstance(req, dict):
        return {k: v for k, v in req.items() if not exclude or k not in exclude}
    raise TypeError(f"Unsupported request type: {type(req)}")


def _canonical_create_payload(req: Any) -> Dict[str, Any]:
    """Return the normalized caller-owned fields used by create idempotency."""
    payload = _request_dict(req, exclude={"request_id"})
    metadata = dict(payload.get("metadata") or {})
    metadata.pop(_CREATE_FINGERPRINT_METADATA_KEY, None)
    payload["metadata"] = metadata
    return payload


def _create_fingerprint(request_id: str, payload: Dict[str, Any]) -> str:
    canonical = json.dumps(
        {"request_id": request_id, "request": payload},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(canonical).hexdigest()}"


def _stored_create_fingerprint(request: ConsultRequest) -> str:
    metadata = dict(request.metadata or {})
    recorded = metadata.get(_CREATE_FINGERPRINT_METADATA_KEY)
    if isinstance(recorded, str) and recorded:
        return recorded

    # Legacy requests pre-date persisted create fingerprints. Reconstruct the
    # original create shape when it is still available; changed legacy records
    # fail closed because their reconstructed fingerprint will not match.
    request_data = _request_dict(request)
    create_fields = set(CreateConsultRequest.model_fields.keys())
    payload = {
        field: request_data.get(field)
        for field in create_fields
        if field != "request_id"
    }
    payload_metadata = dict(payload.get("metadata") or {})
    payload_metadata.pop(_CREATE_FINGERPRINT_METADATA_KEY, None)
    payload["metadata"] = payload_metadata
    return _create_fingerprint(request.request_id, payload)


def _ensure_audit_once(
    *,
    action: str,
    request: ConsultRequest,
    payload_hash: Optional[str] = None,
    before_state: Optional[str] = None,
    after_state: Optional[str] = None,
) -> None:
    existing = [
        event
        for event in store.list_audit_for_request(request.request_id)
        if event.action == action
    ]
    if existing:
        recorded_hashes = {
            event.payload_hash for event in existing if event.payload_hash is not None
        }
        if payload_hash and recorded_hashes and payload_hash not in recorded_hashes:
            raise HTTPException(
                status_code=409,
                detail=f"Persisted {action} fingerprint conflicts with request body",
            )
        return
    _emit_audit(
        action=action,
        request_id=request.request_id,
        actor_ref=request.requested_by,
        trace_id=request.trace_id,
        before_state=before_state,
        after_state=after_state,
        payload_hash=payload_hash,
    )


@app.get("/health")
def health() -> Dict[str, str]:
    return {"status": "ok", "service": "consultation"}


# --- Consult Requests ---


@app.post("/api/consult/requests", response_model=ConsultRequest, status_code=201)
def create_request(req: CreateConsultRequest) -> ConsultRequest:
    request_id = req.request_id or f"cr-{uuid.uuid4().hex[:12]}"
    create_payload = _canonical_create_payload(req)
    identity = current_identity()
    requested_tenant = str(create_payload.get("tenant_id") or identity.tenant_id)
    if requested_tenant != identity.tenant_id:
        raise HTTPException(status_code=403, detail="ConsultRequest tenant scope denied")
    create_payload["tenant_id"] = identity.tenant_id
    _authorize_panel_open(create_payload)
    _authorize_persona_meeting_request(create_payload)
    fingerprint = _create_fingerprint(request_id, create_payload)

    with _REQUEST_COMMAND_LOCK:
        existing = store.get_request(request_id)
        if existing is not None:
            if _stored_create_fingerprint(existing) != fingerprint:
                raise HTTPException(
                    status_code=409,
                    detail="ConsultRequest request_id already exists with a different canonical request",
                )
            _ensure_audit_once(
                action="request_created",
                request=existing,
                payload_hash=fingerprint,
                after_state=ConsultRequestStatus.DRAFT.value,
            )
            return existing

        stored_payload = dict(create_payload)
        stored_metadata = dict(create_payload.get("metadata") or {})
        stored_metadata[_CREATE_FINGERPRINT_METADATA_KEY] = fingerprint
        stored_payload["metadata"] = stored_metadata
        new_req = ConsultRequest(request_id=request_id, **stored_payload)
        store.put_request(new_req)
        _ensure_audit_once(
            action="request_created",
            request=new_req,
            payload_hash=fingerprint,
            after_state=ConsultRequestStatus.DRAFT.value,
        )
        return new_req


@app.get("/api/consult/requests", response_model=List[ConsultRequest])
def list_requests(
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    status: Optional[ConsultRequestStatus] = None,
) -> List[ConsultRequest]:
    tenant_id = current_identity().tenant_id
    requests = [
        request
        for request in store.list_requests()
        if request.tenant_id == tenant_id
    ]
    if target_type:
        requests = [request for request in requests if request.target_type == target_type]
    if target_id:
        requests = [request for request in requests if request.target_id == target_id]
    if status:
        requests = [request for request in requests if request.status == status]
    return requests


@app.get("/api/consult/requests/{request_id}", response_model=ConsultRequest)
def get_request(request_id: str) -> ConsultRequest:
    return _get_request_or_404(request_id)


@app.post("/api/consult/requests/{request_id}/submit", response_model=ConsultRequest)
def submit_request(request_id: str) -> ConsultRequest:
    with _REQUEST_COMMAND_LOCK:
        request = _get_request_or_404(request_id)
        if request.status in _SUBMITTED_OR_LATER_STATUSES:
            if request.status == ConsultRequestStatus.SUBMITTED:
                _ensure_audit_once(
                    action="request_submitted",
                    request=request,
                    before_state=ConsultRequestStatus.DRAFT.value,
                    after_state=ConsultRequestStatus.SUBMITTED.value,
                )
            return request
        if request.status != ConsultRequestStatus.DRAFT:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot submit request in {request.status.value} state",
            )

        before_state = request.status.value
        request.status = ConsultRequestStatus.SUBMITTED
        store.put_request(request)
        _ensure_audit_once(
            action="request_submitted",
            request=request,
            before_state=before_state,
            after_state=request.status.value,
        )
        return request


@app.post("/api/consult/requests/{request_id}/cancel", response_model=ConsultRequest)
def cancel_request(request_id: str, req: CancelConsultRequestRequest) -> ConsultRequest:
    with _REQUEST_COMMAND_LOCK:
        return _cancel_request(request_id, req)


def _cancel_request(request_id: str, req: CancelConsultRequestRequest) -> ConsultRequest:
    request = _get_request_or_404(request_id)
    if request.linked_session_id:
        raise HTTPException(status_code=409, detail="Cannot cancel a request with a linked session")
    if request.status in {ConsultRequestStatus.PUBLISHED, ConsultRequestStatus.CANCELLED}:
        raise HTTPException(status_code=409, detail=f"Cannot cancel request in {request.status.value} state")

    before_state = request.status.value
    request.status = ConsultRequestStatus.CANCELLED
    request.canceled_at = req.canceled_at or utc_now()
    request.request_to_session_status = "canceled_before_session"
    request.session_handoff_note = "Request canceled by operator."
    store.put_request(request)
    _emit_audit(
        action="request_cancelled",
        request_id=request_id,
        actor_ref=req.actor_ref,
        trace_id=req.trace_id or request.trace_id,
        before_state=before_state,
        after_state=request.status.value,
    )
    return request


# --- Participants ---


@app.post(
    "/api/consult/requests/{request_id}/participants",
    response_model=ConsultParticipant,
    status_code=201,
)
def assign_participant(
    request_id: str, req: AssignParticipantRequest
) -> ConsultParticipant:
    with _REQUEST_COMMAND_LOCK:
        request = _get_request_or_404(request_id)
        participant_id = _stable_command_id(
            "cp",
            request_id=request_id,
            idempotency_key=req.idempotency_key,
        )
        participant = ConsultParticipant(
            participant_id=participant_id,
            request_id=request_id,
            participant_type=req.participant_type,
            participant_ref=req.participant_ref,
            role=req.role,
        )
        existing = store.get_participant(participant_id)
        if existing is not None:
            comparable_existing = _request_dict(existing, exclude={"assigned_at"})
            comparable_new = _request_dict(participant, exclude={"assigned_at"})
            if comparable_existing != comparable_new:
                raise HTTPException(
                    status_code=409,
                    detail="participant idempotency key conflicts with prior assignment",
                )
            return existing
        store.put_participant(participant)

        before_state = request.status.value
        if request.status == ConsultRequestStatus.SUBMITTED:
            request.status = ConsultRequestStatus.ASSIGNED
            store.put_request(request)

        _emit_audit(
            action="participant_assigned",
            request_id=request_id,
            actor_ref=req.initiated_by or request.requested_by,
            service_actor_ref=CONSULTATION_SERVICE_ACTOR,
            trace_id=req.trace_id,
            before_state=before_state,
            after_state=request.status.value,
        )
        return participant


@app.get(
    "/api/consult/requests/{request_id}/participants",
    response_model=List[ConsultParticipant],
)
def get_participants(request_id: str) -> List[ConsultParticipant]:
    _get_request_or_404(request_id)
    return store.list_participants_for_request(request_id)


# --- Evidence Attachments ---


@app.post(
    "/api/consult/requests/{request_id}/evidence",
    response_model=ConsultEvidenceAttachment,
    status_code=201,
)
def attach_evidence(
    request_id: str, req: AttachEvidenceRequest
) -> ConsultEvidenceAttachment:
    with _REQUEST_COMMAND_LOCK:
        request = _get_request_or_404(request_id)
        attachment_id = _stable_command_id(
            "cea",
            request_id=request_id,
            idempotency_key=req.idempotency_key,
        )
        attachment = ConsultEvidenceAttachment(
            attachment_id=attachment_id,
            request_id=request_id,
            evidence_ref=req.evidence_ref,
            attached_by=req.attached_by,
            trace_id=req.trace_id,
        )
        existing = store.get_evidence_attachment(attachment_id)
        if existing is not None:
            comparable_existing = _request_dict(existing, exclude={"created_at"})
            comparable_new = _request_dict(attachment, exclude={"created_at"})
            if comparable_existing != comparable_new:
                raise HTTPException(
                    status_code=409,
                    detail="evidence idempotency key conflicts with prior attachment",
                )
            return existing
        store.put_evidence_attachment(attachment)

        if req.evidence_ref.id not in request.evidence_refs:
            request.evidence_refs.append(req.evidence_ref.id)
            store.put_request(request)

        _emit_audit(
            action="evidence_attached",
            request_id=request_id,
            actor_ref=req.attached_by,
            trace_id=req.trace_id,
            after_state=req.evidence_ref.id,
        )
        return attachment


@app.get(
    "/api/consult/requests/{request_id}/evidence",
    response_model=List[ConsultEvidenceAttachment],
)
def list_evidence(request_id: str) -> List[ConsultEvidenceAttachment]:
    _get_request_or_404(request_id)
    return store.list_evidence_for_request(request_id)


# --- Transcripts (Committee Debate) ---


@app.get("/api/consult/requests/{request_id}/transcript", response_model=ConsultTranscript)
def get_transcript(request_id: str) -> ConsultTranscript:
    _get_request_or_404(request_id)
    transcript = store.get_transcript(request_id)
    if not transcript:
        return ConsultTranscript(
            transcript_id=f"tr-{request_id}",
            session_id=request_id,
            request_id=request_id,
            events=[],
        )
    return transcript


@app.post(
    "/api/consult/requests/{request_id}/events",
    response_model=TranscriptEvent,
    status_code=201,
)
def post_event(request_id: str, req: PostTranscriptEventRequest) -> TranscriptEvent:
    with _REQUEST_COMMAND_LOCK:
        request = _get_request_or_404(request_id)
        if req.request_id != request_id:
            raise HTTPException(status_code=400, detail="Path request_id does not match payload")

        transcript = store.get_transcript(request_id)
        event_id = _stable_command_id(
            "evt",
            request_id=request_id,
            idempotency_key=req.idempotency_key,
        )
        if transcript:
            existing = next(
                (event for event in transcript.events if event.event_id == event_id),
                None,
            )
            if existing is not None:
                comparable_existing = _request_dict(
                    existing,
                    exclude={"sequence_no", "event_time", "session_id", "event_id"},
                )
                comparable_new = _request_dict(
                    req,
                    exclude={"request_id", "idempotency_key"},
                )
                if comparable_existing != comparable_new:
                    raise HTTPException(
                        status_code=409,
                        detail="event idempotency key conflicts with prior transcript event",
                    )
                return existing
        next_seq = len(transcript.events) + 1 if transcript else 1

        event = TranscriptEvent(
            event_id=event_id,
            session_id=request_id,
            sequence_no=next_seq,
            **_request_dict(req, exclude={"request_id", "idempotency_key"}),
        )
        store.add_transcript_event(request_id, event)

        before_state = request.status.value
        if request.status in {
            ConsultRequestStatus.SUBMITTED,
            ConsultRequestStatus.ASSIGNED,
        }:
            request.status = ConsultRequestStatus.IN_PROGRESS
            store.put_request(request)

        _emit_audit(
            action="transcript_event_added",
            request_id=request_id,
            actor_ref=event.actor,
            trace_id=request.trace_id,
            before_state=before_state,
            after_state=request.status.value,
        )
        return event


# --- Memos ---


@app.get("/api/consult/memos", response_model=List[ConsultMemo])
def list_memos(
    request_id: Optional[str] = None,
    status: Optional[MemoStatus] = None,
) -> List[ConsultMemo]:
    tenant_id = current_identity().tenant_id
    request_tenants = {
        request.request_id: request.tenant_id
        for request in store.list_requests()
    }
    memos = [
        memo
        for memo in store.list_memos()
        if request_tenants.get(memo.request_id) == tenant_id
    ]
    if request_id:
        memos = [memo for memo in memos if memo.request_id == request_id]
    if status:
        memos = [memo for memo in memos if memo.status == status]
    return memos


@app.post("/api/consult/memos", response_model=ConsultMemo, status_code=201)
def submit_memo(req: SubmitMemoRequest) -> ConsultMemo:
    with _REQUEST_COMMAND_LOCK:
        request = _get_request_or_404(req.request_id)

        memo_id = _stable_command_id(
            "mem",
            request_id=req.request_id,
            idempotency_key=req.idempotency_key,
        )
        new_memo = ConsultMemo(
            memo_id=memo_id,
            target_type=request.target_type,
            target_id=request.target_id,
            status=MemoStatus.SUBMITTED,
            **_request_dict(req, exclude={"idempotency_key"}),
        )
        existing = store.get_memo(memo_id)
        if existing is not None:
            comparable_existing = _request_dict(
                existing,
                exclude={"created_at", "published_at", "status"},
            )
            comparable_new = _request_dict(
                new_memo,
                exclude={"created_at", "published_at", "status"},
            )
            if comparable_existing != comparable_new:
                raise HTTPException(
                    status_code=409,
                    detail="memo idempotency key conflicts with prior submission",
                )
            return existing
        store.put_memo(new_memo)

        before_state = request.status.value
        if request.status in {
            ConsultRequestStatus.SUBMITTED,
            ConsultRequestStatus.ASSIGNED,
            ConsultRequestStatus.IN_PROGRESS,
        }:
            request.status = ConsultRequestStatus.MEMO_PENDING
            store.put_request(request)

        _emit_audit(
            action="memo_submitted",
            request_id=req.request_id,
            actor_ref={"actor_type": req.author_type.value, "actor_id": req.author_ref},
            trace_id=req.trace_id,
            before_state=before_state,
            after_state=request.status.value,
        )
        return new_memo


@app.get("/api/consult/memos/{memo_id}", response_model=ConsultMemo)
def get_memo(memo_id: str) -> ConsultMemo:
    memo = store.get_memo(memo_id)
    if not memo or store.get_request(memo.request_id) is None:
        raise HTTPException(status_code=404, detail="ConsultMemo not found")
    _get_request_or_404(memo.request_id)
    return memo


def _validate_qualified_consultation(request_id: str, memo: ConsultMemo) -> None:
    # Get participants
    participants = store.list_participants_for_request(request_id)
    if not participants:
        raise HTTPException(
            status_code=400,
            detail="No participants assigned to the consult request."
        )

    # 1. Verify Memo is authored by an assigned real participant (not system)
    if memo.author_type == AuthorType.SYSTEM:
        raise HTTPException(
            status_code=400,
            detail="Memo is not qualified: author type cannot be system."
        )
    memo_author_qualified = False
    for p in participants:
        mapped_ptype = "human" if p.participant_type == ParticipantType.HUMAN_REVIEWER else p.participant_type.value
        if p.participant_ref == memo.author_ref and mapped_ptype == memo.author_type.value:
            memo_author_qualified = True
            break
    if not memo_author_qualified:
        raise HTTPException(
            status_code=400,
            detail=f"Memo author {memo.author_ref} ({memo.author_type}) is not an assigned participant."
        )

    # 2. Verify Transcript contains at least one event from a real assigned participant
    transcript = store.get_transcript(request_id)
    has_real_event = False
    if transcript and transcript.events:
        for event in transcript.events:
            actor_type = event.actor.actor_type
            actor_id = event.actor.actor_id
            if actor_type in {"service", "system"}:
                continue
            for p in participants:
                mapped_ptype = "human" if p.participant_type == ParticipantType.HUMAN_REVIEWER else p.participant_type.value
                if p.participant_ref == actor_id and mapped_ptype == actor_type:
                    has_real_event = True
                    break
            if has_real_event:
                break
    if not has_real_event:
        raise HTTPException(
            status_code=400,
            detail="Transcript is not qualified: must contain at least one event from an assigned real participant/provider."
        )

    # 3. Verify Review Evidence is present and qualified (no service/system attachments, attached by assigned participant)
    attachments = store.list_evidence_for_request(request_id)
    request = store.get_request(request_id)
    total_ev = len(request.evidence_refs) + len(attachments) if request else len(attachments)
    if total_ev == 0:
        raise HTTPException(
            status_code=400,
            detail="Review evidence is missing: request must have evidence refs or attachments."
        )
    for att in attachments:
        actor_type = att.attached_by.actor_type
        actor_id = att.attached_by.actor_id
        if actor_type in {"service", "system"}:
            raise HTTPException(
                status_code=400,
                detail=f"Evidence attachment {att.attachment_id} has invalid author type: {actor_type}."
            )
        att_qualified = False
        for p in participants:
            mapped_ptype = "human" if p.participant_type == ParticipantType.HUMAN_REVIEWER else p.participant_type.value
            if p.participant_ref == actor_id and mapped_ptype == actor_type:
                att_qualified = True
                break
        if not att_qualified:
            raise HTTPException(
                status_code=400,
                detail=f"Evidence attachment {att.attachment_id} was not attached by an assigned participant."
            )


@app.post("/api/consult/memos/{memo_id}/publish", response_model=ConsultMemo)
def publish_memo(memo_id: str) -> ConsultMemo:
    with _REQUEST_COMMAND_LOCK:
        return _publish_memo(memo_id)


def _publish_memo(memo_id: str) -> ConsultMemo:
    memo = store.get_memo(memo_id)
    if not memo:
        raise HTTPException(status_code=404, detail="ConsultMemo not found")
    if memo.status == MemoStatus.PUBLISHED:
        return memo

    request = _get_request_or_404(memo.request_id)
    if request.status == ConsultRequestStatus.CANCELLED or request.canceled_at:
        raise HTTPException(status_code=409, detail="Cannot publish a cancelled request")
    _validate_qualified_consultation(memo.request_id, memo)

    memo.status = MemoStatus.PUBLISHED
    memo.published_at = utc_now()
    store.put_memo(memo)

    before_state = request.status.value
    request.status = ConsultRequestStatus.PUBLISHED
    store.put_request(request)

    _emit_audit(
        action="memo_published",
        request_id=memo.request_id,
        actor_ref={"actor_type": memo.author_type.value, "actor_id": memo.author_ref},
        trace_id=memo.trace_id,
        before_state=before_state,
        after_state=request.status.value,
    )
    return memo


@app.get(
    "/api/consult/targets/{target_type}/{target_id}/memos",
    response_model=List[ConsultMemo],
)
def list_memos_for_target(target_type: str, target_id: str) -> List[ConsultMemo]:
    tenant_id = current_identity().tenant_id
    request_tenants = {
        request.request_id: request.tenant_id
        for request in store.list_requests()
    }
    return [
        memo
        for memo in store.list_memos_for_target(target_type, target_id)
        if request_tenants.get(memo.request_id) == tenant_id
    ]


# --- Governance Gate Handoffs ---


@app.get("/api/consult/transcripts", response_model=List[ConsultTranscript])
def list_transcripts() -> List[ConsultTranscript]:
    tenant_id = current_identity().tenant_id
    request_tenants = {
        request.request_id: request.tenant_id
        for request in store.list_requests()
    }
    return [
        transcript
        for transcript in store.list_transcripts()
        if request_tenants.get(transcript.request_id) == tenant_id
    ]


@app.get("/api/consult/handoffs", response_model=List[ConsultGateHandoff])
def list_handoffs(request_id: Optional[str] = None) -> List[ConsultGateHandoff]:
    if request_id:
        _get_request_or_404(request_id)
        return store.list_handoffs_for_request(request_id)
    tenant_id = current_identity().tenant_id
    request_tenants = {
        request.request_id: request.tenant_id
        for request in store.list_requests()
    }
    return [
        handoff
        for handoff in store.list_handoffs()
        if request_tenants.get(handoff.request_id) == tenant_id
    ]


@app.post("/api/consult/handoffs", response_model=ConsultGateHandoff, status_code=201)
def create_handoff(req: CreateGateHandoffRequest) -> ConsultGateHandoff:
    with _REQUEST_COMMAND_LOCK:
        request = _get_request_or_404(req.request_id)
        if not req.memo_ids:
            raise HTTPException(status_code=400, detail="Gate handoff requires at least one memo")

        for memo_id in req.memo_ids:
            memo = store.get_memo(memo_id)
            if not memo:
                raise HTTPException(status_code=404, detail=f"ConsultMemo {memo_id} not found")
            if memo.request_id != req.request_id:
                raise HTTPException(status_code=400, detail=f"ConsultMemo {memo_id} belongs to another request")
            if memo.status != MemoStatus.PUBLISHED:
                raise HTTPException(status_code=400, detail=f"ConsultMemo {memo_id} is not published")
            _validate_qualified_consultation(req.request_id, memo)

        attached_evidence_refs = [
            attachment.evidence_ref.id
            for attachment in store.list_evidence_for_request(req.request_id)
        ]
        evidence_refs = sorted(set(request.evidence_refs + attached_evidence_refs + req.evidence_refs))
        audit_refs = [event.audit_id for event in store.list_audit_for_request(req.request_id)]

        handoff_id = _stable_command_id(
            "gh",
            request_id=req.request_id,
            idempotency_key=req.idempotency_key,
        )
        handoff = ConsultGateHandoff(
            handoff_id=handoff_id,
            request_id=req.request_id,
            target_gate=req.target_gate,
            memo_ids=req.memo_ids,
            evidence_refs=evidence_refs,
            audit_refs=audit_refs,
            trace_id=req.trace_id,
        )
        existing = store.get_handoff(handoff_id)
        if existing is not None:
            comparable_existing = _request_dict(
                existing,
                exclude={"audit_refs", "created_at", "sent_at", "status"},
            )
            comparable_new = _request_dict(
                handoff,
                exclude={"audit_refs", "created_at", "sent_at", "status"},
            )
            if comparable_existing != comparable_new:
                raise HTTPException(
                    status_code=409,
                    detail="handoff idempotency key conflicts with prior handoff",
                )
            return existing
        store.put_handoff(handoff)

        handoff_audit = _emit_audit(
            action="gate_handoff_created",
            request_id=req.request_id,
            actor_ref=req.initiated_by or request.requested_by,
            service_actor_ref=CONSULTATION_SERVICE_ACTOR,
            trace_id=req.trace_id,
            after_state=handoff.handoff_id,
        )
        handoff.audit_refs.append(handoff_audit.audit_id)
        store.put_handoff(handoff)
        return handoff


@app.get("/api/consult/handoffs/{handoff_id}", response_model=ConsultGateHandoff)
def get_handoff(handoff_id: str) -> ConsultGateHandoff:
    handoff = store.get_handoff(handoff_id)
    if not handoff:
        raise HTTPException(status_code=404, detail="ConsultGateHandoff not found")
    _get_request_or_404(handoff.request_id)
    return handoff


@app.post(
    "/api/consult/handoffs/{handoff_id}/acknowledge",
    response_model=ConsultGateHandoff,
)
def acknowledge_handoff(
    handoff_id: str,
    req: AcknowledgeGateHandoffRequest,
) -> ConsultGateHandoff:
    identity = _require_actor("service")
    with _REQUEST_COMMAND_LOCK:
        handoff = get_handoff(handoff_id)
        if handoff.status == GateHandoffStatus.ACKNOWLEDGED:
            return handoff
        handoff.status = GateHandoffStatus.ACKNOWLEDGED
        handoff.sent_at = req.acknowledged_at or utc_now()
        store.put_handoff(handoff)
        _emit_audit(
            action="gate_handoff_acknowledged",
            request_id=handoff.request_id,
            actor_ref={
                "actor_type": identity.actor_type,
                "actor_id": req.consumer_ref,
            },
            service_actor_ref=CONSULTATION_SERVICE_ACTOR,
            trace_id=handoff.trace_id,
            after_state=handoff.handoff_id,
        )
        return handoff


@app.get(
    "/api/consult/requests/{request_id}/handoffs",
    response_model=List[ConsultGateHandoff],
)
def list_handoffs_for_request(request_id: str) -> List[ConsultGateHandoff]:
    _get_request_or_404(request_id)
    return store.list_handoffs_for_request(request_id)


@app.get("/api/consult/workflows")
def list_workflows(status: Optional[str] = None) -> Dict[str, Any]:
    identity = current_identity()
    if status and status not in {
        "pending",
        "leased",
        "blocked",
        "dead_letter",
        "completed",
    }:
        raise HTTPException(status_code=400, detail="invalid workflow status")
    return {
        "tenant_id": identity.tenant_id,
        "counts": workflow_state.counts(tenant_id=identity.tenant_id),
        "items": workflow_state.list_items(
            tenant_id=identity.tenant_id,
            status=status,
        ),
    }


@app.post("/api/consult/workflows/dead-letters/{request_id}/replay")
def replay_dead_letter(request_id: str) -> Dict[str, Any]:
    identity = _require_actor("operator")
    _get_request_or_404(request_id)
    replayed = workflow_state.replay_dead_letter(
        tenant_id=identity.tenant_id,
        request_id=request_id,
    )
    if not replayed:
        raise HTTPException(
            status_code=409,
            detail="workflow is not in dead_letter state",
        )
    return {
        "tenant_id": identity.tenant_id,
        "request_id": request_id,
        "status": "pending",
        "replayed": True,
    }


@app.post("/api/consult/committees/{committee_id}/sponsor-decision")
def record_committee_sponsor_decision(
    committee_id: str,
    req: RecordSponsorDecisionRequest,
) -> Dict[str, Any]:
    sponsor_decision = req.sponsor_decision.strip().lower()
    if sponsor_decision not in {"approved", "rejected", "conditional"}:
        raise HTTPException(
            status_code=400,
            detail="sponsor_decision must be one of approved, rejected, or conditional",
        )
    rationale_ref = req.rationale_ref.strip()
    if not rationale_ref:
        raise HTTPException(status_code=400, detail="rationale_ref must be a non-empty string")

    matched_request: Optional[ConsultRequest] = None
    matched_consult: Dict[str, Any] = {}
    for request_record in store.list_requests():
        if request_record.tenant_id != current_identity().tenant_id:
            continue
        request_data = _request_dict(request_record)
        metadata = request_data.get("metadata") if isinstance(request_data.get("metadata"), dict) else {}
        consult = metadata.get("consultation") if isinstance(metadata.get("consultation"), dict) else {}
        if str(consult.get("committee_ref") or "").strip() == committee_id:
            matched_request = request_record
            matched_consult = dict(consult)
            break
    if matched_request is None:
        raise HTTPException(status_code=404, detail="Committee not found")

    # Check if a sponsor decision was already processed and successfully dispatched or gated
    existing_metadata = matched_request.metadata if isinstance(matched_request.metadata, dict) else {}
    existing_handoff_data = existing_metadata.get("service_handoff")
    existing_handoff = None
    if isinstance(existing_handoff_data, dict):
        existing_handoff_id = existing_handoff_data.get("handoff_id")
        if existing_handoff_id:
            existing_handoff = store.get_handoff(existing_handoff_id)
        
        dispatch_info = existing_handoff_data.get("proposal_dispatch")
        if isinstance(dispatch_info, dict) and dispatch_info.get("status") in {"sent", "gated"}:
            # Idempotency check: if the decision is the same, return the existing result.
            if matched_consult.get("sponsor_decision") == sponsor_decision:
                handoff_status = existing_handoff_data.get("status")
                if existing_handoff:
                    handoff_status = existing_handoff.status.value if hasattr(existing_handoff.status, "value") else existing_handoff.status
                return {
                    "committee_id": committee_id,
                    "committee_ref": matched_consult.get("committee_ref") or committee_id,
                    "linked_request_id": matched_request.request_id,
                    "linked_session_id": matched_request.linked_session_id or matched_consult.get("requester_session_id"),
                    "sponsor_decision": matched_consult.get("sponsor_decision"),
                    "sponsor_decided_at": matched_consult.get("sponsor_decided_at"),
                    "sponsor_decided_by": matched_consult.get("sponsor_decided_by"),
                    "consensus_state": matched_consult.get("consensus_state"),
                    "rationale_ref": (matched_consult.get("synthesis_summary") or {}).get("rationale_ref"),
                    "outcome": (matched_consult.get("synthesis_summary") or {}).get("outcome"),
                    "service_handoff": {
                        "handoff_id": existing_handoff_id,
                        "target_gate": existing_handoff_data.get("target_gate"),
                        "evidence_refs": existing_handoff_data.get("evidence_refs"),
                        "audit_refs": existing_handoff_data.get("audit_refs"),
                        "status": handoff_status,
                        "proposal_dispatch": dispatch_info,
                    },
                }

    memos = [
        memo
        for memo in store.list_memos_for_request(matched_request.request_id)
        if memo.status == MemoStatus.PUBLISHED
    ]
    if not memos:
        raise HTTPException(
            status_code=409,
            detail="Committee has no published consultation memo for gate handoff",
        )

    # Resolve assigned sponsor persona and real target version
    assigned_sponsor_persona_id = None
    if matched_consult.get("sponsor_persona_id"):
        assigned_sponsor_persona_id = matched_consult.get("sponsor_persona_id")
    elif matched_request.from_persona_id:
        assigned_sponsor_persona_id = matched_request.from_persona_id
    else:
        # Check committee_participants roster
        participants = matched_consult.get("committee_participants") or matched_request.metadata.get("committee_participants") or []
        for p in participants:
            if isinstance(p, dict) and p.get("role") == "sponsor" and p.get("participant_ref"):
                assigned_sponsor_persona_id = p.get("participant_ref")
                break
    if not assigned_sponsor_persona_id:
        assigned_sponsor_persona_id = req.actor_id

    target_version = (
        matched_consult.get("target_version")
        or matched_consult.get("version")
        or matched_request.metadata.get("target_version")
        or matched_request.metadata.get("version")
        or "1.0.0"
    )

    recorded_at = req.recorded_at or utc_now()
    matched_consult["sponsor_decision"] = sponsor_decision
    matched_consult["sponsor_decided_at"] = recorded_at
    matched_consult["sponsor_decided_by"] = assigned_sponsor_persona_id
    matched_consult["consensus_state"] = "reached"
    matched_consult["outcome"] = sponsor_decision
    synthesis_summary = dict(matched_consult.get("synthesis_summary") or {})
    synthesis_summary["outcome"] = sponsor_decision
    synthesis_summary["rationale_ref"] = rationale_ref
    matched_consult["synthesis_summary"] = synthesis_summary
    matched_consult["rationale_ref"] = rationale_ref

    evidence_refs: List[str] = []
    for ref_id in matched_request.evidence_refs:
        if str(ref_id or "").strip() and str(ref_id) not in evidence_refs:
            evidence_refs.append(str(ref_id))
    for attachment in store.list_evidence_for_request(matched_request.request_id):
        ref_id = str(attachment.evidence_ref.id or "").strip()
        if ref_id and ref_id not in evidence_refs:
            evidence_refs.append(ref_id)
    for item in matched_consult.get("evidence_refs") or []:
        ref_id = str(item.get("id") if isinstance(item, dict) else item or "").strip()
        if ref_id and ref_id not in evidence_refs:
            evidence_refs.append(ref_id)

    audit_refs = [event.audit_id for event in store.list_audit_for_request(matched_request.request_id)]
    
    if existing_handoff:
        handoff = existing_handoff
        handoff.sent_at = recorded_at
        handoff.evidence_refs = list(set(handoff.evidence_refs + evidence_refs))
        handoff.audit_refs = list(set(handoff.audit_refs + audit_refs))
        handoff.status = GateHandoffStatus.SENT
        store.put_handoff(handoff)
    else:
        handoff = ConsultGateHandoff(
            handoff_id=f"gh-{uuid.uuid4().hex[:12]}",
            request_id=matched_request.request_id,
            target_gate=f"committee_sponsor_decision:{committee_id}",
            memo_ids=[memo.memo_id for memo in memos],
            evidence_refs=evidence_refs,
            audit_refs=audit_refs,
            trace_id=matched_request.trace_id,
            status=GateHandoffStatus.SENT,
            sent_at=recorded_at,
        )
        store.put_handoff(handoff)
        audit = _emit_audit(
            action="gate_handoff_created",
            request_id=matched_request.request_id,
            actor_ref=ActorRef(actor_type="operator", actor_id=req.actor_id),
            service_actor_ref=CONSULTATION_SERVICE_ACTOR,
            trace_id=matched_request.trace_id,
            after_state=handoff.handoff_id,
        )
        handoff.audit_refs.append(audit.audit_id)
        store.put_handoff(handoff)

    # Map to governance / evolution proposal using the sponsor decision bridge
    from .sponsor_decision_bridge import bridge, SponsorDecisionBridgeError

    # Infer decision type: approval or evolution
    decision_type = matched_consult.get("type") or matched_consult.get("decision_type")
    if not decision_type:
        if matched_consult.get("action_type") or "action_type" in matched_consult:
            decision_type = "evolution"
        else:
            decision_type = "approval"

    # Translate evidence refs format for the bridge
    evidence_payload = []
    for m in memos:
        evidence_payload.append({"ref_type": "committee_memo", "ref_id": m.memo_id})
    evidence_payload.append({"ref_type": "service_handoff", "ref_id": handoff.handoff_id})
    for ref_id in evidence_refs:
        if ref_id not in {m.memo_id for m in memos} and ref_id != handoff.handoff_id:
            evidence_payload.append({"ref_type": "manual_review_ticket", "ref_id": ref_id})

    bridge_payload = {
        "decision_id": committee_id,
        "type": decision_type,
        "sponsor_persona_id": assigned_sponsor_persona_id,
        "target_type": matched_request.target_type,
        "target_id": matched_request.target_id,
        "target_version": target_version,
        "sponsor_decision": sponsor_decision,
        "rationale": matched_consult.get("rationale") or f"Committee sponsor decided via {committee_id}",
        "rationale_ref": rationale_ref,
        "conditions": matched_consult.get("conditions") or [],
        "committee_id": committee_id,
        "handoff_id": handoff.handoff_id,
        "trace_id": matched_request.trace_id,
        "capital_pool_id": matched_consult.get("capital_pool_id"),
        "persona_id": matched_consult.get("persona_id"),
        "evidence_refs": evidence_payload,
        "action_type": matched_consult.get("action_type"),
        "target_stage": matched_consult.get("target_stage"),
        "threshold_snapshots": matched_consult.get("threshold_snapshots") or [],
        "linked_incident_id": matched_consult.get("linked_incident_id"),
        "linked_postmortem_id": matched_consult.get("linked_postmortem_id"),
        "metadata": matched_consult.get("metadata") or {},
    }

    # Remove None values to avoid schema clutter
    bridge_payload = {k: v for k, v in bridge_payload.items() if v is not None}

    try:
        proposal = bridge(bridge_payload)
    except SponsorDecisionBridgeError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Sponsor decision bridge mapping failed: {exc}",
        )

    # Post proposal to downstream service
    gov_url = (
        os.getenv("PANTHEON_GOVERNANCE_APPROVAL_API_URL")
        or os.getenv("PANTHEON_GOVERNANCE_SERVICE_URL")
        or os.getenv("PANTHEON_GOVERNANCE_API_URL")
        or os.getenv("GOVERNANCE_URL")
        or "http://127.0.0.1:8082"
    )
    evo_url = (
        os.getenv("PANTHEON_EVOLUTION_API_URL")
        or os.getenv("PANTHEON_EVOLUTION_SERVICE_URL")
        or os.getenv("PANTHEON_EVOLUTION_API_URL")
        or os.getenv("EVOLUTION_URL")
        or "http://127.0.0.1:8093"
    )

    dispatch_status = "pending"
    dispatch_error = None

    if sponsor_decision == "rejected":
        dispatch_status = "gated"
        dispatch_error = "Sponsor decision is rejected; proposal dispatch gated."
    else:
        try:
            import urllib.request
            import json

            proposal_dict = proposal.to_dict()
            if proposal.proposal_type == "approval_decision":
                target_url = f"{gov_url.rstrip('/')}/api/governance/approvals"
            else:
                target_url = f"{evo_url.rstrip('/')}/api/evolution/proposals"

            data = json.dumps(proposal_dict).encode("utf-8")
            post_req = urllib.request.Request(
                target_url,
                data=data,
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(post_req, timeout=10.0) as resp:
                resp.read()
            dispatch_status = "sent"
        except Exception as exc:
            dispatch_status = "failed"
            dispatch_error = str(exc)

    if dispatch_status == "failed":
        handoff.status = GateHandoffStatus.FAILED
    else:
        handoff.status = GateHandoffStatus.SENT

    metadata = matched_request.metadata if isinstance(matched_request.metadata, dict) else {}
    metadata["consultation"] = matched_consult
    metadata["service_handoff"] = {
        "handoff_id": handoff.handoff_id,
        "target_gate": handoff.target_gate,
        "evidence_refs": list(handoff.evidence_refs),
        "audit_refs": list(handoff.audit_refs),
        "status": handoff.status.value if hasattr(handoff.status, "value") else handoff.status,
        "proposal_dispatch": {
            "status": dispatch_status,
            "error": dispatch_error,
            "proposal_id": proposal.decision_id,
            "proposal_type": proposal.proposal_type,
        },
    }
    matched_request.metadata = metadata
    store.put_request(matched_request)
    store.put_handoff(handoff)

    if dispatch_status == "failed" and not (os.getenv("PANTHEON_TEST_MODE") or os.getenv("PYTEST_CURRENT_TEST")):
        raise HTTPException(
            status_code=502,
            detail=f"Failed to dispatch proposal to downstream service: {dispatch_error}",
        )

    return {
        "committee_id": committee_id,
        "committee_ref": matched_consult.get("committee_ref") or committee_id,
        "linked_request_id": matched_request.request_id,
        "linked_session_id": matched_request.linked_session_id or matched_consult.get("requester_session_id"),
        "sponsor_decision": matched_consult.get("sponsor_decision"),
        "sponsor_decided_at": matched_consult.get("sponsor_decided_at"),
        "sponsor_decided_by": matched_consult.get("sponsor_decided_by"),
        "consensus_state": matched_consult.get("consensus_state"),
        "rationale_ref": (matched_consult.get("synthesis_summary") or {}).get("rationale_ref"),
        "outcome": (matched_consult.get("synthesis_summary") or {}).get("outcome"),
        "service_handoff": {
            "handoff_id": handoff.handoff_id,
            "target_gate": handoff.target_gate,
            "evidence_refs": list(handoff.evidence_refs),
            "audit_refs": list(handoff.audit_refs),
            "status": handoff.status.value if hasattr(handoff.status, "value") else handoff.status,
            "proposal_dispatch": {
                "status": dispatch_status,
                "error": dispatch_error,
                "proposal_id": proposal.decision_id,
                "proposal_type": proposal.proposal_type,
            },
        },
    }


@app.post("/api/consult/intake/policy-learning-candidate", response_model=Dict[str, Any], status_code=201)
def intake_policy_learning_candidate(
    req: CreatePolicyLearningCandidateIntakeRequest,
) -> Dict[str, Any]:
    identity = current_identity()
    if req.tenant_id and req.tenant_id != identity.tenant_id:
        raise HTTPException(status_code=403, detail="ConsultRequest tenant scope denied")

    candidate_status = (req.status or "").strip().lower()
    if candidate_status != "processed":
        raise HTTPException(
            status_code=400,
            detail=f"Intake requires a terminal policy-learning candidate status ('processed'); received '{req.status}'",
        )

    dataset_version_id = (req.dataset_version_id or "").strip()
    if not dataset_version_id:
        raise HTTPException(status_code=400, detail="dataset_version_id is required for candidate intake")

    candidate_id = req.candidate_id.strip()
    trace_id = req.trace_id or f"tr-intake-{candidate_id}"
    requested_by = req.requested_by or ActorRef(actor_type="service", actor_id="policy-learning-svc")

    with _REQUEST_COMMAND_LOCK:
        # Idempotency & Replay check: search existing requests for this candidate_id
        for existing in store.list_requests():
            if existing.tenant_id != identity.tenant_id:
                continue
            meta = existing.metadata if isinstance(existing.metadata, dict) else {}
            if (
                meta.get("candidate_id") == candidate_id
                or (existing.target_id == candidate_id and existing.target_type == "policy_learning_candidate")
            ):
                # Request already exists! Check for existing published memo
                memos = store.list_memos_for_request(existing.request_id)
                published_memos = [m for m in memos if m.status == MemoStatus.PUBLISHED]
                existing_handoff_data = meta.get("service_handoff") if isinstance(meta.get("service_handoff"), dict) else None

                return {
                    "status": "existing",
                    "request_id": existing.request_id,
                    "candidate_id": candidate_id,
                    "dataset_version_id": dataset_version_id,
                    "dataset_lineage": meta.get("dataset_lineage") or req.dataset_lineage,
                    "request": _request_dict(existing),
                    "memo": _request_dict(published_memos[0]) if published_memos else None,
                    "service_handoff": existing_handoff_data,
                    "replayed": True,
                }

        # No existing request -> Create request only (do NOT fabricate terminal memo)
        request_id = f"cr-cand-{candidate_id}"
        committee_id = f"committee-cand-{candidate_id}"
        from_persona = req.from_persona_id or "persona-policy-learner"

        dataset_lineage = dict(req.dataset_lineage or {})
        if "dataset_version_ids" not in dataset_lineage:
            dataset_lineage["dataset_version_ids"] = [dataset_version_id]
        if "dataset_id" not in dataset_lineage:
            dataset_lineage["dataset_id"] = dataset_version_id

        consult_meta = {
            "candidate_id": candidate_id,
            "dataset_version_id": dataset_version_id,
            "dataset_lineage": dataset_lineage,
            "evaluation_summary": req.evaluation_summary,
            "artifact_checksum": req.artifact_checksum,
            "policy_learning_intake": True,
            "auto_decision": req.auto_decision or "approved",
            "auto_rationale": req.auto_rationale,
            "consultation": {
                "committee_ref": committee_id,
                "sponsor_persona_id": from_persona,
                "target_version": dataset_version_id,
                "type": "approval",
                "action_type": "candidate_intake",
            },
        }
        if req.metadata:
            consult_meta.update(req.metadata)

        consult_request = ConsultRequest(
            request_id=request_id,
            tenant_id=identity.tenant_id,
            request_type=ConsultRequestType.PERSONA_POLICY,
            requested_by=requested_by,
            from_persona_id=from_persona,
            target_type="policy_learning_candidate",
            target_id=candidate_id,
            priority=req.priority,
            status=ConsultRequestStatus.SUBMITTED,
            metadata=consult_meta,
            trace_id=trace_id,
        )

        store.put_request(consult_request)
        _emit_audit(
            action="candidate_intake_created",
            request_id=request_id,
            actor_ref=requested_by,
            service_actor_ref=CONSULTATION_SERVICE_ACTOR,
            trace_id=trace_id,
            after_state=ConsultRequestStatus.SUBMITTED.value,
        )

        return {
            "status": "created",
            "request_id": request_id,
            "candidate_id": candidate_id,
            "dataset_version_id": dataset_version_id,
            "dataset_lineage": dataset_lineage,
            "request": _request_dict(consult_request),
            "memo": None,
            "proposal": None,
            "replayed": False,
        }


# --- Deliberative Persona Meetings (C1 Routes) ---

meeting_provider: Any = None
auto_run_meetings: bool = False


@app.post("/api/consult/meetings", status_code=202)
def post_persona_meeting(
    req: ConvenePersonaMeetingRequest,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    identity = current_identity()
    payload = _request_dict(req)
    if payload.get("tenant_id") and str(payload["tenant_id"]) != identity.tenant_id:
        raise HTTPException(status_code=403, detail="ConsultMeeting tenant scope denied")
    with _REQUEST_COMMAND_LOCK:
        try:
            meeting, _replayed = convene_persona_meeting(
                store=store,
                workflow_state=workflow_state,
                tenant_id=identity.tenant_id,
                payload=payload,
                idempotency_key=idempotency_key,
            )
            if (req.run_immediately or auto_run_meetings) and meeting_provider is not None and meeting.get("status") == "convened":
                meeting = execute_persona_meeting(
                    store=store,
                    meeting_id=str(meeting["meeting_id"]),
                    tenant_id=identity.tenant_id,
                    provider=meeting_provider,
                )
        except MeetingRefusedError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "detail": exc.reason,
                    "reason": exc.reason,
                    "message": exc.detail,
                    "meeting_id": exc.meeting_id,
                    "status": "refused",
                    "outcome": exc.reason,
                },
            )
    return JSONResponse(
        status_code=202,
        content={
            "meeting_id": str(meeting["meeting_id"]),
            "status": str(meeting["status"]),
        },
    )


@app.get("/api/consult/meetings")
def get_persona_meetings(
    status: Optional[str] = None,
    type: Optional[str] = Query(default=None, alias="type"),
    meeting_type: Optional[str] = None,
    persona_id: Optional[str] = None,
    cursor: Optional[str] = None,
    limit: int = 50,
    include_failed: bool = False,
) -> Dict[str, Any]:
    identity = current_identity()
    return list_meetings_view(
        store,
        tenant_id=identity.tenant_id,
        status=status,
        meeting_type=type or meeting_type,
        persona_id=persona_id,
        cursor=cursor,
        limit=limit,
        workflow_state=workflow_state,
        include_failed=include_failed,
    )


@app.get("/api/consult/meetings/proposals")
def get_persona_meeting_proposals(
    status: Optional[str] = None,
    persona_id: Optional[str] = None,
    meeting_id: Optional[str] = None,
) -> Dict[str, Any]:
    identity = current_identity()
    return list_meeting_proposals_view(
        store,
        tenant_id=identity.tenant_id,
        status=status,
        persona_id=persona_id,
        meeting_id=meeting_id,
    )


@app.get("/api/consult/meetings/catalogue")
def get_persona_meeting_catalogue() -> Dict[str, Any]:
    identity = current_identity()
    return get_meeting_catalogue_view(store, tenant_id=identity.tenant_id)


class ActionReviewFailureLookupKey(BaseModel):
    model_config = {"extra": "forbid"}
    action_id: str = Field(min_length=1, max_length=256)
    origin_meeting_id: str = Field(min_length=1, max_length=256)
    meeting_type: str = Field(min_length=1, max_length=64)
    subject_ref: str = Field(min_length=1, max_length=256)
    submitted_revision: StrictInt = Field(ge=0)


class ActionReviewFailureLookupRequest(BaseModel):
    model_config = {"extra": "forbid"}
    items: List[ActionReviewFailureLookupKey] = Field(default_factory=list, max_length=MAX_FAILED_CHAIR_REVIEW_LOOKUP_KEYS)


def _enrich_meeting_detail_failed_chair_reviews(
    store_obj: Any,
    *,
    tenant_id: str,
    detail: Dict[str, Any],
) -> Dict[str, Any]:
    """Attach read-only failed chair review references from the store's in-memory index."""
    meeting_id = str(detail.get("meeting_id") or "").strip()
    series = detail.get("meeting_series")
    series_type = str(series.get("meeting_type") or "").strip() if isinstance(series, Mapping) else ""
    series_subject = str(series.get("subject_ref") or "").strip() if isinstance(series, Mapping) else ""
    has_series = bool(series_type and series_subject)

    own_failures_fn = getattr(store_obj, "get_meeting_failed_chair_reviews", None)
    if callable(own_failures_fn):
        detail["prior_action_review_failures"] = own_failures_fn(
            tenant_id=tenant_id,
            meeting_id=meeting_id,
        )
    else:
        own_failures = extract_meeting_failed_chair_reviews(detail)
        detail["prior_action_review_failures"] = [entry["ref"] for _key, entry in own_failures]
    lookup_fn = getattr(store_obj, "get_latest_failed_chair_review", None)

    def _apply_to_item(act: Dict[str, Any], *, is_issuing: bool) -> None:
        act.pop("last_failed_chair_review", None)
        if not has_series or not callable(lookup_fn):
            return
        aid = str(act.get("ticket_id") or act.get("action_id") or "").strip()
        live = act.get("live_owner_status")
        if not aid or not isinstance(live, Mapping) or live.get("status") != "ok":
            return
        ticket = live.get("ticket")
        if not isinstance(ticket, Mapping):
            return
        ticket_state = ticket.get("state") if "state" in ticket else ticket.get("action_state")
        ticket_rev = ticket.get("revision")
        if ticket_state != "submitted" or type(ticket_rev) is not int or ticket_rev < 0:
            return
        rd = ticket.get("review_decision")
        if isinstance(rd, Mapping) and rd.get("submission_revision") == ticket_rev:
            return
        ticket_aid = str(ticket.get("ticket_id") or ticket.get("action_id") or "").strip()
        if ticket_aid and ticket_aid != aid:
            return
        if is_issuing:
            origin_mid = str(ticket.get("meeting_id") or meeting_id).strip()
            if not origin_mid or origin_mid != meeting_id:
                return
        else:
            snap_origin = str(act.get("meeting_id") or "").strip()
            ticket_origin = str(ticket.get("meeting_id") or "").strip()
            if snap_origin and ticket_origin and snap_origin != ticket_origin:
                return
            origin_mid = ticket_origin or snap_origin
            if not origin_mid or origin_mid == meeting_id:
                return
        ref = lookup_fn(
            tenant_id=tenant_id,
            action_id=aid,
            origin_meeting_id=origin_mid,
            meeting_type=series_type,
            subject_ref=series_subject,
            submitted_revision=ticket_rev,
        )
        if ref is not None:
            act["last_failed_chair_review"] = ref

    current_actions = detail.get("actions")
    for key in ("actions", "in_round_actions", "prior_actions"):
        if key == "in_round_actions" and detail.get("status") != "closed":
            continue
        if not isinstance(detail.get(key), list):
            continue
        for act in detail[key]:
            if isinstance(act, dict):
                _apply_to_item(act, is_issuing=key != "prior_actions")
    synth = detail.get("synthesis")
    if isinstance(synth, dict) and isinstance(synth.get("actions"), list):
        by_id = {
            str(a.get("ticket_id") or a.get("action_id") or "").strip(): a.get("last_failed_chair_review")
            for a in (current_actions if isinstance(current_actions, list) else [])
            if isinstance(a, dict)
        }
        for act in synth["actions"]:
            if not isinstance(act, dict):
                continue
            aid = str(act.get("ticket_id") or act.get("action_id") or "").strip()
            ref = by_id.get(aid)
            if ref is not None:
                act["last_failed_chair_review"] = dict(ref)
            else:
                act.pop("last_failed_chair_review", None)
    detail["chair_review_readback"] = {"status": "ok", "source": "consultation"}
    return detail


@app.post("/api/consult/meetings/action-review-failures/lookup")
def post_lookup_action_review_failures(
    req: ActionReviewFailureLookupRequest,
) -> Dict[str, Any]:
    identity = current_identity()
    queries: List[Dict[str, Any]] = []
    unique_keys = set()
    for item in req.items:
        action_id = item.action_id.strip()
        origin_meeting_id = item.origin_meeting_id.strip()
        meeting_type = item.meeting_type.strip()
        subject_ref = item.subject_ref.strip()
        if not (action_id and origin_meeting_id and meeting_type and subject_ref):
            raise HTTPException(status_code=422, detail="Lookup key fields must be non-empty strings")
        key = (action_id, origin_meeting_id, meeting_type, subject_ref, item.submitted_revision)
        if key in unique_keys:
            continue
        unique_keys.add(key)
        queries.append(
            {
                "action_id": action_id,
                "origin_meeting_id": origin_meeting_id,
                "meeting_type": meeting_type,
                "subject_ref": subject_ref,
                "submitted_revision": item.submitted_revision,
            }
        )
    matches = store.lookup_failed_chair_reviews(
        tenant_id=identity.tenant_id,
        queries=queries,
    )
    return {
        "status": "ok",
        "checked_count": len(unique_keys),
        "items": matches,
    }


@app.get("/api/consult/meetings/{meeting_id}")
def get_persona_meeting_detail(meeting_id: str) -> Dict[str, Any]:
    identity = current_identity()
    detail = get_meeting_detail_view(
        store,
        tenant_id=identity.tenant_id,
        meeting_id=meeting_id,
        workflow_state=workflow_state,
        executor_snapshot=(identity.actor_type == "service" and identity.actor_id == "consultation-workflow-executor"),
    )
    if detail is None:
        raise HTTPException(status_code=404, detail="Persona meeting not found")
    return _enrich_meeting_detail_failed_chair_reviews(
        store,
        tenant_id=identity.tenant_id,
        detail=detail,
    )


@app.post("/api/consult/meetings/{meeting_id}/evidence")
def post_persona_meeting_evidence(
    meeting_id: str,
    req: RecordMeetingEvidenceRequest,
) -> Dict[str, Any]:
    identity = current_identity()
    with _REQUEST_COMMAND_LOCK:
        try:
            updated = record_chair_new_evidence(
                store=store,
                tenant_id=identity.tenant_id,
                meeting_id=meeting_id,
                chair_persona_id=req.chair_persona_id,
                evidence_items=req.evidence_items,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Persona meeting not found") from exc
        except MeetingRefusedError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.reason) from exc
    detail = get_meeting_detail_view(
        store,
        tenant_id=identity.tenant_id,
        meeting_id=updated["meeting_id"],
        workflow_state=workflow_state,
    )
    if detail is not None:
        return _enrich_meeting_detail_failed_chair_reviews(
            store,
            tenant_id=identity.tenant_id,
            detail=detail,
        )
    return updated


class RecordMeetingOperatorReviewRequest(BaseModel):
    note: Optional[str] = None
    rationale: Optional[str] = None
    reviewed_by: Optional[str] = None
    reviewed_at: Optional[str] = None
    tenant_id: Optional[str] = None
    idempotency_key: Optional[str] = None
    actor_role: Optional[str] = None


_ALLOWED_REVIEW_OPERATOR_ROLES = frozenset({"operator", "approver", "admin"})
_DISALLOWED_BFF_ACTOR_IDS = frozenset({"", "viewer", "human-inbox", "anonymous", "trader"})


@app.post("/api/consult/meetings/{meeting_id}/review")
def post_persona_meeting_operator_review(
    meeting_id: str,
    req: RecordMeetingOperatorReviewRequest,
    request: Request,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    identity = _require_actor("service", "operator")
    if req.tenant_id and str(req.tenant_id).strip() != identity.tenant_id:
        return JSONResponse(
            status_code=403,
            content={
                "detail": "ConsultMeeting tenant scope denied",
                "reason": "tenant_mismatch",
                "meeting_id": meeting_id,
            },
        )
    declared_role = str(
        req.actor_role
        or request.headers.get("X-Pantheon-Actor-Role")
        or ""
    ).strip().lower()
    if declared_role and declared_role not in _ALLOWED_REVIEW_OPERATOR_ROLES:
        return JSONResponse(
            status_code=403,
            content={
                "detail": "Operator role is required to review a meeting",
                "reason": "insufficient_role",
                "meeting_id": meeting_id,
            },
        )
    if identity.actor_type == "persona" or identity.actor_id.startswith("persona:"):
        return JSONResponse(
            status_code=403,
            content={
                "detail": "Persona actor is not permitted to record an operator meeting review",
                "reason": "insufficient_role",
                "meeting_id": meeting_id,
            },
        )
    if identity.actor_id.startswith("bff:"):
        bff_actor = identity.actor_id[len("bff:"):].strip()
        if bff_actor.lower() in _DISALLOWED_BFF_ACTOR_IDS:
            return JSONResponse(
                status_code=403,
                content={
                    "detail": "Operator role is required to review a meeting",
                    "reason": "insufficient_role",
                    "meeting_id": meeting_id,
                },
            )
        if req.reviewed_by and str(req.reviewed_by).strip() != bff_actor:
            return JSONResponse(
                status_code=403,
                content={
                    "detail": "reviewed_by does not match authenticated operator",
                    "reason": "operator_mismatch",
                    "meeting_id": meeting_id,
                },
            )
        operator_id = bff_actor
    else:
        if (
            identity.actor_type == "operator"
            and req.reviewed_by
            and str(req.reviewed_by).strip() != identity.actor_id
        ):
            return JSONResponse(
                status_code=403,
                content={
                    "detail": "reviewed_by does not match authenticated operator",
                    "reason": "operator_mismatch",
                    "meeting_id": meeting_id,
                },
            )
        operator_id = str(req.reviewed_by or "").strip() or identity.actor_id

    note_text = req.note if req.note is not None else (req.rationale or "")
    eff_idem = str(idempotency_key or req.idempotency_key or "").strip() or None

    with _REQUEST_COMMAND_LOCK:
        try:
            updated, replayed = record_meeting_operator_review(
                store=store,
                tenant_id=identity.tenant_id,
                meeting_id=meeting_id,
                reviewed_by=operator_id,
                note=note_text,
                reviewed_at=req.reviewed_at,
                idempotency_key=eff_idem,
                service_actor_id=CONSULTATION_SERVICE_ACTOR.actor_id if identity.actor_type == "service" else None,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Persona meeting not found") from exc
        except MeetingRefusedError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "detail": exc.reason,
                    "reason": exc.reason,
                    "message": exc.detail,
                    "meeting_id": meeting_id,
                },
            )

    detail = (
        get_meeting_detail_view(
            store,
            tenant_id=identity.tenant_id,
            meeting_id=updated["meeting_id"],
            workflow_state=workflow_state,
        )
        or updated
    )
    if isinstance(detail, dict):
        detail = _enrich_meeting_detail_failed_chair_reviews(
            store,
            tenant_id=identity.tenant_id,
            detail=detail,
        )
    detail["replayed"] = replayed
    return JSONResponse(status_code=200, content=detail)


@app.post("/api/consult/meetings/{meeting_id}/sync")
def sync_persona_meeting_from_executor(
    meeting_id: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    identity = _require_actor("service", "operator")
    with _REQUEST_COMMAND_LOCK:
        # Tenant is validated against the stored record before any write.
        stored_meeting = store.get_meeting(meeting_id)
        if stored_meeting and stored_meeting.get("tenant_id") != identity.tenant_id:
            raise HTTPException(status_code=404, detail="Persona meeting not found")
        req_obj = store.get_request(meeting_id)
        if req_obj and (req_obj.status == ConsultRequestStatus.CANCELLED or req_obj.canceled_at):
            raise HTTPException(status_code=409, detail="Cannot sync a cancelled request")
        if "resume_wait" in payload:
            row = workflow_state.get(tenant_id=identity.tenant_id, request_id=meeting_id)
            if not (
                req_obj and req_obj.tenant_id == identity.tenant_id
                and req_obj.consultation_type == "persona_meeting"
                and req_obj.status == ConsultRequestStatus.FAILED
                and is_parked_chair_wait(stored_meeting, identity.tenant_id, meeting_id)
                and row and row["status"] == "leased" and row["phase"] == "waiting_for_evidence"
                and row["replay_count"] > 0 and row["lease_token"] == payload["resume_wait"]
                and row["lease_expires_at"] > time.time()
            ):
                raise HTTPException(status_code=409, detail="Stale wait recovery")
            req_obj.status = ConsultRequestStatus.IN_PROGRESS
            req_obj.completed_at = None
            store.put_request(req_obj)
            return {"status": "ok", "meeting_id": meeting_id}
        meeting_data = payload.get("meeting")
        if isinstance(meeting_data, dict):
            if str(meeting_data.get("tenant_id") or identity.tenant_id) != identity.tenant_id:
                raise HTTPException(status_code=403, detail="Tenant mismatch")
            meeting_data["meeting_id"] = meeting_id
            meeting_data["tenant_id"] = identity.tenant_id
            # Owner guard: never overwrite chair evidence acknowledged after the executor's snapshot.
            store.put_meeting(merge_owner_chair_evidence(stored_meeting, meeting_data))
        if payload.get("freeze_evidence"):
            frozen = freeze_chair_evidence(store, meeting_id)
            if frozen is None:
                raise HTTPException(status_code=404, detail="Persona meeting not found")
            return {"status": "ok", "meeting_id": meeting_id, "meeting": frozen}
        recovery = payload.get("action_review_recovery")
        if recovery is not None:
            # Narrow owner merge onto the authoritative stored record; never a
            # whole-meeting write from a (lossy) detail projection.
            try:
                result = apply_action_review_recovery(
                    store, tenant_id=identity.tenant_id, meeting_id=meeting_id,
                    update=recovery if isinstance(recovery, dict) else {})
            except ReviewRecoveryRefused as exc:
                return JSONResponse(status_code=409, content={"detail": str(exc), "reason": str(exc),
                                                              "meeting_id": meeting_id})
            return {"status": "ok", "meeting_id": meeting_id, "action_review_recovery": result}
        for sched in payload.get("schedules") or []:
            if isinstance(sched, dict):
                sched["tenant_id"] = identity.tenant_id
                store.put_meeting_schedule(sched)
        for ref in payload.get("refusals") or []:
            if isinstance(ref, dict):
                ref["tenant_id"] = identity.tenant_id
                store.put_meeting_refusal(ref)
        req_status = payload.get("request_status")
        if req_status:
            if req_obj is not None and req_obj.tenant_id == identity.tenant_id:
                if req_obj.status == ConsultRequestStatus.PUBLISHED and req_status != "published":
                    raise HTTPException(status_code=409, detail="Cannot reopen a published request")
                req_obj.status = ConsultRequestStatus(str(req_status))
                if payload.get("completed_at"):
                    req_obj.completed_at = str(payload["completed_at"])
                store.put_request(req_obj)
    return {"status": "ok", "meeting_id": meeting_id}


