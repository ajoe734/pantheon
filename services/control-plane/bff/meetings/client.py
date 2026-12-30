"""Consultation-owner client and console projections for deliberative persona meetings.

The BFF keeps no durable meeting store: fresh reads and the operator convene action
forward to the consultation service (`services/consultation`).
"""
from __future__ import annotations

import re
import errno
import http.client
import json
import math
import os
import socket
import time
import threading
import hashlib
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from datetime import datetime, timezone
from urllib.parse import quote

from services.consultation.client import ConsultationClientError, ConsultationServiceClient
from services.control_plane.bff.core.display_names import current_resolver
from services.control_plane.bff.core.owner_reads import (
    ReadSnapshots,
    authorization,
    remaining_management_read_budget,
    management_read_deadline,
    selected_tenant,
    submit_owner_read,
)

MEETING_OPERATOR_REVIEW_NOTE_MAX_CHARS = 2000
MEETING_OWNER_WRITE_TIMEOUT_SECONDS = 30.0
FAILED_CHAIR_REVIEW_REASON = "invalid_review_criterion_or_evidence"
MAX_FAILED_CHAIR_REVIEW_LOOKUP_KEYS = 200
_SAFE_REVIEW_CODE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
WAIT_STATE_TICKET_ID_MAX_CHARS = 256
WAIT_STATE_ASSIGNEE_MAX_CHARS = 256
WAIT_STATE_QUESTION_MAX_CHARS = 500
WAIT_STATE_DEADLINE_MAX_CHARS = 64
_WAIT_NON_ACTIVE_EXECUTION_STATUSES = frozenset(
    {"dead_letter", "failed", "cancelled", "canceled"}
)

# Failure-only reuse, independent of the cockpit's short healthy-read reuse.
_INBOX_MEETING_SNAPSHOTS = ReadSnapshots(
    entries=64, bytes_limit=8 * 1024 * 1024, ttl=600.0, ttl_limit=600.0,
)


def _inbox_snapshot_key(owner: str, tenant_id: str, identity: Any) -> tuple:
    # Research's authorized page and its can_respond projection both depend
    # on the caller. Retain only a digest, never the bearer credential itself.
    scope = None if owner == "consultation" else (
        hashlib.sha256((authorization.get() or "").encode()).digest(),
        getattr(identity, "operator_id", None),
        tuple(sorted(getattr(identity, "roles", None) or [])),
    )
    return tenant_id, owner, scope


def _inbox_tenant(tenant_id: Optional[str]) -> str:
    from services.control_plane.bff.core.owner_reads import verified_caller_tenant
    from services.control_plane.bff.research.client import resolve_orchestrator_base_url
    if resolve_orchestrator_base_url():
        return verified_caller_tenant(tenant_id=tenant_id)
    return (tenant_id or selected_tenant.get() or os.getenv("PANTHEON_BFF_TENANT_ID")
            or os.getenv("PANTHEON_BFF_DEFAULT_TENANT_ID")
            or os.getenv("PANTHEON_TENANT_ID") or "tenant-dev")


def _inbox_owner_last_good(owner, tenant_id, identity, items, surface):
    key = _inbox_snapshot_key(owner, tenant_id, identity)
    if surface["status"] == "ok":
        snapshot_started = _INBOX_MEETING_SNAPSHOTS.clock()
        last_known_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        _INBOX_MEETING_SNAPSHOTS.remember(key, {
            "items": deepcopy(items), "last_known_at": last_known_at,
        }, started_at=snapshot_started)
        surface["snapshot_at"] = last_known_at
    elif surface["status"] == "denied":
        _INBOX_MEETING_SNAPSHOTS.discard(key)
    elif (surface.get("reason") != "owner_page_has_more"
          and not str(surface.get("reason", "")).endswith("unconfigured")):
        cached = _INBOX_MEETING_SNAPSHOTS.lookup(key)
        if cached is not None:
            items = deepcopy(cached["items"])
            surface = dict(surface, status="degraded", staleness={
                "served_from": "cache", "last_known_at": cached["last_known_at"],
            })
    return items, surface


def retire_human_inbox_ticket(receipt: Mapping[str, Any]) -> None:
    """After a successful meeting-action PATCH, stop failure fallbacks from
    offering older revisions of that one ticket to any caller in its tenant."""
    tenant, ticket_id, revision = (receipt.get(k) for k in ("tenant_id", "ticket_id", "revision"))
    if not (tenant and ticket_id and isinstance(revision, int)):
        return

    def strip(key, value):
        if key[:2] != (tenant, "research"):
            return value
        items = [row for row in value["items"]
                 if row["ticket_id"] != ticket_id or (row.get("revision") or 0) >= revision]
        return value if len(items) == len(value["items"]) else dict(value, items=items)

    _INBOX_MEETING_SNAPSHOTS.retire((tenant, ticket_id), revision, strip)


def _inbox_meetings_surface(snapshot_at, surfaces, **extra):
    states = [s["status"] for s in surfaces.values()]
    surface = {"status": "ok" if all(s == "ok" for s in states) else "degraded" if any(
        s in {"ok", "degraded"} for s in states) else "unavailable",
        "source": "bff_composed", "snapshot_at": snapshot_at, "surfaces": surfaces, **extra}
    cached_times = [s["staleness"]["last_known_at"] for s in surfaces.values()
                    if s.get("staleness", {}).get("served_from") == "cache"]
    if cached_times:
        surface.update(status="degraded", staleness={
            "served_from": "cache", "last_known_at": min(cached_times),
        })
    return surface


def _inbox_meeting_owners(research_only: bool) -> Tuple[str, ...]:
    return ("research",) if research_only else ("consultation", "research")


def cached_human_inbox_meeting_items(snapshot_at, *, identity=None, tenant_id=None,
                                    reason="read_timeout", research_only=False):
    """No owner I/O or waiting: fallback for the outer contributor deadline."""
    tenant = _inbox_tenant(tenant_id)
    items, surfaces = [], {}
    for owner in _inbox_meeting_owners(research_only):
        rows, surfaces[owner] = _inbox_owner_last_good(
            owner, tenant, identity, [], {"status": "unavailable", "reason": reason},
        )
        items.extend(rows)
    return items, _inbox_meetings_surface(snapshot_at, surfaces, reason=reason)


def _meeting_owner_write_timeout_seconds() -> float:
    try:
        value = float(os.getenv(
            "PANTHEON_BFF_MEETING_OWNER_WRITE_TIMEOUT_SECONDS",
            str(MEETING_OWNER_WRITE_TIMEOUT_SECONDS),
        ))
    except ValueError:
        return MEETING_OWNER_WRITE_TIMEOUT_SECONDS
    return value if math.isfinite(value) and value > 0 else MEETING_OWNER_WRITE_TIMEOUT_SECONDS

# Four concurrent inbox reads, each with three independent consultation GETs.
# Slots bound outstanding work as well as threads; there is no growing queue.
_INBOX_CONSULTATION_SLOTS = threading.BoundedSemaphore(12)
_INBOX_CONSULTATION_EXECUTOR = ThreadPoolExecutor(
    max_workers=12, thread_name_prefix="inbox-consultation",
)
# One Research GET per admitted inbox read, separate from consultation workers
# so a stalled consultation pool cannot queue the other owner's read.
_INBOX_RESEARCH_SLOTS = threading.BoundedSemaphore(4)
_INBOX_RESEARCH_EXECUTOR = ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="inbox-research",
)

_PRIVATE_SCOPES = frozenset({
    "persona_private",
    "private",
    "private_user",
    "user_private",
})
_PRIVATE_FIELD_KEYS = frozenset({
    "private_memory",
    "private_memories",
    "private_memory_text",
    "private_text",
    "private_content",
    "private_interpretation",
})
_TRADER_IDENTITY_KEYS = frozenset({
    "agora_user_id",
    "agoraUserId",
    "trader_id",
    "traderId",
    "user_id",
    "userId",
    "account_id",
    "accountId",
    "broker_ids",
    "brokerIds",
    "broker_account",
    "brokerAccount",
})
_WRITEBACK_ALLOWED_KEYS = frozenset({
    "persona_id",
    "entry_id",
    "status",
    "written_at",
})
_DOWNSTREAM_TARGET_HREFS = {
    "research_demand": "/management/experiments",
    "research_ticket": "/management/experiments",
    "evolution_proposal": "/management/evolution",
    "harness_patch": "/management/personas",
    "lesson_candidate": "/management/governance/memory",
    "lesson_rule": "/management/personas",
    "pool_decision": "/management/capital",
    "governance_approval": "/management/approvals",
    "agora_candidate_decision": "/agora/committee",
}
_TERMINAL_PROPOSAL_STATUSES = frozenset({
    "approved",
    "rejected",
    "completed",
    "applied",
    "endorsed",
    "canceled",
    "cancelled",
    "closed",
    "done",
    "dispatched_terminal",
})
_OPERATOR_WAITING_PROPOSAL_STATUSES = frozenset({
    "pending",
    "pending_operator",
    "waiting_for_operator",
    "awaiting_operator",
    "proposed",
    "in_review",
    "under_review",
    "pending_approval",
    "pending_review",
    "pending_human_gate",
    "requires_operator",
    "operator_review",
    "submitted",
})


class MeetingsOwnerUnavailableError(RuntimeError):
    """Raised when the consultation owner is unconfigured, unreachable, or returns invalid data."""

    def __init__(
        self,
        reason: str,
        *,
        status_code: int = 503,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code
        self.payload = payload or {}


class MeetingsOwnerWriteOutcomeUnknownError(MeetingsOwnerUnavailableError):
    """The owner may have committed the write; a new key could duplicate it."""

    def __init__(self, idempotency_key: Optional[str]) -> None:
        super().__init__("owner_write_outcome_unknown", status_code=504, payload={
            "reason": "owner_write_outcome_unknown",
            "idempotency_key": idempotency_key,
            "message": (
                "The consultation owner may have accepted this write. Retry with the same "
                "Idempotency-Key and body to return the original meeting or review."
                if idempotency_key else
                "The consultation owner may have accepted this review. Read the meeting "
                "before retrying: no Idempotency-Key was supplied."
            ),
        })


class MeetingsOwnerNotFoundError(RuntimeError):
    """Raised when a requested meeting_id does not exist on the consultation owner."""

    def __init__(self, meeting_id: str, *, reason: str = "meeting_not_found") -> None:
        super().__init__(reason)
        self.meeting_id = meeting_id
        self.reason = reason
        self.status_code = 404


class MeetingsOwnerValidationError(RuntimeError):
    """Raised when the consultation owner rejects a convene or query payload as invalid."""

    def __init__(
        self,
        reason: str,
        *,
        status_code: int = 422,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code
        self.payload = payload or {}


def _is_private_memory_item(item: Mapping[str, Any]) -> bool:
    for key in ("relevance_scope", "memory_layer", "scope", "visibility_scope", "memory_scope"):
        val = str(item.get(key) or "").strip().lower()
        if val in _PRIVATE_SCOPES:
            return True
    if item.get("is_private") is True or item.get("private") is True:
        return True
    for key in ("kind", "memory_type", "type", "owner"):
        val = str(item.get(key) or "").strip().lower()
        if val in {"private_memory", "persona_private", "persona_private_memory", "memory:persona_private"}:
            return True
    return False


def _strip_private_fields(obj: Any) -> Any:
    if isinstance(obj, Mapping):
        if _is_private_memory_item(obj):
            return None
        cleaned: Dict[str, Any] = {}
        for k, v in obj.items():
            if str(k) in _PRIVATE_FIELD_KEYS:
                continue
            stripped = _strip_private_fields(v)
            if stripped is not None or v is None:
                cleaned[str(k)] = stripped
        return cleaned
    if isinstance(obj, list):
        out = []
        for elem in obj:
            if isinstance(elem, Mapping) and _is_private_memory_item(elem):
                continue
            stripped = _strip_private_fields(elem)
            if stripped is not None or elem is None:
                out.append(stripped)
        return out
    return obj


def _is_agora_or_trader_record(item: Mapping[str, Any]) -> bool:
    if str(item.get("source_owner") or "").strip().lower() == "agora":
        return True
    if str(item.get("origin") or "").strip().lower() in {"agora", "agora_advisor", "private_servant"}:
        return True
    if str(item.get("provenance") or "").strip().lower() == "agora":
        return True
    if str(item.get("kind") or "").strip().lower().startswith("agora"):
        return True
    if str(item.get("subject_kind") or "").strip().lower() == "trader":
        return True
    if any(k in item for k in ("agora_user_id", "agoraUserId", "trader_id", "traderId", "account_id", "broker_ids", "raw_text")):
        return True
    return False


def _extract_trader_id(item: Mapping[str, Any], default_trader_id: Optional[str] = None) -> Optional[str]:
    for key in ("agora_user_id", "agoraUserId", "trader_id", "traderId", "user_id", "userId"):
        val = str(item.get(key) or "").strip()
        if val:
            return val
    if str(item.get("subject_kind") or "").strip().lower() in {"trader", "agora_user"}:
        val = str(item.get("subject_id") or "").strip()
        if val:
            return val
    subject_ref = item.get("subject_ref")
    if isinstance(subject_ref, Mapping):
        if str(subject_ref.get("kind") or "").strip().lower() in {"trader", "agora_user"}:
            val = str(
                subject_ref.get("id")
                or subject_ref.get("agora_user_id")
                or subject_ref.get("trader_id")
                or ""
            ).strip()
            if val:
                return val
    convened_by = item.get("convened_by")
    if isinstance(convened_by, Mapping):
        if str(convened_by.get("kind") or "").strip().lower() in {"trader", "agora_user"}:
            val = str(
                convened_by.get("id")
                or convened_by.get("agora_user_id")
                or convened_by.get("trader_id")
                or ""
            ).strip()
            if val:
                return val
    return default_trader_id


def _can_view_trader(
    trader_id: Optional[str],
    *,
    is_operator: bool,
    caller_user_id: Optional[str],
) -> bool:
    if is_operator:
        return True
    if trader_id and caller_user_id and str(trader_id).strip() == str(caller_user_id).strip():
        return True
    return False


_ANONYMOUS_ACTOR_KEYS = frozenset({
    "persona_id", "revealed_persona_id", "persona_display_name", "persona_name_missing",
    "owner", "owner_id", "owner_label", "owner_display_name", "assignee", "assignee_id",
    "assignee_label", "assignee_display_name", "required_actor", "required_actor_id",
    "required_actor_label", "required_actor_display_name", "next_actor", "next_actor_id",
    "next_actor_label", "next_actor_display_name", "actor_id", "actor_label",
    "actor_display_name", "persona_name", "owner_name", "assignee_name",
    "required_actor_name", "next_actor_name", "actor_name", "label_reveal",
    "name", "display_name",
})
_ANONYMOUS_PERSONA_KEYS = frozenset({
    "persona_id", "revealed_persona_id", "persona_display_name", "persona_name_missing", "label_reveal",
})


def _anonymous_actor_data(
    value: Any, *, human_work: bool = False, withhold_trader: bool = False,
    protected_actor_ids: Sequence[str] = (), reference: bool = False,
    _actor_pattern: Optional[re.Pattern[str]] = None,
) -> Any:
    """Project anonymous work, including identities embedded in prose and refs.

    Relative review conditions remain readable. Actor-qualified references are
    withheld rather than rewritten into nonexistent evidence IDs or URLs.
    Human work retains its ordinary actor contract; public rosters are shaped
    separately and never passed through this discussion/action projection.
    """
    if _actor_pattern is None:
        identities = set(protected_actor_ids)

        def collect(node: Any, human: bool = False) -> None:
            if isinstance(node, Mapping):
                kind = str(node.get("owner_kind") or node.get("assignee_kind") or node.get("kind") or "").lower()
                if human or kind == "human":
                    return
                for key in ("persona_id", "revealed_persona_id", "owner", "owner_id", "assignee",
                            "assignee_id", "required_actor", "required_actor_id", "next_actor", "next_actor_id", "actor_id"):
                    identity = node.get(key)
                    if isinstance(identity, str) and identity.strip():
                        identities.add(identity.strip())
                if str(node.get("kind") or node.get("actor_type") or "").lower() == "persona":
                    if isinstance(node.get("id"), str) and node["id"].strip():
                        identities.add(node["id"].strip())
                for child in node.values():
                    collect(child)
            elif isinstance(node, list):
                for child in node:
                    collect(child)

        collect(value, human_work)
        # Match complete identifiers, not other artifacts sharing their prefix.
        _actor_pattern = re.compile(
            r"(?<![\w-])(?:" + "|".join(re.escape(i) for i in sorted(identities, key=lambda i: (-len(i), i))) + r")(?![\w-])"
            if identities else r"(?!)"
        )

    def project(child: Any, *, human: bool = human_work, ref: bool = False) -> Any:
        return _anonymous_actor_data(child, human_work=human, withhold_trader=withhold_trader,
                                     reference=ref, _actor_pattern=_actor_pattern)

    if isinstance(value, Mapping):
        actor_kind = str(value.get("owner_kind") or value.get("assignee_kind") or value.get("kind") or "").lower()
        human = human_work or actor_kind == "human"
        if reference and not human:
            ref_ids = _extract_item_ref_ids(value)
            if any(_actor_pattern.search(urllib.parse.unquote(ref)) for ref in ref_ids):
                return None
            if not ref_ids and any(
                isinstance(value.get(key), str) and _actor_pattern.search(urllib.parse.unquote(value[key]))
                for key in ("href", "url", "uri")
            ):
                return None
        keys = _ANONYMOUS_PERSONA_KEYS if human else _ANONYMOUS_ACTOR_KEYS
        if withhold_trader:
            keys = keys | _TRADER_IDENTITY_KEYS
        if value.get("persona_id") or str(value.get("kind") or value.get("actor_type") or "").lower() == "persona":
            keys = keys | {"id", "name", "display_name"}
        out = {}
        for k, v in value.items():
            if k in keys:
                continue
            is_ref = k in {"citations", "href", "url", "uri", "ref", "refs"} or k.endswith(("_ref", "_refs", "_href", "_url"))
            cleaned = project(v, human=human, ref=is_ref or (reference and k in {"id", "item_id", "source_id", "ref_id", "entry_id", "record_id"}))
            if cleaned is not None or v is None:
                out[k] = cleaned
        return out
    if isinstance(value, list):
        return [cleaned for v in value if (cleaned := project(v, ref=reference)) is not None]
    if isinstance(value, str) and not human_work:
        if reference and _actor_pattern.search(urllib.parse.unquote(value)):
            return None
        return _actor_pattern.sub("#?", value)
    return value


def _redacted_trader_data(value: Any) -> Any:
    """A redacted trader reference must not retain a stale identity name."""
    if isinstance(value, Mapping):
        return {k: _redacted_trader_data(v) for k, v in value.items()
                if k not in _TRADER_IDENTITY_KEYS | {
                    "id", "subject_id", "name", "display_name", "trader_name",
                    "trader_display_name", "user_name", "user_display_name", "raw_text",
                }}
    if isinstance(value, list):
        return [_redacted_trader_data(v) for v in value]
    return value


def _shape_participant(
    participant: Mapping[str, Any],
    *,
    is_operator: bool,
    caller_user_id: Optional[str],
    default_trader_id: Optional[str] = None,
) -> Dict[str, Any]:
    shaped = _strip_private_fields(dict(participant)) or {}
    origin = str(shaped.get("origin") or "institutional").strip()
    shaped["origin"] = origin
    shaped["servant"] = origin == "private_servant"
    trader_id = _extract_trader_id(shaped, default_trader_id=default_trader_id)
    if not _can_view_trader(trader_id, is_operator=is_operator, caller_user_id=caller_user_id):
        for k in list(shaped.keys()):
            if k in _TRADER_IDENTITY_KEYS:
                shaped.pop(k, None)
        if origin == "private_servant":
            # Preserve the existing roster id/role, but withhold private names,
            # including stale names supplied by the owner under metadata.
            roster_id = shaped.get("persona_id")
            shaped = _anonymous_actor_data(shaped, withhold_trader=True)
            if roster_id is not None:
                shaped["persona_id"] = roster_id
    return shaped


def _shape_convened_by(
    convened_by: Any,
    *,
    is_operator: bool,
    caller_user_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    if not isinstance(convened_by, Mapping):
        return None
    out = dict(convened_by)
    kind = str(out.get("kind") or "").strip().lower()
    if kind in {"agora_user", "trader"}:
        trader_id = str(out.get("id") or out.get("agora_user_id") or out.get("trader_id") or "").strip() or None
        if not _can_view_trader(trader_id, is_operator=is_operator, caller_user_id=caller_user_id):
            out = _redacted_trader_data(out)
            out["redacted"] = True
    return out


def _shape_subject_ref(
    subject_ref: Any,
    *,
    is_operator: bool,
    caller_user_id: Optional[str],
) -> Any:
    if not isinstance(subject_ref, Mapping):
        return subject_ref
    out = dict(subject_ref)
    kind = str(out.get("kind") or out.get("subject_kind") or "").strip().lower()
    trader_id = _extract_trader_id(out)
    if kind in {"agora_user", "trader"} or trader_id:
        eff_trader = trader_id or str(out.get("id") or "").strip() or None
        if not _can_view_trader(eff_trader, is_operator=is_operator, caller_user_id=caller_user_id):
            out = _redacted_trader_data(out)
            out["redacted"] = True
    return out


def _downstream_href(downstream: Mapping[str, Any], sponsor_persona_id: Optional[str] = None) -> Optional[str]:
    target = str(downstream.get("target") or "").strip()
    target_id = str(downstream.get("id") or "").strip()
    if target == "harness_patch" and sponsor_persona_id:
        return f"/management/personas/{quote(str(sponsor_persona_id), safe='')}"
    if target == "lesson_rule" and sponsor_persona_id:
        return f"/management/personas/{quote(str(sponsor_persona_id), safe='')}"
    if target == "evolution_proposal" and target_id:
        return f"/management/evolution/{quote(target_id, safe='')}"
    if target == "governance_approval" and target_id:
        return f"/management/approvals?id={quote(target_id, safe='')}"
    return _DOWNSTREAM_TARGET_HREFS.get(target)


def _shape_proposal_item(raw: Mapping[str, Any], default_meeting_id: Optional[str] = None) -> Dict[str, Any]:
    proposal_id = str(raw.get("proposal_id") or raw.get("id") or "").strip()
    meeting_id = str(raw.get("meeting_id") or default_meeting_id or "").strip() or None
    sponsor = raw.get("sponsor_persona_id")
    downstream_raw = raw.get("downstream") if isinstance(raw.get("downstream"), Mapping) else {}
    target = downstream_raw.get("target") or raw.get("downstream_target")
    ds_id = downstream_raw.get("id") or raw.get("downstream_id")
    ds_status = downstream_raw.get("status") or raw.get("status") or "pending"
    downstream: Dict[str, Any] = {
        "target": target,
        "id": ds_id,
        "status": ds_status,
    }
    href = downstream_raw.get("href") or _downstream_href(downstream, sponsor)
    if href:
        downstream["href"] = href
    shaped = _strip_private_fields(dict(raw)) or {}
    shaped.update({
        "id": proposal_id,
        "proposal_id": proposal_id,
        "meeting_id": meeting_id,
        "meeting_href": f"/management/meetings/{quote(meeting_id, safe='')}" if meeting_id else None,
        "kind": raw.get("kind"),
        "sponsor_persona_id": sponsor,
        "downstream": downstream,
    })
    return shaped


_POOL_EVOLUTION_TOPIC_RE = re.compile(
    r"^Pool evolution review for (?P<persona>persona-\S+?) \((?P<period>\d{4}-W\d{2})\)"
)
_OPTIMISATION_TOPIC_RE = re.compile(
    r"^Optimisation review for (?P<persona>persona-\S+?): lessons:(?P<lessons>\d+)\b"
)


def parse_topic_summary(topic: Any) -> Optional[Dict[str, Any]]:
    """Parse a known topic prefix, keeping any operator note out of the summary."""
    text = str(topic or "").strip()
    m = _POOL_EVOLUTION_TOPIC_RE.match(text)
    if m:
        return {
            "kind": "pool_evolution_review",
            "subject_persona_id": m.group("persona"),
            "period": m.group("period"),
            "lesson_count": None,
            "has_note": bool(text[m.end():].strip()),
        }
    m = _OPTIMISATION_TOPIC_RE.match(text)
    if m:
        return {
            "kind": "optimisation_review",
            "subject_persona_id": m.group("persona"),
            "period": None,
            "lesson_count": int(m.group("lessons")),
            "has_note": bool(text[m.end():].strip()),
        }
    return None


def _non_negative_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _shape_meeting_conclusion(
    raw: Mapping[str, Any],
    *,
    allow_counts: bool = False,
) -> Optional[Dict[str, Any]]:
    """Fixed-size summary of stored synthesis; never copy text or identities."""
    synthesis = raw.get("synthesis")
    convened_by = raw.get("convened_by")
    kind = convened_by.get("kind") if isinstance(convened_by, Mapping) else None
    if not isinstance(kind, str) or kind not in {"persona", "operator", "agora_user", "trader"}:
        kind = None

    if isinstance(synthesis, Mapping):
        def count(key: str) -> int:
            items = synthesis.get(key)
            return len(items) if isinstance(items, list) else 0

        memo_id = synthesis.get("dissent_memo_id")
        return {
            "proposal_count": count("proposals"),
            "adopted_action_count": count("actions"),
            "rejected_action_count": count("rejected_actions"),
            "has_dissent_memo": isinstance(memo_id, str) and bool(memo_id.strip()),
            "convened_by_kind": kind,
        }

    if allow_counts and synthesis is None:
        counts = raw.get("conclusion_counts")
        if isinstance(counts, Mapping):
            return {
                "proposal_count": _non_negative_int(counts.get("proposal_count")),
                "adopted_action_count": _non_negative_int(counts.get("adopted_action_count")),
                "rejected_action_count": _non_negative_int(counts.get("rejected_action_count")),
                "has_dissent_memo": counts.get("has_dissent_memo") is True,
                "convened_by_kind": kind,
            }
    return None


def _execution_fields(raw: Mapping[str, Any]) -> Dict[str, Any]:
    es = raw.get("execution_state")
    es_out = dict(es) if isinstance(es, Mapping) else None
    effective = raw.get("effective_status") or raw.get("status")
    return {"execution_state": es_out, "effective_status": effective}


def _parse_wait_deadline_iso(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    clean = value.strip()
    if (
        not clean
        or len(clean) > WAIT_STATE_DEADLINE_MAX_CHARS
        or any(ord(ch) < 0x20 for ch in clean)
        or ("T" not in clean and " " not in clean)
    ):
        return None
    try:
        parsed = datetime.fromisoformat(clean.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return clean


def _project_safe_wait_state(
    raw: Mapping[str, Any],
    *,
    is_operator: bool,
    caller_user_id: Optional[str],
    tenant_id: Optional[str] = None,
    require_full_checkpoint: bool = False,
) -> Optional[Dict[str, str]]:
    del caller_user_id
    if not is_operator:
        return None
    if (
        tenant_id
        and raw.get("tenant_id")
        and str(raw["tenant_id"]).strip() != str(tenant_id).strip()
    ):
        return None
    meeting_id = str(raw.get("meeting_id") or raw.get("id") or "").strip()
    if not meeting_id:
        return None
    if str(raw.get("status") or "").strip().lower() != "waiting_for_evidence":
        return None
    exec_fields = _execution_fields(raw)
    if str(exec_fields["effective_status"] or "").strip().lower() != "waiting_for_evidence":
        return None
    es = exec_fields["execution_state"]
    if isinstance(es, Mapping):
        if str(es.get("status") or "").strip().lower() in _WAIT_NON_ACTIVE_EXECUTION_STATUSES:
            return None
    round_no = raw.get("round")
    if type(round_no) is not int or round_no != 2:
        return None
    if any(
        raw.get(k)
        for k in (
            "closed_at",
            "canceled_at",
            "cancelled_at",
            "outcome",
            "action_decision_frozen",
            "evidence_cutoff",
        )
    ):
        return None
    raw_synth = raw.get("synthesis")
    if raw_synth is not None and not isinstance(raw_synth, Mapping):
        return None
    if isinstance(raw_synth, Mapping) and raw_synth.get("outcome"):
        return None
    raw_minutes = raw.get("minutes")
    if raw_minutes is not None and not isinstance(raw_minutes, Mapping):
        return None
    if isinstance(raw_minutes, Mapping) and raw_minutes.get("memo_id"):
        return None
    if require_full_checkpoint or "rounds" in raw:
        rounds = raw.get("rounds")
        if not (
            isinstance(rounds, list)
            and len(rounds) == 2
            and all(
                isinstance(r, Mapping)
                and type(r.get("round")) is int
                and r.get("round") == n
                and isinstance(r.get("positions"), list)
                and len(r["positions"]) > 0
                for n, r in enumerate(rounds, 1)
            )
        ):
            return None
    wait = raw.get("wait_state")
    if not isinstance(wait, Mapping) or _is_private_memory_item(wait):
        return None
    eff_tenant = str(tenant_id or raw.get("tenant_id") or "").strip()
    if wait.get("tenant_id") is not None:
        wait_tenant = str(wait.get("tenant_id") or "").strip()
        if not wait_tenant or not eff_tenant or wait_tenant != eff_tenant:
            return None
    if wait.get("resumed_at"):
        return None
    if require_full_checkpoint:
        if (
            wait.get("meeting_id") != meeting_id
            or wait.get("status") != "waiting"
            or wait.get("resumed_once") is not False
            or wait.get("completed_rounds") != [1, 2]
        ):
            return None
    else:
        if "meeting_id" in wait and wait.get("meeting_id") != meeting_id:
            return None
        if "status" in wait and wait.get("status") != "waiting":
            return None
        if "resumed_once" in wait and wait.get("resumed_once") is not False:
            return None
        if "completed_rounds" in wait and wait.get("completed_rounds") != [1, 2]:
            return None
    raw_tid = wait.get("ticket_id")
    if not isinstance(raw_tid, str):
        return None
    tid = raw_tid.strip()
    if (
        not tid
        or len(tid) > WAIT_STATE_TICKET_ID_MAX_CHARS
        or any(ch.isspace() or ord(ch) < 0x20 for ch in tid)
    ):
        return None
    raw_assignee = wait.get("assignee")
    if not isinstance(raw_assignee, str):
        return None
    assignee = raw_assignee.strip()
    if (
        not assignee
        or len(assignee) > WAIT_STATE_ASSIGNEE_MAX_CHARS
        or any(ord(ch) < 0x20 for ch in assignee)
    ):
        return None
    raw_question = wait.get("question")
    if not isinstance(raw_question, str):
        return None
    q_clean = raw_question.strip()
    if not q_clean:
        return None
    question = q_clean[:WAIT_STATE_QUESTION_MAX_CHARS].rstrip()
    if not question:
        return None
    deadline_at = _parse_wait_deadline_iso(wait.get("deadline_at"))
    if deadline_at is None:
        return None
    return {
        "ticket_id": tid,
        "assignee": assignee,
        "question": question,
        "deadline_at": deadline_at,
    }


def _resolve_meeting_review_cause(raw: Mapping[str, Any]) -> Optional[str]:
    """Return the stored specific synthesis review cause when present, or 'unknown' on legacy REVIEW rows."""
    synth = raw.get("synthesis") if isinstance(raw.get("synthesis"), Mapping) else {}
    outcome = str(
        raw.get("outcome")
        or synth.get("outcome")
        or ""
    ).strip().upper()
    status = str(raw.get("status") or "").strip().upper()
    is_review = outcome == "REVIEW" or status == "REVIEW"
    for candidate in (
        synth.get("unreadable_reason"),
        raw.get("synthesis_unreadable_reason"),
        raw.get("unreadable_reason"),
        (raw.get("operator_review") or {}).get("cause")
        if isinstance(raw.get("operator_review"), Mapping)
        else None,
    ):
        val = str(candidate or "").strip()
        if val and val.lower() not in {"none", "null", "unknown"}:
            return val
    if is_review:
        return "unknown"
    return None


def _extract_item_ref_ids(item: Mapping[str, Any]) -> List[str]:
    out: List[str] = []
    for k in ("item_id", "id", "source_id", "ref_id", "entry_id", "record_id"):
        v = str(item.get(k) or "").strip()
        if v and v not in out:
            out.append(v)
    return out


def _collect_meeting_withheld_and_visible_refs(
    raw: Mapping[str, Any],
    *,
    is_operator: bool = True,
    caller_user_id: Optional[str] = None,
) -> Tuple[List[str], set[str]]:
    """Return ``(evidence_refs, withheld_ids)`` after private and trader visibility filtering."""
    meeting_trader_id = _extract_trader_id(raw)

    def _is_withheld(item: Mapping[str, Any]) -> bool:
        if _is_private_memory_item(item):
            return True
        if _is_agora_or_trader_record(item):
            rec_trader = _extract_trader_id(item, default_trader_id=meeting_trader_id)
            if not _can_view_trader(rec_trader, is_operator=is_operator, caller_user_id=caller_user_id):
                return True
        return False

    visible_item_ids: set[str] = set()
    withheld_ids: set[str] = set()
    visible_case_refs: List[str] = []
    visible_citation_refs: List[str] = []
    withheld_citation_refs: set[str] = set()

    for item in raw.get("case_file_items") or []:
        if not isinstance(item, Mapping):
            continue
        ids = _extract_item_ref_ids(item)
        if _is_withheld(item):
            withheld_ids.update(ids)
        else:
            visible_item_ids.update(ids)
            primary = str(item.get("item_id") or item.get("id") or item.get("source_id") or "").strip()
            if primary:
                visible_case_refs.append(primary)

    raw_case_file = raw.get("case_file")
    if isinstance(raw_case_file, Mapping):
        cf_lists: List[Any] = [raw_case_file.get("items")]
        groups = raw_case_file.get("groups")
        if isinstance(groups, Mapping):
            for grp in groups.values():
                if isinstance(grp, Mapping):
                    cf_lists.append(grp.get("items"))
        for cf_items in cf_lists:
            if not isinstance(cf_items, list):
                continue
            for item in cf_items:
                if not isinstance(item, Mapping):
                    continue
                ids = _extract_item_ref_ids(item)
                if _is_withheld(item):
                    withheld_ids.update(ids)
                else:
                    visible_item_ids.update(ids)

    raw_pre_read = raw.get("pre_read")
    pre_read_entries: List[Mapping[str, Any]] = []
    if isinstance(raw_pre_read, list):
        pre_read_entries.extend(x for x in raw_pre_read if isinstance(x, Mapping))
    elif isinstance(raw_pre_read, Mapping):
        if _is_withheld(raw_pre_read):
            withheld_ids.update(_extract_item_ref_ids(raw_pre_read))
        for list_key in ("interpretations", "items"):
            sub = raw_pre_read.get(list_key)
            if isinstance(sub, list):
                pre_read_entries.extend(x for x in sub if isinstance(x, Mapping))
    for entry in pre_read_entries:
        ids = _extract_item_ref_ids(entry)
        if _is_withheld(entry):
            withheld_ids.update(ids)
            for cit in entry.get("citations") or []:
                if isinstance(cit, Mapping):
                    withheld_ids.update(_extract_item_ref_ids(cit))
                else:
                    s = str(cit or "").strip()
                    if s:
                        withheld_citation_refs.add(s)
        else:
            visible_item_ids.update(ids)

    attr_rec = raw.get("attribution_record")
    if isinstance(attr_rec, Mapping) and _is_withheld(attr_rec):
        withheld_ids.update(_extract_item_ref_ids(attr_rec))
        if raw.get("attribution_record_id"):
            withheld_ids.add(str(raw["attribution_record_id"]).strip())

    for rec in raw.get("agora_records") or []:
        if isinstance(rec, Mapping) and _is_withheld(rec):
            withheld_ids.update(_extract_item_ref_ids(rec))

    for rnd in raw.get("rounds") or []:
        if not isinstance(rnd, Mapping):
            continue
        rnd_withheld = _is_withheld(rnd)
        for pos in rnd.get("positions") or []:
            if not isinstance(pos, Mapping):
                continue
            if rnd_withheld or _is_withheld(pos):
                withheld_ids.update(_extract_item_ref_ids(pos))
                for cit in pos.get("citations") or []:
                    if isinstance(cit, Mapping):
                        withheld_ids.update(_extract_item_ref_ids(cit))
                    else:
                        s = str(cit or "").strip()
                        if s:
                            withheld_citation_refs.add(s)
                continue
            for cit in pos.get("citations") or []:
                if isinstance(cit, Mapping):
                    if _is_withheld(cit):
                        withheld_ids.update(_extract_item_ref_ids(cit))
                        continue
                    s = str(cit.get("item_id") or cit.get("id") or cit.get("source_id") or "").strip()
                else:
                    s = str(cit or "").strip()
                if s:
                    visible_citation_refs.append(s)

    for cit_ref in withheld_citation_refs:
        if cit_ref not in visible_item_ids and cit_ref not in visible_citation_refs:
            withheld_ids.add(cit_ref)

    refs: List[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, Mapping):
            if _is_withheld(val):
                withheld_ids.update(_extract_item_ref_ids(val))
                return
            s = str(val.get("item_id") or val.get("id") or val.get("source_id") or val.get("ref_id") or "").strip()
        else:
            s = str(val or "").strip()
        if s and s not in withheld_ids and s not in seen:
            seen.add(s)
            refs.append(s)

    synth = raw.get("synthesis") if isinstance(raw.get("synthesis"), Mapping) else {}
    minutes = raw.get("minutes") if isinstance(raw.get("minutes"), Mapping) else {}
    memo_refs = [
        str(x).strip()
        for x in (
            synth.get("dissent_memo_id"),
            minutes.get("memo_id"),
            minutes.get("dissent_memo_id"),
        )
        if x and str(x).strip()
    ]
    memo_ref_set = set(memo_refs)

    for r in raw.get("evidence_refs") or []:
        if isinstance(r, str) and r.strip() in memo_ref_set:
            continue
        _add(r)
    for r in visible_case_refs:
        _add(r)
    for r in visible_citation_refs:
        _add(r)
    for r in memo_refs:
        _add(r)
    return refs, withheld_ids


def _collect_meeting_evidence_refs(
    raw: Mapping[str, Any],
    *,
    is_operator: bool = True,
    caller_user_id: Optional[str] = None,
) -> List[str]:
    """Collect deduplicated non-private, caller-visible evidence/citation refs from a meeting record."""
    refs, _ = _collect_meeting_withheld_and_visible_refs(
        raw,
        is_operator=is_operator,
        caller_user_id=caller_user_id,
    )
    return refs


def _normalize_operator_review(
    raw_review: Any,
    *,
    default_cause: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    if not isinstance(raw_review, Mapping):
        return None
    status = str(raw_review.get("status") or "").strip().lower()
    if status != "reviewed":
        return None
    note = str(raw_review.get("note") or raw_review.get("rationale") or "").strip()
    reviewed_by = str(raw_review.get("reviewed_by") or "").strip()
    reviewed_at = str(raw_review.get("reviewed_at") or "").strip()
    stored_cause = str(
        raw_review.get("cause")
        or raw_review.get("unreadable_reason")
        or ""
    ).strip()
    if stored_cause and stored_cause.lower() not in {"none", "null", "unknown"}:
        cause = stored_cause
    else:
        cause = str(default_cause or stored_cause or "unknown").strip() or "unknown"
    out: Dict[str, Any] = {
        "status": "reviewed",
        "disposition": str(raw_review.get("disposition") or "closed_no_proposal"),
        "note": note,
        "reviewed_by": reviewed_by,
        "reviewed_at": reviewed_at,
        "cause": cause,
        "unreadable_reason": cause,
    }
    if raw_review.get("idempotency_key"):
        out["idempotency_key"] = str(raw_review["idempotency_key"])
    return out


def shape_meeting_list_item(
    raw: Mapping[str, Any],
    *,
    is_operator: bool,
    caller_user_id: Optional[str],
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    meeting_id = str(raw.get("meeting_id") or raw.get("id") or "").strip()
    meeting_trader_id = _extract_trader_id(raw)
    review_cause = _resolve_meeting_review_cause(raw)
    operator_review = _normalize_operator_review(raw.get("operator_review"), default_cause=review_cause)
    evidence_refs = _collect_meeting_evidence_refs(
        raw,
        is_operator=is_operator,
        caller_user_id=caller_user_id,
    )
    participants_raw = raw.get("participants") if isinstance(raw.get("participants"), list) else []
    participants = [
        _shape_participant(
            p,
            is_operator=is_operator,
            caller_user_id=caller_user_id,
            default_trader_id=meeting_trader_id,
        )
        for p in participants_raw
        if isinstance(p, Mapping)
    ]
    shaped = _strip_private_fields(dict(raw)) or {}
    shaped.pop("conclusion_counts", None)
    shaped.pop("wait_state", None)
    shaped.pop("in_round_actions", None)
    wait_state = _project_safe_wait_state(
        raw,
        is_operator=is_operator,
        caller_user_id=caller_user_id,
        tenant_id=tenant_id,
        require_full_checkpoint=False,
    )
    if not _can_view_trader(meeting_trader_id, is_operator=is_operator, caller_user_id=caller_user_id):
        for k in list(shaped.keys()):
            if k in _TRADER_IDENTITY_KEYS:
                shaped.pop(k, None)
    if "convened_by" in shaped:
        shaped["convened_by"] = _shape_convened_by(
            raw.get("convened_by"),
            is_operator=is_operator,
            caller_user_id=caller_user_id,
        )
    if "subject_ref" in shaped:
        shaped["subject_ref"] = _shape_subject_ref(
            raw.get("subject_ref"),
            is_operator=is_operator,
            caller_user_id=caller_user_id,
        )
    shaped.update({
        "id": meeting_id,
        "meeting_id": meeting_id,
        "meeting_type": raw.get("meeting_type") or raw.get("type"),
        "status": raw.get("status"),
        "outcome": raw.get("outcome"),
        "synthesis_unreadable_reason": review_cause,
        "unreadable_reason": review_cause,
        "operator_review": operator_review,
        "evidence_refs": evidence_refs,
        "chair_persona_id": raw.get("chair_persona_id"),
        "participants": participants,
        "participant_count": len(participants),
        "has_agora_participants": any(
            p.get("origin") in {"agora_advisor", "private_servant"} for p in participants
        ),
        "has_private_servant": any(p.get("origin") == "private_servant" for p in participants),
        "round": raw.get("round"),
        "created_at": raw.get("created_at"),
        "closed_at": raw.get("closed_at"),
        "topic_summary": parse_topic_summary(raw.get("topic")),
        "conclusion": _shape_meeting_conclusion(raw, allow_counts=True),
        **_execution_fields(raw),
        "href": f"/management/meetings/{quote(meeting_id, safe='')}" if meeting_id else None,
    })
    if wait_state is not None:
        shaped["wait_state"] = wait_state
    return shaped


def shape_meeting_list(
    owner_payload: Mapping[str, Any],
    *,
    is_operator: bool,
    caller_user_id: Optional[str],
    snapshot_at: str,
    limit: int = 50,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    owner_summary = owner_payload.get("summary") if isinstance(owner_payload.get("summary"), Mapping) else {}
    try:
        dead_letter_count = int(owner_summary.get("dead_letter_count") or 0)
    except (TypeError, ValueError):
        dead_letter_count = 0
    raw_items = owner_payload.get("items") if isinstance(owner_payload.get("items"), list) else []
    next_cursor = owner_payload.get("next_cursor")
    items = [
        shape_meeting_list_item(
            item,
            is_operator=is_operator,
            caller_user_id=caller_user_id,
            tenant_id=tenant_id,
        )
        for item in raw_items
        if isinstance(item, Mapping)
    ]
    open_count = sum(
        1
        for m in items
        if str(m.get("effective_status") or m.get("status") or "").strip().lower()
        not in {"closed", "completed", "refused", "cancelled", "canceled", "execution_failed"}
    )
    closed_count = sum(
        1
        for m in items
        if str(m.get("status") or "").strip().lower() in {"closed", "completed"}
    )
    review_count = sum(
        1
        for m in items
        if str(m.get("outcome") or "").strip().upper() == "REVIEW"
        or str(m.get("status") or "").strip().upper() == "REVIEW"
    )
    return {
        "status": "ok",
        "owner": "consultation",
        "reason": None,
        "empty": len(items) == 0,
        "fallback_used": False,
        "items": items,
        "next_cursor": next_cursor,
        "data": {
            "id": "management-meetings",
            "status": "ok",
            "source": "consultation",
            "empty": len(items) == 0,
            "items": items,
            "next_cursor": next_cursor,
            "summary": {
                "total_items": len(items),
                "returned_items": len(items),
                "open_count": open_count,
                "closed_count": closed_count,
                "review_count": review_count,
                "dead_letter_count": dead_letter_count,
                "status": "ok",
                "source": "consultation",
            },
        },
        "page_info": {
            "next_page_token": next_cursor,
            "next_cursor": next_cursor,
            "total": len(items),
            "page_size": limit,
            "returned": len(items),
            "has_more": next_cursor is not None,
        },
        "meta": {
            "snapshot_at": snapshot_at,
            "status": "ok",
            "source": "consultation",
            "surfaces": {
                "meetings": {
                    "status": "ok",
                    "source": "consultation",
                    "snapshot_at": snapshot_at,
                }
            },
        },
    }


def _visible_action_data(
    value: Any, *, tenant_id: Optional[str], is_operator: bool,
    caller_user_id: Optional[str], withheld_ids: Optional[set[str]] = None,
) -> Any:
    """Apply the meeting visibility boundary to new owner action subtrees too."""
    if isinstance(value, str) and value.strip() in (withheld_ids or set()):
        return None
    if isinstance(value, Mapping):
        # A withheld reference's payload is private too; dropping only its ID
        # would leave excerpts or metadata behind as an anonymous citation.
        if withheld_ids and withheld_ids.intersection(_extract_item_ref_ids(value)):
            return None
        if _is_private_memory_item(value):
            return None
        if value.get("tenant_id") and tenant_id and value["tenant_id"] != tenant_id:
            return None
        kind = str(value.get("kind") or value.get("subject_kind") or "").strip().lower()
        if kind in {"trader", "agora_user"}:
            # Typed refs use the ordinary subject-ref redaction semantics,
            # including when nested in action evidence or synthesis fallback.
            value = _shape_subject_ref(value, is_operator=is_operator, caller_user_id=caller_user_id)
        elif _is_agora_or_trader_record(value) and not _can_view_trader(
            _extract_trader_id(value), is_operator=is_operator, caller_user_id=caller_user_id
        ):
            return None
        return {str(k): cleaned for k, v in value.items() if str(k) not in _PRIVATE_FIELD_KEYS
                and ((cleaned := _visible_action_data(v, tenant_id=tenant_id,
                    is_operator=is_operator, caller_user_id=caller_user_id, withheld_ids=withheld_ids)) is not None or v is None)}
    if isinstance(value, list):
        return [cleaned for v in value if (cleaned := _visible_action_data(v,
            tenant_id=tenant_id, is_operator=is_operator, caller_user_id=caller_user_id, withheld_ids=withheld_ids)) is not None]
    return value


def _bounded_text(value: Any, limit: int) -> Optional[str]:
    text = value.strip() if isinstance(value, str) else ""
    return text[:limit] if text else None


def _clean_safe_review_code(value: Any, *, allow_none: bool = False) -> Tuple[bool, Optional[str]]:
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


def shape_failed_chair_review_ref(
    raw: Any,
    *,
    expected_action_id: Optional[str] = None,
    expected_origin_meeting_id: Optional[str] = None,
    expected_revision: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Validate and project the fixed safe read-only failed chair review reference."""
    if not isinstance(raw, Mapping):
        return None
    action_id = raw.get("action_id")
    origin_meeting_id = raw.get("origin_meeting_id")
    reviewing_meeting_id = raw.get("reviewing_meeting_id")
    submitted_revision = raw.get("submitted_revision")
    if (
        not isinstance(action_id, str)
        or not action_id.strip()
        or len(action_id.strip()) > 256
        or not isinstance(origin_meeting_id, str)
        or not origin_meeting_id.strip()
        or len(origin_meeting_id.strip()) > 256
        or not isinstance(reviewing_meeting_id, str)
        or not reviewing_meeting_id.strip()
        or len(reviewing_meeting_id.strip()) > 256
        or type(submitted_revision) is not int
        or submitted_revision < 0
    ):
        return None
    action_id = action_id.strip()
    origin_meeting_id = origin_meeting_id.strip()
    reviewing_meeting_id = reviewing_meeting_id.strip()
    if origin_meeting_id == reviewing_meeting_id:
        return None
    if expected_action_id is not None and action_id != expected_action_id:
        return None
    if expected_origin_meeting_id is not None and origin_meeting_id != expected_origin_meeting_id:
        return None
    if expected_revision is not None and submitted_revision != expected_revision:
        return None
    reason_ok, reason = _clean_safe_review_code(raw.get("reason"), allow_none=False)
    if not reason_ok or reason != FAILED_CHAIR_REVIEW_REASON:
        return None
    detail_ok, detail = _clean_safe_review_code(raw.get("detail"), allow_none=True)
    if not detail_ok:
        return None
    reviewed_at_raw = raw.get("reviewed_at")
    reviewed_at = (
        reviewed_at_raw.strip()[:64]
        if isinstance(reviewed_at_raw, str) and reviewed_at_raw.strip()
        else None
    )
    return {
        "action_id": action_id,
        "origin_meeting_id": origin_meeting_id,
        "reviewing_meeting_id": reviewing_meeting_id,
        "reviewing_meeting_href": (
            f"/management/meetings/{quote(reviewing_meeting_id, safe='')}"
            f"?action={quote(action_id, safe='')}"
        ),
        "submitted_revision": submitted_revision,
        "reason": reason,
        "detail": detail,
        "reviewed_at": reviewed_at,
    }


def _shape_evidence_search(raw: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """Bounded public Search outcome the meeting's case file recorded for its own question.

    Only question-aware groups include public items. The result count is the
    stored group size, not the number of candidates Search considered."""
    case_file = raw.get("case_file")
    groups = case_file.get("groups") if isinstance(case_file, Mapping) else None
    group = groups.get("evidence") if isinstance(groups, Mapping) else None
    if not isinstance(group, Mapping):
        return None
    query = _bounded_text(group.get("search_query"), 500)
    request_ref = _bounded_text(group.get("search_request_id"), 128)
    question = group.get("question") if isinstance(group.get("question"), Mapping) else None
    if not query and not request_ref and question is None:
        return None
    items = group.get("items") if isinstance(group.get("items"), list) else []
    status = _bounded_text(group.get("status"), 32) or ("ok" if items else "empty")
    unavailable = [
        {"owner": _bounded_text(u.get("owner"), 64), "reason": _bounded_text(u.get("reason"), 200)}
        for u in (group.get("unavailable") or [])[:5] if isinstance(u, Mapping)
    ]
    shaped: Dict[str, Any] = {"status": status, "query": query, "request_ref": request_ref,
                              "result_count": len(items), "unavailable": unavailable,
                              # The case file's own stored time; never filled from meeting times.
                              "composed_at": case_file.get("composed_at")}
    if question is not None:
        # The question the composer recorded and the public excerpts it found, so a reader can judge relevance
        # without the raw case file; private memory never enters the evidence group.
        shaped["reason"] = _bounded_text(group.get("reason"), 64)
        if isinstance(group.get("truncated"), bool):
            shaped["truncated"] = group["truncated"]
        shaped["question"] = dict(question)
        shaped["items"] = [
            {"item_id": _bounded_text(i.get("item_id"), 160), "kind": _bounded_text(i.get("kind"), 32),
             "excerpt": _bounded_text(i.get("excerpt"), 600), "source_id": _bounded_text(i.get("source_id"), 160),
             "page_ref": _bounded_text(i.get("page_ref"), 256),
             "citations": [c for c in (i.get("citations") or []) if isinstance(c, str)][:3]}
            for i in items[:8] if isinstance(i, Mapping) and not _is_private_memory_item(i)
        ]
    return shaped


def shape_meeting_detail(
    raw: Mapping[str, Any],
    *,
    is_operator: bool,
    caller_user_id: Optional[str],
    snapshot_at: str,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    meeting_id = str(raw.get("meeting_id") or raw.get("id") or "").strip()
    meeting_trader_id = _extract_trader_id(raw)

    # 1. Participants
    participants_raw = raw.get("participants") if isinstance(raw.get("participants"), list) else []
    participants = [
        _shape_participant(
            p,
            is_operator=is_operator,
            caller_user_id=caller_user_id,
            default_trader_id=meeting_trader_id,
        )
        for p in participants_raw
        if isinstance(p, Mapping)
    ]

    # 2. Case file items: never return private memory; show Agora/trader records only to operators or owning trader
    raw_case_items = raw.get("case_file_items") if isinstance(raw.get("case_file_items"), list) else []
    case_file_items: List[Dict[str, Any]] = []
    private_items_withheld = 0
    for item in raw_case_items:
        if not isinstance(item, Mapping):
            continue
        if _is_private_memory_item(item):
            private_items_withheld += 1
            continue
        if _is_agora_or_trader_record(item):
            rec_trader = _extract_trader_id(item, default_trader_id=meeting_trader_id)
            if not _can_view_trader(rec_trader, is_operator=is_operator, caller_user_id=caller_user_id):
                continue
        cleaned_item = _strip_private_fields(dict(item))
        if cleaned_item is not None:
            case_file_items.append(cleaned_item)

    # 3. Pre-read: never return private memory; filter Agora/trader records for non-owning non-operators
    raw_pre_read = raw.get("pre_read")
    pre_read: Any
    if isinstance(raw_pre_read, list):
        pre_read_list: List[Any] = []
        for entry in raw_pre_read:
            if isinstance(entry, Mapping):
                if _is_private_memory_item(entry):
                    private_items_withheld += 1
                    continue
                if _is_agora_or_trader_record(entry):
                    rec_trader = _extract_trader_id(entry, default_trader_id=meeting_trader_id)
                    if not _can_view_trader(rec_trader, is_operator=is_operator, caller_user_id=caller_user_id):
                        continue
                cleaned_entry = _strip_private_fields(dict(entry))
                if cleaned_entry is not None:
                    pre_read_list.append(cleaned_entry)
        pre_read = pre_read_list
    elif isinstance(raw_pre_read, Mapping):
        if _is_private_memory_item(raw_pre_read):
            private_items_withheld += 1
            pre_read = {}
        else:
            for list_key in ("interpretations", "items"):
                raw_sub = raw_pre_read.get(list_key)
                if isinstance(raw_sub, list):
                    private_items_withheld += sum(
                        1 for x in raw_sub if isinstance(x, Mapping) and _is_private_memory_item(x)
                    )
            pre_read = _strip_private_fields(dict(raw_pre_read)) or {}
            if isinstance(pre_read.get("interpretations"), list):
                filtered_interps = []
                for interp in pre_read["interpretations"]:
                    if isinstance(interp, Mapping) and _is_agora_or_trader_record(interp):
                        rec_trader = _extract_trader_id(interp, default_trader_id=meeting_trader_id)
                        if not _can_view_trader(rec_trader, is_operator=is_operator, caller_user_id=caller_user_id):
                            continue
                    filtered_interps.append(interp)
                pre_read["interpretations"] = filtered_interps
            if isinstance(pre_read.get("items"), list):
                filtered_pr_items = []
                for pr_item in pre_read["items"]:
                    if isinstance(pr_item, Mapping) and _is_agora_or_trader_record(pr_item):
                        rec_trader = _extract_trader_id(pr_item, default_trader_id=meeting_trader_id)
                        if not _can_view_trader(rec_trader, is_operator=is_operator, caller_user_id=caller_user_id):
                            continue
                    filtered_pr_items.append(pr_item)
                pre_read["items"] = filtered_pr_items
    else:
        pre_read = raw_pre_read

    # 4. Rounds & anonymised labels reveal (only to operators)
    evidence_refs, withheld_ids = _collect_meeting_withheld_and_visible_refs(
        raw,
        is_operator=is_operator,
        caller_user_id=caller_user_id,
    )
    raw_rounds = raw.get("rounds") if isinstance(raw.get("rounds"), list) else []
    rounds: List[Dict[str, Any]] = []
    label_reveal: Dict[str, str] = {}
    for r in raw_rounds:
        if not isinstance(r, Mapping):
            continue
        round_no = r.get("round")
        raw_positions = r.get("positions") if isinstance(r.get("positions"), list) else []
        positions: List[Dict[str, Any]] = []
        for pos in raw_positions:
            if not isinstance(pos, Mapping):
                continue
            if _is_private_memory_item(pos):
                private_items_withheld += 1
                continue
            p_copy = _strip_private_fields(dict(pos)) or {}
            if isinstance(p_copy.get("citations"), list):
                p_copy["citations"] = [
                    c
                    for c in p_copy["citations"]
                    if not (
                        (isinstance(c, str) and c.strip() in withheld_ids)
                        or (
                            isinstance(c, Mapping)
                            and any(cid in withheld_ids for cid in _extract_item_ref_ids(c))
                        )
                    )
                ]
            label = p_copy.get("label")
            persona_id = p_copy.get("persona_id")
            if is_operator:
                if label and persona_id:
                    label_reveal[str(label)] = str(persona_id)
                if persona_id:
                    p_copy["revealed_persona_id"] = persona_id
            else:
                pos_trader = _extract_trader_id(p_copy, default_trader_id=meeting_trader_id)
                p_copy = _anonymous_actor_data(p_copy, withhold_trader=not _can_view_trader(
                    pos_trader, is_operator=is_operator, caller_user_id=caller_user_id))
            positions.append(p_copy)
        r_copy = _strip_private_fields({k: v for k, v in r.items() if k != "positions"}) or {}
        r_copy["round"] = round_no
        r_copy["positions"] = positions
        rounds.append(r_copy)

    # 5. Synthesis & proposals
    raw_synthesis = raw.get("synthesis") if isinstance(raw.get("synthesis"), Mapping) else {}
    raw_proposals = raw_synthesis.get("proposals") if isinstance(raw_synthesis.get("proposals"), list) else []
    shaped_proposals = [
        _shape_proposal_item(p, default_meeting_id=meeting_id)
        for p in raw_proposals
        if isinstance(p, Mapping)
    ]
    review_cause = _resolve_meeting_review_cause(raw)
    operator_review = _normalize_operator_review(raw.get("operator_review"), default_cause=review_cause)
    synthesis: Dict[str, Any] = _strip_private_fields(dict(raw_synthesis)) or {}
    synthesis.pop("in_round_actions", None)
    synthesis.update({
        "proposals": shaped_proposals,
        "tally": raw_synthesis.get("tally"),
        "dissent_memo_id": raw_synthesis.get("dissent_memo_id"),
        "outcome": raw_synthesis.get("outcome") or raw.get("outcome"),
    })
    if review_cause is not None:
        synthesis["unreadable_reason"] = review_cause
        synthesis["cause"] = review_cause

    def visible_action_data(value: Any, *, reference: bool = False) -> Any:
        cleaned = _visible_action_data(value, tenant_id=tenant_id or raw.get("tenant_id"),
            is_operator=is_operator, caller_user_id=caller_user_id, withheld_ids=withheld_ids)
        return cleaned if is_operator else _anonymous_actor_data(
            cleaned, reference=reference, protected_actor_ids=[str(p["persona_id"]) for p in participants_raw
                                          if isinstance(p, Mapping) and p.get("persona_id")])

    # Consultation's recorded contract uses these names. Filter the entire
    # source container before extracting a nested value, so parent visibility
    # restrictions also apply to series subjects and owner page receipts.
    owner_action_sources = {
        key: visible_action_data(raw.get(key)) for key in (
            "participant_action_capabilities", "prior_actions_source", "meeting_series")
    }
    for key in ("participant_action_capabilities", "prior_actions_source", "meeting_series", "action_reviews"):
        if key in synthesis:
            synthesis[key] = visible_action_data(raw_synthesis[key])
    source_receipt = owner_action_sources["prior_actions_source"]
    series = owner_action_sources["meeting_series"]
    owner_aliases = {
        "participant_capabilities": owner_action_sources["participant_action_capabilities"],
        "prior_action_reviews": synthesis.get("action_reviews"),
        "series_subject_ref": series.get("subject_ref") if isinstance(series, Mapping) else None,
        "action_read": source_receipt,
        "action_page_info": source_receipt.get("pages") if isinstance(source_receipt, Mapping) else None,
    }
    action_fields: Dict[str, Any] = {}
    for key in ("actions", "prior_actions", "participant_capabilities", "prior_action_reviews", "series_subject_ref", "action_read", "action_page_info"):
        value = raw.get(key)
        # Explicit null still uses the synthesis fallback; every returned
        # action subtree must pass the same viewer visibility filter.
        if value is None:
            value = raw_synthesis.get(key)
        if value is None:
            value = owner_aliases.get(key)
        if value is not None:
            action_fields[key] = visible_action_data(value, reference=key == "series_subject_ref")
            if key in synthesis:
                synthesis[key] = action_fields[key]
    action_fields.setdefault("actions", [])
    action_fields.setdefault("prior_actions", [])
    action_fields.setdefault("participant_capabilities", [])
    # Only Consultation's enriched detail proves an issued round-two ticket.
    # Older owners also return raw executor checkpoints, including active waits.
    receipts = raw.get("in_round_actions")
    wait = raw.get("wait_state")
    if (raw.get("status") == "closed" and raw.get("tenant_id")
            and (not tenant_id or tenant_id == raw["tenant_id"])
            and isinstance(wait, Mapping) and not _is_private_memory_item(wait)
            and wait.get("status") in ("resumed", "timed_out") and wait.get("resumed_once") is True
            and wait.get("meeting_id") == meeting_id and wait.get("tenant_id", raw["tenant_id"]) == raw["tenant_id"]
            and isinstance(receipts, list) and len(receipts) == 1 and isinstance(receipts[0], Mapping)):
        row = receipts[0]
        tid = row.get("ticket_id")
        if (isinstance(tid, str) and tid and tid == row.get("action_id") == wait.get("ticket_id")
                and isinstance(row.get("live_owner_status"), Mapping)):
            action_fields["in_round_actions"] = visible_action_data(receipts)
    has_actions = any(action_fields.get(key) for key in ("actions", "prior_actions", "in_round_actions"))
    action_fields.setdefault("action_read", {
        "status": "unavailable" if has_actions else "not_recorded", "source": "consultation",
        "reason": "live_action_owner_status_not_recorded" if has_actions else "meeting_actions_not_recorded",
    })

    # Present only Consultation's read-only failed chair review projections after
    # validating fields, caller visibility, and Research's current submitted version.
    # Never re-derive historical or current chair review state inside BFF.
    permitted_series = _visible_action_data(
        raw.get("meeting_series"),
        tenant_id=tenant_id or raw.get("tenant_id"),
        is_operator=is_operator,
        caller_user_id=caller_user_id,
        withheld_ids=withheld_ids,
    )
    series_withheld = raw.get("meeting_series") is not None and not isinstance(permitted_series, Mapping)
    raw_readback = raw.get("chair_review_readback") if isinstance(raw.get("chair_review_readback"), Mapping) else None
    raw_readback_status = str(raw_readback.get("status") or "ok").strip() if raw_readback is not None else None
    raw_readback_unavailable = raw_readback is not None and raw_readback_status != "ok"

    visible_prior_action_origins: Dict[str, set[str]] = {}
    for pa in action_fields["prior_actions"] if isinstance(action_fields["prior_actions"], list) else []:
        if not isinstance(pa, Mapping):
            continue
        pa_aid = str(pa.get("action_id") or pa.get("ticket_id") or "").strip()
        if not pa_aid:
            continue
        pa_origin = str(pa.get("meeting_id") or "").strip()
        visible_prior_action_origins.setdefault(pa_aid, set()).add(pa_origin)

    visible_own_failures: List[Dict[str, Any]] = []
    seen_own_failure_keys: set[Tuple[str, str, str, int]] = set()
    raw_owner_failures = raw.get("prior_action_review_failures")
    if not series_withheld and isinstance(raw_owner_failures, list):
        for item in raw_owner_failures:
            shaped_ref = shape_failed_chair_review_ref(item)
            if shaped_ref is None or shaped_ref["reviewing_meeting_id"] != meeting_id:
                continue
            allowed_origins = visible_prior_action_origins.get(shaped_ref["action_id"])
            if not allowed_origins:
                continue
            if "" not in allowed_origins and shaped_ref["origin_meeting_id"] not in allowed_origins:
                continue
            cleaned = visible_action_data(shaped_ref)
            if not isinstance(cleaned, dict) or shape_failed_chair_review_ref(cleaned) is None:
                continue
            dedup_key = (
                cleaned["action_id"],
                cleaned["origin_meeting_id"],
                cleaned["reviewing_meeting_id"],
                cleaned["submitted_revision"],
            )
            if dedup_key in seen_own_failure_keys:
                continue
            seen_own_failure_keys.add(dedup_key)
            visible_own_failures.append(cleaned)
            if len(visible_own_failures) >= MAX_FAILED_CHAIR_REVIEW_LOOKUP_KEYS:
                break
    action_fields["prior_action_review_failures"] = visible_own_failures

    research_outage_reason: Optional[str] = None
    evaluated_submitted_actions = False

    def _reconcile_action_failed_review(act: Dict[str, Any], *, is_issuing: bool) -> None:
        nonlocal research_outage_reason, evaluated_submitted_actions
        existing_ref = act.pop("last_failed_chair_review", None)
        live = act.get("live_owner_status")
        if not isinstance(live, Mapping):
            return
        if live.get("status") != "ok":
            if research_outage_reason is None:
                research_outage_reason = str(live.get("reason") or "research_owner_unavailable")
            return
        ticket = live.get("ticket")
        if not isinstance(ticket, Mapping):
            return
        t_state = ticket.get("state") if "state" in ticket else ticket.get("action_state")
        t_rev = ticket.get("revision")
        if t_state != "submitted" or type(t_rev) is not int or t_rev < 0:
            return
        rd = ticket.get("review_decision")
        if isinstance(rd, Mapping) and rd.get("submission_revision") == t_rev:
            return
        aid = str(act.get("ticket_id") or act.get("action_id") or "").strip()
        t_aid = str(ticket.get("ticket_id") or ticket.get("action_id") or "").strip()
        if not aid or (t_aid and t_aid != aid):
            return
        t_origin = str(ticket.get("meeting_id") or "").strip()
        if is_issuing:
            origin_mid = t_origin or meeting_id
            if not origin_mid or origin_mid != meeting_id:
                return
        else:
            snap_origin = str(act.get("meeting_id") or "").strip()
            if snap_origin and t_origin and snap_origin != t_origin:
                return
            origin_mid = t_origin or snap_origin
            if not origin_mid or origin_mid == meeting_id:
                return
        evaluated_submitted_actions = True
        if series_withheld or raw_readback_unavailable or existing_ref is None:
            return
        shaped_ref = shape_failed_chair_review_ref(
            existing_ref,
            expected_action_id=aid,
            expected_origin_meeting_id=origin_mid,
            expected_revision=t_rev,
        )
        if shaped_ref is not None:
            visible_ref = visible_action_data(shaped_ref)
            if isinstance(visible_ref, dict) and shape_failed_chair_review_ref(visible_ref) is not None:
                act["last_failed_chair_review"] = visible_ref

    for key in ("actions", "in_round_actions", "prior_actions"):
        if not isinstance(action_fields.get(key), list):
            continue
        for act in action_fields[key]:
            if isinstance(act, dict):
                _reconcile_action_failed_review(act, is_issuing=key != "prior_actions")
    if "actions" in synthesis and isinstance(action_fields["actions"], list):
        synthesis["actions"] = action_fields["actions"]

    # 6. Writebacks: never expose private memory text, only ids/status
    raw_writebacks = raw.get("writebacks") if isinstance(raw.get("writebacks"), list) else []
    writebacks: List[Dict[str, Any]] = []
    for wb in raw_writebacks:
        if not isinstance(wb, Mapping):
            continue
        wb_clean = {k: v for k, v in wb.items() if k in _WRITEBACK_ALLOWED_KEYS}
        writebacks.append(wb_clean)

    # 7. Attribution record / Agora records on MT-4 or other meetings
    attribution_record = raw.get("attribution_record")
    if isinstance(attribution_record, Mapping):
        attr_trader = _extract_trader_id(attribution_record, default_trader_id=meeting_trader_id)
        if _is_agora_or_trader_record(attribution_record) and not _can_view_trader(
            attr_trader, is_operator=is_operator, caller_user_id=caller_user_id
        ):
            attribution_record = None
        else:
            attribution_record = _strip_private_fields(dict(attribution_record))

    agora_records_raw = raw.get("agora_records")
    agora_records: Optional[List[Dict[str, Any]]] = None
    if isinstance(agora_records_raw, list):
        agora_records = []
        for rec in agora_records_raw:
            if not isinstance(rec, Mapping):
                continue
            if _is_private_memory_item(rec):
                private_items_withheld += 1
                continue
            rec_trader = _extract_trader_id(rec, default_trader_id=meeting_trader_id)
            if _can_view_trader(rec_trader, is_operator=is_operator, caller_user_id=caller_user_id):
                cleaned_rec = _strip_private_fields(dict(rec))
                if cleaned_rec is not None:
                    agora_records.append(cleaned_rec)

    detail: Dict[str, Any] = {
        "id": meeting_id,
        "meeting_id": meeting_id,
        "meeting_type": raw.get("meeting_type") or raw.get("type"),
        "topic": raw.get("topic"),
        "topic_summary": parse_topic_summary(raw.get("topic")),
        "conclusion": _shape_meeting_conclusion(raw),
        "status": raw.get("status"),
        **_execution_fields(raw),
        "outcome": raw.get("outcome") or synthesis.get("outcome"),
        "synthesis_unreadable_reason": review_cause,
        "unreadable_reason": review_cause,
        "operator_review": operator_review,
        "evidence_refs": evidence_refs,
        "chair_persona_id": raw.get("chair_persona_id"),
        "convened_by": _shape_convened_by(
            raw.get("convened_by"),
            is_operator=is_operator,
            caller_user_id=caller_user_id,
        ),
        "subject_ref": _shape_subject_ref(
            raw.get("subject_ref"),
            is_operator=is_operator,
            caller_user_id=caller_user_id,
        ),
        "attribution_record_id": raw.get("attribution_record_id"),
        "attribution_record": attribution_record,
        "participants": participants,
        "agenda": _strip_private_fields(raw.get("agenda")),
        "case_file_items": case_file_items,
        "evidence_search": _shape_evidence_search(raw),
        "private_items_withheld": private_items_withheld,
        "pre_read": pre_read,
        "rounds": rounds,
        "label_reveal": label_reveal if is_operator else None,
        "anonymised_labels_revealed": bool(is_operator),
        "synthesis": synthesis,
        **action_fields,
        "proposals": shaped_proposals,
        "writebacks": writebacks,
        "usage": _strip_private_fields(raw.get("usage")),
        "created_at": raw.get("created_at"),
        "closed_at": raw.get("closed_at"),
    }
    wait_state = _project_safe_wait_state(
        raw,
        is_operator=is_operator,
        caller_user_id=caller_user_id,
        tenant_id=tenant_id,
        require_full_checkpoint=True,
    )
    if wait_state is not None:
        detail["wait_state"] = wait_state
    if agora_records is not None:
        detail["agora_records"] = agora_records
    if _can_view_trader(meeting_trader_id, is_operator=is_operator, caller_user_id=caller_user_id):
        for k in ("agora_user_id", "trader_id", "account_id", "broker_ids"):
            if k in raw:
                detail[k] = raw[k]

    surfaces: Dict[str, Any] = {
        "meeting_detail": {
            "status": "ok",
            "source": "consultation",
            "snapshot_at": snapshot_at,
        }
    }
    if research_outage_reason is not None:
        surfaces["chair_review_readback"] = {
            "status": "unavailable",
            "source": "research",
            "reason": research_outage_reason,
            "snapshot_at": snapshot_at,
        }
    elif raw_readback is not None and (evaluated_submitted_actions or raw_readback_unavailable):
        rb_surface: Dict[str, Any] = {
            "status": raw_readback_status or "ok",
            "source": str(raw_readback.get("source") or "consultation"),
            "snapshot_at": snapshot_at,
        }
        if raw_readback_unavailable and raw_readback.get("reason"):
            rb_surface["reason"] = str(raw_readback["reason"])
        surfaces["chair_review_readback"] = rb_surface
    elif evaluated_submitted_actions:
        surfaces["chair_review_readback"] = {
            "status": "unavailable",
            "source": "consultation",
            "reason": "chair_review_readback_not_provided",
            "snapshot_at": snapshot_at,
        }

    return {
        "status": "ok",
        "owner": "consultation",
        "reason": None,
        "fallback_used": False,
        **detail,
        "data": {
            "status": "ok",
            "source": "consultation",
            **detail,
        },
        "meta": {
            "snapshot_at": snapshot_at,
            "status": "ok",
            "source": "consultation",
            "surfaces": surfaces,
        },
    }


def shape_meeting_proposals(
    owner_payload: Mapping[str, Any],
    *,
    snapshot_at: str,
) -> Dict[str, Any]:
    raw_items = owner_payload.get("items") if isinstance(owner_payload.get("items"), list) else []
    items = [
        _shape_proposal_item(item)
        for item in raw_items
        if isinstance(item, Mapping)
    ]
    return {
        "status": "ok",
        "owner": "consultation",
        "reason": None,
        "empty": len(items) == 0,
        "fallback_used": False,
        "items": items,
        "data": {
            "id": "management-meeting-proposals",
            "status": "ok",
            "source": "consultation",
            "empty": len(items) == 0,
            "items": items,
            "summary": {
                "total_items": len(items),
                "returned_items": len(items),
                "status": "ok",
                "source": "consultation",
            },
        },
        "page_info": {
            "next_page_token": None,
            "total": len(items),
            "page_size": len(items),
            "returned": len(items),
            "has_more": False,
        },
        "meta": {
            "snapshot_at": snapshot_at,
            "status": "ok",
            "source": "consultation",
            "surfaces": {
                "meeting_proposals": {
                    "status": "ok",
                    "source": "consultation",
                    "snapshot_at": snapshot_at,
                }
            },
        },
    }


def shape_meeting_catalogue(
    owner_payload: Mapping[str, Any],
    *,
    snapshot_at: str,
    persona_id: Optional[str] = None,
) -> Dict[str, Any]:
    raw_types = owner_payload.get("types") if isinstance(owner_payload.get("types"), list) else []
    raw_schedule = owner_payload.get("schedule") if isinstance(owner_payload.get("schedule"), list) else []
    raw_refusals = owner_payload.get("refusals") if isinstance(owner_payload.get("refusals"), list) else []

    types = [_strip_private_fields(dict(t)) for t in raw_types if isinstance(t, Mapping)]
    schedule = [
        _strip_private_fields(dict(s))
        for s in raw_schedule
        if isinstance(s, Mapping)
        and (not persona_id or str(s.get("persona_id") or "") == persona_id)
    ]
    refusals = [
        _strip_private_fields(dict(r))
        for r in raw_refusals
        if isinstance(r, Mapping)
        and (not persona_id or str(r.get("persona_id") or "") == persona_id)
    ]

    return {
        "status": "ok",
        "owner": "consultation",
        "reason": None,
        "empty": len(types) == 0 and len(schedule) == 0 and len(refusals) == 0,
        "fallback_used": False,
        "types": types,
        "schedule": schedule,
        "refusals": refusals,
        "data": {
            "id": "management-meeting-catalogue",
            "status": "ok",
            "source": "consultation",
            "types": types,
            "schedule": schedule,
            "refusals": refusals,
            "summary": {
                "type_count": len(types),
                "schedule_count": len(schedule),
                "refusal_count": len(refusals),
                "insufficient_participants_count": sum(
                    1
                    for r in refusals
                    if isinstance(r, Mapping) and str(r.get("reason") or "") == "insufficient_participants"
                ),
            },
        },
        "meta": {
            "snapshot_at": snapshot_at,
            "status": "ok",
            "source": "consultation",
            "surfaces": {
                "meeting_catalogue": {
                    "status": "ok",
                    "source": "consultation",
                    "snapshot_at": snapshot_at,
                }
            },
        },
    }


def unavailable_meetings_envelope(
    surface_key: str,
    reason: str,
    *,
    snapshot_at: str,
) -> Dict[str, Any]:
    """Explicit unavailable state when the consultation owner is unconfigured or unreachable."""
    surface = {
        "status": "unavailable",
        "source": "consultation",
        "reason": reason,
        "message": f"Consultation meetings owner is unavailable ({reason}).",
        "snapshot_at": snapshot_at,
        "staleness": {
            "served_from": "unverifiable",
            "last_known_at": snapshot_at,
        },
    }
    data: Dict[str, Any] = {
        "id": surface_key.replace("_", "-"),
        "status": "unavailable",
        "source": "consultation",
        "reason": reason,
        "empty": False,
        "items": [],
    }
    if surface_key == "meeting_catalogue":
        data["types"] = []
        data["schedule"] = []
        data["refusals"] = []
    elif surface_key == "meeting_detail":
        data["meeting"] = None

    return {
        "status": "unavailable",
        "owner": "consultation",
        "reason": reason,
        "empty": False,
        "fallback_used": False,
        "items": [],
        **({"types": [], "schedule": [], "refusals": []} if surface_key == "meeting_catalogue" else {}),
        "data": data,
        "page_info": {
            "next_page_token": None,
            "next_cursor": None,
            "total": None,
            "page_size": 0,
            "returned": 0,
            "has_more": False,
        },
        "meta": {
            "snapshot_at": snapshot_at,
            "status": "unavailable",
            "source": "consultation",
            "reason": reason,
            "surfaces": {
                surface_key: surface,
            },
            "degradation": {
                "reason": reason,
            },
        },
    }


class MeetingsOwnerClient:
    """Forward owner reads and operator writes with independent timeout budgets."""

    def __init__(
        self,
        tenant_id: str,
        actor_id: str,
        *,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
    ) -> None:
        budget = remaining_management_read_budget(timeout_seconds or 5.0)
        eff_timeout = float(budget if budget is not None else (timeout_seconds or 5.0))
        self.tenant_id = str(tenant_id or "").strip()
        self.actor_id = str(actor_id or "operator").strip()
        self.write_timeout_seconds = _meeting_owner_write_timeout_seconds()
        self.client = ConsultationServiceClient(
            base_url=base_url,
            timeout_seconds=max(0.05, eff_timeout),
            token=token,
            service_actor=f"bff:{self.actor_id}",
            tenant_id=self.tenant_id,
        )

    def _ensure_ready(self, *, owner_write: bool = False) -> None:
        rem = None if owner_write else remaining_management_read_budget()
        if rem is not None and rem <= 0.0:
            raise MeetingsOwnerUnavailableError("read_timeout", status_code=504)
        if rem is not None:
            self.client._timeout_seconds = min(self.client._timeout_seconds, max(0.01, rem))
        if not self.client.is_configured():
            raise MeetingsOwnerUnavailableError("consultation_owner_unconfigured")
        if not self.client._token and os.getenv("CONSULTATION_AUTH_REQUIRED", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }:
            raise MeetingsOwnerUnavailableError("consultation_service_credential_unconfigured")

    def _call(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        extra_headers: Optional[Dict[str, str]] = None,
        owner_write: bool = False,
        max_response_bytes: Optional[int] = None,
    ) -> Any:
        self._ensure_ready(owner_write=owner_write)
        if not extra_headers and not owner_write:
            try:
                kwargs: Dict[str, Any] = {
                    "tenant_id": self.tenant_id,
                    "service_actor": f"bff:{self.actor_id}",
                }
                if max_response_bytes is not None:
                    kwargs["max_response_bytes"] = max_response_bytes
                return self.client._request_json(
                    method,
                    path,
                    payload,
                    **kwargs,
                )
            except ConsultationClientError as exc:
                self._raise_mapped_error(exc, path=path)

        # Custom headers path (e.g. Idempotency-Key on POST /api/consult/meetings)
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers: Dict[str, str] = {"Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)
        request = urllib.request.Request(
            f"{self.client._base_url}/{path.lstrip('/')}",
            data=body,
            headers=headers,
            method=method,
        )
        if self.tenant_id:
            request.add_unredirected_header("X-Pantheon-Tenant-Id", self.tenant_id)
        if self.client._token:
            request.add_unredirected_header("Authorization", f"Bearer {self.client._token}")
        request.add_unredirected_header("X-Pantheon-Service-Actor", f"bff:{self.actor_id}")
        try:
            timeout = self.write_timeout_seconds if owner_write else self.client._timeout_seconds
            with urllib.request.urlopen(request, timeout=timeout) as response:
                text = response.read().decode("utf-8").strip()
                return json.loads(text) if text else None
        except urllib.error.HTTPError as exc:
            try:
                error_payload = json.loads(exc.read().decode("utf-8"))
            except Exception:
                error_payload = {}
            detail = error_payload.get("detail") if isinstance(error_payload, dict) else None
            message = detail if isinstance(detail, str) else f"consultation API returned HTTP {exc.code}"
            c_err = ConsultationClientError(
                message,
                status_code=exc.code,
                payload=error_payload if isinstance(error_payload, dict) else {},
            )
            self._raise_mapped_error(c_err, path=path)
        except (OSError, http.client.HTTPException) as exc:
            cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            # Only definite pre-connection failures prove the write was not sent.
            # Timeouts, reset/closed connections and truncated replies are ambiguous.
            not_sent = isinstance(cause, (ConnectionRefusedError, socket.gaierror)) or (
                isinstance(cause, OSError) and cause.errno in {
                    errno.ECONNREFUSED, errno.ENETUNREACH, errno.EHOSTUNREACH,
                }
            )
            if owner_write and not not_sent and isinstance(cause, (OSError, http.client.HTTPException)):
                raise MeetingsOwnerWriteOutcomeUnknownError(
                    (extra_headers or {}).get("Idempotency-Key"),
                ) from exc
            raise MeetingsOwnerUnavailableError("consultation_owner_unavailable") from exc
        except ValueError as exc:
            raise MeetingsOwnerUnavailableError("consultation_owner_unavailable") from exc

    def _raise_mapped_error(self, exc: ConsultationClientError, *, path: str) -> None:
        if exc.status_code == 404:
            clean_path = path.rstrip("/")
            for action_suffix in ("/review", "/evidence", "/sync"):
                if clean_path.endswith(action_suffix):
                    clean_path = clean_path[: -len(action_suffix)]
                    break
            meeting_id = clean_path.rsplit("/", 1)[-1]
            raise MeetingsOwnerNotFoundError(meeting_id) from exc
        if exc.status_code in {400, 409, 422} or (
            exc.status_code == 403 and isinstance(exc.payload, Mapping) and exc.payload.get("reason")
        ):
            reason = str(
                (exc.payload or {}).get("reason")
                or (exc.payload or {}).get("detail")
                or exc
            )
            raise MeetingsOwnerValidationError(
                reason,
                status_code=int(exc.status_code),
                payload=exc.payload,
            ) from exc
        reason = (
            f"consultation_owner_http_{exc.status_code}"
            if exc.status_code
            else "consultation_owner_unavailable"
        )
        raise MeetingsOwnerUnavailableError(
            reason,
            status_code=exc.status_code if exc.status_code in {401, 403} else 503,
            payload=exc.payload,
        ) from exc

    def list_meetings(
        self,
        *,
        status: Optional[str] = None,
        meeting_type: Optional[str] = None,
        persona_id: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        include_failed: bool = False,
    ) -> Dict[str, Any]:
        query: Dict[str, str] = {}
        if include_failed:
            query["include_failed"] = "true"
        if status:
            query["status"] = status
        if meeting_type:
            query["type"] = meeting_type
        if persona_id:
            query["persona_id"] = persona_id
        if cursor:
            query["cursor"] = cursor
        if limit is not None:
            query["limit"] = str(limit)
        raw = self._call("GET", ConsultationServiceClient._with_query("/api/consult/meetings", query))
        if isinstance(raw, list):
            items = raw
            next_cursor = None
        elif isinstance(raw, Mapping) and isinstance(raw.get("items"), list):
            items = raw["items"]
            next_cursor = raw.get("next_cursor")
            summary = raw.get("summary") if isinstance(raw.get("summary"), Mapping) else None
        else:
            raise MeetingsOwnerUnavailableError("invalid_meetings_list_response")
        if isinstance(raw, list):
            summary = None

        for item in items:
            if not isinstance(item, Mapping) or not (item.get("meeting_id") or item.get("id")):
                raise MeetingsOwnerUnavailableError("invalid_meetings_list_response")
            item_tenant = item.get("tenant_id")
            if item_tenant and self.tenant_id and str(item_tenant) != self.tenant_id:
                raise MeetingsOwnerUnavailableError("meeting_tenant_mismatch")
        result: Dict[str, Any] = {"items": items, "next_cursor": next_cursor}
        if summary is not None:
            result["summary"] = dict(summary)
        return result

    def get_meeting(self, meeting_id: str) -> Dict[str, Any]:
        clean_id = str(meeting_id or "").strip()
        if not clean_id:
            raise MeetingsOwnerNotFoundError("")
        raw = self._call("GET", f"/api/consult/meetings/{quote(clean_id, safe='')}")
        if not isinstance(raw, Mapping):
            raise MeetingsOwnerUnavailableError("invalid_meeting_detail_response")
        returned_id = str(raw.get("meeting_id") or raw.get("id") or "").strip()
        if returned_id != clean_id:
            raise MeetingsOwnerUnavailableError("invalid_meeting_detail_response")
        item_tenant = raw.get("tenant_id")
        if item_tenant and self.tenant_id and str(item_tenant) != self.tenant_id:
            raise MeetingsOwnerNotFoundError(clean_id)
        return dict(raw)

    def lookup_failed_chair_reviews(self, items: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        """Single bounded batch lookup of recorded failed chair reviews for visible submitted tickets."""
        clean_items = [dict(item) for item in items][:MAX_FAILED_CHAIR_REVIEW_LOOKUP_KEYS]
        if not clean_items:
            return {"status": "ok", "checked_count": 0, "items": []}
        raw = self._call(
            "POST",
            "/api/consult/meetings/action-review-failures/lookup",
            {"items": clean_items},
            max_response_bytes=262144,
        )
        if (
            not isinstance(raw, Mapping)
            or not isinstance(raw.get("items"), list)
            or len(raw["items"]) > len(clean_items)
        ):
            raise MeetingsOwnerUnavailableError("invalid_failed_chair_reviews_response")
        return dict(raw)

    # ---- Persona gate panels (operator decision 2026-11-26) -------------------
    # Gate panels moved out of the Agora committee; the Management meetings center
    # lists them beside deliberative meetings. Reads only.

    def list_gate_panels(self) -> List[Dict[str, Any]]:
        raw = self._call("GET", "/api/consult/requests")
        if not isinstance(raw, list):
            raise MeetingsOwnerUnavailableError("invalid_gate_panel_list_response")
        out: List[Dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, Mapping) or not item.get("request_id"):
                raise MeetingsOwnerUnavailableError("invalid_gate_panel_list_response")
            if self.tenant_id and str(item.get("tenant_id") or "") != self.tenant_id:
                raise MeetingsOwnerUnavailableError("gate_panel_tenant_mismatch")
            if item.get("consultation_type") == "persona_panel":
                out.append(dict(item))
        return out

    def get_gate_panel(self, request_id: str) -> Dict[str, Any]:
        clean_id = str(request_id or "").strip()
        if not clean_id:
            raise MeetingsOwnerNotFoundError("")
        raw = self._call("GET", f"/api/consult/requests/{quote(clean_id, safe='')}")
        if not isinstance(raw, Mapping) or str(raw.get("request_id") or "") != clean_id:
            raise MeetingsOwnerUnavailableError("invalid_gate_panel_response")
        if self.tenant_id and str(raw.get("tenant_id") or "") != self.tenant_id:
            raise MeetingsOwnerNotFoundError(clean_id)
        if raw.get("consultation_type") != "persona_panel":
            raise MeetingsOwnerNotFoundError(clean_id)
        return dict(raw)

    def get_gate_panel_transcript(self, request_id: str) -> Optional[Dict[str, Any]]:
        """Transcript of one panel; ``None`` when the owner has none recorded."""
        try:
            raw = self._call("GET", f"/api/consult/requests/{quote(request_id, safe='')}/transcript")
        except MeetingsOwnerNotFoundError:
            return None
        if not isinstance(raw, Mapping):
            raise MeetingsOwnerUnavailableError("invalid_gate_panel_transcript_response")
        return dict(raw)

    def list_gate_panel_memos(self, request_id: str) -> List[Dict[str, Any]]:
        raw = self._call(
            "GET", ConsultationServiceClient._with_query("/api/consult/memos", {"request_id": request_id})
        )
        if not isinstance(raw, list) or any(
            not isinstance(m, Mapping) or not m.get("memo_id") or m.get("request_id") != request_id for m in raw
        ):
            raise MeetingsOwnerUnavailableError("invalid_gate_panel_memo_list_response")
        return [dict(m) for m in raw]

    def list_proposals(
        self,
        *,
        status: Optional[str] = None,
        persona_id: Optional[str] = None,
        meeting_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        query: Dict[str, str] = {}
        if status:
            query["status"] = status
        if persona_id:
            query["persona_id"] = persona_id
        if meeting_id:
            query["meeting_id"] = meeting_id
        raw = self._call(
            "GET",
            ConsultationServiceClient._with_query("/api/consult/meetings/proposals", query),
        )
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, Mapping) and isinstance(raw.get("items"), list):
            items = raw["items"]
        else:
            raise MeetingsOwnerUnavailableError("invalid_meeting_proposals_response")
        for item in items:
            if not isinstance(item, Mapping) or not (item.get("proposal_id") or item.get("id")):
                raise MeetingsOwnerUnavailableError("invalid_meeting_proposals_response")
        return {"items": items}

    def get_catalogue(self) -> Dict[str, Any]:
        raw = self._call("GET", "/api/consult/meetings/catalogue")
        if (
            not isinstance(raw, Mapping)
            or not isinstance(raw.get("types"), list)
            or not isinstance(raw.get("schedule"), list)
            or not isinstance(raw.get("refusals"), list)
        ):
            raise MeetingsOwnerUnavailableError("invalid_meeting_catalogue_response")
        return {
            "types": raw["types"],
            "schedule": raw["schedule"],
            "refusals": raw["refusals"],
        }

    def convene_meeting(
        self,
        *,
        meeting_type: str,
        topic: str,
        convened_by: Dict[str, Any],
        idempotency_key: str,
        subject_ref: Optional[Any] = None,
        participants: Optional[List[str]] = None,
        evidence_refs: Optional[List[Any]] = None,
        attribution_record_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "meeting_type": meeting_type,
            "topic": topic,
            "convened_by": convened_by,
        }
        if subject_ref is not None:
            payload["subject_ref"] = subject_ref
        if participants is not None:
            payload["participants"] = list(participants)
        if evidence_refs is not None:
            payload["evidence_refs"] = list(evidence_refs)
        if attribution_record_id is not None:
            payload["attribution_record_id"] = attribution_record_id

        raw = self._call(
            "POST",
            "/api/consult/meetings",
            payload,
            extra_headers={"Idempotency-Key": idempotency_key},
            owner_write=True,
        )
        if not isinstance(raw, Mapping) or not raw.get("meeting_id"):
            raise MeetingsOwnerUnavailableError("invalid_meeting_convene_response")
        return dict(raw)

    def review_meeting(
        self,
        *,
        meeting_id: str,
        note: str,
        reviewed_by: str,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_id = str(meeting_id or "").strip()
        if not clean_id:
            raise MeetingsOwnerNotFoundError("")
        payload: Dict[str, Any] = {
            "note": note,
            "reviewed_by": reviewed_by,
        }
        extra_headers: Optional[Dict[str, str]] = None
        if idempotency_key:
            payload["idempotency_key"] = idempotency_key
            extra_headers = {"Idempotency-Key": idempotency_key}
        raw = self._call(
            "POST",
            f"/api/consult/meetings/{quote(clean_id, safe='')}/review",
            payload,
            extra_headers=extra_headers,
            owner_write=True,
        )
        if not isinstance(raw, Mapping) or not isinstance(raw.get("operator_review"), Mapping):
            raise MeetingsOwnerUnavailableError("invalid_meeting_review_response")
        returned_id = str(raw.get("meeting_id") or raw.get("id") or "").strip()
        if returned_id != clean_id:
            raise MeetingsOwnerUnavailableError("invalid_meeting_review_response")
        item_tenant = raw.get("tenant_id")
        if item_tenant and self.tenant_id and str(item_tenant) != self.tenant_id:
            raise MeetingsOwnerNotFoundError(clean_id)
        if str(raw["operator_review"].get("status") or "").strip().lower() != "reviewed":
            raise MeetingsOwnerUnavailableError("invalid_meeting_review_response")
        return dict(raw)


def _proposal_waiting_for_operator(prop: Mapping[str, Any]) -> bool:
    if prop.get("waiting_for_operator") is True or prop.get("requires_operator") is True:
        return True
    downstream = prop.get("downstream") if isinstance(prop.get("downstream"), Mapping) else {}
    ds_status = str(
        downstream.get("status")
        or prop.get("status")
        or ""
    ).strip().lower()
    if ds_status in _TERMINAL_PROPOSAL_STATUSES:
        return False
    if ds_status in _OPERATOR_WAITING_PROPOSAL_STATUSES:
        return True
    target = str(downstream.get("target") or prop.get("kind") or "").strip().lower()
    if target in {"governance_approval", "agora_candidate_decision"} and ds_status not in _TERMINAL_PROPOSAL_STATUSES:
        return True
    return False


def project_human_inbox_meeting_items(
    *,
    snapshot_at: str,
    meetings: Sequence[Mapping[str, Any]] = (),
    proposals: Sequence[Mapping[str, Any]] = (),
    catalogue: Optional[Mapping[str, Any]] = None,
    include_reviewed: bool = False,
    is_operator: bool = True,
    caller_user_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Project human-actionable meeting items into the Management Human Inbox shape.

    Includes:
    1. Meetings ending in REVIEW (`outcome == "REVIEW"` or `status == "REVIEW"`) that
       have not yet been resolved by an operator review (`operator_review.status == "reviewed"`).
    2. Due meetings refused for too few participants (`reason == "insufficient_participants"`).
    3. Proposals waiting for an operator.
    """
    items: List[Dict[str, Any]] = []
    seen_refusal_keys: set[str] = set()

    # 1. Meetings ending in REVIEW (or refused for insufficient_participants)
    for m in meetings:
        if not isinstance(m, Mapping):
            continue
        meeting_id = str(m.get("meeting_id") or m.get("id") or "").strip()
        if not meeting_id:
            continue
        m_type = str(m.get("meeting_type") or m.get("type") or "persona_meeting").strip()
        outcome = str(
            m.get("outcome")
            or ((m.get("synthesis") or {}).get("outcome") if isinstance(m.get("synthesis"), Mapping) else "")
            or ""
        ).strip()
        status = str(m.get("status") or "").strip()
        reason = str(m.get("reason") or m.get("refusal_reason") or "").strip()
        chair = m.get("chair_persona_id")
        created_at = str(m.get("closed_at") or m.get("created_at") or snapshot_at)
        href = f"/management/meetings/{quote(meeting_id, safe='')}"

        if outcome.upper() == "REVIEW" or status.upper() == "REVIEW":
            review_cause = _resolve_meeting_review_cause(m) or "unknown"
            op_review = _normalize_operator_review(m.get("operator_review"), default_cause=review_cause)
            if op_review is not None and not include_reviewed:
                continue
            evidence_refs = _collect_meeting_evidence_refs(
                m,
                is_operator=is_operator,
                caller_user_id=caller_user_id,
            )
            inbox_id = f"meeting_review:{meeting_id}"
            is_reviewed = op_review is not None
            decision_history = (
                [
                    {
                        "decided_at": op_review["reviewed_at"],
                        "decided_by": op_review["reviewed_by"],
                        "decision": "approve",
                        "note": op_review["note"],
                    }
                ]
                if op_review is not None
                else []
            )
            items.append({
                "id": inbox_id,
                "item_id": meeting_id,
                "inbox_id": inbox_id,
                "kind": "meeting_review",
                "inboxType": "meeting",
                "inbox_type": "meeting",
                "source_type": "meeting",
                "source_dataset": "consultation_meetings",
                "source_id": meeting_id,
                "meeting_id": meeting_id,
                "meeting_type": m_type,
                "persona_id": chair,
                "title": f"Meeting synthesis requires operator review ({m_type})",
                "summary": f"Meeting {meeting_id} ({m_type}) ended with REVIEW synthesis and requires operator attention.",
                "status": "reviewed" if is_reviewed else "pending",
                "action_state": "resolved" if is_reviewed else "pending",
                "outcome": "REVIEW",
                "reason": "synthesis_review_required",
                "unreadable_reason": review_cause,
                "synthesis_unreadable_reason": review_cause,
                "cause": review_cause,
                "blocking_reasons": [] if is_reviewed else ["synthesis_review_required"],
                "evidence_refs": evidence_refs,
                "operator_review": op_review,
                "decision_history": decision_history,
                "priority": "high",
                "risk_level": "high",
                "required_role": "operator",
                "can_decide": not is_reviewed,
                "can_proceed": is_reviewed,
                "created_at": created_at,
                "updated_at": op_review["reviewed_at"] if op_review is not None else created_at,
                "href": href,
                "route": href,
                "detail_href": href,
                "decision_href": href,
                "links": {
                    "manageHref": href,
                    "primaryObjectHref": href,
                    "meeting": href,
                    "decisionHref": href,
                },
            })
        elif (
            reason in {"insufficient_participants", "too_few_participants"}
            or outcome in {"insufficient_participants", "too_few_participants"}
        ):
            ref_key = f"{chair or 'cross'}:{m_type}:{created_at}"
            seen_refusal_keys.add(ref_key)
            inbox_id = f"meeting_refusal:{meeting_id}"
            items.append({
                "id": inbox_id,
                "item_id": meeting_id,
                "inbox_id": inbox_id,
                "kind": "meeting_refusal",
                "inboxType": "meeting",
                "inbox_type": "meeting",
                "source_type": "meeting",
                "source_dataset": "consultation_meetings",
                "source_id": meeting_id,
                "meeting_id": meeting_id,
                "meeting_type": m_type,
                "persona_id": chair,
                "title": f"Due meeting {m_type} refused: insufficient participants",
                "summary": f"Due meeting {meeting_id} ({m_type}) was refused due to insufficient participants.",
                "status": "pending",
                "action_state": "pending",
                "reason": "insufficient_participants",
                "blocking_reasons": ["insufficient_participants"],
                "priority": "medium",
                "risk_level": "medium",
                "required_role": "operator",
                "can_decide": True,
                "can_proceed": False,
                "created_at": created_at,
                "updated_at": created_at,
                "href": href,
                "route": href,
                "detail_href": href,
                "links": {
                    "manageHref": href,
                    "primaryObjectHref": href,
                    "meeting": href,
                },
            })

    # 2. Due meetings refused for too few participants from catalogue.refusals
    refusals = (catalogue or {}).get("refusals") if isinstance(catalogue, Mapping) else None
    if isinstance(refusals, list):
        for idx, ref in enumerate(refusals):
            if not isinstance(ref, Mapping):
                continue
            reason = str(ref.get("reason") or "").strip()
            if reason not in {"insufficient_participants", "too_few_participants"}:
                continue
            persona_id = str(ref.get("persona_id") or "").strip() or None
            m_type = str(ref.get("meeting_type") or ref.get("type") or "persona_meeting").strip()
            at = str(ref.get("at") or snapshot_at).strip()
            ref_meeting_id = str(ref.get("meeting_id") or "").strip() or None
            ref_key = f"{persona_id or 'cross'}:{m_type}:{at}"
            if ref_key in seen_refusal_keys:
                continue
            seen_refusal_keys.add(ref_key)
            item_id = ref_meeting_id or f"refusal-{persona_id or 'cross'}-{m_type}-{idx}"
            inbox_id = f"meeting_refusal:{item_id}"
            href = (
                f"/management/meetings/{quote(ref_meeting_id, safe='')}"
                if ref_meeting_id
                else "/management/meetings?tab=budget"
            )
            items.append({
                "id": inbox_id,
                "item_id": item_id,
                "inbox_id": inbox_id,
                "kind": "meeting_refusal",
                "inboxType": "meeting",
                "inbox_type": "meeting",
                "source_type": "meeting",
                "source_dataset": "consultation_meetings",
                "source_id": item_id,
                "meeting_id": ref_meeting_id,
                "meeting_type": m_type,
                "persona_id": persona_id,
                "title": f"Due meeting {m_type} refused: insufficient participants",
                "summary": f"Due meeting {m_type} for {persona_id or 'cross-persona'} was refused (insufficient_participants).",
                "status": "pending",
                "action_state": "pending",
                "reason": "insufficient_participants",
                "blocking_reasons": ["insufficient_participants"],
                "priority": "medium",
                "risk_level": "medium",
                "required_role": "operator",
                "can_decide": True,
                "can_proceed": False,
                "created_at": at,
                "updated_at": at,
                "href": href,
                "route": href,
                "detail_href": href,
                "links": {
                    "manageHref": href,
                    "primaryObjectHref": href,
                    "meeting": href,
                },
            })

    # 3. Proposals waiting for an operator
    for prop in proposals:
        if not isinstance(prop, Mapping):
            continue
        if not _proposal_waiting_for_operator(prop):
            continue
        proposal_id = str(prop.get("proposal_id") or prop.get("id") or "").strip()
        if not proposal_id:
            continue
        meeting_id = str(prop.get("meeting_id") or "").strip() or None
        sponsor = prop.get("sponsor_persona_id")
        p_kind = str(prop.get("kind") or "meeting_proposal").strip()
        shaped_prop = _shape_proposal_item(prop, default_meeting_id=meeting_id)
        downstream = shaped_prop.get("downstream") or {}
        created_at = str(prop.get("created_at") or snapshot_at)
        href = (
            f"/management/meetings/{quote(meeting_id, safe='')}"
            if meeting_id
            else "/management/meetings?tab=proposals"
        )
        inbox_id = f"meeting_proposal:{proposal_id}"
        items.append({
            "id": inbox_id,
            "item_id": proposal_id,
            "inbox_id": inbox_id,
            "kind": "meeting_proposal",
            "inboxType": "meeting",
            "inbox_type": "meeting",
            "source_type": "meeting",
            "source_dataset": "consultation_meetings",
            "source_id": proposal_id,
            "proposal_id": proposal_id,
            "proposal_kind": p_kind,
            "meeting_id": meeting_id,
            "persona_id": sponsor,
            "sponsor_persona_id": sponsor,
            "downstream": downstream,
            "title": f"Meeting proposal {proposal_id} ({p_kind}) waiting for operator",
            "summary": f"Proposal {proposal_id} from meeting {meeting_id or 'unknown'} requires operator review.",
            "status": "pending",
            "action_state": "pending",
            "reason": "proposal_waiting_for_operator",
            "blocking_reasons": ["proposal_waiting_for_operator"],
            "priority": "high",
            "risk_level": "medium",
            "required_role": "operator",
            "can_decide": True,
            "can_proceed": False,
            "created_at": created_at,
            "updated_at": created_at,
            "href": href,
            "route": href,
            "detail_href": href,
            "links": {
                "manageHref": href,
                "primaryObjectHref": href,
                "meeting": href,
                **({"downstream": downstream["href"]} if downstream.get("href") else {}),
            },
        })

    names = current_resolver()
    for item in items:
        names.annotate(
            item,
            persona_keys=("persona_id", "sponsor_persona_id"),
            strategy_keys=(),
        )
    return items


def _action_is_overdue(due_at: Any, snapshot_at: str) -> Optional[bool]:
    if not due_at:
        return None
    try:
        due = datetime.fromisoformat(str(due_at).replace("Z", "+00:00"))
        now = datetime.fromisoformat(snapshot_at.replace("Z", "+00:00"))
        if due.tzinfo is None or now.tzinfo is None:
            return None
        return due.astimezone(timezone.utc) < now.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def _can_respond_to_human_ticket(ticket: Mapping[str, Any], identity: Any) -> bool:
    """UI hint for the existing PATCH, including Research's narrower actor rules.

    This never authorizes a write: Research rechecks actor, tenant, state,
    revision and evidence on every command. Missing caller/state stays false.
    """
    from fastapi import HTTPException
    from services.control_plane.bff.auth.policy import require_operator_role

    actor = getattr(identity, "operator_id", None)
    roles = getattr(identity, "roles", None)
    if not actor or not roles:
        return False
    try:
        require_operator_role(identity)  # Same BFF gate as original ticket PATCH.
    except HTTPException:
        return False
    action = ticket.get("meeting_action")
    if not isinstance(action, Mapping) or action.get("assignee_kind") not in {"human", "persona"}:
        return False
    privileged = bool(set(roles) & {"operator", "admin"})
    state = ticket.get("action_state")
    if action.get("assignee_kind") == "human" and state in {"open", "in_progress", "returned"}:
        return privileged or actor == ticket.get("owner")
    if state == "waiting_for_input":
        return privileged or (actor == ticket.get("required_actor")
                              and bool(set(roles) & {"operator", "approver", "human"}))
    return False


def _human_input_ticket_items(page: Mapping[str, Any], *, tenant_id: str, snapshot_at: str,
                             identity: Any = None) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for ticket in page.get("data") or []:
        if not isinstance(ticket, Mapping) or ticket.get("tenant_id") != tenant_id:
            continue
        action = ticket.get("meeting_action")
        if not isinstance(action, Mapping):
            continue
        state = ticket.get("action_state")
        direct = action.get("assignee_kind") == "human" and state in {"open", "in_progress", "returned"}
        if not direct and state != "waiting_for_input":
            continue
        tid = str(ticket.get("ticket_id") or "")
        meeting_id = str(action.get("meeting_id") or "")
        if not tid or not meeting_id or tid in seen:
            continue
        seen.add(tid)
        href = f"/management/meetings/{quote(meeting_id, safe='')}?action={quote(tid, safe='')}"
        request = ticket.get("input_request") or {}
        review = ticket.get("review_decision") or {}
        # The chair's human-only requirement is stored by Research in the
        # existing description and included in its authorized human page.
        # A deliverable alone does not explain why human help is required.
        requirement = ticket.get("description") if direct else None
        requirement = (requirement.strip() or None) if isinstance(requirement, str) else None
        if direct:
            reason = ((review.get("reason") if state == "returned" else None)
                      or requirement or "Human-specific requirement was not recorded.")
        else:
            reason = request.get("reason")
        items.append({
            "id": f"meeting_action:{tid}", "inbox_id": f"meeting_action:{tid}", "item_id": tid,
            "kind": "meeting_action", "inboxType": "meeting", "inbox_type": "meeting",
            "source_type": "meeting", "source_dataset": "research_tickets", "source_id": tid,
            "action_id": tid, "ticket_id": tid, "meeting_id": meeting_id,
            "title": ticket.get("title") or action.get("deliverable"),
            "summary": reason, "reason": reason,
            "human_requirement": requirement,
            "requested_material": action.get("deliverable"),
            "acceptance_criterion": action.get("acceptance_criterion"),
            "owner": ticket.get("owner"), "assignee": ticket.get("assignee") or ticket.get("owner"),
            "assignee_kind": action.get("assignee_kind"),
            "response_action": "submit" if direct else "provide_input",
            "can_respond": _can_respond_to_human_ticket(ticket, identity),
            "resumes_with": ticket.get("reviewer_id") if direct else ticket.get("owner"),
            "reviewer_id": ticket.get("reviewer_id"), "review_decision": review,
            "evidence_refs": ticket.get("evidence_refs") or [],
            "required_actor": ticket.get("required_actor"), "input_request": request,
            "status": ticket.get("action_state"), "action_state": "pending",
            "owner_status": ticket.get("status"), "revision": ticket.get("revision"),
            "due_at": action.get("due_at"), "next_review": action.get("next_review"),
            "overdue": _action_is_overdue(action.get("due_at"), snapshot_at),
            "created_at": ticket.get("created_at"), "updated_at": ticket.get("updated_at"),
            "priority": ticket.get("priority") or "medium", "risk_level": "medium",
            "can_decide": False, "can_proceed": False,
            "href": href, "route": href, "detail_href": href,
            "links": {"meeting": href, "manageHref": href, "primaryObjectHref": href,
                      "ticket": f"/api/v1/research/tickets/{quote(tid, safe='')}"},
        })
    return items


@contextmanager
def _inbox_owner_budget():
    # Both owners inherit this one absolute deadline. Parallel reads can use
    # the former two 40% phases together, leaving 20% for inbox projection.
    from services.control_plane.bff.governance.service import human_inbox_surface_timeout_seconds
    cap = human_inbox_surface_timeout_seconds()
    started = time.monotonic()
    deadline = started + cap * 0.8
    # Split the remaining allowance between projection and snapshot/assembly.
    projection_deadline = started + cap * 0.9
    parent_deadline = management_read_deadline.get()
    if parent_deadline is not None:
        deadline = min(deadline, parent_deadline)
        projection_deadline = min(projection_deadline, parent_deadline)
    token = management_read_deadline.set(deadline)
    try:
        yield projection_deadline
    finally:
        management_read_deadline.reset(token)


def _submit_inbox_work(executor, slots, work):
    if not slots.acquire(blocking=False):
        return None
    try:
        future = submit_owner_read(executor, work)
    except BaseException:
        slots.release()
        raise
    future.add_done_callback(lambda _: slots.release())
    return future


def _read_inbox_consultation(tenant_id: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Read independent collections concurrently under one owner deadline.

    Each worker has its own client (whose socket timeout is mutable) and a
    copied request context. Late results cannot mutate the returned snapshot.
    """
    def read(name: str) -> Any:
        client = MeetingsOwnerClient(tenant_id=tenant_id, actor_id="human-inbox")
        result = (client.list_meetings(limit=100) if name == "list_meetings"
                  else getattr(client, name)())
        if remaining_management_read_budget() <= 0:
            raise TimeoutError("consultation read deadline exceeded")
        return result

    results: Dict[str, Any] = {}
    reads: Dict[str, Any] = {}
    futures: Dict[str, Any] = {}
    for name in ("list_meetings", "list_proposals", "get_catalogue"):
        if remaining_management_read_budget() <= 0:
            reads[name] = {"status": "unavailable", "reason": f"read_timeout:{name}"}
            continue
        future = _submit_inbox_work(
            _INBOX_CONSULTATION_EXECUTOR, _INBOX_CONSULTATION_SLOTS, lambda name=name: read(name),
        )
        if future is None:
            reads[name] = {"status": "unavailable", "reason": f"owner_read_capacity_exhausted:{name}"}
            continue
        futures[name] = future
    if futures:
        done, _ = wait(futures.values(), timeout=remaining_management_read_budget())
    else:
        done = set()
    for name, future in futures.items():
        reason = None
        status = "unavailable"
        if future not in done:
            future.cancel()
            reason = f"read_timeout:{name}"
        else:
            try:
                results[name] = future.result()
            except (TimeoutError, MeetingsOwnerUnavailableError, MeetingsOwnerValidationError,
                    MeetingsOwnerNotFoundError) as exc:
                # The shared HTTP client wraps socket/URL timeouts twice. Keep
                # that transport distinction local to the inbox read surface.
                cause: Optional[BaseException] = exc
                timed_out = False
                while cause is not None:
                    if isinstance(cause, TimeoutError) or getattr(cause, "reason", None) == "read_timeout":
                        timed_out = True
                        break
                    if isinstance(cause, urllib.error.URLError) and isinstance(cause.reason, TimeoutError):
                        timed_out = True
                        break
                    cause = cause.__cause__
                reason = (f"read_timeout:{name}" if timed_out else
                          f"{exc.reason}:{name}")
                if getattr(exc, "status_code", None) in (401, 403):
                    status = "denied"
        reads[name] = {"status": status if reason else "ok", "reason": reason}

    failures = [row["reason"] for row in reads.values() if row["reason"]]
    denied = any(row["status"] == "denied" for row in reads.values())
    if denied:
        results.clear()
    next_cursor = (results.get("list_meetings") or {}).get("next_cursor")
    if next_cursor:
        failures.append("owner_page_has_more")
    return results, {
        "status": ("denied" if denied else "degraded" if failures and results else
                   "unavailable" if failures else "ok"),
        "reason": ";".join(failures) or None,
        "next_cursor": next_cursor,
        "reads": reads,
    }


def _submit_inbox_consultation_projection(results, snapshot_at, deadline):
    """Bound projection (including persona resolution) independently of Research."""
    def project():
        rows = project_human_inbox_meeting_items(
            snapshot_at=snapshot_at,
            meetings=(results.get("list_meetings") or {}).get("items") or [],
            proposals=(results.get("list_proposals") or {}).get("items") or [],
            catalogue=results.get("get_catalogue") or {},
        )
        if remaining_management_read_budget() <= 0:
            raise TimeoutError("Consultation projection deadline exceeded")
        return rows

    token = management_read_deadline.set(deadline)
    try:
        return _submit_inbox_work(_INBOX_CONSULTATION_EXECUTOR, _INBOX_CONSULTATION_SLOTS, project)
    finally:
        management_read_deadline.reset(token)


def read_human_inbox_meeting_items(
    snapshot_at: str,
    *,
    store: Any = None,
    tenant_id: Optional[str] = None,
    identity: Any = None,
    research_only: bool = False,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Contributor reader for ManagementService.get_human_inbox."""
    if not research_only and hasattr(store, "list_meetings"):
        meetings = list(store.list_meetings() or [])
        proposals = list(store.list_meeting_proposals() or []) if hasattr(store, "list_meeting_proposals") else []
        catalogue = store.get_meetings_catalogue() if hasattr(store, "get_meetings_catalogue") else {}
        items = project_human_inbox_meeting_items(
            snapshot_at=snapshot_at,
            meetings=meetings,
            proposals=proposals,
            catalogue=catalogue if isinstance(catalogue, Mapping) else {},
        )
        return items, {"status": "ok", "source": "consultation", "snapshot_at": snapshot_at}

    eff_tenant = _inbox_tenant(tenant_id)
    from services.control_plane.bff.research.client import ResearchServiceClient, ResearchCommandError, resolve_orchestrator_base_url

    # Resolve from the authenticated caller, never the contributor service actor.
    research_configured = bool(resolve_orchestrator_base_url())
    surfaces: Dict[str, Any] = {}
    items: List[Dict[str, Any]] = []
    projected = {}
    research_read = threading.Event()
    with _inbox_owner_budget() as projection_deadline:
        def read_research():
            page = ResearchServiceClient().list_research_ticket_page(human_actionable=True, page_size=100)
            if remaining_management_read_budget() <= 0:
                raise TimeoutError("Research owner read deadline exceeded")
            # Keep the admitted slot through projection. A ready page must not
            # have to compete for capacity again after the other owner returns.
            research_read.set()
            rows = _human_input_ticket_items(
                page, tenant_id=eff_tenant, snapshot_at=snapshot_at, identity=identity,
            )
            if time.monotonic() >= projection_deadline:
                raise TimeoutError("Research projection deadline exceeded")
            return rows, page["page_info"]

        research_future = None
        if not research_configured:
            surfaces["research"] = {"status": "unavailable", "reason": "research_owner_unconfigured"}
        elif remaining_management_read_budget() <= 0:
            surfaces["research"] = {"status": "unavailable", "reason": "read_timeout:list_research_ticket_page"}
        else:
            research_future = _submit_inbox_work(_INBOX_RESEARCH_EXECUTOR, _INBOX_RESEARCH_SLOTS, read_research)
            if research_future is None:
                surfaces["research"] = {"status": "unavailable", "reason": "owner_read_capacity_exhausted:list_research_ticket_page"}

        consultation_future = None
        if not research_only:
            results, surfaces["consultation"] = _read_inbox_consultation(eff_tenant)
            if results:
                consultation_future = _submit_inbox_consultation_projection(results, snapshot_at, projection_deadline)
                if consultation_future is None:
                    surfaces["consultation"].update(
                        status="unavailable", reason="owner_read_capacity_exhausted:project_human_inbox_meeting_items",
                    )

        if research_future is not None:
            try:
                done, _ = wait((research_future,), timeout=remaining_management_read_budget())
                if not done and not research_read.is_set():
                    raise TimeoutError("Research owner read deadline exceeded")
                projected["research"], page_info = research_future.result(
                    timeout=max(0.0, projection_deadline - time.monotonic()),
                )
                surfaces["research"] = {
                    "status": "degraded" if page_info.get("next_page_token") else "ok",
                    "reason": "owner_page_has_more" if page_info.get("next_page_token") else None,
                    "page_info": page_info,
                    "href": "/api/v1/research/tickets?meeting_linked=true&human_actionable=true&page_size=100"}
            except ResearchCommandError as exc:
                surfaces["research"] = {"status": "denied" if exc.status_code in (401, 403) else "unavailable",
                                        "reason": str(exc), "status_code": exc.status_code}
            except TimeoutError:
                research_future.cancel()
                phase = "human_input_ticket_items" if research_read.is_set() else "list_research_ticket_page"
                surfaces["research"] = {"status": "unavailable", "reason": f"read_timeout:{phase}"}
            except Exception:
                phase = "projection_error:human_input_ticket_items" if research_read.is_set() else "read_error:list_research_ticket_page"
                surfaces["research"] = {"status": "unavailable", "reason": phase}

        if consultation_future is not None:
            try:
                projected["consultation"] = consultation_future.result(
                    timeout=max(0.0, projection_deadline - time.monotonic()),
                )
            except TimeoutError:
                consultation_future.cancel()
                surfaces["consultation"].update(
                    status="unavailable", reason="read_timeout:project_human_inbox_meeting_items",
                )
            except Exception:
                surfaces["consultation"].update(
                    status="unavailable", reason="projection_error:project_human_inbox_meeting_items",
                )

    # Workers never publish snapshots. A late projection cannot overwrite a
    # newer success, repopulate a denied scope or mutate the returned rows.
    for owner in _inbox_meeting_owners(research_only):
        rows, surfaces[owner] = _inbox_owner_last_good(
            owner, eff_tenant, identity, projected.get(owner, []), surfaces[owner],
        )
        items.extend(rows)
    return items, _inbox_meetings_surface(snapshot_at, surfaces)


# ---- Persona gate panels in the Management meetings center -------------------------

GATE_PANEL_SESSION_CLASS = "gate_panel"
_GATE_PANEL_TERMINAL_STATUSES = frozenset({
    "published", "completed", "closed", "cancelled", "canceled", "rejected",
    "dead_lettered", "failed", "expired",
})


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _gate_panel_meta(request: Mapping[str, Any]) -> Dict[str, Any]:
    metadata = request.get("metadata") if isinstance(request.get("metadata"), Mapping) else {}
    panel = metadata.get("panel") if isinstance(metadata.get("panel"), Mapping) else {}
    return dict(panel)


def gate_panel_conclusion(
    request: Mapping[str, Any],
    transcript: Optional[Mapping[str, Any]],
    *,
    names: Any = None,
) -> Dict[str, Any]:
    """Each reviewer's recommendation and the gate decision, from the owner transcript."""
    panel = _gate_panel_meta(request)
    roles = {
        _text(p.get("persona_id")): _text(p.get("role"))
        for p in panel.get("participants") or []
        if isinstance(p, Mapping) and _text(p.get("persona_id"))
    }
    reviewers: Dict[str, Dict[str, Any]] = {}
    gate: Dict[str, Any] = {}
    events = transcript.get("events") if isinstance(transcript, Mapping) else None
    for event in events or []:
        if not isinstance(event, Mapping):
            continue
        actor = event.get("actor") if isinstance(event.get("actor"), Mapping) else {}
        content = event.get("content") if isinstance(event.get("content"), Mapping) else {}
        if event.get("event_type") == "panel_synthesis" and isinstance(content.get("gate"), Mapping):
            gate = dict(content["gate"])
            continue
        if actor.get("actor_type") == "persona" and event.get("event_type") != "panel_contribution_rejected":
            pid = _text(actor.get("actor_id") or content.get("persona_id"))
            if pid and content.get("recommendation") is not None:
                reviewers[pid] = {
                    "persona_id": pid,
                    "role": _text(content.get("role")) or roles.get(pid) or None,
                    "recommendation": content.get("recommendation"),
                }
    for pid, role in roles.items():
        reviewers.setdefault(pid, {"persona_id": pid, "role": role or None, "recommendation": None})
    rows = list(reviewers.values())
    for row in rows:
        if names is not None:
            name, missing = names.persona(row["persona_id"])
            row["persona_display_name"] = name
            if missing:
                row["persona_name_missing"] = True
    gate_decision = _text(gate.get("outcome")) or None
    return {
        "gate_decision": gate_decision,
        "operator_decision_required": bool(gate.get("operator_decision_required"))
        if gate else None,
        "vetoed_by": gate.get("vetoed_by") if gate else None,
        "reasons": [r for r in gate.get("reasons") or [] if isinstance(r, str)] if gate else [],
        "reviewers": rows,
        "status": "ok" if gate_decision else "pending",
        "reason": None if gate_decision else (
            "no_panel_transcript" if transcript is None else "gate_decision_not_recorded"
        ),
    }


def gate_panel_title(request: Mapping[str, Any], conclusion: Mapping[str, Any], *, names: Any = None) -> str:
    """``<persona> pool v<version>: <reviewer recommendations> -> <gate decision>``."""
    panel = _gate_panel_meta(request)
    gated = panel.get("gated_decision") if isinstance(panel.get("gated_decision"), Mapping) else {}
    persona_id = _text(request.get("from_persona_id") or panel.get("initiator_persona_id"))
    persona = persona_id
    if names is not None and persona_id:
        persona = names.persona(persona_id)[0]
    decision_type = _text(gated.get("type") or request.get("target_type")).replace("_", " ")
    version = _text(gated.get("target_version"))
    target = " ".join(x for x in (persona, f"pool v{version}" if version else "", decision_type) if x)
    recommendations = ", ".join(
        f"{_text(r.get('persona_display_name') or r.get('persona_id'))} {r['recommendation']}"
        for r in conclusion.get("reviewers") or []
        if r.get("recommendation") is not None
    )
    outcome = _text(conclusion.get("gate_decision")) or "pending"
    return f"{target}: {recommendations} -> {outcome}" if recommendations else f"{target}: {outcome}"


def shape_gate_panel_item(
    request: Mapping[str, Any],
    transcript: Optional[Mapping[str, Any]],
    *,
    names: Any = None,
) -> Dict[str, Any]:
    """One persona gate panel as a Management meetings list row."""
    from services.control_plane.bff.agora.committee.owner import project_panel_rounds

    request_id = _text(request.get("request_id"))
    panel = _gate_panel_meta(request)
    gated = panel.get("gated_decision") if isinstance(panel.get("gated_decision"), Mapping) else {}
    conclusion = gate_panel_conclusion(request, transcript, names=names)
    rounds = project_panel_rounds(transcript)
    participants = [
        {"persona_id": r["persona_id"], "role": r.get("role"), "origin": "institutional"}
        for r in conclusion["reviewers"]
    ]
    status = _text(request.get("status")) or "submitted"
    completed_at = request.get("completed_at")
    return {
        "id": request_id,
        "meeting_id": request_id,
        "session_id": request_id,
        "request_id": request_id,
        "session_class": GATE_PANEL_SESSION_CLASS,
        "consultation_type": "persona_panel",
        "meeting_type": GATE_PANEL_SESSION_CLASS,
        "title": gate_panel_title(request, conclusion, names=names),
        "topic": request.get("task"),
        "status": status,
        "effective_status": status,
        "outcome": conclusion["gate_decision"],
        "conclusion": conclusion,
        "gated_decision": {
            "type": gated.get("type") or request.get("target_type"),
            "id": gated.get("id") or request.get("target_id"),
            "target_version": gated.get("target_version"),
        },
        "policy_id": panel.get("policy_id") or request.get("policy_id"),
        "subject_persona_id": request.get("from_persona_id") or panel.get("initiator_persona_id"),
        "chair_persona_id": None,
        "participants": participants,
        "participant_count": len(participants),
        "has_agora_participants": False,
        "has_private_servant": False,
        "round": 1,
        "rounds": rounds,
        "evidence_refs": [r for r in request.get("evidence_refs") or [] if isinstance(r, str)],
        "created_at": request.get("created_at"),
        "completed_at": completed_at,
        "closed_at": completed_at,
        "href": f"/management/meetings/{quote(request_id, safe='')}" if request_id else None,
        "environment_ceiling": "paper",
        "execution_authority": "none",
    }


def gate_panel_matches(
    item: Mapping[str, Any],
    *,
    status: Optional[str],
    meeting_type: Optional[str],
    persona_id: Optional[str],
) -> bool:
    if meeting_type and _text(meeting_type).lower() not in {"gate_panel", "persona_panel"}:
        return False
    if persona_id and persona_id != item.get("subject_persona_id") and not any(
        p.get("persona_id") == persona_id for p in item.get("participants") or []
    ):
        return False
    if status:
        st = _text(status).lower()
        current = _text(item.get("status")).lower()
        if st in {"open", "upcoming"}:
            return current not in _GATE_PANEL_TERMINAL_STATUSES
        if st in {"closed", "completed", "history"}:
            return current in _GATE_PANEL_TERMINAL_STATUSES or bool(item.get("completed_at"))
        return st in {current, _text(item.get("outcome")).lower()}
    return True


def shape_gate_panel_detail(
    request: Mapping[str, Any],
    transcript: Optional[Mapping[str, Any]],
    memos: Sequence[Mapping[str, Any]],
    *,
    tenant_id: str,
    snapshot_at: str,
    names: Any = None,
) -> Dict[str, Any]:
    """One persona gate panel with its positions, memo and the existing case-file view."""
    from services.control_plane.bff.agora.committee.owner import project_panel, project_panel_rounds, unavailable_case

    request_id = _text(request.get("request_id"))
    item = shape_gate_panel_item(request, transcript, names=names)
    case_file_view = (
        project_panel(transcript, request_id=request_id, tenant_id=tenant_id)
        if transcript is not None
        else unavailable_case("no_panel_transcript")
    )
    rounds = project_panel_rounds(transcript, case_file_view=case_file_view)
    memo_rows = [_strip_private_fields(dict(m)) or {} for m in memos]
    summary = next((m for m in memo_rows if m.get("memo_type") == "committee_summary"), None)
    detail = {
        **item,
        "rounds": rounds,
        "positions": rounds[0]["positions"] if rounds else [],
        "memo": summary or (memo_rows[0] if memo_rows else None),
        "memos": memo_rows,
        "case_file_view": case_file_view,
    }
    return {
        "status": "ok",
        "owner": "consultation",
        "reason": None,
        "fallback_used": False,
        **detail,
        "data": {"status": "ok", "source": "consultation", **detail},
        "meta": {
            "snapshot_at": snapshot_at,
            "status": "ok",
            "source": "consultation",
            "surfaces": {
                "meeting_detail": {"status": "ok", "source": "consultation", "snapshot_at": snapshot_at},
            },
        },
    }
