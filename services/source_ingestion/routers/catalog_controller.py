"""Catalog and controller router for Source Ingestion.

Covers connector registry, policy registry, financial data source catalog,
active universe planning and scheduling, persona source provisioning reconciliation,
controller readback, and schemas.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import logging
import time
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Header, HTTPException

from ..active_universe import (
    DEFAULT_SOURCE_UPDATE_RULES,
    FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS,
    build_active_universe_job_fanout,
    build_active_universe_update_plan,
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
logger = logging.getLogger(__name__)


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

    def _finmind_gate_watermarks() -> dict[str, str | None]:
        store = getattr(runtime, "store", None)
        if store is None:
            return {}
        out: dict[str, str | None] = {}
        for cid in FINMIND_GATE_FUNDAMENTAL_CONNECTOR_DATASETS:
            wm = store.get_watermark(cid)
            out[cid] = wm.value if wm is not None else None
        return out

    @router.post("/api/source-ingest/active-universe/plan")
    def active_universe_plan(request: ActiveUniversePlanRequest) -> dict[str, Any]:
        try:
            rules = [rule.to_domain() for rule in request.rules] if request.rules else DEFAULT_SOURCE_UPDATE_RULES
            return build_active_universe_update_plan(
                [member.to_domain() for member in request.members],
                rules=rules,
                market_data_storage_root=getattr(runtime, "MARKET_DATA_STORAGE_ROOT", None),
                connector_watermarks=_finmind_gate_watermarks(),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/source-ingest/active-universe/schedule")
    def active_universe_schedule(
        request: ActiveUniverseScheduleRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        total_started = time.monotonic()
        watermarks_ms = 0.0
        fanout_ms = 0.0
        reconcile_lock_wait_ms = 0.0
        source_execution_lock_wait_ms = 0.0
        lock_wait_ms = 0.0
        enqueue_ms = 0.0
        fanout_timing: dict[str, Any] = {}
        requested_connectors = sorted({rule.connector_id for rule in request.rules}) if request.rules else []

        def _build_phase_timing() -> dict[str, Any]:
            return {
                "total_ms": round((time.monotonic() - total_started) * 1000.0, 3),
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
        ) -> None:
            logger.info(
                "active_universe_schedule outcome=%s run_date=%s enqueue=%s connectors=%s "
                "rule_count=%d job_count=%d enqueued_count=%d total_ms=%.3f watermarks_ms=%.3f "
                "fanout_ms=%.3f gate_ranking_ms=%.3f ranking_cache_state=%s ranking_status=%s "
                "plan_ms=%.3f reconcile_lock_wait_ms=%.3f source_execution_lock_wait_ms=%.3f "
                "lock_wait_ms=%.3f enqueue_ms=%.3f",
                outcome,
                request.run_date,
                request.enqueue,
                ",".join(requested_connectors) if requested_connectors else "default",
                len(request.rules) if request.rules else len(DEFAULT_SOURCE_UPDATE_RULES),
                job_count,
                enqueued_count,
                float(phase_timing["total_ms"]),
                float(phase_timing["watermarks_ms"]),
                float(phase_timing["fanout_ms"]),
                float(phase_timing["gate_ranking_ms"]),
                phase_timing["ranking_cache_state"],
                phase_timing["ranking_status"],
                float(phase_timing["plan_ms"]),
                float(phase_timing["authoritative_reconcile_lock_wait_ms"]),
                float(phase_timing["source_execution_lock_wait_ms"]),
                float(phase_timing["lock_wait_ms"]),
                float(phase_timing["enqueue_ms"]),
            )

        try:
            rules = [rule.to_domain() for rule in request.rules] if request.rules else DEFAULT_SOURCE_UPDATE_RULES
            wm_started = time.monotonic()
            connector_watermarks = _finmind_gate_watermarks()
            watermarks_ms = (time.monotonic() - wm_started) * 1000.0
            fanout_started = time.monotonic()
            fanout = build_active_universe_job_fanout(
                [member.to_domain() for member in request.members],
                rules=rules,
                run_date=request.run_date,
                default_max_symbols_per_job=request.default_max_symbols_per_job,
                market_data_storage_root=getattr(runtime, "MARKET_DATA_STORAGE_ROOT", None),
                connector_watermarks=connector_watermarks,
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
        skipped: list[dict[str, Any]] = list(fanout["skipped"])
        if request.enqueue:
            try:
                reconcile_wait_started = time.monotonic()
                with runtime.authoritative_reconcile_lock:
                    reconcile_lock_wait_ms = (time.monotonic() - reconcile_wait_started) * 1000.0
                    exec_wait_started = time.monotonic()
                    with runtime.source_execution_lock:
                        source_execution_lock_wait_ms = (time.monotonic() - exec_wait_started) * 1000.0
                        lock_wait_ms = reconcile_lock_wait_ms + source_execution_lock_wait_ms
                        enqueue_started = time.monotonic()
                        try:
                            managed_job_ids = {
                                str(job["connector_id"])
                                for job in fanout["jobs"]
                                if (
                                    (config := runtime.connector_store.get_config(str(job["connector_id"]))) is not None
                                    and runtime._is_controller_owned(config.connector)
                                )
                            }
                            if managed_job_ids:
                                runtime._require_controller_authorization(
                                    authorization,
                                    operation="controller-owned active-universe scheduling",
                                )
                            now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                            for job in fanout["jobs"]:
                                connector_id = str(job["connector_id"])
                                config = runtime.connector_store.get_config(connector_id)
                                if config is None:
                                    skipped.append({**job, "reason": "connector-config-missing"})
                                    continue
                                if config.connector.status == ConnectorStatus.DISABLED:
                                    skipped.append({**job, "reason": "connector-disabled"})
                                    continue
                                frontier_max_attempts = (
                                    1
                                    if is_intraday_minute_store_job(connector_id, job)
                                    else runtime.FRONTIER_MAX_ATTEMPTS
                                )
                                frontier = runtime.store.enqueue_frontier(
                                    connector_id=connector_id,
                                    trace_id=request.trace_id or f"active-universe-{connector_id}-{request.run_date}",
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
                )
                raise

        phase_timing = _build_phase_timing()
        _log_phase_timing(
            "ok",
            phase_timing,
            job_count=len(fanout["jobs"]),
            enqueued_count=len(enqueued),
        )

        return {
            **fanout,
            "enqueued": enqueued,
            "skipped": skipped,
            "phase_timing": phase_timing,
            "summary": {
                **fanout["summary"],
                "enqueued_count": len(enqueued),
                "skipped_count": len(skipped),
            },
        }

    @router.get("/api/source-ingest/schemas/source-record")
    def source_record_schema() -> dict[str, Any]:
        return runtime._source_record_schema()

    return router
