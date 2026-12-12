from __future__ import annotations

import json
import os
import re
import threading
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Type

from services.foundation import EventEnvelope, JsonlOutboxStore, OutboxRecord, TraceContext
from services.foundation.types import ActorRef as FoundationActorRef
from services.foundation.types import ActorType, EnvironmentName, EnvironmentScope

from .models import (
    ConsultAuditEvent,
    ConsultEvidenceAttachment,
    ConsultGateHandoff,
    ConsultMemo,
    ConsultParticipant,
    ConsultRequest,
    ConsultTranscript,
    MemoStatus,
    TranscriptEvent,
)

CONSULT_LIFECYCLE_EVENT_SCHEMA_VERSION = "consult_lifecycle_event.v1"
CONSULTATION_SERVICE_ACTOR_ID = "consultation-svc"
MEETING_OPERATOR_REVIEW_NOTE_MAX_CHARS = 2000
MEETING_OPERATOR_REVIEW_MAX_BYTES = 16384
_PG_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
FAILED_CHAIR_REVIEW_REASON = "invalid_review_criterion_or_evidence"
MAX_FAILED_CHAIR_REVIEW_LOOKUP_KEYS = 200
_SAFE_REVIEW_CODE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_FailedChairReviewKey = Tuple[str, str, str, str, str, int]


def _timestamp_sort_key(value: Any) -> Tuple[int, str]:
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        return (0, "")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return (1, parsed.astimezone(timezone.utc).isoformat(timespec="microseconds"))
    except ValueError:
        return (0, text[:64])


def _clean_review_code(value: Any, *, allow_none: bool = False) -> Tuple[bool, Optional[str]]:
    if value is None:
        return (True, None) if allow_none else (False, None)
    if not isinstance(value, str):
        return (False, None)
    text = value.strip()
    if not text:
        return (True, None) if allow_none else (False, None)
    if _SAFE_REVIEW_CODE_RE.fullmatch(text) is None:
        return (False, None)
    return (True, text)


def _failed_chair_review_href(reviewing_meeting_id: str, action_id: str) -> str:
    return (
        f"/management/meetings/{urllib.parse.quote(reviewing_meeting_id, safe='')}"
        f"?action={urllib.parse.quote(action_id, safe='')}"
    )


def extract_meeting_chair_review_index_entries(
    meeting: Mapping[str, Any],
) -> Tuple[List[Tuple[_FailedChairReviewKey, Dict[str, Any]]], List[Tuple[_FailedChairReviewKey, Tuple[Any, ...]]]]:
    """Extract unambiguously bound failed and effective chair review entries from one stored meeting.

    Read-only projection over existing owner rows (JSONL/Postgres). Ambiguous,
    index-only, non-submitted, non-integer-revision, missing-series, or
    recovered/effective rows never produce a failed-review entry.
    """
    if not isinstance(meeting, Mapping):
        return [], []
    status = str(meeting.get("status") or "").strip().lower()
    if status not in {"closed", "completed"}:
        return [], []
    reviewing_meeting_id = meeting.get("meeting_id")
    if not isinstance(reviewing_meeting_id, str) or not reviewing_meeting_id.strip() or len(reviewing_meeting_id.strip()) > 256:
        return [], []
    reviewing_meeting_id = reviewing_meeting_id.strip()
    raw_tenant = meeting.get("tenant_id")
    tenant_id = raw_tenant.strip() if isinstance(raw_tenant, str) and raw_tenant.strip() else "default"
    if len(tenant_id) > 256:
        return [], []

    series = meeting.get("meeting_series")
    if not isinstance(series, Mapping):
        return [], []
    series_type = series.get("meeting_type")
    series_subject = series.get("subject_ref")
    if (
        not isinstance(series_type, str)
        or not series_type.strip()
        or len(series_type.strip()) > 64
        or not isinstance(series_subject, str)
        or not series_subject.strip()
        or len(series_subject.strip()) > 256
    ):
        return [], []
    series_type = series_type.strip()
    series_subject = series_subject.strip()

    synthesis = meeting.get("synthesis")
    prior_actions = meeting.get("prior_actions")
    if not isinstance(synthesis, Mapping) or not isinstance(prior_actions, list) or not prior_actions:
        return [], []

    pa_by_id: Dict[str, List[Mapping[str, Any]]] = {}
    for pa in prior_actions:
        if not isinstance(pa, Mapping):
            continue
        aid = pa.get("action_id")
        if isinstance(aid, str) and aid.strip():
            pa_by_id.setdefault(aid.strip(), []).append(pa)

    closed_at = meeting.get("closed_at")
    created_at = meeting.get("created_at")
    reviewed_at_raw = (
        closed_at.strip()
        if isinstance(closed_at, str) and closed_at.strip()
        else (created_at.strip() if isinstance(created_at, str) and created_at.strip() else None)
    )
    reviewed_at = reviewed_at_raw[:64] if reviewed_at_raw else None
    sort_key = (
        _timestamp_sort_key(closed_at if isinstance(closed_at, str) and closed_at.strip() else created_at),
        _timestamp_sort_key(created_at),
        reviewing_meeting_id,
    )

    effective_action_ids: set[str] = set()
    effective_entries: List[Tuple[_FailedChairReviewKey, Tuple[Any, ...]]] = []
    raw_action_reviews = synthesis.get("action_reviews")
    if isinstance(raw_action_reviews, list):
        for rev in raw_action_reviews:
            if not isinstance(rev, Mapping):
                continue
            aid = rev.get("action_id")
            if not isinstance(aid, str) or not aid.strip():
                continue
            aid = aid.strip()
            effective_action_ids.add(aid)
            if rev.get("decision") not in {"accept", "return"}:
                continue
            pa_entries = pa_by_id.get(aid, [])
            if len(pa_entries) != 1:
                continue
            pa = pa_entries[0]
            origin_mid = pa.get("meeting_id")
            if not isinstance(origin_mid, str) or not origin_mid.strip() or origin_mid.strip() == reviewing_meeting_id:
                continue
            sub_rev = rev.get("submitted_revision")
            pa_rev = pa.get("revision")
            eff_rev = (
                sub_rev
                if type(sub_rev) is int and sub_rev >= 0
                else (pa_rev if type(pa_rev) is int and pa_rev >= 0 else None)
            )
            if eff_rev is not None:
                effective_entries.append(
                    ((tenant_id, aid, origin_mid.strip(), series_type, series_subject, eff_rev), sort_key)
                )

    raw_recoveries = meeting.get("action_review_recoveries")
    if isinstance(raw_recoveries, list):
        for rec in raw_recoveries:
            if isinstance(rec, Mapping) and isinstance(rec.get("action_id"), str) and rec["action_id"].strip():
                effective_action_ids.add(rec["action_id"].strip())

    raw_rejected = synthesis.get("rejected_actions")
    if not isinstance(raw_rejected, list) or not raw_rejected:
        return [], effective_entries

    rej_by_id: Dict[str, List[Mapping[str, Any]]] = {}
    for rej in raw_rejected:
        if not isinstance(rej, Mapping):
            continue
        aid = rej.get("action_id")
        if isinstance(aid, str) and aid.strip():
            rej_by_id.setdefault(aid.strip(), []).append(rej)

    failed_entries: List[Tuple[_FailedChairReviewKey, Dict[str, Any]]] = []
    for aid, rej_entries in rej_by_id.items():
        if len(aid) > 256 or aid in effective_action_ids:
            continue
        pa_entries = pa_by_id.get(aid, [])
        if len(pa_entries) != 1:
            continue
        pa = pa_entries[0]
        if pa.get("ticket_id") is not None and str(pa.get("ticket_id")).strip() != aid:
            continue
        if pa.get("tenant_id") is not None and str(pa.get("tenant_id")).strip() != tenant_id:
            continue
        if pa.get("meeting_type") is not None and str(pa.get("meeting_type")).strip() != series_type:
            continue
        if pa.get("subject_ref") is not None and str(pa.get("subject_ref")).strip() != series_subject:
            continue
        origin_mid = pa.get("meeting_id")
        if (
            not isinstance(origin_mid, str)
            or not origin_mid.strip()
            or len(origin_mid.strip()) > 256
            or origin_mid.strip() == reviewing_meeting_id
        ):
            continue
        origin_mid = origin_mid.strip()
        if pa.get("state") != "submitted":
            continue
        revision = pa.get("revision")
        if type(revision) is not int or revision < 0:
            continue

        pairs: set[Tuple[str, Optional[str]]] = set()
        valid_group = True
        for entry in rej_entries:
            if "index" in entry:
                valid_group = False
                break
            reason_ok, reason = _clean_review_code(entry.get("reason"), allow_none=False)
            if not reason_ok or reason != FAILED_CHAIR_REVIEW_REASON:
                valid_group = False
                break
            detail_ok, detail = _clean_review_code(entry.get("detail"), allow_none=True)
            if not detail_ok:
                valid_group = False
                break
            pairs.add((reason, detail))
        if not valid_group or len(pairs) != 1:
            continue
        reason, detail = next(iter(pairs))
        ref: Dict[str, Any] = {
            "action_id": aid,
            "origin_meeting_id": origin_mid,
            "reviewing_meeting_id": reviewing_meeting_id,
            "reviewing_meeting_href": _failed_chair_review_href(reviewing_meeting_id, aid),
            "submitted_revision": revision,
            "reason": reason,
            "detail": detail,
            "reviewed_at": reviewed_at,
        }
        key: _FailedChairReviewKey = (
            tenant_id,
            aid,
            origin_mid,
            series_type,
            series_subject,
            revision,
        )
        failed_entries.append((key, {"ref": ref, "sort_key": sort_key}))

    return failed_entries, effective_entries


def extract_meeting_failed_chair_reviews(
    meeting: Mapping[str, Any],
) -> List[Tuple[_FailedChairReviewKey, Dict[str, Any]]]:
    failed_entries, _effective_entries = extract_meeting_chair_review_index_entries(meeting)
    return failed_entries


def _validate_meeting_operator_review_write(
    existing: Optional[Dict[str, Any]],
    incoming: Dict[str, Any],
) -> None:
    existing_review = existing.get("operator_review") if isinstance(existing, dict) else None
    incoming_review = incoming.get("operator_review")
    if (
        isinstance(existing_review, dict)
        and str(existing_review.get("status") or "").strip().lower() == "reviewed"
    ):
        if incoming_review != existing_review:
            raise ValueError("Persisted meeting operator_review is immutable")
    if incoming_review is not None:
        if not isinstance(incoming_review, dict):
            raise ValueError("meeting operator_review must be a dict")
        note = str(incoming_review.get("note") or "").strip()
        if not note or len(note) > MEETING_OPERATOR_REVIEW_NOTE_MAX_CHARS:
            raise ValueError(
                f"meeting operator_review note must be 1..{MEETING_OPERATOR_REVIEW_NOTE_MAX_CHARS} chars"
            )
        reviewed_by = str(incoming_review.get("reviewed_by") or "").strip()
        if not reviewed_by or len(reviewed_by) > 256:
            raise ValueError("meeting operator_review reviewed_by must be 1..256 chars")
        for key in ("status", "disposition", "reviewed_at", "cause", "unreadable_reason", "idempotency_key"):
            val = incoming_review.get(key)
            if val is not None and len(str(val)) > 256:
                raise ValueError(f"meeting operator_review {key} exceeds 256 chars")
        encoded = json.dumps(incoming_review, ensure_ascii=False, sort_keys=True).encode("utf-8")
        if len(encoded) > MEETING_OPERATOR_REVIEW_MAX_BYTES:
            raise ValueError(
                f"meeting operator_review exceeds {MEETING_OPERATOR_REVIEW_MAX_BYTES} bytes"
            )


def _quote_pg(identifier: str) -> str:
    parts = identifier.split(".")
    if not parts or any(_PG_IDENTIFIER_RE.fullmatch(part) is None for part in parts):
        raise ValueError(f"Invalid Postgres identifier: {identifier}")
    return ".".join(f'"{part}"' for part in parts)


def _model_to_data(model: Any) -> Dict[str, Any]:
    if hasattr(model, "model_dump"):
        return model.model_dump(mode="json")
    if isinstance(model, dict):
        return model
    raise TypeError(f"Unsupported model type for serialization: {type(model)}")


def _model_copy(model: Any) -> Any:
    if hasattr(model, "model_copy"):
        return model.model_copy(deep=True)
    import copy
    return copy.deepcopy(model)


def _model_from_data(model_cls: Type[Any], data: Dict[str, Any]) -> Any:
    if hasattr(model_cls, "model_validate"):
        return model_cls.model_validate(data)
    return model_cls(**data)


def _model_json(model: Any) -> str:
    if hasattr(model, "model_dump_json"):
        return model.model_dump_json()
    return json.dumps(model)


class ConsultationStore:
    """Append/replay-backed store for consultation lifecycle objects."""

    def __init__(self, data_dir: str):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.requests_path = self.data_dir / "consult_requests.json"
        self.memos_path = self.data_dir / "consult_memos.json"
        self.participants_path = self.data_dir / "consult_participants.json"
        self.transcripts_path = self.data_dir / "consult_transcripts.json"
        self.evidence_path = self.data_dir / "consult_evidence_attachments.json"
        self.handoffs_path = self.data_dir / "consult_gate_handoffs.json"
        self.audit_log_path = self.data_dir / "consult_audit.jsonl"
        self.memo_publications_path = self.data_dir / "consult_memo_publications.jsonl"
        self.lifecycle_log_path = self.data_dir / "consult_lifecycle_events.jsonl"
        self.outbox_path = self.data_dir / "consult_outbox.jsonl"
        self.outbox = JsonlOutboxStore(self.outbox_path)

        self._requests: Dict[str, ConsultRequest] = {}
        self._memos: Dict[str, ConsultMemo] = {}
        self._participants: Dict[str, ConsultParticipant] = {}
        self._transcripts: Dict[str, ConsultTranscript] = {}
        self._evidence: Dict[str, ConsultEvidenceAttachment] = {}
        self._handoffs: Dict[str, ConsultGateHandoff] = {}
        self._meetings: Dict[str, Dict[str, Any]] = {}
        self._meeting_schedules: Dict[str, Dict[str, Any]] = {}
        self._meeting_action_reviews: Dict[Tuple[str, ...], Dict[str, Any]] = {}
        self._failed_chair_reviews_by_key: Dict[_FailedChairReviewKey, Dict[str, Dict[str, Any]]] = {}
        self._failed_chair_review_keys_by_meeting: Dict[str, List[_FailedChairReviewKey]] = {}
        self._effective_chair_reviews_by_key: Dict[_FailedChairReviewKey, Dict[str, Tuple[Any, ...]]] = {}
        self._effective_chair_review_keys_by_meeting: Dict[str, List[_FailedChairReviewKey]] = {}
        self._meeting_refusals: Dict[str, Dict[str, Any]] = {}
        self._last_lifecycle_event_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._pending_meeting_reviews: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._next_sequence_no = 1

        if self.lifecycle_log_path.exists():
            self._replay_lifecycle_log()
        else:
            self._load_legacy_snapshots()
            self._migrate_legacy_snapshots_to_lifecycle_log()

    def _load_snapshot(self, path: Path, model_cls: Type[Any]) -> Dict[str, Any]:
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text())
            return {key: _model_from_data(model_cls, value) for key, value in raw.items()}
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}

    def _append_jsonl(self, path: Path, payload: Dict[str, Any]) -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True) + "\n")

    def _load_legacy_snapshots(self) -> None:
        self._requests = self._load_snapshot(self.requests_path, ConsultRequest)
        self._memos = self._load_snapshot(self.memos_path, ConsultMemo)
        self._participants = self._load_snapshot(self.participants_path, ConsultParticipant)
        self._transcripts = self._load_snapshot(self.transcripts_path, ConsultTranscript)
        self._evidence = self._load_snapshot(self.evidence_path, ConsultEvidenceAttachment)
        self._handoffs = self._load_snapshot(self.handoffs_path, ConsultGateHandoff)

    def _migrate_legacy_snapshots_to_lifecycle_log(self) -> None:
        for request in self._requests.values():
            self._append_lifecycle_event(
                record_type="request",
                record_id=request.request_id,
                trace_id=request.trace_id,
                payload=_model_to_data(request),
            )
        for participant in self._participants.values():
            request = self._requests.get(participant.request_id)
            self._append_lifecycle_event(
                record_type="participant",
                record_id=participant.participant_id,
                trace_id=request.trace_id if request else participant.request_id,
                payload=_model_to_data(participant),
            )
        for attachment in self._evidence.values():
            self._append_lifecycle_event(
                record_type="evidence_attachment",
                record_id=attachment.attachment_id,
                trace_id=attachment.trace_id,
                payload=_model_to_data(attachment),
            )
        for transcript in self._transcripts.values():
            request = self._requests.get(transcript.request_id)
            self._append_lifecycle_event(
                record_type="transcript",
                record_id=transcript.request_id,
                trace_id=request.trace_id if request else transcript.request_id,
                payload=_model_to_data(transcript),
            )
        for memo in self._memos.values():
            self._append_lifecycle_event(
                record_type="memo",
                record_id=memo.memo_id,
                trace_id=memo.trace_id,
                payload=_model_to_data(memo),
            )
        for handoff in self._handoffs.values():
            self._append_lifecycle_event(
                record_type="gate_handoff",
                record_id=handoff.handoff_id,
                trace_id=handoff.trace_id,
                payload=_model_to_data(handoff),
            )

    def _replay_lifecycle_log(self) -> None:
        with self.lifecycle_log_path.open("r", encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                event = json.loads(line)
                self._next_sequence_no = max(
                    self._next_sequence_no,
                    int(event.get("sequence_no", 0)) + 1,
                )
                self._apply_lifecycle_event(event)

    def _apply_lifecycle_event(self, event: Dict[str, Any]) -> None:
        record_type = event.get("record_type")
        record_id = str(event.get("record_id", ""))
        payload = dict(event.get("payload", {}))
        if event.get("operation") != "upsert" or not record_id:
            return
        self._last_lifecycle_event_by_key[(str(record_type), record_id)] = _model_copy(event)
        if record_type == "request":
            self._requests[record_id] = _model_from_data(ConsultRequest, payload)
        elif record_type == "memo":
            self._memos[record_id] = _model_from_data(ConsultMemo, payload)
        elif record_type == "participant":
            self._participants[record_id] = _model_from_data(ConsultParticipant, payload)
        elif record_type == "transcript":
            self._transcripts[record_id] = _model_from_data(ConsultTranscript, payload)
        elif record_type == "evidence_attachment":
            self._evidence[record_id] = _model_from_data(ConsultEvidenceAttachment, payload)
        elif record_type == "gate_handoff":
            self._handoffs[record_id] = _model_from_data(ConsultGateHandoff, payload)
        elif record_type == "persona_meeting":
            self._meetings[record_id] = _model_copy(payload)
            self._index_meeting_failed_chair_reviews(record_id, payload)
        elif record_type == "meeting_schedule":
            self._meeting_schedules[record_id] = _model_copy(payload)
            # Cadence has one slot per chair/type; review progress belongs to
            # each stable subject. Derive both projections from the existing
            # events, including older events whose cadence slot was replaced.
            series = payload.get("meeting_series")
            if isinstance(series, dict) and series.get("subject_ref"):
                key = (str(payload.get("tenant_id") or "default"), str(payload["persona_id"]),
                       str(payload["meeting_type"]), str(series.get("meeting_type") or ""),
                       str(series["subject_ref"]))
                self._meeting_action_reviews[key] = _model_copy({
                    k: payload[k] for k in ("meeting_series", "action_review_watermark", "action_review_scan")
                    if k in payload
                })
        elif record_type == "meeting_refusal":
            self._meeting_refusals[record_id] = _model_copy(payload)

    def _has_outbox_for_lifecycle_event(self, lifecycle_event: Dict[str, Any]) -> bool:
        target_event_id = str(lifecycle_event.get("event_id") or "").strip()
        if not target_event_id:
            return False
        target_idem = f"consult-lifecycle:{target_event_id}"
        for rec in self.outbox.load():
            ev = getattr(rec, "event", None)
            if getattr(ev, "idempotency_key", None) == target_idem:
                return True
            payload = getattr(ev, "payload", None)
            if isinstance(payload, dict) and str(payload.get("event_id") or "") == target_event_id:
                return True
        return False

    def _append_lifecycle_event(
        self,
        *,
        record_type: str,
        record_id: str,
        trace_id: str,
        payload: Dict[str, Any],
    ) -> None:
        event = {
            "schema_version": CONSULT_LIFECYCLE_EVENT_SCHEMA_VERSION,
            "event_id": f"cle-{uuid.uuid4().hex[:12]}",
            "sequence_no": self._next_sequence_no,
            "operation": "upsert",
            "record_type": record_type,
            "record_id": record_id,
            "trace_id": trace_id,
            "producer_service": CONSULTATION_SERVICE_ACTOR_ID,
            "payload": payload,
        }
        self._append_jsonl(self.lifecycle_log_path, event)
        self._next_sequence_no += 1
        self._apply_lifecycle_event(event)
        self._append_outbox_event(event)

    def _append_outbox_event(self, lifecycle_event: Dict[str, Any]) -> None:
        trace_id = str(lifecycle_event["trace_id"])
        trace = TraceContext(
            trace_id=trace_id,
            correlation_id=trace_id,
            environment=EnvironmentScope(name=EnvironmentName.DEV),
            actor_ref=FoundationActorRef(
                actor_type=ActorType.SERVICE,
                actor_id=CONSULTATION_SERVICE_ACTOR_ID,
            ),
            source_system=CONSULTATION_SERVICE_ACTOR_ID,
        )
        event = EventEnvelope.new(
            event_type=f"consultation.{lifecycle_event['record_type']}.upserted",
            aggregate_type="consultation",
            aggregate_id=str(lifecycle_event["record_id"]),
            sequence_no=int(lifecycle_event["sequence_no"]),
            trace=trace,
            payload=lifecycle_event,
            producer_service=CONSULTATION_SERVICE_ACTOR_ID,
            idempotency_key=f"consult-lifecycle:{lifecycle_event['event_id']}",
        )
        self.outbox.append(OutboxRecord.new(owner_service=CONSULTATION_SERVICE_ACTOR_ID, event=event))

    # --- Requests ---

    def put_request(self, request: ConsultRequest) -> None:
        self._append_lifecycle_event(
            record_type="request",
            record_id=request.request_id,
            trace_id=request.trace_id,
            payload=_model_to_data(request),
        )
        self._requests[request.request_id] = _model_copy(request)

    def get_request(self, request_id: str) -> Optional[ConsultRequest]:
        request = self._requests.get(request_id)
        return _model_copy(request) if request else None

    def list_requests(self) -> List[ConsultRequest]:
        return [_model_copy(request) for request in self._requests.values()]

    # --- Memos ---

    def put_memo(self, memo: ConsultMemo) -> None:
        existing = self._memos.get(memo.memo_id)
        if existing and existing.status == MemoStatus.PUBLISHED:
            if _model_to_data(existing) != _model_to_data(memo):
                raise ValueError("Published consultation memos are immutable")
            return

        saved_memo = _model_copy(memo)
        self._append_lifecycle_event(
            record_type="memo",
            record_id=saved_memo.memo_id,
            trace_id=saved_memo.trace_id,
            payload=_model_to_data(saved_memo),
        )
        self._memos[memo.memo_id] = saved_memo

        if saved_memo.status == MemoStatus.PUBLISHED:
            self._append_jsonl(
                self.memo_publications_path,
                {
                    "memo_id": saved_memo.memo_id,
                    "request_id": saved_memo.request_id,
                    "published_at": saved_memo.published_at,
                    "payload": _model_to_data(saved_memo),
                },
            )

    def get_memo(self, memo_id: str) -> Optional[ConsultMemo]:
        memo = self._memos.get(memo_id)
        return _model_copy(memo) if memo else None

    def list_memos(self) -> List[ConsultMemo]:
        return [_model_copy(memo) for memo in self._memos.values()]

    def list_memos_for_request(self, request_id: str) -> List[ConsultMemo]:
        return [
            _model_copy(memo)
            for memo in self._memos.values()
            if memo.request_id == request_id
        ]

    def list_memos_for_target(self, target_type: str, target_id: str) -> List[ConsultMemo]:
        return [
            _model_copy(memo)
            for memo in self._memos.values()
            if memo.target_type == target_type and memo.target_id == target_id
        ]

    # --- Participants ---

    def put_participant(self, participant: ConsultParticipant) -> None:
        request = self._requests.get(participant.request_id)
        self._append_lifecycle_event(
            record_type="participant",
            record_id=participant.participant_id,
            trace_id=request.trace_id if request else participant.request_id,
            payload=_model_to_data(participant),
        )
        self._participants[participant.participant_id] = _model_copy(participant)

    def get_participant(self, participant_id: str) -> Optional[ConsultParticipant]:
        participant = self._participants.get(participant_id)
        return _model_copy(participant) if participant else None

    def list_participants_for_request(self, request_id: str) -> List[ConsultParticipant]:
        return [
            _model_copy(participant)
            for participant in self._participants.values()
            if participant.request_id == request_id
        ]

    # --- Transcripts ---

    def get_transcript(self, request_id: str) -> Optional[ConsultTranscript]:
        transcript = self._transcripts.get(request_id)
        return _model_copy(transcript) if transcript else None

    def list_transcripts(self) -> List[ConsultTranscript]:
        return [_model_copy(transcript) for transcript in self._transcripts.values()]

    def put_transcript(self, transcript: ConsultTranscript) -> None:
        request = self._requests.get(transcript.request_id)
        self._append_lifecycle_event(
            record_type="transcript",
            record_id=transcript.request_id,
            trace_id=request.trace_id if request else transcript.request_id,
            payload=_model_to_data(transcript),
        )
        self._transcripts[transcript.request_id] = _model_copy(transcript)

    def add_transcript_event(self, request_id: str, event: TranscriptEvent) -> None:
        transcript = self.get_transcript(request_id)
        if not transcript:
            transcript = ConsultTranscript(
                transcript_id=f"tr-{request_id}",
                session_id=request_id,
                request_id=request_id,
                events=[],
            )
        transcript.events.append(event)
        self.put_transcript(transcript)

    # --- Evidence ---

    def put_evidence_attachment(self, attachment: ConsultEvidenceAttachment) -> None:
        if attachment.attachment_id in self._evidence:
            raise ValueError("Consultation evidence attachments are append-only")
        self._append_lifecycle_event(
            record_type="evidence_attachment",
            record_id=attachment.attachment_id,
            trace_id=attachment.trace_id,
            payload=_model_to_data(attachment),
        )
        self._evidence[attachment.attachment_id] = _model_copy(attachment)

    def get_evidence_attachment(
        self, attachment_id: str
    ) -> Optional[ConsultEvidenceAttachment]:
        attachment = self._evidence.get(attachment_id)
        return _model_copy(attachment) if attachment else None

    def list_evidence_for_request(self, request_id: str) -> List[ConsultEvidenceAttachment]:
        return [
            _model_copy(attachment)
            for attachment in self._evidence.values()
            if attachment.request_id == request_id
        ]

    # --- Handoffs ---

    def put_handoff(self, handoff: ConsultGateHandoff) -> None:
        self._append_lifecycle_event(
            record_type="gate_handoff",
            record_id=handoff.handoff_id,
            trace_id=handoff.trace_id,
            payload=_model_to_data(handoff),
        )
        self._handoffs[handoff.handoff_id] = _model_copy(handoff)

    def get_handoff(self, handoff_id: str) -> Optional[ConsultGateHandoff]:
        handoff = self._handoffs.get(handoff_id)
        return _model_copy(handoff) if handoff else None

    def list_handoffs(self) -> List[ConsultGateHandoff]:
        return [_model_copy(handoff) for handoff in self._handoffs.values()]

    def list_handoffs_for_request(self, request_id: str) -> List[ConsultGateHandoff]:
        return [
            _model_copy(handoff)
            for handoff in self._handoffs.values()
            if handoff.request_id == request_id
        ]

    def list_handoffs_for_target(self, target_gate: str) -> List[ConsultGateHandoff]:
        return [
            _model_copy(handoff)
            for handoff in self._handoffs.values()
            if handoff.target_gate == target_gate
        ]

    # --- Audit ---

    def append_audit(self, event: ConsultAuditEvent) -> None:
        with self._lock:
            with self.audit_log_path.open("a", encoding="utf-8") as handle:
                handle.write(_model_json(event) + "\n")

    def list_audit_for_request(self, request_id: str) -> List[ConsultAuditEvent]:
        with self._lock:
            if not self.audit_log_path.exists():
                return []
            events: List[ConsultAuditEvent] = []
            with self.audit_log_path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    event = _model_from_data(ConsultAuditEvent, json.loads(line))
                    if event.request_id == request_id:
                        events.append(event)
            return events

    # --- Deliberative Persona Meetings ---

    def put_meeting(self, meeting: Dict[str, Any]) -> None:
        with self._lock:
            meeting_id = str(meeting["meeting_id"])
            trace_id = str(meeting.get("trace_id") or meeting_id)
            saved = _model_copy(dict(meeting))
            existing = self._meetings.get(meeting_id)
            _validate_meeting_operator_review_write(existing, saved)
            if existing is not None and existing == saved:
                last_event = self._last_lifecycle_event_by_key.get(("persona_meeting", meeting_id))
                if last_event is not None and not self._has_outbox_for_lifecycle_event(last_event):
                    self._append_outbox_event(last_event)
                return
            self._append_lifecycle_event(
                record_type="persona_meeting",
                record_id=meeting_id,
                trace_id=trace_id,
                payload=saved,
            )
            self._meetings[meeting_id] = saved

    def get_meeting(self, meeting_id: str) -> Optional[Dict[str, Any]]:
        meeting = self._meetings.get(meeting_id)
        return _model_copy(meeting) if meeting else None

    def list_meetings(self) -> List[Dict[str, Any]]:
        return [_model_copy(meeting) for meeting in self._meetings.values()]

    def _index_meeting_failed_chair_reviews(self, meeting_id: str, payload: Mapping[str, Any]) -> None:
        for old_key in self._failed_chair_review_keys_by_meeting.pop(meeting_id, []):
            bucket = self._failed_chair_reviews_by_key.get(old_key)
            if bucket is not None:
                bucket.pop(meeting_id, None)
                if not bucket:
                    self._failed_chair_reviews_by_key.pop(old_key, None)
        for old_key in self._effective_chair_review_keys_by_meeting.pop(meeting_id, []):
            bucket = self._effective_chair_reviews_by_key.get(old_key)
            if bucket is not None:
                bucket.pop(meeting_id, None)
                if not bucket:
                    self._effective_chair_reviews_by_key.pop(old_key, None)

        failed_entries, effective_entries = extract_meeting_chair_review_index_entries(payload)
        if failed_entries:
            keys: List[_FailedChairReviewKey] = []
            for key, entry in failed_entries:
                self._failed_chair_reviews_by_key.setdefault(key, {})[meeting_id] = entry
                keys.append(key)
            self._failed_chair_review_keys_by_meeting[meeting_id] = keys
        if effective_entries:
            eff_keys: List[_FailedChairReviewKey] = []
            for key, sort_key in effective_entries:
                self._effective_chair_reviews_by_key.setdefault(key, {})[meeting_id] = sort_key
                eff_keys.append(key)
            self._effective_chair_review_keys_by_meeting[meeting_id] = eff_keys

    def get_latest_failed_chair_review(
        self,
        *,
        tenant_id: str,
        action_id: str,
        origin_meeting_id: str,
        meeting_type: str,
        subject_ref: str,
        submitted_revision: int,
    ) -> Optional[Dict[str, Any]]:
        """Direct O(1) by-key lookup of the latest unrecorded failed chair review for one submitted revision."""
        if (
            type(submitted_revision) is not int
            or submitted_revision < 0
            or not all(
                isinstance(val, str) and val.strip()
                for val in (tenant_id, action_id, origin_meeting_id, meeting_type, subject_ref)
            )
        ):
            return None
        key: _FailedChairReviewKey = (
            tenant_id.strip(),
            action_id.strip(),
            origin_meeting_id.strip(),
            meeting_type.strip(),
            subject_ref.strip(),
            submitted_revision,
        )
        with self._lock:
            candidates = self._failed_chair_reviews_by_key.get(key)
            if not candidates:
                return None
            best = max(candidates.values(), key=lambda entry: entry["sort_key"])
            effective = self._effective_chair_reviews_by_key.get(key)
            if effective and max(effective.values()) >= best["sort_key"]:
                return None
            return _model_copy(best["ref"])

    def get_meeting_failed_chair_reviews(
        self,
        *,
        tenant_id: str,
        meeting_id: str,
    ) -> List[Dict[str, Any]]:
        """Return historical failed chair review attempts recorded by one stored meeting."""
        clean_tenant = tenant_id.strip() if isinstance(tenant_id, str) else ""
        clean_meeting = meeting_id.strip() if isinstance(meeting_id, str) else ""
        if not clean_tenant or not clean_meeting:
            return []
        with self._lock:
            keys = self._failed_chair_review_keys_by_meeting.get(clean_meeting) or []
            out: List[Dict[str, Any]] = []
            for key in keys:
                if key[0] != clean_tenant:
                    continue
                bucket = self._failed_chair_reviews_by_key.get(key)
                if not bucket:
                    continue
                entry = bucket.get(clean_meeting)
                if entry is not None:
                    out.append(_model_copy(entry["ref"]))
            return out

    def lookup_failed_chair_reviews(
        self,
        *,
        tenant_id: str,
        queries: Sequence[Mapping[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Bounded by-key batch lookup of latest failed chair reviews for one tenant."""
        if len(queries) > MAX_FAILED_CHAIR_REVIEW_LOOKUP_KEYS:
            raise ValueError(f"At most {MAX_FAILED_CHAIR_REVIEW_LOOKUP_KEYS} lookup keys are allowed")
        seen: set[_FailedChairReviewKey] = set()
        results: List[Dict[str, Any]] = []
        with self._lock:
            for item in queries:
                if not isinstance(item, Mapping):
                    continue
                rev = item.get("submitted_revision")
                if type(rev) is not int or rev < 0:
                    continue
                action_id = str(item.get("action_id") or "").strip()
                origin_meeting_id = str(item.get("origin_meeting_id") or "").strip()
                meeting_type = str(item.get("meeting_type") or "").strip()
                subject_ref = str(item.get("subject_ref") or "").strip()
                if not (action_id and origin_meeting_id and meeting_type and subject_ref):
                    continue
                key: _FailedChairReviewKey = (
                    tenant_id.strip(),
                    action_id,
                    origin_meeting_id,
                    meeting_type,
                    subject_ref,
                    rev,
                )
                if key in seen:
                    continue
                seen.add(key)
                found = self.get_latest_failed_chair_review(
                    tenant_id=tenant_id,
                    action_id=action_id,
                    origin_meeting_id=origin_meeting_id,
                    meeting_type=meeting_type,
                    subject_ref=subject_ref,
                    submitted_revision=rev,
                )
                if found is not None:
                    results.append(found)
        return results

    def put_meeting_schedule(self, schedule_entry: Dict[str, Any]) -> None:
        tenant_id = str(schedule_entry.get("tenant_id") or "default")
        persona_id = str(schedule_entry["persona_id"])
        meeting_type = str(schedule_entry["meeting_type"])
        record_id = f"{tenant_id}:{persona_id}:{meeting_type}"
        with self._lock:
            # Peer attendance sends only cadence. Preserve the independently
            # owned chair scan in the same serialized write and replay record.
            saved = _model_copy({**self._meeting_schedules.get(record_id, {}), **schedule_entry})
            self._append_lifecycle_event(
                record_type="meeting_schedule",
                record_id=record_id,
                trace_id=record_id,
                payload=saved,
            )
            self._meeting_schedules[record_id] = saved

    def list_meeting_schedules(self) -> List[Dict[str, Any]]:
        return [_model_copy(item) for item in self._meeting_schedules.values()]

    def get_meeting_schedule(self, tenant_id: str, persona_id: str, meeting_type: str,
                             *, meeting_series: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
        """Direct cadence or exact-series review lookup, without archive scans."""
        if meeting_series is not None:
            key = (tenant_id, persona_id, meeting_type, str(meeting_series.get("meeting_type") or ""),
                   str(meeting_series.get("subject_ref") or ""))
            review = self._meeting_action_reviews.get(key)
            return _model_copy(review) if review else None
        row = self._meeting_schedules.get(f"{tenant_id}:{persona_id}:{meeting_type}")
        return _model_copy(row) if row else None

    def put_meeting_refusal(self, refusal: Dict[str, Any]) -> None:
        refusal_id = str(refusal.get("refusal_id") or f"ref-{uuid.uuid4().hex[:12]}")
        saved = _model_copy({**refusal, "refusal_id": refusal_id})
        self._append_lifecycle_event(
            record_type="meeting_refusal",
            record_id=refusal_id,
            trace_id=str(refusal.get("trace_id") or refusal_id),
            payload=saved,
        )
        self._meeting_refusals[refusal_id] = saved

    def list_meeting_refusals(self) -> List[Dict[str, Any]]:
        return [_model_copy(item) for item in self._meeting_refusals.values()]


class _PostgresOutboxStore:
    def __init__(self, store: "PostgresConsultationStore") -> None:
        self._store = store

    def append(self, record: OutboxRecord) -> None:
        self._store._insert_json_payload(
            self._store.outbox_table,
            (
                "outbox_id",
                "owner_service",
                "payload",
            ),
            (
                record.outbox_id,
                record.owner_service,
                record.to_dict(),
            ),
        )

    def load(self) -> List[OutboxRecord]:
        rows = self._store._select_payloads(self._store.outbox_table, "append_id")
        return [OutboxRecord.from_dict(payload) for payload in rows]


class PostgresConsultationStore(ConsultationStore):
    """Postgres-backed consultation store pilot.

    Write owner: consultation-svc. JSONL remains the default store; this
    implementation is activated only by explicit env through
    build_consultation_store().
    """

    def __init__(
        self,
        dsn: str,
        *,
        lifecycle_table: str = "consult_svc.lifecycle_events",
        audit_table: str = "consult_svc.audit_events",
        memo_publications_table: str = "consult_svc.memo_publications",
        outbox_table: str = "consult_svc.outbox_records",
        bootstrap: bool = True,
    ) -> None:
        if not dsn:
            raise ValueError("Postgres DSN is required for PostgresConsultationStore")
        self.dsn = dsn
        self.lifecycle_table = _quote_pg(lifecycle_table)
        self.audit_table = _quote_pg(audit_table)
        self.memo_publications_table = _quote_pg(memo_publications_table)
        self.outbox_table = _quote_pg(outbox_table)
        self._tables = [
            lifecycle_table,
            audit_table,
            memo_publications_table,
            outbox_table,
        ]
        self.data_dir = Path(f"postgres:{lifecycle_table}")
        self.outbox = _PostgresOutboxStore(self)
        self._requests: Dict[str, ConsultRequest] = {}
        self._memos: Dict[str, ConsultMemo] = {}
        self._participants: Dict[str, ConsultParticipant] = {}
        self._transcripts: Dict[str, ConsultTranscript] = {}
        self._evidence: Dict[str, ConsultEvidenceAttachment] = {}
        self._handoffs: Dict[str, ConsultGateHandoff] = {}
        self._meetings: Dict[str, Dict[str, Any]] = {}
        self._meeting_schedules: Dict[str, Dict[str, Any]] = {}
        self._meeting_action_reviews: Dict[Tuple[str, ...], Dict[str, Any]] = {}
        self._failed_chair_reviews_by_key: Dict[_FailedChairReviewKey, Dict[str, Dict[str, Any]]] = {}
        self._failed_chair_review_keys_by_meeting: Dict[str, List[_FailedChairReviewKey]] = {}
        self._effective_chair_reviews_by_key: Dict[_FailedChairReviewKey, Dict[str, Tuple[Any, ...]]] = {}
        self._effective_chair_review_keys_by_meeting: Dict[str, List[_FailedChairReviewKey]] = {}
        self._meeting_refusals: Dict[str, Dict[str, Any]] = {}
        self._last_lifecycle_event_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._pending_meeting_reviews: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._next_sequence_no = 1
        if bootstrap:
            self._bootstrap()
        self.reload()

    def _connect(self):
        try:
            import psycopg  # type: ignore[import]
        except ImportError as exc:
            raise RuntimeError(
                "psycopg is required when CONSULTATION_STORE_BACKEND=postgres"
            ) from exc
        return psycopg.connect(self.dsn)

    def _bootstrap(self) -> None:
        schemas = {table.split(".", 1)[0] for table in self._tables if "." in table}
        with self._connect() as conn:
            for schema in sorted(schemas):
                conn.execute(f"CREATE SCHEMA IF NOT EXISTS {_quote_pg(schema)}")
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {self.lifecycle_table} (
                    append_id        BIGSERIAL PRIMARY KEY,
                    event_id         TEXT NOT NULL UNIQUE,
                    sequence_no      BIGINT NOT NULL,
                    record_type      TEXT NOT NULL,
                    record_id        TEXT NOT NULL,
                    trace_id         TEXT NOT NULL,
                    payload          JSONB NOT NULL,
                    event_json       JSONB NOT NULL,
                    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {self.audit_table} (
                    append_id   BIGSERIAL PRIMARY KEY,
                    audit_id    TEXT NOT NULL UNIQUE,
                    request_id  TEXT NOT NULL,
                    payload     JSONB NOT NULL,
                    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {self.memo_publications_table} (
                    append_id   BIGSERIAL PRIMARY KEY,
                    memo_id     TEXT NOT NULL,
                    request_id  TEXT NOT NULL,
                    payload     JSONB NOT NULL,
                    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {self.outbox_table} (
                    append_id       BIGSERIAL PRIMARY KEY,
                    outbox_id       TEXT NOT NULL UNIQUE,
                    owner_service   TEXT NOT NULL,
                    payload         JSONB NOT NULL,
                    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )

    def _insert_json_payload(self, table: str, columns: tuple[str, ...], values: tuple[Any, ...]) -> None:
        placeholders = []
        params = []
        for value in values:
            if isinstance(value, dict):
                placeholders.append("%s::jsonb")
                params.append(json.dumps(value, ensure_ascii=True, sort_keys=True))
            else:
                placeholders.append("%s")
                params.append(value)
        column_sql = ", ".join(_quote_pg(column) for column in columns)
        placeholder_sql = ", ".join(placeholders)
        with self._connect() as conn:
            conn.execute(
                f"INSERT INTO {table} ({column_sql}) VALUES ({placeholder_sql})",
                tuple(params),
            )

    def _select_payloads(self, table: str, order_column: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            cursor = conn.execute(
                f"SELECT payload FROM {table} ORDER BY {_quote_pg(order_column)} ASC"
            )
            rows = cursor.fetchall()
        payloads: List[Dict[str, Any]] = []
        for row in rows:
            payload = row[0] if isinstance(row, tuple) else row.get("payload")
            if isinstance(payload, str):
                payload = json.loads(payload)
            if isinstance(payload, dict):
                payloads.append(payload)
        return payloads

    def reload(self) -> None:
        self._requests.clear()
        self._memos.clear()
        self._participants.clear()
        self._transcripts.clear()
        self._evidence.clear()
        self._handoffs.clear()
        self._meetings.clear()
        self._meeting_schedules.clear()
        self._meeting_action_reviews.clear()
        self._failed_chair_reviews_by_key.clear()
        self._failed_chair_review_keys_by_meeting.clear()
        self._effective_chair_reviews_by_key.clear()
        self._effective_chair_review_keys_by_meeting.clear()
        self._meeting_refusals.clear()
        self._last_lifecycle_event_by_key.clear()
        self._next_sequence_no = 1
        with self._connect() as conn:
            cursor = conn.execute(
                f"SELECT event_json FROM {self.lifecycle_table} ORDER BY sequence_no ASC, append_id ASC"
            )
            rows = cursor.fetchall()
        for row in rows:
            event = row[0] if isinstance(row, tuple) else row.get("event_json")
            if isinstance(event, str):
                event = json.loads(event)
            if isinstance(event, dict):
                self._next_sequence_no = max(
                    self._next_sequence_no,
                    int(event.get("sequence_no", 0)) + 1,
                )
                self._apply_lifecycle_event(event)

    def _append_lifecycle_event(
        self,
        *,
        record_type: str,
        record_id: str,
        trace_id: str,
        payload: Dict[str, Any],
    ) -> None:
        event = {
            "schema_version": CONSULT_LIFECYCLE_EVENT_SCHEMA_VERSION,
            "event_id": f"cle-{uuid.uuid4().hex[:12]}",
            "sequence_no": self._next_sequence_no,
            "operation": "upsert",
            "record_type": record_type,
            "record_id": record_id,
            "trace_id": trace_id,
            "producer_service": CONSULTATION_SERVICE_ACTOR_ID,
            "payload": payload,
        }
        self._insert_json_payload(
            self.lifecycle_table,
            (
                "event_id",
                "sequence_no",
                "record_type",
                "record_id",
                "trace_id",
                "payload",
                "event_json",
            ),
            (
                event["event_id"],
                event["sequence_no"],
                event["record_type"],
                event["record_id"],
                event["trace_id"],
                event["payload"],
                event,
            ),
        )
        self._next_sequence_no += 1
        self._apply_lifecycle_event(event)
        self._append_outbox_event(event)

    def put_memo(self, memo: ConsultMemo) -> None:
        existing = self._memos.get(memo.memo_id)
        if existing and existing.status == MemoStatus.PUBLISHED:
            if _model_to_data(existing) != _model_to_data(memo):
                raise ValueError("Published consultation memos are immutable")
            return

        saved_memo = _model_copy(memo)
        self._append_lifecycle_event(
            record_type="memo",
            record_id=saved_memo.memo_id,
            trace_id=saved_memo.trace_id,
            payload=_model_to_data(saved_memo),
        )
        self._memos[memo.memo_id] = saved_memo

        if saved_memo.status == MemoStatus.PUBLISHED:
            self._insert_json_payload(
                self.memo_publications_table,
                (
                    "memo_id",
                    "request_id",
                    "payload",
                ),
                (
                    saved_memo.memo_id,
                    saved_memo.request_id,
                    {
                        "memo_id": saved_memo.memo_id,
                        "request_id": saved_memo.request_id,
                        "published_at": saved_memo.published_at,
                        "payload": _model_to_data(saved_memo),
                    },
                ),
            )

    def append_audit(self, event: ConsultAuditEvent) -> None:
        self._insert_json_payload(
            self.audit_table,
            (
                "audit_id",
                "request_id",
                "payload",
            ),
            (
                event.audit_id,
                event.request_id,
                _model_to_data(event),
            ),
        )

    def list_audit_for_request(self, request_id: str) -> List[ConsultAuditEvent]:
        events: List[ConsultAuditEvent] = []
        for payload in self._select_payloads(self.audit_table, "append_id"):
            event = _model_from_data(ConsultAuditEvent, payload)
            if event.request_id == request_id:
                events.append(event)
        return events


def build_consultation_store(data_dir: str) -> ConsultationStore:
    """Factory: returns JSONL ConsultationStore unless CONSULTATION_STORE_BACKEND=postgres."""
    backend = os.getenv("CONSULTATION_STORE_BACKEND", "jsonl").strip().lower()
    if backend in ("", "jsonl"):
        return ConsultationStore(data_dir)
    if backend != "postgres":
        raise ValueError("CONSULTATION_STORE_BACKEND must be jsonl or postgres")
    dsn = os.getenv("CONSULTATION_STORE_DSN") or os.getenv("DATABASE_URL")
    if not dsn:
        raise ValueError(
            "CONSULTATION_STORE_DSN or DATABASE_URL is required for Postgres consultation store"
        )
    bootstrap = (
        os.getenv("CONSULTATION_STORE_BOOTSTRAP", "1").strip().lower()
        not in ("0", "false", "no")
    )
    return PostgresConsultationStore(
        dsn=dsn,
        lifecycle_table=os.getenv(
            "CONSULTATION_LIFECYCLE_TABLE",
            "consult_svc.lifecycle_events",
        ),
        audit_table=os.getenv("CONSULTATION_AUDIT_TABLE", "consult_svc.audit_events"),
        memo_publications_table=os.getenv(
            "CONSULTATION_MEMO_PUBLICATIONS_TABLE",
            "consult_svc.memo_publications",
        ),
        outbox_table=os.getenv("CONSULTATION_OUTBOX_TABLE", "consult_svc.outbox_records"),
        bootstrap=bootstrap,
    )
