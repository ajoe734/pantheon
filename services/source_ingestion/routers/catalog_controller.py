"""Catalog and controller router for Source Ingestion.

Covers connector registry, policy registry, financial data source catalog,
active universe planning and scheduling, persona source provisioning reconciliation,
controller readback, and schemas.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
import json
import sys
import time
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import JSONResponse

from .. import active_universe as _active_universe
from ..active_universe import (
    DEFAULT_SOURCE_UPDATE_RULES,
    FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS,
    SourceUpdateRule,
    build_active_universe_job_fanout,
    build_active_universe_update_plan,
    filter_source_update_rules,
    is_intraday_minute_store_job,
)
from ..api_models import (
    ActiveUniversePlanRequest,
    ActiveUniverseScheduleRequest,
    PersonaSourceProvisioningRequest,
)
from ..configured import FINMIND_KBAR_ADAPTER_TOKEN
from ..connectors import ConnectorStatus, SourceEvidenceError
from ..controller_state import ControllerStateError
from ..financial_source_catalog import financial_data_source_catalog_payload
from ..requirement_state import RequirementStateError
from ..scheduler import IngestionScheduler

if TYPE_CHECKING:
    from ..runtime import SourceIngestionRuntime


_DEFAULT_FINANCIAL_CATALOG_FN = financial_data_source_catalog_payload
_CACHED_FINANCIAL_CATALOG: dict[str, Any] | None = None
ACTIVE_UNIVERSE_SCHEDULE_EVENT: str = "active_universe_schedule"
# Total handler budget stays 10 s under the 30 s caller timeout.
# Reserve at least 2 s from ranking so lock+enqueue always keeps headroom, while lock
# acquisition itself waits up to the full remaining handler budget (never capped at 2 s).
ACTIVE_UNIVERSE_SCHEDULE_BUDGET_SECONDS: float = 20.0
ACTIVE_UNIVERSE_SCHEDULE_MIN_LOCK_RESERVE_SECONDS: float = 2.0


def _emit_schedule_phase_timing_event(payload: Mapping[str, Any]) -> None:
    """Write one JSON line to stderr so container logs capture it at default uvicorn config."""
    try:
        print(json.dumps(dict(payload), sort_keys=True, default=str), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def _parse_utc_timestamp(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _find_blocking_finmind_gate_frontier(
    items: Sequence[Any],
    *,
    dataset: str,
    request_run_date: str | None,
    job: Mapping[str, Any],
    now_dt: datetime,
) -> Any | None:
    """Return the oldest runnable/active FinMind gate frontier item that must not be stacked behind.

    Exact job_parameters matches return None so store.enqueue_frontier keeps its
    existing idempotent deduplication response shape. Future-dated or not-yet-due
    queued items are skipped so they are never treated as runnable work.
    """
    job_dict = dict(job)
    for item in items:
        if dict(getattr(item, "job_parameters", None) or {}) == job_dict:
            return None
    req_day: date | None = None
    req_raw = str(request_run_date or "").strip()[:10]
    if req_raw:
        try:
            req_day = date.fromisoformat(req_raw)
        except ValueError:
            req_day = None
    for item in items:
        params = getattr(item, "job_parameters", None)
        params_map = params if isinstance(params, Mapping) else {}
        item_ds = str(params_map.get("dataset") or "").strip()
        if item_ds and item_ds != dataset:
            continue
        status = str(getattr(item, "status", "") or "")
        if status in {"running", "retry"}:
            return item
        if status != "queued":
            continue
        avail_raw = str(getattr(item, "available_at", "") or "").strip()
        if avail_raw:
            avail_dt = _parse_utc_timestamp(avail_raw)
            if avail_dt is None or avail_dt > now_dt:
                continue
        item_run_raw = str(params_map.get("run_date") or params_map.get("date") or "").strip()[:10]
        if item_run_raw and req_day is not None:
            try:
                if date.fromisoformat(item_run_raw) > req_day:
                    continue
            except ValueError:
                continue
        return item
    return None


def _get_financial_catalog() -> dict[str, Any]:
    global _CACHED_FINANCIAL_CATALOG
    if financial_data_source_catalog_payload is not _DEFAULT_FINANCIAL_CATALOG_FN:
        return financial_data_source_catalog_payload()
    if _CACHED_FINANCIAL_CATALOG is None:
        _CACHED_FINANCIAL_CATALOG = financial_data_source_catalog_payload()
    return _CACHED_FINANCIAL_CATALOG


def _is_intraday_single_attempt_job(
    runtime: SourceIngestionRuntime,
    connector_id: str,
    frontier_id: str | None,
) -> bool:
    connector_store = getattr(runtime, "connector_store", None)
    if connector_store is None:
        return False
    config = connector_store.get_config(connector_id)
    if config is None or config.fetch.get("mode") != "provider_owned_adapter":
        return False
    adapter = str(config.fetch.get("adapter") or config.fetch.get("provider_owned_fetcher") or "").strip()
    if adapter != FINMIND_KBAR_ADAPTER_TOKEN:
        return False
    fetch_request = config.fetch.get("request")
    has_inline_payload = bool(
        isinstance(fetch_request, Mapping)
        and fetch_request.get("payload") not in (None, "", [], {})
    )
    store = getattr(runtime, "store", None)
    frontier = store.get_frontier(frontier_id) if (frontier_id and store is not None) else None
    job_parameters = frontier.job_parameters if frontier is not None else None
    return is_intraday_minute_store_job(
        connector_id,
        job_parameters,
        has_inline_payload=has_inline_payload,
    )


def _bind_intraday_single_attempt_scheduler(runtime: SourceIngestionRuntime) -> None:
    """Enforce single-attempt inner execution for intraday minute post-close jobs only."""
    scheduler = getattr(runtime, "scheduler", None)
    if scheduler is None or getattr(scheduler, "_intraday_single_attempt_bound", False):
        return
    orig_run_once = getattr(scheduler, "run_once", None)
    if not callable(orig_run_once) or not all(
        hasattr(scheduler, attr)
        for attr in ("manager", "store", "dead_letter_queue", "environment", "actor_ref")
    ):
        return

    def _run_once_with_intraday_single_attempt(
        *,
        connector_id: str,
        fetch_batch: Any,
        trace_id: str,
        trigger_type: str = "scheduled",
        frontier_id: str | None = None,
        defer_commit: bool = False,
    ) -> Any:
        if _is_intraday_single_attempt_job(runtime, connector_id, frontier_id):
            single_attempt_scheduler = IngestionScheduler(
                manager=scheduler.manager,
                store=scheduler.store,
                dead_letter_queue=scheduler.dead_letter_queue,
                environment=scheduler.environment,
                actor_ref=scheduler.actor_ref,
                max_attempts=1,
                failure_policy=scheduler.failure_policy,
            )
            return single_attempt_scheduler.run_once(
                connector_id=connector_id,
                fetch_batch=fetch_batch,
                trace_id=trace_id,
                trigger_type=trigger_type,
                frontier_id=frontier_id,
                defer_commit=defer_commit,
            )
        return orig_run_once(
            connector_id=connector_id,
            fetch_batch=fetch_batch,
            trace_id=trace_id,
            trigger_type=trigger_type,
            frontier_id=frontier_id,
            defer_commit=defer_commit,
        )

    scheduler.run_once = _run_once_with_intraday_single_attempt  # type: ignore[method-assign]
    setattr(scheduler, "_intraday_single_attempt_bound", True)


def create_catalog_controller_router(runtime: SourceIngestionRuntime) -> APIRouter:
    router = APIRouter(tags=["catalog-controller"])
    fetcher = getattr(runtime, "configured_fetcher", None)
    bind_intraday = getattr(fetcher, "bind_intraday_context", None)
    if callable(bind_intraday):
        bind_intraday(
            official_daily_root=getattr(runtime, "MARKET_DATA_STORAGE_ROOT", None),
            latest_market_snapshot_store=getattr(runtime, "latest_market_snapshot_store", None),
        )
    _bind_intraday_single_attempt_scheduler(runtime)

    @router.get("/api/source-ingest/registry")
    def source_connector_registry() -> dict[str, Any]:
        entries = runtime._source_connector_entries()
        financial_catalog = _get_financial_catalog()
        return {
            "schema_version": "source_connector_registry.v1",
            "connectors": entries,
            "provider_examples": runtime._provider_example_payloads(),
            "policy_registry": runtime._source_policy_registry_payload(entries),
            "financial_data_source_catalog": financial_catalog,
            "active_universe_policy": financial_catalog["active_universe_policy"],
        }

    @router.post("/api/source-ingest/persona-source-provisioning/reconcile")
    def reconcile_persona_source_provisioning(
        request: PersonaSourceProvisioningRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            return runtime.reconcile_persona_source_provisioning(request, authorization=authorization)
        except (SourceEvidenceError, RequirementStateError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/source-ingest/controller/readback")
    def source_ingest_controller_readback() -> dict[str, Any]:
        """Return authoritative connector/schedule/record/health actual state."""
        try:
            with runtime.authoritative_reconcile_lock:
                return runtime._controller_readback_payload()
        except ControllerStateError as exc:
            raise HTTPException(status_code=503, detail=f"controller state is invalid: {exc}") from exc

    @router.get("/api/source-ingest/policy-registry")
    def source_policy_registry() -> dict[str, Any]:
        return runtime._source_policy_registry_payload()

    @router.get("/api/source-ingest/data-sources/financial-catalog")
    def financial_data_source_catalog() -> dict[str, Any]:
        return financial_data_source_catalog_payload()

    @router.get("/api/source-ingest/active-universe/policy")
    def active_universe_policy() -> dict[str, Any]:
        return financial_data_source_catalog_payload()["active_universe_policy"]

    def _finmind_gate_watermarks(rules: Sequence[SourceUpdateRule]) -> dict[str, str | None]:
        needed = {
            rule.connector_id
            for rule in rules
            if FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS.get(rule.connector_id) == rule.dataset
        }
        if not needed:
            return {}
        store = getattr(runtime, "store", None)
        if store is None:
            return {}
        out: dict[str, str | None] = {}
        for cid in FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS:
            if cid not in needed:
                continue
            wm = store.get_watermark(cid)
            out[cid] = wm.value if wm is not None else None
        return out

    @router.post("/api/source-ingest/active-universe/plan")
    def active_universe_plan(
        request: ActiveUniversePlanRequest,
        connector_id: list[str] | None = Query(default=None),
    ) -> dict[str, Any]:
        try:
            base_rules = [rule.to_domain() for rule in request.rules] if request.rules else DEFAULT_SOURCE_UPDATE_RULES
            rules = list(filter_source_update_rules(base_rules, connector_ids=connector_id))
            return build_active_universe_update_plan(
                [member.to_domain() for member in request.members],
                rules=rules,
                market_data_storage_root=getattr(runtime, "MARKET_DATA_STORAGE_ROOT", None),
                connector_watermarks=_finmind_gate_watermarks(rules),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/source-ingest/active-universe/schedule")
    def active_universe_schedule(
        request: ActiveUniverseScheduleRequest,
        authorization: str | None = Header(default=None),
        connector_id: list[str] | None = Query(default=None),
    ) -> Any:
        total_started = time.monotonic()
        budget_seconds = max(0.0, float(ACTIVE_UNIVERSE_SCHEDULE_BUDGET_SECONDS))
        handler_deadline = total_started + budget_seconds
        configured_lock_reserve = max(0.0, float(ACTIVE_UNIVERSE_SCHEDULE_MIN_LOCK_RESERVE_SECONDS))
        lock_reserve = min(configured_lock_reserve, budget_seconds * 0.25) if request.enqueue else 0.0
        watermarks_ms = 0.0
        fanout_ms = 0.0
        reconcile_lock_wait_ms = 0.0
        source_execution_lock_wait_ms = 0.0
        lock_wait_ms = 0.0
        enqueue_ms = 0.0
        lock_budget: float | None = None
        lock_timed_out = False
        timed_out_lock: str | None = None
        fanout_timing: dict[str, Any] = {}
        rules: list[SourceUpdateRule] = []
        requested_connectors: list[str] = []

        def _build_phase_timing() -> dict[str, Any]:
            return {
                "total_ms": round((time.monotonic() - total_started) * 1000.0, 3),
                "budget_seconds": round(budget_seconds, 3),
                "lock_timeout_seconds": round(lock_budget, 3) if lock_budget is not None else 0.0,
                "lock_timed_out": lock_timed_out,
                "timed_out_lock": timed_out_lock,
                "watermarks_ms": round(watermarks_ms, 3),
                "fanout_ms": round(fanout_ms, 3),
                "gate_ranking_ms": fanout_timing.get("gate_ranking_ms", 0.0),
                "gate_ranking_fingerprint_ms": fanout_timing.get("gate_ranking_fingerprint_ms"),
                "ranking_cache_state": fanout_timing.get("ranking_cache_state", "unknown"),
                "ranking_cache_hit": fanout_timing.get("ranking_cache_hit"),
                "ranking_status": fanout_timing.get("ranking_status"),
                "ranking_reason": fanout_timing.get("ranking_reason"),
                "plan_ms": fanout_timing.get("plan_ms", 0.0),
                "fanout_rules_ms": fanout_timing.get("fanout_rules_ms", []),
                "lock_wait_ms": round(lock_wait_ms, 3),
                "authoritative_reconcile_lock_wait_ms": round(reconcile_lock_wait_ms, 3),
                "source_execution_lock_wait_ms": round(source_execution_lock_wait_ms, 3),
                "enqueue_ms": round(enqueue_ms, 3),
            }

        def _log_phase_timing(
            outcome: str,
            phase_timing: Mapping[str, Any],
            *,
            job_count: int = 0,
            enqueued_count: int = 0,
            pending_frontier_count: int = 0,
        ) -> None:
            _emit_schedule_phase_timing_event(
                {
                    "event": ACTIVE_UNIVERSE_SCHEDULE_EVENT,
                    "outcome": outcome,
                    "run_date": request.run_date,
                    "enqueue": request.enqueue,
                    "connectors": list(requested_connectors),
                    "rule_count": len(rules),
                    "job_count": job_count,
                    "enqueued_count": enqueued_count,
                    "pending_frontier_count": pending_frontier_count,
                    **dict(phase_timing),
                }
            )

        def _lock_timeout_response(lock_name: str, wait_budget: float) -> JSONResponse:
            phase_timing = _build_phase_timing()
            _log_phase_timing(
                "lock_timeout",
                phase_timing,
                job_count=len(fanout["jobs"]),
                enqueued_count=0,
                pending_frontier_count=0,
            )
            rounded_wait = round(max(0.0, wait_budget), 3)
            return JSONResponse(
                status_code=503,
                content={
                    **fanout,
                    "detail": {
                        "code": "active_universe_schedule_lock_timeout",
                        "lock": lock_name,
                        "timeout_seconds": rounded_wait,
                        "message": (
                            f"Timed out waiting for {lock_name} before enqueuing "
                            "active-universe jobs; no jobs were enqueued"
                        ),
                    },
                    "enqueue_status": "lock_timeout",
                    "lock_timeout": {
                        "lock": lock_name,
                        "timeout_seconds": rounded_wait,
                        "wait_ms": round(lock_wait_ms, 3),
                    },
                    "enqueued": [],
                    "pending_frontier": [],
                    "skipped": skipped,
                    "phase_timing": phase_timing,
                    "summary": {
                        **fanout["summary"],
                        "enqueued_count": 0,
                        "pending_frontier_count": 0,
                        "skipped_count": len(skipped),
                        "enqueue_status": "lock_timeout",
                    },
                },
            )

        try:
            base_rules = [rule.to_domain() for rule in request.rules] if request.rules else DEFAULT_SOURCE_UPDATE_RULES
            rules = list(filter_source_update_rules(base_rules, connector_ids=connector_id))
            requested_connectors = sorted({rule.connector_id for rule in rules})
            wm_started = time.monotonic()
            connector_watermarks = _finmind_gate_watermarks(rules)
            watermarks_ms = (time.monotonic() - wm_started) * 1000.0
            ranking_budget = min(
                float(_active_universe.FINMIND_GATE_UNIVERSE_RANKING_TIMEOUT_SECONDS),
                max(0.0, handler_deadline - time.monotonic() - lock_reserve),
            )
            fanout_started = time.monotonic()
            fanout = build_active_universe_job_fanout(
                [member.to_domain() for member in request.members],
                rules=rules,
                run_date=request.run_date,
                default_max_symbols_per_job=request.default_max_symbols_per_job,
                market_data_storage_root=getattr(runtime, "MARKET_DATA_STORAGE_ROOT", None),
                connector_watermarks=connector_watermarks,
                ranking_timeout_seconds=ranking_budget,
            )
            fanout_ms = (time.monotonic() - fanout_started) * 1000.0
            fanout_timing = dict(fanout.get("phase_timing") or {})
        except ValueError as exc:
            _log_phase_timing("error", _build_phase_timing())
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception:
            _log_phase_timing("error", _build_phase_timing())
            raise

        enqueued: list[dict[str, Any]] = []
        pending_frontier: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = list(fanout["skipped"])
        if request.enqueue and fanout["jobs"]:
            # Do not acquire source_execution_lock here: this endpoint only reads connector
            # configs (guarded by authoritative_reconcile_lock) and appends frontier rows via
            # store.enqueue_frontier, which has its own file lock and dedupe. Waiting on
            # source_execution_lock blocked enqueue behind 30 s+ steady pulls and refreshes.
            lock_budget = max(0.0, handler_deadline - time.monotonic())
            reconcile_acquired = False
            try:
                reconcile_wait_started = time.monotonic()
                reconcile_acquired = runtime.authoritative_reconcile_lock.acquire(timeout=lock_budget)
                reconcile_lock_wait_ms = (time.monotonic() - reconcile_wait_started) * 1000.0
                lock_wait_ms = reconcile_lock_wait_ms
                if not reconcile_acquired:
                    lock_timed_out = True
                    timed_out_lock = "authoritative_reconcile_lock"
                    return _lock_timeout_response("authoritative_reconcile_lock", lock_budget)

                enqueue_started = time.monotonic()
                try:
                    distinct_job_ids = list(dict.fromkeys(str(job["connector_id"]) for job in fanout["jobs"]))
                    if len(distinct_job_ids) == 1:
                        only_cid = distinct_job_ids[0]
                        configs_by_id = {only_cid: runtime.connector_store.get_config(only_cid)}
                    else:
                        list_configs = getattr(runtime.connector_store, "list_configs", None)
                        if callable(list_configs):
                            loaded = {cfg.connector.connector_id: cfg for cfg in list_configs()}
                            configs_by_id = {cid: loaded.get(cid) for cid in distinct_job_ids}
                        else:
                            configs_by_id = {
                                cid: runtime.connector_store.get_config(cid) for cid in distinct_job_ids
                            }

                    managed_job_ids = {
                        cid
                        for cid in distinct_job_ids
                        if (config := configs_by_id.get(cid)) is not None
                        and runtime._is_controller_owned(config.connector)
                    }
                    if managed_job_ids:
                        runtime._require_controller_authorization(
                            authorization,
                            operation="controller-owned active-universe scheduling",
                        )
                    now_dt = datetime.now(timezone.utc)
                    now_iso = now_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
                    gate_job_ids = {
                        str(job["connector_id"])
                        for job in fanout["jobs"]
                        if FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS.get(str(job["connector_id"]))
                        == job.get("dataset")
                    }
                    active_gate_frontier: dict[str, list[Any]] = {}
                    list_frontier = getattr(runtime.store, "list_frontier", None)
                    if gate_job_ids and callable(list_frontier):
                        for item in list_frontier():
                            if (
                                item.connector_id in gate_job_ids
                                and item.status in {"queued", "retry", "running"}
                            ):
                                active_gate_frontier.setdefault(item.connector_id, []).append(item)
                    for job in fanout["jobs"]:
                        job_connector_id = str(job["connector_id"])
                        config = configs_by_id.get(job_connector_id)
                        if config is None:
                            skipped.append({**job, "reason": "connector-config-missing"})
                            continue
                        if config.connector.status == ConnectorStatus.DISABLED:
                            skipped.append({**job, "reason": "connector-disabled"})
                            continue
                        job_dataset = str(job.get("dataset") or "").strip()
                        if (
                            FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS.get(job_connector_id)
                            == job_dataset
                        ):
                            blocking = _find_blocking_finmind_gate_frontier(
                                active_gate_frontier.get(job_connector_id) or (),
                                dataset=job_dataset,
                                request_run_date=request.run_date,
                                job=job,
                                now_dt=now_dt,
                            )
                            if blocking is not None:
                                b_params = blocking.job_parameters if isinstance(blocking.job_parameters, Mapping) else {}
                                existing_run_date = (
                                    str(b_params.get("run_date") or b_params.get("date") or "").strip()[:10]
                                    or None
                                )
                                pending_frontier.append(blocking.to_dict())
                                skipped.append(
                                    {
                                        **job,
                                        "reason": "pending-frontier-exists",
                                        "existing_frontier_id": blocking.frontier_id,
                                        "existing_frontier_status": blocking.status,
                                        "existing_run_date": existing_run_date,
                                    }
                                )
                                continue
                        frontier_max_attempts = (
                            1
                            if is_intraday_minute_store_job(job_connector_id, job)
                            else runtime.FRONTIER_MAX_ATTEMPTS
                        )
                        frontier = runtime.store.enqueue_frontier(
                            connector_id=job_connector_id,
                            trace_id=request.trace_id or f"active-universe-{job_connector_id}-{request.run_date}",
                            trigger_type="active_universe_scheduled",
                            max_attempts=frontier_max_attempts,
                            available_at=now_iso,
                            job_parameters=job,
                        )
                        enqueued.append(frontier.to_dict())
                finally:
                    enqueue_ms = (time.monotonic() - enqueue_started) * 1000.0
            except Exception:
                _log_phase_timing(
                    "error",
                    _build_phase_timing(),
                    job_count=len(fanout["jobs"]),
                    enqueued_count=len(enqueued),
                    pending_frontier_count=len(pending_frontier),
                )
                raise
            finally:
                if reconcile_acquired:
                    runtime.authoritative_reconcile_lock.release()

        enqueue_status = (
            "plan_only"
            if not request.enqueue
            else "pending_frontier_exists"
            if pending_frontier and not enqueued
            else "enqueued"
        )
        phase_timing = _build_phase_timing()
        _log_phase_timing(
            "ok",
            phase_timing,
            job_count=len(fanout["jobs"]),
            enqueued_count=len(enqueued),
            pending_frontier_count=len(pending_frontier),
        )

        return {
            **fanout,
            "enqueue_status": enqueue_status,
            "enqueued": enqueued,
            "pending_frontier": pending_frontier,
            "skipped": skipped,
            "phase_timing": phase_timing,
            "summary": {
                **fanout["summary"],
                "enqueued_count": len(enqueued),
                "pending_frontier_count": len(pending_frontier),
                "skipped_count": len(skipped),
            },
        }

    @router.get("/api/source-ingest/schemas/source-record")
    def source_record_schema() -> dict[str, Any]:
        return runtime._source_record_schema()

    return router
