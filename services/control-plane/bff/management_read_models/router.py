"""BFF: Management Read Models & Management System Router.

Consolidates the 17 Management domain HTTP GET routes into create_management_router:
- Shell summary (/bff/management/shell-summary)
- Operator home (/api/v1/operator/home)
- Management cockpit aggregate (/bff/management/cockpit)
- Trading pulse card aggregate (/bff/management/trading-pulse)
- Trading pulse rankings (/bff/management/trading-pulse/rankings)
- Operator health status (/api/v1/operator/health-status)
- Loop throughput metrics (/bff/management/loop-throughput)
- Risk radar indicators (/bff/management/risk-radar)
- Incident timeline (/bff/management/incident-timeline)
- Human review inbox (/bff/management/human-inbox)
- Human review inbox detail (/bff/management/human-inbox/{item_id})
- HIQ backlog (/bff/management/hiq-backlog)
- Evidence explorer (/bff/management/evidence)
- Operations read model (/bff/management/operations-read-model/{persona_id})
- Degraded control guidance (/api/v1/operator/degraded-control-guidance)

And preserves create_management_read_models_router for the 5 composed Management read models:
- Formula jobs read model (/bff/management/formula-jobs)
- Consolidated activity read model (/bff/management/activity)
- Paper execution telemetry read model (/bff/management/paper-telemetry)
- Postmortem incident analysis read model (/bff/management/postmortems)
- Postmortem detail read model (/bff/management/postmortems/{postmortem_id})
"""

from __future__ import annotations

from services.control_plane.bff.core.owner_reads import json_read_response

import asyncio
import inspect
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple, Union
from fastapi import APIRouter, Body, Cookie, Header, HTTPException, Query, Response
from starlette.responses import JSONResponse, StreamingResponse

from .models import (
    ActivityEnvelope,
    FormulaJobsEnvelope,
    PaperTelemetryEnvelope,
    PostmortemDetailEnvelope,
    PostmortemsEnvelope,
)
import concurrent.futures
import contextlib
import contextvars
from services.control_plane.bff.core.owner_reads import management_read_deadline, remaining_management_read_budget
from .service import ManagementService, _MANAGEMENT_STORE_OVERRIDE, _human_inbox_contributors_for_source_type

from services.control_plane.bff.management_read_models.cockpit_read_model import cockpit_key
from services.control_plane.bff.models import ErrorCode
from services.control_plane.bff.operations_read_model import OperationsReadModelEnvelope

# The cockpit composes six owner-backed sections; the 0.6s generic management
# budget is too tight for that even after request-scoped dedupe.
_COCKPIT_DEFAULT_READ_TIMEOUT_SECONDS = 3.0


def _get_management_cockpit_read_timeout() -> Optional[float]:
    raw = os.getenv("PANTHEON_BFF_COCKPIT_READ_TIMEOUT_SECONDS")
    if raw is None or not raw.strip():
        return _COCKPIT_DEFAULT_READ_TIMEOUT_SECONDS
    try:
        return max(0.05, float(raw))
    except (TypeError, ValueError):
        return _COCKPIT_DEFAULT_READ_TIMEOUT_SECONDS


# The route budget must outlast the contributor bound
# (governance.service.human_inbox_surface_timeout_seconds, at most 1.0 s) so the
# generic 0.6 s default can never discard contributors that already finished.
_HUMAN_INBOX_ROUTE_MARGIN_SECONDS = 1.5
_EVIDENCE_ROUTE_MARGIN_SECONDS = 0.5


def _get_human_inbox_read_timeout() -> float:
    from ..governance.service import human_inbox_surface_timeout_seconds

    return float(human_inbox_surface_timeout_seconds()) + _HUMAN_INBOX_ROUTE_MARGIN_SECONDS


# scope=cited composes seven owner sources plus at most 30 meeting detail reads
# (4 in flight); hosted 2026-11-25: 20 details = 495 KB, 6.2 s sequential.
_CITED_EVIDENCE_DEFAULT_READ_TIMEOUT_SECONDS = 8.0
_CITED_EVIDENCE_SCOPES = frozenset({"ingested", "cited"})


def _get_cited_evidence_read_timeout() -> float:
    raw = os.getenv("PANTHEON_BFF_CITED_EVIDENCE_READ_TIMEOUT_SECONDS", "").strip()
    if raw:
        try:
            return max(0.05, float(raw))
        except ValueError:
            pass
    return _CITED_EVIDENCE_DEFAULT_READ_TIMEOUT_SECONDS


def _cited_caller(identity: Any) -> Tuple[bool, str]:
    roles = {str(r).strip().lower() for r in (getattr(identity, "roles", None) or []) if r}
    claims = getattr(identity, "claims", None)
    claims = claims if isinstance(claims, dict) else {}
    caller = str(
        claims.get("agora_user_id") or claims.get("trader_id") or claims.get("user_id")
        or claims.get("sub") or getattr(identity, "operator_id", "") or ""
    ).strip()
    return bool(roles & {"operator", "approver", "admin"}), caller


def _get_management_evidence_read_timeout() -> float:
    raw = os.getenv("PANTHEON_BFF_EVIDENCE_READ_TIMEOUT_SECONDS", "").strip()
    if raw:
        try:
            return max(0.05, float(raw))
        except ValueError:
            pass
    if not os.getenv("PANTHEON_BFF_EVIDENCE_OWNER_READ_TIMEOUT_SECONDS", "").strip():
        raw_mgmt = os.getenv("PANTHEON_BFF_MANAGEMENT_READ_TIMEOUT_SECONDS", "").strip()
        if raw_mgmt:
            try:
                return max(0.05, float(raw_mgmt))
            except ValueError:
                pass
    from ..ports.research_knowledge_source import evidence_owner_read_timeout_seconds

    return float(evidence_owner_read_timeout_seconds()) + _EVIDENCE_ROUTE_MARGIN_SECONDS


@contextlib.contextmanager
def _bounded_sync_read():
    """Bound a synchronous health/home read with a request deadline.

    Group reads and warmers submitted to the shared owner-read executor inherit
    this deadline and are skipped once it passes, so a reloaded or abandoned
    request stops occupying the pool.
    """
    from ..personas.routes.common import _management_read_timeout_seconds

    deadline = time.monotonic() + _management_read_timeout_seconds()
    outer = management_read_deadline.get()
    if outer is not None:
        deadline = min(outer, deadline)
    token = management_read_deadline.set(deadline)
    try:
        yield
    finally:
        management_read_deadline.reset(token)


def _get_evidence_degraded_payload(
    self=None,
    *,
    page_size: int = 20,
    snapshot_at: Optional[str] = None,
    reason: str = "read_timeout",
) -> Dict[str, Any]:
    from .service import _management_evidence_degraded_payload

    return _management_evidence_degraded_payload(
        page_size=page_size,
        snapshot_at=snapshot_at,
        reason=reason,
    )


_COCKPIT_DEGRADED_REASONS = {
    "read_timeout": ("timeout_fallback", "Cockpit aggregation timed out under concurrent read fanout; degraded response returned."),
    "read_capacity_saturated": ("capacity_fallback", "Cockpit read capacity is saturated; degraded response returned."),
    "read_error": ("error_fallback", "Cockpit aggregation failed; degraded response returned."),
}


def _get_management_cockpit_degraded_payload(
    self=None,
    snapshot_at: Optional[str] = None,
    reason: str = "read_timeout",
    completed_sections: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    snap = snapshot_at or _utc_now_rfc3339()
    source, message = _COCKPIT_DEGRADED_REASONS.get(reason, _COCKPIT_DEGRADED_REASONS["read_error"])
    cockpit_surface = {
        "status": "degraded",
        "reason": reason if reason in _COCKPIT_DEGRADED_REASONS else "read_error",
        "source": source,
        "message": message,
        "snapshot_at": snap,
    }
    if completed_sections:
        payload = self.compose_management_cockpit_sections(
            completed_sections, snapshot_at=snap, incomplete_reason=cockpit_surface["reason"],
        )
        cockpit_surface.update(source="partial_composition", message="Cockpit read did not complete; completed owner sections are returned.")
        payload["meta"].update(partial=True)
        payload["meta"]["surfaces"]["management_cockpit"] = cockpit_surface
        return payload
    return {
        "data": {
            "id": "management-cockpit",
            "snapshot_at": snap,
            "operator_home": {},
            "runtime_health": {},
            "alerts": {"items": [], "summary": {}, "meta": {}},
            "human_inbox": {"items": [], "summary": {}, "meta": {}},
            "trading_pulse": {},
            "anomalies": {},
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
            "surfaces": {
                "management_cockpit": cockpit_surface,
            },
        },
    }


_HUMAN_INBOX_DEGRADED_REASONS = {
    "read_timeout": ("timeout_fallback", "Human inbox aggregation timed out under concurrent read fanout; degraded response returned."),
    "read_capacity_saturated": ("capacity_fallback", "Human inbox read capacity is saturated; degraded response returned."),
    "read_error": ("error_fallback", "Human inbox aggregation failed; degraded response returned."),
}


def _get_human_inbox_degraded_payload(
    self=None,
    *,
    page_size: int = 20,
    snapshot_at: Optional[str] = None,
    reason: str = "read_timeout",
    completed_contributors: Optional[Dict[str, Any]] = None,
    source_type: Optional[str] = None,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    page_token: Optional[str] = None,
) -> Dict[str, Any]:
    snap = snapshot_at or _utc_now_rfc3339()
    reason = reason if reason in _HUMAN_INBOX_DEGRADED_REASONS else "read_error"
    source, message = _HUMAN_INBOX_DEGRADED_REASONS[reason]
    inbox_surface = {
        "status": "degraded",
        "reason": reason,
        "source": source,
        "message": message,
        "snapshot_at": snap,
    }
    if completed_contributors:
        # Keep every contributor that finished; the rest report the real reason.
        completed = dict(completed_contributors)
        target_keys = (
            _human_inbox_contributors_for_source_type(source_type)
            or ("approval_queue", "governance_review_queue", "incidents", "persona_readiness")
        )
        missing = {
            key: ManagementService._human_inbox_timeout_surface(key, snap, reason)
            for key in target_keys
            if key not in completed
        }
        payload = self.compose_human_inbox(
            snap,
            completed=completed,
            failures=missing,
            source_type=source_type,
            status=status,
            priority=priority,
            page_token=page_token,
            page_size=page_size,
        )
        inbox_surface.update(source="partial_composition", message="Human inbox read did not complete; completed contributors are returned.")
        payload["meta"]["partial"] = True
        payload["meta"]["surfaces"]["human_inbox"] = inbox_surface
        return payload
    return {
        "data": {
            "id": "management-human-inbox",
            "items": [],
            "summary": {
                "total_items": 0,
                "by_source_type": {},
                "by_status": {},
                "by_priority": {},
            },
            "facets": {
                "source_types": {},
                "statuses": {},
                "priorities": {},
            },
        },
        "page_info": {"next_page_token": None, "total": 0, "page_size": page_size},
        "meta": {
            "snapshot_at": snap,
            "partial": True,
            "surfaces": {"human_inbox": inbox_surface},
        },
    }


if not hasattr(ManagementService, "get_evidence_degraded_payload"):
    ManagementService.get_evidence_degraded_payload = _get_evidence_degraded_payload
if not hasattr(ManagementService, "get_management_cockpit_degraded_payload"):
    ManagementService.get_management_cockpit_degraded_payload = _get_management_cockpit_degraded_payload
if not hasattr(ManagementService, "get_human_inbox_degraded_payload"):
    ManagementService.get_human_inbox_degraded_payload = _get_human_inbox_degraded_payload

log = logging.getLogger(__name__)


def _utc_now_rfc3339() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _default_snapshot_meta(snapshot_at: Optional[str] = None) -> Dict[str, Any]:
    now = snapshot_at or _utc_now_rfc3339()
    return {
        "snapshot_at": now,
        "version": "v1",
    }


def _extract_tenant_id(
    identity: Any,
    tenant_payload_fn: Optional[Callable[..., Any]] = None,
    requested_tenant: Optional[str] = None,
) -> str:
    if tenant_payload_fn:
        try:
            payload = tenant_payload_fn(identity, requested_tenant=requested_tenant) if "requested_tenant" in inspect.signature(tenant_payload_fn).parameters else tenant_payload_fn(identity)
        except TypeError:
            payload = tenant_payload_fn(identity)
        val = (payload.get("id") or payload.get("tenant_id")) if isinstance(payload, dict) else payload
        if val and str(val).strip():
            return str(val).strip()
        raise _default_bff_error(403, ErrorCode.FORBIDDEN, "Tenant access denied", "Caller has no verified tenant authority", precondition_failed="tenant_scope")

    claims = getattr(identity, "claims", {}) or {}
    claim_tenant = str(
        claims.get("tenant_id") or claims.get("tenantId") or claims.get("tid") or claims.get("org_id")
        or (claims.get("tenant", {}) if isinstance(claims.get("tenant"), dict) else {}).get("id")
        or (claims.get("organization", {}) if isinstance(claims.get("organization"), dict) else {}).get("id")
        or getattr(identity, "tenant_id", "") or ""
    ).strip()

    raw_allowed = getattr(identity, "allowed_tenants", None) or claims.get("allowed_tenants") or claims.get("allowedTenants") or claims.get("tenant_ids") or claims.get("tenantIds") or claims.get("tenants")
    allowed_tenants = {str(t).strip() for t in (raw_allowed if isinstance(raw_allowed, (list, tuple, set)) else str(raw_allowed or "").split(",")) if str(t).strip()} or ({claim_tenant} if claim_tenant else set())

    req = str(requested_tenant or "").strip()
    if req:
        if "*" not in allowed_tenants and req not in allowed_tenants:
            raise _default_bff_error(403, ErrorCode.FORBIDDEN, "Tenant access denied", "Requested tenant is outside the caller tenant scope", precondition_failed="tenant_scope", details_extra={"tenantId": req, "allowedTenantIds": sorted(list(allowed_tenants))})
        return req

    env = (os.getenv("PANTHEON_BFF_TENANT_ID") or os.getenv("PANTHEON_BFF_DEFAULT_TENANT_ID") or os.getenv("PANTHEON_TENANT_ID") or "").strip()
    if env and ("*" in allowed_tenants or env in allowed_tenants):
        return env
    if claim_tenant and ("*" in allowed_tenants or claim_tenant in allowed_tenants):
        return claim_tenant
    concrete = [t for t in allowed_tenants if t != "*"]
    if len(concrete) == 1:
        return concrete[0]
    if "*" in allowed_tenants:
        return env or "pantheon-dev"
    raise _default_bff_error(403, ErrorCode.FORBIDDEN, "Tenant access denied", "Caller has no verified tenant authority", precondition_failed="tenant_scope")


def _default_extract_identity(
    authorization: Optional[str] = None,
    mfa_token: Optional[str] = None,
    session_cookie: Optional[str] = None,
) -> Any:
    class DummyIdentity:
        operator_id: Optional[str] = None
        roles: Set[str] = set()
        session_kind = "bearer"
        mfa_verified = False
        display_name = "Anonymous"
        is_authenticated = False

    ident = DummyIdentity()
    token = authorization or session_cookie
    if token:
        token_str = token.replace("Bearer ", "").strip()
        if token_str:
            ident.is_authenticated = True
            parts = token_str.split(":")
            ident.operator_id = parts[0]
            if len(parts) > 1:
                ident.roles = set(parts[1].split(","))
            else:
                ident.roles = {"operator", "viewer", "admin", "reader", "reviewer"}
            ident.display_name = ident.operator_id
    return ident


def _default_require_read_role(identity: Any) -> None:
    is_auth = getattr(identity, "is_authenticated", False)
    op_id = getattr(identity, "operator_id", None)
    roles = getattr(identity, "roles", set()) or set()
    if not is_auth or not op_id:
        raise _default_bff_error(
            401,
            ErrorCode.AUTH_REQUIRED,
            "Authentication required",
            "Missing or invalid bearer token/session cookie",
        )
    allowed_roles = {"reader", "viewer", "operator", "admin", "reviewer"}
    if not (roles & allowed_roles):
        raise _default_bff_error(
            403,
            ErrorCode.FORBIDDEN,
            "Forbidden: insufficient permissions",
            "Read role required",
        )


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


# ---------------------------------------------------------------------------
# Composed Read Model Standalone Functions (Preserved for compatibility)
# ---------------------------------------------------------------------------

def get_formula_jobs_read_model(
    *,
    status: Optional[str] = None,
    formula_id: Optional[str] = None,
    jobs_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    formula_jobs_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    store: Optional[Any] = None,
    utc_now: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    now_fn = utc_now or _utc_now_rfc3339
    contributing_sources: List[str] = []
    raw_items: List[Dict[str, Any]] = []

    jobs_avail, jobs_records = False, []
    fj_avail, fj_records = False, []

    if jobs_reader is not None:
        try:
            jobs_avail, jobs_records = jobs_reader()
        except Exception:
            jobs_avail, jobs_records = False, []
    elif store is not None:
        try:
            if hasattr(store, "_service") and hasattr(store._service, "list_records"):
                jobs_avail, jobs_records = store._service.list_records("jobs", include_snapshot_fallback=False)
            elif hasattr(store, "list_records"):
                jobs_avail, jobs_records = store.list_records("jobs")
        except Exception:
            jobs_avail, jobs_records = False, []

    if formula_jobs_reader is not None:
        try:
            fj_avail, fj_records = formula_jobs_reader()
        except Exception:
            fj_avail, fj_records = False, []
    elif store is not None:
        try:
            if hasattr(store, "_service") and hasattr(store._service, "list_records"):
                fj_avail, fj_records = store._service.list_records("formula_jobs", include_snapshot_fallback=False)
            elif hasattr(store, "list_records"):
                fj_avail, fj_records = store.list_records("formula_jobs")
        except Exception:
            fj_avail, fj_records = False, []

    if jobs_avail:
        contributing_sources.append("service")
        raw_items.extend(jobs_records or [])
    if fj_avail:
        contributing_sources.append("service")
        raw_items.extend(fj_records or [])

    if not jobs_avail and not fj_avail:
        if store is not None and hasattr(store, "get_formula_jobs_read_model"):
            try:
                return store.get_formula_jobs_read_model(status=status, formula_id=formula_id)
            except Exception:
                pass
        return {
            "source": "unavailable",
            "items": [],
        }

    filtered: List[Dict[str, Any]] = []
    seen_job_ids = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        job_id = str(item.get("job_id") or item.get("run_id") or item.get("id") or "")
        if not job_id or job_id in seen_job_ids:
            continue
        seen_job_ids.add(job_id)

        item_status = str(item.get("status") or "admitted")
        item_formula_id = str(
            item.get("formula_id")
            or item.get("target_id")
            or item.get("entity_id")
            or item.get("name")
            or "formula-default"
        )

        if status and item_status != status:
            continue
        if formula_id and item_formula_id != formula_id:
            continue

        item_copy = {
            "job_id": job_id,
            "formula_id": item_formula_id,
            "formula_version": str(item.get("formula_version") or item.get("version") or "1.0.0"),
            "owner_id": str(
                item.get("owner_id")
                or item.get("actor_id")
                or item.get("user_id")
                or item.get("owner")
                or "formula_job_executor"
            ),
            "status": item_status,
            "submitted_at": str(item.get("submitted_at") or item.get("created_at") or now_fn()),
            "started_at": item.get("started_at"),
            "finished_at": item.get("finished_at") or item.get("completed_at"),
            "metrics": (
                item.get("metrics")
                or (item.get("result", {}).get("metrics") if isinstance(item.get("result"), dict) else {})
                or {}
            ),
            "chart_lineage": item.get("chart_lineage") or item.get("lineage") or [],
            "source_identity": str(item.get("source_identity") or "formula_job_executor"),
            "freshness": str(item.get("freshness") or item.get("submitted_at") or item.get("created_at") or now_fn()),
        }
        filtered.append(item_copy)

    filtered.sort(key=lambda x: str(x.get("submitted_at") or ""), reverse=True)
    source = "service"
    return {
        "source": source,
        "items": filtered,
    }


def get_activity_read_model(
    *,
    event_type: Optional[str] = None,
    actor_id: Optional[str] = None,
    activity_audit_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    governance_audit_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    telemetry_events_reader: Optional[Callable[[], Tuple[str, List[Dict[str, Any]]]]] = None,
    store: Optional[Any] = None,
    utc_now: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    now_fn = utc_now or _utc_now_rfc3339
    raw_items: List[Dict[str, Any]] = []
    contributing_sources: List[str] = []
    surfaces: Dict[str, Any] = {}

    act_avail, act_records = False, []
    if activity_audit_reader is not None:
        try:
            act_avail, act_records = activity_audit_reader()
        except Exception:
            act_avail, act_records = False, []
    elif store is not None:
        try:
            if hasattr(store, "_service") and hasattr(store._service, "list_records"):
                act_avail, act_records = store._service.list_records("activity_audit", include_snapshot_fallback=False)
            elif hasattr(store, "list_records"):
                act_avail, act_records = store.list_records("activity_audit")
        except Exception:
            act_avail, act_records = False, []

    if act_avail and act_records:
        contributing_sources.append("audit")
        surfaces["activity_audit"] = {"status": "ok", "source": "audit"}
        raw_items.extend(act_records)
    elif act_avail:
        surfaces["activity_audit"] = {"status": "degraded", "source": "audit"}
    else:
        surfaces["activity_audit"] = {"status": "unavailable", "source": "missing"}

    gov_avail, gov_records = False, []
    if governance_audit_reader is not None:
        try:
            gov_avail, gov_records = governance_audit_reader()
        except Exception:
            gov_avail, gov_records = False, []
    elif store is not None:
        try:
            if hasattr(store, "_service") and hasattr(store._service, "list_records"):
                gov_avail, gov_records = store._service.list_records("governance_audit_events", include_snapshot_fallback=False)
            elif hasattr(store, "list_records"):
                gov_avail, gov_records = store.list_records("governance_audit_events")
        except Exception:
            gov_avail, gov_records = False, []

    if gov_avail and gov_records:
        contributing_sources.append("audit")
        surfaces["governance_audit"] = {"status": "ok", "source": "audit"}
        for gev in gov_records:
            if not isinstance(gev, dict):
                continue
            eid = str(gev.get("entry_id") or gev.get("event_id") or gev.get("auditId") or gev.get("audit_id") or gev.get("id") or "")
            raw_items.append({
                "event_id": eid,
                "entry_id": eid,
                "event_type": str(gev.get("action_type") or gev.get("event_type") or "governance.audit"),
                "aggregate_id": str(gev.get("target_id") or gev.get("aggregate_id") or ""),
                "actor_id": str(gev.get("actor") or gev.get("actor_id") or "system"),
                "timestamp": str(gev.get("timestamp") or now_fn()),
                "summary": str(gev.get("summary") or f"Governance action {gev.get('action_type', '')}"),
                "details": gev.get("details") or gev.get("payload") or gev.get("audit_context") or {},
                "source_identity": str(gev.get("source_identity") or "governance_audit_store"),
                "freshness": str(gev.get("timestamp") or now_fn()),
            })
    elif gov_avail:
        surfaces["governance_audit"] = {"status": "degraded", "source": "audit"}
    else:
        surfaces["governance_audit"] = {"status": "unavailable", "source": "missing"}

    tel_src, tel_events = "missing", []
    if telemetry_events_reader is not None:
        try:
            tel_src, tel_events = telemetry_events_reader()
        except Exception:
            tel_src, tel_events = "missing", []
    elif store is not None:
        try:
            if hasattr(store, "list_telemetry_events_with_source"):
                tel_src, tel_events = store.list_telemetry_events_with_source()
            elif hasattr(store, "list_telemetry_events"):
                tel_events = store.list_telemetry_events()
                tel_src = "telemetry" if tel_events else "store"
        except Exception:
            tel_src, tel_events = "missing", []

    if tel_src not in ("missing", "unavailable") and tel_events:
        contributing_sources.append(tel_src)
        surfaces["telemetry_events"] = {"status": "ok", "source": tel_src}
        for tev in tel_events:
            if not isinstance(tev, dict):
                continue
            tev_id = str(tev.get("id") or tev.get("event_id") or tev.get("telemetry_event_id") or "")
            tev_type = str(tev.get("type") or tev.get("event_type") or "telemetry")
            tev_actor = str(tev.get("actor_id") or tev.get("persona_id") or "telemetry_ingest")
            raw_items.append({
                "event_id": tev_id,
                "entry_id": tev_id,
                "event_type": tev_type,
                "aggregate_id": str(tev.get("runtime_id") or tev.get("aggregate_id") or ""),
                "actor_id": tev_actor,
                "timestamp": str(tev.get("timestamp") or now_fn()),
                "summary": str(tev.get("summary") or f"Telemetry event for runtime {tev.get('runtime_id', '')}"),
                "details": tev.get("details") or tev.get("metrics") or {},
                "source_identity": str(tev.get("source_identity") or "telemetry_event_store"),
                "freshness": str(tev.get("timestamp") or now_fn()),
            })
    elif tel_src not in ("missing", "unavailable"):
        surfaces["telemetry_events"] = {"status": "degraded", "source": tel_src}
    else:
        surfaces["telemetry_events"] = {"status": "unavailable", "source": "missing"}

    if not act_avail and not gov_avail and (tel_src in ("missing", "unavailable")):
        if store is not None and hasattr(store, "get_activity_read_model"):
            try:
                return store.get_activity_read_model(event_type=event_type, actor_id=actor_id)
            except Exception:
                pass
        return {
            "source": "unavailable",
            "items": [],
            "surfaces": surfaces,
        }

    filtered: List[Dict[str, Any]] = []
    seen_event_ids = set()
    has_audit_items = False
    has_telemetry_items = False

    for item in raw_items:
        if not isinstance(item, dict):
            continue
        eid = str(item.get("entry_id") or item.get("event_id") or item.get("auditId") or item.get("audit_id") or item.get("id") or "")
        if not eid or eid in seen_event_ids:
            continue
        seen_event_ids.add(eid)

        itype = str(item.get("event_type") or item.get("action_type") or item.get("type") or "activity")
        iactor = str(item.get("actor_id") or item.get("actor") or "system")

        if event_type and itype != event_type:
            continue
        if actor_id and iactor != actor_id:
            continue

        src_ident = str(item.get("source_identity") or "activity_audit_store")
        if "telemetry" in src_ident:
            has_telemetry_items = True
        else:
            has_audit_items = True

        item_copy = {
            "event_id": eid,
            "entry_id": eid,
            "event_type": itype,
            "aggregate_id": str(item.get("aggregate_id") or item.get("target_id") or item.get("runtime_id") or ""),
            "actor_id": iactor,
            "timestamp": str(item.get("timestamp") or item.get("occurred_at") or now_fn()),
            "summary": str(item.get("summary") or item.get("description") or f"Activity {itype}"),
            "details": item.get("details") or item.get("payload") or item.get("audit_context") or {},
            "source_identity": src_ident,
            "freshness": str(item.get("freshness") or item.get("timestamp") or now_fn()),
        }
        filtered.append(item_copy)

    filtered.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)

    if has_audit_items:
        source = "audit"
    elif has_telemetry_items:
        source = "telemetry"
    elif contributing_sources:
        source = contributing_sources[0]
    else:
        source = "audit"

    return {
        "source": source,
        "items": filtered,
        "surfaces": surfaces,
    }


def get_paper_telemetry_read_model(
    *,
    strategy_id: Optional[str] = None,
    persona_id: Optional[str] = None,
    paper_telemetry_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    runtime_bindings_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    telemetry_events_reader: Optional[Callable[[], Tuple[str, List[Dict[str, Any]]]]] = None,
    store: Optional[Any] = None,
    utc_now: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    now_fn = utc_now or _utc_now_rfc3339
    raw_items: List[Dict[str, Any]] = []
    contributing_sources: List[str] = []

    pt_avail, pt_records = False, []
    if paper_telemetry_reader is not None:
        try:
            pt_avail, pt_records = paper_telemetry_reader()
        except Exception:
            pt_avail, pt_records = False, []
    elif store is not None:
        try:
            if hasattr(store, "_service") and hasattr(store._service, "list_records"):
                pt_avail, pt_records = store._service.list_records("paper_telemetry", include_snapshot_fallback=False)
            elif hasattr(store, "list_records"):
                pt_avail, pt_records = store.list_records("paper_telemetry")
        except Exception:
            pt_avail, pt_records = False, []

    if pt_avail and pt_records:
        contributing_sources.append("service")
        raw_items.extend(pt_records)

    bindings_avail = False
    bindings: List[Dict[str, Any]] = []
    if runtime_bindings_reader is not None:
        try:
            bindings_avail, bindings = runtime_bindings_reader()
        except Exception:
            bindings_avail, bindings = False, []
    elif store is not None:
        try:
            if hasattr(store, "_service") and hasattr(store._service, "list_records"):
                bindings_avail, bindings = store._service.list_records("runtime_bindings", include_snapshot_fallback=False)
            if (not bindings_avail or not bindings) and hasattr(store, "list_runtime_bindings"):
                bindings = store.list_runtime_bindings()
                if bindings:
                    bindings_avail = True
        except Exception:
            bindings_avail, bindings = False, []

    tel_events: List[Dict[str, Any]] = []
    if telemetry_events_reader is not None:
        try:
            _, tel_events = telemetry_events_reader()
        except Exception:
            tel_events = []
    elif store is not None and hasattr(store, "list_telemetry_events"):
        try:
            tel_events = store.list_telemetry_events()
        except Exception:
            tel_events = []

    if bindings_avail and bindings:
        contributing_sources.append("service")
        for b in bindings:
            if not isinstance(b, dict):
                continue
            b_strat = str(b.get("strategy_id") or b.get("id") or "")
            b_persona = b.get("persona_id")
            b_ledger = str(b.get("paper_ledger_id") or f"ledger-{b.get('binding_id') or b.get('id') or b_strat or 'default'}")

            matching_events = [
                e for e in tel_events
                if isinstance(e, dict) and str(e.get("runtime_id") or e.get("strategy_id") or "") in (
                    b_strat,
                    str(b.get("binding_id") or b.get("id")),
                    str(b.get("runtime_id") or ""),
                )
            ]
            series: List[Dict[str, Any]] = []
            for me in matching_events:
                ts = str(me.get("timestamp") or me.get("occurred_at") or now_fn())
                m = me.get("metrics") or me.get("details") or me
                if isinstance(m, dict) and any(k in m for k in ("equity", "drawdown_pct", "open_positions", "daily_pnl")):
                    series.append({
                        "timestamp": ts,
                        "equity": float(m.get("equity") or 0.0),
                        "drawdown_pct": float(m.get("drawdown_pct") or 0.0),
                        "open_positions": int(m.get("open_positions") or 0),
                        "daily_pnl": float(m.get("daily_pnl") or 0.0),
                    })
            last_sig = matching_events[-1].get("timestamp") if matching_events else b.get("last_signal_at")
            raw_items.append({
                "strategy_id": b_strat,
                "persona_id": b_persona,
                "paper_ledger_id": b_ledger,
                "status": str(b.get("status") or "active"),
                "last_signal_at": last_sig,
                "series": series,
                "metrics": b.get("metrics") or (matching_events[-1].get("metrics") if matching_events else {}),
                "source_identity": "paper_telemetry_store",
                "freshness": str(last_sig or b.get("created_at") or now_fn()),
            })

    if not pt_avail and not bindings_avail:
        if store is not None and hasattr(store, "get_paper_telemetry_read_model"):
            try:
                return store.get_paper_telemetry_read_model(strategy_id=strategy_id, persona_id=persona_id)
            except Exception:
                pass
        return {
            "source": "unavailable",
            "items": [],
        }

    filtered: List[Dict[str, Any]] = []
    seen_strat_ids = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        strat = str(item.get("strategy_id") or item.get("id") or "")
        if not strat or strat in seen_strat_ids:
            continue
        seen_strat_ids.add(strat)

        p_id = item.get("persona_id")
        if strategy_id and strat != strategy_id:
            continue
        if persona_id and p_id != persona_id:
            continue

        raw_series = item.get("series") or []
        norm_series = []
        for pt in raw_series:
            if isinstance(pt, dict):
                norm_series.append({
                    "timestamp": str(pt.get("timestamp") or now_fn()),
                    "equity": float(pt.get("equity") or 0.0),
                    "drawdown_pct": float(pt.get("drawdown_pct") or 0.0),
                    "open_positions": int(pt.get("open_positions") or 0),
                    "daily_pnl": float(pt.get("daily_pnl") or 0.0),
                })

        item_copy = {
            "strategy_id": strat,
            "persona_id": p_id,
            "paper_ledger_id": str(item.get("paper_ledger_id") or f"ledger-{strat}"),
            "status": str(item.get("status") or "active"),
            "last_signal_at": item.get("last_signal_at"),
            "series": norm_series,
            "metrics": item.get("metrics") or {},
            "source_identity": str(item.get("source_identity") or "paper_telemetry_store"),
            "freshness": str(item.get("freshness") or item.get("last_signal_at") or now_fn()),
        }
        filtered.append(item_copy)

    source = "service"
    return {
        "source": source,
        "items": filtered,
    }


def get_postmortems_read_model(
    *,
    severity: Optional[str] = None,
    status: Optional[str] = None,
    postmortems_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    store: Optional[Any] = None,
    utc_now: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    now_fn = utc_now or _utc_now_rfc3339
    available, service_records = False, []

    if postmortems_reader is not None:
        try:
            available, service_records = postmortems_reader()
        except Exception:
            available, service_records = False, []
    elif store is not None:
        try:
            if hasattr(store, "_service") and hasattr(store._service, "list_records"):
                available, service_records = store._service.list_records("postmortems", include_snapshot_fallback=False)
            elif hasattr(store, "list_records"):
                available, service_records = store.list_records("postmortems")
            elif hasattr(store, "list_postmortems") and callable(store.list_postmortems):
                service_records = list(store.list_postmortems() or [])
                ds_fn = getattr(store, "dataset_source", None)
                src = ds_fn("postmortems") if callable(ds_fn) else "store"
                available = src not in ("missing", "unavailable")
        except Exception:
            available, service_records = False, []

    if not available:
        if store is not None and hasattr(store, "get_postmortems_read_model"):
            try:
                return store.get_postmortems_read_model(severity=severity, status=status)
            except Exception:
                pass
        return {
            "source": "unavailable",
            "items": [],
        }

    source = "store"
    raw_items = service_records or []
    filtered: List[Dict[str, Any]] = []
    seen_pm_ids = set()

    for item in raw_items:
        if not isinstance(item, dict):
            continue
        item_copy = json.loads(json.dumps(item))
        pm_id = str(item_copy.get("postmortem_id") or item_copy.get("id") or item_copy.get("report_id") or "")
        if not pm_id or pm_id in seen_pm_ids:
            continue
        seen_pm_ids.add(pm_id)
        item_copy["postmortem_id"] = pm_id
        if "id" in item_copy:
            item_copy["id"] = pm_id
        if "report_id" in item_copy:
            item_copy["report_id"] = pm_id
        item_copy["incident_id"] = str(item_copy.get("incident_id") or "")
        item_copy["title"] = str(item_copy.get("title") or "Postmortem Analysis")
        item_copy["status"] = str(item_copy.get("status") or "resolved")
        item_copy["created_at"] = str(item_copy.get("created_at") or now_fn())

        if "impact_summary" not in item_copy and "incident_evidence_summary" in item_copy:
            item_copy["impact_summary"] = item_copy.get("incident_evidence_summary")
        if "severity" not in item_copy or not item_copy.get("severity"):
            item_copy["severity"] = "medium"
        if "action_items" in item_copy and isinstance(item_copy["action_items"], list):
            norm_actions = []
            for idx, act in enumerate(item_copy["action_items"]):
                if isinstance(act, str):
                    norm_actions.append({"id": f"act-{idx+1}", "desc": act})
                elif isinstance(act, dict):
                    norm_actions.append(act)
            item_copy["action_items"] = norm_actions

        if severity and item_copy.get("severity") != severity:
            continue
        if status and item_copy.get("status") != status:
            continue

        if "source_identity" not in item_copy:
            item_copy["source_identity"] = "postmortem_store"
        if "freshness" not in item_copy:
            item_copy["freshness"] = item_copy.get("created_at") or now_fn()
        filtered.append(item_copy)

    return {
        "source": source,
        "items": filtered,
    }


def get_postmortem_detail_read_model(
    *,
    postmortem_id: str,
    postmortems_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    store: Optional[Any] = None,
    utc_now: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    res = get_postmortems_read_model(
        postmortems_reader=postmortems_reader,
        store=store,
        utc_now=utc_now,
    )
    if res.get("source") == "unavailable":
        return {
            "source": "unavailable",
            "item": None,
        }
    items = res.get("items") or []
    for item in items:
        if item.get("postmortem_id") == postmortem_id:
            return {
                "source": res.get("source") or "store",
                "item": item,
            }
    if store is not None and hasattr(store, "get_postmortem") and callable(store.get_postmortem):
        try:
            direct = store.get_postmortem(postmortem_id)
        except Exception:
            direct = None
        if isinstance(direct, dict):
            direct_res = get_postmortems_read_model(
                postmortems_reader=lambda: (True, [direct]),
                utc_now=utc_now,
            )
            direct_items = direct_res.get("items") or []
            if direct_items:
                item_out = dict(direct_items[0])
                item_out["postmortem_id"] = postmortem_id
                if "id" in item_out:
                    item_out["id"] = postmortem_id
                if "report_id" in item_out:
                    item_out["report_id"] = postmortem_id
                return {
                    "source": res.get("source") or "store",
                    "item": item_out,
                }
    return {
        "source": res.get("source") or "missing",
        "item": None,
    }


# ---------------------------------------------------------------------------
# Composed Management Read Models
# ---------------------------------------------------------------------------

def _register_composed_read_models(
    router: APIRouter,
    *,
    _extract_id: Callable,
    _req_read: Callable,
    _snap_meta: Callable,
    _now: Callable,
    _resolve_store: Callable,
    jobs_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    formula_jobs_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    activity_audit_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    governance_audit_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    telemetry_events_reader: Optional[Callable[[], Tuple[str, List[Dict[str, Any]]]]] = None,
    paper_telemetry_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    runtime_bindings_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    postmortems_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
) -> None:
    # -----------------------------------------------------------------------
    # 18. Formula Jobs Read Model (Composed)
    # -----------------------------------------------------------------------
    @router.get(
        "/bff/management/formula-jobs",
        response_model=FormulaJobsEnvelope,
    )
    def bff_management_formula_jobs(
        status: Optional[str] = Query(default=None),
        formula_id: Optional[str] = Query(default=None),
        page_token: Optional[str] = Query(default=None),
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: Real Formula execution/evaluation jobs read model."""
        identity = _extract_id(authorization)
        _req_read(identity)

        snapshot_at = _now()
        store = _resolve_store()
        raw_res = get_formula_jobs_read_model(
            status=status,
            formula_id=formula_id,
            jobs_reader=jobs_reader,
            formula_jobs_reader=formula_jobs_reader,
            store=store,
            utc_now=_now,
        )

        source: str = str(raw_res.get("source") or "missing")
        items: List[Dict[str, Any]] = list(raw_res.get("items") or [])

        if source in ("missing", "unavailable"):
            surface_state = "unavailable"
        else:
            surface_state = "ok" if items else "degraded"

        surface = {
            "status": surface_state,
            "source": source,
        }
        if surface_state == "unavailable":
            surface["message"] = "Formula job executor read store is unavailable or unconfigured."
            surface["staleness"] = {
                "served_from": "unverifiable" if source == "missing" else source,
                "last_known_at": snapshot_at,
            }
        elif surface_state == "degraded":
            surface["message"] = "Formula job read store is readable but currently empty."

        meta: Dict[str, Any] = {
            **_snap_meta(snapshot_at),
            "status": surface_state,
            "source": source,
            "surfaces": {
                "formula_jobs": surface,
            },
        }
        if surface_state == "unavailable":
            meta["degradation"] = {
                "reason": "Formula jobs read model is currently unavailable.",
            }

        start = 0
        if page_token:
            try:
                start = int(page_token)
            except (TypeError, ValueError):
                start = 0
        page_items = items[start: start + page_size]
        next_page_token = str(start + page_size) if start + page_size < len(items) else None

        summary = {
            "total_items": len(items),
            "returned_items": len(page_items),
            "status": surface_state,
            "source": source,
            "freshness": snapshot_at,
        }

        return {
            "data": {
                "id": "management-formula-jobs",
                "items": page_items,
                "summary": summary,
                "status": surface_state,
                "source": source,
            },
            "page_info": {
                "next_page_token": next_page_token,
                "total": len(items),
            },
            "meta": meta,
        }

    # -----------------------------------------------------------------------
    # 19. Consolidated Activity Read Model (Composed)
    # -----------------------------------------------------------------------
    @router.get(
        "/bff/management/activity",
        response_model=ActivityEnvelope,
    )
    def bff_management_activity(
        event_type: Optional[str] = Query(default=None),
        actor_id: Optional[str] = Query(default=None),
        page_token: Optional[str] = Query(default=None),
        page_size: int = Query(default=50, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: Consolidated Management system activity read model."""
        identity = _extract_id(authorization)
        _req_read(identity)

        snapshot_at = _now()
        store = _resolve_store()
        raw_res = get_activity_read_model(
            event_type=event_type,
            actor_id=actor_id,
            activity_audit_reader=activity_audit_reader,
            governance_audit_reader=governance_audit_reader,
            telemetry_events_reader=telemetry_events_reader,
            store=store,
            utc_now=_now,
        )

        source: str = str(raw_res.get("source") or "missing")
        items: List[Dict[str, Any]] = list(raw_res.get("items") or [])

        if source in ("missing", "unavailable"):
            surface_state = "unavailable"
        else:
            surface_state = "ok" if items else "degraded"

        surface = {
            "status": surface_state,
            "source": source,
        }
        if surface_state == "unavailable":
            surface["message"] = "Activity audit event store is unavailable or unconfigured."
            surface["staleness"] = {
                "served_from": "unverifiable" if source == "missing" else source,
                "last_known_at": snapshot_at,
            }
        elif surface_state == "degraded":
            surface["message"] = "Activity read store is readable but currently empty."

        meta: Dict[str, Any] = {
            **_snap_meta(snapshot_at),
            "status": surface_state,
            "source": source,
            "surfaces": {
                "activity": surface,
                **(raw_res.get("surfaces") or {}),
            },
        }
        if surface_state == "unavailable":
            meta["degradation"] = {
                "reason": "Activity read model is currently unavailable.",
            }

        start = 0
        if page_token:
            try:
                start = int(page_token)
            except (TypeError, ValueError):
                start = 0
        page_items = items[start: start + page_size]
        next_page_token = str(start + page_size) if start + page_size < len(items) else None

        summary = {
            "total_items": len(items),
            "returned_items": len(page_items),
            "status": surface_state,
            "source": source,
            "freshness": snapshot_at,
        }

        return {
            "data": {
                "id": "management-activity",
                "items": page_items,
                "summary": summary,
                "status": surface_state,
                "source": source,
            },
            "page_info": {
                "next_page_token": next_page_token,
                "total": len(items),
            },
            "meta": meta,
        }

    # -----------------------------------------------------------------------
    # 20. Paper Telemetry Read Model (Composed)
    # -----------------------------------------------------------------------
    @router.get(
        "/bff/management/paper-telemetry",
        response_model=PaperTelemetryEnvelope,
    )
    def bff_management_paper_telemetry(
        strategy_id: Optional[str] = Query(default=None),
        persona_id: Optional[str] = Query(default=None),
        page_token: Optional[str] = Query(default=None),
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: Real strategy paper execution telemetry & series read model."""
        identity = _extract_id(authorization)
        _req_read(identity)

        snapshot_at = _now()
        store = _resolve_store()
        raw_res = get_paper_telemetry_read_model(
            strategy_id=strategy_id,
            persona_id=persona_id,
            paper_telemetry_reader=paper_telemetry_reader,
            runtime_bindings_reader=runtime_bindings_reader,
            telemetry_events_reader=telemetry_events_reader,
            store=store,
            utc_now=_now,
        )

        source: str = str(raw_res.get("source") or "missing")
        items: List[Dict[str, Any]] = list(raw_res.get("items") or [])

        if source in ("missing", "unavailable"):
            surface_state = "unavailable"
        else:
            surface_state = "ok" if items else "degraded"

        surface = {
            "status": surface_state,
            "source": source,
        }
        if surface_state == "unavailable":
            surface["message"] = "Paper execution telemetry store is unavailable or unconfigured."
            surface["staleness"] = {
                "served_from": "unverifiable" if source == "missing" else source,
                "last_known_at": snapshot_at,
            }
        elif surface_state == "degraded":
            surface["message"] = "Paper telemetry store is readable but currently empty."

        meta: Dict[str, Any] = {
            **_snap_meta(snapshot_at),
            "status": surface_state,
            "source": source,
            "surfaces": {
                "paper_telemetry": surface,
            },
        }
        if surface_state == "unavailable":
            meta["degradation"] = {
                "reason": "Paper telemetry read model is currently unavailable.",
            }

        start = 0
        if page_token:
            try:
                start = int(page_token)
            except (TypeError, ValueError):
                start = 0
        page_items = items[start: start + page_size]
        next_page_token = str(start + page_size) if start + page_size < len(items) else None

        summary = {
            "total_items": len(items),
            "returned_items": len(page_items),
            "status": surface_state,
            "source": source,
            "freshness": snapshot_at,
        }

        return {
            "data": {
                "id": "management-paper-telemetry",
                "items": page_items,
                "summary": summary,
                "status": surface_state,
                "source": source,
            },
            "page_info": {
                "next_page_token": next_page_token,
                "total": len(items),
            },
            "meta": meta,
        }

    # -----------------------------------------------------------------------
    # 21. Postmortems Read Model (Composed)
    # -----------------------------------------------------------------------
    @router.get(
        "/bff/management/postmortems",
        response_model=PostmortemsEnvelope,
    )
    def bff_management_postmortems(
        severity: Optional[str] = Query(default=None),
        status: Optional[str] = Query(default=None),
        page_token: Optional[str] = Query(default=None),
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: Postmortem incident analysis list read model."""
        identity = _extract_id(authorization)
        _req_read(identity)

        snapshot_at = _now()
        store = _resolve_store()
        raw_res = get_postmortems_read_model(
            severity=severity,
            status=status,
            postmortems_reader=postmortems_reader,
            store=store,
            utc_now=_now,
        )

        source: str = str(raw_res.get("source") or "missing")
        items: List[Dict[str, Any]] = list(raw_res.get("items") or [])

        if source in ("missing", "unavailable"):
            surface_state = "unavailable"
        else:
            surface_state = "ok" if items else "degraded"

        surface = {
            "status": surface_state,
            "source": source,
        }
        if surface_state == "unavailable":
            surface["message"] = "Postmortem analysis store is unavailable or unconfigured."
            surface["staleness"] = {
                "served_from": "unverifiable" if source == "missing" else source,
                "last_known_at": snapshot_at,
            }
        elif surface_state == "degraded":
            surface["message"] = "Postmortem analysis store is readable but currently empty."

        meta: Dict[str, Any] = {
            **_snap_meta(snapshot_at),
            "status": surface_state,
            "source": source,
            "surfaces": {
                "postmortems": surface,
            },
        }
        if surface_state == "unavailable":
            meta["degradation"] = {
                "reason": "Postmortems read model is currently unavailable.",
            }

        start = 0
        if page_token:
            try:
                start = int(page_token)
            except (TypeError, ValueError):
                start = 0
        page_items = items[start: start + page_size]
        next_page_token = str(start + page_size) if start + page_size < len(items) else None

        summary = {
            "total_items": len(items),
            "returned_items": len(page_items),
            "status": surface_state,
            "source": source,
            "freshness": snapshot_at,
        }

        return {
            "data": {
                "id": "management-postmortems",
                "items": page_items,
                "summary": summary,
                "status": surface_state,
                "source": source,
            },
            "page_info": {
                "next_page_token": next_page_token,
                "total": len(items),
            },
            "meta": meta,
        }

    # -----------------------------------------------------------------------
    # 22. Postmortem Detail Read Model (Composed)
    # -----------------------------------------------------------------------
    @router.get(
        "/bff/management/postmortems/{postmortem_id}",
        response_model=PostmortemDetailEnvelope,
    )
    def bff_management_postmortem_detail(
        postmortem_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: Postmortem detail read model."""
        identity = _extract_id(authorization)
        _req_read(identity)

        snapshot_at = _now()
        store = _resolve_store()
        raw_res = get_postmortem_detail_read_model(
            postmortem_id=postmortem_id,
            postmortems_reader=postmortems_reader,
            store=store,
            utc_now=_now,
        )

        source: str = str(raw_res.get("source") or "missing")
        item: Optional[Dict[str, Any]] = raw_res.get("item")

        if source in ("missing", "unavailable"):
            surface_state = "unavailable"
        elif not item:
            raise HTTPException(status_code=404, detail=f"Postmortem '{postmortem_id}' not found")
        else:
            surface_state = "ok"

        surface = {
            "status": surface_state,
            "source": source,
        }
        if surface_state == "unavailable":
            surface["message"] = "Postmortem analysis store is unavailable or unconfigured."
            surface["staleness"] = {
                "served_from": "unverifiable" if source == "missing" else source,
                "last_known_at": snapshot_at,
            }

        meta: Dict[str, Any] = {
            **_snap_meta(snapshot_at),
            "status": surface_state,
            "source": source,
            "surfaces": {
                "postmortem_detail": surface,
            },
        }
        if surface_state == "unavailable":
            meta["degradation"] = {
                "reason": "Postmortem detail read model is currently unavailable.",
            }

        return {
            "data": item,
            "meta": meta,
        }


# ---------------------------------------------------------------------------
# Router Factory
# ---------------------------------------------------------------------------

def create_management_read_models_router(
    *,
    read_surface: Optional[Any] = None,
    get_read_store: Optional[Callable] = None,
    extract_identity: Optional[Callable] = None,
    require_read_role: Optional[Callable] = None,
    snapshot_meta: Optional[Callable] = None,
    utc_now: Optional[Callable] = None,
    jobs_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    formula_jobs_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    activity_audit_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    governance_audit_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    telemetry_events_reader: Optional[Callable[[], Tuple[str, List[Dict[str, Any]]]]] = None,
    paper_telemetry_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    runtime_bindings_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
    postmortems_reader: Optional[Callable[[], Tuple[bool, List[Dict[str, Any]]]]] = None,
) -> APIRouter:
    """Create the APIRouter for the 5 composed Management read models."""
    router = APIRouter()

    _extract_id = extract_identity or _default_extract_identity
    _req_read = require_read_role or _default_require_read_role
    _snap_meta = snapshot_meta or _default_snapshot_meta
    _now = utc_now or _utc_now_rfc3339

    def _resolve_store() -> Optional[Any]:
        if read_surface is not None:
            return read_surface
        if get_read_store is not None:
            try:
                return get_read_store()
            except Exception:
                return None
        return None

    def _default_postmortems_reader() -> Tuple[bool, List[Dict[str, Any]]]:
        store = _resolve_store()
        if store is None:
            return False, []
        if hasattr(store, "_service") and hasattr(store._service, "list_records"):
            return store._service.list_records("postmortems", include_snapshot_fallback=False)
        if hasattr(store, "list_records"):
            return store.list_records("postmortems")
        if hasattr(store, "list_postmortems") and callable(store.list_postmortems):
            rows = list(store.list_postmortems() or [])
            ds_fn = getattr(store, "dataset_source", None)
            src = ds_fn("postmortems") if callable(ds_fn) else "store"
            return (src not in ("missing", "unavailable"), rows)
        return False, []

    _effective_postmortems_reader = postmortems_reader
    if _effective_postmortems_reader is None and read_surface is not None and hasattr(read_surface, "list_postmortems"):
        _effective_postmortems_reader = _default_postmortems_reader

    _register_composed_read_models(
        router,
        _extract_id=_extract_id,
        _req_read=_req_read,
        _snap_meta=_snap_meta,
        _now=_now,
        _resolve_store=_resolve_store,
        jobs_reader=jobs_reader,
        formula_jobs_reader=formula_jobs_reader,
        activity_audit_reader=activity_audit_reader,
        governance_audit_reader=governance_audit_reader,
        telemetry_events_reader=telemetry_events_reader,
        paper_telemetry_reader=paper_telemetry_reader,
        runtime_bindings_reader=runtime_bindings_reader,
        postmortems_reader=_effective_postmortems_reader,
    )
    return router


def create_management_router(
    *,
    read_surface: Optional[Any] = None,
    get_read_store: Optional[Callable] = None,
    get_command_store: Optional[Callable] = None,
    extract_identity: Optional[Callable] = None,
    require_read_role: Optional[Callable] = None,
    snapshot_meta: Optional[Callable] = None,
    utc_now: Optional[Callable] = None,
    bff_error: Optional[Callable] = None,
    raise_if_session_logged_out: Optional[Callable] = None,
    raise_session_logged_out_fn: Optional[Callable] = None,
    tenant_payload_fn: Optional[Callable] = None,
    ops_read_model_entry_fn: Optional[Callable] = None,
    service: Optional[ManagementService] = None,
    run_management_read: Optional[Callable[..., Any]] = None,
    build_evidence_payload: Optional[Callable[..., Any]] = None,
    build_cockpit_payload: Optional[Callable[..., Any]] = None,
) -> APIRouter:
    """Create the APIRouter for all 17 Management domain HTTP GET routes."""
    router = APIRouter()

    _extract_id = extract_identity or _default_extract_identity
    _req_read = require_read_role or _default_require_read_role
    _snap_meta = snapshot_meta or _default_snapshot_meta
    _now = utc_now or _utc_now_rfc3339
    _err = bff_error or _default_bff_error
    _raise_logged_out = raise_session_logged_out_fn or raise_if_session_logged_out

    _store_getter = (lambda: read_surface) if read_surface is not None else get_read_store
    svc = service or ManagementService(
        get_read_store=_store_getter,
        utc_now=_now,
        ops_read_model_entry_fn=ops_read_model_entry_fn,
    )

    # -----------------------------------------------------------------------
    # 1. Shell Summary
    # -----------------------------------------------------------------------
    @router.get("/bff/management/shell-summary")
    def bff_management_shell_summary(
        authorization: Optional[str] = Header(default=None),
        pantheon_session: Optional[str] = Cookie(default=None),
        x_mfa_token: Optional[str] = Header(default=None, alias="X-MFA-Token"),
    ) -> Dict[str, Any]:
        """Cheap management shell summary for first-mount badges and session chrome."""
        identity = _extract_id(
            authorization,
            mfa_token=x_mfa_token,
            session_cookie=pantheon_session,
        )
        _req_read(identity)
        if _raise_logged_out:
            _raise_logged_out(identity)
        return svc.get_shell_summary(identity)

    # -----------------------------------------------------------------------
    # 2. Operator Home
    # -----------------------------------------------------------------------
    @router.get("/api/v1/operator/home")
    def get_operator_home(
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """Overview cards and dispatch shortcuts for operator home dashboard."""
        identity = _extract_id(authorization)
        _req_read(identity)
        snap = _now()
        with _bounded_sync_read():
            return svc.get_operator_home(snapshot_at=snap)

    # -----------------------------------------------------------------------
    # 3. Management Cockpit Aggregate
    # -----------------------------------------------------------------------
    @router.get("/bff/management/cockpit")
    @json_read_response
    async def bff_management_cockpit(
        view: Optional[Literal["overview"]] = Query(default=None),
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF-B3-001: Pantheon Management cockpit aggregate."""
        identity = _extract_id(authorization)
        _req_read(identity)
        snap = _now()

        def _resolve_cockpit_composer() -> Callable[..., Any]:
            # Prefer whatever composer this router was actually wired with
            # (an explicit `build_cockpit_payload`, or the `svc` bound to
            # this call's own injected read/command stores) over reaching
            # into the `main` module singleton. main.py's production
            # composition root always passes `build_cockpit_payload`
            # explicitly (core/app_factory.py), so this order is a no-op
            # there; it only matters for a standalone app (e.g. a test
            # harness composing routers directly from the factories) that
            # never touches `main.py`'s globals -- for that caller, falling
            # through to `main._build_management_cockpit_payload` whenever
            # `main` happens to be imported elsewhere in the process would
            # silently swap in the real production read/command stores in
            # place of the caller's own injected test doubles.
            if build_cockpit_payload is not None:
                return build_cockpit_payload
            return svc.get_management_cockpit

        cockpit_composer = _resolve_cockpit_composer()
        completed_sections: Dict[str, Any] = {}
        composer_kwargs: Dict[str, Any] = {"snapshot_at": snap}
        # Keep injected legacy composers compatible; production forwards kwargs
        # to ManagementService, which records per-request completed sections.
        params = inspect.signature(cockpit_composer).parameters
        accepts_any = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if view == "overview":
            # The overview is served from the tenant read model: the caller was
            # checked above (read role) and the tenant is verified here; the
            # stored copy is keyed by verified tenant and exact role set. No
            # section is composed on this path and no response deadline applies.
            composer_kwargs["view"] = view
            if "read_model_key" in params or accepts_any:
                composer_kwargs["read_model_key"] = cockpit_key(
                    _extract_tenant_id(identity, tenant_payload_fn, requested_tenant=(x_tenant_id or "").strip() or None),
                    getattr(identity, "roles", ()), "overview",
                )
            return await asyncio.to_thread(cockpit_composer, **composer_kwargs)
        if "completed_sections" in params or accepts_any:
            composer_kwargs["completed_sections"] = completed_sections

        if run_management_read is not None:
            try:
                return await run_management_read(
                    cockpit_composer,
                    timeout_seconds=_get_management_cockpit_read_timeout(),
                    **composer_kwargs,
                )
            except Exception as exc:
                from ..personas.routes.common import ManagementReadSaturated, ManagementReadTimeout
                if isinstance(exc, (ManagementReadTimeout, TimeoutError)):
                    reason = "read_timeout"
                elif isinstance(exc, ManagementReadSaturated):
                    reason = "read_capacity_saturated"
                else:
                    reason = "read_error"
                    logging.getLogger(__name__).warning("bff.management_cockpit composer failed: %s", type(exc).__name__)
                return svc.get_management_cockpit_degraded_payload(
                    snapshot_at=snap, reason=reason, completed_sections=dict(completed_sections),
                )
        return await asyncio.to_thread(cockpit_composer, **composer_kwargs)

    # -----------------------------------------------------------------------
    # 4. Trading Pulse
    # -----------------------------------------------------------------------
    @router.get("/bff/management/trading-pulse")
    @json_read_response
    def bff_management_trading_pulse(
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF-B3-004: Management Trading Pulse card aggregate."""
        identity = _extract_id(authorization)
        _req_read(identity)
        snap = _now()
        return svc.get_trading_pulse(snapshot_at=snap)

    # -----------------------------------------------------------------------
    # 5. Trading Pulse Rankings
    # -----------------------------------------------------------------------
    @router.get("/bff/management/trading-pulse/rankings")
    @json_read_response
    def bff_management_trading_pulse_rankings(
        limit: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF-B3-004: Management Trading Pulse ranking blocks."""
        identity = _extract_id(authorization)
        _req_read(identity)
        snap = _now()
        return svc.get_trading_pulse_rankings(limit=limit, snapshot_at=snap)

    # -----------------------------------------------------------------------
    # 7. Operator Health Status
    # -----------------------------------------------------------------------
    @router.get("/api/v1/operator/health-status")
    def get_operator_health_status(
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: Grouped control plane health status and secondary control path."""
        identity = _extract_id(authorization)
        _req_read(identity)
        snap = _now()
        with _bounded_sync_read():
            return svc.get_operator_health_status(snapshot_at=snap)

    # -----------------------------------------------------------------------
    # 8. Loop Throughput
    # -----------------------------------------------------------------------
    @router.get("/bff/management/loop-throughput")
    def bff_management_loop_throughput(
        status: Optional[str] = Query(default=None),
        runtime_id: Optional[str] = Query(default=None),
        loop_type: Optional[str] = Query(default=None),
        window_minutes: int = Query(default=60, ge=5, le=1440),
        page_token: Optional[str] = Query(default=None),
        page_size: int = Query(default=50, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: read-only loop execution throughput & metrics."""
        identity = _extract_id(authorization)
        _req_read(identity)
        return svc.get_loop_throughput(
            status=status,
            runtime_id=runtime_id,
            loop_type=loop_type,
            window_minutes=window_minutes,
            page_token=page_token,
            page_size=page_size,
        )

    # -----------------------------------------------------------------------
    # 9. Risk Radar
    # -----------------------------------------------------------------------
    @router.get("/bff/management/risk-radar")
    def bff_management_risk_radar(
        persona_id: Optional[str] = Query(default=None),
        strategy_id: Optional[str] = Query(default=None),
        capital_pool_id: Optional[str] = Query(default=None),
        risk_state: Optional[str] = Query(default=None),
        page_token: Optional[str] = Query(default=None),
        page_size: int = Query(default=50, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: read-only cross-persona and strategy risk indicators."""
        identity = _extract_id(authorization)
        _req_read(identity)
        tenant_id = _extract_tenant_id(identity, tenant_payload_fn)
        return svc.get_risk_radar(
            persona_id=persona_id,
            strategy_id=strategy_id,
            capital_pool_id=capital_pool_id,
            risk_state=risk_state,
            page_token=page_token,
            page_size=page_size,
            tenant_id=tenant_id,
        )

    # -----------------------------------------------------------------------
    # 10. Incident Timeline
    # -----------------------------------------------------------------------
    @router.get("/bff/management/incident-timeline")
    def bff_management_incident_timeline(
        status: Optional[str] = Query(default=None),
        severity: Optional[str] = Query(default=None),
        capital_pool_id: Optional[str] = Query(default=None),
        affected_pool_id: Optional[str] = Query(default=None),
        runtime_id: Optional[str] = Query(default=None),
        sort_order: Optional[str] = Query(default=None),
        page_token: Optional[str] = Query(default=None),
        page_size: int = Query(default=50, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: read-only Management Console incident chronology."""
        identity = _extract_id(authorization)
        _req_read(identity)
        return svc.get_incident_timeline(
            status=status,
            severity=severity,
            capital_pool_id=capital_pool_id,
            affected_pool_id=affected_pool_id,
            runtime_id=runtime_id,
            sort_order=sort_order,
            page_token=page_token,
            page_size=page_size,
        )

    # -----------------------------------------------------------------------
    # 11. Human Review Inbox
    # -----------------------------------------------------------------------
    @router.get("/bff/management/human-inbox")
    async def bff_management_human_inbox(
        source_type: Optional[str] = Query(default=None),
        status: Optional[str] = Query(default=None),
        priority: Optional[str] = Query(default=None),
        page_token: Optional[str] = Query(default=None),
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: compose human-action inbox rows from governed human-review sources."""
        identity = _extract_id(authorization)
        _req_read(identity)
        snap = _now()
        if run_management_read is not None:
            completed_contributors: Dict[str, Any] = {}
            try:
                return await run_management_read(
                    svc.get_human_inbox,
                    timeout_seconds=_get_human_inbox_read_timeout(),
                    source_type=source_type,
                    status=status,
                    priority=priority,
                    page_token=page_token,
                    page_size=page_size,
                    identity=identity,
                    completed_contributors=completed_contributors,
                )
            except Exception as exc:
                from ..personas.routes.common import ManagementReadSaturated, ManagementReadTimeout
                if isinstance(exc, ManagementReadTimeout):
                    reason = "read_timeout"
                elif isinstance(exc, ManagementReadSaturated):
                    reason = "read_capacity_saturated"
                else:
                    reason = "read_error"
                    logging.getLogger(__name__).warning("bff.management_human_inbox read failed: %s", type(exc).__name__)
                return svc.get_human_inbox_degraded_payload(
                    page_size=page_size,
                    snapshot_at=snap,
                    reason=reason,
                    completed_contributors=dict(completed_contributors),
                    source_type=source_type,
                    status=status,
                    priority=priority,
                    page_token=page_token,
                )
        return svc.get_human_inbox(
            source_type=source_type,
            status=status,
            priority=priority,
            page_token=page_token,
            page_size=page_size,
            identity=identity,
        )

    # -----------------------------------------------------------------------
    # 12. Human Review Inbox Detail
    # -----------------------------------------------------------------------
    @router.get("/bff/management/human-inbox/{item_id}")
    def bff_management_human_inbox_detail(
        item_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: detail for one composed human-action inbox row."""
        identity = _extract_id(authorization)
        _req_read(identity)
        detail, failures = svc.get_human_inbox_detail_result(item_id, identity=identity)
        if detail is not None:
            return detail
        if failures:
            raise _err(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "Human inbox detail could not be resolved from a partial aggregate",
                "One or more Human Inbox contributors timed out or failed; retry before treating the item as absent.",
                precondition_failed="human_inbox_partial_read",
                suggestion="Retry the Human Inbox detail after the degraded contributor recovers.",
            )
        raise _err(
            404,
            ErrorCode.RESOURCE_NOT_FOUND,
            "Human inbox item not found",
            f"Human inbox item '{item_id}' does not exist",
        )

    # -----------------------------------------------------------------------
    # 13. HIQ Backlog
    # -----------------------------------------------------------------------
    @router.get("/bff/management/hiq-backlog")
    def bff_management_hiq_backlog(
        source_type: Optional[str] = Query(default=None),
        status: Optional[str] = Query(default=None),
        kind: Optional[str] = Query(default=None),
        priority: Optional[str] = Query(default=None),
        q: str = Query(default=""),
        page_token: Optional[str] = Query(default=None),
        page_size: int = Query(default=50, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: read-only HIQ backlog aggregate for incident and approval review."""
        identity = _extract_id(authorization)
        _req_read(identity)
        return svc.get_hiq_backlog(
            source_type=source_type,
            status=status,
            kind=kind,
            priority=priority,
            q=q,
            page_token=page_token,
            page_size=page_size,
            identity=identity,
        )

    # -----------------------------------------------------------------------
    # 15. Evidence Explorer
    # -----------------------------------------------------------------------
    @router.get("/bff/management/evidence")
    async def bff_management_evidence(
        ref_id: Optional[str] = Query(default=None),
        linked_entity_type: Optional[str] = Query(default=None),
        linked_entity_ref: Optional[str] = Query(default=None),
        link_type: Optional[str] = Query(default=None),
        credibility_tier: Optional[str] = Query(default=None),
        verified: Optional[bool] = Query(default=None),
        page_token: Optional[str] = Query(default=None),
        page_size: int = Query(default=20, ge=1, le=100),
        scope: Optional[str] = Query(default=None),
        cited_source: Optional[Literal["research_demands"]] = Query(default=None),
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: adapt knowledge evidence refs into the Management Evidence Explorer.

        ``scope=cited`` lists only references that decisions, meetings,
        approvals and research cite; without ``scope`` (or ``ingested``) the
        answer is the ingested list. A ``ref_id`` lookup resolves an ingested
        item in every scope. For cited lists, ``cited_source=research_demands``
        selects demand citations before the reference cap and pagination.
        """
        identity = _extract_id(authorization)
        _req_read(identity)
        snap = _now()
        clean_scope = str(scope or "").strip().lower() or None
        if clean_scope is not None and clean_scope not in _CITED_EVIDENCE_SCOPES:
            raise _err(
                400,
                ErrorCode.VALIDATION_FAILED,
                "Invalid scope",
                f"scope must be one of {sorted(_CITED_EVIDENCE_SCOPES)}",
                precondition_failed="scope",
            )
        cited_list = clean_scope == "cited" and not str(ref_id or "").strip()
        if cited_source is not None and not cited_list:
            raise _err(
                400, ErrorCode.VALIDATION_FAILED, "Invalid cited_source",
                "cited_source requires scope=cited without ref_id",
                precondition_failed="cited_source",
            )
        if cited_list:
            from . import cited_evidence

            tenant_id = _extract_tenant_id(identity, tenant_payload_fn, requested_tenant=x_tenant_id)
            is_operator, caller_user_id = _cited_caller(identity)

            def _do_cited():
                token = cited_evidence.cited_source.set(cited_source)
                try:
                    return svc.get_cited_evidence(
                        identity=identity,
                        tenant_id=tenant_id,
                        is_operator=is_operator,
                        caller_user_id=caller_user_id,
                        page_token=page_token,
                        page_size=page_size,
                    )
                finally:
                    cited_evidence.cited_source.reset(token)

            timeout = _get_cited_evidence_read_timeout()
            if run_management_read is not None:
                try:
                    return await run_management_read(_do_cited, timeout_seconds=timeout)
                except Exception as e:
                    exc_name = type(e).__name__
                    reason = {
                        "ManagementReadTimeout": "read_timeout",
                        "ManagementReadSaturated": "read_capacity_saturated",
                    }.get(exc_name, "read_error")
                    if reason == "read_error":
                        logging.getLogger(__name__).warning("bff.management_evidence cited read failed: %s", exc_name)
                    return svc.get_evidence_degraded_payload(page_size=page_size, snapshot_at=snap, reason=reason)

            from starlette.concurrency import run_in_threadpool

            def _bounded_cited():
                token = management_read_deadline.set(time.monotonic() + timeout)
                try:
                    return _do_cited()
                finally:
                    management_read_deadline.reset(token)

            ctx = contextvars.copy_context()
            return await run_in_threadpool(ctx.run, _bounded_cited)

        def _resolve_evidence_reader():
            # See _resolve_cockpit_composer's comment above: prefer the
            # composer this router was actually wired with over reaching
            # into the `main` module singleton, so a standalone app that
            # never touches main.py's globals does not silently swap in
            # main.py's real production read/command stores in place of
            # its own injected test doubles.
            if build_evidence_payload is not None:
                return build_evidence_payload
            return svc.get_evidence

        evidence_reader = _resolve_evidence_reader()

        def _do_read():
            return evidence_reader(
                ref_id=ref_id,
                linked_entity_type=linked_entity_type,
                linked_entity_ref=linked_entity_ref,
                link_type=link_type,
                credibility_tier=credibility_tier,
                verified=verified,
                page_token=page_token,
                page_size=page_size,
                identity=identity,
            )

        if run_management_read is not None:
            try:
                return await run_management_read(
                    _do_read,
                    timeout_seconds=_get_management_evidence_read_timeout(),
                )
            except Exception as e:
                if type(e).__name__ == "ManagementValidationError" or isinstance(e, ValueError):
                    field = getattr(e, "field", None)
                    reason = getattr(e, "reason", str(e))
                    status_code = getattr(e, "status_code", 400)
                    raise _err(
                        status_code,
                        ErrorCode.VALIDATION_FAILED,
                        str(e),
                        reason,
                        precondition_failed=field,
                    )
                exc_name = type(e).__name__
                if exc_name == "ManagementReadTimeout":
                    reason = "read_timeout"
                elif exc_name == "ManagementReadSaturated":
                    reason = "read_capacity_saturated"
                else:
                    reason = "read_error"
                    logging.getLogger(__name__).warning("bff.management_evidence read failed: %s", exc_name)
                return svc.get_evidence_degraded_payload(
                    page_size=page_size,
                    snapshot_at=snap,
                    reason=reason,
                )

        try:
            return _do_read()
        except Exception as e:
            if type(e).__name__ == "ManagementValidationError" or isinstance(e, ValueError):
                field = getattr(e, "field", None)
                reason = getattr(e, "reason", str(e))
                status_code = getattr(e, "status_code", 400)
                raise _err(
                    status_code,
                    ErrorCode.VALIDATION_FAILED,
                    str(e),
                    reason,
                    precondition_failed=field,
                )
            raise

    @router.get("/bff/management/evidence/{ref_id}")
    async def bff_management_evidence_detail(
        ref_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: one evidence item, read through the owner item route."""
        identity = _extract_id(authorization)
        _req_read(identity)
        snap = _now()

        def _do_read():
            return svc.get_evidence_item(ref_id, identity=identity)

        if run_management_read is not None:
            try:
                result = await run_management_read(
                    _do_read,
                    timeout_seconds=_get_management_evidence_read_timeout(),
                )
            except Exception as e:
                exc_name = type(e).__name__
                if exc_name == "ManagementReadTimeout":
                    reason = "read_timeout"
                elif exc_name == "ManagementReadSaturated":
                    reason = "read_capacity_saturated"
                else:
                    reason = "read_error"
                    logging.getLogger(__name__).warning("bff.management_evidence_detail read failed: %s", exc_name)
                return svc.evidence_detail_unavailable_payload(ref_id, snapshot_at=snap, reason=reason)
        else:
            result = _do_read()
        if result is None:
            raise _err(404, ErrorCode.RESOURCE_NOT_FOUND, "Evidence not found", f"No evidence item {ref_id}")
        return result

    # -----------------------------------------------------------------------
    # 16. Operations Read Model
    # -----------------------------------------------------------------------
    operations_kwargs = {}
    if OperationsReadModelEnvelope is not None:
        operations_kwargs["response_model"] = OperationsReadModelEnvelope

    @router.get(
        "/bff/management/operations-read-model/{persona_id}",
        **operations_kwargs,
    )
    def bff_management_operations_read_model(
        persona_id: str,
        period: str = Query(default="latest"),
        authorization: Optional[str] = Header(default=None),
    ) -> Any:
        """MGMT-OPS-001: shared identity/source-confidence read model for one persona."""
        identity = _extract_id(authorization)
        _req_read(identity)
        tenant_id = _extract_tenant_id(identity, tenant_payload_fn)
        res = svc.get_operations_read_model(persona_id=persona_id, period=period, tenant_id=tenant_id)
        if res is None:
            raise _err(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                "Persona not found",
                f"Persona '{persona_id}' does not exist",
            )
        return res

    # -----------------------------------------------------------------------
    # 17. Degraded Control Guidance
    # -----------------------------------------------------------------------
    @router.get("/api/v1/operator/degraded-control-guidance")
    def degraded_control_guidance() -> Response:
        """Return guidance for operators when the BFF is degraded or unavailable."""
        res = svc.get_degraded_control_guidance()
        return JSONResponse(
            status_code=res["status_code"],
            content=res["payload"],
        )

    return router
