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
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Body, Header, Query

from ..auth.policy import require_operator_role as _policy_operator_role
from ..models import ErrorCode
from ..core.owner_reads import remaining_management_read_budget
from ..ports.job_read import JobSourceUnavailableError, sort_jobs_newest_first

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

    def _lookup_job(job_id: str) -> Optional[Dict[str, Any]]:
        read_store = _resolve_read_store()
        try:
            return read_store.get_job_bff(job_id)
        except JobSourceUnavailableError as exc:
            raise bff_error(
                503,
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                f"Job source {exc.source} is unavailable",
                exc.message,
            ) from exc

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
    ) -> Dict[str, Any]:
        """BFF: job list using narrow port read_store.list_jobs_bff."""
        identity = extract_identity(authorization)
        require_read_role(identity)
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
        }
        try:
            accepted = inspect.signature(read_store.list_jobs_bff).parameters
            if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in accepted.values()):
                kwargs = {k: v for k, v in kwargs.items() if k in accepted}
        except (TypeError, ValueError):
            pass
        raw_jobs = list(read_store.list_jobs_bff(**kwargs) or [])
        jobs = raw_jobs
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

    @router.get("/bff/jobs/{job_id}")
    def get_job(
        job_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: job detail using narrow port read_store.get_job_bff."""
        identity = extract_identity(authorization)
        require_read_role(identity)
        snapshot_at = utc_now()
        job = _lookup_job(job_id)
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

    @router.get("/bff/jobs/{job_id}/logs")
    def get_job_logs(
        job_id: str,
        authorization: Optional[str] = Header(default=None),
    ) -> Dict[str, Any]:
        """BFF: job logs using narrow port read_store.get_job_logs_bff."""
        identity = extract_identity(authorization)
        require_read_role(identity)
        read_store = _resolve_read_store()
        snapshot_at = utc_now()
        job = _lookup_job(job_id)
        if not job:
            raise bff_error(
                404, ErrorCode.RESOURCE_NOT_FOUND,
                "Job not found",
                f"Job {job_id} does not exist",
            )
        logs = (
            job.get("logs")
            if isinstance(job, dict) and "logs" in job
            else (
                read_store.get_job_logs_bff(job_id)
                if hasattr(read_store, "get_job_logs_bff")
                else []
            )
        )
        return {
            "job_id": job_id,
            "status": job.get("status") if isinstance(job, dict) else "unknown",
            "logs": logs,
            "data": logs,
            "meta": _owner_job_meta("job_logs", job, snapshot_at),
        }

    @router.post("/bff/jobs/{job_id}/actions/{action_id}", status_code=202)
    def job_action(
        job_id: str,
        action_id: str,
        payload: Dict[str, Any] = Body(default_factory=dict),
        authorization: Optional[str] = Header(default=None),
        idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ):
        """BFF: job action."""
        identity = extract_identity(authorization)
        (require_operator_role or _policy_operator_role)(identity)
        reject_body_idempotency_key(payload)
        resolved_key = resolve_final_idempotency_key(idempotency_key)
        job = _lookup_job(job_id)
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

    return router
