"""Ingest operations router for Source Ingestion.

Covers connectors, jobs, source records, evidence, crawl frontier, DLQ, schedules,
market snapshots, and audit logging.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Sequence

from fastapi import APIRouter, Header, HTTPException, Query

from services.runtime_auth_inbound import AuthError, AuthContext, validate_request_auth

from services.foundation import ActorRef, ActorType, DeadLetterStatus
from services.knowledge.evidence.models import EvidenceValidationError

from ..api_models import (
    ConfigureConnectorRequest,
    ReplayDlqRequest,
    ReplayFrontierRequest,
    RunScheduledRequest,
    SetConnectorLifecycleRequest,
    SetScheduleRequest,
    SourceRecordIngestRequest,
    TriggerIngestJobRequest,
)
from ..connectors import SourceEvidenceError, SourceRecord
from ..connectors.agora_owner import AGORA_PLATFORM_SOURCE_CONNECTOR_ID, check_record_access
from ..pg_store import SOURCE_RECORD_PAGE_MAX, read_source_records_page
from ..daily_bars_reader import (
    MAX_WINDOW_CLOSES, SNAPSHOT_CLOSES, DailyBarsReader, DailyBarsReadLimit, join_snapshot_with_daily_bars,
)
from ..requirement_state import (
    DAILY_SNAPSHOT_DATASET,
    MarketSnapshotStateError,
    RequirementStateError,
    snapshot_dataset_for_frequency,
    DERIVED_ON_READ_SNAPSHOT_DATASETS,
    MINUTE_SNAPSHOT_DATASET,
    NOT_STORED_DERIVE_ON_READ,
)

if TYPE_CHECKING:
    from ..runtime import SourceIngestionRuntime

_SOURCE_INGEST_READ_ROLES: tuple[str, ...] = ("source_ingest_reader", "operator", "admin", "persona.admin", "viewer")
_SOURCE_INGEST_WRITE_ROLES: tuple[str, ...] = ("operator", "admin", "persona.admin")
_SOURCE_RECORD_PAGE_DEFAULT = 200
_SOURCE_RECORD_PAGE_MAX = SOURCE_RECORD_PAGE_MAX
_JOBS_DEFAULT_PAGE_SIZE = 100
_JOBS_MAX_PAGE_SIZE = 250


def _source_read_tenant(
    authorization: str | None, requested: str | None, *,
    required_roles: Sequence[str] = _SOURCE_INGEST_READ_ROLES, required_source: str | None = None,
) -> str:
    return _source_read_scope(authorization, requested, required_roles=required_roles, required_source=required_source)[0]


def _source_read_scope(
    authorization: str | None, requested: str | None, *,
    required_roles: Sequence[str] = _SOURCE_INGEST_READ_ROLES, required_source: str | None = None,
) -> tuple[str, AuthContext]:
    try:
        context: AuthContext = validate_request_auth(
            authorization=authorization,
            required_roles=required_roles,
            env={**os.environ, "PANTHEON_RUNTIME_AUTH_MODE": "strict"},
        )
    except AuthError as exc:
        raise HTTPException(status_code=503 if exc.status_code >= 500 else exc.status_code, detail={"code": exc.code, "message": exc.message}) from exc
    claims = context.claims
    if required_source is not None:
        sources = claims.get("data_sources")
        if context.token_kind != "jwt" or not isinstance(sources, list) or required_source not in sources:
            raise HTTPException(status_code=403, detail={"code": "DATASET_NOT_ENTITLED"})
    primary = ("tenant_id", "tenantId", "tenant.id", "tid", "org_id", "organization.id", "organization_id")

    def collect(paths: tuple[str, ...]) -> list[str]:
        found: list[str] = []
        for path in paths:
            value: Any = claims
            for part in path.split("."):
                value = value.get(part) if isinstance(value, dict) else None
            for item in value if isinstance(value, (list, tuple, set)) else (value,):
                text = str(item or "").strip()
                if text and text not in found: found.append(text)
        return found

    scoped = collect(primary)
    allowed = collect(("allowed_tenants", "allowedTenants", "tenant_ids", "tenantIds", "tenants", *primary))
    default = str(os.getenv("SOURCE_INGEST_DEFAULT_TENANT_ID") or os.getenv("PANTHEON_TENANT_ID") or "").strip()
    tenant = str(requested or "").strip() or (default if default in allowed else "")
    if not tenant and len(scoped or allowed) == 1: tenant = (scoped or allowed)[0]
    if not tenant or tenant == "*" or ("*" not in allowed and tenant not in allowed):
        raise HTTPException(status_code=403, detail={"code": "TENANT_SCOPE_DENIED", "message": "An explicitly admitted tenant is required"})
    return tenant, context


def _require_connector_tenant(authorization: str | None, connector: Any) -> str:
    tenant = str(connector.metadata.get("tenant_id") or "").strip() or None
    if not tenant:
        raise HTTPException(status_code=403, detail={"code": "TENANT_SCOPE_DENIED", "message": "Connector has no bound tenant"})
    return _source_read_tenant(authorization, tenant, required_roles=_SOURCE_INGEST_WRITE_ROLES)


def _guard_job_mutation(
    runtime: SourceIngestionRuntime,
    connector_id: str,
    authorization: str | None,
    proposed: Any = None,
    proposed_request_connector: Any = None,
) -> None:
    if runtime._is_controller_owned(proposed):
        return
    existing_config = runtime.connector_store.get_config(connector_id) if connector_id else None
    existing_connector = existing_config.connector if existing_config is not None else None
    if runtime._is_controller_owned(existing_connector):
        return

    canonical_tenant = str(existing_connector.metadata.get("tenant_id") or "").strip() if existing_connector is not None else None
    if canonical_tenant:
        resolved_tenant = _require_connector_tenant(authorization, existing_connector)
        if proposed is not None:
            proposed_tenant = str(proposed.metadata.get("tenant_id") or "").strip() or None
            if proposed_tenant != canonical_tenant:
                raise HTTPException(
                    status_code=403,
                    detail={"code": "TENANT_SCOPE_DENIED", "message": "Cannot mutate connector owned by another tenant"},
                )
        if proposed_request_connector is not None:
            proposed_request_connector.metadata["tenant_id"] = resolved_tenant
    elif existing_connector is None and proposed is not None:
        proposed_tenant = str(proposed.metadata.get("tenant_id") or "").strip() or None
        if proposed_tenant:
            resolved_tenant = _source_read_tenant(
                authorization,
                proposed_tenant,
                required_roles=_SOURCE_INGEST_WRITE_ROLES,
            )
            if proposed_request_connector is not None:
                proposed_request_connector.metadata["tenant_id"] = resolved_tenant
    elif existing_connector is not None and not canonical_tenant and proposed is not None:
        proposed_tenant = str(proposed.metadata.get("tenant_id") or "").strip() or None
        if proposed_tenant:
            raise HTTPException(
                status_code=403,
                detail={"code": "TENANT_SCOPE_DENIED", "message": "Cannot mutate connector owned by another tenant"},
            )


_EVIDENCE_PAGE_DEFAULT = 200
_EVIDENCE_PAGE_MAX = 500


def _owned_evidence_read(repository: Any, method: str, tenant: str, record_id: str | None = None):
    try:
        reader = getattr(repository, method)
        return reader(tenant_id=tenant) if record_id is None else reader(record_id, tenant_id=tenant)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Source evidence owner unavailable") from exc


def _can_read_evidence(repository: Any, tenant: str, context: AuthContext, row: Any) -> bool:
    """Authorize derived rows against each private source, including mixed-owner bundles."""
    source_ids = row.source_ids if hasattr(row, "source_ids") else (row.source_id,)
    private = (getattr(row, "connector_id", None) == AGORA_PLATFORM_SOURCE_CONNECTOR_ID
               or row.metadata.get("connector_id") == AGORA_PLATFORM_SOURCE_CONNECTOR_ID)
    for source_id in source_ids:
        if not private and not source_id.startswith("agora:"):
            continue
        if not source_id.startswith(f"agora:{tenant}:"):
            return False
        source = row if isinstance(row, SourceRecord) else _owned_evidence_read(
            repository, "get_source_record", tenant, source_id,
        )
        if source is None or source.connector_id != AGORA_PLATFORM_SOURCE_CONNECTOR_ID:
            return False
        # A default actor assigned to a subject-less token cannot prove ownership.
        owner = str(context.claims.get("sub") or context.claims.get("actor_id") or "").strip()
        if not check_record_access(source, tenant_id=tenant, user_id=owner, roles=context.roles):
            return False
    return True


MAX_HISTORY_AVAILABILITY_SYMBOLS = 100


def _taipei_trade_date(event_time: str) -> str:
    """Trade date of a stored point: stored times are UTC, the daily bars calendar is Asia/Taipei."""
    from datetime import datetime, timedelta, timezone

    parsed = datetime.fromisoformat(str(event_time).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.date().isoformat()
    return parsed.astimezone(timezone(timedelta(hours=8))).date().isoformat()



# AGORA-SERVANT-DATA-TOOLS-20261127: bounded owner read of the keyed ``tw_broker_top`` dataset.
BROKER_FLOW_CONNECTOR_ID = "tw-finmind-broker-daily-report"
BROKER_FLOW_MAX_SYMBOLS = 20
BROKER_FLOW_MAX_SESSIONS = 10
BROKER_FLOW_MAX_RANK = 20
BROKER_FLOW_MAX_ROWS = 2000


def _broker_flow_row(record: dict[str, Any]) -> dict[str, Any] | None:
    meta = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    normalized = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), dict) else {}

    def pick(*keys: str) -> Any:
        # Whole-market rows keep their fields under normalized_row; older partitions
        # keep them directly in metadata. Match parse_tw_broker_top_record precedence.
        for src in (normalized, meta, record):
            for key in keys:
                val = src.get(key)
                if val not in (None, ""):
                    return val
        return None

    side = str(pick("side", "direction") or "").strip().lower()
    symbol = str(pick("symbol", "stock_id", "code", "symbol_canonical") or "").strip().upper().split(".", 1)[0]
    trade_date = str(pick("date", "trade_date", "as_of_date", "event_time") or "")[:10]
    if side not in {"buy", "sell"} or not symbol or not trade_date:
        return None
    try:
        rank = int(pick("rank", "broker_rank") or 0)
        buy_qty = int(pick("buy_qty", "buy") or 0)
        sell_qty = int(pick("sell_qty", "sell") or 0)
        net_raw = pick("net_qty", "net")
        net_qty = int(net_raw) if net_raw is not None else buy_qty - sell_qty
    except (TypeError, ValueError):
        return None
    return {
        "date": trade_date,
        "symbol": symbol,
        "side": side,
        "rank": rank,
        "broker": str(pick("broker", "securities_trader", "broker_id") or f"broker-{rank}"),
        "broker_id": str(pick("broker_id", "securities_trader_id") or "") or None,
        "buy_qty": buy_qty,
        "sell_qty": sell_qty,
        "net_qty": net_qty,
        "unit": "shares",
        "source_id": str(record.get("source_id") or meta.get("source_id") or "") or None,
        "available_time": pick("available_time"),
        "source": str(pick("source", "provider", "connector_id") or "tw_broker_top"),
    }


def create_ingest_operations_router(runtime: SourceIngestionRuntime) -> APIRouter:
    router = APIRouter(tags=["ingest-operations"])

    @router.get("/api/source-ingest/snapshots/latest")
    def get_latest_market_snapshot(
        symbol: str, frequency: str = "1d", min_closes: int | None = Query(default=None, ge=1, le=504)
    ) -> dict[str, Any]:
        """Return the one Source-owned, already-stored normalized snapshot.

        This is intentionally a read-only projection lookup. It does not invoke
        a connector, call any provider, or schedule ingestion work.

        ``frequency`` selects the dataset-isolated snapshot (default ``1d``, the
        unchanged daily behaviour). Unknown values are rejected; a frequency with no
        projected snapshot is a 404 and never falls back to another frequency.
        """
        try:
            dataset = snapshot_dataset_for_frequency(frequency)
        except MarketSnapshotStateError as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": "unsupported_snapshot_frequency", "frequency": frequency, "detail": str(exc)},
            ) from exc
        if dataset in DERIVED_ON_READ_SNAPSHOT_DATASETS:
            # Aggregated frequencies are derived from tw_price_1m on read and never stored.
            raise HTTPException(
                status_code=404,
                detail={
                    "code": NOT_STORED_DERIVE_ON_READ,
                    "symbol": str(symbol or "").strip().upper(),
                    "frequency": frequency,
                    "derive_from": MINUTE_SNAPSHOT_DATASET,
                },
            )
        try:
            universe = getattr(runtime, "snapshot_universe", None)
            if dataset == DAILY_SNAPSHOT_DATASET and universe is not None:
                snapshot = universe.snapshot_for_request(symbol)
            else:
                snapshot = runtime.latest_market_snapshot_store.get(symbol, dataset)
            if snapshot is not None:
                public = snapshot.to_public_dict(requested_symbol=symbol)
        except (MarketSnapshotStateError, RequirementStateError) as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "market_snapshot_store_unavailable",
                    "symbol": str(symbol or "").strip(),
                    "detail": str(exc),
                },
            ) from exc
        if snapshot is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "market_snapshot_not_found",
                    "symbol": str(symbol or "").strip().upper(),
                    **({} if frequency == "1d" else {"frequency": frequency}),
                },
            )
        if min_closes is not None and min_closes > SNAPSHOT_CLOSES and dataset == DAILY_SNAPSHOT_DATASET:
            # Older part from daily bars; the record itself is never enlarged. <=60 or absent: as before.
            reader = getattr(runtime, "_min_closes_reader", None)
            if reader is None:
                try:
                    reader = DailyBarsReader(runtime.MARKET_DATA_STORAGE_ROOT)
                except Exception:  # noqa: BLE001 - e.g. pyarrow missing: reported as history_insufficient
                    reader = None
                runtime._min_closes_reader = reader
            points = [(_taipei_trade_date(p.event_time), p.close) for p in snapshot.points]
            joined = join_snapshot_with_daily_bars(reader, snapshot.symbol, points, min_closes)
            public["window_source"] = joined["window_source"]
            if joined["closes"] is None:
                public.update(
                    closes=[], reason=joined["reason"], requested=joined["requested"],
                    available=joined["available"], first_available_date=joined["first_available_date"],
                    detail=joined["detail"],
                )
            else:
                public["closes"] = joined["closes"]
        return public

    @router.get("/api/source-ingest/history/daily-bars")
    def get_daily_bars(
        dataset_ref: Literal["tw_price_daily", "tw_price_volume"], frequency: Literal["1d"],
        symbol: str = Query(..., min_length=1, max_length=64),
        start: str = Query(..., max_length=40), end: str = Query(..., max_length=40),
        cutoff: str = Query(..., max_length=40),
        warmup_bars: int = Query(..., ge=0, lt=MAX_WINDOW_CLOSES),
        limit: int = Query(..., ge=1, le=MAX_WINDOW_CLOSES),
        authorization: str | None = Header(default=None),
        tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        """Read dated OHLCV only from the existing daily partitions, never a connector."""
        _source_read_tenant(authorization, tenant_id, required_source="market.ohlcv")
        try:
            bounds = [datetime.fromisoformat(t.replace("Z", "+00:00")) for t in (start, end, cutoff)]
        except ValueError as exc:
            raise HTTPException(status_code=422, detail={"code": "invalid_daily_window"}) from exc
        try:
            reader = getattr(runtime, "_min_closes_reader", None)
            if reader is None:
                reader = runtime._min_closes_reader = DailyBarsReader(runtime.MARKET_DATA_STORAGE_ROOT)
            window = reader.read_daily_window(symbol, *bounds, warmup_bars, limit)
        except DailyBarsReadLimit as exc:
            raise HTTPException(status_code=422, detail={"code": "invalid_daily_window"}) from exc
        except Exception as exc:
            raise HTTPException(status_code=503, detail={"code": "daily_bars_unavailable"}) from exc
        return {
            "schema_version": "daily_bars.window.v1",
            "query": {"dataset_ref": dataset_ref, "symbol": symbol, "frequency": frequency,
                      "start": start, "end": end, "cutoff": cutoff, "warmup_bars": warmup_bars, "limit": limit},
            **window,
        }

    @router.get("/api/source-ingest/history/availability")
    def get_history_availability(symbols: str = Query(..., min_length=1)) -> dict[str, Any]:
        """Governed daily history per symbol (first date, last date, count) from the daily bars manifests.

        Read-only; opens only the symbol column of the row groups that can hold a requested symbol and
        caches presence per date. ``2330``, ``2330.TW`` and ``2330.TWSE`` resolve to the stored identity.
        """
        from ..daily_bars_reader import DailyBarsReadLimit
        from ..daily_bars_store import DailyBarsError
        from ..snapshot_universe import member_key

        requested = list(dict.fromkeys(s.strip() for s in symbols.split(",") if s.strip()))
        if not requested:
            raise HTTPException(status_code=422, detail={"code": "symbols_required"})
        if len(requested) > MAX_HISTORY_AVAILABILITY_SYMBOLS:
            raise HTTPException(status_code=422, detail={
                "code": "too_many_symbols", "limit": MAX_HISTORY_AVAILABILITY_SYMBOLS, "requested": len(requested)})
        reader = getattr(runtime, "_min_closes_reader", None)
        if reader is None:
            try:
                reader = DailyBarsReader(runtime.MARKET_DATA_STORAGE_ROOT)
            except Exception as exc:  # noqa: BLE001 - e.g. pyarrow missing
                raise HTTPException(status_code=503, detail={"code": "daily_bars_unavailable", "detail": str(exc)}) from exc
            runtime._min_closes_reader = reader
        candidates: dict[str, list[str]] = {}
        for sym in requested:
            code = member_key(sym)
            candidates[sym] = list(dict.fromkeys(
                [sym.upper()] + [f"{code}.{suffix}" for suffix in ("TW", "TWSE", "TWO")]))
        try:
            found = reader.availability(sorted({c for cs in candidates.values() for c in cs}))
        except (DailyBarsError, DailyBarsReadLimit) as exc:
            raise HTTPException(status_code=503, detail={"code": "daily_bars_unavailable", "detail": str(exc)}) from exc
        result: dict[str, Any] = {}
        for sym, names in candidates.items():
            best = max((found[n] | {"stored_symbol": n} for n in names), key=lambda r: r["count"])
            result[sym] = best if best["count"] else {"first_date": None, "last_date": None, "count": 0}
        return {"schema_version": "history_availability.v1", "symbols": result}

    @router.post("/api/source-ingest/snapshots/universe/sweep")
    def sweep_snapshot_universe() -> dict[str, Any]:
        """Adopt/refresh active-universe membership and withdraw non-members (idempotent)."""
        try:
            return runtime.snapshot_universe.initialize()
        except (MarketSnapshotStateError, OSError) as exc:
            raise HTTPException(
                status_code=503, detail={"code": "snapshot_universe_unavailable", "detail": str(exc)}
            ) from exc

    @router.post("/api/source-ingest/candidate-pool-market")
    def build_candidate_pool_market_input(body: dict[str, Any]) -> dict[str, Any]:
        """Read-only ``candidate_pool_market.v1`` (all_governed_tw) from stored normalized datasets.

        ``body.inputs`` is the screen rule's declared catalogue inputs. No connector
        or provider is invoked. A missing dataset/field is 404 ``needs_data`` naming it.
        ``body.symbols`` (at most 60) is required only by the per-symbol institutional-flow
        datasets; malformed or too many symbols are 422 ``invalid_symbols``.
        """
        from ..candidate_pool_market_feed import (
            CandidatePoolMarketNeedsData,
            CandidatePoolMarketSymbolsError,
            build_candidate_pool_market,
        )

        inputs = body.get("inputs") if isinstance(body, dict) else None
        if not isinstance(inputs, list) or not all(
            isinstance(i, dict) and all(isinstance(i.get(k), str) and i[k] for k in ("name", "dataset", "field"))
            for i in inputs
        ):
            raise HTTPException(status_code=422, detail={"code": "invalid_inputs"})
        try:
            day = body.get("decision_day")
            return build_candidate_pool_market(
                runtime.MARKET_DATA_STORAGE_ROOT, inputs, decision_day=day if isinstance(day, str) else None,
                symbols=body.get("symbols"))
        except CandidatePoolMarketSymbolsError as exc:
            raise HTTPException(
                status_code=422, detail={"code": "invalid_symbols", "detail": str(exc)}) from exc
        except CandidatePoolMarketNeedsData as exc:
            raise HTTPException(
                status_code=404,
                detail={"code": "needs_data", "dataset": exc.dataset, "detail": exc.detail},
            ) from exc

    @router.post("/api/source-ingest/connectors", status_code=201)
    def configure_connector(
        request: ConfigureConnectorRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            with runtime.authoritative_reconcile_lock:
                proposed = request.connector.to_domain()
                existing_config = runtime.connector_store.get_config(proposed.connector_id)
                existing_connector = existing_config.connector if existing_config is not None else None
                if runtime._is_controller_owned(proposed) or runtime._is_controller_owned(existing_connector):
                    runtime._fence_managed_connector_mutation(
                        proposed.connector_id,
                        authorization,
                        operation="controller-owned connector configuration",
                        proposed_connector=proposed,
                    )
                else:
                    explicit_tenant = str(proposed.metadata.get("tenant_id") or "").strip() or None
                    resolved_tenant = _source_read_tenant(
                        authorization,
                        explicit_tenant,
                        required_roles=_SOURCE_INGEST_WRITE_ROLES,
                    )
                    if existing_connector is not None:
                        existing_tenant = str(existing_connector.metadata.get("tenant_id") or "").strip() or None
                        if not existing_tenant:
                            raise HTTPException(
                                status_code=403,
                                detail={"code": "TENANT_SCOPE_DENIED", "message": "Connector has no bound tenant"},
                            )
                        if existing_tenant != resolved_tenant:
                            raise HTTPException(
                                status_code=403,
                                detail={"code": "TENANT_SCOPE_DENIED", "message": "Cannot mutate connector owned by another tenant"},
                            )
                    request.connector.metadata["tenant_id"] = resolved_tenant
                return runtime._configure_connector(request)
        except SourceEvidenceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/source-ingest/connectors")
    def list_connectors() -> dict[str, Any]:
        return {
            "connectors": [
                {
                    "connector": config.connector.to_dict(),
                    "fetch": dict(config.fetch),
                    "state": runtime.connector_store.get_fetch_state(config.connector.connector_id),
                    "updated_at": config.updated_at,
                }
                for config in runtime.connector_store.list_configs()
            ]
        }

    @router.get("/api/source-ingest/connectors/{connector_id}")
    def get_connector(connector_id: str) -> dict[str, Any]:
        config = runtime.connector_store.get_config(connector_id)
        if config is None:
            raise HTTPException(status_code=404, detail="connector config not found")
        return {
            "connector": config.connector.to_dict(),
            "fetch": dict(config.fetch),
            "state": runtime.connector_store.get_fetch_state(connector_id),
            "updated_at": config.updated_at,
        }

    @router.put("/api/source-ingest/connectors/{connector_id}/lifecycle")
    def set_connector_lifecycle(
        connector_id: str,
        request: SetConnectorLifecycleRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        try:
            with runtime.authoritative_reconcile_lock:
                config = runtime.connector_store.get_config(connector_id)
                if config is None:
                    raise HTTPException(status_code=404, detail="connector config not found")
                if runtime._is_controller_owned(config.connector):
                    runtime._fence_managed_connector_mutation(
                        connector_id,
                        authorization,
                        operation="controller-owned connector lifecycle mutation",
                    )
                else:
                    _require_connector_tenant(authorization, config.connector)
                return runtime._set_connector_lifecycle(connector_id, request)
        except SourceEvidenceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/source-ingest/jobs", status_code=201)
    def trigger_job(
        request: TriggerIngestJobRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        with runtime.authoritative_reconcile_lock:
            connector_id = request.connector.connector_id if request.connector is not None else str(request.connector_id or "")
            proposed = request.connector.to_domain() if request.connector is not None else None
            runtime._fence_managed_connector_mutation(
                connector_id,
                authorization,
                operation="controller-owned connector ingest mutation",
                proposed_connector=proposed,
            )
            _guard_job_mutation(
                runtime,
                connector_id,
                authorization,
                proposed=proposed,
                proposed_request_connector=request.connector,
            )
            return runtime.pipeline.run_ingest_request(request)

    @router.post("/api/source-ingest/source-records", status_code=201)
    def ingest_source_records(
        request: SourceRecordIngestRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        if not request.records:
            raise HTTPException(status_code=400, detail="records is required for SourceRecord ingest")
        with runtime.authoritative_reconcile_lock:
            connector_id = request.connector.connector_id if request.connector is not None else str(request.connector_id or "")
            proposed = request.connector.to_domain() if request.connector is not None else None
            runtime._fence_managed_connector_mutation(
                connector_id,
                authorization,
                operation="controller-owned connector source-record mutation",
                proposed_connector=proposed,
            )
            _guard_job_mutation(
                runtime,
                connector_id,
                authorization,
                proposed=proposed,
                proposed_request_connector=request.connector,
            )
            return runtime.pipeline.run_ingest_request(
                TriggerIngestJobRequest(
                    connector=request.connector,
                    connector_id=request.connector_id,
                    trace_id=request.trace_id,
                    trigger_type=request.trigger_type,
                    records=request.records,
                    next_watermark=request.next_watermark,
                )
            )

    @router.get("/api/source-ingest/jobs")
    def list_jobs(
        status: str | None = Query(default=None, description="Comma-separated run statuses; selects the bounded form"),
        page_size: int | None = Query(default=None, ge=1, le=_JOBS_MAX_PAGE_SIZE),
        page_token: str | None = None,
    ) -> dict[str, Any]:
        if status is not None or page_size is not None or page_token is not None:
            # Bounded form: newest first, filtered, paged; receipts only for the
            # returned runs.  The unbounded form below is kept for existing callers.
            try:
                offset = int(page_token) if page_token else 0
                if offset < 0:
                    raise ValueError
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="page_token is invalid") from exc
            limit = page_size or _JOBS_DEFAULT_PAGE_SIZE
            wanted = frozenset(part.strip().lower() for part in (status or "").split(",") if part.strip()) or None
            runs, receipts, total = runtime.store.list_runs_page(statuses=wanted, limit=limit, offset=offset)
            next_offset = offset + len(runs)
            return {
                "runs": [run.to_dict() for run in runs],
                "receipts": [receipt.to_dict() for receipt in receipts],
                "page_info": {
                    "total": total,
                    "page_size": limit,
                    "next_page_token": str(next_offset) if next_offset < total else None,
                },
            }
        return {
            "runs": [run.to_dict() for run in runtime.store.list_runs()],
            "receipts": [receipt.to_dict() for receipt in runtime.store.list_receipts()],
        }

    @router.get("/api/source-ingest/jobs/{ingest_run_id}")
    def get_job(ingest_run_id: str) -> dict[str, Any]:
        get_job_fn = getattr(runtime.store, "get_job", None)
        if callable(get_job_fn):
            run, receipt = get_job_fn(ingest_run_id)
        else:
            run = runtime.store.get_run(ingest_run_id)
            receipt = runtime.store.get_receipt(ingest_run_id) if run is not None else None
        if run is None:
            raise HTTPException(status_code=404, detail="ingest run not found")
        return {
            "run": run.to_dict(),
            "receipt": receipt.to_dict() if receipt is not None else None,
        }

    @router.get("/api/source-ingest/receipts")
    def list_ingest_receipts(connector_id: str | None = None) -> dict[str, Any]:
        return {"receipts": [receipt.to_dict() for receipt in runtime.store.list_receipts(connector_id=connector_id)]}

    @router.get("/api/source-ingest/receipts/{ingest_run_id}")
    def get_ingest_receipt(ingest_run_id: str) -> dict[str, Any]:
        receipt = runtime.store.get_receipt(ingest_run_id)
        if receipt is None:
            raise HTTPException(status_code=404, detail="ingest receipt not found")
        return {"receipt": receipt.to_dict()}

    @router.get("/api/source-ingest/watermarks/{connector_id}")
    def get_watermark(connector_id: str) -> dict[str, Any]:
        watermark = runtime.store.get_watermark(connector_id)
        if watermark is None:
            raise HTTPException(status_code=404, detail="source watermark not found")
        return {"watermark": watermark.to_dict()}

    @router.get("/api/source-ingest/frontier")
    def list_crawl_frontier(
        status: Literal["queued", "running", "done", "failed", "retry"] | None = None,
    ) -> dict[str, Any]:
        return {"frontier": [item.to_dict() for item in runtime.store.list_frontier(status=status)]}

    @router.post("/api/source-ingest/frontier/{frontier_id}/replay")
    def replay_frontier(frontier_id: str, request: ReplayFrontierRequest | None = None) -> dict[str, Any]:
        with runtime.source_execution_lock:
            try:
                trace_id = request.trace_id if request and request.trace_id else f"frontier-replay-{frontier_id}"
                runtime.store.replay_frontier(frontier_id, trace_id=trace_id)
                item = runtime.store.claim_frontier(frontier_id)
                result, evidence_refs, frontier, source_search_refresh = runtime.pipeline.run_frontier_item(item)
                return {**runtime.pipeline.result_payload(result, evidence_refs, source_search_refresh), "frontier": frontier.to_dict()}
            except (EvidenceValidationError, SourceEvidenceError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/source-ingest/source-records")
    def list_source_records(
        connector_id: str | None = Query(default=None, min_length=1, max_length=200),
        page_size: int | None = Query(default=None, ge=1, le=_SOURCE_RECORD_PAGE_MAX),
        page_token: str | None = Query(default=None, max_length=32),
        authorization: str | None = Header(default=None),
        tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        """Without ``connector_id``: the tenant's whole list (unchanged contract).

        With ``connector_id``: one bounded newest-first page of that connector's
        records (``page_size`` default 200, owner cap 1000) and an opaque
        ``next_page_token`` (null on the last page), served by the connector page
        index. Paging parameters without ``connector_id`` are rejected rather than
        silently returning the whole tenant list.
        """
        if connector_id is None:
            if page_size is not None or page_token is not None:
                raise HTTPException(status_code=400, detail="page_size/page_token require connector_id")
            tenant, context = _source_read_scope(authorization, tenant_id)
            records = _owned_evidence_read(runtime.evidence_repository, "list_source_records", tenant)
            return {"source_records": [r.to_dict() for r in records
                                       if _can_read_evidence(runtime.evidence_repository, tenant, context, r)]}
        connector = connector_id.strip()
        if not connector:
            raise HTTPException(status_code=400, detail="connector_id must be non-empty")
        try:
            cursor = int(page_token) if page_token else None
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid page_token") from None
        if cursor is not None and cursor < 0:
            raise HTTPException(status_code=400, detail="invalid page_token")
        tenant, context = _source_read_scope(authorization, tenant_id)
        size = page_size or _SOURCE_RECORD_PAGE_DEFAULT
        try:
            records, next_cursor = read_source_records_page(
                runtime.evidence_repository, tenant, connector_id=connector, limit=size, cursor=cursor
            )
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Source evidence owner unavailable") from exc
        return {
            "source_records": [r.to_dict() for r in records
                               if _can_read_evidence(runtime.evidence_repository, tenant, context, r)],
            "connector_id": connector,
            "page_size": size,
            "next_page_token": str(next_cursor) if next_cursor is not None else None,
        }

    @router.get("/api/source-ingest/source-records/{source_id}")
    def get_source_record(source_id: str, authorization: str | None = Header(default=None), tenant_id: str | None = Header(default=None, alias="X-Tenant-Id")) -> dict[str, Any]:
        tenant, context = _source_read_scope(authorization, tenant_id)
        source = _owned_evidence_read(runtime.evidence_repository, "get_source_record", tenant, source_id)
        if source is None:
            try:
                source = runtime.collector_market_record_from_partition(source_id, tenant)
            except Exception as exc:
                raise HTTPException(status_code=503, detail="Source normalized partition unavailable") from exc
        if source is None or not _can_read_evidence(runtime.evidence_repository, tenant, context, source):
            raise HTTPException(status_code=404, detail="source record not found")
        return {"source_record": source.to_dict()}

    @router.get("/api/source-ingest/evidence/items")
    def list_evidence_items(
        page_size: int = Query(default=_EVIDENCE_PAGE_DEFAULT, ge=1, le=_EVIDENCE_PAGE_MAX),
        page_token: str | None = Query(default=None),
        captured_from: str | None = Query(default=None),
        captured_before: str | None = Query(default=None),
        linked_entity_types: str | None = Query(default=None),
        include_summary: bool | None = Query(default=None),
        authorization: str | None = Header(default=None),
        tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        windowed = captured_from is not None or captured_before is not None
        if windowed:
            from services.knowledge.evidence.repository import _capture_datetime

            if any(v is not None and _capture_datetime(v) is None for v in (captured_from, captured_before)):
                raise HTTPException(status_code=400, detail="invalid captured_from/captured_before")
        try:
            offset = max(int(page_token), 0) if page_token else 0
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid page_token") from None
        tenant, context = _source_read_scope(authorization, tenant_id)
        entity_types = tuple(sorted({v.strip().lower() for v in linked_entity_types.split(",") if v.strip()})) if linked_entity_types is not None else None
        try:
            window_kwargs = {"captured_from": captured_from, "captured_before": captured_before} if windowed else {}
            if entity_types is not None:
                window_kwargs["linked_entity_types"] = entity_types
            items, total = runtime.evidence_repository.list_evidence_items_page(
                tenant_id=tenant, limit=page_size, offset=offset, **window_kwargs
            )
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Source evidence owner unavailable") from exc
        summary: dict[str, Any] | None = None
        summarize_fn = getattr(runtime.evidence_repository, "summarize_evidence_items", None)
        # Omission preserves the legacy summary contract. Ranking explicitly opts out.
        if include_summary is not False and callable(summarize_fn):
            try:
                raw_summary = summarize_fn(tenant_id=tenant)
                if isinstance(raw_summary, dict):
                    summary = raw_summary
            except Exception:
                summary = None
        next_offset = offset + page_size
        return {
            # Advance by the repository window even for a completely hidden page.
            "items": [r.to_dict() for r in items
                      if _can_read_evidence(runtime.evidence_repository, tenant, context, r)],
            "total": total,
            "page_size": page_size,
            "next_page_token": str(next_offset) if next_offset < total else None,
            "summary": summary,
            # Echoed only when the window was applied, so a caller can tell an
            # owner that honoured it from an older owner that ignored it. The
            # summary stays the whole-tenant population summary either way.
            **({"filters": {
                **({"captured_from": captured_from, "captured_before": captured_before} if windowed else {}),
                **({"linked_entity_types": list(entity_types)} if entity_types is not None else {}),
                **({"include_summary": include_summary} if include_summary is not None else {}),
            }} if windowed or entity_types is not None or include_summary is not None else {}),
        }

    @router.get("/api/source-ingest/evidence/items/{evidence_item_id}")
    def get_evidence_item(evidence_item_id: str, authorization: str | None = Header(default=None), tenant_id: str | None = Header(default=None, alias="X-Tenant-Id")) -> dict[str, Any]:
        tenant, context = _source_read_scope(authorization, tenant_id)
        item = _owned_evidence_read(runtime.evidence_repository, "get_evidence_item", tenant, evidence_item_id)
        if item is None or not _can_read_evidence(runtime.evidence_repository, tenant, context, item):
            raise HTTPException(status_code=404, detail="evidence item not found")
        return {"item": item.to_dict()}

    @router.get("/api/source-ingest/evidence/bundles")
    def list_evidence_bundles(authorization: str | None = Header(default=None), tenant_id: str | None = Header(default=None, alias="X-Tenant-Id")) -> dict[str, Any]:
        tenant, context = _source_read_scope(authorization, tenant_id)
        records = _owned_evidence_read(runtime.evidence_repository, "list_bundles", tenant)
        return {"bundles": [r.to_dict() for r in records
                            if _can_read_evidence(runtime.evidence_repository, tenant, context, r)]}

    @router.get("/api/source-ingest/evidence/bundles/{evidence_bundle_id}")
    def get_evidence_bundle(evidence_bundle_id: str, authorization: str | None = Header(default=None), tenant_id: str | None = Header(default=None, alias="X-Tenant-Id")) -> dict[str, Any]:
        tenant, context = _source_read_scope(authorization, tenant_id)
        bundle = _owned_evidence_read(runtime.evidence_repository, "get_bundle", tenant, evidence_bundle_id)
        if bundle is None or not _can_read_evidence(runtime.evidence_repository, tenant, context, bundle):
            raise HTTPException(status_code=404, detail="evidence bundle not found")
        return {"bundle": bundle.to_dict()}

    @router.get("/api/source-ingest/evidence/knowledge-objects")
    def list_knowledge_objects(authorization: str | None = Header(default=None), tenant_id: str | None = Header(default=None, alias="X-Tenant-Id")) -> dict[str, Any]:
        tenant, context = _source_read_scope(authorization, tenant_id)
        records = _owned_evidence_read(runtime.evidence_repository, "list_knowledge_objects", tenant)
        return {"knowledge_objects": [r.to_dict() for r in records
                                      if _can_read_evidence(runtime.evidence_repository, tenant, context, r)]}

    @router.get("/api/source-ingest/evidence/knowledge-objects/{knowledge_object_id}")
    def get_knowledge_object(knowledge_object_id: str, authorization: str | None = Header(default=None), tenant_id: str | None = Header(default=None, alias="X-Tenant-Id")) -> dict[str, Any]:
        tenant, context = _source_read_scope(authorization, tenant_id)
        knowledge_object = _owned_evidence_read(runtime.evidence_repository, "get_knowledge_object", tenant, knowledge_object_id)
        if knowledge_object is None or not _can_read_evidence(runtime.evidence_repository, tenant, context, knowledge_object):
            raise HTTPException(status_code=404, detail="knowledge object not found")
        return {"knowledge_object": knowledge_object.to_dict()}

    @router.get("/api/source-ingest/dlq")
    def list_dlq(
        status: Literal["pending", "replayed", "duplicate_skipped", "replay_failed", "schema_rejected"] | None = None,
    ) -> dict[str, Any]:
        entries = runtime.dead_letter_queue.entries(status=status)
        all_entries = runtime.dead_letter_queue.entries()
        status_counts = {
            item.value: sum(1 for entry in all_entries if entry.status == item)
            for item in DeadLetterStatus
        }
        unresolved_count = sum(
            status_counts[item.value]
            for item in (
                DeadLetterStatus.PENDING,
                DeadLetterStatus.REPLAY_FAILED,
                DeadLetterStatus.SCHEMA_REJECTED,
            )
        )
        return {
            "entries": [entry.to_dict() for entry in entries],
            "entry_count": len(entries),
            "pending_count": status_counts[DeadLetterStatus.PENDING.value],
            "unresolved_count": unresolved_count,
            "status_counts": status_counts,
        }

    @router.post("/api/source-ingest/dlq/replay")
    def replay_dlq(request: ReplayDlqRequest) -> dict[str, Any]:
        with runtime.source_execution_lock:
            before_entries = {
                entry.entry_id: entry
                for entry in runtime.pipeline.unresolved_dead_letter_entries(tag_filter=request.tag or None)
            }
            entries = list(before_entries.values())
            requested: set[str] = set()
            if request.entry_ids:
                requested = set(request.entry_ids)
                entries = [entry for entry in entries if entry.entry_id in requested]
            unique_entries: list[Any] = []
            seen_frontiers: set[tuple[str, str]] = set()
            for entry in entries:
                frontier_id = str(entry.event.payload.get("frontier_id") or "").strip()
                connector_id = str(entry.event.payload.get("connector_id") or "").strip()
                if frontier_id:
                    correlation = (frontier_id, connector_id)
                    if correlation in seen_frontiers:
                        continue
                    seen_frontiers.add(correlation)
                unique_entries.append(entry)
            actor_ref = ActorRef(ActorType.SERVICE, request.actor_id, roles=("source_ingest_replay",))
            replay_result = runtime.replay_processor.replay(
                unique_entries,
                actor_ref=actor_ref,
                environment=runtime.scheduler.environment,
                reason=request.reason,
                queue=runtime.dead_letter_queue,
                apply_fn=runtime.pipeline.replay_source_event,
                before_replace_fn=lambda result: runtime._append_audit_actions((result.audit_action,)),
            )
            selected_entry_ids = {entry.entry_id for entry in unique_entries}
            after_entries = {entry.entry_id: entry for entry in runtime.dead_letter_queue.entries()}
            correlated_resolutions = []
            for entry_id, before in sorted(before_entries.items()):
                after = after_entries.get(entry_id)
                if after is None or (
                    after.status == before.status
                    and after.replay_attempts == before.replay_attempts
                ):
                    continue
                correlated_resolutions.append(
                    {
                        "entry_id": entry_id,
                        "previous_status": before.status.value,
                        "status": after.status.value,
                        "previous_replay_attempts": before.replay_attempts,
                        "replay_attempts": after.replay_attempts,
                        "explicitly_requested": entry_id in requested if request.entry_ids else False,
                        "selected_for_execution": entry_id in selected_entry_ids,
                    }
                )
            payload = replay_result.to_dict()
            payload["selected_entry_ids"] = sorted(selected_entry_ids)
            payload["correlated_resolutions"] = correlated_resolutions
            payload["summary"]["correlated_resolution_count"] = len(correlated_resolutions)
            return payload

    @router.put("/api/source-ingest/connectors/{connector_id}/schedule")
    def set_connector_schedule(
        connector_id: str,
        request: SetScheduleRequest,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        config = runtime.connector_store.get_config(connector_id)
        if config is None:
            raise HTTPException(status_code=404, detail="connector config not found")
        if request.enabled and getattr(runtime, "_is_operator_stopped", lambda _: False)(config.connector):
            raise HTTPException(
                status_code=400,
                detail=f"cannot enable schedule for connector '{connector_id}': explicit operator stop is active",
            )
        try:
            with runtime.authoritative_reconcile_lock:
                if runtime._is_controller_owned(config.connector):
                    runtime._fence_managed_connector_mutation(
                        connector_id,
                        authorization,
                        operation="controller-owned connector schedule mutation",
                    )
                else:
                    _require_connector_tenant(authorization, config.connector)
                schedule = runtime.schedule_config_store.upsert_schedule(
                    connector_id,
                    interval_seconds=request.interval_seconds,
                    enabled=request.enabled,
                )
                return {"schedule": schedule.to_dict()}
        except SourceEvidenceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/source-ingest/connectors/{connector_id}/schedule")
    def get_connector_schedule(connector_id: str) -> dict[str, Any]:
        schedule = runtime.schedule_config_store.get_schedule(connector_id)
        if schedule is None:
            raise HTTPException(status_code=404, detail="connector schedule not configured")
        return {"schedule": schedule.to_dict()}

    @router.post("/api/source-ingest/run-scheduled")
    def run_scheduled_connectors(
        request: RunScheduledRequest | None = None,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        return runtime.run_scheduled_connectors(request, authorization=authorization)

    @router.get("/api/source-ingest/broker-branch-flow")
    def get_broker_branch_flow(
        symbols: str = Query(..., min_length=1, max_length=400),
        date_from: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
        date_to: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
        side: Literal["buy", "sell", "both"] = "both",
        top: int = Query(default=15, ge=1, le=BROKER_FLOW_MAX_RANK),
        authorization: str | None = Header(default=None),
        tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, Any]:
        """Bounded read of the keyed ``tw_broker_top`` dataset by symbol, session range and side.

        Read-only; never calls a connector. At most 20 symbols, 10 stored sessions, the top 20
        ranks per side and 2000 rows. Without dates it returns the latest stored session. It reads
        only the requested session partitions, never the tenant-wide source-records list.
        """
        _source_read_tenant(authorization, tenant_id)
        from ..daily_bars_store import keyed_dataset_store

        wanted = list(dict.fromkeys(
            s.strip().upper().split(".", 1)[0] for s in symbols.split(",") if s.strip()
        ))
        if not wanted:
            raise HTTPException(status_code=422, detail={"code": "symbols_required"})
        if len(wanted) > BROKER_FLOW_MAX_SYMBOLS:
            raise HTTPException(status_code=422, detail={
                "code": "too_many_symbols", "limit": BROKER_FLOW_MAX_SYMBOLS, "requested": len(wanted)})
        if date_from and date_to and date_from > date_to:
            raise HTTPException(status_code=422, detail={"code": "invalid_date_range"})
        try:
            store = keyed_dataset_store(runtime.MARKET_DATA_STORAGE_ROOT, "tw_broker_top")
            stored = sorted(store.partitions()) if store is not None else []
        except Exception as exc:  # noqa: BLE001 - unreadable store is an owner outage, not empty data
            raise HTTPException(status_code=503, detail={"code": "broker_top_unavailable", "detail": str(exc)}) from exc
        latest_stored = stored[-1] if stored else None
        in_range = [p for p in stored if (not date_from or p >= date_from) and (not date_to or p <= date_to)]
        sessions = in_range[-1:] if not date_from else in_range[-BROKER_FLOW_MAX_SESSIONS:]
        sessions_truncated = len(in_range) > len(sessions) and bool(date_from)
        want = set(wanted)
        sides = {"buy", "sell"} if side == "both" else {side}
        rows: list[dict[str, Any]] = []
        truncated = sessions_truncated
        for part in sessions:
            try:
                records = store.records(part)
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=503, detail={"code": "broker_top_unavailable", "detail": str(exc)}) from exc
            for rec in records:
                row = _broker_flow_row(rec) if isinstance(rec, dict) else None
                if row is None or row["symbol"] not in want or row["side"] not in sides or row["rank"] > top:
                    continue
                if len(rows) >= BROKER_FLOW_MAX_ROWS:
                    truncated = True
                    break
                rows.append(row)
        rows.sort(key=lambda r: (r["date"], r["symbol"], r["side"], r["rank"]))
        found = {r["symbol"] for r in rows}
        return {
            "schema_version": "broker_branch_flow.v1",
            "dataset": "tw_broker_top",
            "connector_id": BROKER_FLOW_CONNECTOR_ID,
            "symbols": wanted,
            "side": side,
            "top": top,
            "sessions": sessions,
            "latest_stored_session": latest_stored,
            "rows": rows,
            "symbols_without_rows": [s for s in wanted if s not in found],
            "truncated": truncated,
            "limits": {
                "max_symbols": BROKER_FLOW_MAX_SYMBOLS,
                "max_sessions": BROKER_FLOW_MAX_SESSIONS,
                "max_rank": BROKER_FLOW_MAX_RANK,
                "max_rows": BROKER_FLOW_MAX_ROWS,
            },
        }

    @router.get("/api/source-ingest/audit")
    def list_audit() -> dict[str, Any]:
        return {"actions": runtime._load_audit_actions()}

    return router
