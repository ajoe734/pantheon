"""Deployable source-ingest service composition root and entrypoint.

Assembles the Source Ingestion runtime, registers health and version probes,
and mounts the five route family routers.
"""

from __future__ import annotations

import os
import time

_MODULE_IMPORT_STARTED = time.monotonic()

from typing import Any

from fastapi import FastAPI

from services.foundation.health import register_fastapi_health_routes

from .routers import (
    create_catalog_controller_router,
    create_ingest_operations_router,
    create_management_router,
    create_observability_router,
    create_proposals_router,
)
from .runtime import SourceIngestionRuntime, StartupClock, create_runtime


def create_app(runtime: SourceIngestionRuntime | None = None) -> FastAPI:
    """Create and compose the FastAPI application instance with all routers."""
    if runtime is None:
        runtime = create_runtime()

    app = FastAPI(title="Pantheon Source Ingest Service", version="0.1.0")

    def _source_freshness_dependency() -> dict[str, Any]:
        # A dead scheduler must fail readiness. Stale individual connectors
        # (e.g. daily Taiwan feeds on weekends) are reported but never flip it.
        freshness = dict(runtime._source_freshness_readiness())
        if freshness.get("controller_stale"):
            freshness["status"] = "degraded"
        return freshness

    register_fastapi_health_routes(
        app,
        "pantheon-source-ingest",
        dependencies=lambda: {
            "source_search_posture": runtime.PRODUCTION_POSTURE.to_dict(),
            "source_freshness": _source_freshness_dependency(),
            # Fixed cost: a flag, no journal read. "starting" keeps /readyz at 503 until the first sweep is done.
            "snapshot_lookup": {"status": "ok" if runtime.snapshot_lookup_ready else "degraded", "warm": runtime.snapshot_lookup_ready},
        },
        metrics=lambda: runtime._source_runtime_metrics(),
        details=lambda: {
            "store_path": str(runtime.SCHEDULE_STORE_PATH),
            "connector_store_path": str(runtime.CONNECTOR_STORE_PATH),
            "source_evidence_path": str(runtime.SOURCE_EVIDENCE_STORE_PATH),
            "market_data_storage_root": str(runtime.MARKET_DATA_STORAGE_ROOT),
            "latest_market_snapshot_path": str(runtime.LATEST_MARKET_SNAPSHOT_PATH),
            "market_snapshot_max_closes": runtime.MARKET_SNAPSHOT_MAX_CLOSES,
            "market_snapshot_store": runtime.latest_market_snapshot_store.store_mode,
            "dlq_path": str(runtime.DLQ_STORE_PATH),
            "audit_path": str(runtime.AUDIT_STORE_PATH),
            "scheduler_max_concurrency": runtime.SCHEDULER_MAX_CONCURRENCY,
            "frontier_max_attempts": runtime.FRONTIER_MAX_ATTEMPTS,
            "frontier_backoff_seconds": runtime.FRONTIER_BACKOFF_SECONDS,
            "source_search_posture": runtime.PRODUCTION_POSTURE.to_dict(),
        },
    )

    @app.get("/health")
    def health() -> dict[str, Any]:
        runtime_metrics = runtime._source_runtime_metrics()
        return {
            "status": "ok",
            "service": "pantheon-source-ingest",
            "store_path": str(runtime.SCHEDULE_STORE_PATH),
            "connector_store_path": str(runtime.CONNECTOR_STORE_PATH),
            "source_evidence_path": str(runtime.SOURCE_EVIDENCE_STORE_PATH),
            "market_data_storage_root": str(runtime.MARKET_DATA_STORAGE_ROOT),
            "latest_market_snapshot_path": str(runtime.LATEST_MARKET_SNAPSHOT_PATH),
            "market_snapshot_store": runtime.latest_market_snapshot_store.store_mode,
            "dlq_path": str(runtime.DLQ_STORE_PATH),
            "audit_path": str(runtime.AUDIT_STORE_PATH),
            **runtime_metrics,
            "scheduler_max_concurrency": runtime.SCHEDULER_MAX_CONCURRENCY,
            "frontier_max_attempts": runtime.FRONTIER_MAX_ATTEMPTS,
            "frontier_backoff_seconds": runtime.FRONTIER_BACKOFF_SECONDS,
            "source_search_posture": runtime.PRODUCTION_POSTURE.to_dict(),
            "posture_alert_count": runtime.PRODUCTION_POSTURE.alert_count(),
        }

    app.include_router(create_ingest_operations_router(runtime))
    app.include_router(create_catalog_controller_router(runtime))
    app.include_router(create_proposals_router(runtime))
    app.include_router(create_observability_router(runtime))
    app.include_router(create_management_router(runtime))

    return app


# Default singleton runtime and application composition.  The import clock covers everything from this module's
# first line to the app object uvicorn serves; the runtime clock inside it logs one line per cold-start stage.
_import_clock = StartupClock(emit=os.getenv("SOURCE_INGEST_STARTUP_STAGE_LOG", "1") != "0")
_import_clock.started = _MODULE_IMPORT_STARTED
_import_clock.record("module_import", time.monotonic() - _MODULE_IMPORT_STARTED, {})
runtime = create_runtime()
app = create_app(runtime)
_import_clock.total("app_ready")
