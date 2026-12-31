"""Management domain service and read model operations.

Consolidates all business logic, aggregations, data adapters, and read model projections
for the Management System domain:
- Shell summary & session counts
- Operator home & overview cards
- Operator health status & secondary control path guidance
- Cockpit aggregate & KPIs
- Trading pulse & rankings
- Loop throughput metrics
- Risk radar indicators
- Incident timeline
- Human inbox & item details
- HIQ backlog
- Evidence explorer
- Operations read model
- Degraded control guidance
- Composed read models (formula jobs, activity audit, paper telemetry, postmortems)
"""
from __future__ import annotations

from services.control_plane.bff.core.owner_reads import read_model_snapshot

import hashlib
import inspect
import json
import logging
import math
import os
import re
import threading
import time
import uuid
import weakref
from contextvars import ContextVar, copy_context
from copy import deepcopy
from functools import partial
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union

try:
    from fastapi import HTTPException
except ImportError:
    class HTTPException(Exception):  # type: ignore[no-redef]
        def __init__(self, status_code: int, detail: Any = None) -> None:
            super().__init__(f"HTTP {status_code}: {detail}")
            self.status_code = status_code
            self.detail = detail

from services.control_plane.bff.operations_read_model import (
        DataConfidence,
        SourceState,
        SourceStatus,
        SourceDiagnostic,
        OperationsIdentity,
        OperationsPerformance,
        OperationsReadModelEntry,
        OperationsReadModelEnvelope,
        sanitize_metric as ops_read_model_sanitize_metric,
        build_operations_identity,
        classify_confidence,
        dedupe_ids,
        diagnostic as ops_read_model_diagnostic,
)

from pathlib import Path

from services.control_plane.bff.models import (
    EVIDENCE_CAPABILITY_MAP,
    SOURCE_TYPE_TO_EVIDENCE_KIND,
    ErrorCode,
    EvidenceKind,
    OperatorIdentity,
    RedactedEvidenceRef,
    fail_closed_redacted_refs,
    redact_evidence_refs,
)
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, TimeoutError as _FuturesTimeoutError, wait as _futures_wait
from services.control_plane.bff.core.owner_reads import (
    ReadSnapshots,
    authorization,
    cached_owner_call,
    capture_narrow_port_unavailable,
    cockpit_read_reuse,
    management_read_deadline,
    referenced_personas_only,
    remaining_management_read_budget,
    request_read_scope,
    reusable_read_snapshot,
    selected_tenant,
    shared_persona_directory_list,
    verified_caller_tenant,
    submit_owner_read,
)
from services.control_plane.bff.governance.human_inbox import (
    _build_persona_readiness_items,
    _human_inbox_cockpit_embed_item,
    _human_inbox_filter_items,
    _human_inbox_persona_blocking_reasons,
    _human_inbox_project_items,
    _human_inbox_summary,
    _management_prune_camel_aliases,
    compact_cockpit_human_inbox_embed,
    read_decidable_governance_review_queue_items,
    read_open_incidents,
    read_pending_approval_queue_items,
)
from services.control_plane.bff.governance.service import human_inbox_surface_timeout_seconds
from services.control_plane.bff.management_read_models.cockpit_read_model import (
    BUILD_DEADLINE_SECONDS,
    COCKPIT_READ_MODEL,
    SECTION_SURFACES,
    cockpit_key,
    section_failure,
    unavailable_section,
)
from services.control_plane.bff.management_read_models.models import ManagementObservation
from services.control_plane.bff.management_read_models.trading_performance import (
    _ISO_CURRENCY_PLACEHOLDERS,
    _telemetry_is_explicitly_stale,
    admit_trading_scope,
    binding_id_of,
    extract_incident_ids_and_component,
    raw_last_fill_at,
    runtime_id_of,
    trading_scope_bindings,
    build_cockpit_attention,
    extract_binding_ledger_performance,
    normalize_iso_currency as _normalize_iso_currency,
    normalize_trading_stage,
    resolve_ledger_pnl_currency as _resolve_ledger_pnl_currency,
    taiwan_session_state,
)
from services.control_plane.bff.ports.persona_training import OwnerReadUnconfiguredError
from services.control_plane.bff.persona_paper_enrollment import is_probe_or_test_persona
from services.control_plane.persona.persona_policy_resolver import non_trading_identity_source
from services.execution.lean_runtime.performance_telemetry import is_portfolio_mark_fresh
from services.execution.market_snapshot_admission import TAIPEI_TZ
from services.control_plane.bff.core.display_names import _persona_label


def _default_bff_error(
    status_code: int,
    code: str,
    message: str,
    reason: Optional[str] = None,
    precondition_failed: Optional[str] = None,
    suggestion: Optional[str] = None,
    details_extra: Optional[Dict[str, Any]] = None,
) -> HTTPException:
    detail: Dict[str, Any] = {
        "error": {
            "code": code,
            "message": message,
            "reason": reason or message,
            "status_code": status_code,
        }
    }
    if precondition_failed:
        detail["error"]["details"] = {"precondition_failed": precondition_failed}
    if suggestion:
        detail["error"]["suggestion"] = suggestion
    if details_extra:
        detail["error"].setdefault("details", {}).update(details_extra)
    return HTTPException(status_code=status_code, detail=detail)


class ManagementValidationError(ValueError):
    def __init__(
        self,
        message: str,
        reason: Optional[str] = None,
        field: Optional[str] = None,
        status_code: int = 400,
        code: Optional[str] = None,
        details_extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.reason = reason or message
        self.field = field
        self.status_code = status_code
        self.code = code or ("VALIDATION_FAILED" if status_code in (400, 422) else ("FORBIDDEN" if status_code == 403 else ("IDEMPOTENCY_CONFLICT" if status_code == 409 else "INTERNAL_ERROR")))
        self.details_extra = details_extra

log = logging.getLogger(__name__)

_HUMAN_INBOX_READ_SLOT_COUNT = 4
_HUMAN_INBOX_READ_SLOTS = threading.BoundedSemaphore(_HUMAN_INBOX_READ_SLOT_COUNT)
_HUMAN_INBOX_READ_EXECUTOR = ThreadPoolExecutor(
    max_workers=_HUMAN_INBOX_READ_SLOT_COUNT,
    thread_name_prefix="bff-human-inbox-read",
)
# The one mechanism that bounds Human Inbox contributors: each contributor runs
# here concurrently and ManagementService.get_human_inbox waits for them within
# human_inbox_surface_timeout_seconds.
_HUMAN_INBOX_CONTRIBUTOR_EXECUTOR = ThreadPoolExecutor(
    max_workers=8,
    thread_name_prefix="mgmt_human_inbox_contributor",
)
_HEALTH_OWNER_READ_EXECUTOR = ThreadPoolExecutor(
    max_workers=16,
    thread_name_prefix="bff-health-owner-read",
)
# Composite sections may submit and join leaf reads in the owner pool. Keep
# them out of that pool: eight concurrent cockpits can start all five independent
# sections without occupying any of the 16 leaf-owner workers. Threads are lazy,
# process-wide, and capped; no per-request executor or background polling.
_COCKPIT_SECTION_EXECUTOR = ThreadPoolExecutor(
    max_workers=40,
    thread_name_prefix="bff-cockpit-section",
)
_MANAGEMENT_STORE_OVERRIDE: ContextVar[Optional[Any]] = ContextVar(
    "bff_management_store_override", default=None
)


def _attention_persona_bindings(
    all_bindings: List[Dict[str, Any]], incidents: List[Dict[str, Any]],
) -> List[Mapping[str, Any]]:
    """Bindings whose personas the attention section names: trading bindings plus the
    (possibly retired) bindings that its open incidents point at."""
    by_binding = {str(binding_id_of(b)): b for b in all_bindings if binding_id_of(b)}
    by_runtime = {str(runtime_id_of(b)): b for b in all_bindings if runtime_id_of(b)}
    chosen = {id(b): b for b in trading_scope_bindings(all_bindings)}
    for incident in incidents or []:
        if not isinstance(incident, dict):
            continue
        persona_id, binding_id, runtime_id, _ = extract_incident_ids_and_component(incident)
        match = by_binding.get(binding_id or "") or by_runtime.get(runtime_id or "")
        if match is None and persona_id:
            match = next((b for b in all_bindings if str(b.get("persona_id") or "") == persona_id), None)
        if match is not None:
            chosen.setdefault(id(match), match)
    return list(chosen.values())


def _cockpit_shared_runtime_bindings(store: Any) -> List[Dict[str, Any]]:
    """Request-local single-flight reuse of store.list_runtime_bindings() for read-only cockpit sections.

    Key is intentionally outside core/owner_reads.py's cross-request reusable set
    so it never retains stale snapshots across requests. An unavailable narrow
    RuntimePort read is never cached or returned as an empty binding roster.
    """
    with capture_narrow_port_unavailable() as unavailable:
        raw = cached_owner_call(
            ("cockpit_req_runtime_bindings", id(store), selected_tenant.get()),
            lambda: store.list_runtime_bindings() or [],
        )
    if unavailable:
        first_err = next((err for _, err in unavailable if err is not None), None)
        raise first_err or RuntimeError("runtime bindings owner unavailable")
    return raw if isinstance(raw, list) else list(raw or [])


def _cockpit_shared_telemetry_summaries(store: Any) -> Any:
    """Request-local single-flight reuse of store.list_telemetry_summaries() for read-only cockpit sections.

    Key is intentionally outside core/owner_reads.py's cross-request reusable set
    so every request still reads fresh telemetry summaries from the owner
    (preserving BFF-PULSE-SNAPSHOT-TELEMETRY-FRESH-20261130).
    """
    return cached_owner_call(
        ("cockpit_req_telemetry_summaries", id(store), selected_tenant.get()),
        lambda: stamp_owner_response(store.list_telemetry_summaries()),
    )


def _shared_fleet_cycle_health(
    read_store: Any,
    tenant_id: str,
    persona_ids: Sequence[str],
) -> Dict[str, Dict[str, Any]]:
    """Bounded in-memory single-flight coalescing for fleet daily-cycle health reads.

    Avoids duplicate multi-MB OODA packet store reads across concurrent
    cockpit (today) and persona-fleet requests. Failed owner reads are never
    retained in the snapshot pool.
    """
    from services.control_plane.bff.personas.cycle_views import (
        read_fleet_cycle_health,
        unavailable_health,
    )

    clean_ids = [str(pid or "").strip() for pid in persona_ids if str(pid or "").strip()]
    if not clean_ids:
        return {}
    if read_store is None or not cockpit_read_reuse.get() or not authorization.get():
        return read_fleet_cycle_health(read_store, tenant_id, clean_ids)
    try:
        store_ref = weakref.ref(read_store)
    except TypeError:
        return read_fleet_cycle_health(read_store, tenant_id, clean_ids)
    sorted_ids = tuple(sorted(set(clean_ids)))

    def _load() -> Any:
        raw = read_fleet_cycle_health(read_store, tenant_id, list(sorted_ids))
        if raw and all(
            isinstance(v, dict) and v.get("failure_reason") == "cycle_owner_unavailable"
            for v in raw.values()
        ):
            return "unavailable"
        return raw

    result = reusable_read_snapshot(
        ("fleet_cycle_health", store_ref, str(tenant_id or "").strip(), sorted_ids),
        _load,
    )
    if result == "unavailable":
        return {pid: unavailable_health("cycle_owner_unavailable") for pid in clean_ids}
    return {
        pid: dict(result[pid]) if isinstance(result.get(pid), dict) else unavailable_health("no_valid_daily_cycle_packet")
        for pid in clean_ids
    }


class _OwnerList(list):
    received_at: str


class _OwnerDict(dict):
    received_at: str


def _owner_received_at() -> str:
    # Full precision: a whole-second clock would refuse a record written earlier in the same second.
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def stamp_owner_response(response: Any) -> Any:
    """Carry the moment an owner response was received along with its records.

    Call it on the value the owner just returned. Other values pass unchanged.
    """
    if isinstance(response, list):
        stamped: Any = _OwnerList(response)
    elif isinstance(response, dict):
        stamped = _OwnerDict(response)
    else:
        return response
    stamped.received_at = _owner_received_at()
    return stamped


class _HumanInboxContributorDegraded(Exception):
    """A contributor whose own bound tripped, carrying the real reason."""

    def __init__(self, key: str, reason: str) -> None:
        super().__init__(reason)
        self.key = key
        self.reason = reason


def _is_contributor_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, _FuturesTimeoutError)):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, BaseException) and reason is not exc and _is_contributor_timeout_error(reason):
        return True
    cause = getattr(exc, "__cause__", None) or getattr(exc, "__context__", None)
    if isinstance(cause, BaseException) and cause is not exc and _is_contributor_timeout_error(cause):
        return True
    return False


def _is_unpatched_port_method(store: Any, name: str) -> bool:
    raw = getattr(store, "_target", store)
    if raw is None or not hasattr(raw, "persona_capital_runtime"):
        return False
    if name in getattr(raw, "__dict__", {}):
        return False
    delegate = getattr(raw, "_active_delegate", None)
    if delegate is not None and delegate is not raw and name in getattr(delegate, "__dict__", {}):
        return False
    return hasattr(raw, name)


def _discard_late_management_read_result_sync(future: Any) -> None:
    if future.cancelled():
        return
    exc = future.exception()
    if exc is not None:
        log.warning(
            "bff.human_inbox_persona_readiness late worker-thread error after timeout budget: %r",
            exc,
        )


def _utc_now_rfc3339() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _snapshot_meta(snapshot_at: Optional[str] = None) -> Dict[str, Any]:
    now = snapshot_at or _utc_now_rfc3339()
    return {
        "snapshot_at": now,
        "version": "v1",
    }


def _page_slice(
    items: Sequence[Any],
    page_token: Optional[str],
    page_size: int,
) -> Tuple[List[Any], Optional[str]]:
    start = 0
    if page_token:
        try:
            start = int(page_token)
        except (TypeError, ValueError):
            start = 0
    page_items = list(items[start: start + page_size])
    next_token = str(start + page_size) if start + page_size < len(items) else None
    return page_items, next_token


def _as_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        f = float(val)
        return None if math.isnan(f) or math.isinf(f) else f
    except (TypeError, ValueError):
        return None


def _parse_time(val: Any) -> datetime:
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str) and val.strip():
        try:
            clean = val.strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(clean)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            pass
    return datetime.min.replace(tzinfo=timezone.utc)


def _aggregate_group_surface(
    group_name: str,
    surfaces: List[Dict[str, Any]],
    *,
    snapshot_at: Optional[str] = None,
    unavailable_message: Optional[str] = None,
    degraded_message: Optional[str] = None,
    contributor_names: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    now = snapshot_at or _utc_now_rfc3339()
    named = (
        [(name, surf) for name, surf in zip(contributor_names, surfaces) if isinstance(surf, dict)]
        if contributor_names is not None else None
    )
    valid_surfaces = [s for s in surfaces if isinstance(s, dict)]
    if not valid_surfaces:
        return {
            "status": "unavailable",
            "source": "missing",
            "message": unavailable_message or f"{group_name} aggregate unavailable.",
            "snapshot_at": now,
        }

    statuses = [s.get("status", "ok") for s in valid_surfaces]
    if all(st == "unavailable" for st in statuses):
        return {
            "status": "unavailable",
            "source": "missing",
            "message": unavailable_message or f"{group_name} aggregate unavailable.",
            "snapshot_at": now,
        }
    if any(st in ("degraded", "unavailable") for st in statuses):
        degraded_surface: Dict[str, Any] = {
            "status": "degraded",
            "source": "bff_composed",
            "message": degraded_message or f"One or more contributing surfaces for {group_name} are degraded.",
            "snapshot_at": now,
        }
        if named is not None:
            degraded_surface["degraded_contributors"] = _degraded_contributors(named)
        return degraded_surface
    return {
        "status": "ok",
        "source": "bff_composed",
        "snapshot_at": now,
    }


REASON_NOT_REPORTED = "reason_not_reported"

# Set only while the cockpit overview is built, so other callers' payloads stay byte-identical.
_NAME_DEGRADED_CONTRIBUTORS: ContextVar[bool] = ContextVar("name_degraded_contributors", default=False)


# The closed list a degraded cockpit contributor may name; BFF_API_CONTRACT.md shows the same list.
COCKPIT_CAUSE_CODES: Dict[str, Any] = {
    "contributors": (
        "runtime_bindings", "telemetry_summaries", "paper_runtime_monitoring_sessions",
        "paper_live_drift_reports", "trading_pulse_row_health", "today", "attention",
    ),
    "reasons": (
        "source_unavailable", "served_from_local_snapshot", "tenant_scope_unverified",
        "persona_directory_unavailable", "runtime_bindings_unavailable", "binding_identity_unverified",
        "telemetry_summary_missing", "monitoring_session_missing", "monitoring_session_ended",
        "drift_report_missing", "cycle_owner_unavailable", "cycle_owner_unconfigured",
        "operator_scope_unverified", REASON_NOT_REPORTED,
    ),
}


def _overview_contributor_names(names: Sequence[str]) -> Optional[Sequence[str]]:
    return names if _NAME_DEGRADED_CONTRIBUTORS.get() else None


def _leaf_contributor(name: str, surface: Dict[str, Any]) -> Dict[str, Any]:
    reason = surface.get("reason")
    leaf: Dict[str, Any] = {
        "surface": name,
        "status": surface.get("status"),
        "reason": reason if isinstance(reason, str) and reason.strip() else REASON_NOT_REPORTED,
    }
    members = surface.get("members")
    if isinstance(members, list) and members:
        leaf["members"] = [dict(m) for m in members if isinstance(m, dict)]
    return leaf


def _affected_members(rows: Sequence[Dict[str, Any]], reason_for: Any) -> List[Dict[str, Any]]:
    """The traders a cause hits: one entry per (persona, reason), in row order."""
    members: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        reasons = reason_for(row)
        for reason in ([reasons] if isinstance(reasons, str) else reasons or []):
            key = (str(row.get("persona_id") or ""), reason)
            if key in seen:
                continue
            seen.add(key)
            members.append({"persona_id": row.get("persona_id"), "persona_name": row.get("persona_name"),
                            "reason": reason})
    return members


def _name_cause(surface: Dict[str, Any], reason: str, members: Optional[List[Dict[str, Any]]] = None) -> None:
    """Overview path only: put the cause on a degraded surface as a code (and the traders it names)."""
    if not _NAME_DEGRADED_CONTRIBUTORS.get() or surface.get("status") not in ("degraded", "unavailable"):
        return
    surface["reason"] = reason
    if members:
        surface["members"] = members


def _row_health_reasons(row: Dict[str, Any]) -> List[str]:
    checks = _trading_pulse_row_health(row).get("checks")
    checks = checks if isinstance(checks, dict) else {}
    reasons: List[str] = []
    telemetry = checks.get("telemetry_summary") or {}
    if telemetry and telemetry.get("applies", True) and telemetry.get("status") != "ok":
        reasons.append("telemetry_summary_missing")
    monitoring = checks.get("paper_runtime_monitoring") or {}
    if monitoring and monitoring.get("applies", True) and monitoring.get("status") != "ok":
        reasons.append("monitoring_session_missing" if monitoring.get("status") == "unavailable"
                       else "monitoring_session_ended")
    return reasons


def _degraded_contributors(named: Sequence[Tuple[str, Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Name the lowest failing contributors; a nested aggregate hands over its own list instead of itself."""
    out: List[Dict[str, Any]] = []
    for name, surf in named:
        if surf.get("status") not in ("degraded", "unavailable"):
            continue
        nested = surf.get("degraded_contributors")
        for entry in nested if isinstance(nested, list) and nested else [_leaf_contributor(name, surf)]:
            if isinstance(entry, dict) and entry not in out:  # one failing source shared by two aggregates is named once
                out.append(dict(entry))
    return out


def _with_degraded_contributors(name: str, surface: Any) -> Any:
    """A degraded overview surface that no aggregate named is its own contributor."""
    if (
        not isinstance(surface, dict)
        or surface.get("status") != "degraded"
        or surface.get("degraded_contributors")
    ):
        return surface
    return {**surface, "degraded_contributors": [_leaf_contributor(name, surface)]}


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_HEALTH_GROUP_LABELS: Dict[str, str] = {
    "runtime": "Strategy Runtime Bindings",
    "telemetry": "Paper Execution Telemetry",
    "incident": "Active Incident Alerts",
    "governance": "Governance & Approvals",
    "kill_switch": "Kill Switch & Safe Mode",
}

_SECONDARY_CONTROL_PATH_ADVISORY_TARGETS: List[Dict[str, Any]] = [
    {
        "name": "admin_cli",
        "description": "Pantheon CLI for runtime status & diagnostics",
        "target": "pantheon-admin status --all",
    },
    {
        "name": "protected_internal_api",
        "description": "Control-plane internal health probe",
        "target": "/api/internal/v1/health",
    },
]

_SECONDARY_CONTROL_PATH_RECOMMENDED_TARGETS: List[Dict[str, Any]] = [
    {
        "name": "admin_cli",
        "description": "Pantheon CLI for emergency containment",
        "target": "pantheon-admin kill-switch activate --scope global",
    },
    {
        "name": "protected_internal_api",
        "description": "Control-plane direct secondary command path",
        "target": "/api/internal/v1/commands",
    },
]

_HUMAN_INBOX_PRIORITY_RANK: Dict[str, int] = {
    "critical": 4,
    "high": 3,
    "medium": 2,
    "low": 1,
}

_SHELL_SUMMARY_ACTIVE_JOB_STATES = frozenset({"running", "in_progress", "queued"})
_SHELL_SUMMARY_JOBS_PAGE_SIZE = 200


def _shell_summary_jobs_budget_seconds() -> float:
    raw = os.getenv("PANTHEON_BFF_SHELL_SUMMARY_JOBS_BUDGET_SECONDS", "1.5").strip()
    try:
        value = max(float(raw), 0.1)
    except ValueError:
        value = 1.5
    remaining = remaining_management_read_budget()
    return value if remaining is None else max(0.1, min(value, remaining))


def _shell_summary_caller_key() -> str:
    from services.control_plane.bff.core.owner_reads import authorization, selected_tenant

    raw = f"{authorization.get() or ''}|{selected_tenant.get() or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


_SHELL_SUMMARY_COUNT_CACHE: Dict[str, Any] = {}
_SHELL_SUMMARY_COUNT_CACHE_LOCK = threading.Lock()

_ROLE_CAPABILITY_MAP: Dict[str, List[str]] = {
    "admin": list(EVIDENCE_CAPABILITY_MAP.values()) if EVIDENCE_CAPABILITY_MAP else [
        "metric.read", "job.read", "audit.read", "strategy.view", "persona.view",
        "runtime.read", "risk.incident.read", "risk.alert.read", "artifact.read",
        "approval.read", "postmortem.read", "policy.read",
    ],
    "approver": [
        "approval.read",
        "postmortem.read",
        "policy.read",
    ],
    "operator": [
        "runtime.read",
        "risk.incident.read",
        "risk.alert.read",
        "artifact.read",
    ],
    "reviewer": [
        "approval.read",
        "strategy.view",
        "persona.view",
    ],
    "analyst": [
        "metric.read",
        "job.read",
        "audit.read",
    ],
    "viewer": [
        "metric.read",
        "strategy.view",
        "persona.view",
    ],
}


def _capabilities_for_identity(identity: Any) -> Optional[List[str]]:
    if identity is None:
        return None
    explicit = getattr(identity, "capabilities", None)
    if isinstance(explicit, list):
        return explicit
    roles = getattr(identity, "roles", None)
    if isinstance(roles, (list, set, tuple)):
        caps: List[str] = []
        for role in roles:
            mapped = _ROLE_CAPABILITY_MAP.get(str(role))
            if mapped:
                caps.extend(mapped)
        seen = set()
        deduped = []
        for c in caps:
            if c not in seen:
                seen.add(c)
                deduped.append(c)
        return deduped
    return None


_KW03_LINKED_ENTITY_TYPES: Set[str] = {
    "memory_entry",
    "research_note",
    "insight_card",
    "strategy_spec",
    "experiment",
    "artifact",
}
_KW03_LINK_TYPES: Set[str] = {
    "supporting_evidence",
    "counter_evidence",
    "citation",
    "provenance",
    "corroboration",
}
_KW03_CREDIBILITY_TIERS: Set[str] = {"primary", "secondary", "tertiary", "unverified"}

_BFF_LIVE_EVIDENCE_VERIFY_JSON_ENV = "PANTHEON_BFF_LIVE_EVIDENCE_VERIFY_JSON"
_BFF_LIVE_EVIDENCE_VERIFY_JSON_NAME = "BFF-LIVE-EVIDENCE-ARTIFACT-VERIFY.json"
_BFF_LIVE_EVIDENCE_REF_ID = "BFF-LIVE-EVIDENCE-ARTIFACT-VERIFY"
_REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
)


def _kw03_validate_linked_entity_type(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    if normalized not in _KW03_LINKED_ENTITY_TYPES:
        raise ManagementValidationError(
            "Invalid linked_entity_type",
            f"linked_entity_type must be one of {sorted(_KW03_LINKED_ENTITY_TYPES)}",
            field="linked_entity_type",
            status_code=400,
        )
    return normalized


def _kw03_validate_link_type(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    if normalized not in _KW03_LINK_TYPES:
        raise ManagementValidationError(
            "Invalid link_type",
            f"link_type must be one of {sorted(_KW03_LINK_TYPES)}",
            field="link_type",
            status_code=400,
        )
    return normalized


def _kw03_validate_credibility_tier(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    if normalized not in _KW03_CREDIBILITY_TIERS:
        raise ManagementValidationError(
            "Invalid credibility_tier",
            f"credibility_tier must be one of {sorted(_KW03_CREDIBILITY_TIERS)}",
            field="credibility_tier",
            status_code=400,
        )
    return normalized


def _management_live_evidence_verify_candidates() -> List[Path]:
    candidates: List[Path] = []
    explicit = str(os.getenv(_BFF_LIVE_EVIDENCE_VERIFY_JSON_ENV) or "").strip()
    if explicit:
        candidates.append(Path(explicit))
    audit_dir = str(os.getenv("PANTHEON_AUDIT_OUT_DIR") or "").strip()
    if audit_dir:
        candidates.append(Path(audit_dir) / _BFF_LIVE_EVIDENCE_VERIFY_JSON_NAME)
    candidates.append(
        Path(_REPO_ROOT)
        / ".lovable"
        / "audits"
        / "current-run"
        / _BFF_LIVE_EVIDENCE_VERIFY_JSON_NAME
    )
    deduped: List[Path] = []
    seen: Set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(candidate)
    return deduped


def _management_optional_text(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    return text or None


def _management_string_list(value: Any) -> List[str]:
    if not isinstance(value, list):
        return []
    strings: List[str] = []
    for item in value:
        text = str(item or "").strip()
        if text:
            strings.append(text)
    return strings


def _management_remediation_invalid_inputs(value: Any) -> List[Dict[str, str]]:
    if not isinstance(value, list):
        return []
    invalid_inputs: List[Dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        reason = str(item.get("reason") or "").strip()
        if name or reason:
            invalid_inputs.append({"name": name, "reason": reason})
    return invalid_inputs


def _management_live_evidence_preflight_remediation(artifact_dir: Path) -> Optional[Dict[str, Any]]:
    preflight_path = artifact_dir / "BFF-LIVE-EVIDENCE-PREFLIGHT.json"
    try:
        payload = json.loads(preflight_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    remediation = payload.get("operator_remediation")
    if not isinstance(remediation, dict):
        return None
    workflow_dispatch = remediation.get("workflow_dispatch")
    if not isinstance(workflow_dispatch, dict):
        workflow_dispatch = {}
    safe_remediation = {
        "github_environment": _management_optional_text(remediation.get("github_environment")),
        "repository": _management_optional_text(remediation.get("repository")),
        "required_secret_names": _management_string_list(remediation.get("required_secret_names")),
        "missing_secret_names": _management_string_list(remediation.get("missing_secret_names")),
        "missing_workflow_inputs": _management_string_list(remediation.get("missing_workflow_inputs")),
        "invalid_inputs": _management_remediation_invalid_inputs(remediation.get("invalid_inputs")),
        "secret_set_commands": _management_string_list(remediation.get("secret_set_commands")),
        "workflow_dispatch": {
            "recommended_workflow": _management_optional_text(workflow_dispatch.get("recommended_workflow")),
            "mode": _management_optional_text(workflow_dispatch.get("mode")),
            "environment": _management_optional_text(workflow_dispatch.get("environment")),
            "run_command_template": _management_optional_text(workflow_dispatch.get("run_command_template")),
        },
        "notes": _management_string_list(remediation.get("notes")),
    }
    return safe_remediation


def _management_live_evidence_release_gate_summary(artifact_dir: Path) -> Optional[Dict[str, Any]]:
    summary_path = artifact_dir / "release-gate-summary.json"
    try:
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None

    checks: List[Dict[str, Any]] = []
    gates = payload.get("gates")
    if isinstance(gates, dict):
        for gate, gate_checks in sorted(gates.items(), key=lambda item: str(item[0])):
            if not isinstance(gate_checks, list):
                continue
            for index, check in enumerate(gate_checks):
                if not isinstance(check, dict):
                    continue
                status = _management_optional_text(check.get("status")) or "missing"
                label = _management_optional_text(check.get("label"))
                if not label and not status:
                    continue
                checks.append(
                    {
                        "gate": str(gate),
                        "index": index,
                        "label": label,
                        "status": status,
                        "note": _management_optional_text(check.get("note")),
                        "owner": _management_optional_text(check.get("owner")),
                        "evidence": _management_optional_text(check.get("evidence")),
                        "blocking": status != "pass",
                    }
                )

    return {
        "overall": _management_optional_text(payload.get("overall")),
        "generated_at": _management_optional_text(payload.get("generatedAt") or payload.get("generated_at")),
        "audit_dir": _management_optional_text(payload.get("auditDir") or payload.get("audit_dir")),
        "run_url": _management_optional_text(payload.get("runUrl") or payload.get("run_url")),
        "checklist_out": _management_optional_text(payload.get("checklistOut") or payload.get("checklist_out")),
        "open_check_count": sum(1 for check in checks if bool(check.get("blocking"))),
        "checks": checks,
    }


def _management_current_run_live_evidence_refs() -> List[Dict[str, Any]]:
    for candidate in _management_live_evidence_verify_candidates():
        try:
            if not candidate.is_file():
                continue
            payload = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        manifest = payload.get("artifact_manifest")
        if not isinstance(manifest, dict):
            continue
        criteria = payload.get("criteria")
        if not isinstance(criteria, dict):
            criteria = {}
        try:
            mtime_captured_at = datetime.fromtimestamp(
                candidate.stat().st_mtime,
                timezone.utc,
            ).isoformat().replace("+00:00", "Z")
        except OSError:
            mtime_captured_at = _utc_now_rfc3339()
        captured_at = payload.get("generated_at") or payload.get("created_at") or mtime_captured_at
        artifact_dir_path = Path(str(payload.get("artifact_dir") or candidate.parent))
        artifact_dir = str(artifact_dir_path)
        operator_remediation = _management_live_evidence_preflight_remediation(artifact_dir_path)
        release_gate_summary = _management_live_evidence_release_gate_summary(artifact_dir_path)
        evidence_ref = {
            "ref_id": _BFF_LIVE_EVIDENCE_REF_ID,
            "evidence_type": "workflow_artifact",
            "link_type": "provenance",
            "display_label": "BFF live evidence artifact verifier",
            "title": "Strict BFF live evidence artifact verifier",
            "source_type": "workflow_artifact",
            "source_ref": str(candidate),
            "captured_at": captured_at,
            "credibility": {
                "tier": "primary",
                "verified": payload.get("overall") == "pass",
            },
            "linked_object_summary": {
                "entity_type": "artifact",
                "entity_ref": _BFF_LIVE_EVIDENCE_REF_ID,
                "display_label": "Current-run BFF live evidence",
            },
            "resolved_link": {
                "availability": "available",
                "route_href": artifact_dir,
            },
            "route_href": str(candidate),
            "overall": payload.get("overall"),
            "artifact_manifest": json.loads(json.dumps(manifest)),
            "criteria": json.loads(json.dumps(criteria)),
            "created_at": captured_at,
        }
        if operator_remediation is not None:
            evidence_ref["operator_remediation"] = operator_remediation
        if release_gate_summary is not None:
            evidence_ref["release_gate_summary"] = release_gate_summary
        return [evidence_ref]
    return []


def _management_evidence_public_item(item: Dict[str, Any]) -> Dict[str, Any]:
    ref_id = str(item.get("ref_id") or item.get("id") or "").strip()
    display_label = item.get("display_label") or ref_id
    if item.get("redacted"):
        required_capability = item.get("required_capability")
        return {
            "id": ref_id,
            "ref_id": ref_id,
            "display_label": display_label,
            "kind": item.get("kind"),
            "required_capability": required_capability,
            "reason": item.get("reason"),
            "redacted": True,
        }

    source_document = item.get("source_document") if isinstance(item.get("source_document"), dict) else {}
    linked_summary = (
        item.get("linked_object_summary")
        if isinstance(item.get("linked_object_summary"), dict)
        else {}
    )
    resolved_link = item.get("resolved_link") if isinstance(item.get("resolved_link"), dict) else {}
    credibility = item.get("credibility") if isinstance(item.get("credibility"), dict) else {}
    source_type = source_document.get("source_type") or item.get("source_type") or item.get("sourceType") or "unknown"
    source_ref = source_document.get("source_ref") or item.get("source_ref") or item.get("sourceRef")
    captured_at = source_document.get("captured_at") or item.get("captured_at") or item.get("capturedAt")
    link_type = item.get("link_type")
    route_href = item.get("route_href") or (f"/knowledge/evidence/{ref_id}" if ref_id else None)
    title = source_document.get("title") or item.get("title") or display_label
    public_item: Dict[str, Any] = {
        "id": ref_id,
        "ref_id": ref_id,
        "title": title,
        "display_label": display_label,
        "source_type": source_type,
        "source_ref": source_ref,
        "captured_at": captured_at,
        "link_type": link_type,
        "source_class": item.get("source_class") or source_document.get("source_class"),
        "source_document": {
            "title": title,
            "source_type": source_type,
            "source_ref": source_ref,
            "captured_at": captured_at,
            "excerpt": source_document.get("excerpt"),
        },
        "credibility": json.loads(json.dumps(credibility)),
        "linked_object_summary": json.loads(json.dumps(linked_summary)),
        "linked_decisions": json.loads(json.dumps(item.get("linked_decisions") or [])),
        "resolved_link": json.loads(json.dumps(resolved_link)),
        "route_href": route_href,
        "management_href": f"/management/evidence?ref_id={ref_id}" if ref_id else None,
        "redacted": False,
    }
    if item.get("summary"):
        public_item["summary"] = item["summary"]
    artifact_manifest = item.get("artifact_manifest")
    if isinstance(artifact_manifest, dict):
        public_item["artifact_manifest"] = json.loads(json.dumps(artifact_manifest))
    criteria = item.get("criteria")
    if isinstance(criteria, dict):
        public_item["criteria"] = json.loads(json.dumps(criteria))
    operator_remediation = item.get("operator_remediation")
    if isinstance(operator_remediation, dict):
        public_item["operator_remediation"] = json.loads(json.dumps(operator_remediation))
    release_gate_summary = item.get("release_gate_summary")
    if isinstance(release_gate_summary, dict):
        public_item["release_gate_summary"] = json.loads(json.dumps(release_gate_summary))
    if "overall" in item:
        public_item["overall"] = item.get("overall")
    return public_item


def _management_evidence_summary(
    *,
    filtered_total: int,
    page_items: List[Dict[str, Any]],
    redacted_count: int,
    unavailable: bool = False,
    population_summary: Optional[Dict[str, Any]] = None,
    population_summary_unavailable: bool = False,
    population_items: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    if unavailable:
        # An unreadable owner is "unknown", not zero.
        return {
            "total_evidence": None,
            "total_items": None,
            "returned_evidence": None,
            "visible_evidence": None,
            "redacted_evidence": None,
            "verified_evidence": None,
            "verified_count": None,
            "by_source_type": None,
            "by_link_type": None,
            "by_credibility_tier": None,
        }
    visible_page_items = [item for item in page_items if not item.get("redacted")]
    if population_summary_unavailable:
        # When the owner count/aggregation read fails while the bounded page
        # read succeeded, affected summary fields are null (never page-sized).
        return {
            "total_evidence": filtered_total,
            "total_items": filtered_total,
            "returned_evidence": len(page_items),
            "visible_evidence": len(visible_page_items),
            "redacted_evidence": redacted_count,
            "verified_evidence": None,
            "verified_count": None,
            "by_source_type": None,
            "by_link_type": None,
            "by_credibility_tier": None,
        }
    if population_summary is not None:
        if page_items and not visible_page_items:
            by_source_type: Dict[str, int] = {}
            by_link_type: Dict[str, int] = {}
            by_credibility_tier: Dict[str, int] = {}
        else:
            by_source_type = {
                str(k): int(v) for k, v in (population_summary.get("by_source_type") or {}).items()
            }
            by_link_type = {
                str(k): int(v) for k, v in (population_summary.get("by_link_type") or {}).items()
            }
            by_credibility_tier = {
                str(k): int(v) for k, v in (population_summary.get("by_credibility_tier") or {}).items()
            }
        return {
            "total_evidence": filtered_total,
            "total_items": filtered_total,
            "returned_evidence": len(page_items),
            "visible_evidence": len(visible_page_items),
            "redacted_evidence": redacted_count,
            "verified_evidence": None,
            "verified_count": None,
            "by_source_type": by_source_type,
            "by_link_type": by_link_type,
            "by_credibility_tier": by_credibility_tier,
        }

    source_items = population_items if population_items is not None else page_items
    visible_items = [item for item in source_items if not item.get("redacted")]
    by_source_type = {}
    for item in visible_items:
        source_document = item.get("source_document") if isinstance(item.get("source_document"), dict) else {}
        source_type = (
            source_document.get("source_type")
            or item.get("source_type")
            or item.get("sourceType")
            or "unknown"
        )
        key = str(source_type or "unknown").strip() or "unknown"
        by_source_type[key] = by_source_type.get(key, 0) + 1

    by_link_type = {}
    for item in visible_items:
        key = str(item.get("link_type") or "unknown").strip() or "unknown"
        by_link_type[key] = by_link_type.get(key, 0) + 1

    by_credibility_tier = {}
    for item in visible_items:
        cred = item.get("credibility") if isinstance(item.get("credibility"), dict) else {}
        key = str(cred.get("tier") or item.get("credibility_tier") or "unknown").strip() or "unknown"
        by_credibility_tier[key] = by_credibility_tier.get(key, 0) + 1

    return {
        "total_evidence": filtered_total,
        "total_items": filtered_total,
        "returned_evidence": len(page_items),
        "visible_evidence": len(visible_page_items),
        "redacted_evidence": redacted_count,
        "verified_evidence": None,
        "verified_count": None,
        "by_source_type": by_source_type,
        "by_link_type": by_link_type,
        "by_credibility_tier": by_credibility_tier,
    }


_EVIDENCE_DEGRADED_REASONS = {
    "read_timeout": (
        "timeout_fallback",
        "Evidence aggregation timed out under concurrent read fanout; degraded empty response returned.",
    ),
    "read_capacity_saturated": (
        "capacity_fallback",
        "Evidence read capacity is saturated; degraded empty response returned.",
    ),
    "read_error": (
        "error_fallback",
        "Evidence aggregation failed; degraded empty response returned.",
    ),
}


def _management_evidence_degraded_payload(
    *,
    page_size: int = 20,
    snapshot_at: Optional[str] = None,
    reason: str = "read_timeout",
) -> Dict[str, Any]:
    now = snapshot_at or _utc_now_rfc3339()
    reason_key = reason if reason in _EVIDENCE_DEGRADED_REASONS else "read_error"
    source, message = _EVIDENCE_DEGRADED_REASONS[reason_key]
    summary = _management_evidence_summary(
        filtered_total=0,
        page_items=[],
        redacted_count=0,
        unavailable=True,
    )
    facets = {
        "source_types": {},
        "link_types": {},
        "credibility_tiers": {},
    }
    evidence_surface = {
        "status": "unavailable",
        "reason": reason_key,
        "source": source,
        "message": "Evidence reference read surface is unavailable.",
        "snapshot_at": now,
        "staleness": {"served_from": "unverifiable", "last_known_at": now},
    }
    meta = _snapshot_meta(now)
    meta["surfaces"] = {
        "management_evidence": {
            "status": "degraded",
            "reason": reason_key,
            "source": source,
            "message": message,
            "snapshot_at": now,
        },
        "evidence_refs": evidence_surface,
        "knowledge_evidence": dict(evidence_surface),
    }
    meta["redacted_evidence_count"] = 0
    return {
        "data": {
            "id": "management-evidence",
            "items": [],
            "summary": summary,
            "facets": facets,
        },
        "page_info": {"next_page_token": None, "total": None, "page_size": page_size},
        "meta": meta,
    }


_HUMAN_INBOX_ITEM_ID_PREFIX_CONTRIBUTORS: Tuple[Tuple[str, Tuple[str, ...], str], ...] = (
    ("readiness_blocker:", ("persona_readiness",), "readiness_blocker"),
    ("incident:", ("incidents",), "incident"),
    ("meeting:", ("meetings",), "meeting"),
    ("meeting_review:", ("meetings",), "meeting"),
    ("meeting_refusal:", ("meetings",), "meeting"),
    ("meeting_proposal:", ("meetings",), "meeting"),
    ("meeting_action:", ("meetings",), "meeting"),
    ("approval:", ("approval_queue", "governance_review_queue"), "approval"),
    ("governance_review:", ("governance_review_queue", "approval_queue"), "governance_review"),
)

_HUMAN_INBOX_SOURCE_TYPE_CONTRIBUTORS: Dict[str, Tuple[str, ...]] = {
    "readiness_blocker": ("persona_readiness",),
    "persona_readiness": ("persona_readiness",),
    "incident": ("incidents",),
    "incidents": ("incidents",),
    "meeting": ("meetings",),
    "meetings": ("meetings",),
    "meeting_review": ("meetings",),
    "meeting_refusal": ("meetings",),
    "meeting_proposal": ("meetings",),
    "meeting_action": ("meetings",),
    "approval": ("approval_queue", "governance_review_queue"),
    "approval_queue": ("approval_queue", "governance_review_queue"),
    "governance_approval": ("approval_queue", "governance_review_queue"),
    "governance_review": ("governance_review_queue", "approval_queue"),
    "governance_review_queue": ("governance_review_queue", "approval_queue"),
}


def _human_inbox_contributors_for_item_id(
    item_id: Optional[str],
) -> Optional[Tuple[str, ...]]:
    clean = str(item_id or "").strip().lower()
    if not clean:
        return None
    for prefix, contributors, _source_type in _HUMAN_INBOX_ITEM_ID_PREFIX_CONTRIBUTORS:
        if clean.startswith(prefix) and clean[len(prefix):].strip():
            return contributors
    return None


def _human_inbox_source_type_for_item_id(
    item_id: Optional[str],
) -> Optional[str]:
    clean = str(item_id or "").strip().lower()
    if not clean:
        return None
    for prefix, _contributors, source_type in _HUMAN_INBOX_ITEM_ID_PREFIX_CONTRIBUTORS:
        if clean.startswith(prefix) and clean[len(prefix):].strip():
            return source_type
    return None


def _human_inbox_contributors_for_source_type(
    source_type: Optional[str],
) -> Optional[Tuple[str, ...]]:
    if not source_type or not str(source_type).strip():
        return None
    tokens = [part.strip().lower() for part in str(source_type).split(",") if part.strip()]
    if not tokens:
        return None
    selected: List[str] = []
    seen: Set[str] = set()
    for token in tokens:
        mapped = _HUMAN_INBOX_SOURCE_TYPE_CONTRIBUTORS.get(token)
        if mapped is None:
            return None
        for contributor in mapped:
            if contributor not in seen:
                seen.add(contributor)
                selected.append(contributor)
    return tuple(selected) if selected else None


def _human_inbox_detail_match(item: Dict[str, Any], item_id: str) -> bool:
    clean = str(item_id or "").strip()
    if not clean:
        return False
    candidates = {
        str(item.get("id") or ""),
        str(item.get("inbox_id") or ""),
        str(item.get("source_id") or ""),
        str(item.get("item_id") or ""),
        str(item.get("approval_decision_id") or ""),
        str(item.get("decision_id") or ""),
        str(item.get("review_item_id") or ""),
        str(item.get("incident_id") or ""),
        str(item.get("persona_id") or ""),
        str(item.get("meeting_id") or ""),
        str(item.get("proposal_id") or ""),
        str(item.get("action_id") or ""),
        str(item.get("ticket_id") or ""),
    }
    source_type = str(item.get("source_type") or item.get("inboxType") or "").strip().lower()
    if source_type == "meeting":
        for key in ("item_id", "source_id", "meeting_id", "proposal_id", "action_id", "ticket_id"):
            val = str(item.get(key) or "").strip()
            if val:
                candidates.add(f"meeting:{val}")
    elif source_type == "readiness_blocker":
        pid = str(item.get("persona_id") or item.get("item_id") or item.get("source_id") or "").strip()
        if pid:
            candidates.add(f"readiness_blocker:{pid}")
            candidates.add(f"readiness_blocker:persona:{pid}")
    candidates.discard("")
    return clean in candidates


_TRADING_PULSE_RANKING_METRIC_FIELDS: Dict[str, Tuple[str, ...]] = {
    "pnl": ("pnl",),
    "drawdown": ("drawdown",),
    "sharpe_ratio": ("sharpeRatio", "sharpe_ratio"),
    "fill_rate": ("fillRate", "fill_rate"),
    "avg_slippage_bps": ("avgSlippageBps", "avg_slippage_bps"),
    "total_trades": ("totalTrades", "total_trades"),
}
_TRADING_PULSE_DRIFT_BREACH_STATUSES = {"breached", "blocked", "critical", "fail", "failed"}
_TRADING_PULSE_DRIFT_WATCH_STATUSES = {"degraded", "warn", "warning", "watch"}
_TRADING_PULSE_METRICS = (
    "pnl",
    "drawdown",
    "sharpe_ratio",
    "fill_rate",
    "avg_slippage_bps",
    "total_trades",
)
_TRADING_PULSE_BASELINE_OPERATOR_ORDER = {
    "breached": 0,
    "blocked": 0,
    "critical": 0,
    "failed": 0,
    "watch": 1,
    "degraded": 1,
    "warning": 1,
    "warn": 1,
    "unavailable": 2,
    "unknown": 3,
    "ok": 4,
    "not_required": 5,
}


def _management_number(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _management_avg(values: List[float]) -> Optional[float]:
    return round(sum(values) / len(values), 6) if values else None


def _management_count_by(records: List[Dict[str, Any]], field: str) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for record in records:
        value = str(record.get(field) or "unknown").strip() or "unknown"
        counts[value] = counts.get(value, 0) + 1
    return counts


def _management_json_clone(value: Any) -> Any:
    return json.loads(json.dumps(value))


def _management_record_id(record: Dict[str, Any], *keys: str) -> str:
    if not isinstance(record, dict):
        return ""
    search_keys = keys or ("id", "key", "uuid", "name")
    for key in search_keys:
        value = record.get(key)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def _management_link(path: str, record_id: Optional[str]) -> Optional[str]:
    if not record_id:
        return None
    return f"{path}/{record_id}"


def _first_present(payload: Dict[str, Any], keys: Tuple[str, ...]) -> Any:
    for key in keys:
        value = payload.get(key)
        if value not in (None, ""):
            return value
    return None


def _management_first_non_empty(*values: Any) -> Optional[Any]:
    for value in values:
        if value not in (None, ""):
            return value
    return None


def _split_csv_query(value: Optional[str]) -> Optional[List[str]]:
    if not value:
        return None
    tokens = [token.strip() for token in value.split(",") if token.strip()]
    return tokens or None


def _management_normalized_status(record: Dict[str, Any]) -> str:
    return str(record.get("status") or record.get("state") or "unknown").strip().lower() or "unknown"


def _human_inbox_priority(value: Any, *, fallback: str = "medium") -> str:
    normalized = str(value or "").strip().lower()
    if normalized in _HUMAN_INBOX_PRIORITY_RANK:
        return normalized
    if normalized in {"sev1", "p0"}:
        return "critical"
    if normalized in {"sev2", "p1"}:
        return "high"
    if normalized in {"sev3", "p2"}:
        return "medium"
    return fallback


_INCIDENT_CASE_ALIAS_FIELDS: Dict[str, Tuple[str, ...]] = {
    "binding_id": ("binding_id", "runtime_binding_id"),
    "deployment_stage": ("deployment_stage", "deployment_mode"),
    "deployment_plan_id": ("deployment_plan_id", "plan_id"),
    "capital_pool_id": ("capital_pool_id", "affected_pool_id"),
    "persona_capital_binding_id": ("persona_capital_binding_id",),
    "artifact_id": ("artifact_id",),
    "artifact_version": ("artifact_version",),
    "runtime_id": ("runtime_id",),
    "trace_id": ("trace_id", "correlation_id"),
}


def _project_bff_incident_case(incident: Dict[str, Any]) -> Dict[str, Any]:
    payload = dict(incident)
    incident_id = str(payload.get("incident_id") or payload.get("id") or "")
    if incident_id:
        payload["id"] = payload.get("id") or incident_id
        payload["incident_id"] = incident_id

    for field, aliases in _INCIDENT_CASE_ALIAS_FIELDS.items():
        value = _first_present(payload, aliases)
        if value is not None:
            payload[field] = value

    created_at = payload.get("created_at") or payload.get("opened_at")
    if created_at:
        payload["created_at"] = created_at
        payload["opened_at"] = payload.get("opened_at") or created_at

    if not payload.get("lineage_ref") and payload.get("artifact_id") and payload.get("artifact_version"):
        payload["lineage_ref"] = f"{payload['artifact_id']}@{payload['artifact_version']}"

    return payload


_MANAGEMENT_INCIDENT_SEVERITY_BUCKETS: Tuple[str, ...] = ("high", "medium", "low")
_MANAGEMENT_INCIDENT_HIGH_SEVERITIES: Set[str] = {"critical", "high", "sev1", "sev2", "p0", "p1"}
_MANAGEMENT_INCIDENT_MEDIUM_SEVERITIES: Set[str] = {"medium", "moderate", "warning", "warn", "sev3", "p2"}


def _management_incident_severity_bucket(severity: Any) -> str:
    normalized = str(severity or "").strip().lower()
    if normalized in _MANAGEMENT_INCIDENT_HIGH_SEVERITIES:
        return "high"
    if normalized in _MANAGEMENT_INCIDENT_MEDIUM_SEVERITIES:
        return "medium"
    return "low"


def _management_incident_time(incident: Dict[str, Any]) -> Optional[str]:
    value = _management_first_non_empty(
        incident.get("opened_at"),
        incident.get("openedAt"),
        incident.get("created_at"),
        incident.get("createdAt"),
        incident.get("submitted_at"),
        incident.get("submittedAt"),
        incident.get("updated_at"),
        incident.get("updatedAt"),
        incident.get("resolved_at"),
        incident.get("resolvedAt"),
        incident.get("occurred_at"),
        incident.get("occurredAt"),
    )
    return str(value) if value not in (None, "") else None


def _management_incident_timeline_item(incident: Dict[str, Any]) -> Dict[str, Any]:
    payload = _project_bff_incident_case(incident)
    incident_id = str(payload.get("incident_id") or payload.get("id") or "").strip()
    severity = str(payload.get("severity") or "low").strip().lower() or "low"
    severity_bucket = _management_incident_severity_bucket(severity)
    occurred_at = _management_incident_time(payload)
    updated_at = _management_first_non_empty(
        payload.get("updated_at"),
        payload.get("updatedAt"),
        payload.get("resolved_at"),
        payload.get("resolvedAt"),
        occurred_at,
    )
    runtime_id = str(payload.get("runtime_id") or "").strip()
    deployment_plan_id = str(payload.get("deployment_plan_id") or "").strip()
    capital_pool_id = str(payload.get("capital_pool_id") or payload.get("affected_pool_id") or "").strip()
    persona_binding_id = str(payload.get("persona_capital_binding_id") or "").strip()
    artifact_id = str(payload.get("artifact_id") or "").strip()
    telemetry_event_ids = [
        str(value)
        for value in (payload.get("telemetry_event_ids") or [])
        if str(value or "").strip()
    ]
    item = {
        "id": payload.get("id") or incident_id,
        "incident_id": incident_id,
        "timeline_id": f"incident-timeline-{incident_id}" if incident_id else None,
        "title": payload.get("title") or incident_id or "Untitled incident",
        "status": str(payload.get("status") or "unknown").strip().lower() or "unknown",
        "severity": severity,
        "severity_bucket": severity_bucket,
        "occurred_at": occurred_at,
        "updated_at": updated_at,
        "kind": payload.get("kind"),
        "metric": payload.get("metric"),
        "observed": payload.get("observed"),
        "threshold": payload.get("threshold"),
        "comparator": payload.get("comparator"),
        "occurrence_count": payload.get("occurrence_count"),
        "first_seen_at": payload.get("first_seen_at"),
        "last_seen_at": payload.get("last_seen_at"),
        "summary_key": payload.get("summary_key"),
        "summary_params": payload.get("summary_params"),
        "summary": payload.get("summary"),
        "timeline": payload.get("timeline"),
        "runtime_id": runtime_id or None,
        "deployment_plan_id": deployment_plan_id or None,
        "capital_pool_id": capital_pool_id or None,
        "persona_capital_binding_id": persona_binding_id or None,
        "artifact_id": artifact_id or None,
        "telemetry_event_ids": telemetry_event_ids,
        "lineage_ref": payload.get("lineage_ref"),
        "evidence_summary": payload.get("evidence_summary"),
        "source_refs": {
            "incident_ids": [incident_id] if incident_id else [],
            "runtime_ids": [runtime_id] if runtime_id else [],
            "deployment_plan_ids": [deployment_plan_id] if deployment_plan_id else [],
            "capital_pool_ids": [capital_pool_id] if capital_pool_id else [],
            "persona_capital_binding_ids": [persona_binding_id] if persona_binding_id else [],
            "artifact_ids": [artifact_id] if artifact_id else [],
            "telemetry_event_ids": telemetry_event_ids,
        },
        "links": {
            "incident": _management_link("/bff/incidents", incident_id),
            "runtime": _management_link("/bff/runtimes", runtime_id or None),
            "deployment": _management_link("/bff/deployments", deployment_plan_id or None),
            "capital_pool": _management_link("/bff/capital-pools", capital_pool_id or None),
        },
    }
    return item


def _runtime_state_row_health_check(
    status: str,
    *,
    source: str,
    message: Optional[str] = None,
    applies: bool = True,
) -> Dict[str, Any]:
    check: Dict[str, Any] = {
        "status": status,
        "source": source,
        "applies": applies,
    }
    if message:
        check["message"] = message
    return check


def _runtime_state_monitoring_terminal_reason(
    session: Optional[Dict[str, Any]],
) -> Optional[str]:
    if not session:
        return None
    for key in ("terminal_reason", "ended_reason"):
        value = str(session.get(key) or "").strip()
        if value:
            return value
    staleness = session.get("staleness")
    if isinstance(staleness, dict):
        reason = str(staleness.get("reason") or "").strip()
        if reason:
            return reason
        status = str(staleness.get("status") or "").strip().lower()
        if status == "stale":
            return "stale_monitoring_session"
    status = str(session.get("status") or "").strip().lower()
    if status in {"ended", "stale", "failed"}:
        return status
    return None


def _runtime_state_monitoring_health_check(
    monitoring_session: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    if monitoring_session is None:
        return _runtime_state_row_health_check(
            "unavailable",
            source="paper_runtime_monitoring_sessions",
            message="Paper runtime monitoring session is unavailable for this runtime.",
        )
    terminal_reason = _runtime_state_monitoring_terminal_reason(monitoring_session)
    inactive = monitoring_session.get("active") is False
    ended = monitoring_session.get("ended_at") not in (None, "")
    if terminal_reason or inactive or ended:
        reason = terminal_reason or "inactive_monitoring_session"
        return _runtime_state_row_health_check(
            "degraded",
            source="paper_runtime_monitoring_sessions",
            message=f"Paper runtime monitoring session is terminal: {reason}.",
        )
    return _runtime_state_row_health_check(
        "ok",
        source="paper_runtime_monitoring_sessions",
    )


def _derive_runtime_state_row_health(
    *,
    binding: Dict[str, Any],
    telemetry_summary: Optional[Dict[str, Any]],
    monitoring_session: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    deployment_stage = str(
        binding.get("deployment_stage") or binding.get("deployment_mode") or ""
    ).lower()
    checks: Dict[str, Dict[str, Any]] = {
        "runtime_binding": _runtime_state_row_health_check(
            "ok",
            source="runtime_bindings",
        ),
        "telemetry_summary": (
            _runtime_state_row_health_check("ok", source="telemetry_summaries")
            if telemetry_summary is not None
            else _runtime_state_row_health_check(
                "unavailable",
                source="telemetry_summaries",
                message="Telemetry summary row is unavailable for this runtime.",
            )
        ),
    }
    if deployment_stage == "paper":
        checks["paper_runtime_monitoring"] = _runtime_state_monitoring_health_check(
            monitoring_session
        )
    else:
        checks["paper_runtime_monitoring"] = _runtime_state_row_health_check(
            "ok",
            source="not_applicable",
            applies=False,
            message="Paper runtime monitoring applies only to paper runtimes.",
        )

    degraded_checks = [
        key
        for key, check in checks.items()
        if check.get("applies", True) and check.get("status") != "ok"
    ]
    return {
        "status": "degraded" if degraded_checks else "ok",
        "checks": checks,
        "degraded_checks": degraded_checks,
    }


def _derive_runtime_state_last_updated_at(
    binding: Dict[str, Any],
    telemetry_summary: Optional[Dict[str, Any]],
    latest_rollback: Optional[Dict[str, Any]],
    monitoring_session: Optional[Dict[str, Any]],
) -> Optional[str]:
    candidates = [
        binding.get("last_updated_at"),
        binding.get("updated_at"),
        binding.get("started_at"),
        binding.get("created_at"),
        (telemetry_summary or {}).get("last_heartbeat_at"),
        (telemetry_summary or {}).get("last_event_at"),
        (telemetry_summary or {}).get("collected_at"),
        (latest_rollback or {}).get("completed_at"),
        (latest_rollback or {}).get("initiated_at"),
        (monitoring_session or {}).get("last_heartbeat_at"),
        (monitoring_session or {}).get("ended_at"),
        (monitoring_session or {}).get("started_at"),
    ]
    values = [candidate for candidate in candidates if candidate]
    if not values:
        return None
    return max(values)


def _project_runtime_state_telemetry_summary(summary: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not summary:
        return None
    projected = {
        "window": summary.get("window"),
        "collected_at": summary.get("collected_at"),
        "metrics": {
            "pnl": summary.get("pnl"),
            "drawdown": summary.get("drawdown"),
            "sharpe_ratio": summary.get("sharpe_ratio"),
            "fill_rate": summary.get("fill_rate"),
            "avg_slippage_bps": summary.get("avg_slippage_bps") if summary.get("avg_slippage_bps") is not None else summary.get("avg_slippage"),
            "total_trades": summary.get("total_trades"),
        },
    }
    for key in (
        "runtime_binding_id",
        "binding_id",
        "deployment_stage",
        "state",
        "last_heartbeat_at",
        "last_event_at",
        "last_event_type",
        "engine_bridge_repo",
        "engine_bridge_commit",
        "engine_bridge_path",
        "runtime_adapter_version",
        "health_summary",
        "projection_source",
        "projection_updated_at",
        "staleness",
        "executed_trade_count",
        "position_count",
        "positions",
        "last_fill",
    ):
        if key in summary:
            projected[key] = summary.get(key)
    return projected


def _project_runtime_state_monitoring_session(session: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not session:
        return None
    projected: Dict[str, Any] = {}
    for key in (
        "session_id",
        "session_type",
        "binding_id",
        "runtime_binding_id",
        "runtime_id",
        "deployment_stage",
        "status",
        "active",
        "started_at",
        "ended_at",
        "ended_reason",
        "terminal_reason",
        "last_heartbeat_at",
        "heartbeat_status",
        "stale_after_seconds",
        "restart_count",
        "staleness",
        "last_error",
    ):
        if key in session:
            projected[key] = session.get(key)
    terminal_reason = _runtime_state_monitoring_terminal_reason(session)
    if terminal_reason and "terminal_reason" not in projected:
        projected["terminal_reason"] = terminal_reason
    return projected


def _project_runtime_state_latest_rollback(rollbacks: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not rollbacks:
        return None
    latest = max(
        rollbacks,
        key=lambda rollback: (
            rollback.get("completed_at")
            or rollback.get("executed_at")
            or rollback.get("initiated_at")
            or ""
        ),
    )
    return {
        "rollback_id": latest.get("rollback_id") or latest.get("id"),
        "action_type": latest.get("action_type"),
        "status": latest.get("status"),
        "from_version": latest.get("from_version"),
        "to_version": latest.get("to_version"),
        "initiated_at": latest.get("initiated_at"),
        "completed_at": latest.get("completed_at") or latest.get("executed_at"),
    }


def _project_operator_runtime_state_row(
    store: Optional[Any],
    binding: Dict[str, Any],
    *,
    telemetry_summary_record: Optional[Dict[str, Any]] = None,
    monitoring_session_record: Optional[Dict[str, Any]] = None,
    prefetched: bool = False,
    rollback_records: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    runtime_id = str(binding.get("runtime_id") or binding.get("id") or "")
    runtime_binding_id = (
        binding.get("runtime_binding_id")
        or binding.get("binding_id")
        or binding.get("id")
    )
    raw_telemetry_summary = (
        telemetry_summary_record
        if prefetched
        else (store.get_telemetry_summary(runtime_id) if store and hasattr(store, "get_telemetry_summary") else None)
    )
    telemetry_summary = _project_runtime_state_telemetry_summary(raw_telemetry_summary)
    raw_monitoring_session = (
        monitoring_session_record
        if prefetched
        else (
            store.get_paper_runtime_monitoring_session(
                runtime_id=runtime_id,
                binding_id=str(runtime_binding_id or ""),
            )
            if store and hasattr(store, "get_paper_runtime_monitoring_session")
            else None
        )
    )
    monitoring_session = _project_runtime_state_monitoring_session(raw_monitoring_session)
    rollbacks: List[Dict[str, Any]] = rollback_records if rollback_records is not None else []
    if rollback_records is None and store and hasattr(store, "get_rollbacks"):
        try:
            rollbacks = store.get_rollbacks(runtime_id) or []
        except Exception:
            rollbacks = []
    latest_rollback = _project_runtime_state_latest_rollback(rollbacks)
    artifact_id = binding.get("artifact_id")
    artifact_version = binding.get("artifact_version") or binding.get("version")
    plan_id = binding.get("plan_id")

    return {
        "runtime_id": runtime_id,
        "runtime_binding_id": runtime_binding_id,
        **{key: binding[key] for key in ("strategy_id", "persona_id") if binding.get(key)},
        "deployment_stage": binding.get("deployment_stage") or binding.get("deployment_mode"),
        "status": binding.get("status"),
        "capital_pool_id": binding.get("capital_pool_id"),
        "plan_ref": (
            {
                "plan_id": plan_id,
                "href": f"/operator/deployment-review?plan={plan_id}",
            }
            if plan_id
            else None
        ),
        "artifact_ref": (
            {
                "artifact_id": artifact_id,
                "artifact_version": artifact_version,
            }
            if artifact_id or artifact_version
            else None
        ),
        "telemetry_summary": telemetry_summary,
        "executed_trade_count": (telemetry_summary or {}).get("executed_trade_count"),
        "total_trades": ((telemetry_summary or {}).get("metrics") or {}).get("total_trades"),
        "position_count": (telemetry_summary or {}).get("position_count"),
        "positions": (telemetry_summary or {}).get("positions"),
        "last_fill": (telemetry_summary or {}).get("last_fill"),
        "paper_runtime_monitoring": monitoring_session,
        "row_health": _derive_runtime_state_row_health(
            binding=binding,
            telemetry_summary=telemetry_summary,
            monitoring_session=monitoring_session,
        ),
        "rollback_summary": {
            "count": len(rollbacks),
            "latest": latest_rollback,
            "href": f"/api/v1/runtimes/{runtime_id}/rollbacks",
        },
        "last_updated_at": _derive_runtime_state_last_updated_at(
            binding,
            telemetry_summary,
            latest_rollback,
            monitoring_session,
        ),
    }


def _trading_pulse_baseline_status(report: Optional[Dict[str, Any]]) -> str:
    if not report:
        return "unavailable"
    threshold = report.get("threshold_evaluation")
    if not isinstance(threshold, dict):
        return "unknown"
    status = str(threshold.get("overall_status") or threshold.get("status") or "").lower()
    if status in _TRADING_PULSE_DRIFT_BREACH_STATUSES:
        return "breached"
    if status in _TRADING_PULSE_DRIFT_WATCH_STATUSES:
        return "watch"
    if status in {"ok", "pass", "passed", "within_threshold", "within-threshold"}:
        return "ok"
    return status or "unknown"


def _trading_pulse_drift_metric_counts(drift_groups: Any) -> Dict[str, int]:
    metric_count = 0
    breached_metric_count = 0
    watch_metric_count = 0
    groups = drift_groups if isinstance(drift_groups, list) else []
    for group in groups:
        metrics = group.get("metrics") if isinstance(group, dict) else None
        if not isinstance(metrics, list):
            continue
        for metric in metrics:
            if not isinstance(metric, dict):
                continue
            metric_count += 1
            status = str(metric.get("status") or "").lower()
            if status in _TRADING_PULSE_DRIFT_BREACH_STATUSES:
                breached_metric_count += 1
            elif status in _TRADING_PULSE_DRIFT_WATCH_STATUSES:
                watch_metric_count += 1
    return {
        "metricCount": metric_count,
        "metric_count": metric_count,
        "breachedMetricCount": breached_metric_count,
        "breached_metric_count": breached_metric_count,
        "watchMetricCount": watch_metric_count,
        "watch_metric_count": watch_metric_count,
    }


def _build_trading_pulse_baseline_comparison(
    store: Optional[Any],
    row: Dict[str, Any],
    *,
    drift_report: Optional[Dict[str, Any]] = None,
    prefetched: bool = False,
) -> Dict[str, Any]:
    runtime_id = str(row.get("runtime_id") or "").strip()
    report = (
        drift_report
        if prefetched
        else (
            store.get_paper_live_drift_report(runtime_id)
            if store and hasattr(store, "get_paper_live_drift_report")
            else None
        )
    )
    status = _trading_pulse_baseline_status(report)
    drift_groups = (report or {}).get("drift_groups") or []
    metric_counts = _trading_pulse_drift_metric_counts(drift_groups)
    threshold_evaluation = (
        _management_json_clone((report or {}).get("threshold_evaluation"))
        if report
        else {
            "overall_status": "unavailable",
            "summary": "Paper/live baseline comparison unavailable for this runtime.",
            "breached_metric_ids": [],
        }
    )
    paper_live_drift = {
        "available": report is not None,
        "status": status,
        "href": f"/api/v1/operator/paper-live-drift/{runtime_id}" if runtime_id else None,
    }
    return {
        "runtimeId": runtime_id or None,
        "runtime_id": runtime_id or None,
        **({"strategyId": row["strategy_id"], "strategy_id": row["strategy_id"]}
           if row.get("strategy_id") else {}),
        "runtimeBindingId": row.get("runtime_binding_id"),
        "runtime_binding_id": row.get("runtime_binding_id"),
        "deploymentStage": row.get("deployment_stage"),
        "deployment_stage": row.get("deployment_stage"),
        "status": status,
        "paperLiveDrift": paper_live_drift,
        "paper_live_drift": paper_live_drift,
        "paperBaseline": _management_json_clone((report or {}).get("paper_baseline"))
        if report
        else None,
        "paper_baseline": _management_json_clone((report or {}).get("paper_baseline"))
        if report
        else None,
        "observedState": _management_json_clone((report or {}).get("observed_state"))
        if report
        else None,
        "observed_state": _management_json_clone((report or {}).get("observed_state"))
        if report
        else None,
        "driftGroups": _management_json_clone(drift_groups),
        "drift_groups": _management_json_clone(drift_groups),
        "thresholdEvaluation": threshold_evaluation,
        "threshold_evaluation": threshold_evaluation,
        **metric_counts,
    }


def _trading_pulse_runtime_id(record: Dict[str, Any]) -> str:
    return str(record.get("runtime_id") or record.get("runtimeId") or record.get("id") or "").strip()


def _trading_pulse_binding_id(record: Dict[str, Any]) -> str:
    return str(
        record.get("runtime_binding_id")
        or record.get("runtimeBindingId")
        or record.get("binding_id")
        or record.get("bindingId")
        or ""
    ).strip()


def _trading_pulse_index_by_runtime(records: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    by_runtime: Dict[str, Dict[str, Any]] = {}
    for record in records:
        runtime_id = _trading_pulse_runtime_id(record)
        if runtime_id and runtime_id not in by_runtime:
            by_runtime[runtime_id] = record
    return by_runtime


def _trading_pulse_session_is_ended(session: Dict[str, Any]) -> bool:
    return bool(
        _runtime_state_monitoring_terminal_reason(session)
        or session.get("active") is False
        or session.get("ended_at") not in (None, "")
    )


def _trading_pulse_session_sort_key(session: Dict[str, Any]) -> str:
    return str(
        session.get("ended_at")
        or session.get("updated_at")
        or session.get("started_at")
        or session.get("created_at")
        or ""
    )


def _trading_pulse_prefer_session(
    current: Optional[Dict[str, Any]], candidate: Dict[str, Any]
) -> Dict[str, Any]:
    """Pick a non-ended session over an ended one; among ended, the latest."""
    if current is None:
        return candidate
    current_ended = _trading_pulse_session_is_ended(current)
    candidate_ended = _trading_pulse_session_is_ended(candidate)
    if current_ended and not candidate_ended:
        return candidate
    if current_ended and candidate_ended:
        if _trading_pulse_session_sort_key(candidate) > _trading_pulse_session_sort_key(current):
            return candidate
    return current


def _trading_pulse_monitoring_indexes(
    sessions: List[Dict[str, Any]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    by_runtime: Dict[str, Dict[str, Any]] = {}
    by_binding: Dict[str, Dict[str, Any]] = {}
    for session in sessions:
        if not isinstance(session, dict):
            continue
        runtime_id = _trading_pulse_runtime_id(session)
        binding_id = _trading_pulse_binding_id(session)
        if runtime_id:
            by_runtime[runtime_id] = _trading_pulse_prefer_session(by_runtime.get(runtime_id), session)
        if binding_id:
            by_binding[binding_id] = _trading_pulse_prefer_session(by_binding.get(binding_id), session)
    return by_runtime, by_binding


def _trading_pulse_binding_is_retired(binding: Dict[str, Any]) -> bool:
    status = str(binding.get("status") or "").strip().lower()
    return status == "retired" or binding.get("retired_at") not in (None, "")


def _pulse_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    number = _management_number(value)
    return number if number is not None and math.isfinite(number) else None


def _pulse_operator_scope(store: Any, bindings: List[Dict[str, Any]], directory: Optional[Any] = None) -> Tuple[List[Dict[str, Any]], Dict[str, Any], Dict[str, Any]]:
    """Read one owner directory and admit identities before any aggregate/fanout."""
    tenant = selected_tenant.get()
    if authorization.get():
        try:
            tenant = verified_caller_tenant()
        except Exception:
            return [], {}, {"status": "unavailable", "persona_count": None, "runtime_count": None,
                            "by_stage": {}, "reason": "tenant_scope_unverified"}
    if not tenant:
        return [], {}, {"status": "unavailable", "persona_count": None, "runtime_count": None,
                        "by_stage": {}, "reason": "tenant_scope_unverified"}
    try:
        # These narrow ports retain an unavailable result as []; inspect their
        # source state without fanning out get_surface_status across all domains.
        pcr = getattr(store, "persona_capital_runtime", None)
        for method, port_name in (("list_personas", "persona"), ("list_runtime_bindings", "runtime")):
            port = getattr(pcr, port_name, None)
            if port_name == "persona" and directory is None and referenced_personas_only.get():
                # The persona port's status check reads the whole directory;
                # the overview rebuild reads only the referenced personas, and
                # an owner failure on one of them fails the read below.
                continue
            if port is not None and _is_unpatched_port_method(store, method):
                if port.get_surface_status().get("status") != "ok":
                    raise RuntimeError("operator roster owner unavailable")
        if directory is None:
            with capture_narrow_port_unavailable() as dir_unavailable:
                directory = shared_persona_directory_list(store, lambda: store.list_personas(), trading_scope_bindings(bindings))
            if dir_unavailable:
                raise RuntimeError("persona directory owner unavailable")
        if not isinstance(directory, list):
            raise ValueError("invalid persona directory")
        # Narrow persona ports can return [] after an owner failure. Bindings
        # that still reference personas make that empty directory unverifiable,
        # rather than evidence of an empty trading roster.
        if not directory and any(isinstance(b, dict) and b.get("persona_id") for b in bindings):
            raise ValueError("persona directory missing for runtime bindings")
    except Exception:
        return [], {}, {"status": "unavailable", "persona_count": None, "runtime_count": None,
                        "by_stage": {}, "reason": "persona_directory_unavailable", "tenant_id": tenant}
    personas = {}
    for person in directory:
        if not isinstance(person, dict) or (tenant and person.get("tenant_id") != tenant):
            continue
        pid = person.get("persona_id") or person.get("id")
        if pid:
            personas[str(pid)] = person
    admitted, unresolved, excluded_non_trading = [], 0, 0
    for binding in bindings:
        if not isinstance(binding, dict) or _trading_pulse_binding_is_retired(binding):
            continue
        if str(binding.get("status") or "").strip().lower() == "failed":
            continue
        if _trading_pulse_stage(binding) not in {"paper", "canary", "live", "broker_sandbox"}:
            continue
        # Runtime owner wire rows carry tenant provenance in metadata. Admit
        # either supported location only when all supplied claims agree; a
        # persona match must never override a foreign or conflicting binding.
        metadata = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
        claims = {value for value in (binding.get("tenant_id"), metadata.get("tenant_id")) if value not in (None, "")}
        if claims and tenant not in claims:
            continue
        if claims != {tenant}:
            unresolved += 1
            continue
        person = personas.get(str(binding.get("persona_id") or ""))
        if person is None:
            unresolved += 1
        elif non_trading_identity_source(person):
            excluded_non_trading += 1
        elif not is_probe_or_test_persona(person):
            # Normalize a copy for telemetry/journey/baseline joins downstream;
            # do not modify the owner's record or its provenance metadata.
            admitted.append({**binding, "tenant_id": tenant})
    stages = {}
    for binding in admitted:
        stage = _trading_pulse_stage(binding)
        group = stages.setdefault(stage, {"persona_ids": set(), "runtime_count": 0})
        group["persona_ids"].add(binding["persona_id"])
        group["runtime_count"] += 1
    return admitted, personas, {
        "status": "partial" if unresolved else "verified", "tenant_id": tenant,
        "persona_count": len({b["persona_id"] for b in admitted}) if not unresolved else None,
        "runtime_count": len(admitted) if not unresolved else None,
        "verified_runtime_count": len(admitted),
        "excluded_non_trading_runtime_count": excluded_non_trading,
        "reason": "binding_identity_unverified" if unresolved else None,
        "by_stage": {stage: {"persona_count": len(g["persona_ids"]), "runtime_count": g["runtime_count"]}
                     for stage, g in stages.items()},
    }


def _pulse_matching_record(
    record: Dict[str, Any], binding: Dict[str, Any], snap: str, *,
    received_at: Optional[str] = None, monitoring_session: bool = False
) -> bool:
    """A runtime name alone cannot prove the binding, tenant or business period.

    ``received_at`` is when the record's owner response arrived. A record
    written after the request snapshot but before that moment is current.
    """
    bid = _trading_pulse_binding_id(binding) or str(binding.get("id") or "")
    if _trading_pulse_binding_id(record) != bid:
        return False
    # Only reconciler sessions can rely on the scoped binding alone.
    require_tenant = not monitoring_session or "tenant_id" in record
    if require_tenant and binding.get("tenant_id") and record.get("tenant_id") != binding.get("tenant_id"):
        return False
    stage = record.get("deployment_stage") or record.get("environment")
    if stage and stage != _trading_pulse_stage(binding):
        return False
    at = record.get("collected_at") or record.get("last_event_at")
    start = binding.get("activated_at") or binding.get("created_at")
    if at and _parse_time(at) == _parse_time(None):
        return False
    latest = max(_parse_time(snap), _parse_time(received_at))
    return not (at and (_parse_time(at) > latest or (start and _parse_time(at) < _parse_time(start))))


def _pulse_portfolio_pnl_currency(
    rows: List[Dict[str, Any]],
    pnl_groups: List[Dict[str, Any]],
) -> Tuple[Optional[str], str, Optional[str]]:
    """Resolve portfolio-level pnl_currency across admitted Trading Pulse runtime rows."""
    if not rows:
        return None, "unknown", "empty_ledger"

    observed_currencies: set[str] = set()
    has_mixed_row = False
    has_unlabelled_pnl = False
    has_any_activity = False

    for row in rows:
        if not isinstance(row, dict):
            continue
        ctx = row.get("performance_context") if isinstance(row.get("performance_context"), dict) else {}
        row_status = str(ctx.get("pnl_currency_status") or row.get("pnl_currency_status") or "").strip().lower()
        row_currency = _normalize_iso_currency(ctx.get("pnl_currency") or row.get("pnl_currency"))
        row_pnl = _pulse_number(_trading_pulse_metric_map(row).get("pnl"))
        row_trades = _pulse_number(ctx.get("ledger_fill_count"))
        if row_trades is None:
            row_trades = _pulse_number(row.get("total_trades"))
        row_positions = row.get("positions") if isinstance(row.get("positions"), list) else []
        if (row_trades is not None and row_trades > 0) or bool(row_positions) or row_pnl is not None:
            has_any_activity = True
        if row_status == "mixed":
            has_mixed_row = True
        if row_currency is not None:
            observed_currencies.add(row_currency)
        elif row_pnl is not None:
            has_unlabelled_pnl = True

    for group in pnl_groups:
        if isinstance(group, dict):
            group_currency = _normalize_iso_currency(group.get("currency"))
            if group_currency:
                observed_currencies.add(group_currency)

    if has_mixed_row or len(observed_currencies) > 1:
        return None, "mixed", "mixed_currency_without_fx"
    if has_unlabelled_pnl:
        return None, "unknown", "no_currency_fact"
    if len(observed_currencies) == 1:
        return next(iter(observed_currencies)), "single_currency", None
    if not has_any_activity:
        return None, "unknown", "empty_ledger"
    return None, "unknown", "no_currency_fact"


def _pulse_performance(row: Dict[str, Any], raw: Optional[Dict[str, Any]], snap: str) -> None:
    raw = raw or {}
    # A joined record may be newer than the snapshot; its own values are as current as it is.
    collected = raw.get("collected_at") or raw.get("last_event_at")
    values_until = collected if _parse_time(collected) > _parse_time(snap) else snap
    metrics = _trading_pulse_metric_map(row)
    reasons = {}
    ledger_count = _pulse_number(raw.get("ledger_fill_count"))
    if ledger_count is not None and not ledger_count.is_integer():
        ledger_count = None
    if ledger_count is not None and ledger_count >= 0:
        metrics["total_trades"] = int(ledger_count)
        row["total_trades"] = row["executed_trade_count"] = int(ledger_count)
    details = raw.get("fill_rate_details")
    if isinstance(details, dict):
        numerator, denominator = _pulse_number(details.get("numerator")), _pulse_number(details.get("denominator"))
        metrics["fill_rate"] = numerator / denominator if numerator is not None and numerator >= 0 and denominator is not None and denominator > 0 and details.get("status", "known") == "known" else None
        if metrics["fill_rate"] is None:
            reasons["fill_rate"] = details.get("reason") or "no_submitted_orders"
    for metric in _TRADING_PULSE_METRICS:
        reason = raw.get(f"{metric}_unavailable_reason") or raw.get(f"{metric}_reason") or raw.get(f"{metric}_status")
        metric_binding = raw.get(f"{metric}_binding_id")
        at = raw.get(f"{metric}_at")
        if metric_binding and metric_binding != row.get("runtime_binding_id"):
            metrics[metric] = None
            reason = "binding_mismatch"
        elif at and _parse_time(at) > _parse_time(values_until):
            metrics[metric] = None
            reason = "outside_snapshot"
        if raw.get(f"{metric}_status") in {"insufficient_samples", "zero_variance", "unknown", "unavailable", "no_fills"}:
            metrics[metric] = None
        if _pulse_number(metrics.get(metric)) is None:
            metrics[metric] = None
            reasons[metric] = reason or reasons.get(metric) or ("no_fills" if ledger_count == 0 and metric in {"pnl", "drawdown", "sharpe_ratio"} else "source_unavailable" if not raw else "not_observed")
    resolved_currency, currency_status, currency_reason = _resolve_ledger_pnl_currency(
        raw,
        binding_id=str(row.get("runtime_binding_id") or "") or None,
    )
    if resolved_currency is None and currency_reason:
        reasons["pnl_currency"] = currency_reason
    stale = raw.get("staleness")
    # Telemetry attaches this block only to an expired heartbeat, with the age cut
    # to whole seconds (90.5s reads as 90), so a present block is fresh only when
    # it names no last known beat and states an age below its threshold.
    expired = stale is not None
    if isinstance(stale, dict) and not (stale.get("is_stale") or stale.get("last_known_at")):
        age, threshold = _pulse_number(stale.get("age_seconds")), _pulse_number(stale.get("threshold_seconds"))
        expired = age is None or threshold is None or age >= threshold
    row["performance_context"] = {
        **{key: raw.get(key) for key in ("ledger_fill_count", "pnl_currency", "pnl_period_start_at", "pnl_at", "pnl_definition", "fill_rate_details", "sharpe_ratio_status", "sharpe_ratio_reason", "staleness")},
        "pnl_currency": resolved_currency,
        "pnl_currency_status": currency_status,
        "pnl_currency_reason": currency_reason,
        "metric_reasons": reasons, "latest_report_at": raw.get("last_event_at") or raw.get("collected_at"),
        "last_fill_at": raw_last_fill_at(raw),
        "snapshot_at": snap, "source_status": "unavailable" if not raw else "stale" if expired or _telemetry_is_explicitly_stale(raw) else "available",
    }
    ctx = row["performance_context"]
    row["pnl_currency"] = resolved_currency
    row["pnl_currency_status"] = currency_status
    row["pnl_currency_reason"] = currency_reason
    if isinstance(row.get("telemetry_summary"), dict):
        row["telemetry_summary"]["pnl_currency"] = resolved_currency
        row["telemetry_summary"]["pnl_currency_status"] = currency_status
        row["telemetry_summary"]["pnl_currency_reason"] = currency_reason
    valuation_failure = raw.get("_valuation_failure")
    ledger_perf = extract_binding_ledger_performance(
        {
            "tenant_id": row.get("tenant_id"),
            "runtime_id": row.get("runtime_id"),
            "runtime_binding_id": row.get("runtime_binding_id"),
            "persona_id": row.get("persona_id"),
            "deployment_stage": row.get("deployment_stage"),
            "status": row.get("status"),
            "capital_pool_id": row.get("capital_pool_id"),
        },
        raw,
        snapshot_at=values_until,
    )
    if ledger_perf["has_valued_sample"]:
        if metrics.get("pnl") is None and ledger_perf["pnl"] is not None:
            metrics["pnl"] = ledger_perf["pnl"]
            # The valuation history supplied it: no longer "not observed".
            if reasons.get("pnl") == "not_observed":
                del reasons["pnl"]
        if not ctx.get("pnl_at") and ledger_perf["as_of"]:
            ctx["pnl_at"] = ledger_perf["as_of"]
        if not ctx.get("pnl_period_start_at") and ledger_perf["period_start_at"]:
            ctx["pnl_period_start_at"] = ledger_perf["period_start_at"]
        if not ctx.get("pnl_definition") and ledger_perf["valuation_method"]:
            ctx["pnl_definition"] = ledger_perf["valuation_method"]
        if resolved_currency is None and ledger_perf["currency"] is not None:
            resolved_currency = ledger_perf["currency"]
            currency_status = ledger_perf["currency_status"]
            currency_reason = ledger_perf["currency_reason"]
            ctx["pnl_currency"] = resolved_currency
            ctx["pnl_currency_status"] = currency_status
            ctx["pnl_currency_reason"] = currency_reason
            row["pnl_currency"] = resolved_currency
            row["pnl_currency_status"] = currency_status
            row["pnl_currency_reason"] = currency_reason
            if isinstance(row.get("telemetry_summary"), dict):
                row["telemetry_summary"]["pnl_currency"] = resolved_currency
                row["telemetry_summary"]["pnl_currency_status"] = currency_status
                row["telemetry_summary"]["pnl_currency_reason"] = currency_reason
    row["initial_cash"] = ledger_perf["initial_cash"]
    if ledger_perf["realized_pnl"] is not None:
        row["realized_pnl"] = ledger_perf["realized_pnl"]
    row["portfolio_value"] = ledger_perf["portfolio_value"]
    row["cash"] = ledger_perf["cash"]
    row["return"] = ledger_perf["return"]
    row["return_on_capital"] = ledger_perf["return_on_capital"]
    row["pnl_return"] = ledger_perf["pnl_return"]
    row["fill_count"] = ledger_perf["fill_count"]
    row["currency"] = resolved_currency
    row["as_of"] = ledger_perf["as_of"] or ctx.get("pnl_at")
    ctx["initial_cash"] = ledger_perf["initial_cash"]
    ctx["portfolio_value"] = ledger_perf["portfolio_value"]
    ctx["cash"] = ledger_perf["cash"]
    ctx["return_on_capital"] = ledger_perf["return_on_capital"]
    ctx["as_of"] = row["as_of"]
    ctx["valuation_status"] = ledger_perf["valuation_status"]
    if expired and ctx["valuation_status"] == "current":
        ctx["valuation_status"] = "stale"
    ctx["valuation_failure_reason"] = ledger_perf["valuation_failure_reason"]

    if isinstance(valuation_failure, dict) and valuation_failure:
        failure_code = valuation_failure.get("code") or valuation_failure.get("status")
        ctx["valuation_failure_reason"] = failure_code
        if not ledger_perf["has_valued_sample"]:
            ctx["source_status"] = "stale"
            ctx["metric_reasons"]["pnl"] = failure_code
        else:
            # Keep the last known valued sample visible with its as_of rather than
            # withholding ranks after session close when fresh marks are unavailable.
            ctx["valuation_status"] = "last_valued_sample"
            ctx["metric_reasons"].setdefault("latest_valuation_attempt", failure_code)
    # The projected scalar can echo a rejected sample. A ledger rejection
    # takes precedence over a later marks failure, while legacy summaries
    # without a full valuation can still supply an observed scalar.
    pnl_reason = ledger_perf["unavailable_reasons"].get("pnl")
    if not ledger_perf["has_valued_sample"] and pnl_reason in {
        "ledger_valuation_fill_count_mismatch", "ledger_valuation_fill_count_unavailable",
        "ledger_book_account_mismatch", "ledger_book_revision_mismatch",
        "binding_mismatch", "mixed_currency_without_fx",
    }:
        metrics["pnl"] = None
        reasons["pnl"] = pnl_reason
        ctx["valuation_failure_reason"] = pnl_reason
    if not ctx.get("pnl_definition"):
        for observation in raw.get("quarter_equity_observations") or []:
            if (observation.get("status") == "known" and observation.get("as_of") == raw.get("pnl_at")
                    and observation.get("binding_id") == row.get("runtime_binding_id")):
                ctx["pnl_definition"] = observation.get("valuation_method")
    ctx["fill_rate_basis"] = details.get("basis") if isinstance(details, dict) else "legacy_source_scalar"
    ctx["metric_units"] = {"pnl": ctx.get("pnl_currency"), "fill_rate": "fraction", "drawdown": "fraction", "sharpe_ratio": "ratio", "avg_slippage_bps": "bps", "total_trades": "fills"}
    ctx["metric_periods"] = {metric: {"start_at": raw.get(f"{metric}_period_start_at") or (ctx.get("pnl_period_start_at") if metric in {"pnl", "drawdown"} else None), "as_of": raw.get(f"{metric}_at") or (ctx.get("pnl_at") if metric == "pnl" else None), "window": raw.get("window")} for metric in _TRADING_PULSE_METRICS}


def _pulse_telemetry_index(telemetry_summaries: List[Any]) -> Dict[Tuple[str, str, Any], Dict[str, Any]]:
    """Latest Telemetry runtime summary per (runtime, binding, tenant)."""
    index: Dict[Tuple[str, str, Any], Dict[str, Any]] = {}
    for record in telemetry_summaries:
        if isinstance(record, dict):
            key = (_trading_pulse_runtime_id(record), _trading_pulse_binding_id(record), record.get("tenant_id"))
            prior = index.get(key)
            if prior is None or str(record.get("collected_at") or "") > str(prior.get("collected_at") or ""):
                index[key] = record
    return index


def _pulse_binding_telemetry(
    binding: Dict[str, Any], index: Dict[Tuple[str, str, Any], Dict[str, Any]], snap: str,
    received_at: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """The one binding/staleness join Trading Pulse and the strategy list share."""
    runtime_id = str(binding.get("runtime_id") or binding.get("id") or "")
    binding_id = str(binding.get("runtime_binding_id") or binding.get("binding_id") or binding.get("id") or "")
    raw = index.get((runtime_id, binding_id, binding.get("tenant_id")))
    if raw is not None and not _pulse_matching_record(raw, binding, snap, received_at=received_at):
        return None
    return raw


def _strategy_runtime_status(binding: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    status = str(binding.get("status") or "").strip().lower()
    metadata = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
    admission = metadata.get("session_admission") if isinstance(metadata.get("session_admission"), dict) else {}
    if status == "active":
        return "running", None
    if status in {"paused", "pending_pause"}:
        reason = str(admission.get("reason_code") or "").strip()
        if reason.startswith("market_input_") and not admission.get("resumed_at"):
            return "paused_market_input", reason
        return "paused_operator", reason or None
    return "unknown", f"binding_status_{status or 'missing'}"


def _market_input_pause_withholds_rank(binding: Dict[str, Any]) -> bool:
    """An unresumed market-input pause other than the expected after-close one."""
    status, reason = _strategy_runtime_status(binding)
    return status == "paused_market_input" and reason != "market_input_session_closed"


def read_strategy_bindings(store: Any) -> Optional[List[Any]]:
    """The RuntimeBinding owner read; None when unavailable (never an empty success)."""
    if store is None or not hasattr(store, "list_runtime_bindings"):
        return None
    try:
        return list(store.list_runtime_bindings() or [])
    except Exception:
        return None


def read_strategy_telemetry(store: Any, *, raise_errors: bool = False) -> Optional[List[Any]]:
    """The Telemetry summaries owner read; None when unavailable.

    ``raise_errors`` keeps the owner's typed failure (timeout, refusal) for a
    caller that reports the reason instead of a bare "unavailable".
    """
    if store is None or not hasattr(store, "list_telemetry_summaries"):
        return None
    try:
        res = store.list_telemetry_summaries() or []
    except Exception:
        if raise_errors:
            raise
        return None
    return stamp_owner_response(
        list(res.values()) if isinstance(res, dict) else list(res) if isinstance(res, list) else [])


def read_strategy_runtime_truth_inputs(store: Any) -> Tuple[Optional[List[Any]], List[Any]]:
    """The two owner reads behind runtime truth: bindings (None when unavailable) and telemetry."""
    bindings = read_strategy_bindings(store)
    if bindings is None:
        return None, []
    return bindings, read_strategy_telemetry(store) or []


def _admitted_strategy_bindings(
    store: Any, bindings: List[Any], persona_directory: Optional[Any]
) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    """The one admitted-binding selection (oldest first; the latest per strategy wins)."""
    admitted, _personas, scope = _pulse_operator_scope(
        store, [b for b in bindings if isinstance(b, dict)],
        list(persona_directory) if persona_directory is not None else None)
    if scope.get("status") == "unavailable":
        return None, scope.get("reason") or "scope_unavailable"
    return sorted(admitted, key=lambda b: str(b.get("activated_at") or b.get("created_at") or "")), None


def select_strategy_paper_account(
    store: Any, bindings: Optional[List[Any]], strategy_id: str, persona_directory: Optional[Any] = None
) -> Dict[str, Any]:
    """The admitted binding of one strategy, with no telemetry and no metric read.

    Same selection as ``read_strategy_runtime_truth``; used by the lazy
    paper-results route so the account history read can start before telemetry.
    Returns {"status": "ok"|"unavailable", "reason", "binding": {...}|None}.
    """
    if bindings is None:
        return {"status": "unavailable", "reason": "runtime_bindings_unavailable", "binding": None}
    admitted, reason = _admitted_strategy_bindings(store, bindings, persona_directory)
    if admitted is None:
        return {"status": "unavailable", "reason": reason, "binding": None}
    chosen = None
    for binding in admitted:
        if binding.get("strategy_id") == strategy_id:
            chosen = binding  # latest admitted binding wins
    if chosen is None:
        return {"status": "ok", "reason": None, "binding": None}
    return {"status": "ok", "reason": None, "binding": chosen,
            "account": {"runtime_id": _trading_pulse_runtime_id(chosen) or None,
                        "binding_id": _trading_pulse_binding_id(chosen) or str(chosen.get("id") or "") or None,
                        "stage": _trading_pulse_stage(chosen)}}


def select_binding_summary(binding: Dict[str, Any], telemetry: List[Any], snapshot_at: str) -> Optional[Dict[str, Any]]:
    """The strategy list's binding/telemetry join for one binding (no metric projection)."""
    return _pulse_binding_telemetry(
        binding, _pulse_telemetry_index(telemetry), snapshot_at, getattr(telemetry, "received_at", None))


def read_strategy_runtime_truth(
    store: Any,
    snapshot_at: str,
    persona_directory: Optional[Any] = None,
    prefetched_inputs: Optional[Tuple[Optional[List[Any]], List[Any]]] = None,
) -> Dict[str, Any]:
    """Per-strategy cumulative paper result and runtime state, one owner read each.

    Owner calls: list_runtime_bindings, list_telemetry_summaries and the
    persona directory only when the caller did not pass the request's
    already-read ``persona_directory`` records - constant per request.
    ``prefetched_inputs`` is the (bindings, telemetry) pair a caller already
    read through ``read_strategy_runtime_truth_inputs``; nothing is re-read.
    Returns {"status": "ok"|"unavailable", "reason", "by_strategy": {sid: {...}}}.
    """
    bindings, telemetry = (
        prefetched_inputs
        if prefetched_inputs is not None
        else read_strategy_runtime_truth_inputs(store)
    )
    if bindings is None:
        return {"status": "unavailable", "reason": "runtime_bindings_unavailable", "by_strategy": {}}
    admitted, scope_reason = _admitted_strategy_bindings(store, bindings, persona_directory)
    if admitted is None:
        return {"status": "unavailable", "reason": scope_reason, "by_strategy": {}}
    index = _pulse_telemetry_index(telemetry)
    received_at = getattr(telemetry, "received_at", None)
    by_strategy: Dict[str, Dict[str, Any]] = {}
    for binding in admitted:
        sid = binding.get("strategy_id")
        if not isinstance(sid, str) or not sid.strip():
            continue
        raw = _pulse_binding_telemetry(binding, index, snapshot_at, received_at)
        row: Dict[str, Any] = {
            "runtime_binding_id": _trading_pulse_binding_id(binding) or str(binding.get("id") or ""),
            "runtime_id": _trading_pulse_runtime_id(binding),
            "tenant_id": binding.get("tenant_id"),
            "capital_pool_id": binding.get("capital_pool_id"),
            "telemetry_summary": _project_runtime_state_telemetry_summary(raw),
        }
        _pulse_performance(row, raw, snapshot_at)
        metrics, ctx = _trading_pulse_metric_map(row), row["performance_context"]
        reasons = ctx.get("metric_reasons") or {}
        pnl = metrics.get("pnl")
        stale = ctx.get("source_status") == "stale"
        runtime_status, runtime_reason = _strategy_runtime_status(binding)
        by_strategy[sid] = {  # latest admitted binding wins; retired/failed never reach here
            "pnl": pnl, "drawdown": metrics.get("drawdown"), "totalTrades": row.get("total_trades"),
            "metricsAsOf": ctx.get("pnl_at") if pnl is not None else None,
            "metricsResolution": "unavailable" if ctx.get("source_status") == "unavailable"
            else "missing" if pnl is None else "stale" if stale else "fresh",
            "metricsReason": None if pnl is not None else reasons.get("pnl") or "not_observed",
            "runtimeStatus": runtime_status, "runtimeStatusReason": runtime_reason,
            # The admitted binding's account identity and its own telemetry
            # record, for the lazy paper-results route. Not a DTO field: the
            # strategy DTO copies named keys only.
            "paperAccount": {
                "runtime_id": _trading_pulse_runtime_id(binding) or None,
                "binding_id": _trading_pulse_binding_id(binding) or str(binding.get("id") or "") or None,
                "stage": _trading_pulse_stage(binding),
                "summary": raw,
            },
        }
    return {"status": "ok", "reason": None, "by_strategy": by_strategy}


def _pulse_latest_outcome(reader: Any, binding: Dict[str, Any], snap: str) -> Dict[str, Any]:
    """Existing indexed journey projection: one latest row, never a ledger scan."""
    result = {"status": "unavailable", **{key: None for key in (
        "occurred_at", "reason_code", "submitted_to_broker", "requested_quantity", "required", "available", "currency", "journey_id", "source_event_id", "symbol")}}
    tenant, stage = binding.get("tenant_id"), _trading_pulse_stage(binding)
    if reader is None or not tenant:
        return result
    try:
        page = reader.page_journeys(tenant_id=tenant, environment=stage, filters={
            "runtime_id": _trading_pulse_runtime_id(binding),
            "binding_id": _trading_pulse_binding_id(binding) or binding.get("id"),
            "persona_id": binding.get("persona_id"), "date_to": snap,
        }, page_size=1, sort="updated_at_desc")
        if not page.items:
            return {**result, "status": "not_observed"}
        projection = page.items[0]
        from services.control_plane.bff.trade_journeys import _list_row, _timeline_event
        item = _list_row(projection, now=_parse_time(snap))
        if projection.tenant_id != tenant or projection.environment != stage:
            return result
        ids = projection.snapshot.get("identifiers") or {}
        for key, value in (("runtime_id", _trading_pulse_runtime_id(binding)), ("binding_id", _trading_pulse_binding_id(binding) or binding.get("id")), ("persona_id", binding.get("persona_id"))):
            if value not in (ids.get(key) if isinstance(ids.get(key), list) else [ids.get(key)]):
                return result
        outcome = item.get("outcome") or {}
        event_id = outcome.get("source_event_id")
        event = next((_timeline_event(e) for e in projection.timeline if _timeline_event(e).get("source_event_id") == event_id), {}) if event_id else {}
        detail = outcome.get("reason_detail") if isinstance(outcome.get("reason_detail"), dict) else {}
        at = event.get("occurred_at") or item.get("updated_at")
        if at and _parse_time(at) > _parse_time(snap):
            return result
        requested_quantity = detail.get("requested_quantity", item.get("quantity"))
        if stage == "live":
            from services.control_plane.bff.auth.policy import extract_identity
            from services.control_plane.bff.trade_journeys import _can_view_live_sensitive
            if not _can_view_live_sensitive(extract_identity(authorization.get()), stage):
                requested_quantity = None
        return {**result, "status": "available", "occurred_at": at, "journey_id": projection.journey_id,
                "symbol": item.get("symbol"),
                "action": item.get("side") or item.get("action") or event.get("side") or event.get("action") or detail.get("side") or detail.get("action") or detail.get("decision_action") or None,
                "quantity": requested_quantity,
                "decision_status": outcome.get("status") or item.get("status") or event.get("stage_status") or "available",
                "reason": outcome.get("reason_code"),
                "reason_code": outcome.get("reason_code"), "source_event_id": event_id,
                "submitted_to_broker": outcome.get("submitted_to_broker"),
                "requested_quantity": requested_quantity,
                "required": detail.get("required"), "available": detail.get("available"),
                "currency": detail.get("currency") or event.get("currency"),
                "focus_stage": outcome.get("rejected_stage") or item.get("current_stage")}
    except Exception:
        return result


def _pulse_row_valuation_samples(
    raw: Dict[str, Any], row: Dict[str, Any], lineage: List[str], book_fills: Any
) -> Optional[List[Any]]:
    """One retained owner valuation must back the row's amount, time, currency, method and binding.

    The row is assembled from the summary's latest scalars and its newest
    accepted valuation, which can be different samples. Require the newest
    sample to be accepted and every value shown or published to be its own.
    Every sample sharing that time must count the book's fills, so their
    arrival order cannot decide the total.
    The runtime's valuation names no currency: only then does the single one
    this ledger's own summary records stand for it. A named one must match.
    Failed valuation attempts are not samples; ``_valuation_failure`` covers them.
    Returns every latest sample, or None when the row is not backed.
    """
    ctx, unknown = row["performance_context"], _parse_time(None)
    samples = [
        (_parse_time(o.get("as_of")), o) for o in raw.get("quarter_equity_observations") or []
        if isinstance(o, dict)
        and o.get("reason") not in {"marks_unavailable", "invalid_ledger", "invalid_drawdown_series"}
    ]
    if not samples or any(at == unknown for at, _ in samples):
        return None
    newest = max(at for at, _ in samples)
    shown = _trading_pulse_metric_map(row)
    latest: List[Dict[str, Any]] = []

    def _is(value: Any, expected: float) -> bool:
        number = _pulse_number(value)
        return number is not None and abs(number - expected) <= 1e-5

    for at, sample in samples:
        if at != newest:
            continue
        pnl, equity, capital = (_pulse_number(sample.get(k)) for k in ("pnl", "equity", "initial_cash"))
        currency = _normalize_iso_currency(sample.get("currency"))
        if sample.get("currency") is None and ctx.get("pnl_currency_status") == "single_currency":
            currency = ctx.get("pnl_currency")
        start = _parse_time(sample.get("period_start_at"))
        fills = sample.get("fill_count")
        if (sample.get("status") != "known" or sample.get("binding_id") not in lineage
                or type(fills) is not int or fills != book_fills
                or sample.get("runtime_id") != row.get("runtime_id")
                or sample.get("valuation_method") != ctx.get("pnl_definition")
                or None in (pnl, equity, capital, currency) or start == unknown):
            return None
        if not (_is(shown.get("pnl"), pnl) and _is(row.get("portfolio_value"), equity)
                and _is(row.get("initial_cash"), capital) and ctx.get("pnl_currency") == currency
                and _parse_time(ctx.get("pnl_at")) == at == _parse_time(row.get("as_of"))
                and _parse_time(ctx.get("pnl_period_start_at")) == start):
            return None
        if sample.get("portfolio_value") is not None and not _is(sample["portfolio_value"], equity):
            return None
        # A published scalar may be absent, but never from another sample.
        if (any(raw.get(k) is not None and not _is(raw[k], v) for k, v in
                (("pnl", pnl), ("portfolio_value", equity), ("equity", equity), ("initial_cash", capital)))
                or raw.get("pnl_at") and _parse_time(raw["pnl_at"]) != at
                or raw.get("pnl_currency") and _normalize_iso_currency(raw["pnl_currency"]) != currency):
            return None
        latest.append(sample)
    return latest


def _pulse_paused_book_is_proven(
    binding: Dict[str, Any], raw: Dict[str, Any], row: Dict[str, Any]
) -> bool:
    """The one proof a market-input-paused paper book needs before its P&L is summed.

    Heartbeat age proves nothing about the ledger, so fresh and stale rows are
    held to the same facts: a published, unrefused paper book for this binding,
    dated, with its valuation, no later than a source event of this binding,
    covering every observed fill, and a valuation, taken from one retained
    sample, that does not contradict its capital or cash. A fill stamped at the
    book's own time cannot be ordered against it, so it counts as uncovered.
    Telemetry keeps ``_valuation_failure`` until a later attempt succeeds; until
    then the last valued sample stays visible but is not current proof. A flat
    book needs a valuation that used no quote. An open book needs every holding
    of the booked kind and multiplier, worth quantity times multiplier times its
    mark, adding up to the valuation's equity, and every mark sourced and still
    current at the snapshot: a served summary keeps the ``market_value`` it
    computed when the mark was fresh.
    """
    ctx = row.get("performance_context") or {}
    book = raw.get("ledger_book")
    if (ctx.get("pnl_definition") != "fill_cash_ledger_mark_to_market"
            or "pnl" in (ctx.get("metric_reasons") or {}) or raw.get("_valuation_failure")
            or raw.get("positions_source") != "ledger_book" or not isinstance(book, dict)
            or book.get("refusal") is not None):
        return False
    account = book.get("paper_account")
    if account is not None and (not isinstance(account, dict) or account.get("deployment_mode") != "paper"):
        return False
    bid = _trading_pulse_binding_id(binding) or str(binding.get("id") or "")
    if any(raw.get(k) not in (None, "", bid) for k in ("binding_id", "runtime_binding_id")):
        return False
    facts = book.get("account_facts")
    if not isinstance(facts, dict) or facts.get("unavailable_reason") is not None:
        return False
    if any(facts.get(k) is not None and _pulse_number(facts[k]) is None for k in ("realized_pnl", "total_costs")):
        return False
    # The book must name its binding. A predecessor's book, or any published
    # lineage, has to cover this binding as well as the book's own.
    booked_by, lineage = book.get("binding_id"), facts.get("binding_lineage")
    if not isinstance(booked_by, str) or not booked_by or (lineage is None and booked_by != bid):
        return False
    if lineage is not None and (not isinstance(lineage, list) or bid not in lineage or booked_by not in lineage):
        return False
    samples = _pulse_row_valuation_samples(raw, row, lineage or [booked_by], facts.get("fill_count"))
    if samples is None:
        return False
    # Every stage the binding, summary, account or latest sample claims must be paper; only None or "" is an omission.
    stages = (source.get(k) for source in (binding, raw, account or {}, *samples)
              for k in ("deployment_stage", "deployment_mode", "deploymentStage"))
    if any(v not in (None, "") and (not isinstance(v, str)
                                    or normalize_trading_stage({"deployment_stage": v}) != "paper")
           for v in stages):
        return False
    valued_marks = [sample.get("mark_refs") for sample in samples]
    # Readers take the first field or sample they find; every other one must agree,
    # as must the currency of this ledger's earlier valuations.
    metrics, top_facts = (raw.get(k) if isinstance(raw.get(k), dict) else {} for k in ("metrics", "account_facts"))
    claims = (raw, metrics, top_facts, book, facts, *samples)
    period = _parse_time(ctx.get("pnl_period_start_at"))
    earlier = [o for o in raw.get("quarter_equity_observations") or []
               if isinstance(o, dict) and o.get("status") == "known" and o.get("runtime_id") == row.get("runtime_id")
               and o.get("binding_id") in (lineage or [booked_by]) and _parse_time(o.get("period_start_at")) == period]
    named = {_normalize_iso_currency(source.get(k)) for source in (*claims, *earlier)
             for k in ("pnl_currency", "currency", "ledger_currency")}
    named |= {_normalize_iso_currency((account or {}).get(k)) for k in ("currency", "base_currency")}
    if len((named | {ctx.get("pnl_currency")}) - {None}) > 1:
        return False
    positions, open_count = facts.get("positions", book.get("positions")), raw.get("position_count")
    if (not isinstance(positions, list) or not isinstance(open_count, int)
            or isinstance(open_count, bool) or bool(open_count) != bool(positions)
            or (not positions and raw.get("positions") not in (None, []))):
        return False
    # Fills delivered before the first book raise only the event counters: their
    # number and the highest ledger sequence seen must fit inside the book too.
    # A counter or fill row of any other shape proves nothing, so it refuses.
    def _count(value: Any) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0

    covered, ahead, since = facts.get("fill_count"), raw.get("_counted_fill_ahead"), raw.get("_fills_since_book")
    counts = [raw[k] for k in ("_counted_fill_through", "_counted_fill_total", "executed_trade_count",
                               "ledger_fill_count") if raw.get(k) is not None]
    if ahead is not None and (not isinstance(ahead, str) or not re.fullmatch("[0-9a-f]+", ahead)):
        return False
    if since is not None and (not isinstance(since, list) or not all(
            isinstance(fill, list) and len(fill) == 3 and _count(fill[0]) for fill in since)):
        return False
    if not _count(covered) or not all(map(_count, counts)):
        return False
    sequence = (raw.get("_counted_fill_through") or 0) + int(ahead or "0", 16).bit_length()
    if max([sequence, *counts, *(fill[0] for fill in since or [])]) > covered:
        return False
    # Telemetry never serves its fill counts below the fills its book holds; without
    # ledger_fill_count, readers show total_trades. Event counters may lag the book.
    served = [raw.get(k) for k in ("executed_trade_count", "ledger_fill_count")]
    if served[1] is None:
        served += [raw.get("total_trades"), metrics.get("total_trades")]
    if any(count is not None and (not _count(count) or count != covered) for count in served):
        return False
    # Telemetry publishes cash and its count together, copied from this book.
    ledger_cash, cash_fills = raw.get("ledger_cash"), raw.get("ledger_cash_fill_count")
    if (ledger_cash, cash_fills) != (None, None) and (
            ledger_cash is None or type(cash_fills) is not int or cash_fills != covered):
        return False
    unknown = _parse_time(None)
    booked_at = _parse_time(book.get("event_time"))
    collected_at = _parse_time(raw.get("collected_at") or raw.get("last_event_at"))
    # The read clock only limits these times; it proves neither. The book and its valuation
    # must be no later than an event of this binding: a heartbeat delivered late rewinds
    # collected_at, while the latest event time Telemetry keeps for the binding does not.
    # That later time counts only beside the collected_at and last_event_at Telemetry writes
    # together, and only when it is not past the read clock. A summary with neither of
    # those two can still be dated by its heartbeat, which Telemetry clears on a new
    # binding, if it falls between the binding start and the read clock and states its UTC
    # offset. Telemetry repeats a stale heartbeat as staleness.last_known_at, so a summary
    # carrying staleness, or already read as stale or degraded, has to agree there.
    clock = max(_parse_time(ctx.get("snapshot_at")), collected_at)
    latest_at = _parse_time(raw.get("_binding_latest_event_at"))
    paired = _parse_time(raw.get("collected_at")) == _parse_time(raw.get("last_event_at")) != unknown
    source_until = max(collected_at, latest_at) if paired and latest_at <= clock else collected_at
    if not (raw.get("collected_at") or raw.get("last_event_at")):
        def _zoned(value: Any) -> datetime:
            has_offset = isinstance(value, str) and re.search(r"(Z|[+-]\d\d:?\d\d)$", value.strip())
            return _parse_time(value) if has_offset else unknown

        beat_at = _zoned(raw.get("last_heartbeat_at"))
        stale = raw.get("staleness")
        fresh = ("staleness" not in raw and ctx.get("source_status") == "available"
                 and not _pulse_telemetry_degraded(raw))
        agreed = fresh or (isinstance(stale, dict) and _zoned(stale.get("last_known_at")) == beat_at)
        if agreed and _parse_time(binding.get("activated_at") or binding.get("created_at")) <= beat_at <= clock:
            source_until = beat_at
    if booked_at == unknown or booked_at > clock or max(booked_at, _parse_time(ctx.get("pnl_at"))) > source_until:
        return False
    # Cash keeps the time it was first seen, so it may be older than the book, never newer.
    if raw.get("ledger_cash_as_of") is not None:
        seen_at = _parse_time(raw["ledger_cash_as_of"])
        if seen_at == unknown or seen_at > booked_at or (collected_at != unknown and seen_at > collected_at):
            return False
    if raw.get("last_fill") is not None:
        if not isinstance(raw["last_fill"], dict):
            return False
        filled_at = _parse_time(raw["last_fill"].get("at"))
        # The valuation period opens with the ledger and ends after its last fill.
        if (filled_at == unknown or filled_at >= booked_at
                or not _parse_time(ctx.get("pnl_period_start_at")) <= filled_at <= _parse_time(ctx.get("pnl_at"))):
            return False
    pnl = _pulse_number(_trading_pulse_metric_map(row).get("pnl"))
    book_cash, book_initial, cash, value, initial = (
        _pulse_number(v) for v in (facts.get("cash"), facts.get("initial_cash"),
                                   row.get("cash"), row.get("portfolio_value"), row.get("initial_cash"))
    )
    if any(v is None for v in (pnl, book_cash, book_initial, cash, value, initial)):
        return False
    if max(abs(book_cash - cash), abs(book_initial - initial), abs(value - initial - pnl)) > 1e-5:
        return False
    given = (source[k] for source in claims for k in ("cash", "ledger_cash") if source.get(k) is not None)
    if any(number is None or abs(number - book_cash) > 1e-5 for number in map(_pulse_number, given)):
        return False
    if not positions:
        # Flat, the ledger's cash is capital plus realized P&L less costs.
        realized, costs = (_pulse_number(facts.get(k)) for k in ("realized_pnl", "total_costs"))
        if None not in (realized, costs) and abs(realized - costs - pnl) > 1e-5:
            return False
        # A quote in the valuation means it still priced a holding.
        return all(refs == [] for refs in valued_marks) and abs(cash - value) <= 1e-5
    # One booked row, one holding and one valued quote per instrument.
    unmatched: Dict[str, Tuple[float, str, float]] = {}
    for booked in positions:
        if not isinstance(booked, dict):
            return False
        instrument = str(booked.get("instrument_id") or "")
        key = instrument if instrument.startswith("ssf:") else booked.get("symbol")
        quantity, multiplier = (_pulse_number(booked.get(k)) for k in ("quantity", "multiplier"))
        kind = booked.get("kind")
        if (not isinstance(key, str) or not key.strip() or key in unmatched or quantity is None
                or kind != ("stock_future" if instrument.startswith("ssf:") else "cash_share")
                or multiplier is None or multiplier <= 0):
            return False
        unmatched[key] = (quantity, kind, multiplier)
    held = raw.get("positions")
    if (not isinstance(held, list) or not len(held) == open_count == len(unmatched)
            or any(not isinstance(refs, list) or len(refs) != len(held) for refs in valued_marks)):
        return False
    holdings = 0.0
    for item in held:
        if not isinstance(item, dict):
            return False
        # Same symbol key, age and provenance rule Telemetry ages marks with. The
        # symbol picks that rule, so it must be text naming a booked position.
        instrument = str(item.get("instrument_id") or "")
        symbol = instrument if instrument.startswith("ssf:") else item.get("symbol")
        source_ref = item.get("mark_source_ref")
        marked_at = _parse_time(item.get("mark_as_of"))
        quantity, multiplier, price, worth = (
            _pulse_number(item.get(k)) for k in ("quantity", "multiplier", "mark_price", "market_value"))
        if (worth is None or marked_at == unknown or price is None
                or not isinstance(source_ref, str) or not source_ref.strip()
                or not isinstance(symbol, str) or not symbol.strip()
                or symbol not in unmatched
                or (quantity, item.get("kind"), multiplier) != unmatched.pop(symbol)
                or abs(worth - quantity * multiplier * price) > 1e-5
                or not is_portfolio_mark_fresh(
                    symbol=symbol,
                    mark_as_of=marked_at, now_dt=_parse_time(ctx.get("snapshot_at")),
                    observed_at=item.get("mark_observed_at"), lineage=item.get("mark_lineage"),
                    calendar_evidence=item.get("mark_calendar_evidence"))):
            return False
        # The valuation must have used this very quote: a newer one from
        # another event says nothing about the amount already computed.
        for refs in valued_marks:
            used = [ref for ref in refs if isinstance(ref, dict) and ref.get("symbol") == symbol]
            if (len(used) != 1 or used[0].get("source_ref") != source_ref
                    or _pulse_number(used[0].get("price")) != price
                    or _parse_time(used[0].get("as_of")) != marked_at):
                return False
        # A future adds only its gain over entry to equity, not its notional.
        if item.get("kind") == "stock_future":
            entry = _pulse_number(item.get("average_price"))
            if entry is None:
                return False
            worth -= quantity * multiplier * entry
        holdings += worth
    # Rows round average entry to six places; a cent absorbs that on futures.
    return abs(value - cash - holdings) <= 0.01


def _pulse_pnl_groups(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    groups = {}
    comparable = []
    for row in rows:
        ctx = row["performance_context"]
        if ctx.get("source_status") != "available" and not ctx.get("pnl_carry_basis"):
            continue
        # An unproven paused book cannot be summed, however fresh its heartbeat.
        if ctx["metric_reasons"].get("pnl_comparison") == "ledger_book_unverified":
            continue
        # Exact valuation interval and definition: no implicit currency or period.
        key = (row.get("deployment_stage"), ctx.get("pnl_currency"), ctx.get("pnl_period_start_at"), ctx.get("pnl_at"), ctx.get("pnl_definition"))
        if (not all(key) or _parse_time(key[2]) == _parse_time(None)
                or _parse_time(key[3]) < _parse_time(key[2])):
            reason = (
                "mixed_currency_without_fx"
                if ctx.get("pnl_currency_status") == "mixed"
                else "comparison_scope_unverified"
            )
            ctx["metric_reasons"].setdefault("pnl_comparison", reason)
            continue
        comparable.append((row, key))

    # Cumulative ledger P&L is inception-to-date, so start times and last-fill
    # times differ per persona without making the totals incomparable. Open books
    # must share a Taipei valuation day; a flat book's total no longer moves.
    def _open_day(row: Dict[str, Any], key: Tuple[Any, ...]) -> Optional[str]:
        value, cash = _pulse_number(row.get("portfolio_value")), _pulse_number(row.get("cash"))
        if value is not None and cash is not None and abs(value - cash) < 1e-6:
            return None
        return _parse_time(key[3]).astimezone(TAIPEI_TZ).date().isoformat()

    latest_open_day: Dict[Tuple[Any, ...], str] = {}
    for row, key in comparable:
        day = _open_day(row, key) if key[4] == "fill_cash_ledger_mark_to_market" else None
        if day:
            cohort = (key[0], key[1], key[4])
            latest_open_day[cohort] = max(day, latest_open_day.get(cohort, day))

    for row, key in comparable:
        stage, currency, start_at, end_at, definition = key
        group_key = key
        if definition == "fill_cash_ledger_mark_to_market":
            cohort = (stage, currency, definition)
            group_key = (*cohort, _open_day(row, key) or latest_open_day.get(cohort))
        group = groups.setdefault(group_key, {"stage": stage, "currency": currency, "period_start_at": start_at,
            "period_end_at": end_at, "as_of": end_at, "pnl_definition": definition, "value": None,
            "covered_persona_ids": set(), "eligible_persona_ids": set(), "covered_runtime_count": 0})
        if _parse_time(start_at) < _parse_time(group["period_start_at"]):
            group["period_start_at"] = start_at
        if _parse_time(end_at) > _parse_time(group["period_end_at"]):
            group["period_end_at"] = group["as_of"] = end_at
        group["eligible_persona_ids"].add(row["persona_id"])
        value = _pulse_number(_trading_pulse_metric_map(row).get("pnl"))
        if value is not None:
            group["value"] = (group["value"] or 0) + value
            group["covered_persona_ids"].add(row["persona_id"])
            group["covered_runtime_count"] += 1
        if row["performance_context"].get("pnl_carry_basis"):
            group["source_status"] = "stale"
            group["stale_runtime_count"] = group.get("stale_runtime_count", 0) + 1
    out = []
    for group in groups.values():
        group["covered_persona_count"] = len(group.pop("covered_persona_ids"))
        group.pop("eligible_persona_ids")
        group["eligible_persona_count"] = len({r["persona_id"] for r in rows if r["deployment_stage"] == group["stage"]})
        group["eligible_runtime_count"] = sum(r["deployment_stage"] == group["stage"] for r in rows)
        out.append(group)
    return out


def _pulse_telemetry_degraded(raw: Optional[Dict[str, Any]]) -> bool:
    """No heartbeat, or one reporting a fault, even when nothing has expired."""
    return bool(raw) and (raw.get("health_summary") or {}).get("telemetry") == "degraded"


def _pulse_mark_not_current(ctx: Dict[str, Any]) -> None:
    ctx["source_status"] = "stale"
    if ctx["valuation_status"] == "current":
        ctx["valuation_status"] = "stale"


def _pulse_withhold_unproven_from_carry(books: List[Tuple[Dict[str, Any], Any, Dict[str, Any]]]) -> None:
    """A sum holding a carried flat book admits only proven books, whatever their pause reason.

    A participant with degraded telemetry is stale there, and ranks as a stale
    row. Sums without a carried book, and their rows, are left as they were.
    """
    def _sum_of(row: Dict[str, Any]) -> Tuple[Any, ...]:
        ctx = row["performance_context"]
        return row.get("deployment_stage"), ctx.get("pnl_currency"), ctx.get("pnl_definition")

    carried = {_sum_of(row) for _, _, row in books if row["performance_context"].get("pnl_carry_basis")}
    for binding, raw, row in books:
        ctx = row["performance_context"]
        if _sum_of(row) not in carried or ctx.get("pnl_carry_basis") or ctx.get("source_status") != "available":
            continue
        if _pulse_telemetry_degraded(raw):
            _pulse_mark_not_current(ctx)
            continue
        if raw and _pulse_paused_book_is_proven(binding, raw, row):
            continue
        ctx["metric_reasons"]["pnl_comparison"] = "ledger_book_unverified"
        if ctx.get("market_input_paused") and ctx["valuation_status"] == "current":
            ctx["valuation_status"] = "stale"


def _trading_pulse_stage(row: Dict[str, Any]) -> str:
    return str(row.get("deployment_stage") or row.get("deployment_mode") or row.get("deploymentStage") or "").strip().lower()


def _trading_pulse_metric_map(row: Dict[str, Any]) -> Dict[str, Any]:
    telemetry = row.get("telemetry_summary") if isinstance(row.get("telemetry_summary"), dict) else {}
    metrics = telemetry.get("metrics") if isinstance(telemetry.get("metrics"), dict) else {}
    return metrics if isinstance(metrics, dict) else {}


def _trading_pulse_row_health(row: Dict[str, Any]) -> Dict[str, Any]:
    health = row.get("row_health") if isinstance(row.get("row_health"), dict) else {}
    return health if isinstance(health, dict) else {}


def _trading_pulse_row_health_status(row: Dict[str, Any]) -> str:
    return str(_trading_pulse_row_health(row).get("status") or "unknown").strip().lower() or "unknown"


def _trading_pulse_row_degraded_checks(row: Dict[str, Any]) -> List[str]:
    checks = _trading_pulse_row_health(row).get("degraded_checks")
    if not isinstance(checks, list):
        return []
    return [str(check) for check in checks if str(check or "").strip()]


def _trading_pulse_status_counts(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for row in rows:
        status = _trading_pulse_row_health_status(row)
        counts[status] = counts.get(status, 0) + 1
    return counts


def _trading_pulse_missing_metric_runtime_ids(
    rows: List[Dict[str, Any]],
    metric: str,
) -> List[str]:
    missing: List[str] = []
    for row in rows:
        metrics = _trading_pulse_metric_map(row)
        if _pulse_number(metrics.get(metric)) is not None:
            continue
        runtime_id = str(row.get("runtime_id") or "").strip()
        if runtime_id:
            missing.append(runtime_id)
    return missing


def _trading_pulse_metric_coverage(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    coverage: Dict[str, Dict[str, Any]] = {}
    total = len(rows)
    for metric in _TRADING_PULSE_METRICS:
        missing_runtime_ids = _trading_pulse_missing_metric_runtime_ids(rows, metric)
        available_count = total - len(missing_runtime_ids)
        coverage[metric] = {
            "available_count": available_count,
            "missing_count": len(missing_runtime_ids),
            "eligible_count": total,
            "persona_count": len({r.get("persona_id") for r in rows if r.get("persona_id")}),
            "missing_runtime_ids": missing_runtime_ids,
        }
    return coverage


def _trading_pulse_baseline_required_runtime_ids(
    rows: List[Dict[str, Any]],
    baseline_comparisons: List[Dict[str, Any]],
) -> List[str]:
    """Shared rule: live/canary rows always require a baseline comparison;
    other rows only when at least one non-live row has an available report."""
    available_ids = {
        str(c.get("runtime_id") or c.get("runtimeId") or "").strip()
        for c in baseline_comparisons
        if (c.get("paper_live_drift") or {}).get("available") is True
    }
    live_ids: List[str] = []
    other_ids: List[str] = []
    for row in rows:
        runtime_id = str(row.get("runtime_id") or "").strip()
        if not runtime_id:
            continue
        if _trading_pulse_stage(row) in {"live", "canary"}:
            live_ids.append(runtime_id)
        else:
            other_ids.append(runtime_id)
    required = list(live_ids)
    if any(runtime_id in available_ids for runtime_id in other_ids):
        required.extend(other_ids)
    return required


def _apply_trading_pulse_baseline_not_required(
    rows: List[Dict[str, Any]],
    comparisons: List[Dict[str, Any]],
) -> List[str]:
    """Mark report-less comparisons that need no comparison as not_required.

    Returns the runtime ids that require a comparison."""
    required_ids = _trading_pulse_baseline_required_runtime_ids(rows, comparisons)
    required = set(required_ids)
    for comparison in comparisons:
        runtime_id = str(comparison.get("runtime_id") or comparison.get("runtimeId") or "").strip()
        if runtime_id in required or (comparison.get("paper_live_drift") or {}).get("available"):
            continue
        comparison["status"] = "not_required"
        paper_live_drift = comparison.get("paper_live_drift")
        if isinstance(paper_live_drift, dict):
            paper_live_drift["status"] = "not_required"
        threshold = {
            "overall_status": "not_required",
            "summary": "Paper/live baseline comparison not required for this runtime.",
            "breached_metric_ids": [],
        }
        comparison["thresholdEvaluation"] = threshold
        comparison["threshold_evaluation"] = _management_json_clone(threshold)
    return required_ids


def _trading_pulse_coverage_summary(
    rows: List[Dict[str, Any]],
    baseline_comparisons: List[Dict[str, Any]],
) -> Dict[str, Any]:
    runtime_ids = [str(row.get("runtime_id") or "").strip() for row in rows if row.get("runtime_id")]
    telemetry_runtime_ids = [
        str(row.get("runtime_id") or "").strip()
        for row in rows
        if isinstance(row.get("telemetry_summary"), dict)
    ]
    paper_rows = [row for row in rows if _trading_pulse_stage(row) == "paper"]
    monitoring_runtime_ids = [
        str(row.get("runtime_id") or "").strip()
        for row in paper_rows
        if isinstance(row.get("paper_runtime_monitoring"), dict)
    ]
    baseline_runtime_ids = [
        str(comparison.get("runtime_id") or comparison.get("runtimeId") or "").strip()
        for comparison in baseline_comparisons
        if ((comparison.get("paper_live_drift") or {}).get("available") is True)
    ]
    degraded_runtime_ids = [
        str(row.get("runtime_id") or "").strip()
        for row in rows
        if _trading_pulse_row_health_status(row) != "ok"
    ]
    missing_telemetry_runtime_ids = sorted(set(runtime_ids) - set(telemetry_runtime_ids))
    missing_monitoring_runtime_ids = sorted(
        {
            str(row.get("runtime_id") or "").strip()
            for row in paper_rows
            if not isinstance(row.get("paper_runtime_monitoring"), dict)
        }
    )
    baseline_required_ids = _trading_pulse_baseline_required_runtime_ids(rows, baseline_comparisons)
    missing_baseline_runtime_ids = sorted(set(baseline_required_ids) - set(baseline_runtime_ids))
    row_health_status_counts = _trading_pulse_status_counts(rows)
    metric_coverage = _trading_pulse_metric_coverage(rows)
    return {
        "runtime_count": len(rows),
        "paper_runtime_count": len(paper_rows),
        "telemetry_coverage_count": len(telemetry_runtime_ids),
        "monitoring_coverage_count": len(monitoring_runtime_ids),
        "baseline_comparison_count": len(baseline_runtime_ids),
        "baseline_required_count": len(baseline_required_ids),
        "missing_telemetry_runtime_ids": missing_telemetry_runtime_ids,
        "missing_monitoring_runtime_ids": missing_monitoring_runtime_ids,
        "missing_baseline_runtime_ids": missing_baseline_runtime_ids,
        "row_health_status_counts": row_health_status_counts,
        "row_health_degraded_count": len(degraded_runtime_ids),
        "degraded_runtime_ids": degraded_runtime_ids,
        "metric_coverage": metric_coverage,
    }


def _trading_pulse_row_health_surface(
    rows: List[Dict[str, Any]],
    *,
    snapshot_at: str,
) -> Dict[str, Any]:
    surface: Dict[str, Any] = {
        "status": "ok",
        "source": "bff_composed",
        "snapshot_at": snapshot_at,
    }
    degraded_count = sum(1 for row in rows if _trading_pulse_row_health_status(row) != "ok")
    if degraded_count:
        surface["status"] = "degraded"
        surface["message"] = (
            f"Trading pulse row health is degraded for {degraded_count} runtime(s)."
        )
    return surface


def _trading_pulse_operator_row_sort_key(row: Dict[str, Any]) -> Tuple[int, int, float, float, str]:
    health_status = _trading_pulse_row_health_status(row)
    health_priority = 1 if health_status == "ok" else 0
    baseline = row.get("baseline_comparison") if isinstance(row.get("baseline_comparison"), dict) else {}
    baseline_status = str(baseline.get("status") or "unknown").strip().lower() or "unknown"
    baseline_priority = _TRADING_PULSE_BASELINE_OPERATOR_ORDER.get(baseline_status, 3)
    pnl = _pulse_number(_trading_pulse_metric_map(row).get("pnl"))
    pnl_priority = -(abs(pnl) if pnl is not None else -1.0)
    last_updated_dt = _parse_time(row.get("last_updated_at"))
    last_updated_priority = -(last_updated_dt.timestamp()) if last_updated_dt != datetime.min.replace(tzinfo=timezone.utc) else float("inf")
    runtime_id = str(row.get("runtime_id") or "")
    return (health_priority, baseline_priority, pnl_priority, last_updated_priority, runtime_id)


def _trading_pulse_sort_operator_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(rows, key=_trading_pulse_operator_row_sort_key)


def _pulse_comparison_scope(item: Dict[str, Any], metric: str) -> Optional[Dict[str, Any]]:
    ctx = item.get("performance_context") or {}
    # A live heartbeat does not lift a market-input data pause the owner has not resumed.
    if ctx.get("source_status") in {"stale", "unavailable"} or ctx.get("market_input_paused"):
        return None
    period = (ctx.get("metric_periods") or {}).get(metric) or {}
    scope = {"stage": item.get("deployment_stage"), "period": period,
             "unit": (ctx.get("metric_units") or {}).get(metric)}
    if metric == "pnl":
        if not all(ctx.get(key) for key in ("pnl_currency", "pnl_period_start_at", "pnl_at", "pnl_definition")):
            return None
        scope["definition"] = ctx["pnl_definition"]
        # Ledger return-on-capital comparisons compete within one (stage, currency, definition)
        # cohort even when personas started on different dates within the period.
        if (
            ctx["pnl_definition"] == "fill_cash_ledger_mark_to_market"
            and _pulse_number(item.get("return_on_capital")) is not None
        ):
            scope["period"] = {"basis": "return_on_capital"}
            scope["basis"] = "return_on_capital"
            # The ratio is dimensionless; retain currency as a cohort key.
            scope["currency"] = ctx["pnl_currency"]
            scope["unit"] = "fraction"
    elif metric == "fill_rate":
        details = ctx.get("fill_rate_details") or {}
        window = details.get("window") or {}
        if window.get("start_at") and window.get("end_exclusive_at"):
            scope["period"] = window
        elif not period.get("as_of") or not period.get("window"):
            return None
        scope["basis"] = ctx.get("fill_rate_basis")
        scope["quantity_unit"] = details.get("unit")
    elif not period.get("as_of") or not (period.get("start_at") or period.get("window")):
        return None
    return scope


def _trading_pulse_metric_value(
    item: Dict[str, Any],
    metric: str,
) -> Optional[float]:
    if _pulse_comparison_scope(item, metric) is None:
        return None
    if metric == "pnl":
        ctx = item.get("performance_context") or {}
        if ctx.get("pnl_definition") == "fill_cash_ledger_mark_to_market":
            roc = _pulse_number(item.get("return_on_capital"))
            if roc is not None:
                return roc
    for field in _TRADING_PULSE_RANKING_METRIC_FIELDS.get(metric, (metric,)):
        value = _pulse_number(item.get(field))
        if value is not None:
            return value
    return None


def _trading_pulse_ranked_items(
    rankings: List[Dict[str, Any]],
    *,
    metric: str,
    descending: bool,
    limit: int,
    block_id: str,
) -> List[Dict[str, Any]]:
    present = [
        item for item in rankings
        if _trading_pulse_metric_value(item, metric) is not None
    ]
    ordered_present = sorted(
        present,
        key=lambda item: (
            _trading_pulse_metric_value(item, metric) or 0.0,
            str(item.get("runtimeId") or item.get("runtime_id") or ""),
        ),
        reverse=descending,
    )

    ranked: List[Dict[str, Any]] = []
    ranks_by_scope: Dict[str, int] = {}
    for index, item in enumerate(ordered_present[:limit], start=1):
        projected = dict(item)
        scope = _pulse_comparison_scope(item, metric)
        scope_key = json.dumps(scope, sort_keys=True)
        ranks_by_scope[scope_key] = ranks_by_scope.get(scope_key, 0) + 1
        projected["rank"] = ranks_by_scope[scope_key]
        projected["comparison_scope"] = scope
        projected["ranking_unit"] = scope["unit"]
        projected["ranking_block_id"] = block_id
        projected["ranking_metric"] = metric
        projected["ranking_metric_value"] = _trading_pulse_metric_value(item, metric)
        projected["ranking_eligible"] = True
        ranked.append(projected)
    return ranked


def _trading_pulse_ranking_missing_runtime_ids(
    rankings: List[Dict[str, Any]],
    metric: str,
) -> List[str]:
    return [
        str(item.get("runtimeId") or item.get("runtime_id") or "")
        for item in rankings
        if _trading_pulse_metric_value(item, metric) is None
        and str(item.get("runtimeId") or item.get("runtime_id") or "").strip()
    ]


def _build_management_trading_pulse_ranking_block(
    rankings: List[Dict[str, Any]],
    *,
    block_id: str,
    label: str,
    metric: str,
    descending: bool,
    limit: int,
    secondary_metric: Optional[str] = None,
) -> Dict[str, Any]:
    items = _trading_pulse_ranked_items(
        rankings,
        metric=metric,
        descending=descending,
        limit=limit,
        block_id=block_id,
    )
    missing_runtime_ids = _trading_pulse_ranking_missing_runtime_ids(rankings, metric)
    block: Dict[str, Any] = {
        "block_id": block_id,
        "label": label,
        "metric": metric,
        "sort_order": "desc" if descending else "asc",
        "items": items,
        "eligible_item_count": len(rankings) - len(missing_runtime_ids),
        "missing_metric_count": len(missing_runtime_ids),
        "missing_metric_runtime_ids": missing_runtime_ids,
        "ranking_basis": "within_comparison_scope",
        "metric_reasons": {str(item.get("runtime_id")): (item.get("performance_context") or {}).get("metric_reasons", {}).get(metric) or "comparison_scope_unverified" for item in rankings if _trading_pulse_metric_value(item, metric) is None},
    }
    if secondary_metric:
        block["secondary_metric"] = secondary_metric
    return block


def _build_management_trading_pulse_ranking_blocks(
    rankings: List[Dict[str, Any]],
    *,
    limit: int,
) -> List[Dict[str, Any]]:
    return [
        _build_management_trading_pulse_ranking_block(
            rankings,
            block_id="pnl-leaders",
            label="P&L Leaders",
            metric="pnl",
            descending=True,
            limit=limit,
        ),
        _build_management_trading_pulse_ranking_block(
            rankings,
            block_id="drawdown-control",
            label="Drawdown Control",
            metric="drawdown",
            descending=False,
            limit=limit,
        ),
        _build_management_trading_pulse_ranking_block(
            rankings,
            block_id="execution-quality",
            label="Execution Quality",
            metric="fill_rate",
            descending=True,
            limit=limit,
            secondary_metric="avg_slippage_bps",
        ),
        _build_management_trading_pulse_ranking_block(
            rankings,
            block_id="sharpe-leaders",
            label="Sharpe Leaders",
            metric="sharpe_ratio",
            descending=True,
            limit=limit,
        ),
    ]


# ---------------------------------------------------------------------------
# Management Domain Service Class
# ---------------------------------------------------------------------------

def _pulse_read_batch(reads: Mapping[Any, Callable[[], Any]]) -> Dict[Any, Tuple[bool, Any]]:
    """Overlap independent reads in the existing bounded owner pool.

    Keep at most 16 futures per batch, propagate caller/tenant/cache/deadline
    context, and join within the request deadline before projection. Failures
    retain the same per-source fallbacks as the sequential pulse composer.
    """
    results = {}
    items = list(reads.items())
    for offset in range(0, len(items), 16):
        remaining = remaining_management_read_budget()
        if remaining is not None and remaining <= 0.0:
            results.update((key, (False, None)) for key, _ in items[offset:])
            break
        futures = {key: submit_owner_read(_HEALTH_OWNER_READ_EXECUTOR, read)
                   for key, read in items[offset:offset + 16]}
        for key, future in futures.items():
            try:
                results[key] = (True, future.result(timeout=remaining_management_read_budget()))
            except Exception:
                future.cancel()
                results[key] = (False, None)
    return results


class ManagementService:
    """Consolidated management business domain operations and aggregators."""

    def __init__(
        self,
        get_read_store: Optional[Callable[[], Any]] = None,
        utc_now: Optional[Callable[[], str]] = None,
        ops_read_model_entry_fn: Optional[Callable[..., Any]] = None,
        read_store: Optional[Any] = None,
    ) -> None:
        self._get_read_store = get_read_store or ((lambda: read_store) if read_store is not None else None)
        self._utc_now = utc_now or _utc_now_rfc3339
        self._ops_read_model_entry_fn = ops_read_model_entry_fn

    def _resolve_store(self) -> Optional[Any]:
        override = _MANAGEMENT_STORE_OVERRIDE.get()
        if override is not None:
            return override
        if self._get_read_store is not None:
            try:
                return self._get_read_store()
            except Exception:
                return None
        return None

    # -----------------------------------------------------------------------
    # Purpose-built Management AI context accessors (MGMT-READ-001).
    #
    # These replace bare/generic read-surface access from Management AI
    # context collection with typed, owner-projection observations: an
    # unavailable domain returns an explicit degraded row instead of being
    # silently omitted or backed by seed data.
    # -----------------------------------------------------------------------
    # Maps a context subject to where its real availability lives inside
    # ReadSurfacePorts.get_surface_status(); subjects without an entry here
    # (e.g. incidents) have no upstream unconfigured/unavailable signal
    # distinct from "no records", so they keep the list-call-based inference.
    _DOMAIN_SURFACE_STATUS_PATH: Dict[str, Tuple[str, ...]] = {
        "runtime_bindings": ("persona_capital_runtime", "runtime"),
        "capital_pools": ("persona_capital_runtime", "capital"),
        "evolution_decisions": ("persona_capital_runtime", "evolution", "surfaces", "evolution_decisions"),
        "persona_allowed_actions": ("persona_capital_runtime", "persona"),
    }

    def _resolve_domain_surface_status(self, subject_type: str, store: Optional[Any]) -> Optional[Dict[str, Any]]:
        path = self._DOMAIN_SURFACE_STATUS_PATH.get(subject_type)
        if path is None or store is None or not hasattr(store, "get_surface_status"):
            return None
        try:
            node: Any = store.get_surface_status()
        except Exception:
            return None
        for key in path:
            if not isinstance(node, dict) or key not in node:
                return None
            node = node[key]
        return node if isinstance(node, dict) else None

    def _observed_at_freshness(self, observed_at: Optional[str]) -> Tuple[str, Optional[float]]:
        resolved_observed_at = observed_at or self._utc_now()
        parsed_observed_at = _parse_time(resolved_observed_at)
        if parsed_observed_at == datetime.min.replace(tzinfo=timezone.utc):
            return resolved_observed_at, None
        parsed_now = _parse_time(self._utc_now())
        return resolved_observed_at, max(0.0, (parsed_now - parsed_observed_at).total_seconds())

    def _context_observation(
        self,
        *,
        subject_type: str,
        status: str,
        owner: str,
        source_kind: str,
        subject_id: Optional[str] = None,
        source_version: Optional[str] = None,
        observed_at: Optional[str] = None,
        freshness_seconds: Optional[float] = None,
        degradation_reason: Optional[str] = None,
        correlation_id: Optional[str] = None,
        contributing_observations: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        if observed_at is not None and freshness_seconds is None:
            observed_at, freshness_seconds = self._observed_at_freshness(observed_at)
        return ManagementObservation(
            subject_type=subject_type,
            subject_id=subject_id or subject_type,
            status=status,
            owner=owner,
            source_kind=source_kind,
            source_version=source_version,
            observed_at=observed_at,
            freshness_seconds=freshness_seconds,
            degradation_reason=degradation_reason,
            correlation_id=correlation_id,
            contributing_observations=contributing_observations or [],
        ).model_dump()

    _STATUS_RANK: Dict[str, int] = {"ok": 0, "degraded": 1, "unavailable": 2}

    @staticmethod
    def _record_provenance(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        # Every provenance-bearing record, not just the first: picking only
        # the first record let a healthy owner row that happened to sort
        # first hide a later owner's real degradation for the same subject
        # (and the reverse when reversed), so availability depended on
        # record order instead of the worst actual observation.
        return [item for item in items if isinstance(item, dict) and "source_kind" in item]

    _RECORD_ID_KEYS = ("runtime_id", "binding_id", "pool_id", "decision_id", "incident_id", "id")

    @classmethod
    def _record_subject_id(cls, record: Dict[str, Any], subject_type: str) -> str:
        for key in cls._RECORD_ID_KEYS:
            value = record.get(key)
            if value:
                return str(value)
        return subject_type

    def _typed_context_list(
        self,
        method_name: str,
        *,
        subject_type: str,
        owner: str,
        args: Tuple[Any, ...] = (),
        kwargs: Optional[Dict[str, Any]] = None,
        load_records: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
        empty_read_is_ok: Union[bool, Callable[[], bool]] = False,
        empty_read_reason: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        # ``empty_read_is_ok`` is only for a caller whose load_records raises on
        # a failed owner read, so that an empty list can only be a real empty.
        # A callable is asked after the read, for a read that learns only while
        # it runs whether it can tell an empty result from a failed one.
        # ``empty_read_reason`` names why an empty read that cannot be told
        # apart from a failure is reported degraded.
        store = self._resolve_store()
        domain_status = self._resolve_domain_surface_status(subject_type, store)
        if domain_status is not None and domain_status.get("status") == "unavailable":
            return [], self._context_observation(
                subject_type=subject_type,
                status="unavailable",
                owner=owner,
                source_kind="unavailable",
                degradation_reason=domain_status.get("message")
                or f"{subject_type} read surface is unavailable or unconfigured.",
            )
        if load_records is None and (store is None or not hasattr(store, method_name)):
            return [], self._context_observation(
                subject_type=subject_type,
                status="unavailable",
                owner=owner,
                source_kind="unavailable",
                degradation_reason=f"{subject_type} read surface is unavailable or unconfigured.",
            )
        try:
            items = list(
                (load_records() if load_records is not None else getattr(store, method_name)(*args, **(kwargs or {})))
                or []
            )
        except Exception as exc:
            return [], self._context_observation(
                subject_type=subject_type,
                status="unavailable",
                owner=owner,
                source_kind="unavailable",
                degradation_reason=f"{subject_type} read failed: {exc}",
            )
        # Authorization scoping (e.g. tenant filtering) must happen before any
        # owner/provenance derivation below, or a foreign owner's provenance
        # (or presence) can leak into the caller's observation even when the
        # caller's own scoped record count is zero.
        if record_filter is not None:
            items = record_filter(items)
        # A separately probed domain_status can go stale relative to the read
        # that just happened (e.g. a flaky provider that answered the probe
        # but then failed on the actual list call and swallowed the error).
        # Only a non-empty read outcome is trusted as "ok"; any empty result
        # fails closed instead of inheriting a possibly-stale healthy probe.
        if items:
            status = "ok"
        elif domain_status is not None and domain_status.get("status") == "unavailable":
            status = "unavailable"
        elif (
            (empty_read_is_ok() if callable(empty_read_is_ok) else empty_read_is_ok)
            and (domain_status is None or domain_status.get("status") == "ok")
        ):
            status = "ok"
        else:
            status = "degraded"
        return items, self._observation_from_items(
            items,
            subject_type=subject_type,
            owner=owner,
            status=status,
            not_ok_degradation_reason=(domain_status or {}).get("message")
            or empty_read_reason
            or f"{subject_type} read returned no records despite a healthy status probe.",
        )

    def _observation_from_items(
        self,
        items: List[Dict[str, Any]],
        *,
        subject_type: str,
        owner: str,
        status: str,
        not_ok_degradation_reason: str,
    ) -> Dict[str, Any]:
        provenance_records = self._record_provenance(items)
        if provenance_records:
            # An owner-reported status/degradation_reason on the records
            # themselves is real observation truth and must not be
            # overridden by the count-derived status below (e.g. a
            # non-empty batch of rows that an owner itself marked
            # unavailable is not "ok"). Aggregate across every
            # provenance-bearing record instead of only the first one, so a
            # later owner's degradation is never masked by an earlier
            # owner's healthy row -- the worst reported status wins
            # independent of record order.
            worst = max(
                provenance_records,
                key=lambda record: self._STATUS_RANK.get(str(record.get("status") or status), 0),
            )
            worst_status = str(worst.get("status") or status)
            degradation_reasons = [
                str(record.get("degradation_reason"))
                for record in provenance_records
                if record.get("degradation_reason")
                and str(record.get("status") or status) != "ok"
            ]
            # The aggregate above reports only the single worst-status
            # winner, which silently drops a second same-tenant owner's
            # identity/version/correlation/observed_at when more than one
            # record contributes (e.g. two distinct unavailable owners).
            # Carry an identifiable typed observation for every
            # provenance-bearing record so no contributing owner is
            # discarded regardless of row order or mixed statuses.
            contributing_observations = [
                self._context_observation(
                    subject_type=subject_type,
                    subject_id=self._record_subject_id(record, subject_type),
                    status=str(record.get("status") or status),
                    owner=str(record.get("owner") or owner),
                    source_kind=str(record.get("source_kind") or "live"),
                    source_version=record.get("source_version"),
                    observed_at=record.get("observed_at"),
                    degradation_reason=record.get("degradation_reason"),
                    correlation_id=record.get("correlation_id"),
                )
                for record in provenance_records
            ]
            return self._context_observation(
                subject_type=subject_type,
                status=worst_status,
                owner=str(worst.get("owner") or owner),
                source_kind=str(worst.get("source_kind") or "live"),
                source_version=worst.get("source_version"),
                observed_at=worst.get("observed_at"),
                degradation_reason="; ".join(degradation_reasons) or worst.get("degradation_reason"),
                correlation_id=worst.get("correlation_id"),
                contributing_observations=contributing_observations,
            )
        if status == "ok":
            return self._context_observation(
                subject_type=subject_type,
                status=status,
                owner=owner,
                source_kind="live",
            )
        # No record carried provenance to explain a non-ok outcome (e.g. a
        # provider that answered a healthy status probe and then silently
        # returned nothing on the real read): report the degradation
        # explicitly instead of a bare "live"/None pairing that reads as
        # healthy.
        return self._context_observation(
            subject_type=subject_type,
            status=status,
            owner=owner,
            source_kind="unavailable",
            degradation_reason=not_ok_degradation_reason,
        )

    def observation_from_records(
        self,
        records: List[Dict[str, Any]],
        *,
        subject_type: str,
        owner: str = "management_ai_context",
    ) -> Dict[str, Any]:
        """Derive an owner observation from a record list that was already
        fetched by the caller (e.g. a merged/combined read), instead of
        issuing another store read. An owner-reported status/degradation on
        any record is preserved verbatim; an empty list without provenance
        reports degraded instead of a bare "ok"/None pairing."""
        status = "ok" if records else "degraded"
        return self._observation_from_items(
            records,
            subject_type=subject_type,
            owner=owner,
            status=status,
            not_ok_degradation_reason=f"{subject_type} read returned no records.",
        )

    def get_context_runtime_bindings(
        self,
        *,
        owner: str = "management_ai_context",
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        return self._typed_context_list(
            "list_runtime_bindings", subject_type="runtime_bindings", owner=owner, record_filter=record_filter
        )

    def get_context_capital_pools(
        self,
        *,
        owner: str = "management_ai_context",
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        return self._typed_context_list(
            "list_capital_pools", subject_type="capital_pools", owner=owner, record_filter=record_filter
        )

    def get_context_incidents(
        self,
        *,
        owner: str = "management_ai_context",
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        # Ask the incidents owner for its own open definition. The owner holds
        # thousands of resolved rows; reading them all would put history into
        # the evidence entities and the provider prompt.
        # The read raises on an owner failure (read_open_incidents asks the
        # owner for raise_on_error), so a successful empty open list is a real
        # empty and reads ok, while a failed read reads unavailable.
        def _load_open_incidents() -> List[Dict[str, Any]]:
            store = self._resolve_store()
            if store is None or not hasattr(store, "list_incidents"):
                raise RuntimeError("incidents read surface is unavailable or unconfigured")
            return read_open_incidents(store)

        return self._typed_context_list(
            "list_incidents",
            subject_type="incidents",
            owner=owner,
            load_records=_load_open_incidents,
            record_filter=record_filter,
            empty_read_is_ok=True,
        )

    def get_context_evolution_decisions(
        self,
        *,
        owner: str = "management_ai_context",
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        return self._typed_context_list(
            "list_evolution_decisions",
            subject_type="evolution_decisions",
            owner=owner,
            record_filter=record_filter,
        )

    def _build_context_telemetry_summary_result(
        self,
        runtime_id: str,
        summary: Optional[Dict[str, Any]],
        *,
        owner: Optional[str] = None,
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        observation_owner = owner or runtime_id or "management_ai_context"
        if summary is not None and record_filter is not None:
            scoped = record_filter([summary])
            summary = scoped[0] if scoped else None
        if summary is None:
            return None, self._context_observation(
                subject_type="telemetry",
                subject_id=runtime_id,
                status="degraded",
                owner=observation_owner,
                source_kind="live",
                degradation_reason="telemetry summary not found for this runtime.",
            )
        provenance_records = self._record_provenance([summary]) if isinstance(summary, dict) else []
        provenance = provenance_records[0] if provenance_records else None
        if provenance is not None:
            # As above: an owner-reported status/degradation_reason on the
            # summary itself is real observation truth, not overridden by
            # "a value came back" alone.
            return summary, self._context_observation(
                subject_type="telemetry",
                subject_id=runtime_id,
                status=str(provenance.get("status") or "ok"),
                owner=str(provenance.get("owner") or observation_owner),
                source_kind=str(provenance.get("source_kind") or "live"),
                source_version=provenance.get("source_version"),
                observed_at=provenance.get("observed_at"),
                degradation_reason=provenance.get("degradation_reason"),
                correlation_id=provenance.get("correlation_id"),
            )
        return summary, self._context_observation(
            subject_type="telemetry",
            subject_id=runtime_id,
            status="ok",
            owner=observation_owner,
            source_kind="live",
        )

    def get_context_telemetry_summary(
        self, runtime_id: str, *, owner: Optional[str] = None,
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        observation_owner = owner or runtime_id or "management_ai_context"
        store = self._resolve_store()
        if store is None or not hasattr(store, "get_telemetry_summary") or not runtime_id:
            return None, self._context_observation(
                subject_type="telemetry",
                subject_id=runtime_id or "telemetry",
                status="unavailable",
                owner=observation_owner,
                source_kind="unavailable",
                degradation_reason="telemetry read surface is unavailable or unconfigured.",
            )
        try:
            summary = store.get_telemetry_summary(runtime_id)
        except Exception as exc:
            return None, self._context_observation(
                subject_type="telemetry",
                subject_id=runtime_id,
                status="unavailable",
                owner=observation_owner,
                source_kind="unavailable",
                degradation_reason=f"telemetry read failed: {exc}",
            )
        return self._build_context_telemetry_summary_result(
            runtime_id,
            summary,
            owner=owner,
            record_filter=record_filter,
        )

    def get_context_telemetry_summaries_for_runtimes(
        self,
        runtime_ids: Sequence[str],
        *,
        owner: Optional[str] = None,
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
        prefetched_by_runtime_id: Optional[Dict[str, Tuple[Optional[Dict[str, Any]], Dict[str, Any]]]] = None,
    ) -> Dict[str, Tuple[Optional[Dict[str, Any]], Dict[str, Any]]]:
        ordered_runtime_ids: List[str] = []
        seen_runtime_ids: Set[str] = set()
        for raw_id in runtime_ids:
            clean_id = str(raw_id or "").strip()
            if clean_id and clean_id not in seen_runtime_ids:
                seen_runtime_ids.add(clean_id)
                ordered_runtime_ids.append(clean_id)
        if not ordered_runtime_ids:
            return {}

        results: Dict[str, Tuple[Optional[Dict[str, Any]], Dict[str, Any]]] = {}
        remaining_runtime_ids: List[str] = []
        for runtime_id in ordered_runtime_ids:
            if prefetched_by_runtime_id is not None and runtime_id in prefetched_by_runtime_id:
                raw_summary, raw_obs = prefetched_by_runtime_id[runtime_id]
                if raw_summary is None:
                    obs_copy = dict(raw_obs)
                    if owner:
                        obs_copy["owner"] = owner
                    results[runtime_id] = (None, obs_copy)
                else:
                    results[runtime_id] = self._build_context_telemetry_summary_result(
                        runtime_id,
                        raw_summary,
                        owner=owner,
                        record_filter=record_filter,
                    )
            else:
                remaining_runtime_ids.append(runtime_id)

        if remaining_runtime_ids:
            store = self._resolve_store()
            list_summaries_fn = (
                getattr(store, "list_telemetry_summaries", None) if store is not None else None
            )
            if callable(list_summaries_fn):
                try:
                    raw_summaries = list_summaries_fn()
                except Exception as exc:
                    for runtime_id in remaining_runtime_ids:
                        observation_owner = owner or runtime_id or "management_ai_context"
                        results[runtime_id] = (
                            None,
                            self._context_observation(
                                subject_type="telemetry",
                                subject_id=runtime_id,
                                status="unavailable",
                                owner=observation_owner,
                                source_kind="unavailable",
                                degradation_reason=f"telemetry read failed: {exc}",
                            ),
                        )
                else:
                    if isinstance(raw_summaries, Mapping):
                        summary_items: Sequence[Any] = list(raw_summaries.values())
                    elif isinstance(raw_summaries, Sequence) and not isinstance(
                        raw_summaries, (str, bytes, bytearray)
                    ):
                        summary_items = raw_summaries
                    else:
                        summary_items = list(raw_summaries or [])
                    by_runtime_id: Dict[str, Dict[str, Any]] = {}
                    for item in summary_items:
                        if not isinstance(item, dict):
                            continue
                        for candidate_key in ("runtime_id", "id", "runtimeId"):
                            candidate_id = str(item.get(candidate_key) or "").strip()
                            if candidate_id and candidate_id not in by_runtime_id:
                                by_runtime_id[candidate_id] = item
                    for runtime_id in remaining_runtime_ids:
                        results[runtime_id] = self._build_context_telemetry_summary_result(
                            runtime_id,
                            by_runtime_id.get(runtime_id),
                            owner=owner,
                            record_filter=record_filter,
                        )
            else:
                for runtime_id in remaining_runtime_ids:
                    results[runtime_id] = self.get_context_telemetry_summary(
                        runtime_id,
                        owner=owner,
                        record_filter=record_filter,
                    )

        return {runtime_id: results[runtime_id] for runtime_id in ordered_runtime_ids}

    def _typed_persona_owner_list(
        self,
        subject_type: str,
        persona_id: str,
        *,
        owner: str,
        strict_method: str,
        fallback_method: str,
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Read one persona's rows through the store read that raises.

        ``fallback_method`` is the swallowing read: it returns [] for an owner
        failure as well as for a real empty, so an empty result from it can
        not be told apart and keeps the degraded rule. ``strict_method`` raises
        on an owner failure, so its empty result is a real empty, except when
        the owner behind it is not wired (``OwnerReadUnconfiguredError``): that
        read is not proof of an empty owner and is read through the fallback.
        """
        store = self._resolve_store()
        if store is None or not hasattr(store, strict_method):
            return self._typed_context_list(
                fallback_method,
                subject_type=subject_type,
                owner=owner,
                args=(persona_id,),
                record_filter=record_filter,
                empty_read_reason=(
                    f"{subject_type} read returned no records: {fallback_method} cannot tell an "
                    "owner failure from an empty owner and this store has no read that raises."
                ),
            )
        read_can_tell = {"value": True}

        def _load() -> List[Dict[str, Any]]:
            try:
                return list(getattr(store, strict_method)(persona_id) or [])
            except OwnerReadUnconfiguredError:
                if not hasattr(store, fallback_method):
                    raise
                read_can_tell["value"] = False
                return list(getattr(store, fallback_method)(persona_id) or [])

        return self._typed_context_list(
            fallback_method,
            subject_type=subject_type,
            owner=owner,
            load_records=_load,
            record_filter=record_filter,
            empty_read_is_ok=lambda: read_can_tell["value"],
            empty_read_reason=(
                f"{subject_type} read returned no records: the owner behind {strict_method} is not "
                f"configured, so {fallback_method} cannot tell an owner failure from an empty owner."
            ),
        )

    def get_context_bindings_for_persona(
        self,
        persona_id: str,
        *,
        owner: Optional[str] = None,
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        return self._typed_persona_owner_list(
            "persona_bindings",
            persona_id,
            owner=owner or persona_id or "management_ai_context",
            strict_method="read_bindings_for_persona",
            fallback_method="get_bindings_for_persona",
            record_filter=record_filter,
        )

    def get_context_teaching_sessions_for_persona(
        self,
        persona_id: str,
        *,
        owner: Optional[str] = None,
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        return self._typed_persona_owner_list(
            "persona_teaching_sessions",
            persona_id,
            owner=owner or persona_id or "management_ai_context",
            strict_method="list_persona_teaching_sessions",
            fallback_method="get_teaching_sessions_for_persona",
            record_filter=record_filter,
        )

    def get_context_personas(
        self, load_records: Callable[[], List[Dict[str, Any]]], *,
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Observe the canonical persona/provisioning composition without losing failures."""
        return self._typed_context_list(
            "list_personas", subject_type="personas", owner="persona_fleet",
            load_records=load_records, record_filter=record_filter,
        )

    def get_context_sessions_for_persona(
        self, persona_id: str, *,
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        return self._typed_persona_owner_list(
            "persona_sessions",
            persona_id,
            owner=persona_id,
            strict_method="list_persona_sessions",
            fallback_method="get_sessions_for_persona",
            record_filter=record_filter,
        )

    def get_context_strategies_for_persona(
        self, persona_id: str, *,
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        # list_strategy_specs asks the strategy registry and raises a 503 on an
        # owner failure, so an empty result here is a persona with no strategy.
        return self._typed_context_list(
            "list_strategy_specs", subject_type="persona_strategies",
            owner=persona_id, kwargs={"persona_id": persona_id}, record_filter=record_filter,
            empty_read_is_ok=True,
        )

    def _typed_context_record(
        self, method_name: str, subject_type: str, subject_id: str, *,
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        try:
            record = getattr(self._resolve_store(), method_name)(subject_id)
        except Exception as exc:
            return None, self._context_observation(
                subject_type=subject_type, subject_id=subject_id, owner=subject_id,
                status="unavailable", source_kind="unavailable",
                degradation_reason=f"{subject_type} read failed: {exc}",
            )
        records = [record] if record else []
        if record_filter is not None:
            records = record_filter(records)
        return (records[0] if records else None), self.observation_from_records(
            records, subject_type=subject_type, owner=subject_id,
        )

    def get_context_capital_pool(
        self, pool_id: str, *,
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        return self._typed_context_record(
            "get_capital_pool", "capital_pool", pool_id, record_filter=record_filter,
        )

    def get_context_persona_allowed_actions(
        self, persona_id: str, *,
        record_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        store = self._resolve_store()
        if store is None or not hasattr(store, "get_persona"):
            return self._typed_context_record(
                "get_persona_allowed_actions", "persona_allowed_actions", persona_id,
                record_filter=record_filter,
            )
        # Allowed actions are derived from a persona record and carry no
        # tenant of their own, so tenant scoping is applied to the persona the
        # actions are derived for. The three outcomes stay apart: an owner read
        # failure is unavailable, a persona the owner does not hold is
        # degraded, and a held persona with no action is a real empty set.
        subject_type = "persona_allowed_actions"

        def _unavailable(reason: str) -> Tuple[None, Dict[str, Any]]:
            return None, self._context_observation(
                subject_type=subject_type, subject_id=persona_id, owner=persona_id,
                status="unavailable", source_kind="unavailable", degradation_reason=reason,
            )

        domain_status = self._resolve_domain_surface_status(subject_type, store)
        if domain_status is not None and domain_status.get("status") == "unavailable":
            return _unavailable(
                domain_status.get("message") or f"{subject_type} read surface is unavailable or unconfigured."
            )
        try:
            persona = store.get_persona(persona_id)
            actions = store.get_persona_allowed_actions(persona_id) if persona else None
        except Exception as exc:
            return _unavailable(f"{subject_type} read failed: {exc}")
        held = [persona] if persona else []
        if record_filter is not None:
            held = record_filter(held)
        if not held or actions is None:
            return None, self._context_observation(
                subject_type=subject_type, subject_id=persona_id, owner=persona_id,
                status="degraded", source_kind="unavailable",
                degradation_reason=f"persona {persona_id} is not held by the persona owner.",
            )
        return actions, self._observation_from_items(
            [actions], subject_type=subject_type, owner=persona_id, status="ok",
            not_ok_degradation_reason=f"{subject_type} read returned no records.",
        )

    def _build_context_monitoring_session_result(
        self,
        runtime_id: str,
        session: Optional[Dict[str, Any]],
        *,
        owner: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        observation_owner = owner or runtime_id or "management_ai_context"
        provenance_records = self._record_provenance([session]) if isinstance(session, dict) else []
        provenance = provenance_records[0] if provenance_records else None
        if provenance is not None:
            return session, self._context_observation(
                subject_type="paper_runtime_monitoring",
                subject_id=runtime_id,
                status=str(provenance.get("status") or "ok"),
                owner=str(provenance.get("owner") or observation_owner),
                source_kind=str(provenance.get("source_kind") or "live"),
                source_version=provenance.get("source_version"),
                observed_at=provenance.get("observed_at"),
                degradation_reason=provenance.get("degradation_reason"),
                correlation_id=provenance.get("correlation_id"),
            )
        return session, self._context_observation(
            subject_type="paper_runtime_monitoring",
            subject_id=runtime_id,
            status="ok",
            owner=observation_owner,
            source_kind="live",
        )

    def get_context_monitoring_session(
        self, runtime_id: str, binding_id: str, *, owner: Optional[str] = None
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        observation_owner = owner or runtime_id or "management_ai_context"
        store = self._resolve_store()
        if store is None or not hasattr(store, "get_paper_runtime_monitoring_session") or not runtime_id:
            return None, self._context_observation(
                subject_type="paper_runtime_monitoring",
                subject_id=runtime_id or "paper_runtime_monitoring",
                status="unavailable",
                owner=observation_owner,
                source_kind="unavailable",
                degradation_reason="paper runtime monitoring read surface is unavailable or unconfigured.",
            )
        try:
            session = store.get_paper_runtime_monitoring_session(
                runtime_id=runtime_id, binding_id=binding_id
            )
        except Exception as exc:
            return None, self._context_observation(
                subject_type="paper_runtime_monitoring",
                subject_id=runtime_id,
                status="unavailable",
                owner=observation_owner,
                source_kind="unavailable",
                degradation_reason=f"paper runtime monitoring read failed: {exc}",
            )
        return self._build_context_monitoring_session_result(
            runtime_id, session, owner=owner
        )

    def get_context_monitoring_sessions_for_bindings(
        self,
        runtime_bindings: Sequence[Dict[str, Any]],
        *,
        owner: Optional[str] = None,
    ) -> Dict[Tuple[str, str], Tuple[Optional[Dict[str, Any]], Dict[str, Any]]]:
        ordered_keys: List[Tuple[str, str]] = []
        seen_keys: Set[Tuple[str, str]] = set()
        for binding in runtime_bindings:
            if not isinstance(binding, dict):
                continue
            runtime_id = str(binding.get("runtime_id") or binding.get("id") or "")
            binding_id = str(
                binding.get("runtime_binding_id")
                or binding.get("binding_id")
                or binding.get("id")
                or ""
            )
            key = (runtime_id, binding_id)
            if key not in seen_keys:
                seen_keys.add(key)
                ordered_keys.append(key)
        if not ordered_keys:
            return {}

        store = self._resolve_store()
        results: Dict[Tuple[str, str], Tuple[Optional[Dict[str, Any]], Dict[str, Any]]] = {}
        list_sessions_fn = (
            getattr(store, "list_paper_runtime_monitoring_sessions", None)
            if store is not None
            else None
        )
        if callable(list_sessions_fn):
            try:
                raw_sessions = list_sessions_fn()
            except Exception as exc:
                for runtime_id, binding_id in ordered_keys:
                    observation_owner = owner or runtime_id or "management_ai_context"
                    if not runtime_id:
                        results[(runtime_id, binding_id)] = self.get_context_monitoring_session(
                            runtime_id, binding_id, owner=owner
                        )
                    else:
                        results[(runtime_id, binding_id)] = (
                            None,
                            self._context_observation(
                                subject_type="paper_runtime_monitoring",
                                subject_id=runtime_id,
                                status="unavailable",
                                owner=observation_owner,
                                source_kind="unavailable",
                                degradation_reason=f"paper runtime monitoring read failed: {exc}",
                            ),
                        )
            else:
                if isinstance(raw_sessions, Mapping):
                    session_items: Sequence[Any] = list(raw_sessions.values())
                elif isinstance(raw_sessions, Sequence) and not isinstance(
                    raw_sessions, (str, bytes, bytearray)
                ):
                    session_items = raw_sessions
                else:
                    session_items = list(raw_sessions or [])
                sessions = [
                    dict(item)
                    for item in session_items
                    if isinstance(item, Mapping)
                ]
                for runtime_id, binding_id in ordered_keys:
                    if not runtime_id:
                        results[(runtime_id, binding_id)] = self.get_context_monitoring_session(
                            runtime_id, binding_id, owner=owner
                        )
                        continue
                    runtime_id_str = runtime_id.strip()
                    binding_id_str = binding_id.strip()
                    matched_session: Optional[Dict[str, Any]] = None
                    for session in sessions:
                        s_runtime_id = str(session.get("runtime_id") or "").strip()
                        s_binding_id = str(
                            session.get("binding_id")
                            or session.get("runtime_binding_id")
                            or ""
                        ).strip()
                        if binding_id_str and s_binding_id == binding_id_str:
                            matched_session = session
                            break
                        if runtime_id_str and s_runtime_id == runtime_id_str:
                            matched_session = session
                            break
                    results[(runtime_id, binding_id)] = (
                        self._build_context_monitoring_session_result(
                            runtime_id, matched_session, owner=owner
                        )
                    )
        else:
            for runtime_id, binding_id in ordered_keys:
                results[(runtime_id, binding_id)] = self.get_context_monitoring_session(
                    runtime_id, binding_id, owner=owner
                )

        return results

    def get_context_rollbacks(
        self, runtime_id: str, *, owner: Optional[str] = None
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        observation_owner = owner or runtime_id or "management_ai_context"
        store = self._resolve_store()
        if store is None or not hasattr(store, "get_rollbacks") or not runtime_id:
            return [], self._context_observation(
                subject_type="rollbacks",
                subject_id=runtime_id or "rollbacks",
                status="unavailable",
                owner=observation_owner,
                source_kind="unavailable",
                degradation_reason="rollback read surface is unavailable or unconfigured.",
            )
        try:
            # A non-raising empty rollback list cannot be told apart from a
            # genuinely unavailable owner; the real ReadSurfacePorts.get_rollbacks
            # now raises when the underlying owner read reports unavailable
            # instead of returning a false-healthy empty list.
            rollbacks = list(store.get_rollbacks(runtime_id) or [])
        except Exception as exc:
            return [], self._context_observation(
                subject_type="rollbacks",
                subject_id=runtime_id,
                status="unavailable",
                owner=observation_owner,
                source_kind="unavailable",
                degradation_reason=f"rollback read failed: {exc}",
            )
        provenance_records = self._record_provenance(rollbacks)
        if provenance_records:
            # An owner-reported status/degradation_reason on a rollback record
            # itself is real observation truth (e.g. a rollback owner marked
            # unavailable) and must not be overridden by the bare "read
            # succeeded" status below. Aggregate across every
            # provenance-bearing record, worst status wins, same as the other
            # typed accessors in _typed_context_list.
            worst = max(
                provenance_records,
                key=lambda record: self._STATUS_RANK.get(str(record.get("status") or "ok"), 0),
            )
            worst_status = str(worst.get("status") or "ok")
            degradation_reasons = [
                str(record.get("degradation_reason"))
                for record in provenance_records
                if record.get("degradation_reason")
                and str(record.get("status") or "ok") != "ok"
            ]
            contributing_observations = [
                self._context_observation(
                    subject_type="rollbacks",
                    subject_id=self._record_subject_id(record, "rollbacks"),
                    status=str(record.get("status") or "ok"),
                    owner=str(record.get("owner") or observation_owner),
                    source_kind=str(record.get("source_kind") or "live"),
                    source_version=record.get("source_version"),
                    observed_at=record.get("observed_at"),
                    degradation_reason=record.get("degradation_reason"),
                    correlation_id=record.get("correlation_id"),
                )
                for record in provenance_records
            ]
            return rollbacks, self._context_observation(
                subject_type="rollbacks",
                subject_id=runtime_id,
                status=worst_status,
                owner=str(worst.get("owner") or observation_owner),
                source_kind=str(worst.get("source_kind") or "live"),
                source_version=worst.get("source_version"),
                observed_at=worst.get("observed_at"),
                degradation_reason="; ".join(degradation_reasons) or worst.get("degradation_reason"),
                correlation_id=worst.get("correlation_id"),
                contributing_observations=contributing_observations,
            )
        # Same-request owner read outcome: verified rows with unresolved sibling
        # provenance are partial (degraded), never a healthy "ok".
        source_fn = getattr(store, "dataset_source", None)
        if callable(source_fn):
            try:
                owner_source = str(source_fn("all_rollbacks"))
            except Exception:
                owner_source = "unavailable"
            if owner_source in ("unavailable", "missing"):
                return rollbacks, self._context_observation(
                    subject_type="rollbacks",
                    subject_id=runtime_id,
                    status="degraded" if rollbacks else "unavailable",
                    owner=observation_owner,
                    source_kind="unavailable",
                    degradation_reason=(
                        "rollback owner provenance is partially unresolved; "
                        "only verified rows are shown."
                        if rollbacks
                        else "rollback owner read is unavailable."
                    ),
                )
        return rollbacks, self._context_observation(
            subject_type="rollbacks",
            subject_id=runtime_id,
            status="ok",
            owner=observation_owner,
            source_kind="live",
        )

    # -----------------------------------------------------------------------
    # 1. Shell Summary
    # -----------------------------------------------------------------------
    def _shell_summary_jobs_read(self, store: Any, degraded_state: bool) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Bounded active-job read; the surface is decided by this read, not a dataset lookup."""
        if store is not None and not hasattr(store, "list_jobs_bff") and hasattr(store, "list_records"):
            # Store without the typed job port: its generic record read is the only job read there is.
            try:
                res = store.list_records("jobs")
            except Exception as exc:
                return [], {"status": "unavailable", "source": "service_store",
                            "message": f"jobs read failed: {type(exc).__name__}"}
            avail, items = res if isinstance(res, tuple) else (True, res)
            if not avail:
                return [], {"status": "unavailable", "source": "service_store"}
            return [r for r in (items or []) if isinstance(r, dict)], {
                "status": "degraded" if degraded_state else "ok", "source": "service_store"}
        if store is None or not hasattr(store, "list_jobs_bff"):
            return [], {"status": "unavailable", "source": "missing"}
        budget = _shell_summary_jobs_budget_seconds()
        diagnostics: Dict[str, Any] = {}
        kwargs: Dict[str, Any] = {
            "diagnostics": diagnostics,
            "statuses": sorted(_SHELL_SUMMARY_ACTIVE_JOB_STATES),
            "page_size": _SHELL_SUMMARY_JOBS_PAGE_SIZE,
            "deadline_seconds": budget,
        }
        try:
            accepted = inspect.signature(store.list_jobs_bff).parameters
            if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in accepted.values()):
                kwargs = {k: v for k, v in kwargs.items() if k in accepted}
            rows_ = store.list_jobs_bff(**kwargs)
        except Exception as exc:
            return [], {"status": "unavailable", "source": "service_client",
                        "message": f"jobs read failed: {type(exc).__name__}"}
        items = [r for r in (rows_ or []) if isinstance(r, dict)]
        if "healthy_sources" not in diagnostics:
            # Narrow stand-in store with no per-source diagnostics: the read itself succeeded.
            return items, {"status": "degraded" if degraded_state else "ok", "source": "service_store"}
        healthy = list(diagnostics.get("healthy_sources") or [])
        failed = dict(diagnostics.get("degraded_sources") or {})
        configured = list(diagnostics.get("configured_sources") or [])
        if not configured and not healthy:
            return [], {"status": "unavailable", "source": "missing",
                        "message": "no job source is configured.", "degraded_sources": failed}
        if not healthy:
            return [], {"status": "unavailable", "source": "service_client",
                        "message": "every configured job source failed.", "degraded_sources": failed}
        # A source reported "truncated" still answered; only unconfigured/failed ones degrade.
        if failed or degraded_state:
            surface: Dict[str, Any] = {"status": "degraded", "source": "bff_composed"}
            if failed:
                surface["degraded_sources"] = failed
                surface["message"] = "Partial job source degradation (" + ", ".join(
                    f"{k}={v}" for k, v in failed.items()) + ")."
            return items, surface
        return items, {"status": "ok", "source": "bff_composed"}

    @request_read_scope()
    def build_shell_summary_counts(self, ttl_seconds: float = 5.0) -> Dict[str, Any]:
        now_str = self._utc_now()
        now_mono = time.monotonic()
        store = self._resolve_store()

        # The jobs read runs with the caller's authorization, so a cached result
        # (healthy or failed) must only ever be served to that same caller.
        caller_key = _shell_summary_caller_key()
        with _SHELL_SUMMARY_COUNT_CACHE_LOCK:
            cached = _SHELL_SUMMARY_COUNT_CACHE.get("latest")
            if cached and (now_mono - cached.get("cached_at", 0.0) < ttl_seconds):
                if cached.get("store_id") == id(store) and cached.get("caller_key") == caller_key:
                    return cached["payload"]

        degraded_state = os.getenv("BFF_READ_SURFACE_STATE", "fresh") in {"degraded", "stale"}

        def surface_for(dataset: str, failed: bool = False) -> Dict[str, Any]:
            source = "missing"
            if store is not None:
                source = str(store.dataset_source(dataset)) if hasattr(store, "dataset_source") else "service_store"
            status = "ok"
            if failed or source in {"missing", "unavailable"}:
                status = "unavailable"
            elif degraded_state or source == "local_snapshot":
                status = "degraded"
            return {"status": status, "source": source}

        def rows(dataset: str, *readers: Callable[[Any], Any]) -> List[Dict[str, Any]]:
            """Rows for one dataset via the first reader the store supports, or [] when unavailable."""
            sources[dataset] = surface_for(dataset)
            if sources[dataset]["status"] == "unavailable":
                return []
            for reader in readers:
                try:
                    res = reader(store)
                except AttributeError:
                    continue
                except Exception:
                    sources[dataset] = surface_for(dataset, failed=True)
                    return []
                avail, items = res if isinstance(res, tuple) else (True, res)
                return [r for r in (items or []) if avail and isinstance(r, dict)]
            return []

        def count(items: List[Dict[str, Any]], states: set, *fields: str) -> int:
            return sum(1 for r in items if str(next((r[f] for f in fields if r.get(f)), "")).strip().lower() in states)

        sources: Dict[str, Dict[str, Any]] = {}
        approvals = rows(
            "approval_queue_items",
            lambda st: st.list_approval_queue_items(),
            lambda st: st.list_approval_records(),
        )
        reviews = rows("governance_review_queue_items", lambda st: st.list_governance_review_queue_items())
        incidents = rows("incidents", lambda st: read_open_incidents(st))
        jobs, sources["jobs"] = self._shell_summary_jobs_read(store, degraded_state)
        pending_states = {"pending", "in_review"}
        pending_approvals = count(approvals, {*pending_states, "proposed", "under_review", "reviewed"}, "decision_state", "status")
        open_alerts = (
            count(incidents, {"open", "in_progress", "investigating"}, "status")
            + count(reviews, {*pending_states, "escalated"}, "status")
            + count(approvals, pending_states, "decision_state")
        )
        sources["kill_switch"] = surface_for("kill_switch")
        if sources["kill_switch"]["status"] != "unavailable" and hasattr(store, "get_kill_switch_status"):
            try:
                kill = store.get_kill_switch_status() or {}
                safe_mode = str(kill.get("safe_mode_status") or "").strip().lower()
                if (
                    kill.get("active")
                    or str(kill.get("status") or "").strip().lower() in {"triggered", "cooling_down"}
                    or safe_mode not in {"", "off", "released", "none", "null"}
                ):
                    open_alerts += 1
            except Exception:
                sources["kill_switch"] = surface_for("kill_switch", failed=True)
        running_jobs = count(jobs, {"running", "in_progress", "queued"}, "status")

        def group(name: str, keys: List[str], **extra: Any) -> Dict[str, Any]:
            surface = _aggregate_group_surface(name, [sources[k] for k in keys], snapshot_at=now_str)
            surface["freshness"] = {"computed_at": now_str, "ttl_seconds": ttl_seconds, "cache": "miss"}
            return {**surface, **extra}

        count_surfaces = {
            "pending_approvals": group("pending_approvals", ["approval_queue_items"]),
            "open_alerts": group(
                "open_alerts",
                ["incidents", "governance_review_queue_items", "approval_queue_items", "kill_switch"],
                source="bff_cheap_count",
            ),
            "running_jobs": {**sources["jobs"], "snapshot_at": now_str,
                             "freshness": {"computed_at": now_str, "ttl_seconds": ttl_seconds, "cache": "miss"}},
        }
        shell_surface = _aggregate_group_surface("shell_summary", list(count_surfaces.values()), snapshot_at=now_str)
        shell_surface["freshness"] = count_surfaces["running_jobs"]["freshness"]
        payload = {
            "counts": {
                "pending_approvals": pending_approvals,
                "running_jobs": running_jobs,
                "open_alerts": open_alerts,
            },
            "snapshot_at": now_str,
            "surfaces": {"shell_summary": shell_surface, **count_surfaces},
        }

        with _SHELL_SUMMARY_COUNT_CACHE_LOCK:
            _SHELL_SUMMARY_COUNT_CACHE["latest"] = {
                "cached_at": now_mono,
                "store_id": id(store),
                "caller_key": caller_key,
                "payload": payload,
            }
        return payload

    def get_shell_summary(self, identity: Any) -> Dict[str, Any]:
        count_payload = self.build_shell_summary_counts()
        checked_at = self._utc_now()
        op_id = getattr(identity, "operator_id", None) or getattr(identity, "user_id", "op-user")
        roles = list(getattr(identity, "roles", ["operator"]))
        session_kind = getattr(identity, "session_kind", "bearer")

        session_info = {
            "operator_id": str(op_id),
            "operatorId": str(op_id),
            "display_name": getattr(identity, "display_name", str(op_id)),
            "display_label": getattr(identity, "display_name", str(op_id)),
            "displayLabel": getattr(identity, "display_name", str(op_id)),
            "roles": roles,
            "session_kind": session_kind,
            "sessionKind": session_kind,
            "state": "active",
            "fresh": True,
            "mfa_verified": bool(getattr(identity, "mfa_verified", False)),
            "checked_at": checked_at,
        }

        return {
            "data": {
                "counts": count_payload["counts"],
                "session": session_info,
                "transport": {
                    "bff_status": "ok",
                    "service": "operator-bff",
                    "api_version": "0.2.0",
                },
            },
            "meta": {
                "snapshot_at": count_payload["snapshot_at"],
                "surfaces": count_payload["surfaces"],
            },
        }

    # -----------------------------------------------------------------------
    # 2. Operator Health Status
    # -----------------------------------------------------------------------
    def get_operator_health_status(self, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        snap = snapshot_at or self._utc_now()
        store = self._resolve_store()
        group_surfaces: Dict[str, Any] = {}
        default_kill_switch_state = {"status": "armed", "safe_mode_status": "off", "active": False}

        with request_read_scope():
            group_futures: Dict[str, Any] = {}
            warm_futures: List[Any] = []
            supported_groups: Set[str] = set()
            outer_remaining = remaining_management_read_budget()
            deadline_exhausted = outer_remaining is not None and outer_remaining <= 0.0
            if store is not None:
                if _is_unpatched_port_method(store, "list_governance_review_queue_items") and not deadline_exhausted:
                    raw_store = getattr(store, "_target", store)
                    for warm_name in ("list_deployment_plans", "list_evolution_decisions"):
                        if _is_unpatched_port_method(raw_store, warm_name):
                            _warm = submit_owner_read(_HEALTH_OWNER_READ_EXECUTOR, getattr(raw_store, warm_name), warm_key=warm_name)
                            if _warm is not None:
                                warm_futures.append(_warm)

                if hasattr(store, "list_runtime_bindings"):
                    supported_groups.add("runtime")
                    if not deadline_exhausted:
                        group_futures["runtime"] = submit_owner_read(_HEALTH_OWNER_READ_EXECUTOR, lambda: _cockpit_shared_runtime_bindings(store))
                if hasattr(store, "list_telemetry_summaries"):
                    supported_groups.add("telemetry")
                    if not deadline_exhausted:
                        def _read_telemetry() -> List[Dict[str, Any]]:
                            res = _cockpit_shared_telemetry_summaries(store)
                            return list(res.values()) if isinstance(res, dict) else (res or [])

                        group_futures["telemetry"] = submit_owner_read(_HEALTH_OWNER_READ_EXECUTOR, _read_telemetry)
                if hasattr(store, "list_incidents") or hasattr(store, "list_incident_alerts"):
                    supported_groups.add("incident")
                    if not deadline_exhausted:
                        def _read_incidents() -> List[Dict[str, Any]]:
                            if hasattr(store, "list_incidents"):
                                return read_open_incidents(store)
                            return store.list_incident_alerts() or []

                        group_futures["incident"] = submit_owner_read(_HEALTH_OWNER_READ_EXECUTOR, _read_incidents)
                if (
                    hasattr(store, "list_approval_queue_items")
                    or hasattr(store, "list_governance_review_queue_items")
                    or hasattr(store, "list_approval_records")
                ):
                    supported_groups.add("governance")
                    if not deadline_exhausted:
                        def _read_governance() -> List[Dict[str, Any]]:
                            items: List[Dict[str, Any]] = []
                            if hasattr(store, "list_approval_queue_items"):
                                items.extend(store.list_approval_queue_items() or [])
                            if hasattr(store, "list_governance_review_queue_items"):
                                items.extend(store.list_governance_review_queue_items() or [])
                            if not items and hasattr(store, "list_approval_records"):
                                items.extend(store.list_approval_records() or [])
                            return items

                        group_futures["governance"] = submit_owner_read(_HEALTH_OWNER_READ_EXECUTOR, _read_governance)
                if hasattr(store, "get_kill_switch_status"):
                    supported_groups.add("kill_switch")
                    if not deadline_exhausted:
                        group_futures["kill_switch"] = submit_owner_read(_HEALTH_OWNER_READ_EXECUTOR, store.get_kill_switch_status)

            done_futures: Set[Any] = set()
            if group_futures:
                outer_remaining = remaining_management_read_budget()
                group_timeout: Optional[float] = None
                if outer_remaining is not None:
                    if outer_remaining <= 0.0:
                        group_timeout = 0.0
                    else:
                        reserve = min(0.35, outer_remaining * 0.2)
                        group_timeout = remaining_management_read_budget(reserve_seconds=reserve)
                done_futures, pending_futures = _futures_wait(
                    list(group_futures.values()), timeout=group_timeout
                )
                for pending in pending_futures:
                    pending.cancel()
            for wf in warm_futures:
                if not wf.done():
                    wf.cancel()

            def _resolve_group(group_id: str, default: Any) -> Any:
                if group_id not in supported_groups:
                    group_surfaces[group_id] = {
                        "status": "unavailable",
                        "source": "missing" if store is None else "unsupported",
                    }
                    return default
                fut = group_futures.get(group_id)
                if deadline_exhausted or fut is None or fut not in done_futures:
                    group_surfaces[group_id] = {
                        "status": "unavailable",
                        "source": "management_read_timeout",
                        "reason": "read_timeout",
                    }
                    return default
                try:
                    val = fut.result()
                    group_surfaces[group_id] = {"status": "ok", "source": "store"}
                    return val if val is not None else default
                except Exception as exc:
                    if isinstance(exc, (TimeoutError, _FuturesTimeoutError)) or "timeout" in type(exc).__name__.lower():
                        group_surfaces[group_id] = {
                            "status": "unavailable",
                            "source": "management_read_timeout",
                            "reason": "read_timeout",
                        }
                    else:
                        group_surfaces[group_id] = {
                            "status": "unavailable",
                            "source": "error",
                            "reason": "read_error",
                        }
                    return default

            def _group_read_failed(group_id: str) -> bool:
                return group_surfaces[group_id].get("status") == "unavailable"

            def _failure_details(group_id: str) -> Dict[str, Any]:
                surface = group_surfaces[group_id]
                return {
                    "read_available": False,
                    "unavailable_reason": surface.get("reason") or surface.get("source"),
                    "unavailable_source": surface.get("source"),
                }

            def _unknown_summary(group_id: str, subject: str) -> str:
                reason = group_surfaces[group_id].get("reason") or group_surfaces[group_id].get("source")
                return f"{subject} unknown: owner read unavailable ({reason})."

            # 1. Runtime group (trading-scope runtimes when persona directory + persona bindings exist)
            runtime_bindings: List[Dict[str, Any]] = _resolve_group("runtime", [])
            runtime_failed = _group_read_failed("runtime")
            raw_personas_for_health: List[Dict[str, Any]] = []
            has_persona_runtime_scope = (
                not runtime_failed
                and store is not None
                and hasattr(store, "list_personas")
                and any(isinstance(b, dict) and b.get("persona_id") for b in runtime_bindings)
            )
            admitted_health_bindings: List[Dict[str, Any]] = []
            health_personas_by_id: Dict[str, Dict[str, Any]] = {}
            persona_directory_unavailable = False
            if has_persona_runtime_scope:
                try:
                    fetched = shared_persona_directory_list(store, lambda: store.list_personas(), trading_scope_bindings(runtime_bindings))
                    if isinstance(fetched, list):
                        raw_personas_for_health = [p for p in fetched if isinstance(p, dict)]
                except Exception:
                    raw_personas_for_health = []
                if raw_personas_for_health:
                    caller_t = selected_tenant.get()
                    if authorization.get():
                        try:
                            caller_t = verified_caller_tenant()
                        except Exception:
                            pass
                    any_b_tenant = any(
                        isinstance(b, dict)
                        and (
                            b.get("tenant_id") not in (None, "")
                            or (isinstance(b.get("metadata"), dict) and b["metadata"].get("tenant_id") not in (None, ""))
                        )
                        for b in runtime_bindings
                    )
                    any_p_matches = bool(caller_t) and any(
                        str(p.get("tenant_id") or "").strip() == str(caller_t)
                        for p in raw_personas_for_health
                    )
                    eff_t = str(caller_t) if (caller_t and (any_p_matches or any_b_tenant)) else None
                    scope_res = admit_trading_scope(
                        raw_personas_for_health,
                        runtime_bindings,
                        tenant_id=eff_t,
                        require_binding_tenant=bool(eff_t and any_b_tenant),
                    )
                    admitted_health_bindings = scope_res["admitted_bindings"]
                    health_personas_by_id = scope_res["personas_by_id"]
                else:
                    # Do not substitute all-population bindings for an unknown
                    # trading roster when the directory timed out or failed.
                    persona_directory_unavailable = True
                    group_surfaces["runtime"] = {
                        "status": "degraded", "source": "persona_directory",
                        "reason": "persona_directory_unavailable",
                    }

            if runtime_failed or persona_directory_unavailable:
                runtime_group = {
                    "group_id": "runtime",
                    "label": _HEALTH_GROUP_LABELS["runtime"],
                    "status": group_surfaces["runtime"]["status"],
                    "summary": _unknown_summary("runtime", "Runtime counts"),
                    "details": {"total_runtimes": None, "active_runtimes": None, **_failure_details("runtime")},
                    "target_refs": [{"label": "Runtime State", "href": "/api/v1/operator/runtime-state"}],
                }
            elif has_persona_runtime_scope:
                session_info = taiwan_session_state(snap)
                total_trading = len(admitted_health_bindings)
                active_trading = sum(
                    1 for b in admitted_health_bindings
                    if str(b.get("status") or "").strip().lower() in {"active", "running"}
                )
                paused_trading = sum(
                    1 for b in admitted_health_bindings
                    if str(b.get("status") or "").strip().lower() in {"paused", "pending_pause"}
                )
                in_session = bool(session_info["in_session"])
                attention_required = bool(in_session and total_trading > 0 and active_trading == 0)
                if attention_required:
                    rt_status = "degraded"
                    expected_state = "running_in_session"
                    rt_summary = (
                        f"0 of {total_trading} trading runtime(s) running during Taiwan session (attention required)."
                    )
                elif not in_session and total_trading > 0 and active_trading == 0 and paused_trading == total_trading:
                    rt_status = group_surfaces["runtime"]["status"]
                    expected_state = "paused_outside_session"
                    rt_summary = (
                        f"0 of {total_trading} trading runtime(s) running "
                        f"({paused_trading} paused outside Taiwan session, expected)."
                    )
                elif total_trading > 0:
                    rt_status = group_surfaces["runtime"]["status"]
                    expected_state = "running" if active_trading > 0 else "paused"
                    rt_summary = f"{active_trading} of {total_trading} trading runtime(s) running."
                else:
                    rt_status = group_surfaces["runtime"]["status"]
                    expected_state = "no_trading_runtimes"
                    rt_summary = "No active trading runtime bindings."
                runtime_group = {
                    "group_id": "runtime",
                    "label": _HEALTH_GROUP_LABELS["runtime"],
                    "status": rt_status,
                    "summary": rt_summary,
                    "details": {
                        "total_runtimes": total_trading,
                        "active_runtimes": active_trading,
                        "paused_runtimes": paused_trading,
                        "all_population_total_runtimes": len(runtime_bindings),
                        "session_state": "in_session" if in_session else "outside_session",
                        "session_reason": session_info["reason"],
                        "expected_state": expected_state,
                        "attention_required": attention_required,
                        "trading_scope": True,
                    },
                    "target_refs": [{"label": "Runtime State", "href": "/api/v1/operator/runtime-state"}],
                }
            else:
                active_runtimes = sum(
                    1 for b in runtime_bindings
                    if isinstance(b, dict) and b.get("status") in {"active", "running"}
                )
                runtime_group = {
                    "group_id": "runtime",
                    "label": _HEALTH_GROUP_LABELS["runtime"],
                    "status": group_surfaces["runtime"]["status"],
                    "summary": (
                        f"{active_runtimes} active runtime(s) running." if runtime_bindings else "No active runtime bindings."
                    ),
                    "details": {"total_runtimes": len(runtime_bindings), "active_runtimes": active_runtimes},
                    "target_refs": [{"label": "Runtime State", "href": "/api/v1/operator/runtime-state"}],
                }

            # 2. Telemetry group
            telemetry_records: List[Dict[str, Any]] = _resolve_group("telemetry", [])
            telemetry_failed = _group_read_failed("telemetry")
            telemetry_group = {
                "group_id": "telemetry",
                "label": _HEALTH_GROUP_LABELS["telemetry"],
                "status": group_surfaces["telemetry"]["status"],
                "summary": (
                    _unknown_summary("telemetry", "Telemetry feed status")
                    if telemetry_failed
                    else f"{len(telemetry_records)} telemetry summaries observed." if telemetry_records else "No active telemetry feeds."
                ),
                "details": (
                    {"telemetry_count": None, **_failure_details("telemetry")}
                    if telemetry_failed
                    else {"telemetry_count": len(telemetry_records)}
                ),
                "target_refs": [{"label": "Telemetry", "href": "/bff/management/paper-telemetry"}],
            }

            # 3. Incident group
            incidents: List[Dict[str, Any]] = _resolve_group("incident", [])
            open_incidents = [i for i in incidents if isinstance(i, dict) and i.get("status") in ("open", "active", "triggered", "investigating")]
            incident_failed = _group_read_failed("incident")
            incident_group = {
                "group_id": "incident",
                "label": _HEALTH_GROUP_LABELS["incident"],
                "status": "degraded" if open_incidents else group_surfaces["incident"]["status"],
                "summary": (
                    _unknown_summary("incident", "Incident counts")
                    if incident_failed
                    else f"{len(open_incidents)} active incident(s)." if open_incidents else "No active incidents."
                ),
                "details": (
                    {"open_incidents": None, **_failure_details("incident")}
                    if incident_failed
                    else {"open_incidents": len(open_incidents)}
                ),
                "target_refs": [{"label": "Incidents", "href": "/bff/alerts"}],
            }

            # 4. Governance group
            approvals: List[Dict[str, Any]] = _resolve_group("governance", [])
            pending_gov = [a for a in approvals if isinstance(a, dict) and (a.get("status") in ("pending", "open", "in_review") or a.get("decision_state") in ("pending", "open", "in_review"))]
            governance_failed = _group_read_failed("governance")
            governance_group = {
                "group_id": "governance",
                "label": _HEALTH_GROUP_LABELS["governance"],
                "status": "degraded" if pending_gov else group_surfaces["governance"]["status"],
                "summary": (
                    _unknown_summary("governance", "Governance queue state")
                    if governance_failed
                    else f"{len(pending_gov)} pending governance decision(s)." if pending_gov else "Governance queues clear."
                ),
                "details": (
                    {"total_items": None, "pending_items": None, **_failure_details("governance")}
                    if governance_failed
                    else {"total_items": len(approvals), "pending_items": len(pending_gov)}
                ),
                "target_refs": [{"label": "Approval Queue", "href": "/api/v1/operator/governance/approval-queue"}],
            }

            # 5. Kill switch group
            kill_switch_state = _resolve_group("kill_switch", default_kill_switch_state)
            kill_switch_failed = _group_read_failed("kill_switch")
            kill_switch_empty = (
                not kill_switch_failed
                and "kill_switch" in group_futures
                and not (isinstance(kill_switch_state, dict) and kill_switch_state)
            )
            if kill_switch_empty or not isinstance(kill_switch_state, dict):
                kill_switch_state = default_kill_switch_state
            if kill_switch_failed or kill_switch_empty:
                # Never present the placeholder "armed / safe mode off" as an observed fact.
                kill_switch_state = {"status": "unknown", "safe_mode_status": "unknown", "active": None}
                if kill_switch_empty:
                    group_surfaces["kill_switch"] = {
                        "status": "degraded",
                        "source": "store",
                        "reason": "empty_read",
                    }
            kill_switch_engaged = (
                not (kill_switch_failed or kill_switch_empty)
                and (
                    kill_switch_state.get("active") is True
                    or str(kill_switch_state.get("status", "")).lower() == "triggered"
                    or str(kill_switch_state.get("safe_mode_status", "")).lower() == "hard"
                )
            )
            kill_switch_group = {
                "group_id": "kill_switch",
                "label": _HEALTH_GROUP_LABELS["kill_switch"],
                "status": "degraded" if kill_switch_engaged else group_surfaces["kill_switch"]["status"],
                "summary": (
                    _unknown_summary("kill_switch", "Kill switch and safe mode state")
                    if kill_switch_failed or kill_switch_empty
                    else f"Kill switch {kill_switch_state.get('status', 'armed')}, Safe mode {kill_switch_state.get('safe_mode_status', 'off')}."
                ),
                "details": (
                    {**kill_switch_state, **_failure_details("kill_switch")}
                    if kill_switch_failed or kill_switch_empty
                    else kill_switch_state
                ),
                "target_refs": [{"label": "Kill Switch", "href": "/api/v1/operator/kill-switch"}],
            }

        groups = [runtime_group, telemetry_group, incident_group, governance_group, kill_switch_group]
        # overall_status/headline/group_counts follow the returned group status (real
        # pending governance, active incidents, triggered kill switch included, per
        # BFF-COCKPIT-HEALTH-SEMANTICS-20261023); meta.surfaces stays availability-only.
        overall_surface = _aggregate_group_surface(
            "health_status", list(group_surfaces.values()), snapshot_at=snap,
            contributor_names=_overview_contributor_names(list(group_surfaces)),
        )
        group_reasons = {s.get("reason") for s in group_surfaces.values() if isinstance(s, dict) and s.get("reason")}
        if "read_timeout" in group_reasons:
            overall_surface["reason"] = "read_timeout"
            if all(s.get("reason") == "read_timeout" for s in group_surfaces.values() if isinstance(s, dict)):
                overall_surface["source"] = "management_read_timeout"
        elif "read_error" in group_reasons:
            overall_surface["reason"] = "read_error"
            if all(s.get("reason") == "read_error" for s in group_surfaces.values() if isinstance(s, dict)):
                overall_surface["source"] = "error"
        overall_status = _aggregate_group_surface("health_status", groups, snapshot_at=snap).get("status", "ok")

        group_counts = {
            "ok": sum(1 for g in groups if g.get("status") == "ok"),
            "degraded": sum(1 for g in groups if g.get("status") == "degraded"),
            "unavailable": sum(1 for g in groups if g.get("status") == "unavailable"),
        }

        safe_mode_state = {
            "status": kill_switch_state.get("safe_mode_status", "off"),
            "kill_switch_status": kill_switch_state.get("status", "inactive"),
            "active": None if (kill_switch_failed or kill_switch_empty) else bool(kill_switch_state.get("active", False)),
            "last_confirmed_at": None if (kill_switch_failed or kill_switch_empty) else snap,
            "last_triggered_at": None,
            "secondary_path_available": True,
        }

        secondary_control_path = {
            "mode": "hidden" if overall_status == "ok" else "advisory",
            "reason": None if overall_status == "ok" else "One or more health groups are degraded.",
            "targets": _SECONDARY_CONTROL_PATH_ADVISORY_TARGETS if overall_status != "ok" else [],
        }

        headline = "Control plane healthy" if overall_status == "ok" else "Control plane degraded"
        message = (
            "All health groups are responding normally."
            if overall_status == "ok"
            else f"{group_counts['degraded'] + group_counts['unavailable']} of {len(groups)} health groups need attention."
        )

        return {
            "overall_status": overall_status,
            "headline": headline,
            "message": message,
            "group_counts": group_counts,
            "safe_mode_state": safe_mode_state,
            "secondary_control_path": secondary_control_path,
            "groups": groups,
            "meta": {
                "snapshot_at": snap,
                "surfaces": {
                    "health_status": overall_surface,
                    **group_surfaces,
                },
            },
        }

    # -----------------------------------------------------------------------
    # 3. Operator Home
    # -----------------------------------------------------------------------
    def get_operator_home(
        self,
        snapshot_at: Optional[str] = None,
        health_payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self._utc_now()
        if health_payload is None:
            health_payload = self.get_operator_health_status(snapshot_at=snap)
        groups_by_id = {g["group_id"]: g for g in health_payload.get("groups", [])}

        incident_grp = groups_by_id.get("incident", {})
        gov_grp = groups_by_id.get("governance", {})
        runtime_grp = groups_by_id.get("runtime", {})
        telemetry_grp = groups_by_id.get("telemetry", {})

        cards: List[Dict[str, Any]] = [
            {
                "card_id": "alerts",
                "label": "Alerts",
                "status": incident_grp.get("status", "ok"),
                "summary": incident_grp.get("summary", "No active alerts."),
                "details": incident_grp.get("details", {}),
                "target_refs": [{"surface_id": "OC-02", "label": "Open alerts rail", "href": "/bff/alerts"}],
            },
            {
                "card_id": "incidents",
                "label": "Incidents",
                "status": incident_grp.get("status", "ok"),
                "summary": incident_grp.get("summary", "Incident summary."),
                "details": incident_grp.get("details", {}),
                "target_refs": [{"surface_id": "OC-02", "label": "Incidents", "href": "/bff/alerts"}],
            },
            {
                "card_id": "governance",
                "label": "Governance",
                "status": gov_grp.get("status", "ok"),
                "summary": gov_grp.get("summary", "Governance queues clear."),
                "details": gov_grp.get("details", {}),
                "target_refs": [{"surface_id": "OC-01", "label": "Approval Queue", "href": "/api/v1/operator/governance/approval-queue"}],
            },
            {
                "card_id": "runtime",
                "label": "Runtime",
                "status": runtime_grp.get("status", "ok"),
                "summary": runtime_grp.get("summary", "Runtime overview."),
                "details": {
                    "runtime": runtime_grp.get("details", {}),
                    "telemetry": telemetry_grp.get("details", {}),
                },
                "target_refs": [{"surface_id": "OC-04", "label": "Runtime State", "href": "/api/v1/operator/runtime-state"}],
            },
            {
                "card_id": "health",
                "label": "Health",
                "status": health_payload.get("overall_status", "ok"),
                "summary": health_payload.get("message", "Health status."),
                "details": {
                    "headline": health_payload.get("headline"),
                    "group_counts": health_payload.get("group_counts"),
                    "safe_mode_state": health_payload.get("safe_mode_state"),
                },
                "target_refs": [{"surface_id": "OC-03", "label": "Health Status", "href": "/api/v1/operator/health-status"}],
            },
        ]

        home_surface = _aggregate_group_surface("operator_home", [
            health_payload.get("meta", {}).get("surfaces", {}).get("health_status", {"status": "ok"})
        ], snapshot_at=snap)

        return {
            "cards": cards,
            "meta": {
                "snapshot_at": snap,
                "surfaces": {
                    "operator_home": home_surface,
                    **health_payload.get("meta", {}).get("surfaces", {}),
                },
            },
        }

    # -----------------------------------------------------------------------
    # 4. Trading Pulse & Rankings
    # -----------------------------------------------------------------------
    @request_read_scope()
    def _get_trading_pulse_sources(self, snapshot_at: Optional[str] = None, *, include_outcomes: bool = True) -> Dict[str, Any]:
        # Coalesce by underlying read store (not ManagementService instance) so
        # concurrent cockpit and trading-pulse reads share one fanout.
        store = self._resolve_store()
        if store is not None and cockpit_read_reuse.get() and authorization.get():
            try:
                store_ref = weakref.ref(store)
            except TypeError:
                store_ref = None
            if store_ref is not None:
                return reusable_read_snapshot(
                    ("trading_pulse_sources", store_ref, bool(include_outcomes)),
                    lambda: self._compute_trading_pulse_sources(
                        store=store, snapshot_at=snapshot_at, include_outcomes=include_outcomes,
                    ),
                )
        return self._compute_trading_pulse_sources(
            store=store, snapshot_at=snapshot_at, include_outcomes=include_outcomes,
        )

    def _compute_trading_pulse_sources(self, *, store: Any, snapshot_at: Optional[str] = None, include_outcomes: bool = True) -> Dict[str, Any]:
        # Borrow only inputs independent of telemetry heartbeats. No runtime
        # row, metric, health, freshness or aggregate is retained here.
        snap = snapshot_at or self._utc_now()

        runtime_bindings: List[Dict[str, Any]] = []
        monitoring_sessions: List[Dict[str, Any]] = []

        binding_read_ok = False
        batch_readers: Dict[str, Any] = {}
        if store is not None:
            if hasattr(store, "list_runtime_bindings"):
                batch_readers["list_runtime_bindings"] = lambda: _cockpit_shared_runtime_bindings(store)
            if hasattr(store, "list_paper_runtime_monitoring_sessions"):
                batch_readers["list_paper_runtime_monitoring_sessions"] = store.list_paper_runtime_monitoring_sessions
        reads = _pulse_read_batch(batch_readers)
        binding_read_ok, bindings_result = reads.get("list_runtime_bindings", (False, None))
        runtime_bindings = bindings_result or []
        for name, target in (("list_paper_runtime_monitoring_sessions", monitoring_sessions),):
            _, value = reads.get(name, (False, None))
            if isinstance(value, dict):
                target.extend(value.values())
            elif isinstance(value, list):
                target.extend(value)

        runtime_bindings, personas, operator_scope = _pulse_operator_scope(store, runtime_bindings)
        if not binding_read_ok:
            operator_scope.update(status="unavailable", persona_count=None, runtime_count=None,
                                  reason="runtime_bindings_unavailable")
        # Filter before session preference so a foreign row cannot mask a valid one.
        scoped_binding_ids = {
            _trading_pulse_binding_id(binding) or str(binding.get("id") or "")
            for binding in runtime_bindings
        }
        tenant = operator_scope.get("tenant_id")
        _, monitoring_by_binding_id = _trading_pulse_monitoring_indexes([
            session for session in monitoring_sessions
            if isinstance(session, dict)
            and _trading_pulse_binding_id(session) in scoped_binding_ids
            and session.get("tenant_id", tenant) == tenant
        ])
        # Only admitted bindings may identify a strategy. Reuse each bounded
        # owner read (including failures) within this snapshot; artifact IDs
        # are not strategy IDs and must never be probed as a fallback.
        strategies = {}
        enrichment_reads = {}
        for binding in runtime_bindings:
            sid = binding.get("strategy_id")
            if not isinstance(sid, str) or not sid.strip() or sid in strategies:
                continue
            strategies[sid] = {}
            enrichment_reads[("strategy", sid)] = lambda sid=sid: store.get_strategy_spec_detail(sid, version_selector="current")
        # Rankings and cockpit summaries need metrics, not per-binding journey
        # pages (each page also counts matches and hydrates stage evidence).
        journey_reader = None
        if include_outcomes:
            try:
                journey_reader = store.trade_journey_projection_reader()
            except Exception:
                pass

        # The canonical facade already tenant-verifies the rollback collection.
        # Read/filter it once rather than re-entering that facade per row. Keep
        # injected runtime-only reader contracts on their original path.
        batch_rollbacks = bool(runtime_bindings) and _is_unpatched_port_method(store, "get_rollbacks")
        if batch_rollbacks:
            enrichment_reads[("rollbacks", None)] = store.get_rollbacks
        if journey_reader is not None:
            for index, binding in enumerate(runtime_bindings):
                enrichment_reads[("outcome", index)] = lambda binding=binding: _pulse_latest_outcome(journey_reader, binding, snap)
        enriched = _pulse_read_batch(enrichment_reads)
        for sid in strategies:
            _, strategy = enriched[("strategy", sid)]
            if (isinstance(strategy, dict) and strategy.get("strategy_id") == sid
                    and strategy.get("tenant_id") == operator_scope.get("tenant_id")):
                strategies[sid] = strategy
        rollbacks_by_runtime: Dict[str, List[Dict[str, Any]]] = {}
        if batch_rollbacks:
            _, rollbacks = enriched[("rollbacks", None)]
            for rollback in rollbacks or []:
                rollbacks_by_runtime.setdefault(rollback.get("runtime_id"), []).append(rollback)

        return {
            "runtime_bindings": runtime_bindings,
            "personas": {str(b["persona_id"]): personas[str(b["persona_id"])] for b in runtime_bindings},
            "operator_scope": operator_scope, "monitoring_by_binding_id": monitoring_by_binding_id,
            "strategies": strategies, "enriched": enriched, "batch_rollbacks": batch_rollbacks,
            "rollbacks_by_runtime": rollbacks_by_runtime,
        }

    @request_read_scope()
    def get_trading_pulse(self, snapshot_at: Optional[str] = None, *, include_outcomes: bool = True) -> Dict[str, Any]:
        snap = snapshot_at or self._utc_now()
        store = self._resolve_store()
        # Keep telemetry concurrent with cold roster/monitoring reads. Source
        # enrichment stays on this thread because it submits its own batches.
        telemetry_future = (
            submit_owner_read(_HEALTH_OWNER_READ_EXECUTOR, lambda: _cockpit_shared_telemetry_summaries(store))
            if store is not None and hasattr(store, "list_telemetry_summaries") else None
        )
        try:
            sources = self._get_trading_pulse_sources(
                snapshot_at=snap, include_outcomes=include_outcomes)
        finally:
            # Join the telemetry read even if source enrichment fails.
            try:
                telemetry_summaries = telemetry_future.result(
                    timeout=remaining_management_read_budget(),
                ) if telemetry_future else []
            except Exception:
                if telemetry_future is not None:
                    telemetry_future.cancel()
                telemetry_summaries = []
        runtime_bindings = sources["runtime_bindings"]
        personas = sources["personas"]
        operator_scope = sources["operator_scope"]
        monitoring_by_binding_id = sources["monitoring_by_binding_id"]
        strategies = sources["strategies"]
        enriched = sources["enriched"]
        batch_rollbacks = sources["batch_rollbacks"]
        rollbacks_by_runtime = sources["rollbacks_by_runtime"]
        telemetry_received_at = getattr(telemetry_summaries, "received_at", None)
        if isinstance(telemetry_summaries, dict):
            telemetry_summaries = list(telemetry_summaries.values())
        telemetry_by_binding = _pulse_telemetry_index(telemetry_summaries or [])
        drift_reports: List[Dict[str, Any]] = []
        # Excluded identities never contribute even to diagnostic counters.
        retired_runtime_count = 0

        runtime_rows, books = [], []
        for index, binding in enumerate(runtime_bindings):
            if not isinstance(binding, dict):
                continue
            runtime_id = str(binding.get("runtime_id") or binding.get("id") or "")
            binding_id = str(
                binding.get("runtime_binding_id")
                or binding.get("binding_id")
                or binding.get("id")
                or ""
            )
            raw = _pulse_binding_telemetry(binding, telemetry_by_binding, snap, telemetry_received_at)
            session = monitoring_by_binding_id.get(binding_id)
            if session and not _pulse_matching_record(session, binding, snap, monitoring_session=True):
                session = None
            row = _project_operator_runtime_state_row(
                store, binding, telemetry_summary_record=raw,
                monitoring_session_record=session, prefetched=True,
                rollback_records=rollbacks_by_runtime.get(runtime_id, []) if batch_rollbacks else None,
            )
            person = personas[str(binding["persona_id"])]
            strategy = strategies.get(str(binding.get("strategy_id") or ""), {})
            symbols = (strategy.get("market_scope") or {}).get("symbols") or (strategy.get("parameters") or {}).get("symbols") or []
            symbol = symbols[0] if isinstance(symbols, list) and len(symbols) == 1 else None
            row.update(tenant_id=binding.get("tenant_id"), persona_name=_persona_label(person) or None,
                       strategy_name=strategy.get("name") or strategy.get("title"),
                       underlying_symbol=binding.get("underlying_symbol") or strategy.get("underlying_symbol") or (person.get("metadata") or {}).get("underlying_symbol") or symbol or (last_fill if isinstance(last_fill := (raw or {}).get("last_fill"), dict) else {}).get("symbol"))
            _pulse_performance(row, raw, snap)
            ctx = row["performance_context"]
            pause_status, pause_reason = _strategy_runtime_status(binding)
            if _market_input_pause_withholds_rank(binding):
                ctx["market_input_paused"] = True
            if _trading_pulse_stage(row) == "paper" and pause_reason == "market_input_stale" and ctx.get("market_input_paused"):
                # A degraded summary (no heartbeat, or one reporting a fault) cannot
                # vouch for a current book.
                if _pulse_telemetry_degraded(raw):
                    _pulse_mark_not_current(ctx)
                # No usable summary (missing, other tenant or binding) is unproven too.
                if not raw or not _pulse_paused_book_is_proven(binding, raw, row):
                    ctx["metric_reasons"]["pnl_comparison"] = "ledger_book_unverified"
                    # A fresh heartbeat does not make an unproven valuation current.
                    if ctx["valuation_status"] == "current":
                        ctx["valuation_status"] = "stale"
                elif (ctx.get("source_status") == "stale" and raw.get("position_count") == 0
                        # pending_pause has not stopped the worker: its book can still move.
                        and str(binding.get("status") or "").strip().lower() == "paused"):
                    # A stale cumulative total on a proven all-cash book cannot have moved.
                    ctx["pnl_carry_basis"] = "flat_ledger_book_market_input_paused"
            row["latest_outcome"] = (enriched.get(("outcome", index), (False, None))[1]
                                     or _pulse_latest_outcome(None, binding, snap))
            if not row.get("underlying_symbol"):
                row["underlying_symbol"] = row["latest_outcome"].get("symbol")
            if not include_outcomes:
                row["latest_outcome"]["status"] = "not_requested"
            row["links"] = {"persona": f"/management/personas/{binding['persona_id']}"}
            if binding.get("strategy_id"):
                row["links"]["strategy"] = f"/management/strategies/{binding['strategy_id']}"
            if row["latest_outcome"].get("journey_id"):
                from urllib.parse import urlencode
                row["links"]["journey"] = f"/management/trade-journeys/{row['latest_outcome']['journey_id']}?" + urlencode({"tenant_id": binding.get("tenant_id"), "environment": row["deployment_stage"]})
            runtime_rows.append(row)
            books.append((binding, raw, row))
        _pulse_withhold_unproven_from_carry(books)

        if store is not None and hasattr(store, "list_paper_live_drift_reports") and any(
            _trading_pulse_stage(row) in {"live", "canary"} for row in runtime_rows
        ):
            try:
                d_res = store.list_paper_live_drift_reports() or []
                if isinstance(d_res, dict):
                    drift_reports = list(d_res.values())
                elif isinstance(d_res, list):
                    drift_reports = d_res
            except Exception:
                drift_reports = []
        bindings_by_key = {(_trading_pulse_runtime_id(b), _trading_pulse_binding_id(b) or b.get("id"), b.get("tenant_id")): b for b in runtime_bindings}
        drift_by_binding = {}
        for report in drift_reports:
            key = (_trading_pulse_runtime_id(report), _trading_pulse_binding_id(report), report.get("tenant_id"))
            binding = bindings_by_key.get(key)
            if binding and _pulse_matching_record(report, binding, snap):
                drift_by_binding[key] = report

        all_comparisons = [
            _build_trading_pulse_baseline_comparison(
                store,
                row,
                drift_report=drift_by_binding.get((row.get("runtime_id"), row.get("runtime_binding_id"), row.get("tenant_id"))),
                prefetched=True,
            )
            for row in runtime_rows
        ]
        baseline_by_binding_id = {
            str(row.get("runtime_binding_id") or ""): c
            for row, c in zip(runtime_rows, all_comparisons)
        }
        baseline_comparisons = [
            c for row, c in zip(runtime_rows, all_comparisons)
            if _trading_pulse_stage(row) in {"live", "canary"} or (c.get("paper_live_drift") or {}).get("available")
        ]
        baseline_required_ids = _apply_trading_pulse_baseline_not_required(
            runtime_rows, all_comparisons
        )
        for row in runtime_rows:
            comparison = baseline_by_binding_id.get(str(row.get("runtime_binding_id") or ""))
            row["baseline_comparison"] = comparison
        runtime_rows = _trading_pulse_sort_operator_rows(runtime_rows)
        row_order = {
            str(row.get("runtime_id") or ""): index
            for index, row in enumerate(runtime_rows)
        }
        baseline_comparisons = sorted(
            baseline_comparisons,
            key=lambda comparison: row_order.get(
                str(comparison.get("runtimeId") or comparison.get("runtime_id") or ""),
                len(row_order),
            ),
        )
        coverage = _trading_pulse_coverage_summary(runtime_rows, baseline_comparisons)
        telemetry_rows = [
            row.get("telemetry_summary")
            for row in runtime_rows
            if isinstance(row.get("telemetry_summary"), dict)
        ]
        pnl_values = [
            value
            for value in (_management_number((row.get("metrics") or {}).get("pnl")) for row in telemetry_rows)
            if value is not None
        ]
        drawdown_values = [
            value
            for value in (_management_number((row.get("metrics") or {}).get("drawdown")) for row in telemetry_rows)
            if value is not None
        ]
        fill_rate_values = [
            value
            for value in (_management_number((row.get("metrics") or {}).get("fill_rate")) for row in telemetry_rows)
            if value is not None
        ]
        slippage_values = [
            value
            for value in (_management_number((row.get("metrics") or {}).get("avg_slippage_bps")) for row in telemetry_rows)
            if value is not None
        ]
        trade_values = [
            value
            for value in (_management_number((row.get("metrics") or {}).get("total_trades")) for row in telemetry_rows)
            if value is not None
        ]

        rankings: List[Dict[str, Any]] = []
        for row in runtime_rows:
            telemetry = row.get("telemetry_summary") if isinstance(row.get("telemetry_summary"), dict) else {}
            metrics = telemetry.get("metrics") if isinstance(telemetry.get("metrics"), dict) else {}
            baseline_comparison = baseline_by_binding_id.get(str(row.get("runtime_binding_id") or "")) or {}
            rankings.append(
                {
                    **{key: row.get(key) for key in (
                        "persona_id", "persona_name", "strategy_id", "strategy_name",
                        "underlying_symbol", "tenant_id", "links", "performance_context",
                        "latest_outcome", "pnl_currency", "pnl_currency_status", "pnl_currency_reason",
                        "initial_cash", "portfolio_value", "cash", "return", "return_on_capital",
                        "pnl_return", "fill_count", "currency", "as_of",
                    )},
                    "runtime_id": row.get("runtime_id"),
                    "runtime_binding_id": row.get("runtime_binding_id"),
                    "deployment_stage": row.get("deployment_stage"),
                    "status": row.get("status"),
                    # The last fill's time, kept apart from as_of (the valuation time).
                    "last_fill_at": (row.get("performance_context") or {}).get("last_fill_at"),
                    "pnl": metrics.get("pnl"),
                    "drawdown": metrics.get("drawdown"),
                    "sharpe_ratio": metrics.get("sharpe_ratio"),
                    "fill_rate": metrics.get("fill_rate"),
                    "avg_slippage_bps": metrics.get("avg_slippage_bps"),
                    "total_trades": metrics.get("total_trades"),
                    "last_updated_at": row.get("last_updated_at"),
                    "baseline_comparison_status": baseline_comparison.get("status"),
                    "breached_metric_count": baseline_comparison.get("breached_metric_count"),
                    "row_health_status": _trading_pulse_row_health_status(row),
                    "row_health_degraded_checks": _trading_pulse_row_degraded_checks(row),
                }
            )
        rankings.sort(
            key=lambda item: (
                (_management_number(item.get("return_on_capital")) is not None or _management_number(item.get("pnl")) is not None),
                _management_number(item.get("return_on_capital")) if _management_number(item.get("return_on_capital")) is not None else (_management_number(item.get("pnl")) or 0.0),
                _management_number(item.get("pnl")) or 0.0,
                str(item.get("runtime_id") or ""),
            ),
            reverse=True,
        )
        observed_pnl = _trading_pulse_ranked_items(rankings, metric="pnl", descending=True,
            limit=len(rankings), block_id="pnl-leaders")
        pnl_by_binding = {item["runtime_binding_id"]: item for item in observed_pnl}
        for item in rankings:
            ranked = pnl_by_binding.get(item["runtime_binding_id"])
            item.update(rank=None, ranking_eligible=False, ranking_basis="within_comparison_scope")
            if ranked:
                item.update(ranked)

        by_status = _management_count_by(runtime_rows, "status")
        by_stage = _management_count_by(runtime_rows, "deployment_stage")
        by_baseline_status = _management_count_by(
            baseline_comparisons
            + [c for c in all_comparisons if c.get("status") == "not_required"],
            "status",
        )
        baseline_available_count = sum(
            1
            for comparison in baseline_comparisons
            if (comparison.get("paper_live_drift") or {}).get("available")
        )
        baseline_breached_count = sum(
            1 for comparison in baseline_comparisons
            if comparison.get("status") == "breached"
        )
        baseline_watch_count = sum(
            1 for comparison in baseline_comparisons
            if comparison.get("status") == "watch"
        )

        def _get_dataset_source(ds: str) -> str:
            if store is not None and hasattr(store, "dataset_source"):
                try:
                    return str(store.dataset_source(ds))
                except Exception:
                    return "service_store"
            return "service_store" if store is not None else "missing"

        def _make_dataset_surface(ds: str) -> Dict[str, Any]:
            src = _get_dataset_source(ds)
            surf: Dict[str, Any] = {"status": "ok" if src not in {"missing", "unavailable"} else "unavailable", "source": src}
            if src in {"missing", "unavailable"}:
                surf.setdefault("staleness", {"served_from": "unverifiable", "last_known_at": snap})
                _name_cause(surf, "source_unavailable")
            elif src == "local_snapshot":
                surf["status"] = "degraded"
                surf["note"] = "Served from local BFF snapshot fallback instead of a backend-owned read store."
                surf["staleness"] = {"served_from": "local_snapshot", "last_known_at": snap}
                _name_cause(surf, "served_from_local_snapshot")
            return surf

        runtime_surface = _make_dataset_surface("runtime_bindings")
        telemetry_surface = _make_dataset_surface("telemetry_summaries")
        if runtime_rows and len(telemetry_rows) < len(runtime_rows) and telemetry_surface.get("status") == "ok":
            telemetry_surface["status"] = "degraded"
            telemetry_surface["message"] = "Telemetry summary missing for one or more cockpit runtimes."
            _name_cause(telemetry_surface, "telemetry_summary_missing", _affected_members(
                runtime_rows, lambda r: None if isinstance(r.get("telemetry_summary"), dict) else "telemetry_summary_missing"))
            telemetry_surface.setdefault(
                "staleness",
                {"served_from": "unverifiable", "last_known_at": snap},
            )

        if operator_scope["status"] != "verified":
            runtime_surface.update(status="unavailable" if operator_scope["status"] == "unavailable" else "degraded",
                                   message=operator_scope["reason"])
            _name_cause(runtime_surface, operator_scope.get("reason") or "operator_scope_unverified")
        monitoring_surface = _make_dataset_surface("paper_runtime_monitoring_sessions")
        paper_runtime_count = int(coverage.get("paper_runtime_count") or 0)
        monitoring_coverage_count = int(coverage.get("monitoring_coverage_count") or 0)
        if paper_runtime_count == 0:
            monitoring_surface = {
                "status": "ok",
                "source": "not_applicable",
                "message": "No paper runtimes require paper runtime monitoring.",
            }
        elif (
            monitoring_coverage_count < paper_runtime_count
            and monitoring_surface.get("status") == "ok"
        ):
            monitoring_surface["status"] = "degraded"
            monitoring_surface["message"] = (
                "Paper runtime monitoring session missing for one or more paper runtimes."
            )
            _name_cause(monitoring_surface, "monitoring_session_missing", _affected_members(
                [r for r in runtime_rows if _trading_pulse_stage(r) == "paper"
                 and not isinstance(r.get("paper_runtime_monitoring"), dict)],
                lambda r: "monitoring_session_missing"))
            monitoring_surface.setdefault(
                "staleness",
                {"served_from": "unverifiable", "last_known_at": snap},
            )

        paper_live_drift_surface = _make_dataset_surface("paper_live_drift_reports")
        baseline_available_ids = {
            str(c.get("runtime_id") or "")
            for c in baseline_comparisons
            if (c.get("paper_live_drift") or {}).get("available")
        }
        if not baseline_required_ids:
            if paper_live_drift_surface.get("status") == "ok":
                paper_live_drift_surface["message"] = "No live runtimes require paper/live baseline comparison."
        elif (
            any(rid not in baseline_available_ids for rid in baseline_required_ids)
            and paper_live_drift_surface.get("status") == "ok"
        ):
            paper_live_drift_surface["status"] = "degraded"
            paper_live_drift_surface["message"] = (
                "Paper/live baseline comparison missing for one or more cockpit runtimes."
            )
            _name_cause(paper_live_drift_surface, "drift_report_missing", _affected_members(
                [r for r in runtime_rows if str(r.get("runtime_id") or "") in set(baseline_required_ids)
                 and str(r.get("runtime_id") or "") not in baseline_available_ids],
                lambda r: "drift_report_missing"))
            paper_live_drift_surface.setdefault(
                "staleness",
                {"served_from": "unverifiable", "last_known_at": snap},
            )

        baseline_surface = _aggregate_group_surface(
            "baseline_comparison",
            [runtime_surface, paper_live_drift_surface],
            snapshot_at=snap,
            unavailable_message="Trading pulse baseline comparison unavailable.",
            degraded_message="Trading pulse baseline comparison is degraded because one or more paper/live drift reports are missing.",
            contributor_names=_overview_contributor_names(("runtime_bindings", "paper_live_drift_reports")),
        )
        row_health_surface = _trading_pulse_row_health_surface(
            runtime_rows,
            snapshot_at=snap,
        )
        if row_health_surface.get("status") == "degraded":
            members = _affected_members(runtime_rows, _row_health_reasons)
            _name_cause(row_health_surface, members[0]["reason"] if members else REASON_NOT_REPORTED, members)

        trading_surface = _aggregate_group_surface(
            "management_trading_pulse",
            [
                runtime_surface,
                telemetry_surface,
                monitoring_surface,
                paper_live_drift_surface,
                baseline_surface,
                row_health_surface,
            ],
            snapshot_at=snap,
            unavailable_message="Trading pulse aggregate unavailable.",
            degraded_message="Trading pulse aggregate is available, but runtime, telemetry, monitoring, row health, or baseline coverage is degraded.",
            contributor_names=_overview_contributor_names((
                "runtime_bindings", "telemetry_summaries", "paper_runtime_monitoring_sessions",
                "paper_live_drift_reports", "baseline_comparison", "trading_pulse_row_health",
            )),
        )

        pnl_groups = _pulse_pnl_groups(runtime_rows)
        portfolio_pnl_currency, portfolio_currency_status, portfolio_currency_reason = (
            _pulse_portfolio_pnl_currency(runtime_rows, pnl_groups)
        )
        summary = {
            "operator_scope": operator_scope,
            "pnl_groups": pnl_groups,
            "pnl_currency": portfolio_pnl_currency,
            "pnl_currency_status": portfolio_currency_status,
            "pnl_currency_reason": portfolio_currency_reason,
            "fill_rate_aggregation": "arithmetic_mean_of_observed_runtime_rates",
            "snapshot_at": snap,
            "runtime_count": operator_scope["runtime_count"],
            "retired_runtime_count": retired_runtime_count,
            "telemetry_coverage_count": len(telemetry_rows),
            "by_status": by_status,
            "by_stage": by_stage,
            # With a carried or unproven row, a subtotal is a fleet total only when it covers every runtime.
            "total_pnl": pnl_groups[0]["value"] if len(pnl_groups) == 1 and pnl_groups[0]["covered_runtime_count"] == len(pnl_values)
            and (len(pnl_values) == len(runtime_rows) or not (pnl_groups[0].get("stale_runtime_count") or any(
                r["performance_context"]["metric_reasons"].get("pnl_comparison") == "ledger_book_unverified"
                for r in runtime_rows))) else None,
            "worst_drawdown": max(drawdown_values) if drawdown_values else None,
            "average_fill_rate": _management_avg(fill_rate_values),
            "worst_slippage_bps": max(slippage_values) if slippage_values else None,
            "total_trades": int(sum(trade_values)) if trade_values else None,
            "baseline_comparison_count": baseline_available_count,
            "baseline_required_count": coverage["baseline_required_count"],
            "baseline_breached_count": baseline_breached_count,
            "baseline_watch_count": baseline_watch_count,
            "by_baseline_status": by_baseline_status,
            "row_health_degraded_count": coverage["row_health_degraded_count"],
            "row_health_status_counts": coverage["row_health_status_counts"],
            "monitoring_coverage_count": coverage["monitoring_coverage_count"],
            "missing_telemetry_runtime_ids": coverage["missing_telemetry_runtime_ids"],
            "missing_monitoring_runtime_ids": coverage["missing_monitoring_runtime_ids"],
            "missing_baseline_runtime_ids": coverage["missing_baseline_runtime_ids"],
            "metric_coverage": coverage["metric_coverage"],
            "coverage": coverage,
        }
        cards = [
            {
                "card_id": "runtime-status",
                "label": "Runtime Status",
                "value": operator_scope["runtime_count"],
                "details": {
                    "by_status": by_status,
                    "by_stage": by_stage,
                    "row_health_status_counts": coverage["row_health_status_counts"],
                },
            },
            {
                "card_id": "row-health",
                "label": "Row Health",
                "value": summary["row_health_degraded_count"],
                "details": {
                    "row_health_status_counts": coverage["row_health_status_counts"],
                    "degraded_runtime_ids": coverage["degraded_runtime_ids"],
                },
            },
            {
                "card_id": "pnl",
                "label": "P&L",
                "value": summary["total_pnl"],
                "details": {
                    "pnl_currency": portfolio_pnl_currency,
                    "pnl_currency_status": portfolio_currency_status,
                    "pnl_currency_reason": portfolio_currency_reason,
                    "telemetry_coverage_count": len(telemetry_rows),
                    "metric_coverage": (coverage["metric_coverage"] or {}).get("pnl"),
                },
            },
            {
                "card_id": "drawdown",
                "label": "Worst Drawdown",
                "value": summary["worst_drawdown"],
                "details": {
                    "source": "telemetry_summaries",
                    "metric_coverage": (coverage["metric_coverage"] or {}).get("drawdown"),
                },
            },
            {
                "card_id": "execution-quality",
                "label": "Execution Quality",
                "value": summary["average_fill_rate"],
                "details": {
                    "worst_slippage_bps": summary["worst_slippage_bps"],
                    "metric_coverage": (coverage["metric_coverage"] or {}).get("fill_rate"),
                },
            },
            {
                "card_id": "baseline-comparison",
                "label": "Baseline Comparison",
                "value": summary["baseline_breached_count"],
                "details": {
                    "baseline_comparison_count": summary["baseline_comparison_count"],
                    "baseline_required_count": coverage["baseline_required_count"],
                    "by_baseline_status": by_baseline_status,
                    "missing_baseline_runtime_ids": coverage["missing_baseline_runtime_ids"],
                },
            },
        ]
        meta = _snapshot_meta(snap)
        meta["surfaces"] = {
            "management_trading_pulse": trading_surface,
            "runtime_roster": runtime_surface,
            "telemetry_summary": telemetry_surface,
            "paper_runtime_monitoring": monitoring_surface,
            "paper_live_drift": paper_live_drift_surface,
            "baseline_comparison": baseline_surface,
            "runtime_row_health": row_health_surface,
        }
        meta["coverage"] = coverage
        return {
            "data": {
                "id": "management-trading-pulse",
                "summary": summary,
                "cards": cards,
                "rankings": rankings,
                "runtime_rows": runtime_rows,
                "baseline_comparisons": baseline_comparisons,
            },
            "page_info": {
                "next_page_token": None,
                "total": len(cards),
                "page_size": len(cards),
            },
            "meta": meta,
        }

    def get_trading_pulse_rankings(self, limit: int = 20, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        snap = snapshot_at or self._utc_now()
        trading_pulse = self.get_trading_pulse(snapshot_at=snap, include_outcomes=False)
        trading_pulse_payload = trading_pulse.get("data") or {}
        blocks = _build_management_trading_pulse_ranking_blocks(
            list(trading_pulse_payload.get("rankings") or []),
            limit=limit,
        )
        surfaces = dict((trading_pulse.get("meta") or {}).get("surfaces") or {})
        source_surfaces = [
            surface for surface in (
                surfaces.get("management_trading_pulse"),
                surfaces.get("runtime_roster"),
                surfaces.get("telemetry_summary"),
                surfaces.get("paper_runtime_monitoring"),
                surfaces.get("paper_live_drift"),
                surfaces.get("baseline_comparison"),
                surfaces.get("runtime_row_health"),
            )
            if isinstance(surface, dict)
        ]
        surfaces["management_trading_pulse_rankings"] = _aggregate_group_surface(
            "management_trading_pulse_rankings",
            source_surfaces,
            snapshot_at=snap,
            unavailable_message="Trading pulse rankings aggregate unavailable.",
            degraded_message="Trading pulse rankings are degraded because runtime or telemetry coverage is degraded.",
        )
        top_item = (blocks[0].get("items") or [None])[0] if blocks else None
        ranked_item_count = sum(len(block.get("items") or []) for block in blocks)
        missing_metric_item_count = sum(
            int(block.get("missing_metric_count") or 0)
            for block in blocks
        )
        eligible_item_count = sum(
            int(block.get("eligible_item_count") or 0)
            for block in blocks
        )
        # Sharpe is an accumulating metric for new runtimes (needs 10 daily
        # returns); only its absence must not degrade the surface.
        degrading_missing_metric_count = sum(
            int(block.get("missing_metric_count") or 0)
            for block in blocks
            if block.get("block_id") != "sharpe-leaders"
        )
        if degrading_missing_metric_count and surfaces["management_trading_pulse_rankings"].get("status") == "ok":
            surfaces["management_trading_pulse_rankings"]["status"] = "degraded"
            surfaces["management_trading_pulse_rankings"]["message"] = (
                "Trading pulse rankings are degraded because one or more ranking metrics are missing."
            )
        pulse_summary = trading_pulse_payload.get("summary") or {}
        summary = {
            "operator_scope": pulse_summary.get("operator_scope"),
            "pnl_groups": pulse_summary.get("pnl_groups"),
            "pnl_currency": pulse_summary.get("pnl_currency"),
            "pnl_currency_status": pulse_summary.get("pnl_currency_status"),
            "pnl_currency_reason": pulse_summary.get("pnl_currency_reason"),
            "runtime_count": pulse_summary.get("runtime_count"),
            "ranking_block_count": len(blocks),
            "ranked_item_count": ranked_item_count,
            "eligible_item_count": eligible_item_count,
            "missing_metric_item_count": missing_metric_item_count,
            "criteria": [str(block.get("metric") or "") for block in blocks],
            "limit": limit,
            "top_runtime_id": (top_item or {}).get("runtime_id") if isinstance(top_item, dict) else None,
        }
        return {
            "data": {
                "id": "management-trading-pulse-rankings",
                "items": blocks,
                "summary": summary,
            },
            "page_info": {
                "next_page_token": None,
                "total": len(blocks),
                "page_size": len(blocks),
            },
            "meta": {
                **_snapshot_meta(snap),
                "surfaces": surfaces,
                "composition_sources": [
                    "GET /bff/management/trading-pulse",
                    "GET /bff/runtimes",
                    "telemetry_summaries",
                    "paper_runtime_monitoring_sessions",
                    "paper_live_drift_reports",
                ],
            },
        }


    def _bounded_persona_readiness_rows(
        self, snapshot_at: str, store: Any, *, only_human_needed: bool = True
    ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """Bound the read in a copy of the caller authorization and tenant context.

        With no request context, the owner port uses its configured service principal.
        """
        capacity = _HUMAN_INBOX_READ_SLOTS
        executor = _HUMAN_INBOX_READ_EXECUTOR
        timeout_budget = human_inbox_surface_timeout_seconds()
        outer_remaining = remaining_management_read_budget()
        if outer_remaining is not None:
            timeout_budget = remaining_management_read_budget(timeout_budget) or 0.0
            if timeout_budget <= 0.0:
                return [], "read_timeout"

        def _build_readiness_rows() -> List[Dict[str, Any]]:
            with request_read_scope():
                return _build_persona_readiness_items(
                    snapshot_at,
                    read_store=store,
                    only_human_needed=only_human_needed,
                )

        if not capacity.acquire(blocking=False):
            return [], "read_capacity_saturated"
        try:
            future = executor.submit(copy_context().run, _build_readiness_rows)
        except BaseException:
            capacity.release()
            raise
        future.add_done_callback(lambda _future: capacity.release())
        try:
            rows = future.result(timeout=timeout_budget)
            return list(rows or []), None
        except _FuturesTimeoutError:
            future.add_done_callback(_discard_late_management_read_result_sync)
            return [], "read_timeout"

    # -----------------------------------------------------------------------
    # 6. Human Inbox & HIQ Backlog
    # -----------------------------------------------------------------------
    def get_human_inbox(
        self,
        source_type: Optional[str] = None,
        status: Optional[str] = None,
        priority: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
        identity: Optional[Any] = None,
        completed_contributors: Optional[Dict[str, Tuple[List[Dict[str, Any]], Dict[str, Any]]]] = None,
        contributors: Optional[Sequence[str]] = None,
        compact: bool = False,
        meeting_action_detail: bool = False,
    ) -> Dict[str, Any]:
        """Compose the human inbox from its contributors, read concurrently.

        Each contributor is bounded by ``human_inbox_surface_timeout_seconds``;
        a slow or failed contributor degrades only its own surface. Contributors
        that finish are also recorded in ``completed_contributors`` (when given)
        so a caller whose own budget expires can still compose them.
        """
        snap = self._utc_now()
        store = _MANAGEMENT_STORE_OVERRIDE.get() or self._resolve_store()
        completed = completed_contributors if completed_contributors is not None else {}
        failures: Dict[str, Dict[str, Any]] = {}
        target_contributors = (
            tuple(contributors)
            if contributors is not None
            else _human_inbox_contributors_for_source_type(source_type)
        )
        readers = self._human_inbox_contributor_readers(
            store,
            snap,
            identity=identity,
            contributors=target_contributors,
            only_human_needed=True,
            meeting_action_detail=meeting_action_detail,
        )
        if not readers:
            return self.compose_human_inbox(
                snap,
                completed={},
                failures={},
                store_missing=store is None,
                source_type=source_type,
                status=status,
                priority=priority,
                page_token=page_token,
                page_size=page_size,
                compact=compact,
            )

        timeout_budget = human_inbox_surface_timeout_seconds()
        outer_remaining = remaining_management_read_budget()
        if outer_remaining is not None:
            timeout_budget = min(timeout_budget, outer_remaining)
        # The persona contributor carries its own bound of the same length;
        # the grace lets it report its own reason before the shared wait does.
        wait_budget = timeout_budget + 0.15
        if outer_remaining is not None:
            wait_budget = min(wait_budget, outer_remaining)

        scope = request_read_scope()
        scope.__enter__()
        contributor_deadline = time.monotonic() + float(timeout_budget)
        outer_deadline = management_read_deadline.get()
        if outer_deadline is not None:
            contributor_deadline = min(outer_deadline, contributor_deadline)
        deadline_token = management_read_deadline.set(contributor_deadline)
        futures: Dict[Any, str] = {}
        warm_futures: List[Any] = []
        try:
            raw_store = getattr(store, "_target", store)
            raw_dict = getattr(raw_store, "__dict__", {})
            review_queue = getattr(getattr(raw_store, "ooda_management", None), "review_queue", None)
            need_approvals = "approval_queue" in readers
            need_reviews = "governance_review_queue" in readers
            if (
                (need_approvals or need_reviews)
                and review_queue is not None
                and "list_governance_review_queue_items" not in raw_dict
            ):
                for raw_name, warm_name, attr_name, enabled in (
                    ("list_approval_decisions", "read_pending_approval_decisions", "read_pending_approval_decisions", need_approvals or need_reviews),
                    ("list_deployment_plans", "list_deployment_plans", "_deployment_plans_reader", need_reviews),
                    ("list_evolution_decisions", "read_decidable_evolution_decisions", "read_decidable_evolution_decisions", need_reviews),
                ):
                    if enabled and raw_name not in raw_dict:
                        reader_fn = getattr(review_queue, attr_name, None)
                        if callable(reader_fn):
                            _warm = submit_owner_read(
                                _HEALTH_OWNER_READ_EXECUTOR,
                                reader_fn,
                                warm_key=warm_name,
                            )
                            if _warm is not None:
                                warm_futures.append(_warm)
            if (
                need_reviews
                and _is_unpatched_port_method(raw_store, "list_approval_queue_items")
                and _is_unpatched_port_method(raw_store, "list_governance_review_queue_items")
                and _is_unpatched_port_method(raw_store, "list_incidents")
                and _is_unpatched_port_method(raw_store, "list_deployment_plans")
            ):
                _warm = submit_owner_read(
                    _HEALTH_OWNER_READ_EXECUTOR,
                    raw_store.list_deployment_plans,
                    warm_key="list_deployment_plans",
                )
                if _warm is not None:
                    warm_futures.append(_warm)

            def _run(key: str, reader: Callable[[], Tuple[List[Dict[str, Any]], Dict[str, Any]]]) -> None:
                try:
                    completed[key] = reader()
                except _HumanInboxContributorDegraded as exc:
                    failures[key] = self._human_inbox_timeout_surface(key, snap, exc.reason)
                except BaseException as exc:
                    if _is_contributor_timeout_error(exc):
                        failures[key] = self._human_inbox_timeout_surface(key, snap, "read_timeout")
                        return
                    log.warning("bff.human_inbox contributor %s failed: %s", key, type(exc).__name__)
                    failures[key] = {
                        "status": "degraded",
                        "source": "read_store",
                        "reason": "contributor_read_error",
                        "message": f"{key} contributor failed: {type(exc).__name__}: {exc}",
                        "snapshot_at": snap,
                    }

            for key, reader in readers.items():
                futures[_HUMAN_INBOX_CONTRIBUTOR_EXECUTOR.submit(copy_context().run, _run, key, reader)] = key
            _done, not_done = _futures_wait(list(futures), timeout=wait_budget)
            for fut in not_done:
                key = futures[fut]
                fut.cancel()
                fut.add_done_callback(_discard_late_management_read_result_sync)
                failures.setdefault(key, self._human_inbox_timeout_surface(key, snap))
        finally:
            management_read_deadline.reset(deadline_token)
            for wf in warm_futures:
                if not wf.done():
                    wf.cancel()
            scope.__exit__(None, None, None)

        completed_snapshot = dict(completed)
        if (failures.get("meetings", {}).get("reason") == "read_timeout"
                and (meeting_action_detail or not hasattr(store, "list_meetings"))):
            from services.control_plane.bff.meetings.client import cached_human_inbox_meeting_items
            cached_items, cached_surface = cached_human_inbox_meeting_items(
                snap, identity=identity, reason=failures["meetings"]["reason"],
                research_only=meeting_action_detail,
            )
            if cached_surface.get("staleness", {}).get("served_from") == "cache":
                completed_snapshot["meetings"] = cached_items, cached_surface

        return self.compose_human_inbox(
            snap,
            completed=completed_snapshot,
            failures=failures,
            source_type=source_type,
            status=status,
            priority=priority,
            page_token=page_token,
            page_size=page_size,
            compact=compact,
        )

    @staticmethod
    def _human_inbox_timeout_surface(key: str, snap: str, reason: str = "read_timeout") -> Dict[str, Any]:
        return {
            "status": "degraded",
            "source": "management_read_timeout",
            "reason": reason,
            "message": (
                f"{key} exceeded the Human Inbox surface budget; "
                "completed contributors are returned as a partial result."
                if reason == "read_timeout"
                else f"{key} was not read: {reason}; completed contributors are returned as a partial result."
            ),
            "snapshot_at": snap,
            "staleness": ({"served_from": "unavailable", "last_known_at": None} if key == "meetings"
                          else {"served_from": "timeout_degraded", "last_known_at": snap}),
        }

    def _human_inbox_contributor_readers(
        self,
        store: Any,
        snap: str,
        *,
        identity: Optional[Any] = None,
        contributors: Optional[Sequence[str]] = None,
        only_human_needed: bool = True,
        meeting_action_detail: bool = False,
    ) -> Dict[str, Callable[[], Tuple[List[Dict[str, Any]], Dict[str, Any]]]]:
        """One reader per contributor; each returns (records, surface) or raises."""
        readers: Dict[str, Callable[[], Tuple[List[Dict[str, Any]], Dict[str, Any]]]] = {}
        allowed = (
            {str(c).strip() for c in contributors if str(c).strip()}
            if contributors is not None
            else None
        )

        def _unavailable(message: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
            return [], {"status": "unavailable", "source": "missing", "snapshot_at": snap, "message": message}

        def _approvals() -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
            if not (hasattr(store, "list_approval_queue_items") or hasattr(store, "list_approval_records")):
                return _unavailable("Approval queue has no readable source records.")
            records = read_pending_approval_queue_items(store)
            source = "read_store"
            if hasattr(store, "dataset_source"):
                try:
                    source = str(store.dataset_source("approval_queue_items"))
                except Exception:
                    source = "read_store"
            surface: Dict[str, Any] = {"status": "ok", "source": source, "snapshot_at": snap}
            if source == "local_snapshot":
                surface["status"] = "degraded"
                surface["note"] = "Served from local BFF snapshot fallback instead of a backend-owned read store."
            return [r for r in records if isinstance(r, dict)], surface

        def _reviews() -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
            if not hasattr(store, "list_governance_review_queue_items"):
                return _unavailable("Governance review queue has no readable source records.")
            records = read_decidable_governance_review_queue_items(store)
            if (
                _is_unpatched_port_method(store, "list_governance_review_queue_items")
                and authorization.get() is not None
                and hasattr(store, "dataset_source")
            ):
                try:
                    plans_source = str(store.dataset_source("deployment_plans"))
                except Exception:
                    plans_source = "read_store"
                if plans_source == "unavailable":
                    rem = remaining_management_read_budget()
                    if rem is not None and rem <= 0.0:
                        raise TimeoutError("deployment_plans exceeded management read budget")
                    raise RuntimeError("Deployment plan owner read unavailable")
            return [r for r in records if isinstance(r, dict)], {
                "status": "ok", "source": "read_store", "snapshot_at": snap,
            }

        def _incidents() -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
            if not hasattr(store, "list_incidents"):
                return _unavailable("Incidents have no readable source records.")
            return read_open_incidents(store), {"status": "ok", "source": "read_store", "snapshot_at": snap}

        def _personas() -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
            rows, degradation_reason = self._bounded_persona_readiness_rows(
                snap, store, only_human_needed=only_human_needed
            )
            if degradation_reason is not None:
                raise _HumanInboxContributorDegraded("persona_readiness", degradation_reason)
            return [r for r in rows if isinstance(r, dict)], {
                "status": "ok", "source": "bff_composed", "snapshot_at": snap,
            }

        def _meetings() -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
            from services.control_plane.bff.meetings.client import read_human_inbox_meeting_items
            return read_human_inbox_meeting_items(
                snap, store=store, identity=identity, research_only=meeting_action_detail,
            )

        if store is not None:
            if allowed is None or "approval_queue" in allowed:
                readers["approval_queue"] = _approvals
            if allowed is None or "governance_review_queue" in allowed:
                readers["governance_review_queue"] = _reviews
            if allowed is None or "incidents" in allowed:
                readers["incidents"] = _incidents
            if (allowed is None or "persona_readiness" in allowed) and hasattr(store, "list_personas"):
                readers["persona_readiness"] = _personas
        if allowed is None or "meetings" in allowed:
            from services.consultation.client import ConsultationServiceClient
            from services.control_plane.bff.research.client import resolve_orchestrator_base_url
            # An unconfigured Research owner must report an incomplete action read.
            if (meeting_action_detail or hasattr(store, "list_meetings")
                    or ConsultationServiceClient.configured() or resolve_orchestrator_base_url()):
                readers["meetings"] = _meetings
        return readers

    def compose_human_inbox(
        self,
        snap: str,
        *,
        completed: Mapping[str, Tuple[List[Dict[str, Any]], Dict[str, Any]]],
        failures: Mapping[str, Dict[str, Any]],
        store_missing: bool = False,
        source_type: Optional[str] = None,
        status: Optional[str] = None,
        priority: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
        compact: bool = False,
    ) -> Dict[str, Any]:
        """Project loaded contributors through the canonical inbox projection."""
        surfaces: Dict[str, Dict[str, Any]] = {}
        failure_surfaces = {k: dict(v) for k, v in failures.items() if k not in completed}
        if store_missing:
            surfaces["human_inbox"] = {"status": "unavailable", "source": "missing", "snapshot_at": snap}
            failure_surfaces["store"] = {
                "status": "unavailable",
                "source": "missing",
                "dataset": "human_inbox",
                "snapshot_at": snap,
                "message": "Store unavailable",
            }

        def _records(key: str) -> List[Dict[str, Any]]:
            return list(completed[key][0]) if key in completed else []

        for key in ("approval_queue", "governance_review_queue", "incidents", "persona_readiness", "meetings"):
            if key in completed:
                surfaces[key] = completed[key][1]
                if key == "meetings" and surfaces[key].get("status") in {"degraded", "unavailable", "denied"}:
                    failure_surfaces[key] = surfaces[key]
            elif key in failure_surfaces:
                surfaces[key] = failure_surfaces[key]
        items = _human_inbox_project_items(
            snapshot_at=snap,
            review_records=_records("governance_review_queue"),
            approval_records=_records("approval_queue"),
            incident_records=_records("incidents"),
            persona_rows=_records("persona_readiness"),
            compact=compact,
        )
        meeting_records = _records("meetings")
        if meeting_records:
            items = list(items) + [r for r in meeting_records if isinstance(r, dict)]
            items.sort(
                key=lambda item: (
                    _HUMAN_INBOX_PRIORITY_RANK.get(str(item.get("priority") or "unknown"), 0),
                    str(item.get("created_at") or ""),
                    str(item.get("id") or ""),
                ),
                reverse=True,
            )
        if source_type and meeting_records:
            req_types = {part.strip().lower() for part in source_type.split(",") if part.strip()}
            pre_filtered = [
                item for item in items
                if str(item.get("source_type") or item.get("inboxType") or "").lower() in req_types
                or str(item.get("kind") or "").lower() in req_types
            ]
            filtered = _human_inbox_filter_items(pre_filtered, source_type=None, status=status, priority=priority)
        else:
            filtered = _human_inbox_filter_items(items, source_type=source_type, status=status, priority=priority)
        page_items, next_token = _page_slice(filtered, page_token, page_size)
        if not store_missing:
            surfaces["human_inbox"] = _aggregate_group_surface("human_inbox", list(surfaces.values()), snapshot_at=snap)

        summary = _human_inbox_summary(filtered, len(page_items))
        if "meetings" in completed or "meetings" in failure_surfaces:
            summary["meeting_count"] = len([item for item in filtered if item.get("source_type") == "meeting"])
        summary["priority_counts"] = {
            level: sum(1 for x in filtered if str(x.get("priority") or "").lower() == level)
            for level in ("critical", "high", "medium", "low")
        }
        meta: Dict[str, Any] = {"snapshot_at": snap, "version": "v1", "surfaces": surfaces}
        if failure_surfaces:
            meta["partial"] = True
            meta["degradation"] = {
                "reason": "one_or_more_human_inbox_contributors_incomplete",
                "contributors": sorted(failure_surfaces.keys()),
            }
        rendered_items = (
            [_human_inbox_cockpit_embed_item(item) for item in page_items]
            if compact
            else _management_prune_camel_aliases(page_items)
        )
        return {
            "data": {
                "id": "management-human-inbox",
                "items": rendered_items,
                "summary": summary,
            },
            "page_info": {"next_page_token": next_token, "total": len(filtered), "page_size": page_size},
            "meta": meta,
        }

    def get_human_inbox_detail_result(
        self,
        item_id: str,
        identity: Optional[Any] = None,
    ) -> Tuple[Optional[Dict[str, Any]], List[str]]:
        target_contributors = _human_inbox_contributors_for_item_id(item_id)
        target_source_type = _human_inbox_source_type_for_item_id(item_id)
        meeting_action_detail = target_source_type == "meeting" and item_id.strip().lower().startswith("meeting_action:")
        inbox_kwargs: Dict[str, Any] = {
            "page_size": 2000,
            "identity": identity,
        }
        if target_source_type is not None:
            inbox_kwargs["source_type"] = target_source_type
        if target_contributors is not None:
            try:
                params = inspect.signature(self.get_human_inbox).parameters
            except (TypeError, ValueError):
                params = {}
            accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
            if "contributors" in params or accepts_kwargs:
                inbox_kwargs["contributors"] = target_contributors
            if meeting_action_detail and ("meeting_action_detail" in params or accepts_kwargs):
                inbox_kwargs["meeting_action_detail"] = True
        res = self.get_human_inbox(**inbox_kwargs)
        items = res.get("data", {}).get("items", [])
        raw_failures = list(res.get("meta", {}).get("degradation", {}).get("contributors", []) or [])
        if target_contributors is not None:
            allowed_failures = set(target_contributors) | {"store"}
            failures = [c for c in raw_failures if c in allowed_failures]
            if "meetings" in failures:
                meetings_surface = (res.get("meta", {}).get("surfaces", {}) or {}).get("meetings")
                sub_surfaces = meetings_surface.get("surfaces") if isinstance(meetings_surface, dict) else None
                if isinstance(sub_surfaces, dict):
                    consult_surf = sub_surfaces.get("consultation") if isinstance(sub_surfaces.get("consultation"), dict) else {}
                    research_surf = sub_surfaces.get("research") if isinstance(sub_surfaces.get("research"), dict) else {}
                    if (
                        not meeting_action_detail
                        and consult_surf.get("status") == "ok"
                        and research_surf.get("reason") == "research_owner_unconfigured"
                    ):
                        failures = [c for c in failures if c != "meetings"]
        else:
            failures = raw_failures
        for item in items:
            if _human_inbox_detail_match(item, item_id):
                return {"data": item, "meta": res.get("meta", {})}, failures
        return None, failures

    def get_human_inbox_detail(self, item_id: str, identity: Optional[Any] = None) -> Optional[Dict[str, Any]]:
        detail, failures = self.get_human_inbox_detail_result(item_id, identity=identity)
        if detail is not None:
            return detail
        if failures:
            raise _default_bff_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Human inbox detail could not be resolved from a partial aggregate",
                "One or more Human Inbox contributors timed out or failed; retry before treating the item as absent.",
                precondition_failed="human_inbox_partial_read",
                suggestion="Retry the Human Inbox detail after the degraded contributor recovers.",
            )
        return None

    def get_hiq_backlog(
        self,
        source_type: Optional[str] = None,
        status: Optional[str] = None,
        kind: Optional[str] = None,
        priority: Optional[str] = None,
        q: str = "",
        page_token: Optional[str] = None,
        page_size: int = 50,
        identity: Optional[Any] = None,
    ) -> Dict[str, Any]:
        inbox = self.get_human_inbox(
            source_type=source_type,
            status=status,
            priority=priority,
            page_size=2000,
            identity=identity,
        )
        items = inbox.get("data", {}).get("items", [])

        filtered = []
        for item in items:
            st = item.get("source_type")
            if source_type and st != source_type:
                continue
            if not source_type and st not in ("incident", "governance_approval", "governance_review", "approval", "readiness_blocker"):
                continue
            if kind and (item.get("details") or {}).get("kind") != kind:
                continue
            if q and q.lower() not in json.dumps(item).lower():
                continue
            filtered.append(item)

        page_items, next_token = _page_slice(filtered, page_token, page_size)
        return {
            "data": {
                "id": "management-hiq-backlog",
                "items": page_items,
                "summary": {
                    "total": len(filtered),
                    "total_items": len(filtered),
                    "status_counts": {
                        "pending": sum(1 for x in filtered if x.get("status") in ("pending", "open", "active")),
                        "resolved": sum(1 for x in filtered if x.get("status") in ("resolved", "completed", "approved", "rejected")),
                    },
                },
            },
            "page_info": {
                "next_page_token": next_token,
                "total": len(filtered),
                "page_size": page_size,
            },
            "meta": inbox.get("meta", {}),
        }

    def get_operator_alerts(self, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        snap = snapshot_at or self._utc_now()
        store = self._resolve_store()
        surfaces: Dict[str, Any] = {}

        if store is None:
            alerts_surface = {"status": "unavailable", "source": "missing", "dataset": "alerts", "snapshot_at": snap}
            meta = _snapshot_meta(snap)
            meta["surfaces"] = {
                "alerts": alerts_surface,
                "incident_feed": alerts_surface,
                "review_queue": alerts_surface,
                "approval_queue": alerts_surface,
                "kill_switch": alerts_surface,
                "runtime_roster": alerts_surface,
                "telemetry_summary": alerts_surface,
            }
            return {
                "alerts": [],
                "summary": {
                    "total_active": 0,
                    "highest_severity": "normal",
                    "by_severity": {"critical": 0, "high": 0, "medium": 0, "low": 0, "normal": 0},
                    "by_category": {"incident": 0, "governance": 0, "runtime": 0, "kill_switch": 0},
                },
                "meta": meta,
            }

        # 1. Incidents
        incident_alerts = []
        try:
            if hasattr(store, "list_incidents"):
                raw_incidents = read_open_incidents(store)
            elif hasattr(store, "list_incident_alerts"):
                raw_incidents = store.list_incident_alerts() or []
            else:
                raw_incidents = []
            for inc in raw_incidents:
                if not isinstance(inc, dict):
                    continue
                st = str(inc.get("status") or "").lower()
                if st in ("open", "active", "triggered", "elevated", "investigating"):
                    inc_id = str(inc.get("incident_id") or inc.get("id") or "")
                    incident_alerts.append({
                        "alert_id": inc_id or f"inc-{len(incident_alerts)}",
                        "severity": str(inc.get("severity") or "high").lower(),
                        "category": "incident",
                        "raised_at": inc.get("created_at") or snap,
                        "summary": inc.get("title") or inc.get("summary") or "Active incident",
                        "status": st,
                    })
            surfaces["incident_feed"] = {"status": "ok", "source": "store"}
        except Exception:
            surfaces["incident_feed"] = {"status": "unavailable", "source": "error"}

        # 2. Governance review queue
        gov_alerts = []
        try:
            if hasattr(store, "list_governance_review_queue_items"):
                reviews = store.list_governance_review_queue_items() or []
                for rev in reviews:
                    if isinstance(rev, dict) and str(rev.get("status") or "").lower() in ("pending", "in_review", "open"):
                        gov_alerts.append({
                            "alert_id": str(rev.get("item_id") or rev.get("id") or ""),
                            "severity": str(rev.get("risk_level") or rev.get("priority") or "medium").lower(),
                            "category": "governance",
                            "raised_at": rev.get("submitted_at") or rev.get("created_at") or snap,
                            "summary": rev.get("title") or rev.get("item_type") or "Pending governance review",
                            "status": str(rev.get("status") or "pending").lower(),
                        })
            surfaces["review_queue"] = {"status": "ok", "source": "store"}
        except Exception:
            surfaces["review_queue"] = {"status": "unavailable", "source": "error"}

        # 3. Approval queue
        approval_alerts = []
        try:
            if hasattr(store, "list_approval_queue_items"):
                approvals = store.list_approval_queue_items() or []
                for app in approvals:
                    if isinstance(app, dict) and str(app.get("decision_state") or app.get("status") or "").lower() in ("pending", "in_review", "open"):
                        approval_alerts.append({
                            "alert_id": str(app.get("decision_id") or app.get("id") or ""),
                            "severity": str(app.get("risk_level") or app.get("priority") or "high").lower(),
                            "category": "governance",
                            "raised_at": app.get("submitted_at") or app.get("created_at") or snap,
                            "summary": app.get("title") or app.get("decision_type") or "Pending operator approval",
                            "status": str(app.get("decision_state") or app.get("status") or "pending").lower(),
                        })
            surfaces["approval_queue"] = {"status": "ok", "source": "store"}
        except Exception:
            surfaces["approval_queue"] = {"status": "unavailable", "source": "error"}

        # 4. Kill switch
        kill_alerts = []
        try:
            if hasattr(store, "get_kill_switch_status"):
                ks = store.get_kill_switch_status() or {}
                if isinstance(ks, dict) and ks.get("active"):
                    kill_alerts.append({
                        "alert_id": "alert-kill-switch-active",
                        "severity": "critical",
                        "category": "kill_switch",
                        "raised_at": ks.get("last_triggered_at") or snap,
                        "summary": "Kill switch is active",
                        "status": "active",
                    })
            surfaces["kill_switch"] = {"status": "ok", "source": "store"}
        except Exception:
            surfaces["kill_switch"] = {"status": "unavailable", "source": "error"}

        # 5. Runtime anomalies / alerts
        runtime_alerts = []
        try:
            runtime_bindings = []
            if hasattr(store, "list_runtime_bindings"):
                runtime_bindings = _cockpit_shared_runtime_bindings(store)
            surfaces["runtime_roster"] = {"status": "ok", "source": "store"}
            surfaces["telemetry_summary"] = {"status": "ok", "source": "store"}
            telemetry_map = {}
            if hasattr(store, "list_telemetry_summaries"):
                t_res = _cockpit_shared_telemetry_summaries(store)
                if isinstance(t_res, dict):
                    telemetry_map = t_res
                elif isinstance(t_res, list):
                    telemetry_map = {str(t.get("runtime_id") or t.get("id") or ""): t for t in t_res if isinstance(t, dict)}
            for b in runtime_bindings:
                if not isinstance(b, dict):
                    continue
                rt_id = str(b.get("runtime_id") or b.get("id") or "")
                if not rt_id:
                    continue
                t_entry = telemetry_map.get(rt_id) or {}
                dd = _as_float(t_entry.get("drawdown") or (t_entry.get("metrics") or {}).get("drawdown"))
                if dd is not None and dd >= 0.10:
                    runtime_alerts.append({
                        "alert_id": f"alert-runtime-{rt_id}",
                        "severity": "high",
                        "category": "runtime",
                        "raised_at": t_entry.get("collected_at") or snap,
                        "summary": f"Runtime {rt_id} drawdown breach ({dd:.2%})",
                        "status": "active",
                    })
        except Exception:
            surfaces["runtime_roster"] = {"status": "unavailable", "source": "error"}
            surfaces["telemetry_summary"] = {"status": "unavailable", "source": "error"}

        alerts = incident_alerts + gov_alerts + approval_alerts + kill_alerts + runtime_alerts
        alerts_surface = _aggregate_group_surface("alerts", list(surfaces.values()), snapshot_at=snap)

        meta = _snapshot_meta(snap)
        meta["acknowledgement_supported"] = True
        meta["surfaces"] = {
            "alerts": alerts_surface,
            **surfaces,
        }

        by_sev: Dict[str, int] = {}
        by_cat: Dict[str, int] = {}
        for a in alerts:
            s = str(a.get("severity") or "normal").lower()
            c = str(a.get("category") or "runtime").lower()
            by_sev[s] = by_sev.get(s, 0) + 1
            by_cat[c] = by_cat.get(c, 0) + 1

        highest = "normal"
        for candidate in ("critical", "sev1", "high", "sev2", "medium", "sev3", "low", "normal"):
            if by_sev.get(candidate, 0) > 0:
                highest = candidate
                break

        return {
            "alerts": alerts,
            "summary": {
                "total_active": len(alerts),
                "highest_severity": highest,
                "by_severity": by_sev,
                "by_category": by_cat,
            },
            "meta": meta,
        }

    def get_management_anomalies(self, snapshot_at: Optional[str] = None) -> Dict[str, Any]:
        snap = snapshot_at or self._utc_now()
        store = self._resolve_store()
        anomalies: List[Dict[str, Any]] = []
        surfaces: Dict[str, Any] = {}

        if store is None:
            surface = {"status": "unavailable", "source": "missing", "dataset": "management_anomalies", "snapshot_at": snap}
            meta = _snapshot_meta(snap)
            meta["surfaces"] = {
                "management_anomalies": surface,
                "anomalies": surface,
            }
            return {
                "items": [],
                "summary": {"total": 0},
                "meta": meta,
            }

        # 1. Incidents
        try:
            if hasattr(store, "list_incidents"):
                findings = read_open_incidents(store)
                for f in findings:
                    if not isinstance(f, dict):
                        continue
                    f_id = str(f.get("id") or f.get("incident_id") or "")
                    if not f_id:
                        continue
                    anomalies.append({
                        "id": f_id,
                        "kind": f.get("kind") or "incident",
                        "severity": str(f.get("severity") or f.get("risk_level") or "medium").lower(),
                        "status": f.get("status") or "active",
                        "summary": f.get("title") or f.get("summary") or f_id,
                        "created_at": f.get("created_at") or snap,
                    })
                incident_source = "store"
                source_fn = getattr(store, "dataset_source", None)
                if callable(source_fn):
                    try:
                        incident_source = str(source_fn("incidents"))
                    except Exception:
                        incident_source = "error"
                if incident_source in ("missing", "unavailable", "error"):
                    surfaces["incidents"] = {"status": "unavailable", "source": incident_source}
                else:
                    surfaces["incidents"] = {"status": "ok", "source": "store"}
            else:
                surfaces["incidents"] = {"status": "unavailable", "source": "missing"}
        except Exception:
            surfaces["incidents"] = {"status": "unavailable", "source": "error"}

        # 2. Runtime anomalies
        try:
            runtime_bindings = []
            if hasattr(store, "list_runtime_bindings"):
                runtime_bindings = _cockpit_shared_runtime_bindings(store)
            telemetry_map = {}
            if hasattr(store, "list_telemetry_summaries"):
                t_res = _cockpit_shared_telemetry_summaries(store)
                if isinstance(t_res, dict):
                    telemetry_map = t_res
                elif isinstance(t_res, list):
                    telemetry_map = {str(t.get("runtime_id") or t.get("id") or ""): t for t in t_res if isinstance(t, dict)}
            for b in runtime_bindings:
                if not isinstance(b, dict):
                    continue
                rt_id = str(b.get("runtime_id") or b.get("id") or "")
                if not rt_id:
                    continue
                t_entry = telemetry_map.get(rt_id) or {}
                dd = _as_float(t_entry.get("drawdown") or (t_entry.get("metrics") or {}).get("drawdown"))
                if dd is not None and dd >= 0.10:
                    anomalies.append({
                        "id": f"anomaly-runtime-{rt_id}",
                        "kind": "runtime_alert",
                        "severity": "high",
                        "status": "active",
                        "summary": f"Runtime {rt_id} drawdown breach ({dd:.2%})",
                        "raised_at": t_entry.get("collected_at") or snap,
                    })
            surfaces["runtime_roster"] = {"status": "ok", "source": "store"}
            surfaces["telemetry_summary"] = {"status": "ok", "source": "store"}
        except Exception:
            surfaces["runtime_roster"] = {"status": "unavailable", "source": "error"}
            surfaces["telemetry_summary"] = {"status": "unavailable", "source": "error"}

        anomalies_surface = _aggregate_group_surface("management_anomalies", list(surfaces.values()), snapshot_at=snap)

        meta = _snapshot_meta(snap)
        meta["surfaces"] = {
            "management_anomalies": anomalies_surface,
            "anomalies": anomalies_surface,
            **surfaces,
        }

        return {
            "items": anomalies,
            "summary": {"total": len(anomalies)},
            "meta": meta,
        }

    def _read_downstream_health_probes(self, store: Any) -> Dict[str, Any]:
        """Read-only snapshot of downstream component health probes (in-process, zero network calls)."""
        if store is not None and hasattr(store, "get_downstream_health_probes"):
            try:
                probes = store.get_downstream_health_probes()
                if isinstance(probes, Mapping):
                    return dict(probes)
            except Exception:
                pass
        try:
            from services.control_plane.bff.downstream_health_monitor import get_downstream_health_monitor

            monitor = get_downstream_health_monitor()
            if monitor is not None:
                if hasattr(monitor, "_store") and hasattr(monitor._store, "list_probes"):
                    return dict(monitor._store.list_probes() or {})
                state = getattr(monitor, "_state", None)
                if isinstance(state, Mapping):
                    return dict(state)
        except Exception:
            pass
        return {}

    def _build_cockpit_today_section(
        self,
        *,
        trading_pulse: Dict[str, Any],
        snapshot_at: str,
    ) -> Dict[str, Any]:
        """Per-trading-persona daily cycle health (at most one owner read) + latest decision outcome."""
        store = self._resolve_store()
        tp_data = trading_pulse.get("data") if isinstance(trading_pulse.get("data"), dict) else {}
        runtime_rows = list(tp_data.get("runtime_rows") or [])
        operator_scope = (tp_data.get("summary") or {}).get("operator_scope") or {}
        tenant_id = str(operator_scope.get("tenant_id") or selected_tenant.get() or "").strip()

        persona_rows: List[Dict[str, Any]] = []
        seen_pids: Set[str] = set()
        for row in runtime_rows:
            if not isinstance(row, dict):
                continue
            pid = str(row.get("persona_id") or "").strip()
            if not pid or pid in seen_pids:
                continue
            seen_pids.add(pid)
            persona_rows.append(row)

        persona_ids = [str(r.get("persona_id") or "").strip() for r in persona_rows]
        cycle_map: Dict[str, Dict[str, Any]] = {}
        cycle_surface_status = "ok"
        cycle_surface_reason: Optional[str] = None
        if persona_ids:
            ooda_mgmt = getattr(store, "ooda_management", None) if store is not None else None
            ooda_port = getattr(ooda_mgmt, "ooda", None) if ooda_mgmt is not None else None
            if ooda_port is not None and tenant_id:
                try:
                    cycle_map = _shared_fleet_cycle_health(store, tenant_id, persona_ids)
                    if cycle_map and all(
                        isinstance(v, dict) and v.get("failure_reason") == "cycle_owner_unavailable"
                        for v in cycle_map.values()
                    ):
                        cycle_surface_status = "unavailable"
                        cycle_surface_reason = "cycle_owner_unavailable"
                except Exception:
                    cycle_surface_status = "unavailable"
                    cycle_surface_reason = "cycle_owner_unavailable"
            else:
                cycle_surface_status = "degraded"
                cycle_surface_reason = "cycle_owner_unconfigured"

        items: List[Dict[str, Any]] = []
        status_counts: Dict[str, int] = {"completed": 0, "running": 0, "failed": 0, "unobserved": 0, "unavailable": 0}
        for row in persona_rows:
            pid = str(row.get("persona_id") or "").strip()
            raw_cycle = cycle_map.get(pid) if isinstance(cycle_map.get(pid), dict) else {}
            raw_cycle_status = str(raw_cycle.get("status") or "").strip().lower()
            raw_cycle_reason = raw_cycle.get("failure_reason")
            if raw_cycle_reason == "cycle_owner_unavailable":
                norm_cycle_status = "unavailable"
            elif raw_cycle_status in {"completed", "running", "failed", "unobserved"}:
                norm_cycle_status = raw_cycle_status
            elif raw_cycle_status == "unavailable" and raw_cycle_reason in {"no_valid_daily_cycle_packet", "no_daily_cycle_packet"}:
                norm_cycle_status = "unobserved"
            elif not raw_cycle and cycle_surface_status == "unavailable":
                norm_cycle_status = "unavailable"
                raw_cycle_reason = cycle_surface_reason
            else:
                norm_cycle_status = "unobserved"
                raw_cycle_reason = raw_cycle_reason or ("no_daily_cycle_packet" if cycle_surface_status == "ok" else cycle_surface_reason)
            status_counts[norm_cycle_status] = status_counts.get(norm_cycle_status, 0) + 1

            raw_outcome = row.get("latest_outcome") if isinstance(row.get("latest_outcome"), dict) else {}
            raw_outcome_status = str(raw_outcome.get("status") or "unavailable").strip().lower()
            decision_status = (
                str(raw_outcome.get("decision_status") or "available")
                if raw_outcome_status == "available"
                else raw_outcome_status
            )
            latest_decision = {
                "action": raw_outcome.get("action"),
                "quantity": raw_outcome.get("quantity") if raw_outcome.get("quantity") is not None else raw_outcome.get("requested_quantity"),
                "status": decision_status,
                "reason": raw_outcome.get("reason") if raw_outcome.get("reason") is not None else raw_outcome.get("reason_code"),
                "occurred_at": raw_outcome.get("occurred_at"),
                "symbol": raw_outcome.get("symbol") or row.get("underlying_symbol"),
                "journey_id": raw_outcome.get("journey_id"),
                "submitted_to_broker": raw_outcome.get("submitted_to_broker"),
            }

            items.append({
                "persona_id": pid,
                "persona_name": row.get("persona_name"),
                "runtime_id": row.get("runtime_id"),
                "runtime_binding_id": row.get("runtime_binding_id"),
                "underlying_symbol": row.get("underlying_symbol"),
                "deployment_stage": row.get("deployment_stage"),
                "runtime_status": row.get("status"),
                "daily_cycle": {
                    "status": norm_cycle_status,
                    "updated_at": raw_cycle.get("updated_at"),
                    "failure_reason": raw_cycle_reason,
                    "stage": raw_cycle.get("stage"),
                    "last_packet_id": raw_cycle.get("last_packet_id"),
                },
                "latest_decision": latest_decision,
            })

        if operator_scope.get("status") in {"unavailable", "partial"}:
            cycle_surface_status = "unavailable" if operator_scope["status"] == "unavailable" else "degraded"
            cycle_surface_reason = operator_scope.get("reason") or "operator_scope_unverified"

        surface: Dict[str, Any] = {
            "status": cycle_surface_status,
            "source": "persona_cycle_owner",
            "snapshot_at": snapshot_at,
        }
        if cycle_surface_reason:
            surface["reason"] = cycle_surface_reason
        return {
            "items": items,
            "summary": {
                "persona_count": len(items),
                **{f"{k}_count": v for k, v in status_counts.items()},
            },
            "meta": {
                "snapshot_at": snapshot_at,
                "surfaces": {"today": surface},
            },
        }

    def _build_cockpit_attention_section(
        self,
        *,
        runtime_health: Dict[str, Any],
        trading_pulse: Dict[str, Any],
        snapshot_at: str,
    ) -> Dict[str, Any]:
        """Deduplicated, read-only attention list reusing already-read cockpit owner data."""
        store = self._resolve_store()
        incidents: List[Dict[str, Any]] = []
        all_bindings: List[Dict[str, Any]] = []
        raw_personas: List[Dict[str, Any]] = []
        incident_surface_status = "ok"
        if store is not None:
            try:
                if hasattr(store, "list_incidents"):
                    incidents = read_open_incidents(store)
                elif hasattr(store, "list_incident_alerts"):
                    incidents = store.list_incident_alerts() or []
            except Exception:
                incident_surface_status = "unavailable"
            try:
                if hasattr(store, "list_runtime_bindings"):
                    all_bindings = [b for b in _cockpit_shared_runtime_bindings(store) if isinstance(b, dict)]
            except Exception:
                all_bindings = []
            try:
                if hasattr(store, "list_personas"):
                    fetched = shared_persona_directory_list(store, lambda: store.list_personas(), _attention_persona_bindings(all_bindings, incidents))
                    if isinstance(fetched, list):
                        raw_personas = [p for p in fetched if isinstance(p, dict)]
            except Exception:
                raw_personas = []

        personas_by_id: Dict[str, Dict[str, Any]] = {}
        for p in raw_personas:
            pid = str(p.get("persona_id") or p.get("id") or "").strip()
            if pid:
                personas_by_id[pid] = p

        tp_data = trading_pulse.get("data") if isinstance(trading_pulse.get("data"), dict) else {}
        admitted_bindings = [
            {
                "runtime_id": r.get("runtime_id"),
                "runtime_binding_id": r.get("runtime_binding_id"),
                "binding_id": r.get("runtime_binding_id"),
                "persona_id": r.get("persona_id"),
                "deployment_stage": r.get("deployment_stage"),
                "status": r.get("status"),
            }
            for r in (tp_data.get("runtime_rows") or [])
            if isinstance(r, dict)
        ]
        # Supplement persona names from trading_pulse rows if directory wasn't loaded
        for r in tp_data.get("runtime_rows") or []:
            if isinstance(r, dict) and r.get("persona_id") and r.get("persona_name"):
                personas_by_id.setdefault(str(r["persona_id"]), {"persona_id": r["persona_id"], "name": r["persona_name"]})

        health_groups = {
            g.get("group_id"): g
            for g in (runtime_health.get("groups") or [])
            if isinstance(g, dict) and g.get("group_id")
        }
        health_probes = self._read_downstream_health_probes(store)
        attention = build_cockpit_attention(
            incidents,
            all_bindings=all_bindings,
            admitted_bindings=admitted_bindings,
            personas_by_id=personas_by_id,
            health_probes=health_probes,
            runtime_health_group=health_groups.get("runtime"),
            kill_switch_state=runtime_health.get("safe_mode_state"),
            snapshot_at=snapshot_at,
        )
        attention_surface: Dict[str, Any] = {
            "status": incident_surface_status,
            "source": "bff_composed",
            "snapshot_at": snapshot_at,
        }
        _name_cause(attention_surface, "source_unavailable")
        return {
            **attention,
            "meta": {"snapshot_at": snapshot_at, "surfaces": {"attention": attention_surface}},
        }

    # -----------------------------------------------------------------------
    # 7. Cockpit Aggregate
    # -----------------------------------------------------------------------
    def get_management_cockpit(
        self,
        snapshot_at: Optional[str] = None,
        human_inbox: Optional[Dict[str, Any]] = None,
        completed_sections: Optional[Dict[str, Any]] = None,
        view: Optional[str] = None,
        read_model_key: Optional[Tuple[str, Tuple[str, ...], str]] = None,
    ) -> Dict[str, Any]:
        """``view=overview`` is served from the tenant read model; the default view composes per request."""
        if view == "overview":
            return self.get_cockpit_overview_read_model(read_model_key)
        return self._compose_management_cockpit(
            snapshot_at=snapshot_at, human_inbox=human_inbox, completed_sections=completed_sections, view=view,
        )

    def get_cockpit_overview_read_model(
        self, key: Optional[Tuple[str, Tuple[str, ...], str]] = None,
    ) -> Dict[str, Any]:
        """The stored overview for ``key``; reads never compose sections on this path."""
        key = key or cockpit_key(selected_tenant.get(), (), "overview")
        return COCKPIT_READ_MODEL.read(
            key, executor=_COCKPIT_SECTION_EXECUTOR,
            build=self._build_cockpit_overview_sections,
            compose=lambda sections, built_at: self.compose_management_cockpit_sections(
                dict(sections), snapshot_at=built_at, view="overview",
            ),
        )

    def _build_cockpit_overview_sections(self, snap: str) -> Dict[str, Dict[str, Any]]:
        """One rebuild: the existing section builders under the build deadline (not a response deadline).

        Runs on the cockpit section executor in a copy of the reading caller's
        context. A failed or late section is reported as a failure value and the
        read model keeps that section's previous value.
        """
        from ..pm12.service import _control_room_capital_snapshot

        deadline_token = management_read_deadline.set(time.monotonic() + BUILD_DEADLINE_SECONDS)
        referenced_token = referenced_personas_only.set(True)
        naming_token = _NAME_DEGRADED_CONTRIBUTORS.set(True)
        try:
            store = self._resolve_store()
            results: Dict[str, Dict[str, Any]] = {}
            pending: Dict[Any, str] = {}
            coordinator_context = copy_context()
            deadline_reason = "build_deadline_exceeded"

            def failure(name: str, reason: str) -> Dict[str, Any]:
                return unavailable_section(name, reason, snapshot_at=snap, source="error")

            def run(name: str, fn: Any) -> Dict[str, Any]:
                if (remaining_management_read_budget() or 0.0) <= 0.0:
                    return failure(name, deadline_reason)
                try:
                    value = fn()
                    if not isinstance(value, dict):
                        raise TypeError("Cockpit section must return an object")
                    return value
                except Exception as exc:
                    log.warning("bff.cockpit section %s unavailable: %s", name, type(exc).__name__)
                    return failure(name, deadline_reason if isinstance(exc, TimeoutError) else (
                        "capital_read_error" if name == "capital_snapshot" else "section_error"))

            def submit(name: str, fn: Any) -> None:
                ctx = coordinator_context.copy()
                pending[_COCKPIT_SECTION_EXECUTOR.submit(ctx.run, run, name, fn)] = name

            def usable(name: str) -> bool:
                return name in results and section_failure(name, results[name]) is None

            with request_read_scope():
                submit("runtime_health", lambda: self.get_operator_health_status(snapshot_at=snap))
                submit("trading_pulse", lambda: self.get_trading_pulse(
                    snapshot_at=snap, include_outcomes=True))
                submit("capital_snapshot", lambda: _control_room_capital_snapshot(store, snapshot_at=snap))
                today_submitted = attention_submitted = False
                try:
                    while pending:
                        done, _ = _futures_wait(
                            pending, timeout=remaining_management_read_budget(), return_when=FIRST_COMPLETED,
                        )
                        if not done:
                            break
                        for future in done:
                            name = pending.pop(future)
                            results[name] = future.result()
                        # Dependents start only after their upstream sections finished.
                        if not today_submitted and "trading_pulse" in results:
                            today_submitted = True
                            if usable("trading_pulse"):
                                submit("today", lambda: self._build_cockpit_today_section(
                                    trading_pulse=results["trading_pulse"], snapshot_at=snap))
                            else:
                                results["today"] = failure("today", "dependency_unavailable")
                        if not attention_submitted and {"runtime_health", "trading_pulse"} <= results.keys():
                            attention_submitted = True
                            if usable("trading_pulse") and usable("runtime_health"):
                                submit("attention", lambda: self._build_cockpit_attention_section(
                                    runtime_health=results["runtime_health"],
                                    trading_pulse=results["trading_pulse"], snapshot_at=snap))
                            else:
                                results["attention"] = failure("attention", "dependency_unavailable")
                finally:
                    for future, name in pending.items():
                        future.cancel()
                        results.setdefault(name, failure(name, deadline_reason))
            for name in SECTION_SURFACES:
                results.setdefault(name, failure(name, deadline_reason))
            return results
        finally:
            _NAME_DEGRADED_CONTRIBUTORS.reset(naming_token)
            referenced_personas_only.reset(referenced_token)
            management_read_deadline.reset(deadline_token)

    @read_model_snapshot
    def _compose_management_cockpit(
        self,
        snapshot_at: Optional[str] = None,
        human_inbox: Optional[Dict[str, Any]] = None,
        completed_sections: Optional[Dict[str, Any]] = None,
        view: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = snapshot_at or self._utc_now()
        sections = completed_sections if completed_sections is not None else {}

        def _section(name: str, surface_key: str, fn: Any) -> Dict[str, Any]:
            # Publish only completed sections into this request's progress dict.
            # A later slow contributor must not erase real health/home data.
            remaining = remaining_management_read_budget()
            if remaining is not None and remaining <= 0.0 and name not in ("runtime_health", "operator_home"):
                return {"meta": {"surfaces": {surface_key: {
                    "status": "unavailable", "source": "incomplete_read",
                    "reason": "read_timeout", "snapshot_at": snap,
                }}}}
            try:
                value = fn()
                if not isinstance(value, dict):
                    raise TypeError("Cockpit section must return an object")
            except Exception as exc:
                log.warning("bff.cockpit section %s unavailable: %s", name, type(exc).__name__)
                value = {"meta": {"surfaces": {surface_key: {
                    "status": "unavailable", "source": "error", "reason": "section_error",
                }}}}
            after_remaining = remaining_management_read_budget()
            if after_remaining is None or after_remaining > 0.0 or name in ("runtime_health", "operator_home"):
                sections[name] = value
            return value

        with request_read_scope():
            cockpit_warm_futures: List[Any] = []
            store = self._resolve_store()
            if (
                human_inbox is None
                and store is not None
                and _is_unpatched_port_method(store, "list_personas")
                and _is_unpatched_port_method(store, "list_persona_league")
            ):
                raw_store = getattr(store, "_target", store)
                for warm_name in ("list_personas", "list_bindings", "list_capital_pools"):
                    if _is_unpatched_port_method(raw_store, warm_name):
                        _warm = submit_owner_read(_HEALTH_OWNER_READ_EXECUTOR, getattr(raw_store, warm_name), warm_key=warm_name)
                        if _warm is not None:
                            cockpit_warm_futures.append(_warm)
            pending: Dict[Any, str] = {}
            results: Dict[str, Dict[str, Any]] = {}
            coordinator_context = copy_context()

            def submit(name: str, surface: str, fn: Any) -> None:
                ctx = coordinator_context.copy()
                pending[_COCKPIT_SECTION_EXECUTOR.submit(ctx.run, _section, name, surface, fn)] = name

            def read_inbox() -> Dict[str, Any]:
                fn = self.get_human_inbox
                try:
                    params = inspect.signature(fn).parameters
                except (TypeError, ValueError):
                    params = {}
                if "compact" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
                    return fn(compact=True)
                return fn()

            try:
                # Start all independent sections concurrently; dependent
                # sections reuse their upstream payloads as soon as ready.
                submit("runtime_health", "health_status", lambda: self.get_operator_health_status(snapshot_at=snap))
                submit("trading_pulse", "management_trading_pulse", lambda: self.get_trading_pulse(snapshot_at=snap, include_outcomes=True))
                if human_inbox is None:
                    submit("human_inbox", "human_inbox", read_inbox)
                else:
                    sections["human_inbox"] = human_inbox
                submit("alerts", "alerts", lambda: self.get_operator_alerts(snapshot_at=snap))
                submit("anomalies", "management_anomalies", lambda: self.get_management_anomalies(snapshot_at=snap))
                attention_submitted = False
                while pending:
                    done, _ = _futures_wait(
                        pending, timeout=remaining_management_read_budget(),
                        return_when=FIRST_COMPLETED,
                    )
                    if not done:
                        raise TimeoutError("cockpit section read budget exhausted")
                    for future in done:
                        name = pending.pop(future)
                        results[name] = future.result()
                        if name == "runtime_health":
                            health = results[name]
                            submit(
                                "operator_home", "operator_home",
                                lambda: self.get_operator_home(snapshot_at=snap, health_payload=health)
                                if "groups" in health else self.get_operator_home(snapshot_at=snap),
                            )
                        elif name == "trading_pulse":
                            submit("today", "today", lambda: self._build_cockpit_today_section(
                                trading_pulse=results["trading_pulse"], snapshot_at=snap,
                            ))
                    if not attention_submitted and {"runtime_health", "trading_pulse"} <= results.keys():
                        attention_submitted = True
                        submit("attention", "attention", lambda: self._build_cockpit_attention_section(
                            runtime_health=results["runtime_health"],
                            trading_pulse=results["trading_pulse"], snapshot_at=snap,
                        ))
                if len(sections) < 8:
                    # A queued section may have noticed expiry before the
                    # coordinator's wait did. Preserve the same partial timeout
                    # response rather than labelling it a completed cockpit.
                    raise TimeoutError("cockpit sections did not complete within the read budget")
                return self.compose_management_cockpit_sections(dict(sections), snapshot_at=snap, view=view)
            finally:
                for future in pending:
                    future.cancel()
                for wf in cockpit_warm_futures:
                    if not wf.done():
                        wf.cancel()

    def compose_management_cockpit_sections(
        self, sections: Dict[str, Any], *, snapshot_at: str,
        incomplete_reason: Optional[str] = None,
        view: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Format completed reads; missing sections remain explicitly unavailable."""
        snap = snapshot_at
        incomplete_sections: List[str] = []

        omitted = {"operator_home", "human_inbox", "alerts", "anomalies"} if view == "overview" else set()

        def section(name: str, surface_key: str) -> Dict[str, Any]:
            if name in omitted:
                return {"meta": {"surfaces": {surface_key: {"status": "not_requested", "source": "view_selection"}}}}
            if name in sections:
                val = sections[name]
                surf = ((val.get("meta") or {}).get("surfaces") or {}).get(surface_key)
                if isinstance(surf, dict) and surf.get("status") == "unavailable" and surf.get("source") in {"incomplete_read", "management_read_timeout"}:
                    incomplete_sections.append(name)
                return val
            incomplete_sections.append(name)
            return {"meta": {"surfaces": {surface_key: {
                "status": "unavailable", "source": "incomplete_read",
                "reason": incomplete_reason or "section_not_completed",
                "snapshot_at": snap,
            }}}}

        runtime_health = section("runtime_health", "health_status")
        operator_home = section("operator_home", "operator_home")
        trading_pulse = section("trading_pulse", "management_trading_pulse")
        today_section = section("today", "today")
        attention_section = section("attention", "attention")
        human_inbox = compact_cockpit_human_inbox_embed(section("human_inbox", "human_inbox"))
        alerts_payload = section("alerts", "alerts")
        anomalies_payload = section("anomalies", "management_anomalies")
        alerts = {
            "items": alerts_payload.get("alerts", []),
            "summary": alerts_payload.get("summary", {}),
            "meta": alerts_payload.get("meta", {}),
        }

        # Deduplicate cockpit operator_home cards so the same incidents are never
        # counted again as separate Alerts, Incidents, and Health problems.
        cockpit_operator_home = dict(operator_home)
        if isinstance(operator_home.get("cards"), list) and "items" in attention_section:
            att_summary = attention_section.get("summary") or {}
            active_att_count = int(att_summary.get("active_count") or 0)
            stale_att_count = int(att_summary.get("stale_count") or 0)
            deduped_cards: List[Dict[str, Any]] = []
            attention_card_added = False
            for card in operator_home["cards"]:
                if not isinstance(card, dict):
                    continue
                cid = card.get("card_id")
                if cid in {"alerts", "incidents"}:
                    if not attention_card_added:
                        attention_card_added = True
                        deduped_cards.append({
                            "card_id": "attention",
                            "label": "Attention",
                            "status": "degraded" if active_att_count > 0 else "ok",
                            "summary": (
                                f"{active_att_count} active attention item(s)"
                                + (f" ({stale_att_count} stale)" if stale_att_count else "")
                                + "."
                                if active_att_count > 0
                                else (
                                    f"No active attention items ({stale_att_count} stale)."
                                    if stale_att_count
                                    else "No items need operator attention."
                                )
                            ),
                            "details": {
                                "active_count": active_att_count,
                                "stale_count": stale_att_count,
                                "highest_active_severity": att_summary.get("highest_active_severity", "normal"),
                                "by_severity": att_summary.get("by_severity", {}),
                            },
                            "target_refs": [{"surface_id": "OC-02", "label": "Attention items", "href": "/management/incidents"}],
                        })
                    continue
                if cid == "health":
                    health_groups = [
                        g for g in (runtime_health.get("groups") or [])
                        if isinstance(g, dict) and g.get("group_id") != "incident"
                    ]
                    non_inc_degraded = sum(1 for g in health_groups if g.get("status") in {"degraded", "unavailable"})
                    health_status = "degraded" if non_inc_degraded > 0 else "ok"
                    deduped_cards.append({
                        **card,
                        "status": health_status,
                        "summary": (
                            "System healthy."
                            if health_status == "ok"
                            else f"{non_inc_degraded} system health group(s) degraded."
                        ),
                        "details": {
                            **(card.get("details") or {}),
                            "incident_deduplicated_in_attention": True,
                        },
                    })
                    continue
                deduped_cards.append(card)
            cockpit_operator_home["cards"] = deduped_cards

        # Applies with or without attention: no health groups means health was not read.
        if not runtime_health.get("groups") and isinstance(cockpit_operator_home.get("cards"), list):
            cockpit_operator_home["cards"] = [
                {**card, "status": "unavailable", "summary": "System health read unavailable."}
                if isinstance(card, dict) and card.get("card_id") == "health" else card
                for card in cockpit_operator_home["cards"]
            ]

        rt_group = next(
            (g for g in (runtime_health.get("groups") or []) if isinstance(g, dict) and g.get("group_id") == "runtime"),
            {},
        )
        rt_details = rt_group.get("details") if isinstance(rt_group.get("details"), dict) else {}
        att_sum = attention_section.get("summary") if isinstance(attention_section.get("summary"), dict) else {}
        ks_state = runtime_health.get("safe_mode_state") if isinstance(runtime_health.get("safe_mode_state"), dict) else {}
        # Only a runtime group that was read can be healthy; a missing read is not "ok".
        rt_status = rt_group.get("status")
        sys_health_status = (
            "unavailable"
            if rt_status not in ("ok", "degraded")
            else ("degraded" if rt_status == "degraded" or bool(ks_state.get("active")) else "ok")
        )
        system_health = {
            "status": sys_health_status,
            "summary": str(rt_group.get("summary") or runtime_health.get("message") or "System status unavailable."),
            "trading_runtimes_running": rt_details.get("active_runtimes"),
            "trading_runtimes_total": rt_details.get("total_runtimes"),
            "trading_runtimes_paused": rt_details.get("paused_runtimes"),
            "session_state": rt_details.get("session_state"),
            "active_attention_count": att_sum.get("active_count"),
            "stale_attention_count": att_sum.get("stale_count"),
            "kill_switch_status": ks_state.get("kill_switch_status"),
        }

        tp_surface = trading_pulse.get("meta", {}).get("surfaces", {}).get("management_trading_pulse") or trading_pulse.get("meta", {}).get("surfaces", {}).get("trading_pulse", {"status": "ok", "source": "store"})
        today_surface = today_section.get("meta", {}).get("surfaces", {}).get("today", {"status": "ok", "source": "persona_cycle_owner"})
        attention_surface = attention_section.get("meta", {}).get("surfaces", {}).get("attention", {"status": "ok", "source": "bff_composed"})

        cockpit_contributor_names = [
            "operator_home", "health_status", "alerts", "human_inbox", "trading_pulse", "management_anomalies",
        ]
        cockpit_contributors = [
            operator_home.get("meta", {}).get("surfaces", {}).get("operator_home", {"status": "ok"}),
            runtime_health.get("meta", {}).get("surfaces", {}).get("health_status", {"status": "ok"}),
            alerts_payload.get("meta", {}).get("surfaces", {}).get("alerts", {"status": "ok"}),
            human_inbox.get("meta", {}).get("surfaces", {}).get("human_inbox", {"status": "ok"}),
            tp_surface,
            anomalies_payload.get("meta", {}).get("surfaces", {}).get("management_anomalies", {"status": "ok"}),
        ]
        requested_contributors = [
            (name, surface) for name, surface in zip(cockpit_contributor_names, cockpit_contributors)
            if surface.get("status") != "not_requested"
        ]
        cockpit_surface = _aggregate_group_surface(
            "management_cockpit", [surface for _, surface in requested_contributors], snapshot_at=snap,
            contributor_names=[name for name, _ in requested_contributors] if view == "overview" else None,
        )

        tp_data = trading_pulse.get("data") if isinstance(trading_pulse.get("data"), dict) else trading_pulse

        payload = {
            "data": {
                "id": "management-cockpit",
                "snapshot_at": snap,
                "operator_home": cockpit_operator_home,
                "runtime_health": runtime_health,
                "system_health": system_health,
                "today": today_section,
                "attention": attention_section,
                "incomplete_sections": incomplete_sections,
                "alerts": alerts,
                "human_inbox": human_inbox,
                "trading_pulse": tp_data,
                "anomalies": anomalies_payload,
                "links": {
                    "self": "/bff/management/cockpit",
                    "operator_home": "/api/v1/operator/home",
                    "runtime_health": "/api/v1/operator/health-status",
                    "alerts": "/bff/alerts",
                    "human_inbox": "/bff/management/human-inbox",
                    "trading_pulse": "/bff/management/trading-pulse",
                },
            },
            "meta": {
                "snapshot_at": snap,
                "incomplete_sections": incomplete_sections,
                "surfaces": {
                    "management_cockpit": cockpit_surface,
                    "operator_home": operator_home.get("meta", {}).get("surfaces", {}).get("operator_home", {"status": "ok"}),
                    "runtime_health": runtime_health.get("meta", {}).get("surfaces", {}).get("health_status", {"status": "ok"}),
                    "today": today_surface,
                    "attention": attention_surface,
                    "alerts": alerts_payload.get("meta", {}).get("surfaces", {}).get("alerts", {"status": "ok"}),
                    "human_inbox": human_inbox.get("meta", {}).get("surfaces", {}).get("human_inbox", {"status": "ok"}),
                    "trading_pulse": tp_surface,
                    "management_trading_pulse": tp_surface,
                    "anomalies": anomalies_payload.get("meta", {}).get("surfaces", {}).get("management_anomalies", {"status": "ok"}),
                    "management_anomalies": anomalies_payload.get("meta", {}).get("surfaces", {}).get("management_anomalies", {"status": "ok"}),
                },
            },
        }

        if view == "overview":
            payload["meta"]["view"] = payload["data"]["view"] = "overview"
            payload["meta"]["not_requested_sections"] = sorted(omitted)
            for name in omitted:
                payload["data"].pop(name, None)
            # Preserve runtime_health for the existing adapter's object check.
            payload["data"]["trading_pulse"] = {
                key: value for key, value in tp_data.items() if key not in {"runtime_rows", "cards"}
            }
            payload["data"]["attention"] = {
                key: value for key, value in attention_section.items() if key not in {"active_items", "stale_items"}
            }
            overview_surfaces = payload["meta"]["surfaces"]
            for surface_name in (
                "management_cockpit", "runtime_health", "trading_pulse", "management_trading_pulse", "today", "attention",
            ):
                overview_surfaces[surface_name] = _with_degraded_contributors(surface_name, overview_surfaces[surface_name])
            capital = section("capital_snapshot", "capital_snapshot")
            surface = capital["meta"]["surfaces"]["capital_snapshot"]
            payload["meta"]["surfaces"]["capital_snapshot"] = surface
            payload["data"]["portfolio_book_summary"] = capital.get("data") or {
                **{key: None for key in ("totalNav", "totalCash", "grossExposure", "pnlToday", "total_pnl", "currency", "as_of", "last_fill_at")},
                "persona_breakdown": [], "unavailable_reasons": {"capital_snapshot": surface.get("reason", "capital_unavailable")},
            }
        return payload

    # -----------------------------------------------------------------------
    # 8. Loop Throughput
    # -----------------------------------------------------------------------
    def get_loop_throughput(
        self,
        status: Optional[str] = None,
        runtime_id: Optional[str] = None,
        loop_type: Optional[str] = None,
        window_minutes: int = 60,
        page_token: Optional[str] = None,
        page_size: int = 50,
    ) -> Dict[str, Any]:
        snap = self._utc_now()
        store = self._resolve_store()
        raw_records: List[Dict[str, Any]] = []
        loop_avail = True

        if store is not None:
            try:
                if hasattr(store, "list_loop_runs"):
                    res = store.list_loop_runs()
                    if isinstance(res, tuple):
                        loop_avail, raw_records = res
                    elif isinstance(res, list):
                        loop_avail, raw_records = True, res
                elif hasattr(store, "list_loop_executions"):
                    res = store.list_loop_executions()
                    raw_records = res if isinstance(res, list) else []
            except Exception:
                loop_avail, raw_records = False, []

        def seconds_between(start: Any, end: Any) -> Optional[float]:
            if not (start and end):
                return None
            return round(max((_parse_time(end) - _parse_time(start)).total_seconds(), 0.0), 6)

        statuses = {t.lower() for t in (_split_csv_query(status) or [])}
        runtimes = set(_split_csv_query(runtime_id) or [])
        filtered = []
        for index, record in enumerate(raw_records or [], start=1):
            if not isinstance(record, dict):
                continue
            loop_id = str(_management_first_non_empty(record.get("id"), record.get("loop_run_id"), record.get("run_id"), f"loop-run-{index}"))
            item_status = _management_normalized_status(record)
            item_runtime = str(record.get("runtime_id") or "").strip()
            if (statuses and item_status not in statuses) or (runtimes and item_runtime not in runtimes):
                continue
            if loop_type and str(record.get("loop_type", "")).lower() != loop_type.lower():
                continue
            queued_at = _management_first_non_empty(record.get("queued_at"), record.get("created_at"))
            started_at, completed_at = record.get("started_at"), record.get("completed_at")
            binding_id = str(record.get("binding_id") or "").strip()
            incident_id = str(_management_first_non_empty(record.get("incident_id"), record.get("derived_from_incident_id")) or "").strip()
            filtered.append({
                **record,
                "id": loop_id,
                "loop_run_id": loop_id,
                "status": item_status,
                "runtime_id": item_runtime or None,
                "binding_id": binding_id or None,
                "incident_id": incident_id or None,
                "queued_at": queued_at,
                "event_at": completed_at or started_at or queued_at,
                "queue_lag_seconds": seconds_between(queued_at, started_at),
                "duration_seconds": seconds_between(started_at, completed_at),
                "source_refs": {
                    "loop_run_ids": [loop_id],
                    "runtime_ids": [item_runtime] if item_runtime else [],
                    "binding_ids": [binding_id] if binding_id else [],
                    "incident_ids": [incident_id] if incident_id else [],
                },
                "links": {
                    "loop_run": _management_link("/bff/v5/loop-runs", loop_id),
                    "runtime": _management_link("/bff/runtimes", item_runtime or None),
                    "incident": _management_link("/bff/incidents", incident_id or None),
                },
            })

        filtered.sort(key=lambda x: (_parse_time(x.get("event_at")), x["loop_run_id"]), reverse=True)
        for sequence, item in enumerate(filtered, start=1):
            item["sequence"] = item["rank"] = sequence
        page_items, next_token = _page_slice(filtered, page_token, page_size)

        # Rate only counts runs inside the window ending at the latest event.
        latest = _parse_time(filtered[0]["event_at"]) if filtered else None
        in_window = [x for x in filtered if latest and (latest - _parse_time(x["event_at"])).total_seconds() <= window_minutes * 60]
        times = [_parse_time(x["event_at"]) for x in in_window]
        observed_minutes = round((max(times) - min(times)).total_seconds() / 60.0, 6) if times else None
        runs_pm = round(len(in_window) / max(observed_minutes or 0.0, 1.0), 6) if times else 0.0
        status_counts = _management_count_by(filtered, "status")
        queue_lags = [x["queue_lag_seconds"] for x in filtered if x["queue_lag_seconds"] is not None]

        def in_states(*states: str) -> int:
            return sum(count for name, count in status_counts.items() if name in states)

        summary = {
            "loop_count": len(filtered),
            "total_runs": len(filtered),
            "returned_loop_count": len(page_items),
            "runtime_count": len({x["runtime_id"] for x in filtered if x["runtime_id"]}),
            "queue_depth": in_states("queued", "admitted"),
            "active_loop_count": in_states("running", "active", "in_progress"),
            "completed_loop_count": in_states("completed"),
            "failed_loop_count": in_states("failed"),
            "runs_per_minute": runs_pm,
            "completed_runs_per_minute": round(
                sum(1 for x in in_window if x["status"] == "completed") / max(observed_minutes or 0.0, 1.0), 6
            ),
            "observed_window_minutes": observed_minutes,
            "average_queue_lag_seconds": _management_avg(queue_lags),
            "max_queue_lag_seconds": max(queue_lags) if queue_lags else None,
            "queue_lag_sample_count": len(queue_lags),
            "by_status": status_counts,
            "latest_loop_at": filtered[0]["event_at"] if filtered else None,
            "basis": "v5_loop_runs_event_window",
        }
        source = "missing"
        if store is not None:
            source = str(store.dataset_source("loop_runs")) if hasattr(store, "dataset_source") else "store"
        loop_surface = {"status": "ok" if loop_avail else "unavailable", "source": source}
        throughput_surface = _aggregate_group_surface(
            "loop_throughput",
            [loop_surface],
            snapshot_at=snap,
            unavailable_message="Loop-throughput aggregate unavailable.",
            degraded_message="Loop-throughput aggregate is available, but the v5 loop-runs surface is degraded.",
        )

        return {
            "data": {
                "id": "management-loop-throughput",
                "items": page_items,
                "summary": summary,
                "metrics": summary,
            },
            "page_info": {
                "next_page_token": next_token,
                "total": len(filtered),
                "page_size": page_size,
            },
            "meta": {
                **_snapshot_meta(snap),
                "surfaces": {"loop_throughput": throughput_surface, "loop_runs": loop_surface},
                "composition_sources": ["GET /bff/v5/loop-runs", "GET /api/v1/loop-runs", "GET /bff/incidents"],
                "policy": "read_only_loop_throughput",
                "filters": {"status": status, "runtime_id": runtime_id},
            },
        }

    # -----------------------------------------------------------------------
    # 9. Risk Radar
    # -----------------------------------------------------------------------
    @request_read_scope()
    def get_risk_radar(
        self,
        persona_id: Optional[str] = None,
        strategy_id: Optional[str] = None,
        capital_pool_id: Optional[str] = None,
        risk_state: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 50,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        snap = self._utc_now()
        store = self._resolve_store()
        clean_tenant = str(tenant_id or "").strip()

        runtime_bindings: List[Dict[str, Any]] = []
        deployment_plans: List[Dict[str, Any]] = []
        bindings: List[Dict[str, Any]] = []
        capital_pools: List[Dict[str, Any]] = []
        personas: List[Dict[str, Any]] = []
        strategies: List[Dict[str, Any]] = []
        telemetry_by_runtime_id: Dict[str, Dict[str, Any]] = {}
        direct_rows: List[Dict[str, Any]] = []

        if store is not None:
            batch_readers: Dict[str, Callable[[], Any]] = {}
            if hasattr(store, "list_risk_radar_rows"):
                batch_readers["direct_rows"] = lambda: list(store.list_risk_radar_rows() or [])
            if hasattr(store, "list_runtime_bindings"):
                batch_readers["runtime_bindings"] = lambda: list(store.list_runtime_bindings(include_market_persona_defaults=True) or [])
            elif hasattr(store, "list_runtimes"):
                batch_readers["runtime_bindings"] = lambda: list(store.list_runtimes() or [])
            if hasattr(store, "list_deployment_plans"):
                batch_readers["deployment_plans"] = lambda: list(store.list_deployment_plans() or [])
            elif hasattr(store, "list_plans"):
                batch_readers["deployment_plans"] = lambda: list(store.list_plans() or [])
            if hasattr(store, "list_bindings"):
                batch_readers["bindings"] = lambda: list(store.list_bindings(include_market_persona_defaults=True) or [])
            elif hasattr(store, "list_persona_capital_bindings"):
                batch_readers["bindings"] = lambda: list(store.list_persona_capital_bindings() or [])
            if hasattr(store, "list_capital_pools"):
                batch_readers["capital_pools"] = lambda: list(store.list_capital_pools(include_market_persona_defaults=True) or [])
            if hasattr(store, "list_personas"):
                batch_readers["personas"] = lambda: list(store.list_personas(clean_tenant or None) or [])
            elif hasattr(store, "list_persona_records"):
                batch_readers["personas"] = lambda: list(store.list_persona_records(clean_tenant or None) or [])
            if hasattr(store, "list_telemetry_summaries"):
                batch_readers["telemetry_summaries"] = lambda: list(store.list_telemetry_summaries() or [])

            reads = _pulse_read_batch(batch_readers) if batch_readers else {}

            def _batch_list(key: str) -> List[Dict[str, Any]]:
                ok, val = reads.get(key, (False, None))
                return val if ok and isinstance(val, list) else []

            direct_rows = _batch_list("direct_rows")
            runtime_bindings = _batch_list("runtime_bindings")
            deployment_plans = _batch_list("deployment_plans")
            bindings = _batch_list("bindings")
            capital_pools = _batch_list("capital_pools")
            personas = _batch_list("personas")
            telemetry_ok, telemetry_val = reads.get("telemetry_summaries", (False, None))
            telemetry_list_loaded = bool(hasattr(store, "list_telemetry_summaries") and telemetry_ok)
            if telemetry_ok and isinstance(telemetry_val, list):
                for s in telemetry_val:
                    if isinstance(s, dict):
                        rid = _management_record_id(s, "runtime_id", "runtimeId", "execution_runtime_id", "id")
                        if rid:
                            telemetry_by_runtime_id[rid] = s

            if not (telemetry_list_loaded and _is_unpatched_port_method(store, "get_telemetry_summary")):
                for rb in runtime_bindings:
                    rid = _management_record_id(rb, "runtime_id", "id", "binding_id")
                    if rid and rid not in telemetry_by_runtime_id:
                        try:
                            if hasattr(store, "get_telemetry_summary"):
                                t = store.get_telemetry_summary(rid)
                                if isinstance(t, dict):
                                    telemetry_by_runtime_id[rid] = t
                        except Exception:
                            pass

        plans_by_id = {
            _management_record_id(p, "plan_id", "id"): p
            for p in deployment_plans
            if isinstance(p, dict) and _management_record_id(p, "plan_id", "id")
        }
        bindings_by_id = {
            _management_record_id(b, "binding_id", "id", "persona_capital_binding_id"): b
            for b in bindings
            if isinstance(b, dict) and _management_record_id(b, "binding_id", "id", "persona_capital_binding_id")
        }
        pools_by_id = {
            _management_record_id(cp, "pool_id", "id"): cp
            for cp in capital_pools
            if isinstance(cp, dict) and _management_record_id(cp, "pool_id", "id")
        }
        personas_by_id = {
            _management_record_id(per, "persona_id", "id"): per
            for per in personas
            if isinstance(per, dict) and _management_record_id(per, "persona_id", "id")
        }

        def _strategy_display_label(strategy: Optional[Dict[str, Any]], fallback: str) -> str:
            if not isinstance(strategy, dict):
                return fallback
            spec = strategy.get("strategy_spec") if isinstance(strategy.get("strategy_spec"), dict) else {}
            meta = strategy.get("metadata") if isinstance(strategy.get("metadata"), dict) else {}
            meta_spec = meta.get("strategy_spec") if isinstance(meta.get("strategy_spec"), dict) else {}
            for candidate in (
                strategy.get("name"),
                strategy.get("title"),
                spec.get("name"),
                spec.get("title"),
                meta_spec.get("name"),
                meta_spec.get("title"),
                meta.get("name"),
                meta.get("title"),
            ):
                if isinstance(candidate, str) and candidate.strip():
                    return candidate.strip()
            return fallback

        def _resolve_bounded_strategies(needed_ids: set[str]) -> Tuple[Dict[str, Dict[str, Any]], bool]:
            by_id: Dict[str, Dict[str, Any]] = {}
            surface_ok = False
            if store is None or not needed_ids:
                return by_id, surface_ok
            bounded_page_size = min(max(int(page_size or 50), len(needed_ids), 50), 200)
            page_reader = (
                getattr(store, "list_strategy_summaries_page", None)
                or getattr(store, "list_strategy_specs_page", None)
            )
            if callable(page_reader):
                page_kwargs: Dict[str, Any] = {
                    "exclude_state": "draft",
                    "page_size": bounded_page_size,
                }
                if persona_id:
                    page_kwargs["persona_id"] = persona_id
                if strategy_id:
                    page_kwargs["query"] = strategy_id
                try:
                    try:
                        page_payload = page_reader(**page_kwargs)
                    except TypeError:
                        try:
                            page_payload = page_reader(page_size=bounded_page_size)
                        except TypeError:
                            page_payload = page_reader()
                    page_rows: Optional[List[Any]] = None
                    if isinstance(page_payload, dict) and isinstance(page_payload.get("items"), list):
                        page_rows = page_payload["items"]
                    elif isinstance(page_payload, list):
                        page_rows = page_payload
                    if page_rows is not None:
                        surface_ok = True
                        for st in page_rows:
                            if not isinstance(st, dict):
                                continue
                            st_tenant = str(st.get("tenant_id") or st.get("owner_tenant") or "").strip()
                            if clean_tenant and st_tenant and st_tenant not in {clean_tenant, "*", "__builtin__"}:
                                continue
                            sid = _management_record_id(st, "strategy_id", "id")
                            if sid:
                                by_id[sid] = st
                except Exception:
                    pass

            detail_reader = (
                getattr(store, "get_strategy_spec_detail", None)
                or getattr(store, "get_strategy_spec", None)
            )
            if callable(detail_reader):
                for sid in sorted(needed_ids):
                    if sid in by_id:
                        continue
                    try:
                        try:
                            detail = detail_reader(sid, version_selector="current")
                        except TypeError:
                            detail = detail_reader(sid)
                        if isinstance(detail, dict):
                            detail_sid = _management_record_id(detail, "strategy_id", "id") or sid
                            detail_tenant = str(detail.get("tenant_id") or detail.get("owner_tenant") or "").strip()
                            if detail_sid != sid:
                                continue
                            if clean_tenant and detail_tenant and detail_tenant not in {clean_tenant, "*", "__builtin__"}:
                                continue
                            by_id[sid] = detail
                            surface_ok = True
                    except Exception:
                        pass
            return by_id, surface_ok

        strategies_by_id: Dict[str, Dict[str, Any]] = {}
        strategy_surface_ok = False
        rows: List[Dict[str, Any]] = []

        if direct_rows:
            filtered_direct_rows: List[Dict[str, Any]] = []
            needed_strategy_ids: set[str] = set()
            for r in direct_rows:
                if not isinstance(r, dict):
                    continue
                pkey = str(r.get("persona_id") or "unassigned").strip() or "unassigned"
                skey = str(r.get("strategy_id") or "unassigned").strip() or "unassigned"
                cpkey = str(r.get("capital_pool_id") or "unassigned").strip() or "unassigned"
                if persona_id and pkey != persona_id:
                    continue
                if strategy_id and skey != strategy_id:
                    continue
                if capital_pool_id and cpkey != capital_pool_id:
                    continue
                filtered_direct_rows.append(r)
                if skey != "unassigned":
                    needed_strategy_ids.add(skey)

            strategies_by_id, strategy_surface_ok = _resolve_bounded_strategies(needed_strategy_ids)
            strategies = list(strategies_by_id.values())

            for r in filtered_direct_rows:
                pkey = str(r.get("persona_id") or "unassigned").strip() or "unassigned"
                skey = str(r.get("strategy_id") or "unassigned").strip() or "unassigned"
                cpkey = str(r.get("capital_pool_id") or "unassigned").strip() or "unassigned"
                r_state = str(r.get("risk_state") or "normal").strip().lower() or "normal"
                var_val = _as_float(r.get("value_at_risk") or r.get("var_95"))
                exp_val = _as_float(r.get("total_exposure") or r.get("exposure"))
                dd_val = _as_float(r.get("worst_drawdown") or r.get("drawdown"))
                budget_val = _as_float(r.get("risk_budget"))
                score = r.get("risk_score") or ({"critical": 100.0, "watch": 65.0, "elevated": 65.0, "unknown": 40.0, "normal": 20.0, "ok": 20.0}.get(r_state, 20.0))

                rows.append({
                    "id": r.get("id") or f"risk-radar-{pkey}-{skey}-{cpkey}",
                    "persona_id": pkey,
                    "persona_label": (personas_by_id.get(pkey) or {}).get("name") or pkey,
                    "strategy_id": skey,
                    "strategy_label": _strategy_display_label(strategies_by_id.get(skey), skey),
                    "capital_pool_id": cpkey,
                    "capital_pool_name": (pools_by_id.get(cpkey) or {}).get("name") or cpkey,
                    "risk_state": r_state,
                    "risk_score": score,
                    "deployment_stages": r.get("deployment_stages") or ["paper"],
                    "runtime_statuses": r.get("runtime_statuses") or ["running"],
                    "indicators": r.get("indicators") or [],
                    "metrics": {
                        "value_at_risk": var_val,
                        "value_at_risk_source": "store" if var_val is not None else "unavailable",
                        "risk_budget": budget_val,
                        "exposure_utilization": None,
                        "value_at_risk_utilization": None,
                    },
                    "drawdown": dd_val,
                    "worst_drawdown": dd_val,
                    "exposure": exp_val,
                    "total_exposure": exp_val,
                    "value_at_risk": var_val,
                    "risk_budget": budget_val,
                    "exposure_utilization": None,
                    "value_at_risk_utilization": None,
                    "source_refs": r.get("source_refs") or {},
                    "links": {
                        "persona": f"/bff/personas/{pkey}" if pkey != "unassigned" else None,
                        "strategy": f"/bff/strategies/{skey}" if skey != "unassigned" else None,
                        "capital_pool": f"/bff/capital-pools/{cpkey}" if cpkey != "unassigned" else None,
                    },
                })
        else:
            facts: List[Dict[str, Any]] = []
            for rb in runtime_bindings:
                if not isinstance(rb, dict):
                    continue
                rid = _management_record_id(rb, "runtime_id", "id", "binding_id")
                rbid = _management_record_id(rb, "runtime_binding_id", "binding_id", "id")
                pid = _management_record_id(rb, "plan_id", "deployment_plan_id")
                plan = plans_by_id.get(pid, {})
                plan_binding_ids = [
                    str(v).strip()
                    for v in (plan.get("binding_ids") or [])
                    if str(v).strip()
                ]
                persona_binding_id = (
                    _management_record_id(rb, "persona_capital_binding_id")
                    or (plan_binding_ids[0] if plan_binding_ids else "")
                )
                persona_binding = bindings_by_id.get(persona_binding_id, {})
                telem = telemetry_by_runtime_id.get(rid, {})
                metrics = telem.get("metrics") if isinstance(telem.get("metrics"), dict) else {}
                summary_dict = telem.get("summary") if isinstance(telem.get("summary"), dict) else {}
                positions = telem.get("positions") if isinstance(telem.get("positions"), list) else []

                exposure_val = _as_float(
                    metrics.get("total_exposure")
                    or telem.get("exposure")
                    or summary_dict.get("total_exposure")
                    or (sum(_as_float(p.get("market_value") or p.get("exposure")) or 0.0 for p in positions if isinstance(p, dict)) if positions else None)
                )
                drawdown_val = _as_float(
                    metrics.get("max_drawdown")
                    or metrics.get("worst_drawdown")
                    or telem.get("drawdown")
                    or summary_dict.get("worst_drawdown")
                )
                var_val = _as_float(
                    metrics.get("value_at_risk")
                    or metrics.get("var_95")
                    or telem.get("value_at_risk")
                    or summary_dict.get("value_at_risk")
                )

                p_id = (
                    _management_record_id(rb, "persona_id")
                    or _management_record_id(persona_binding, "persona_id")
                    or _management_record_id(plan, "persona_id")
                    or "unassigned"
                )
                s_id = (
                    _management_record_id(rb, "strategy_id")
                    or _management_record_id(plan, "strategy_id")
                    or "unassigned"
                )
                c_id = (
                    _management_record_id(rb, "capital_pool_id")
                    or _management_record_id(persona_binding, "capital_pool_id")
                    or _management_record_id(plan, "capital_pool_id")
                    or "unassigned"
                )

                facts.append({
                    "runtime_id": rid,
                    "runtime_binding_id": rbid,
                    "deployment_plan_id": pid,
                    "persona_id": p_id,
                    "strategy_id": s_id,
                    "capital_pool_id": c_id,
                    "status": rb.get("status") or "running",
                    "deployment_stage": rb.get("deployment_stage") or rb.get("deployment_mode") or "paper",
                    "exposure": exposure_val,
                    "drawdown": drawdown_val,
                    "value_at_risk": var_val,
                })

            if persona_id:
                facts = [f for f in facts if f.get("persona_id") == persona_id]
            if strategy_id:
                facts = [f for f in facts if f.get("strategy_id") == strategy_id]
            if capital_pool_id:
                facts = [f for f in facts if f.get("capital_pool_id") == capital_pool_id]

            needed_strategy_ids = {
                str(f.get("strategy_id") or "unassigned").strip() or "unassigned"
                for f in facts
            } - {"unassigned"}
            strategies_by_id, strategy_surface_ok = _resolve_bounded_strategies(needed_strategy_ids)
            strategies = list(strategies_by_id.values())

            grouped: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
            for fact in facts:
                pkey = str(fact.get("persona_id") or "unassigned").strip() or "unassigned"
                skey = str(fact.get("strategy_id") or "unassigned").strip() or "unassigned"
                cpkey = str(fact.get("capital_pool_id") or "unassigned").strip() or "unassigned"
                grouped.setdefault((pkey, skey, cpkey), []).append(fact)

            for (pkey, skey, cpkey), group_facts in grouped.items():
                exposure_list = [f["exposure"] for f in group_facts if f.get("exposure") is not None]
                drawdown_list = [f["drawdown"] for f in group_facts if f.get("drawdown") is not None]
                var_list = [f["value_at_risk"] for f in group_facts if f.get("value_at_risk") is not None]

                exposure = round(sum(exposure_list), 6) if exposure_list else None
                drawdown = max(drawdown_list) if drawdown_list else None
                value_at_risk = round(sum(var_list), 6) if var_list else None
                var_source = "telemetry_value_at_risk" if var_list else "unavailable"
                if value_at_risk is None and exposure is not None and drawdown is not None:
                    value_at_risk = round(abs(exposure * drawdown), 6)
                    var_source = "exposure_x_drawdown"

                pool = pools_by_id.get(cpkey, {}) if cpkey != "unassigned" else {}
                risk_budget = _as_float(
                    pool.get("risk_budget")
                    or pool.get("risk_budget_amount")
                    or pool.get("budget")
                    or pool.get("capital_allocation")
                    or (pool.get("params") or {}).get("risk_budget")
                )
                exposure_utilization = (
                    round(exposure / risk_budget, 6)
                    if exposure is not None and risk_budget not in (None, 0.0)
                    else None
                )
                value_at_risk_utilization = (
                    round(value_at_risk / risk_budget, 6)
                    if value_at_risk is not None and risk_budget not in (None, 0.0)
                    else None
                )

                drawdown_status = "unknown"
                if drawdown is not None:
                    drawdown_status = "critical" if drawdown >= 0.10 else ("watch" if drawdown >= 0.06 else "ok")

                exposure_status = "unknown"
                if exposure_utilization is not None:
                    exposure_status = "critical" if exposure_utilization >= 1.00 else ("watch" if exposure_utilization >= 0.80 else "ok")

                var_status = "unknown"
                if value_at_risk_utilization is not None:
                    var_status = "critical" if value_at_risk_utilization >= 0.10 else ("watch" if value_at_risk_utilization >= 0.05 else "ok")

                status_list = [drawdown_status, exposure_status, var_status]
                if any(s == "critical" for s in status_list):
                    overall_risk_state = "critical"
                elif any(s == "watch" for s in status_list):
                    overall_risk_state = "watch"
                elif all(s == "unknown" for s in status_list):
                    overall_risk_state = "unknown"
                else:
                    overall_risk_state = "ok"

                risk_score = {
                    "critical": 100.0,
                    "watch": 65.0,
                    "unknown": 40.0,
                    "ok": 20.0,
                }[overall_risk_state]

                runtime_ids = sorted({f["runtime_id"] for f in group_facts if f.get("runtime_id")})
                runtime_binding_ids = sorted({f["runtime_binding_id"] for f in group_facts if f.get("runtime_binding_id")})
                plan_ids = sorted({f["deployment_plan_id"] for f in group_facts if f.get("deployment_plan_id")})
                pool_ids = sorted({f["capital_pool_id"] for f in group_facts if f.get("capital_pool_id")})
                persona_ids = sorted({f["persona_id"] for f in group_facts if f.get("persona_id")})
                strategy_ids = sorted({f["strategy_id"] for f in group_facts if f.get("strategy_id")})
                stages = sorted({f["deployment_stage"] for f in group_facts if f.get("deployment_stage")})
                statuses = sorted({f["status"] for f in group_facts if f.get("status")})

                persona_label = (personas_by_id.get(pkey) or {}).get("name") or pkey
                strategy_label = _strategy_display_label(strategies_by_id.get(skey), skey)
                pool_label = (pools_by_id.get(cpkey) or {}).get("name") or cpkey

                indicators = [
                    {
                        "id": "drawdown",
                        "metric": "drawdown",
                        "label": "Worst drawdown",
                        "value": drawdown,
                        "status": drawdown_status,
                        "watch_threshold": 0.06,
                        "critical_threshold": 0.10,
                        "basis": "max_runtime_drawdown",
                    },
                    {
                        "id": "exposure",
                        "metric": "exposure",
                        "label": "Exposure utilization",
                        "value": exposure,
                        "risk_budget": risk_budget,
                        "utilization": exposure_utilization,
                        "status": exposure_status,
                        "watch_threshold": 0.80,
                        "critical_threshold": 1.00,
                        "basis": "position_or_runtime_exposure_over_pool_risk_budget",
                    },
                    {
                        "id": "value-at-risk",
                        "metric": "value_at_risk",
                        "label": "Value at risk",
                        "value": value_at_risk,
                        "risk_budget": risk_budget,
                        "utilization": value_at_risk_utilization,
                        "status": var_status,
                        "source": var_source,
                        "watch_threshold": 0.05,
                        "critical_threshold": 0.10,
                        "basis": "telemetry_var_or_exposure_x_drawdown",
                    },
                ]

                row = {
                    "id": f"risk-radar-{pkey}-{skey}-{cpkey}",
                    "persona_id": pkey,
                    "persona_label": persona_label,
                    "strategy_id": skey,
                    "strategy_label": strategy_label,
                    "capital_pool_id": cpkey,
                    "capital_pool_name": pool_label,
                    "risk_state": overall_risk_state,
                    "risk_score": risk_score,
                    "deployment_stages": stages,
                    "runtime_statuses": statuses,
                    "indicators": indicators,
                    "metrics": {
                        "value_at_risk": value_at_risk,
                        "value_at_risk_source": var_source,
                        "risk_budget": risk_budget,
                        "exposure_utilization": exposure_utilization,
                        "value_at_risk_utilization": value_at_risk_utilization,
                    },
                    "drawdown": drawdown,
                    "worst_drawdown": drawdown,
                    "exposure": exposure,
                    "total_exposure": exposure,
                    "value_at_risk": value_at_risk,
                    "risk_budget": risk_budget,
                    "exposure_utilization": exposure_utilization,
                    "value_at_risk_utilization": value_at_risk_utilization,
                    "source_refs": {
                        "runtime_ids": runtime_ids,
                        "runtime_binding_ids": runtime_binding_ids,
                        "deployment_plan_ids": plan_ids,
                        "capital_pool_ids": pool_ids,
                        "persona_ids": persona_ids,
                        "strategy_ids": strategy_ids,
                    },
                    "links": {
                        "persona": f"/bff/personas/{pkey}" if pkey != "unassigned" else None,
                        "strategy": f"/bff/strategies/{skey}" if skey != "unassigned" else None,
                        "capital_pool": f"/bff/capital-pools/{cpkey}" if cpkey != "unassigned" else None,
                    },
                }
                rows.append(row)

        sev_order = {"critical": 0, "watch": 1, "elevated": 1, "unknown": 2, "normal": 3, "ok": 3}
        rows.sort(
            key=lambda r: (
                sev_order.get(r.get("risk_state", "unknown"), 4),
                -(r.get("value_at_risk") or 0.0),
                -(r.get("total_exposure") or 0.0),
                r.get("persona_id", ""),
                r.get("strategy_id", ""),
                r.get("capital_pool_id", ""),
            )
        )
        for rank, row in enumerate(rows, start=1):
            row["rank"] = rank

        if risk_state:
            rows = [r for r in rows if str(r.get("risk_state", "")).lower() == risk_state.lower()]

        total = len(rows)
        page_items, next_token = _page_slice(rows, page_token, page_size)
        risk_counts = _management_count_by([{"risk_state": r.get("risk_state")} for r in rows], "risk_state")
        exposure_values = [r["total_exposure"] for r in rows if r.get("total_exposure") is not None]
        drawdown_values = [r["worst_drawdown"] for r in rows if r.get("worst_drawdown") is not None]
        var_values = [r["value_at_risk"] for r in rows if r.get("value_at_risk") is not None]

        summary = {
            "indicator_count": total,
            "returned_indicator_count": len(page_items),
            "persona_count": len({r["persona_id"] for r in rows if r.get("persona_id") and r["persona_id"] != "unassigned"}),
            "strategy_count": len({r["strategy_id"] for r in rows if r.get("strategy_id") and r["strategy_id"] != "unassigned"}),
            "capital_pool_count": len({r["capital_pool_id"] for r in rows if r.get("capital_pool_id") and r["capital_pool_id"] != "unassigned"}),
            "critical_count": risk_counts.get("critical", 0),
            "watch_count": risk_counts.get("watch", 0) + risk_counts.get("elevated", 0),
            "unknown_count": risk_counts.get("unknown", 0),
            "ok_count": risk_counts.get("ok", 0) + risk_counts.get("normal", 0),
            "by_risk_state": risk_counts,
            "total_exposure": round(sum(exposure_values), 6) if exposure_values else None,
            "worst_drawdown": max(drawdown_values) if drawdown_values else None,
            "value_at_risk_total": round(sum(var_values), 6) if var_values else None,
            "basis": "runtime_telemetry_by_persona_strategy_pool",
        }

        source_surfaces = {
            "runtime_bindings": {"status": "ok" if (runtime_bindings or direct_rows) else "unavailable", "source": "store" if store else "missing"},
            "deployment_plans": {"status": "ok" if (deployment_plans or direct_rows) else "unavailable", "source": "store" if store else "missing"},
            "persona_bindings": {"status": "ok" if (bindings or direct_rows) else "unavailable", "source": "store" if store else "missing"},
            "capital_pools": {"status": "ok" if (capital_pools or direct_rows) else "unavailable", "source": "store" if store else "missing"},
            "strategies": {"status": "ok" if (strategies or strategy_surface_ok or direct_rows) else "unavailable", "source": "store" if store else "missing"},
            "telemetry_summaries": {
                "status": "ok" if (telemetry_by_runtime_id or direct_rows) else ("unavailable" if runtime_bindings else "ok"),
                "source": "store" if store else "missing",
            },
        }
        risk_surface = _aggregate_group_surface(
            "risk_radar",
            list(source_surfaces.values()),
            snapshot_at=snap,
            unavailable_message="Risk-radar aggregate unavailable.",
            degraded_message="Risk radar is available, but one or more supporting surfaces are degraded.",
        )

        return {
            "data": {
                "id": "management-risk-radar",
                "items": page_items,
                "rows": page_items,
                "summary": summary,
            },
            "page_info": {
                "next_page_token": next_token,
                "total": total,
                "page_size": page_size,
            },
            "meta": {
                **_snapshot_meta(snap),
                "surfaces": {
                    "risk_radar": risk_surface,
                    **source_surfaces,
                },
                "composition_sources": [
                    "GET /api/v1/runtime-bindings",
                    "GET /api/v1/deployment-plans",
                    "GET /api/v1/persona-capital-bindings",
                    "GET /bff/capital-pools",
                    "GET /bff/strategies",
                    "GET /api/v1/telemetry/{runtime_id}/summary",
                ],
                "policy": "read_only_risk_radar",
            },
        }

    # -----------------------------------------------------------------------
    # 10. Incident Timeline
    # -----------------------------------------------------------------------
    def get_incident_timeline(
        self,
        status: Optional[str] = None,
        severity: Optional[str] = None,
        capital_pool_id: Optional[str] = None,
        affected_pool_id: Optional[str] = None,
        runtime_id: Optional[str] = None,
        sort_order: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = 50,
    ) -> Dict[str, Any]:
        snap = self._utc_now()
        store = self._resolve_store()
        raw_incidents: List[Dict[str, Any]] = []

        if store is not None:
            try:
                if hasattr(store, "list_incidents"):
                    raw_incidents = list(store.list_incidents() or [])
                elif hasattr(store, "list_incident_records"):
                    raw_incidents = list(store.list_incident_records() or [])
                elif hasattr(store, "list_incident_cases"):
                    raw_incidents = list(store.list_incident_cases() or [])
                elif hasattr(store, "list_incident_alerts"):
                    raw_incidents = list(store.list_incident_alerts() or [])
            except Exception:
                raw_incidents = []

        status_filter = {item.lower() for item in (_split_csv_query(status) or [])}
        severity_filter = {item.lower() for item in (_split_csv_query(severity) or [])}
        pool_filter = set(_split_csv_query(capital_pool_id or affected_pool_id) or [])
        runtime_filter = set(_split_csv_query(runtime_id) or [])

        items: List[Dict[str, Any]] = []
        for inc in raw_incidents:
            if not isinstance(inc, dict):
                continue
            item = _management_incident_timeline_item(inc)
            if not item.get("incident_id"):
                continue

            if status_filter and str(item.get("status") or "").lower() not in status_filter:
                continue
            if severity_filter and (
                str(item.get("severity") or "").lower() not in severity_filter
                and str(item.get("severity_bucket") or "").lower() not in severity_filter
            ):
                continue
            if pool_filter and str(item.get("capital_pool_id") or "") not in pool_filter:
                continue
            if runtime_filter and str(item.get("runtime_id") or "") not in runtime_filter:
                continue

            items.append(item)

        reverse = str(sort_order or "asc").strip().lower() == "desc"
        items.sort(
            key=lambda x: (
                _parse_time(x.get("occurred_at") or x.get("created_at") or x.get("opened_at")),
                str(x.get("incident_id") or x.get("id") or ""),
            ),
            reverse=reverse,
        )
        for seq, item in enumerate(items, start=1):
            item["sequence"] = seq
            item["timeline_sequence"] = seq

        total = len(items)
        page_items, next_token = _page_slice(items, page_token, page_size)

        severity_buckets = {"high": 0, "medium": 0, "low": 0}
        for item in items:
            b = item.get("severity_bucket") or "low"
            severity_buckets[b if b in severity_buckets else "low"] += 1

        status_counts = _management_count_by(items, "status")
        first_incident_at = items[0].get("occurred_at") if items else None
        latest_incident_at = items[-1].get("occurred_at") if items else None
        if reverse and items:
            first_incident_at, latest_incident_at = latest_incident_at, first_incident_at

        summary = {
            "incident_count": total,
            "total_incidents": total,
            "returned_incident_count": len(page_items),
            "active_incident_count": sum(1 for x in items if x.get("status") in {"open", "active", "in_progress"}),
            "resolved_incident_count": sum(1 for x in items if x.get("status") in {"resolved", "closed"}),
            "high_severity_count": severity_buckets["high"],
            "medium_severity_count": severity_buckets["medium"],
            "low_severity_count": severity_buckets["low"],
            "severity_buckets": severity_buckets,
            "severity_counts": severity_buckets,
            "status_counts": status_counts,
            "by_status": status_counts,
            "first_incident_at": first_incident_at,
            "latest_incident_at": latest_incident_at,
            "sort_order": "desc" if reverse else "asc",
            "basis": "incident_case_opened_at_chronology",
        }

        incident_source = "missing"
        if store is not None:
            incident_source = str(store.dataset_source("incidents")) if hasattr(store, "dataset_source") else "store"
        incident_surface = {"status": "ok" if raw_incidents else "unavailable", "source": incident_source}
        timeline_surface = _aggregate_group_surface(
            "incident_timeline",
            [incident_surface],
            snapshot_at=snap,
            unavailable_message="Incident timeline aggregate unavailable.",
            degraded_message="Incident timeline is available, but the incident read surface is degraded.",
        )

        return {
            "data": {
                "id": "management-incident-timeline",
                "items": page_items,
                "summary": summary,
                "severity_buckets": severity_buckets,
            },
            "page_info": {
                "next_page_token": next_token,
                "total": total,
                "page_size": page_size,
            },
            "meta": {
                **_snapshot_meta(snap),
                "surfaces": {
                    "incident_timeline": timeline_surface,
                    "incidents": incident_surface,
                },
                "composition_sources": [
                    "GET /bff/incidents",
                    "GET /api/v1/incidents",
                ],
                "policy": "read_only_incident_timeline",
            },
        }

    # -----------------------------------------------------------------------
    # 12. Evidence Explorer
    # -----------------------------------------------------------------------
    def get_evidence_item(self, ref_id: str, identity: Optional[Any] = None) -> Optional[Dict[str, Any]]:
        """Flat management detail of ONE evidence item, or None when absent.

        Same read, redaction and mapping as the list (one public-item mapping),
        answered as one object with ``meta.surfaces.evidence_ref_detail``. An
        unreadable owner is ``status: unavailable`` with a reason, never a list
        envelope and never ``None`` (which the route turns into 404).
        """
        payload = self.get_evidence(ref_id=ref_id, page_size=1, identity=identity)
        snap = (payload.get("meta") or {}).get("snapshot_at") or self._utc_now()
        items = (payload.get("data") or {}).get("items") or []
        wanted = str(ref_id or "").strip()
        surfaces = (payload.get("meta") or {}).get("surfaces") or {}
        read_surface = surfaces.get("evidence_refs") if isinstance(surfaces.get("evidence_refs"), dict) else {}
        for item in items:
            if str(item.get("ref_id") or item.get("id") or "") == wanted:
                return {
                    "data": dict(item),
                    "meta": {
                        **_snapshot_meta(snap),
                        "surfaces": {
                            "evidence_ref_detail": {
                                "status": "ok",
                                "source": read_surface.get("source"),
                                "snapshot_at": snap,
                            }
                        },
                        "redacted_evidence_count": (payload.get("meta") or {}).get("redacted_evidence_count", 0),
                    },
                }
        if read_surface.get("status") == "unavailable" or (
            isinstance(surfaces.get("management_evidence"), dict)
            and surfaces["management_evidence"].get("status") == "unavailable"
        ):
            return self.evidence_detail_unavailable_payload(wanted, snapshot_at=snap, reason="read_error")
        return None

    def evidence_detail_unavailable_payload(
        self, ref_id: str, *, snapshot_at: Optional[str] = None, reason: str = "read_timeout"
    ) -> Dict[str, Any]:
        """Detail-shaped (flat, all fields null) answer for an unreadable owner."""
        now = snapshot_at or self._utc_now()
        meta = _snapshot_meta(now)
        meta["surfaces"] = {
            "evidence_ref_detail": {
                "status": "unavailable",
                "reason": reason,
                "message": "Evidence item read surface is unavailable.",
                "snapshot_at": now,
                "staleness": {"served_from": "unverifiable", "last_known_at": now},
            }
        }
        return {
            "data": {
                "id": ref_id,
                "ref_id": ref_id,
                "title": None,
                "source_class": None,
                "source_document": None,
                "credibility": None,
                "resolved_link": None,
                "linked_decisions": [],
                "redacted": None,
            },
            "meta": meta,
        }

    def get_cited_evidence(
        self,
        *,
        identity: Optional[Any] = None,
        tenant_id: str,
        is_operator: bool = False,
        caller_user_id: str = "",
        page_token: Optional[str] = None,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        """``scope=cited``: references that decisions, meetings, approvals and research cite.

        Composed per request from existing owner reads (see
        ``management_read_models/cited_evidence.py``); nothing is stored.
        """
        from . import cited_evidence
        from ..core.display_names import current_resolver

        store = self._resolve_store()
        ctx = cited_evidence.CitedReadContext(
            identity=identity,
            tenant_id=tenant_id,
            is_operator=is_operator,
            caller_user_id=caller_user_id,
            read_store=store,
            snapshot_at=self._utc_now(),
        )
        try:
            capabilities = _capabilities_for_identity(identity)
        except Exception:
            capabilities = None

        def _redact(refs: List[Dict[str, Any]]) -> Tuple[List[Any], int]:
            if redact_evidence_refs is None:
                return fail_closed_redacted_refs(refs, default_kind="artifact")
            try:
                return redact_evidence_refs(identity, refs, capabilities=capabilities, default_kind="artifact")
            except Exception:
                return fail_closed_redacted_refs(refs, default_kind="artifact")

        item_reader = getattr(store, "read_evidence_ref_item", None) if store is not None else None
        # Registry owner read behind GET /bff/artifacts/{id}: names a cited
        # artifact by the strategy id the Registry records for it.
        artifact_reader = (
            getattr(store, "read_registry_strategy_artifact_detail", None) if store is not None else None
        )
        # Registry entry read of any artifact type (a strategy_spec entry has
        # no /bff/artifacts page): names a cited registry_entry by its strategy.
        entry_reader = getattr(store, "read_registry_entry_strategy", None) if store is not None else None
        try:
            names = current_resolver(store)
        except Exception:
            names = None
        return cited_evidence.compose_cited_evidence(
            ctx,
            item_reader=item_reader if callable(item_reader) else None,
            artifact_reader=artifact_reader if callable(artifact_reader) else None,
            registry_entry_reader=entry_reader if callable(entry_reader) else None,
            names=names,
            redact=_redact,
            page_token=page_token,
            page_size=page_size,
        )

    def get_evidence(
        self,
        ref_id: Optional[str] = None,
        linked_entity_type: Optional[str] = None,
        linked_entity_ref: Optional[str] = None,
        link_type: Optional[str] = None,
        credibility_tier: Optional[str] = None,
        verified: Optional[bool] = None,
        page_token: Optional[str] = None,
        page_size: int = 20,
        identity: Optional[Any] = None,
    ) -> Dict[str, Any]:
        validated_linked_entity_type = None
        if linked_entity_type is not None:
            validated_linked_entity_type = _kw03_validate_linked_entity_type(linked_entity_type)
        if linked_entity_ref is not None and validated_linked_entity_type is None:
            raise ManagementValidationError(
                "Invalid linked_entity_ref filter",
                "linked_entity_ref requires linked_entity_type to be set",
                field="linked_entity_ref",
                status_code=400,
            )
        validated_link_type = _kw03_validate_link_type(link_type) if link_type is not None else None
        validated_credibility_tier = (
            _kw03_validate_credibility_tier(credibility_tier)
            if credibility_tier is not None
            else None
        )

        snap = self._utc_now()
        current_run_evidence_refs = _management_current_run_live_evidence_refs()
        clean_ref_id = str(ref_id or "").strip()
        filters_active = bool(
            clean_ref_id
            or validated_linked_entity_type
            or linked_entity_ref is not None
            or validated_link_type
            or validated_credibility_tier
            or verified is not None
        )
        stored_evidence_refs: List[Dict[str, Any]] = []
        owner_total: Optional[int] = None
        owner_next_token: Optional[str] = None
        owner_summary: Optional[Dict[str, Any]] = None
        owner_summary_unavailable = False
        owner_page_served = False
        # Availability is decided by THIS read, never by shared store state.
        read_available: Optional[bool] = None
        read_source: Optional[str] = None

        store = self._resolve_store()
        read_evidence_fn = getattr(store, "read_evidence_refs", None) if store is not None else None
        if store is not None:
            if callable(read_evidence_fn):
                paged = not filters_active and not current_run_evidence_refs
                read_item_fn = getattr(store, "read_evidence_ref_item", None)
                # A lone ref_id reads ONE item through the owner item route
                # instead of streaming every owner page.
                single_item = bool(
                    clean_ref_id
                    and callable(read_item_fn)
                    and not (
                        validated_linked_entity_type
                        or linked_entity_ref is not None
                        or validated_link_type
                        or validated_credibility_tier
                        or verified is not None
                    )
                    and not any(
                        str(r.get("ref_id") or r.get("id") or "") == clean_ref_id
                        for r in current_run_evidence_refs
                    )
                )
                try:
                    if single_item:
                        result = read_item_fn(clean_ref_id)
                    elif paged:
                        result = read_evidence_fn(page_token=page_token, page_size=page_size)
                    else:
                        result = read_evidence_fn()
                    stored_evidence_refs = list(result.items or [])
                    owner_total = result.total
                    owner_next_token = result.next_page_token
                    owner_summary = getattr(result, "summary", None)
                    owner_summary_unavailable = bool(getattr(result, "summary_unavailable", False))
                    owner_page_served = paged
                    read_available = bool(result.available)
                    read_source = result.source
                except Exception:
                    stored_evidence_refs = []
                    read_available = False
                    read_source = "unavailable"
            elif hasattr(store, "list_evidence_refs"):
                try:
                    stored_evidence_refs = store.list_evidence_refs() or []
                except Exception:
                    stored_evidence_refs = []
            elif hasattr(store, "list_evidence_records"):
                try:
                    stored_evidence_refs = store.list_evidence_records() or []
                except Exception:
                    stored_evidence_refs = []
            elif hasattr(store, "list_records"):
                try:
                    res = store.list_records("evidence")
                    stored_evidence_refs = res[1] if isinstance(res, tuple) else (res or [])
                except Exception:
                    stored_evidence_refs = []
        else:
            stored_evidence_refs = []

        evidence_refs = [*current_run_evidence_refs, *stored_evidence_refs]

        if read_available is not None:
            evidence_dataset_source = read_source or "unavailable"
            evidence_dataset_available = bool(read_available) or bool(current_run_evidence_refs)
        else:
            dataset_source_fn = getattr(store, "dataset_source", None)
            if callable(dataset_source_fn):
                try:
                    evidence_dataset_source = dataset_source_fn("evidence_refs")
                except Exception:
                    evidence_dataset_source = "missing"
            else:
                evidence_dataset_source = "service_backend" if stored_evidence_refs else "missing"
            evidence_dataset_available = (
                evidence_dataset_source not in ("missing", "unavailable")
            ) or bool(current_run_evidence_refs)
        if evidence_dataset_source not in ("missing", "unavailable") and (read_available is None or read_available):
            evidence_surface_source = evidence_dataset_source
        elif current_run_evidence_refs:
            evidence_surface_source = "bff_current_run_artifact"
        else:
            evidence_surface_source = evidence_dataset_source

        clean_ref_id = str(ref_id or "").strip()
        if clean_ref_id:
            evidence_refs = [
                item for item in evidence_refs if str(item.get("ref_id") or item.get("id") or "") == clean_ref_id
            ]
        if validated_linked_entity_type:
            evidence_refs = [
                item
                for item in evidence_refs
                if str(
                    ((item.get("linked_object_summary") or {}).get("entity_type"))
                    or item.get("linked_entity_type")
                    or ""
                ).lower() == validated_linked_entity_type
            ]
        if linked_entity_ref is not None:
            evidence_refs = [
                item
                for item in evidence_refs
                if str(
                    ((item.get("linked_object_summary") or {}).get("entity_ref"))
                    or item.get("linked_entity_ref")
                    or ""
                ) == str(linked_entity_ref)
            ]
        if validated_link_type:
            evidence_refs = [
                item
                for item in evidence_refs
                if str(item.get("link_type") or "").lower() == validated_link_type
            ]
        if validated_credibility_tier:
            evidence_refs = [
                item
                for item in evidence_refs
                if str(
                    ((item.get("credibility") or {}).get("tier"))
                    or item.get("credibility_tier")
                    or ""
                ).lower() == validated_credibility_tier
            ]
        if verified is not None:
            evidence_refs = [
                item
                for item in evidence_refs
                # Unknown (null) counts as not verified: only a recorded
                # verification matches verified=true.
                if bool(
                    (item.get("credibility") or {}).get("verified")
                    if (item.get("credibility") or {}).get("verified") is not None
                    else item.get("verified")
                ) is verified
            ]

        evidence_surface = {
            "status": "ok" if evidence_dataset_available else "unavailable",
            "source": evidence_surface_source,
            "snapshot_at": snap,
        }
        if not evidence_dataset_available:
            evidence_surface["message"] = "Evidence reference read surface is unavailable."
            evidence_surface["staleness"] = {"served_from": "unverifiable", "last_known_at": snap}

        management_surface = _aggregate_group_surface(
            "management_evidence",
            [evidence_surface],
            snapshot_at=snap,
            unavailable_message="Management evidence aggregate unavailable.",
            degraded_message="Management evidence aggregate is available, but the evidence read surface is degraded.",
        )

        unavailable = evidence_surface.get("status") == "unavailable" and not evidence_refs
        total: Optional[int] = len(evidence_refs)
        if unavailable:
            # A failed read is "unknown", never an empty list with total 0.
            page_items: List[Dict[str, Any]] = []
            next_page_token = None
            total = None
        elif owner_page_served:
            page_items, next_page_token = evidence_refs, owner_next_token
            total = owner_total if owner_total is not None else len(evidence_refs)
        else:
            page_items, next_page_token = _page_slice(evidence_refs, page_token, page_size)

        try:
            capabilities = _capabilities_for_identity(identity)
        except Exception:
            capabilities = None
        if redact_evidence_refs is not None:
            try:
                processed_items, redacted_count = redact_evidence_refs(
                    identity,
                    list(page_items),
                    capabilities=capabilities,
                    default_kind="artifact",
                )
            except Exception:
                # A raised redaction policy cannot verify any ref is safe to
                # disclose, so it withholds all of them rather than falling
                # back to the unredacted page.
                processed_items, redacted_count = fail_closed_redacted_refs(
                    list(page_items), default_kind="artifact"
                )
        else:
            processed_items, redacted_count = fail_closed_redacted_refs(
                list(page_items), default_kind="artifact"
            )

        population_processed_items: Optional[List[Dict[str, Any]]] = None
        if not unavailable and not owner_page_served:
            if len(evidence_refs) == len(page_items):
                population_processed_items = processed_items
            elif redact_evidence_refs is not None:
                try:
                    population_processed_items, _ = redact_evidence_refs(
                        identity,
                        list(evidence_refs),
                        capabilities=capabilities,
                        default_kind="artifact",
                    )
                except Exception:
                    population_processed_items, _ = fail_closed_redacted_refs(
                        list(evidence_refs), default_kind="artifact"
                    )
            else:
                population_processed_items, _ = fail_closed_redacted_refs(
                    list(evidence_refs), default_kind="artifact"
                )

        public_items = [
            _management_evidence_public_item(item)
            for item in processed_items
            if isinstance(item, dict)
        ]
        summary = _management_evidence_summary(
            filtered_total=total,
            page_items=processed_items,
            redacted_count=redacted_count,
            unavailable=unavailable,
            population_summary=owner_summary if owner_page_served else None,
            population_summary_unavailable=owner_summary_unavailable if owner_page_served else False,
            population_items=population_processed_items,
        )
        facets = {
            "source_types": summary["by_source_type"] if summary["by_source_type"] is not None else {},
            "link_types": summary["by_link_type"] if summary["by_link_type"] is not None else {},
            "credibility_tiers": summary["by_credibility_tier"] if summary["by_credibility_tier"] is not None else {},
        }
        meta = _snapshot_meta(snap)
        meta["surfaces"] = {
            "management_evidence": management_surface,
            "evidence_refs": evidence_surface,
            "knowledge_evidence": evidence_surface,
        }
        meta["redacted_evidence_count"] = redacted_count

        return {
            "data": {
                "id": "management-evidence",
                "items": public_items,
                "summary": summary,
                "facets": facets,
            },
            "page_info": {
                "next_page_token": next_page_token,
                "total": total,
                "page_size": page_size,
            },
            "meta": meta,
        }

    # -----------------------------------------------------------------------
    # 13. Operations Read Model
    # -----------------------------------------------------------------------
    def get_operations_read_model(
        self,
        persona_id: str,
        period: str = "latest",
        tenant_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if self._ops_read_model_entry_fn is not None:
            try:
                entry = self._ops_read_model_entry_fn(
                    persona_id,
                    period=period,
                    tenant_id=tenant_id,
                )
                if entry is None:
                    return None
                snap = self._utc_now()
                return {
                    "data": entry.model_dump(mode="json") if hasattr(entry, "model_dump") else entry,
                    "meta": {
                        "snapshot_at": snap,
                        "surface": "operations_read_model",
                        "surfaces": {
                            "operations_read_model": {"status": "ok", "source": "store"},
                        },
                    },
                }
            except Exception as exc:
                log.warning("ops_read_model_entry_fn failed: %r", exc)

        snap = self._utc_now()
        period_key = str(period or "").strip() or "latest"
        store = self._resolve_store()

        if store is None:
            return None

        persona: Optional[Dict[str, Any]] = None
        if hasattr(store, "get_persona"):
            try:
                persona = store.get_persona(persona_id)
            except Exception:
                persona = None
        elif hasattr(store, "list_personas"):
            try:
                for p in (store.list_personas() or []):
                    if isinstance(p, dict) and (p.get("persona_id") == persona_id or p.get("id") == persona_id):
                        persona = p
                        break
            except Exception:
                persona = None

        # Hard failure: if persona does not exist in store, return None (never fabricate synthetic persona)
        if persona is None:
            return None

        # Tenant isolation check: if persona belongs to a specific tenant, ensure tenant_id matches
        if persona.get("tenant_id") and persona.get("tenant_id") != tenant_id:
            return None

        league_entry: Dict[str, Any] = {}
        if hasattr(store, "get_persona_league_entry"):
            try:
                league_entry = store.get_persona_league_entry(persona_id) or {}
            except Exception:
                league_entry = {}

        persona_metadata = (
            persona.get("metadata") if isinstance(persona.get("metadata"), dict) else {}
        )
        fallback_performance = (
            league_entry.get("performance_summary")
            if isinstance(league_entry.get("performance_summary"), dict)
            else persona_metadata.get("performance")
            if isinstance(persona_metadata.get("performance"), dict)
            else persona.get("performance_summary")
            if isinstance(persona.get("performance_summary"), dict)
            else {
                k: persona.get(k)
                for k in ("pnl", "pnl_pct", "drawdown_pct", "sharpe", "sharpe_ratio", "rank", "score")
                if persona.get(k) is not None
            }
        )
        fleet_row = {
            "state": (
                league_entry.get("state")
                or persona.get("lifecycle_state")
                or persona.get("status")
                or persona.get("stage")
            ),
            "performance_summary": fallback_performance,
            "runtime_id": league_entry.get("runtime_id"),
            "paper_ledger_id": league_entry.get("paper_ledger_id"),
            "capital_pool_id": league_entry.get("capital_pool_id"),
            "league_rank": league_entry.get("rank") or league_entry.get("league_rank"),
            "league_score": league_entry.get("score") or league_entry.get("league_score"),
            "perf_delta": league_entry.get("perf_delta"),
        }

        # Query runtime bindings, deployment plans, bindings, capital pools
        runtime_bindings: List[Dict[str, Any]] = []
        if hasattr(store, "list_runtime_bindings"):
            try:
                runtime_bindings = list(store.list_runtime_bindings(include_market_persona_defaults=True) or [])
            except TypeError:
                try:
                    runtime_bindings = list(store.list_runtime_bindings() or [])
                except Exception:
                    runtime_bindings = []
            except Exception:
                runtime_bindings = []

        deployment_plans: List[Dict[str, Any]] = []
        if hasattr(store, "list_deployment_plans"):
            try:
                deployment_plans = list(store.list_deployment_plans() or [])
            except Exception:
                deployment_plans = []

        bindings: List[Dict[str, Any]] = []
        if hasattr(store, "list_bindings"):
            try:
                bindings = list(store.list_bindings(include_market_persona_defaults=True) or [])
            except TypeError:
                try:
                    bindings = list(store.list_bindings() or [])
                except Exception:
                    bindings = []
            except Exception:
                bindings = []

        capital_pools: List[Dict[str, Any]] = []
        if hasattr(store, "list_capital_pools"):
            try:
                capital_pools = list(store.list_capital_pools(include_market_persona_defaults=True) or [])
            except TypeError:
                try:
                    capital_pools = list(store.list_capital_pools() or [])
                except Exception:
                    capital_pools = []
            except Exception:
                capital_pools = []

        plans_by_id = {
            str(plan.get("plan_id") or plan.get("id") or ""): plan
            for plan in deployment_plans
            if str(plan.get("plan_id") or plan.get("id") or "")
        }
        bindings_by_id = {
            str(binding.get("binding_id") or binding.get("id") or binding.get("persona_capital_binding_id") or ""): binding
            for binding in bindings
            if str(binding.get("binding_id") or binding.get("id") or binding.get("persona_capital_binding_id") or "")
        }
        pools_by_id = {
            str(pool.get("pool_id") or pool.get("id") or ""): pool
            for pool in capital_pools
            if str(pool.get("pool_id") or pool.get("id") or "")
        }

        # Build persona facts
        persona_facts: List[Dict[str, Any]] = []
        for runtime in runtime_bindings:
            if not isinstance(runtime, dict):
                continue
            r_id = str(runtime.get("runtime_id") or runtime.get("id") or runtime.get("binding_id") or "")
            plan_id = str(runtime.get("plan_id") or runtime.get("deployment_plan_id") or "")
            plan = plans_by_id.get(plan_id, {})
            plan_binding_ids = [
                str(v).strip() for v in (plan.get("binding_ids") or []) if str(v).strip()
            ]
            persona_binding_id = (
                str(runtime.get("persona_capital_binding_id") or "")
                or (plan_binding_ids[0] if plan_binding_ids else "")
            )
            persona_binding = bindings_by_id.get(persona_binding_id, {})
            p_id = str(
                runtime.get("persona_id")
                or persona_binding.get("persona_id")
                or ""
            )
            if p_id != persona_id:
                continue

            telemetry = {}
            if hasattr(store, "get_telemetry_summary") and r_id:
                try:
                    telemetry = store.get_telemetry_summary(r_id) or {}
                except Exception:
                    telemetry = {}
            summary = telemetry.get("summary") if isinstance(telemetry.get("summary"), dict) else {}
            pnl_val = ops_read_model_sanitize_metric(
                telemetry.get("pnl") if telemetry.get("pnl") is not None else summary.get("total_pnl")
            )
            market_val = ops_read_model_sanitize_metric(
                telemetry.get("market_value") if telemetry.get("market_value") is not None else summary.get("market_value")
            )
            pool_id = str(
                runtime.get("capital_pool_id")
                or plan.get("capital_pool_id")
                or persona_binding.get("capital_pool_id")
                or ""
            )

            fact = {
                "persona_id": persona_id,
                "runtime_id": r_id or None,
                "capital_pool_id": pool_id or None,
                "strategy_id": str(runtime.get("strategy_id") or "") or None,
                "broker_id": str(runtime.get("broker_id") or "") or None,
                "total_pnl": pnl_val,
                "market_value": market_val,
                "worst_drawdown": ops_read_model_sanitize_metric(
                    telemetry.get("max_drawdown") or summary.get("max_drawdown") or telemetry.get("worst_drawdown")
                ),
                "telemetry_available": bool(telemetry),
            }
            persona_facts.append(fact)

        has_formal_attribution = any(
            fact.get("telemetry_available") and ops_read_model_sanitize_metric(fact.get("total_pnl")) is not None
            for fact in persona_facts
        )
        has_partial_attribution = bool(persona_facts) and not has_formal_attribution

        sources: List[SourceStatus] = []
        diagnostics: List[SourceDiagnostic] = []

        if has_formal_attribution:
            attribution_status = SourceState.OK
        elif has_partial_attribution:
            attribution_status = SourceState.PARTIAL
        else:
            attribution_status = SourceState.UNAVAILABLE
            diagnostics.append(
                ops_read_model_diagnostic(
                    "performance_attribution",
                    "MISSING_ATTRIBUTION_MATCH",
                    f"No performance-attribution row matched persona {persona_id} in period {period_key}.",
                )
            )
        sources.append(
            SourceStatus(
                source_name="performance_attribution",
                source_status=attribution_status,
                source_row_count=len(persona_facts),
                coverage_ratio=1.0 if persona_facts else 0.0,
            )
        )

        holdings_rows = [
            fact for fact in persona_facts
            if ops_read_model_sanitize_metric(fact.get("market_value")) is not None
        ]
        holdings_status = SourceState.OK if holdings_rows else SourceState.UNAVAILABLE
        if not holdings_rows:
            diagnostics.append(
                ops_read_model_diagnostic(
                    "portfolio_holdings",
                    "MISSING_HOLDINGS_MATCH",
                    f"No holdings source returned a matching row for persona {persona_id}.",
                )
            )
        sources.append(
            SourceStatus(
                source_name="portfolio_holdings",
                source_status=holdings_status,
                source_row_count=len(holdings_rows),
            )
        )

        pool_ids_seen = dedupe_ids(fact.get("capital_pool_id") for fact in persona_facts)
        unresolved_pool_ids = [pid for pid in pool_ids_seen if pid not in pools_by_id]
        if unresolved_pool_ids:
            capital_pool_status = SourceState.DEGRADED
            diagnostics.append(
                ops_read_model_diagnostic(
                    "capital_pools",
                    "CAPITAL_POOL_ID_UNRESOLVED",
                    f"Capital pool id(s) {unresolved_pool_ids} referenced by attribution facts do not resolve to a capital-pool record.",
                )
            )
        elif pool_ids_seen:
            capital_pool_status = SourceState.OK
        else:
            capital_pool_status = SourceState.UNAVAILABLE
        sources.append(
            SourceStatus(
                source_name="capital_pools",
                source_status=capital_pool_status,
                source_row_count=len(pool_ids_seen),
            )
        )

        if fleet_row:
            sources.append(
                SourceStatus(
                    source_name="persona_fleet_summary",
                    source_status=SourceState.OK,
                    source_row_count=1,
                )
            )
        else:
            sources.append(
                SourceStatus(
                    source_name="persona_fleet_summary",
                    source_status=SourceState.UNAVAILABLE,
                )
            )
            diagnostics.append(
                ops_read_model_diagnostic(
                    "persona_fleet_summary",
                    "PERSONA_NOT_IN_FLEET",
                    f"Persona {persona_id} has no persona-fleet row to source a fallback summary from.",
                )
            )

        stage = (
            str(fleet_row.get("state") or "").strip()
            or str(persona.get("lifecycle_state") or persona.get("status") or persona.get("stage") or "").strip()
            or None
        )
        is_operational = stage in (
            "deployed", "paper", "active", "canary", "live", "paper_running",
            "paper_halted", "live_running", "live_halted", "staging", "evaluation",
        )
        fallback_has_signal = bool(fleet_row) and is_operational
        is_fallback = not has_formal_attribution and not has_partial_attribution and fallback_has_signal
        if is_fallback:
            diagnostics.append(
                ops_read_model_diagnostic(
                    "persona_fleet_summary",
                    "FORMAL_ATTRIBUTION_MISSING_USING_FLEET_FALLBACK",
                    "The persona-fleet row is the only persona-scoped summary because no formal attribution or holdings row matched this persona; preserve unavailable values and treat the row as fallback, not formal evidence.",
                )
            )

        has_degraded_source = any(s.source_status == SourceState.DEGRADED for s in sources)
        has_unavailable_source = any(s.source_status == SourceState.UNAVAILABLE for s in sources)

        confidence = classify_confidence(
            has_formal_match=has_formal_attribution,
            has_partial_evidence=has_partial_attribution,
            is_fallback=is_fallback,
            has_degraded_source=has_degraded_source,
            has_unavailable_source=has_unavailable_source,
        )

        if has_formal_attribution or has_partial_attribution:
            pnl = ops_read_model_sanitize_metric(sum(f.get("total_pnl") or 0.0 for f in persona_facts))
            drawdown = ops_read_model_sanitize_metric(max((f.get("worst_drawdown") or 0.0 for f in persona_facts), default=None))
            sharpe = None
        else:
            pnl = ops_read_model_sanitize_metric(fallback_performance.get("pnl"))
            drawdown = ops_read_model_sanitize_metric(fallback_performance.get("max_drawdown") or fallback_performance.get("drawdown_pct"))
            sharpe = ops_read_model_sanitize_metric(fallback_performance.get("sharpe") or fallback_performance.get("sharpe_ratio"))

        rank_value = league_entry.get("rank") or league_entry.get("league_rank") or fleet_row.get("league_rank")
        score_value = ops_read_model_sanitize_metric(
            league_entry.get("score") or league_entry.get("league_score") or fleet_row.get("league_score")
        )

        persona_label = str(persona.get("name") or persona.get("label") or "").strip() or None

        identity = build_operations_identity(
            persona_id=persona_id,
            persona_label=persona_label,
            stage=stage,
            runtime_ids=[fact.get("runtime_id") for fact in persona_facts if fact.get("runtime_id")] + ([fleet_row.get("runtime_id")] if fleet_row.get("runtime_id") else []),
            paper_ledger_ids=[fleet_row.get("paper_ledger_id")] if fleet_row.get("paper_ledger_id") else [],
            capital_pool_ids=pool_ids_seen + ([fleet_row.get("capital_pool_id")] if fleet_row.get("capital_pool_id") else []),
            strategy_ids=[fact.get("strategy_id") for fact in persona_facts if fact.get("strategy_id")],
            broker_ids=[fact.get("broker_id") for fact in persona_facts if fact.get("broker_id")],
            period=period_key,
            as_of=snap,
        )

        performance = OperationsPerformance(
            pnl=pnl,
            drawdown_pct=drawdown,
            sharpe=sharpe,
            rank=int(rank_value) if isinstance(rank_value, (int, float)) and not isinstance(rank_value, bool) else None,
            score=score_value,
            performance_delta=ops_read_model_sanitize_metric(fleet_row.get("perf_delta")),
        )

        entry = OperationsReadModelEntry(
            identity=identity,
            data_confidence=confidence,
            performance=performance,
            sources=sources,
            diagnostics=diagnostics,
        )

        return {
            "data": entry.model_dump(mode="json"),
            "meta": {
                "snapshot_at": snap,
                "surface": "operations_read_model",
                "surfaces": {
                    "operations_read_model": {"status": "ok", "source": "store"},
                },
            },
        }

    # -----------------------------------------------------------------------
    # 14. Degraded Control Guidance
    # -----------------------------------------------------------------------
    def get_degraded_control_guidance(self) -> Dict[str, Any]:
        store = self._resolve_store()
        state = "fresh" if store is not None else "degraded"
        guidance = {
            "current_state": state,
            "command_backend_configured": bool(os.getenv("PANTHEON_INTERNAL_API_URL", "").strip()),
            "primary_path": {
                "url": "/api/v1/operator/commands",
                "status": "available" if state == "fresh" else "degraded",
                "note": (
                    "Primary BFF command path. Submit operator commands for async execution."
                    if state == "fresh"
                    else "BFF read surface is degraded. Commands may execute but status queries could return stale data."
                ),
            },
            "secondary_path": {
                "admin_cli": {
                    "description": "Local/SSH CLI with RBAC and MFA for destructive actions",
                    "commands": {
                        "pause_runtime": "pantheon-admin runtime pause --binding-id <ID> --reason <REASON>",
                        "resume_runtime": "pantheon-admin runtime resume --binding-id <ID>",
                        "rollback": "pantheon-admin rollback --target-type <TYPE> --target-id <ID> --to-version <VER>",
                        "kill_switch": "pantheon-admin kill-switch activate --scope <SCOPE> --reason <REASON>",
                    },
                    "auth": "SSH key + RBAC role; MFA required for destructive actions",
                },
                "protected_internal_api": {
                    "description": "Direct HTTP access to control-plane internal API",
                    "base_url": os.getenv("PANTHEON_INTERNAL_API_URL", "").strip() or None,
                    "endpoints": {
                        "pause_runtime": "POST /api/internal/v1/runtimes/{binding_id}/pause",
                        "execute_rollback": "POST /api/internal/v1/rollbacks/execute",
                        "activate_kill_switch": "POST /api/internal/v1/kill-switch",
                        "approve_deployment": "POST /api/internal/v1/deployments/{plan_id}/approve",
                        "check_command_status": "GET /api/internal/v1/commands/{command_id}",
                    },
                    "auth": "Bearer token + RBAC; X-MFA-Token header for destructive actions",
                },
            },
            "critical_actions_bypass_mfa": True,
            "reconciliation": {
                "description": "When BFF recovers, reconcile command history from internal API",
                "endpoint": "GET /api/internal/v1/commands",
                "note": "Both BFF and internal API persist command records; compare by command_id to detect gaps.",
            },
            "spec_reference": "support/sidecars/APP-002/APP-002-SECONDARY-CONTROL-PATH.md",
        }

        return {
            "status_code": 200 if state == "fresh" else 206,
            "payload": {
                "data": guidance,
                "meta": {"staleness": {"served_from": state, "last_known_at": self._utc_now()}},
            },
        }
