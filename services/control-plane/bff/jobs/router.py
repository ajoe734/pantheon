"""Jobs canonical router.

ACG-01-002 (docs/04/pantheon_architecture_cleanup_gap_2026-08-27): moves the
four ``/bff/jobs*`` handlers out of main.py into their own owner module with
explicit narrow dependency ports, matching the pattern already established
by evolution/router.py and research/router.py. No router imports main as
bff_main, inspects main.__dict__, or uses globals()/dynamic-proxy forwarding.

Under OVERLAY-RETIRE-001, in-memory job overlays have been retired and deleted;
all job reads resolve directly through the canonical read store.

BFF-RESEARCH-JOBS-OWNER-BINDING-CORRECTIVE-001: ``read_store.get_job_bff``/
``list_jobs_bff`` now resolve through the typed ``JobReadPort`` composition
across the six qualified job sources (see ``ports/job_read.py`` and
``docs/operations/bff-upstream-v2-20260911/decisions/research-jobs.md``).
``ResearchTicket`` records are never returned as jobs. A source that is
unreachable/unconfigured for a specific ``job_id`` raises
``JobSourceUnavailableError``, which this router maps to HTTP 503 rather than
a false 404.
"""
from __future__ import annotations

import inspect
import os
from typing import Any, Callable, Dict, Mapping, Optional

from fastapi import APIRouter, Body, Header, Query

from ..auth.policy import (
    TENANT_ALLOWED_CLAIM_PATHS,
    identity_claim_strings,
    require_operator_role as _policy_operator_role,
)
from ..command_adapters.base import ActionUnavailableError, bound_tenant
from ..models import ErrorCode
from ..core.owner_reads import (
    authorization as _owner_authorization,
    remaining_management_read_budget,
    selected_tenant as _owner_selected_tenant,
)
from ..ports.job_read import (
    JobSourceUnavailableError,
    SHARED_MARKET_DATA_JOB_SOURCES,
    TENANT_OWNED_JOB_PREFIXES,
    TENANT_OWNED_JOB_SOURCES,
    TENANT_SCOPE_SHARED_MARKET_DATA,
    TENANT_SCOPE_TENANT,
    extract_job_record_tenant,
    job_record_allowed_for_tenant,
    sort_jobs_newest_first,
)

# Whole-list deadline for GET /bff/jobs (BFF-JOBS-LIST-BOUNDED-OWNER-READ-20261127).
# Each owner GET is capped by PANTHEON_BFF_SERVICE_TIMEOUT_SECONDS (2.0 s), and
# the first BFF pages need one owner page per bounded source, so 5 s covers a
# slow first owner page plus one follow-up page while a stalled source is
# reported as ``timeout`` instead of holding the crawl's page render (hosted
# reads took 10-18 s before this change).
_JOBS_LIST_DEADLINE_DEFAULT_SECONDS = 5.0


def _jobs_list_deadline_seconds() -> float:
    raw = os.getenv("PANTHEON_BFF_JOBS_LIST_DEADLINE_SECONDS", "").strip()
    try:
        value = max(float(raw), 0.1) if raw else _JOBS_LIST_DEADLINE_DEFAULT_SECONDS
    except ValueError:
        value = _JOBS_LIST_DEADLINE_DEFAULT_SECONDS
    remaining = remaining_management_read_budget()
    return value if remaining is None else max(0.1, min(value, remaining))


def _page_offset(page_token: Optional[str]) -> int:
    try:
        return max(int(page_token), 0) if page_token else 0
    except (TypeError, ValueError):
        return 0

JobOverlay = Callable[[], Dict[str, Dict[str, Any]]]
SubmitJobAction = Callable[[str, str, str, Any, Dict[str, Any]], Dict[str, Any]]


def create_jobs_router(
    *,
    read_surface: Optional[Any] = None,
    get_read_store: Optional[Callable[[], Any]] = None,
    extract_identity: Callable[[Optional[str]], Any],
    require_read_role: Callable[[Any], None],
    require_operator_role: Optional[Callable[[Any], None]] = None,
    bff_error: Callable[..., Exception],
    utc_now: Callable[[], str],
    page_slice: Callable[..., Any],
    read_surface_meta: Callable[..., Dict[str, Any]],
    dataset_surface_status: Callable[..., Dict[str, Any]],
    raise_if_read_surface_unavailable: Callable[..., None],
    get_job_overlay: Optional[JobOverlay] = None,
    reject_body_idempotency_key: Callable[[Dict[str, Any]], None],
    resolve_final_idempotency_key: Callable[[Optional[str]], str],
    submit_job_action: SubmitJobAction,
) -> APIRouter:
    """Build the canonical Jobs router. Mount with ``app.include_router(...)``."""
    if get_job_overlay is not None:
        raise AttributeError("get_job_overlay is retired; process-local state overlays are deleted")

    router = APIRouter()

    def _resolve_read_store() -> Any:
        if read_surface is not None:
            return read_surface() if callable(read_surface) else read_surface
        if get_read_store is not None:
            return get_read_store()
        raise RuntimeError("Neither read_surface nor get_read_store was configured.")

    def _resolve_router_caller_tenant(
        identity: Any,
        authorization_header: Optional[str],
        x_tenant_id: Optional[str],
    ) -> Optional[str]:
        if identity is None:
            return None
        auth = (authorization_header or _owner_authorization.get() or "").strip()
        raw_token = auth.removeprefix("Bearer ").strip() if auth.lower().startswith("bearer ") else auth
        req_tid = str(x_tenant_id or _owner_selected_tenant.get() or "").strip() or None
        token_kind = str(getattr(identity, "token_kind", "") or "").strip().lower()
        has_tenant_claims = bool(identity_claim_strings(identity, TENANT_ALLOWED_CLAIM_PATHS))
        if (
            token_kind in ("jwt", "cookie", "structured")
            or raw_token.count(".") == 2
            or req_tid is not None
            or has_tenant_claims
        ):
            try:
                return bound_tenant({}, tenant_id=req_tid, auth_token=raw_token or None)
            except ActionUnavailableError as exc:
                raise bff_error(
                    exc.downstream_status,
                    ErrorCode.FORBIDDEN,
                    "Tenant access denied",
                    exc.message,
                ) from exc
        return None

    def _job_tenant_scope(job: Mapping[str, Any], job_id: Optional[str] = None) -> Optional[str]:
        source = str(job.get("source") or job.get("job_type") or "").strip()
        jid = str(job_id or job.get("job_id") or job.get("id") or "").strip()
        if source in SHARED_MARKET_DATA_JOB_SOURCES or jid.startswith("job-ingest-"):
            return TENANT_SCOPE_SHARED_MARKET_DATA
        if source in TENANT_OWNED_JOB_SOURCES or any(jid.startswith(p) for p in TENANT_OWNED_JOB_PREFIXES):
            return TENANT_SCOPE_TENANT
        return None

    def _router_job_allowed(
        job: Mapping[str, Any],
        caller_tenant: Optional[str],
        *,
        job_id: Optional[str] = None,
    ) -> bool:
        scope = _job_tenant_scope(job, job_id=job_id)
        if scope is not None:
            return job_record_allowed_for_tenant(
                job,
                tenant_scope=scope,
                caller_tenant=caller_tenant,
            )
        rec_tenant, conflict = extract_job_record_tenant(job)
        if conflict:
            return False
        if rec_tenant is not None:
            return bool(caller_tenant) and caller_tenant != "*" and rec_tenant == caller_tenant
        return True

    def _lookup_job(job_id: str, caller_tenant: Optional[str] = None) -> Optional[Dict[str, Any]]:
        read_store = _resolve_read_store()
        kwargs: Dict[str, Any] = {}
        try:
            accepted = inspect.signature(read_store.get_job_bff).parameters
            if "caller_tenant" in accepted or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in accepted.values()
            ):
                kwargs["caller_tenant"] = caller_tenant
        except (TypeError, ValueError):
            pass
        try:
            job = read_store.get_job_bff(job_id, **kwargs)
        except ActionUnavailableError as exc:
            raise bff_error(
                exc.downstream_status,
                ErrorCode.FORBIDDEN,
                "Tenant access denied",
                exc.message,
            ) from exc
        except JobSourceUnavailableError as exc:
            raise bff_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                f"Job source {exc.source} is unavailable",
                exc.message,
            ) from exc
        if job is None:
            return None
        if isinstance(job, Mapping) and not _router_job_allowed(job, caller_tenant, job_id=job_id):
            return None
        return job

    def _owner_job_meta(surface_key: str, job: Dict[str, Any], snapshot_at: str) -> Dict[str, Any]:
        owner_source = str(job.get("source") or "").strip() if isinstance(job, dict) else ""
        has_data = bool(job) and owner_source not in {"missing", "unavailable"}
        surface: Optional[Dict[str, Any]] = None
        if owner_source:
            surface = dataset_surface_status(
                "jobs", read_store=_resolve_read_store(), snapshot_at=snapshot_at,
                source=owner_source, has_data=has_data,
            )
            if isinstance(surface, dict) and "source" not in surface:
                surface = {**surface, "source": owner_source}
        return read_surface_meta("jobs", surface_key, snapshot_at=snapshot_at, surface=surface, has_data=has_data)

    def _owner_job_list_meta(
        diagnostics: Dict[str, Any],
        snapshot_at: str,
        total: int,
    ) -> Dict[str, Any]:
        healthy_sources = [
            s for s in (diagnostics.get("healthy_sources") or []) if isinstance(s, str) and s.strip()
        ]
        degraded_sources = dict(diagnostics.get("degraded_sources") or {})
        has_data = bool(healthy_sources)
        owner_source = (
            healthy_sources[0]
            if len(healthy_sources) == 1
            else ("bff_composed" if healthy_sources else "unavailable")
        )
        diag_text = ", ".join(f"{k}={v}" for k, v in degraded_sources.items())
        degraded_msg = f"Partial job source degradation ({diag_text})." if diag_text else None
        unavail_msg = f"All job sources unavailable ({diag_text})." if diag_text else None
        surface = dataset_surface_status(
            "jobs", read_store=_resolve_read_store(), snapshot_at=snapshot_at,
            source=owner_source, has_data=has_data, missing_message=unavail_msg,
        )
        if isinstance(surface, dict):
            if "source" not in surface:
                surface = {**surface, "source": owner_source}
            if degraded_sources:
                surface = {**surface, "degraded_sources": degraded_sources}
                if has_data:
                    surface["status"] = "degraded"
                    if degraded_msg:
                        surface["message"] = degraded_msg
                elif unavail_msg:
                    surface["message"] = unavail_msg
        return read_surface_meta(
            "jobs", "job_list", snapshot_at=snapshot_at, total=total,
            surface=surface, has_data=has_data,
            degraded_reason=degraded_msg, unavailable_reason=unavail_msg,
        )

    @router.get("/bff/jobs")
    def list_jobs(
        status: Optional[str] = None,
        job_type: Optional[str] = None,
        page_token: Optional[str] = None,
        page_size: int = Query(default=20, ge=1, le=200),
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id"),
    ) -> Dict[str, Any]:
        """BFF: job list using narrow port read_store.list_jobs_bff."""
        auth_ctx = (
            _owner_authorization.set(authorization)
            if _owner_authorization.get() is None and authorization is not None
            else None
        )
        tenant_ctx = (
            _owner_selected_tenant.set(x_tenant_id)
            if _owner_selected_tenant.get() is None and x_tenant_id is not None
            else None
        )
        try:
            identity = extract_identity(authorization)
            require_read_role(identity)
            caller_tenant = _resolve_router_caller_tenant(identity, authorization, x_tenant_id)
            read_store = _resolve_read_store()
            snapshot_at = utc_now()
            diagnostics: Dict[str, Any] = {}
            # Validate the token before any owner read (page_slice owns its format).
            page_slice([], page_token, page_size)
            offset = _page_offset(page_token)
            # Bounded owners are read only as deep as this page needs; the newest
            # (offset + page_size) rows of every source contain this page exactly.
            kwargs: Dict[str, Any] = {
                "status": status,
                "job_type": job_type,
                "diagnostics": diagnostics,
                "limit": offset + page_size,
                "deadline_seconds": _jobs_list_deadline_seconds(),
                "caller_tenant": caller_tenant,
            }
            try:
                accepted = inspect.signature(read_store.list_jobs_bff).parameters
                if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in accepted.values()):
                    kwargs = {k: v for k, v in kwargs.items() if k in accepted}
            except (TypeError, ValueError):
                pass
            try:
                raw_jobs = list(read_store.list_jobs_bff(**kwargs) or [])
            except ActionUnavailableError as exc:
                raise bff_error(
                    exc.downstream_status,
                    ErrorCode.FORBIDDEN,
                    "Tenant access denied",
                    exc.message,
                ) from exc
            jobs = [
                j
                for j in raw_jobs
                if isinstance(j, dict) and _router_job_allowed(j, caller_tenant)
            ]
            if status:
                jobs = [j for j in jobs if j.get("status") == status]
            if job_type:
                jobs = [j for j in jobs if j.get("job_type") == job_type]
            jobs = sort_jobs_newest_first(jobs)
            reported_total = diagnostics.get("total")
            if (
                isinstance(reported_total, int)
                and not isinstance(reported_total, bool)
                and len(jobs) == len(raw_jobs)
            ):
                # Owner totals (bounded sources) plus counted rows (unbounded sources).
                total = max(reported_total, len(jobs))
            else:
                total = len(jobs)
            page_items, _ = page_slice(jobs, page_token, page_size)
            next_page_token = str(offset + page_size) if offset + page_size < total else None
            # Compact rows: the heavy ``detail`` payload is served only by
            # GET /bff/jobs/{job_id}. Sorting above still used detail timestamps.
            page_items = [
                {k: v for k, v in j.items() if k != "detail"} if isinstance(j, dict) else j
                for j in page_items
            ]
            return {
                "items": page_items,
                "data": page_items,
                "page_info": {"next_page_token": next_page_token, "total": total},
                "meta": _owner_job_list_meta(diagnostics, snapshot_at, total),
            }
        finally:
            if tenant_ctx is not None:
                _owner_selected_tenant.reset(tenant_ctx)
            if auth_ctx is not None:
                _owner_authorization.reset(auth_ctx)

    @router.get("/bff/jobs/{job_id}")
    def get_job(
        job_id: str,
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id"),
    ) -> Dict[str, Any]:
        """BFF: job detail using narrow port read_store.get_job_bff."""
        auth_ctx = (
            _owner_authorization.set(authorization)
            if _owner_authorization.get() is None and authorization is not None
            else None
        )
        tenant_ctx = (
            _owner_selected_tenant.set(x_tenant_id)
            if _owner_selected_tenant.get() is None and x_tenant_id is not None
            else None
        )
        try:
            identity = extract_identity(authorization)
            require_read_role(identity)
            caller_tenant = _resolve_router_caller_tenant(identity, authorization, x_tenant_id)
            snapshot_at = utc_now()
            job = _lookup_job(job_id, caller_tenant=caller_tenant)
            if not job:
                raise bff_error(
                    404, ErrorCode.RESOURCE_NOT_FOUND,
                    "Job not found",
                    f"Job {job_id} does not exist",
                )
            return {
                "data": job,
                "meta": _owner_job_meta("job_detail", job, snapshot_at),
            }
        finally:
            if tenant_ctx is not None:
                _owner_selected_tenant.reset(tenant_ctx)
            if auth_ctx is not None:
                _owner_authorization.reset(auth_ctx)

    @router.get("/bff/jobs/{job_id}/logs")
    def get_job_logs(
        job_id: str,
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id"),
    ) -> Dict[str, Any]:
        """BFF: job logs using narrow port read_store.get_job_logs_bff."""
        auth_ctx = (
            _owner_authorization.set(authorization)
            if _owner_authorization.get() is None and authorization is not None
            else None
        )
        tenant_ctx = (
            _owner_selected_tenant.set(x_tenant_id)
            if _owner_selected_tenant.get() is None and x_tenant_id is not None
            else None
        )
        try:
            identity = extract_identity(authorization)
            require_read_role(identity)
            caller_tenant = _resolve_router_caller_tenant(identity, authorization, x_tenant_id)
            read_store = _resolve_read_store()
            snapshot_at = utc_now()
            job = _lookup_job(job_id, caller_tenant=caller_tenant)
            if not job:
                raise bff_error(
                    404, ErrorCode.RESOURCE_NOT_FOUND,
                    "Job not found",
                    f"Job {job_id} does not exist",
                )
            if isinstance(job, dict) and "logs" in job:
                logs = job.get("logs")
            elif hasattr(read_store, "get_job_logs_bff"):
                log_kwargs: Dict[str, Any] = {}
                try:
                    accepted = inspect.signature(read_store.get_job_logs_bff).parameters
                    if "caller_tenant" in accepted or any(
                        p.kind is inspect.Parameter.VAR_KEYWORD for p in accepted.values()
                    ):
                        log_kwargs["caller_tenant"] = caller_tenant
                except (TypeError, ValueError):
                    pass
                logs = read_store.get_job_logs_bff(job_id, **log_kwargs)
            else:
                logs = []
            return {
                "job_id": job_id,
                "status": job.get("status") if isinstance(job, dict) else "unknown",
                "logs": logs,
                "data": logs,
                "meta": _owner_job_meta("job_logs", job, snapshot_at),
            }
        finally:
            if tenant_ctx is not None:
                _owner_selected_tenant.reset(tenant_ctx)
            if auth_ctx is not None:
                _owner_authorization.reset(auth_ctx)

    @router.post("/bff/jobs/{job_id}/actions/{action_id}", status_code=202)
    def job_action(
        job_id: str,
        action_id: str,
        payload: Dict[str, Any] = Body(default_factory=dict),
        authorization: Optional[str] = Header(default=None),
        x_tenant_id: Optional[str] = Header(default=None, alias="X-Tenant-Id"),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ):
        """BFF: job action."""
        auth_ctx = (
            _owner_authorization.set(authorization)
            if _owner_authorization.get() is None and authorization is not None
            else None
        )
        tenant_ctx = (
            _owner_selected_tenant.set(x_tenant_id)
            if _owner_selected_tenant.get() is None and x_tenant_id is not None
            else None
        )
        try:
            identity = extract_identity(authorization)
            (require_operator_role or _policy_operator_role)(identity)
            caller_tenant = _resolve_router_caller_tenant(identity, authorization, x_tenant_id)
            reject_body_idempotency_key(payload)
            resolved_key = resolve_final_idempotency_key(idempotency_key)
            job = _lookup_job(job_id, caller_tenant=caller_tenant)
            if not job:
                raise bff_error(
                    404, ErrorCode.RESOURCE_NOT_FOUND,
                    "Job not found",
                    f"Job {job_id} does not exist",
                )
            if action_id.strip().lower() == "retry" and job_id.startswith("job-orchestrator-"):
                if not str(payload.get("reason") or "").strip():
                    raise bff_error(
                        422,
                        ErrorCode.VALIDATION_FAILED,
                        "Retry reason is required",
                        "Provide a non-empty reason to retry a research run.",
                    )
            return submit_job_action(job_id, action_id, resolved_key, identity, payload, authorization=authorization)
        finally:
            if tenant_ctx is not None:
                _owner_selected_tenant.reset(tenant_ctx)
            if auth_ctx is not None:
                _owner_authorization.reset(auth_ctx)

    return router
