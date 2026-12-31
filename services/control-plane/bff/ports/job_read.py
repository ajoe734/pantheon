"""Typed Job read composition port (JobReadPort).

Implements the accepted contract in
``docs/operations/bff-upstream-v2-20260911/decisions/research-jobs.md``: the
Management "Job" is a read-only projection composed across six qualified
domain-owned sources, dispatched by the ``job-<source>-<native_id>`` prefix.
``ResearchTicket``, ``Experiment``, and ``OrchestratorRun`` are distinct
aggregates from ``Job`` and are never returned by this port — the historical
``ReadSurfacePorts.get_job_bff``/``list_jobs_bff`` calling
``get_research_ticket``/``list_research_tickets`` (ticket-as-job masquerade)
is retired by this module.

Each source is called over HTTP using the same calling convention already
used elsewhere in the BFF for talking to these services (plain ``urllib``
JSON requests, base URL resolved from environment variables, see
``services/control-plane/bff/downstream_health_monitor.py`` for the exact env
var names and ``services/control-plane/bff/openclaw_ops_client.py`` /
``services/control-plane/bff/ports/research_knowledge_source.py`` for the
calling pattern). No new HTTP client library or framework is introduced.

Failure handling: a source that is unreachable or unconfigured never
fabricates an empty/fake success. ``list_jobs_bff`` drops that source's
contribution and records it as degraded/unavailable (surfaced via
``get_degraded_sources``); ``get_job_bff``/``get_job_logs_bff`` raise
``JobSourceUnavailableError`` for a job_id whose owning source cannot be
reached so the caller can return HTTP 503, never a silent 404.
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait as _futures_wait
from contextvars import copy_context
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

try:
    from services.control_plane.bff.command_adapters.base import (
        ActionUnavailableError,
        bound_tenant,
        http_request_json_with_headers,
    )
    from services.control_plane.bff.core.owner_reads import authorization, selected_tenant
    from services.control_plane.bff.jobs.projection import (
        calculate_job_allowed_actions,
        project_job as _project_job_canonical,
    )
except (ImportError, ValueError):
    from ..command_adapters.base import (
        ActionUnavailableError,
        bound_tenant,
        http_request_json_with_headers,
    )
    from ..core.owner_reads import authorization, selected_tenant
    from ..jobs.projection import (
        calculate_job_allowed_actions,
        project_job as _project_job_canonical,
    )

log = logging.getLogger(__name__)


class JobSourceUnavailableError(RuntimeError):
    """Raised when the domain owner for a specific job_id cannot be reached.

    Distinguishes "the source is down/unconfigured" (503, retryable) from
    "the source is up and genuinely has no such job" (404).
    """

    def __init__(self, source: str, message: str) -> None:
        super().__init__(message)
        self.source = source
        self.message = message


TENANT_SCOPE_TENANT = "tenant"
TENANT_SCOPE_SHARED_MARKET_DATA = "shared_market_data"

_NESTED_TENANT_CONTAINER_KEYS = ("detail", "run", "job", "parameters", "constraints", "metadata")
_INNER_DETAIL_TENANT_CONTAINER_KEYS = ("run", "job", "parameters", "constraints", "metadata")


def _collect_record_tenant_stamps(mapping: Mapping[str, Any], stamps: set[str]) -> bool:
    """Collect ``tenant_id`` / ``tenantId`` strings from ``mapping``; return True if invalid."""
    for key in ("tenant_id", "tenantId"):
        raw = mapping.get(key)
        if raw is None:
            continue
        clean = str(raw).strip()
        if not clean:
            continue
        if clean == "*":
            return True
        stamps.add(clean)
    return False


def extract_job_record_tenant(record: Mapping[str, Any]) -> Tuple[Optional[str], bool]:
    """Return ``(tenant_id, conflict)`` extracted from a job record and its nested blocks.

    Checks ``tenant_id`` and ``tenantId`` on ``record``, on nested dicts
    ``detail``, ``run``, ``job``, ``parameters``, ``constraints``, ``metadata``,
    and one level inside ``detail`` for ``run``, ``job``, ``parameters``,
    ``constraints``, ``metadata``. Wildcard ``"*"`` or multiple distinct concrete
    values fail closed as ``(None, True)``.
    """
    if not isinstance(record, Mapping):
        return None, True
    stamps: set[str] = set()
    if _collect_record_tenant_stamps(record, stamps):
        return None, True
    for key in _NESTED_TENANT_CONTAINER_KEYS:
        nested = record.get(key)
        if not isinstance(nested, Mapping):
            continue
        if _collect_record_tenant_stamps(nested, stamps):
            return None, True
        if key == "detail":
            for inner_key in _INNER_DETAIL_TENANT_CONTAINER_KEYS:
                inner = nested.get(inner_key)
                if isinstance(inner, Mapping) and _collect_record_tenant_stamps(inner, stamps):
                    return None, True
    if len(stamps) > 1:
        return None, True
    if len(stamps) == 1:
        return next(iter(stamps)), False
    return None, False


def job_record_allowed_for_tenant(
    record: Mapping[str, Any],
    *,
    tenant_scope: str,
    caller_tenant: Optional[str],
) -> bool:
    """Return whether ``record`` is visible to ``caller_tenant`` under ``tenant_scope``."""
    record_tenant, conflict = extract_job_record_tenant(record)
    if conflict:
        return False
    clean_caller = str(caller_tenant or "").strip()
    if tenant_scope == TENANT_SCOPE_SHARED_MARKET_DATA:
        if record_tenant is None:
            return True
        return bool(clean_caller) and clean_caller != "*" and record_tenant == clean_caller
    return bool(clean_caller) and clean_caller != "*" and record_tenant == clean_caller


@dataclass(frozen=True)
class JobSourceSpec:
    """Static configuration for one of the six qualified job sources."""

    prefix: str  # e.g. "job-worker-"
    name: str  # e.g. "research_worker_gateway"
    base_url_envs: Tuple[str, ...]
    list_path: Optional[str]
    get_path_template: Optional[str]  # "{native_id}" substituted
    native_id_field: str  # response field carrying the native id
    supports_list: bool = True
    # The owner exposes a bounded list form (``status``/``page_size``/``page_token``
    # query, ``page_info.next_page_token`` in the body). The BFF then never asks
    # for the unbounded list.
    bounded_list: bool = False
    # Largest page_size the bounded owner accepts (None: ``_OWNER_PAGE_SIZE``).
    owner_max_page_size: Optional[int] = None
    # Keep the per-status active read (control-room shell-summary count path:
    # ``statuses`` without ``limit``) on the owner's legacy list form; only
    # ``limit`` (jobs list) reads page the bounded owner newest first.
    legacy_active_status_reads: bool = False
    # Explicit data-ownership classification (BFF-JOBS-TENANT-SCOPE-ENFORCEMENT-20261230).
    # Only shared market-data source_ingestion uses TENANT_SCOPE_SHARED_MARKET_DATA;
    # all other job sources fail closed on caller tenant match.
    tenant_scope: str = TENANT_SCOPE_TENANT


# Native ID prefixes and env vars mirror downstream_health_monitor.py's
# `_SERVICE_HEALTH_TARGETS` naming exactly, so BFF operators only ever set one
# set of env vars per backend service.
_JOB_SOURCES: Tuple[JobSourceSpec, ...] = (
    JobSourceSpec(
        prefix="job-worker-",
        name="research_worker_gateway",
        base_url_envs=("PANTHEON_RESEARCH_WORKER_GATEWAY_API_URL",),
        list_path="/api/research-worker-gateway/jobs",
        get_path_template="/api/research-worker-gateway/jobs/{native_id}",
        native_id_field="job_id",
    ),
    JobSourceSpec(
        prefix="job-orchestrator-",
        name="research_orchestrator",
        base_url_envs=("PANTHEON_RESEARCH_ORCHESTRATOR_API_URL",),
        list_path="/api/research-orchestrator/runs",
        get_path_template="/api/research-orchestrator/runs/{native_id}",
        native_id_field="run_id",
    ),
    JobSourceSpec(
        prefix="job-trainer-",
        name="training_session",
        base_url_envs=("PANTHEON_TRAINING_SESSION_API_URL",),
        list_path="/api/training/preview-jobs",
        get_path_template="/api/training/preview-jobs/{native_id}",
        native_id_field="job_id",
        bounded_list=True,
        owner_max_page_size=200,
        legacy_active_status_reads=True,
    ),
    JobSourceSpec(
        prefix="job-ingest-",
        name="source_ingestion",
        base_url_envs=("PANTHEON_SOURCE_INGEST_API_URL", "PANTHEON_SOURCE_INGEST_URL", "SOURCE_INGEST_URL"),
        list_path="/api/source-ingest/jobs",
        get_path_template="/api/source-ingest/jobs/{native_id}",
        native_id_field="ingest_run_id",
        bounded_list=True,
        tenant_scope=TENANT_SCOPE_SHARED_MARKET_DATA,
    ),
    JobSourceSpec(
        prefix="job-policy-",
        name="policy_learning",
        base_url_envs=("PANTHEON_POLICY_LEARNING_API_URL",),
        list_path="/api/policy-learning/jobs",
        get_path_template="/api/policy-learning/jobs/{native_id}",
        native_id_field="job_id",
    ),
    JobSourceSpec(
        prefix="job-openclaw-",
        name="openclaw_gateway_adapter",
        base_url_envs=("PANTHEON_OPENCLAW_GATEWAY_ADAPTER_URL", "PANTHEON_OPENCLAW_ADAPTER_URL", "OPENCLAW_GATEWAY_ADAPTER_URL"),
        list_path=None,  # read-only detail-only source: no list_jobs endpoint (§2.6 of research-jobs.md)
        get_path_template="/api/openclaw-adapter/workflows/jobs/{native_id}",
        native_id_field="job_id",
        supports_list=False,
    ),
)

SHARED_MARKET_DATA_JOB_SOURCES = frozenset(
    spec.name for spec in _JOB_SOURCES if spec.tenant_scope == TENANT_SCOPE_SHARED_MARKET_DATA
)
TENANT_OWNED_JOB_SOURCES = frozenset(
    spec.name for spec in _JOB_SOURCES if spec.tenant_scope == TENANT_SCOPE_TENANT
)
JOB_SOURCE_TENANT_SCOPE: Dict[str, str] = {spec.name: spec.tenant_scope for spec in _JOB_SOURCES}
TENANT_OWNED_JOB_PREFIXES: Tuple[str, ...] = tuple(
    spec.prefix for spec in _JOB_SOURCES if spec.tenant_scope == TENANT_SCOPE_TENANT
)


def _resolve_caller_tenant(*, caller_tenant: Optional[str] = None) -> Optional[str]:
    """Resolve the verified caller tenant from request context or explicit argument.

    When an authorization context is active, ``bound_tenant`` verifies tenant
    authority and fails closed with ``ActionUnavailableError`` (403) before any
    owner HTTP I/O occurs.
    """
    explicit = str(caller_tenant or "").strip() or None
    auth = (authorization.get() or "").strip()
    if auth:
        caller_token = auth.removeprefix("Bearer ").strip() if auth.lower().startswith("bearer ") else auth
        if not caller_token:
            return None
        req_tenant = selected_tenant.get() or explicit
        bound = bound_tenant({}, tenant_id=req_tenant, auth_token=caller_token)
        if explicit and bound != explicit:
            raise ActionUnavailableError(
                "Caller tenant_id is not the verified caller tenant.",
                error_code="TENANT_MISMATCH",
                downstream_status=403,
            )
        return bound
    return explicit


def _base_url(spec: JobSourceSpec) -> Optional[str]:
    for env_name in spec.base_url_envs:
        raw = os.getenv(env_name, "").strip()
        if raw:
            return raw.rstrip("/")
    return None


def _timeout_seconds() -> float:
    raw = os.getenv("PANTHEON_BFF_SERVICE_TIMEOUT_SECONDS", "2.0").strip()
    try:
        return max(float(raw), 0.1)
    except ValueError:
        return 2.0


_OWNER_PAGE_SIZE = 250
_OWNER_MAX_PAGES = 100

HttpGetFn = Callable[[str], Tuple[bool, Any]]


def _default_http_get(url: str, *, response_headers: Optional[Dict[str, str]] = None) -> Tuple[bool, Any]:
    """Return (ok, body), optionally capturing headers from the same caller-authenticated GET."""
    auth = (authorization.get() or "").strip()
    caller_token = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
    if not caller_token:
        log.warning("job source GET %s failed: missing caller authorization context", url)
        return False, None
    try:
        tenant_id = bound_tenant({}, tenant_id=selected_tenant.get(), auth_token=caller_token)
        # The research worker gateway authenticates internal callers with its own service token
        # (fail-closed) and takes the tenant from the verified BFF binding; the end-user token
        # is never valid there.
        if "/api/research-worker-gateway/" in url:
            service_token = (os.getenv("RESEARCH_WORKER_GATEWAY_AUTH_TOKEN") or "").strip()
            if not service_token:
                log.warning("job source GET %s failed: gateway service token not configured", url)
                return False, None
            # The service token is opaque (no tenant claims), so the verified BFF tenant binding
            # is forwarded explicitly instead of being re-derived from the token.
            req = urllib.request.Request(
                url,
                headers={
                    "Accept": "application/json",
                    "X-Pantheon-Service": "control-plane-bff",
                    "X-Pantheon-Tenant-Id": tenant_id,
                    "Authorization": f"Bearer {service_token}",
                },
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=_timeout_seconds()) as resp:
                raw = resp.read()
                return True, (json.loads(raw.decode("utf-8")) if raw else None)
        status, headers, body = http_request_json_with_headers(
            url,
            method="GET",
            auth_token=caller_token,
            tenant_id=tenant_id,
            timeout=_timeout_seconds(),
        )
        if response_headers is not None:
            if status != 200:
                return False, None
            response_headers.update(headers)
        return True, body
    except ActionUnavailableError:
        raise
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return True, None
        log.warning("job source GET %s failed: HTTP %s", url, exc.code)
        return False, None
    except Exception as exc:  # noqa: BLE001 - any transport failure means "unavailable"
        log.warning("job source GET %s failed: %s", url, exc)
        return False, None


def _extract_list(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("items", "data", "jobs", "runs", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def _extract_detail(payload: Any) -> Optional[Dict[str, Any]]:
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), dict):
            return payload["data"]
        return payload
    return None


def _normalize_status(raw: Any) -> str:
    return str(raw or "pending").strip().lower()


def _project_job(spec: JobSourceSpec, native_id: str, record: Dict[str, Any]) -> Dict[str, Any]:
    return _project_job_canonical(spec, native_id, record)


def _normalize_job_timestamp(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return text
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def job_sort_key(job: Mapping[str, Any]) -> Tuple[int, str, str]:
    """Return a descending-order sort key ``(has_time, timestamp, id)`` for a Job.

    When sorted with ``reverse=True``:
    - Jobs with a timestamp (``started_at`` falling back to ``created_at``) sort
      before jobs with no timestamp (``has_time=1`` vs ``has_time=0``, so jobs
      with no time sort last).
    - Among timestamped jobs, newer timestamps sort first.
    - Equal timestamps (or jobs both missing timestamps) tie-break
      deterministically by ``id`` (falling back to ``job_id``).
    """
    raw_ts = job.get("started_at")
    if raw_ts is None or str(raw_ts).strip() == "":
        raw_ts = job.get("created_at")
    if (raw_ts is None or str(raw_ts).strip() == "") and isinstance(job.get("detail"), Mapping):
        detail = job["detail"]
        raw_ts = detail.get("started_at")
        if raw_ts is None or str(raw_ts).strip() == "":
            raw_ts = detail.get("created_at")
    norm_ts = _normalize_job_timestamp(raw_ts)
    has_time = 1 if norm_ts else 0
    job_id = str(job.get("id") or job.get("job_id") or "").strip()
    return (has_time, norm_ts, job_id)


def sort_jobs_newest_first(jobs: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return ``jobs`` ordered newest first by ``started_at`` -> ``created_at``, tie-broken by ``id``."""
    items = list(jobs)
    items.sort(key=job_sort_key, reverse=True)
    return items


@dataclass
class JobReadPort:
    """Composes job reads across the six qualified sources by ID prefix."""

    http_get: HttpGetFn = field(default=_default_http_get)
    sources: Tuple[JobSourceSpec, ...] = field(default=_JOB_SOURCES)

    def __post_init__(self) -> None:
        self._degraded_sources: Dict[str, str] = {}

    def get_degraded_sources(self) -> Dict[str, str]:
        """Sources that were unreachable/unconfigured during the last call."""
        return dict(self._degraded_sources)

    def _spec_for_job_id(self, job_id: str) -> Optional[JobSourceSpec]:
        for spec in self.sources:
            if job_id.startswith(spec.prefix):
                return spec
        return None

    def _fetch_source_records(
        self,
        spec: JobSourceSpec,
        base: str,
        *,
        statuses: Optional[frozenset],
        page_size: Optional[int],
        limit: Optional[int] = None,
    ) -> Tuple[bool, List[Dict[str, Any]], str, Optional[int]]:
        """Read one source. Returns ``(ok, records, flag, owner_total)``.

        ``flag`` is ``""``, ``"truncated"`` (the full crawl hit the page cap) or
        ``"partial"`` (a later owner page failed; the rows already read are
        kept). ``owner_total`` is the bounded owner's reported ``page_info.total``
        and ``None`` when the owner did not report one.
        """
        if not spec.bounded_list or (spec.legacy_active_status_reads and statuses and limit is None):
            if statuses:
                # These owners accept ONE exact status, not a comma-separated
                # union. Query each active state and decode no terminal history.
                records = []
                flag = ""
                owner_limit = 200 if spec.name in {"training_session", "research_orchestrator"} else None
                for state in sorted(statuses):
                    query = {"status": state}
                    if owner_limit is not None:
                        query["limit"] = owner_limit
                    ok, payload = self.http_get(f"{base}{spec.list_path}?{urllib.parse.urlencode(query)}")
                    if not ok:
                        return (True, records, "partial", None) if records else (False, [], "", None)
                    page = _extract_list(payload)
                    records.extend(page)
                    # Training cannot page; exactly the cap is ambiguous even
                    # if it happens to be the complete set. Never claim exact.
                    if owner_limit is not None and len(page) >= owner_limit:
                        flag = "partial"
                return True, records, flag, None
            ok, payload = self.http_get(f"{base}{spec.list_path}")
            return ok, (_extract_list(payload) if ok else []), "", None
        # Bounded owner form. ``limit``: read only the newest ``limit`` rows (the
        # owner answers newest first). ``page_size``: one owner page. Neither:
        # follow owner pages so the union stays complete (capped).
        single_page = page_size is not None and limit is None
        max_pages = 1 if single_page else _OWNER_MAX_PAGES
        query: Dict[str, Any] = {}
        if statuses:
            query["status"] = ",".join(sorted(statuses))
        records: List[Dict[str, Any]] = []
        owner_total: Optional[int] = None
        token: Optional[str] = None
        cap = spec.owner_max_page_size or _OWNER_PAGE_SIZE
        for _ in range(max_pages):
            if limit is not None:
                size = min(max(limit - len(records), 1), cap)
            else:
                size = min(page_size or cap, cap)
            page_query = {**query, "page_size": size}
            if token:
                page_query["page_token"] = token
            ok, payload = self.http_get(f"{base}{spec.list_path}?{urllib.parse.urlencode(page_query)}")
            if not ok:
                if records:
                    return True, records, "partial", owner_total
                return False, [], "", None
            records.extend(_extract_list(payload))
            info = payload.get("page_info") if isinstance(payload, dict) else None
            if isinstance(info, dict):
                reported = info.get("total")
                if isinstance(reported, int) and not isinstance(reported, bool) and reported >= 0:
                    owner_total = reported
                token = str(info.get("next_page_token") or "")
            else:
                token = ""
            if not token or (limit is not None and len(records) >= limit):
                if limit is not None:
                    records = records[:limit]
                return True, records, "", owner_total
        return True, records, ("truncated" if token else ""), owner_total

    def list_jobs_bff(
        self,
        *,
        status: Optional[str] = None,
        job_type: Optional[str] = None,
        diagnostics: Optional[Dict[str, Any]] = None,
        statuses: Optional[Iterable[str]] = None,
        page_size: Optional[int] = None,
        limit: Optional[int] = None,
        deadline_seconds: Optional[float] = None,
        caller_tenant: Optional[str] = None,
        **_kwargs: Any,
    ) -> List[Dict[str, Any]]:
        """Compose jobs across sources, reading them concurrently.

        ``statuses``/``page_size`` request a bounded active-job read (one owner
        page per source). ``limit`` requests the newest ``limit`` rows per
        bounded source (a BFF page needs ``offset + page_size``); the total is
        then the owners' reported totals plus the counted rows of unbounded
        sources, reported as ``diagnostics["total"]``. ``deadline_seconds``
        caps the whole read so a stalled source is reported as ``timeout``
        instead of delaying the caller. A bounded owner that fails after some
        rows were read keeps them and is reported ``partial``. Availability is
        reported only through ``diagnostics`` (and the return of this call),
        never inferred from shared state.

        Tenant scoping: tenant-owned sources fail closed unless a verified
        ``caller_tenant`` matches the record's unambiguous tenant stamp.
        Shared market-data ``source_ingestion`` jobs remain readable across
        tenants when unstamped; any foreign-stamped or conflicting record is
        dropped.
        """
        verified_tenant = _resolve_caller_tenant(caller_tenant=caller_tenant)
        wanted = frozenset(_normalize_status(v) for v in statuses) if statuses else None
        if status:
            wanted = (wanted & {status}) if wanted else frozenset({status})
        if limit is not None:
            limit = max(int(limit), 1)
        degraded_sources: Dict[str, str] = {}
        outcomes: Dict[str, Tuple[bool, List[Dict[str, Any]], str, Optional[int]]] = {}
        todo: List[Tuple[JobSourceSpec, str]] = []
        configured: List[str] = []
        for spec in self.sources:
            if not spec.supports_list or spec.list_path is None:
                continue
            if job_type and job_type not in (spec.name, spec.prefix.rstrip("-")):
                continue
            base = _base_url(spec)
            if not base:
                degraded_sources[spec.name] = "unconfigured"
                continue
            configured.append(spec.name)
            if spec.tenant_scope == TENANT_SCOPE_TENANT and verified_tenant is None:
                outcomes[spec.name] = (False, [], "", None)
                degraded_sources[spec.name] = "unreachable"
                continue
            todo.append((spec, base))
        if todo:
            pool = ThreadPoolExecutor(max_workers=len(todo), thread_name_prefix="job-source")
            futures = {
                spec.name: pool.submit(
                    copy_context().run,
                    lambda spec=spec, base=base: self._fetch_source_records(
                        spec, base, statuses=wanted, page_size=page_size, limit=limit
                    ),
                )
                for spec, base in todo
            }
            try:
                _futures_wait(list(futures.values()), timeout=deadline_seconds)
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
            for spec, _base in todo:
                future = futures[spec.name]
                if not future.done():
                    outcomes[spec.name] = (False, [], "", None)
                    degraded_sources[spec.name] = "timeout"
                    continue
                try:
                    outcomes[spec.name] = future.result()
                except ActionUnavailableError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log.warning("job source %s read failed: %s", spec.name, exc)
                    outcomes[spec.name] = (False, [], "", None)
                if not outcomes[spec.name][0]:
                    degraded_sources[spec.name] = "unreachable"
                elif outcomes[spec.name][2]:
                    degraded_sources[spec.name] = outcomes[spec.name][2]
        healthy_sources: List[str] = []
        jobs: List[Dict[str, Any]] = []
        total = 0
        for spec, _base in todo:
            ok, records, _flag, owner_total = outcomes[spec.name]
            if not ok:
                continue
            healthy_sources.append(spec.name)
            source_jobs: List[Dict[str, Any]] = []
            dropped_tenant_rows = 0
            for record in records:
                if not job_record_allowed_for_tenant(
                    record,
                    tenant_scope=spec.tenant_scope,
                    caller_tenant=verified_tenant,
                ):
                    dropped_tenant_rows += 1
                    continue
                native_id = str(record.get(spec.native_id_field) or record.get("id") or "").strip()
                if not native_id:
                    continue
                projected = _project_job(spec, native_id, record)
                if not projected.get("created_at") and record.get("requested_at"):
                    # Preview jobs carry only ``requested_at``; without a
                    # timestamp they would sort after every dated job.
                    projected["created_at"] = record["requested_at"]
                source_jobs.append(projected)
            if wanted:
                source_jobs = [j for j in source_jobs if j.get("status") in wanted]
            jobs.extend(source_jobs)
            if spec.bounded_list and owner_total is not None and dropped_tenant_rows == 0:
                total += max(owner_total, len(source_jobs))
            else:
                total += len(source_jobs)
        self._degraded_sources = dict(degraded_sources)
        if isinstance(diagnostics, dict):
            diagnostics.clear()
            diagnostics["healthy_sources"] = healthy_sources
            diagnostics["degraded_sources"] = dict(degraded_sources)
            diagnostics["configured_sources"] = list(configured)
            diagnostics["total"] = total
        return sort_jobs_newest_first(jobs)

    def get_job_bff(
        self,
        job_id: Optional[str],
        *,
        caller_tenant: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if not job_id:
            return None
        clean_id = str(job_id).strip()
        spec = self._spec_for_job_id(clean_id)
        if spec is None:
            # Unrecognized prefix: genuinely not a Job this composition owns.
            return None
        native_id = clean_id[len(spec.prefix):]
        if not native_id or spec.get_path_template is None:
            return None
        base = _base_url(spec)
        if not base:
            raise JobSourceUnavailableError(
                spec.name,
                f"{spec.name} is not configured (set one of {spec.base_url_envs}); "
                f"cannot resolve job {clean_id!r}.",
            )
        verified_tenant = _resolve_caller_tenant(caller_tenant=caller_tenant)
        if spec.tenant_scope == TENANT_SCOPE_TENANT and verified_tenant is None:
            raise JobSourceUnavailableError(
                spec.name,
                f"missing caller authorization context for tenant-scoped source {spec.name}; "
                f"cannot resolve job {clean_id!r}.",
            )
        path = spec.get_path_template.format(native_id=native_id)
        ok, payload = self.http_get(f"{base}{path}")
        if not ok:
            raise JobSourceUnavailableError(spec.name, f"{spec.name} is unreachable; cannot resolve job {clean_id!r}.")
        record = _extract_detail(payload)
        if record is None:
            return None
        if not job_record_allowed_for_tenant(
            record,
            tenant_scope=spec.tenant_scope,
            caller_tenant=verified_tenant,
        ):
            return None
        return _project_job(spec, native_id, record)

    def get_job_logs_bff(
        self,
        job_id: Optional[str],
        *,
        caller_tenant: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        job = self.get_job_bff(job_id, caller_tenant=caller_tenant)
        if not job:
            return []
        logs = job.get("logs")
        return logs if isinstance(logs, list) else []


def create_job_read_port(*, http_get: Optional[HttpGetFn] = None) -> JobReadPort:
    """Factory mirroring the other ``create_*_port`` factories in this package."""
    return JobReadPort(http_get=http_get or _default_http_get)
