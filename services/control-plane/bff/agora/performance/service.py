"""Truth-preserving Strategy Performance projection service.

Trade journeys are read through the configured Postgres projection reader
(``get_projection_reader``); the service owns no event store or materializer.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from services.control_plane.bff.management_read_models.trading_performance import (
    _extract_fill_ledger_realized_pnl,
    _extract_ledger_cash,
    _telemetry_is_explicitly_stale,
    binding_id_of,
    finite_number,
    iso_z,
    normalize_iso_currency,
    normalize_zero,
    parse_rfc3339,
    record_lineage_binding_ids,
    resolve_ledger_pnl_currency,
)
from services.control_plane.bff.strategies.paper_results import (
    current_ledger_refusal,
    ledger_facts,
)

from pydantic import ValidationError

from .journeys import parse_timestamp as _parse_timestamp, scan_owner_journeys
from .models import (
    AdjustmentSuggestion,
    ComplianceMetric,
    ComplianceProjection,
    ExecutionHistoryProjection,
    ExecutionHistoryRow,
    InterventionAggregate,
    InterventionProjection,
    InterventionRecord,
    PerformanceFreshness,
    PerformanceWarning,
    SourceAvailability,
    StrategyPerformanceProjection,
    SuggestionProjection,
    WarningProjection,
)
from .attribution import (
    TradingRoomPerformanceAttributionEnvelope,
    grade_instrument_decisions,
    project_agora_performance_attribution_by_strategy,
)
from .store import PerformanceSuggestionStore


def _dedupe(values: Iterable[Any]) -> List[str]:
    return list(dict.fromkeys(str(value) for value in values if str(value or "")))


def _source_availability(
    items: Iterable[Any],
    *,
    as_of: Optional[str],
    source_ids: Iterable[str],
    reason: str,
    empty_is_available: bool = False,
) -> SourceAvailability:
    has_items = bool(list(items))
    return SourceAvailability(
        status="available" if has_items or empty_is_available else "unavailable",
        as_of=as_of if has_items or empty_is_available else None,
        source_ids=sorted({item for item in source_ids if item}),
        reason=None if has_items or empty_is_available else reason,
    )


def _latest_timestamp(values: Iterable[Any]) -> Optional[str]:
    parsed = [
        (timestamp, str(value))
        for value in values
        for timestamp in [_parse_timestamp(value)]
        if timestamp is not None
    ]
    return max(parsed, default=(None, None), key=lambda item: item[0])[1]


def _event_records(event: Mapping[str, Any], plural: str, singular: str) -> List[Any]:
    raw = event.get(plural)
    if isinstance(raw, list):
        return raw
    single = event.get(singular)
    return [single] if isinstance(single, dict) else []


def _warning_id(projection: Any, code: str, details: Mapping[str, Any]) -> str:
    payload = json.dumps(
        {
            "code": code,
            "details": details,
            "journey_id": projection.journey_id,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return "agperf-warning-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


class PerformanceProjectionService:
    def __init__(
        self,
        *,
        suggestion_store: PerformanceSuggestionStore,
        get_projection_reader: Callable[[], Any],
        utc_now: Callable[[], str],
    ) -> None:
        self.suggestion_store = suggestion_store
        self.get_projection_reader = get_projection_reader
        self.utc_now = utc_now

    def project(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        strategy_id: str,
        period: str,
        environment: str,
    ) -> StrategyPerformanceProjection:
        snapshot_at = self.utc_now()
        now = _parse_timestamp(snapshot_at) or datetime.now(timezone.utc)
        scan = scan_owner_journeys(
            self.get_projection_reader(),
            tenant_id=tenant_id,
            environment=environment,
            owner_user_id=owner_user_id,
            period=period,
            now=now,
            strategy_id=strategy_id,
        )
        scoped: List[Any] = list(scan.projections)
        if period == "latest" and scoped:
            scoped = [
                max(scoped, key=lambda item: str(item.snapshot.get("updated_at") or ""))
            ]

        compliance_metrics: List[ComplianceMetric] = []
        interventions: List[InterventionRecord] = []
        explicit_warnings: List[PerformanceWarning] = []
        for projection in scoped:
            for event in projection.timeline:
                for raw in _event_records(event, "compliance_metrics", "compliance_metric"):
                    try:
                        compliance_metrics.append(ComplianceMetric.model_validate(raw))
                    except ValidationError:
                        continue
                for raw in _event_records(event, "interventions", "intervention"):
                    try:
                        interventions.append(InterventionRecord.model_validate(raw))
                    except ValidationError:
                        continue
                for raw in _event_records(event, "performance_warnings", "performance_warning"):
                    try:
                        explicit_warnings.append(PerformanceWarning.model_validate(raw))
                    except ValidationError:
                        continue

        execution_rows: List[ExecutionHistoryRow] = []
        diagnostic_warnings: List[PerformanceWarning] = []
        for projection in scoped:
            identifiers = projection.snapshot.get("identifiers") or {}
            evidence_refs = [
                str(event.get("event_id"))
                for event in projection.timeline
                if str(event.get("event_id") or "")
            ]
            try:
                execution_rows.append(
                    ExecutionHistoryRow(
                        journey_id=projection.journey_id,
                        status=str(projection.snapshot.get("status") or "unknown"),
                        occurred_at=str(projection.snapshot.get("created_at") or ""),
                        updated_at=str(projection.snapshot.get("updated_at") or ""),
                        decision_ids=_dedupe(identifiers.get("decision_id") or []),
                        order_ids=_dedupe(
                            list(identifiers.get("order_id") or [])
                            + list(identifiers.get("broker_order_id") or [])
                        ),
                        fill_ids=_dedupe(
                            list(identifiers.get("fill_id") or [])
                            + list(identifiers.get("broker_trade_id") or [])
                        ),
                        reconciliation_ids=_dedupe(
                            identifiers.get("reconciliation_id") or []
                        ),
                        evidence_refs=evidence_refs,
                    )
                )
            except ValidationError:
                pass
            for diagnostic in projection.diagnostics:
                code = str(diagnostic.get("code") or "").strip()
                if not code:
                    continue
                severity = (
                    "high"
                    if code in {"identifier_conflict", "conflicting_terminal_states"}
                    else "warning"
                )
                diagnostic_warnings.append(
                    PerformanceWarning(
                        warning_id=_warning_id(projection, code, diagnostic),
                        code=code,
                        severity=severity,
                        occurred_at=str(projection.snapshot.get("updated_at") or ""),
                        source_id="canonical_trade_journey_projector",
                        evidence_refs=evidence_refs,
                        details=dict(diagnostic),
                    )
                )

        suggestions = [
            AdjustmentSuggestion.model_validate(raw)
            for raw in self.suggestion_store.list_suggestions(
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                strategy_id=strategy_id,
                period=period,
            )
        ]
        warnings = explicit_warnings + diagnostic_warnings
        as_of = _latest_timestamp(
            [
                *(metric.as_of for metric in compliance_metrics),
                *(item.occurred_at for item in interventions),
                *(item.updated_at for item in execution_rows),
                *(item.occurred_at for item in warnings),
                *(item.updated_at or item.as_of for item in suggestions),
            ]
        )
        projector_source = ["canonical_trade_journey_projector"] if scan.reader_available else []
        compliance = ComplianceProjection(
            availability=_source_availability(
                compliance_metrics,
                as_of=_latest_timestamp(item.as_of for item in compliance_metrics),
                source_ids=(item.source_id for item in compliance_metrics),
                reason="compliance_metrics_unavailable",
            ),
            metrics=compliance_metrics,
        )
        intervention_availability = _source_availability(
            interventions,
            as_of=_latest_timestamp(item.occurred_at for item in interventions),
            source_ids=(item.source_id for item in interventions),
            reason="intervention_records_unavailable",
        )
        interventions_projection = InterventionProjection(
            availability=intervention_availability,
            aggregate=(
                InterventionAggregate(
                    total=len(interventions),
                    by_status=dict(Counter(item.status for item in interventions)),
                )
                if interventions
                else None
            ),
            items=interventions,
        )
        execution = ExecutionHistoryProjection(
            availability=_source_availability(
                execution_rows,
                as_of=_latest_timestamp(item.updated_at for item in execution_rows),
                source_ids=projector_source,
                reason="execution_history_unavailable",
            ),
            items=execution_rows,
        )
        warning_projection = WarningProjection(
            availability=_source_availability(
                warnings,
                as_of=_latest_timestamp(item.occurred_at for item in warnings) or as_of,
                source_ids=(item.source_id for item in warnings),
                reason="warning_source_unavailable",
                empty_is_available=bool(scoped),
            ),
            items=warnings,
        )
        suggestion_projection = SuggestionProjection(
            availability=_source_availability(
                suggestions,
                as_of=_latest_timestamp(
                    item.updated_at or item.as_of for item in suggestions
                ),
                source_ids=(item.provenance.source_id for item in suggestions),
                reason="governed_suggestions_unavailable",
            ),
            items=suggestions,
        )
        sections = {
            "compliance": compliance.availability.status,
            "interventions": interventions_projection.availability.status,
            "execution_history": execution.availability.status,
            "warnings": warning_projection.availability.status,
            "adjustment_suggestions": suggestion_projection.availability.status,
        }
        available_count = sum(value == "available" for value in sections.values())
        availability = (
            "unavailable"
            if available_count == 0
            else "available"
            if available_count == len(sections)
            else "partial"
        )
        # Freshness comes from the projector controller row and the scoped
        # projection rows themselves; the reader exposes no global watermark.
        controller = scan.controller
        generation = controller.get("generation")
        source_watermarks = {
            key: str(controller[key])
            for key in ("source_high_watermark", "last_successful_publish_at")
            if controller.get(key) not in (None, "")
        }
        revisions = [
            int(item.snapshot.get("revision") or 0)
            for item in scoped
            if isinstance(item.snapshot.get("revision"), int)
        ]
        return StrategyPerformanceProjection(
            strategy_id=strategy_id,
            period=period,
            environment=environment,
            availability=availability,
            freshness=PerformanceFreshness(
                status=availability,
                snapshot_at=snapshot_at,
                as_of=as_of,
                source_watermarks=source_watermarks,
                projection_revision=max(revisions) if revisions else None,
                projection_generation=generation if isinstance(generation, int) else None,
                unavailable_sources=sorted(
                    name for name, state in sections.items() if state == "unavailable"
                ),
            ),
            compliance=compliance,
            interventions=interventions_projection,
            execution_history=execution,
            warnings=warning_projection,
            adjustment_suggestions=suggestion_projection,
        )

    def project_attribution(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        environment: str = "paper",
        period: str = "latest",
        page_size: int = 50,
        page_token: Optional[str] = None,
        strategy_id_filter: Optional[str] = None,
        workshop_store: Optional[Any] = None,
    ) -> TradingRoomPerformanceAttributionEnvelope:
        return project_agora_performance_attribution_by_strategy(
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            environment=environment,
            period=period,
            page_size=page_size,
            page_token=page_token,
            strategy_id_filter=strategy_id_filter,
            projection_reader=self.get_projection_reader,
            workshop_store=workshop_store,
            suggestion_store=self.suggestion_store,
            utc_now=self.utc_now,
        )


PM12_ATTRIBUTION_DIMENSIONS = ("persona", "strategy", "pool", "asset", "broker", "runtime", "regime")

# Management attribution is composed from point-in-time runtime telemetry
# summaries (``/api/telemetry/runtime-summaries``): cumulative P&L and trade
# totals per runtime with a single ``collected_at``.  The BFF read path has no
# dated per-runtime P&L or trade series to window over, so every request is
# answered from the latest snapshot and the response says so instead of
# echoing the requested period as if it had been applied.
PM12_ATTRIBUTION_APPLIED_PERIOD = "latest"
PM12_ATTRIBUTION_PERIOD_BASIS = "latest_runtime_telemetry_snapshot"
PM12_ATTRIBUTION_PERIOD_NOT_WINDOWED_REASON = "dated_attribution_source_unavailable"


def pm12_attribution_period_scope(requested_period: Optional[str]) -> Dict[str, Any]:
    """Describe the period the attribution response actually applied.

    ``requested`` echoes the caller's ``period``; ``applied`` is always the
    latest snapshot and ``windowed`` is always false until a dated attribution
    source exists.  Any requested value is accepted (no 4xx) so existing
    frontend period selectors keep working; a request other than ``latest``
    carries a reason explaining why no window was applied.
    """
    requested = str(requested_period or "").strip() or PM12_ATTRIBUTION_APPLIED_PERIOD
    requested_latest = requested.lower() == PM12_ATTRIBUTION_APPLIED_PERIOD
    return {
        "requested": requested,
        "applied": PM12_ATTRIBUTION_APPLIED_PERIOD,
        "windowed": False,
        "basis": PM12_ATTRIBUTION_PERIOD_BASIS,
        "reason": None if requested_latest else PM12_ATTRIBUTION_PERIOD_NOT_WINDOWED_REASON,
        "message": None if requested_latest else (
            f"Period '{requested}' was not applied: performance attribution has no dated "
            "per-runtime P&L or trade source, so figures are the latest runtime telemetry snapshot."
        ),
    }


def _pm12_management_record_id(record: Dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = record.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _pm12_management_first_non_empty(*values: Any) -> Any:
    for value in values:
        if value not in (None, ""):
            return value
    return None


def _pm12_management_dict_value(record: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = record.get(key)
        if value not in (None, ""):
            return value
    return None


def _pm12_management_nested_dict(record: Dict[str, Any], *keys: str) -> Dict[str, Any]:
    for key in keys:
        value = record.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _pm12_management_as_float(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _pm12_management_first_float(record: Dict[str, Any], *paths: str) -> Optional[float]:
    for path in paths:
        val: Any = record
        for part in path.split("."):
            if not isinstance(val, dict):
                val = None
                break
            val = val.get(part)
        num = _pm12_management_as_float(val)
        if num is not None:
            return num
    return None


def _pm12_management_position_records(telemetry: Dict[str, Any]) -> List[Dict[str, Any]]:
    for key in ("positions", "holdings", "position_snapshots"):
        raw_items = telemetry.get(key)
        if isinstance(raw_items, list):
            items = [item for item in raw_items if isinstance(item, dict)]
            if items:
                return items
    for key in ("position", "holding"):
        raw_item = telemetry.get(key)
        if isinstance(raw_item, dict):
            return [raw_item]
    return []


def _pm12_management_latest_timestamp(items: List[Dict[str, Any]], *fields: str) -> Optional[str]:
    latest: Optional[str] = None
    for item in items:
        for field in fields:
            value = str(item.get(field) or "").strip()
            if value and (latest is None or value > latest):
                latest = value
    return latest


def _pm12_management_avg(values: List[float]) -> Optional[float]:
    return round(sum(values) / len(values), 6) if values else None


def _pm12_management_link(path: str, record_id: Optional[str]) -> Optional[str]:
    if not record_id:
        return None
    return f"{path}/{record_id}"


def _pm12_page_slice(
    items: List[Dict[str, Any]],
    page_token: Optional[str],
    page_size: int,
) -> tuple[List[Dict[str, Any]], Optional[str]]:
    offset = 0
    if page_token:
        try:
            offset = int(page_token)
        except (TypeError, ValueError):
            offset = 0
    size = max(int(page_size or 50), 1)
    slice_items = items[offset : offset + size]
    next_offset = offset + size
    next_page_token = str(next_offset) if next_offset < len(items) else None
    return slice_items, next_page_token


try:
    from services.control_plane.bff.research.routes.common import format_dataset_surface_status
except (ImportError, ValueError):
    from ...research.routes.common import format_dataset_surface_status


def performance_read_surface_state() -> str:
    return os.getenv("BFF_READ_SURFACE_STATE", "fresh")


def performance_meta_staleness(utc_now: Optional[Callable[[], str]] = None) -> Optional[Dict[str, Any]]:
    state = performance_read_surface_state()
    if state == "fresh":
        return None
    now_fn = utc_now or (lambda: datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
    return {
        "served_from": "cache",
        "last_known_at": now_fn(),
    }


def performance_surface_status(utc_now: Optional[Callable[[], str]] = None) -> Dict[str, Any]:
    state = performance_read_surface_state()
    if state == "fresh":
        return {"status": "ok"}
    if state in {"degraded", "stale"}:
        return {
            "status": "degraded",
            "staleness": performance_meta_staleness(utc_now),
        }
    if state == "unavailable":
        return {
            "status": "unavailable",
            "staleness": performance_meta_staleness(utc_now),
        }
    return {"status": "ok"}


def performance_composed_surface_status(
    *,
    snapshot_at: Optional[str] = None,
    available: bool = True,
    missing_message: Optional[str] = None,
    utc_now: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    surface = dict(performance_surface_status(utc_now))
    surface["source"] = "bff_composed"
    if not available:
        if surface.get("status") == "ok":
            surface["status"] = "degraded"
        if missing_message:
            surface["message"] = missing_message
        now_fn = utc_now or (lambda: datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
        surface.setdefault(
            "staleness",
            {"served_from": "unverifiable", "last_known_at": snapshot_at or now_fn()},
        )
    return surface


def canonical_performance_snapshot_meta(
    snapshot_at: str,
    *,
    utc_now: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
        "snapshot_at": snapshot_at,
    }
    staleness = performance_meta_staleness(utc_now)
    if staleness is not None:
        meta["staleness"] = staleness
    return meta


def canonical_performance_aggregate_group_surface(
    surface_key: str,
    source_surfaces: List[Dict[str, Any]],
    *,
    snapshot_at: Optional[str] = None,
    unavailable_message: Optional[str] = None,
    degraded_message: Optional[str] = None,
    utc_now: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    surface = performance_composed_surface_status(
        snapshot_at=snapshot_at, available=True, utc_now=utc_now
    )
    surface["source"] = "bff_composed"
    surface["name"] = surface_key
    surface["surface"] = surface_key
    if snapshot_at:
        surface["snapshot_at"] = snapshot_at
        surface["as_of"] = snapshot_at
    statuses = [entry.get("status", "ok") for entry in source_surfaces]
    if statuses and all(status == "ok" for status in statuses):
        return surface
    if statuses and all(status == "unavailable" for status in statuses):
        surface["status"] = "unavailable"
        if unavailable_message:
            surface["message"] = unavailable_message
        return surface
    surface["status"] = "degraded"
    if degraded_message:
        surface["message"] = degraded_message
    return surface


def canonical_performance_ranking_source_surface(
    surface: Dict[str, Any],
    *,
    snapshot_at: Optional[str] = None,
) -> Dict[str, Any]:
    normalized = dict(surface)
    source = str(normalized.get("source") or "unknown")
    status = str(normalized.get("status") or "unavailable")
    normalized["observed_time"] = snapshot_at
    staleness = normalized.get("staleness")
    served_from = staleness.get("served_from") if isinstance(staleness, dict) else None
    normalized["freshness"] = served_from or source
    normalized["coverage"] = 0.0 if status == "unavailable" or source == "missing" else 1.0
    normalized["missing_bindings"] = status == "unavailable" or source == "missing"
    return normalized


_default_snapshot_meta = canonical_performance_snapshot_meta
_default_aggregate_group_surface = canonical_performance_aggregate_group_surface
_default_performance_ranking_source_surface = canonical_performance_ranking_source_surface


def _default_dataset_surface_status(
    dataset: str,
    *,
    snapshot_at: Optional[str] = None,
    has_data: Optional[bool] = None,
    missing_message: Optional[str] = None,
    source: Optional[str] = None,
    read_store: Optional[Any] = None,
    utc_now: Optional[Callable[[], str]] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    effective_source = source
    if effective_source is None:
        if read_store is not None and hasattr(read_store, "dataset_source"):
            try:
                effective_source = str(read_store.dataset_source(dataset) or "missing")
            except Exception:
                effective_source = "missing"
        else:
            effective_source = "missing"
    return format_dataset_surface_status(
        dataset,
        snapshot_at=snapshot_at,
        has_data=has_data,
        missing_message=missing_message,
        source=effective_source,
        utc_now=utc_now,
        **kwargs,
    )


def _clean_ledger_id(value: Any) -> str:
    return str(value or "").strip()


def explicit_binding_ids_of(record: Optional[Mapping[str, Any]]) -> set[str]:
    """Return all explicit binding identifiers on a binding/book record and its metadata."""
    if not isinstance(record, Mapping):
        return set()
    meta = record.get("metadata") if isinstance(record.get("metadata"), Mapping) else {}
    ids = {
        val
        for val in (
            _clean_ledger_id(record.get("runtime_binding_id")),
            _clean_ledger_id(record.get("binding_id")),
            _clean_ledger_id(meta.get("runtime_binding_id")),
            _clean_ledger_id(meta.get("binding_id")),
            binding_id_of(record),
        )
        if val
    }
    return ids


def collect_expected_account_currencies(*records: Optional[Mapping[str, Any]]) -> set[str]:
    """Collect normalized ISO currencies declared across account/binding/pool records."""
    currencies: set[str] = set()
    for record in records:
        if not isinstance(record, Mapping):
            continue
        for key in ("currency", "base_currency", "account_currency", "ledger_currency", "pnl_currency"):
            norm = normalize_iso_currency(record.get(key))
            if norm:
                currencies.add(norm)
        starting_capital = record.get("starting_capital")
        if isinstance(starting_capital, Mapping):
            norm = normalize_iso_currency(starting_capital.get("currency"))
            if norm:
                currencies.add(norm)
    return currencies


_TELEMETRY_POSITION_COLLECTION_KEYS = (
    "positions",
    "instrument_positions",
    "holdings",
    "position_snapshots",
)
_TELEMETRY_SINGLE_POSITION_KEYS = ("position", "holding")


def _iter_position_mappings(
    value: Any,
    *,
    preserve_map_symbol: bool = False,
) -> List[Mapping[str, Any]]:
    items: List[Mapping[str, Any]] = []
    if isinstance(value, Mapping):
        for sym_key, val in value.items():
            if isinstance(val, Mapping):
                items.append({"symbol": sym_key, **dict(val)} if preserve_map_symbol else val)
            elif preserve_map_symbol:
                qty = _pm12_management_as_float(val)
                if qty is not None:
                    items.append({"symbol": sym_key, "quantity": qty})
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for item in value:
            if isinstance(item, Mapping):
                items.append(item)
    return items


def select_telemetry_position_records(
    raw: Optional[Mapping[str, Any]],
    *,
    preserve_map_symbol: bool = False,
) -> List[Mapping[str, Any]]:
    """Select the active position list from telemetry using one shared priority order."""
    if not isinstance(raw, Mapping):
        return []
    perf = raw.get("performance_telemetry") if isinstance(raw.get("performance_telemetry"), Mapping) else {}
    sources = (
        raw.get("positions"),
        raw.get("instrument_positions"),
        raw.get("holdings"),
        raw.get("position_snapshots"),
        perf.get("instrument_positions"),
        perf.get("positions"),
        perf.get("holdings"),
        perf.get("position_snapshots"),
    )
    for candidate in sources:
        items = _iter_position_mappings(candidate, preserve_map_symbol=preserve_map_symbol)
        if items:
            return items
    for candidate in (
        raw.get("position"),
        raw.get("holding"),
        perf.get("position"),
        perf.get("holding"),
    ):
        if isinstance(candidate, Mapping):
            return [candidate]
    return []


def collect_all_telemetry_position_records(
    raw: Mapping[str, Any],
    raw_facts: Optional[Mapping[str, Any]] = None,
) -> List[Mapping[str, Any]]:
    """Gather all position mappings across telemetry, nested blocks, and account_facts without short-circuiting."""
    positions: List[Mapping[str, Any]] = []
    perf = raw.get("performance_telemetry") if isinstance(raw.get("performance_telemetry"), Mapping) else None
    for container in (raw, perf):
        if not isinstance(container, Mapping):
            continue
        for key in _TELEMETRY_POSITION_COLLECTION_KEYS:
            positions.extend(_iter_position_mappings(container.get(key)))
        for key in _TELEMETRY_SINGLE_POSITION_KEYS:
            value = container.get(key)
            if isinstance(value, Mapping):
                positions.append(value)

    by_underlying = raw.get("positions_by_underlying")
    if isinstance(by_underlying, Mapping):
        for group in by_underlying.values():
            if not isinstance(group, Mapping):
                continue
            for inst in group.get("instruments") or []:
                if isinstance(inst, Mapping):
                    positions.append(inst)

    raw_account_facts = raw.get("account_facts")
    if isinstance(raw_account_facts, Mapping):
        positions.extend(_iter_position_mappings(raw_account_facts.get("positions")))

    effective_facts = raw_facts
    if not isinstance(effective_facts, Mapping):
        book = raw.get("ledger_book")
        if isinstance(book, Mapping) and isinstance(book.get("account_facts"), Mapping):
            effective_facts = book.get("account_facts")
    if isinstance(effective_facts, Mapping):
        positions.extend(_iter_position_mappings(effective_facts.get("positions")))

    return positions


def _collect_position_scope_records(
    raw: Mapping[str, Any],
    raw_facts: Optional[Mapping[str, Any]],
) -> List[Mapping[str, Any]]:
    """Gather all position mappings across telemetry and ledger account_facts for scope checks."""
    return collect_all_telemetry_position_records(raw, raw_facts)


def _unavailable_ledger_pnl(
    reason: str,
    *,
    scope_mismatch: bool = False,
    ledger_book_refused: bool = False,
    ledger_book_after_cutoff: bool = False,
    stale: bool = False,
    positions_source: Optional[str] = None,
    binding_id: Optional[str] = None,
    ledger_revision: Optional[int] = None,
    currency: Optional[str] = None,
    currency_status: str = "unknown",
    currency_reason: Optional[str] = None,
    valuation_pnl: Optional[float] = None,
    initial_cash: Optional[float] = None,
    fill_count: Optional[int] = None,
    snapshot_at: Optional[str] = None,
    tenant_id: Optional[str] = None,
    runtime_id: Optional[str] = None,
    capital_pool_id: Optional[str] = None,
    persona_id: Optional[str] = None,
    allowed_binding_ids: Optional[Iterable[str]] = None,
    future_mark_reasons_by_key: Optional[Mapping[str, str]] = None,
    future_mark_observed_reasons_by_key: Optional[Mapping[str, str]] = None,
    raw_pnl_after_cutoff: bool = False,
    future_fill_currency_keys: Optional[Iterable[str]] = None,
    drop_all_fill_currencies: bool = False,
) -> Dict[str, Any]:
    reasons = {
        field: reason
        for field in ("realized_pnl", "unrealized_pnl", "pnl", "cash", "equity")
    }
    if currency is None:
        reasons["currency"] = currency_reason or reason
    return {
        "available": False,
        "account_facts_valid": False,
        "status": "unavailable",
        "valuation_status": "stale" if stale else "unavailable",
        "stale": stale,
        "reason": reason,
        "scope_mismatch": scope_mismatch,
        "ledger_book_refused": ledger_book_refused,
        "ledger_book_after_cutoff": ledger_book_after_cutoff,
        "positions_source": positions_source,
        "binding_id": binding_id,
        "ledger_revision": ledger_revision,
        "currency": currency,
        "currency_status": currency_status,
        "currency_reason": None if currency is not None else (currency_reason if currency_reason is not None else reason),
        "realized_pnl": None,
        "unrealized_pnl": None,
        "pnl": None,
        "valuation_pnl": None if scope_mismatch else valuation_pnl,
        "cash": None,
        "initial_cash": None if scope_mismatch else initial_cash,
        "equity": None,
        "fill_count": None if scope_mismatch else fill_count,
        "account_facts": None,
        "unavailable_reasons": reasons,
        "snapshot_at": snapshot_at,
        "tenant_id": tenant_id,
        "runtime_id": runtime_id,
        "capital_pool_id": capital_pool_id,
        "persona_id": persona_id,
        "_allowed_binding_ids": sorted(allowed_binding_ids or ()),
        "_future_mark_reasons_by_key": dict(future_mark_reasons_by_key or {}),
        "_future_mark_observed_reasons_by_key": dict(future_mark_observed_reasons_by_key or {}),
        "_raw_pnl_after_cutoff": bool(raw_pnl_after_cutoff),
        "_future_fill_currency_keys": sorted(future_fill_currency_keys or ()),
        "_drop_all_fill_currencies": bool(drop_all_fill_currencies),
    }


def _verified_lineage_binding_ids(
    raw: Mapping[str, Any],
    raw_facts: Optional[Mapping[str, Any]],
    effective_bid: str,
) -> Set[str]:
    """Return authoritative binding lineage ids without widening via summary declarations."""
    if isinstance(raw_facts, Mapping) and raw_facts.get("binding_lineage") is not None:
        raw_lineage = raw_facts.get("binding_lineage")
        if isinstance(raw_lineage, list):
            return {
                item.strip()
                for item in raw_lineage
                if isinstance(item, str) and item.strip()
            }
        return set()
    allowed = set(record_lineage_binding_ids(raw))
    if effective_bid:
        allowed.add(effective_bid)
    return allowed


def _observation_matches_account_scope(
    obs: Any,
    *,
    tenant_id: str = "",
    runtime_id: str = "",
    capital_pool_id: str = "",
    persona_id: str = "",
    binding_id: str = "",
    allowed_binding_ids: Optional[Set[str]] = None,
) -> bool:
    """Return True iff an observation/mark/fill matches the account, runtime, and lineage scope."""
    if not isinstance(obs, Mapping):
        return False
    obs_tenant = _clean_ledger_id(obs.get("tenant_id"))
    if tenant_id and obs_tenant and obs_tenant != tenant_id:
        return False
    obs_runtime = _clean_ledger_id(obs.get("runtime_id"))
    if runtime_id and obs_runtime and obs_runtime != runtime_id:
        return False
    obs_pools = {
        _clean_ledger_id(obs.get(k))
        for k in ("capital_pool_id", "pool_id")
        if _clean_ledger_id(obs.get(k))
    }
    if len(obs_pools) > 1 or (capital_pool_id and obs_pools and capital_pool_id not in obs_pools):
        return False
    obs_personas = {
        _clean_ledger_id(obs.get(k))
        for k in ("persona_id", "servant_persona_id")
        if _clean_ledger_id(obs.get(k))
    }
    if len(obs_personas) > 1 or (persona_id and obs_personas and persona_id not in obs_personas):
        return False
    obs_bids = {
        _clean_ledger_id(obs.get(k))
        for k in ("runtime_binding_id", "binding_id")
        if _clean_ledger_id(obs.get(k))
    }
    if len(obs_bids) > 1:
        return False
    if obs_bids:
        obs_bid = next(iter(obs_bids))
        if allowed_binding_ids:
            if obs_bid not in allowed_binding_ids:
                return False
        elif binding_id and obs_bid != binding_id:
            return False
    return True


def _non_negative_int(value: Any) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _mark_matches_scope_and_cutoff(
    mark: Any,
    *,
    tenant_id: str = "",
    runtime_id: str = "",
    capital_pool_id: str = "",
    persona_id: str = "",
    binding_id: str = "",
    allowed_binding_ids: Optional[Set[str]] = None,
    snapshot_dt: Optional[datetime] = None,
) -> bool:
    """Return True iff a mark entry matches account scope and does not exceed snapshot_dt."""
    if not _observation_matches_account_scope(
        mark,
        tenant_id=tenant_id,
        runtime_id=runtime_id,
        capital_pool_id=capital_pool_id,
        persona_id=persona_id,
        binding_id=binding_id,
        allowed_binding_ids=allowed_binding_ids,
    ):
        return False
    if snapshot_dt is not None:
        reason, _from_obs = _mark_entry_cutoff_reason(mark, snapshot_dt)
        if reason is not None:
            return False
    return True


_FUTURE_MARK_POSITION_KEYS = frozenset(
    {
        "mark_price",
        "market_price",
        "last_price",
        "mark",
        "mark_as_of",
        "marked_at",
        "mark_source_ref",
        "mark_observed_at",
        "mark_lineage",
        "mark_calendar_evidence",
        "last_known_mark_price",
        "last_known_mark_as_of",
        "last_known_mark_source_ref",
        "last_known_mark_observed_at",
        "last_known_mark_lineage",
        "last_known_mark_calendar_evidence",
        "market_value",
        "value",
        "notional",
        "gross_notional",
        "exposure",
        "gross_exposure",
        "unrealized_pnl",
        "total_pnl",
        "pnl",
        "realized_plus_unrealized_pnl",
        "mark_stale",
        "mark_unavailable_reason",
    }
)
_FUTURE_MARK_POSITION_CURRENCY_KEYS = frozenset(
    {"currency", "quote_currency", "pnl_currency", "pnl_currency_status"}
)
_POSITION_VALUATION_INDICATOR_KEYS = frozenset(
    {"mark_price", "market_price", "last_price", "mark", "market_value", "value", "unrealized_pnl"}
)


def _position_lookup_keys(
    position: Mapping[str, Any],
    *,
    fallback_symbol: str = "",
) -> Tuple[str, ...]:
    pos_inst = _clean_ledger_id(position.get("instrument_id"))
    pos_sym = _clean_ledger_id(
        position.get("symbol") or position.get("instrument") or position.get("ticker") or fallback_symbol
    )
    pos_kind = _clean_ledger_id(position.get("kind") or position.get("instrument_kind")).lower()
    if pos_kind == "stock_future" and pos_inst:
        return (pos_inst,)
    keys: List[str] = []
    if pos_sym:
        keys.append(pos_sym)
    if pos_inst and pos_inst not in keys:
        keys.append(pos_inst)
    return tuple(keys)


_MARK_TIME_KEYS = ("as_of", "mark_as_of", "marked_at", "last_known_mark_as_of", "at")
_MARK_OBSERVED_TIME_KEYS = ("observed_at", "mark_observed_at", "last_known_mark_observed_at")


def _explicit_mark_timestamp_reason(
    raw_mark_at: Any,
    snapshot_dt: datetime,
    *,
    invalid_reason: str = "mark_as_of_invalid",
    after_cutoff_reason: str = "mark_after_snapshot_cutoff",
) -> Optional[str]:
    if raw_mark_at in (None, ""):
        return None
    mark_dt = parse_rfc3339(raw_mark_at)
    if mark_dt is None:
        return invalid_reason
    if mark_dt > snapshot_dt:
        return after_cutoff_reason
    return None


def _mark_entry_cutoff_reason(
    mark: Mapping[str, Any],
    snapshot_dt: datetime,
) -> Tuple[Optional[str], bool]:
    """Return ``(reason, from_observed_at)`` when a mark entry violates snapshot_dt."""
    if not isinstance(mark, Mapping):
        return None, False
    for key in _MARK_TIME_KEYS:
        reason = _explicit_mark_timestamp_reason(
            mark.get(key),
            snapshot_dt,
            invalid_reason="mark_as_of_invalid",
        )
        if reason is not None:
            return reason, False
    for key in _MARK_OBSERVED_TIME_KEYS:
        reason = _explicit_mark_timestamp_reason(
            mark.get(key),
            snapshot_dt,
            invalid_reason="mark_observed_at_invalid",
        )
        if reason is not None:
            return reason, True
    return None, False


def _observation_after_cutoff(
    obs: Mapping[str, Any],
    snapshot_dt: datetime,
) -> bool:
    """Return True if an observation or any of its mark_refs exceeds snapshot_dt."""
    if not isinstance(obs, Mapping):
        return False
    obs_at = parse_rfc3339(obs.get("as_of"))
    if obs_at is not None and obs_at > snapshot_dt:
        return True
    obs_observed_raw = obs.get("observed_at")
    if obs_observed_raw not in (None, ""):
        if _explicit_mark_timestamp_reason(
            obs_observed_raw,
            snapshot_dt,
            invalid_reason="mark_observed_at_invalid",
        ) is not None:
            return True
    raw_refs = obs.get("mark_refs")
    if isinstance(raw_refs, list):
        for ref in raw_refs:
            if isinstance(ref, Mapping) and _mark_entry_cutoff_reason(ref, snapshot_dt)[0] is not None:
                return True
    return False


def _raw_pnl_matches_observation_facts(
    raw: Mapping[str, Any],
    obs: Mapping[str, Any],
    *,
    raw_pnl_at_dt: Optional[datetime] = None,
) -> bool:
    """Return True when raw top-level PnL facts match a scoped observation at the same normalized time."""
    if not isinstance(raw, Mapping) or not isinstance(obs, Mapping):
        return False
    raw_pnl_bid = _clean_ledger_id(raw.get("pnl_binding_id"))
    obs_bid = _clean_ledger_id(obs.get("runtime_binding_id") or obs.get("binding_id"))
    if raw_pnl_bid and obs_bid and raw_pnl_bid != obs_bid:
        return False
    if raw_pnl_at_dt is None:
        raw_pnl_at_val = raw.get("pnl_at") or raw.get("pnl_as_of")
        raw_pnl_at_dt = parse_rfc3339(raw_pnl_at_val) if raw_pnl_at_val not in (None, "") else None
    obs_at_dt = parse_rfc3339(obs.get("as_of"))
    if raw_pnl_at_dt is None or obs_at_dt is None or obs_at_dt != raw_pnl_at_dt:
        return False

    is_known = obs.get("status") == "known"

    raw_pnl = finite_number(raw.get("pnl"))
    obs_pnl = finite_number(obs.get("pnl"))
    if raw_pnl is not None and obs_pnl is not None:
        if not math.isclose(raw_pnl, obs_pnl, rel_tol=1e-9, abs_tol=1e-6):
            return False
    elif is_known and raw_pnl is not None and obs_pnl is None:
        return False

    raw_curr_raw = raw.get("pnl_currency")
    raw_curr_str = _clean_ledger_id(raw_curr_raw)
    obs_curr_raw = obs.get("currency") or obs.get("pnl_currency") or obs.get("ledger_currency")
    obs_curr_str = _clean_ledger_id(obs_curr_raw)
    if raw_curr_str and obs_curr_str:
        raw_curr_norm = normalize_iso_currency(raw_curr_str)
        obs_curr_norm = normalize_iso_currency(obs_curr_str)
        if raw_curr_norm and obs_curr_norm:
            if raw_curr_norm != obs_curr_norm:
                return False
        elif raw_curr_str.upper() != obs_curr_str.upper():
            return False
    elif raw_curr_str and not obs_curr_str and is_known:
        if any(k in obs for k in ("currency", "pnl_currency", "ledger_currency")):
            return False
        ref_currencies: Set[str] = set()
        raw_refs = obs.get("mark_refs")
        if isinstance(raw_refs, list):
            for ref in raw_refs:
                if not isinstance(ref, Mapping):
                    continue
                ref_curr = normalize_iso_currency(ref.get("quote_currency") or ref.get("currency"))
                if ref_curr:
                    ref_currencies.add(ref_curr)
        raw_curr_norm = normalize_iso_currency(raw_curr_str)
        if ref_currencies and (raw_curr_norm is None or raw_curr_norm not in ref_currencies):
            return False
    elif not raw_curr_str and obs_curr_str and is_known:
        return False

    raw_init = finite_number(raw.get("initial_cash"))
    obs_init = finite_number(obs.get("initial_cash"))
    if raw_init is not None and obs_init is not None:
        if not math.isclose(raw_init, obs_init, rel_tol=1e-9, abs_tol=1e-6):
            return False
    elif is_known and raw_init is not None and obs_init is None:
        return False

    raw_ps_raw = raw.get("pnl_period_start_at")
    obs_ps_raw = obs.get("period_start_at")
    raw_ps_str = _clean_ledger_id(raw_ps_raw)
    obs_ps_str = _clean_ledger_id(obs_ps_raw)
    if raw_ps_str and obs_ps_str:
        raw_ps_dt = parse_rfc3339(raw_ps_str)
        obs_ps_dt = parse_rfc3339(obs_ps_str)
        if raw_ps_dt is not None and obs_ps_dt is not None:
            if raw_ps_dt != obs_ps_dt:
                return False
        elif raw_ps_str != obs_ps_str:
            return False

    return True


def _open_position_mark_keys(raw: Mapping[str, Any]) -> Optional[Set[str]]:
    """Return lookup keys for open ledger/projected positions, or None if unavailable."""
    book = raw.get("ledger_book") if isinstance(raw.get("ledger_book"), Mapping) else None
    facts = book.get("account_facts") if isinstance(book, Mapping) and isinstance(book.get("account_facts"), Mapping) else None
    if isinstance(facts, Mapping) and isinstance(facts.get("positions"), list):
        pos_list = facts["positions"]
    elif isinstance(raw.get("positions"), list):
        pos_list = raw["positions"]
    else:
        return None
    open_keys: Set[str] = set()
    for row in pos_list:
        if not isinstance(row, Mapping):
            return None
        raw_qty = row.get("quantity") if row.get("quantity") is not None else row.get("net_quantity")
        qty = finite_number(raw_qty)
        if qty is None or abs(qty) > 1e-12:
            open_keys.update(_position_lookup_keys(row))
    return open_keys


def _raw_pnl_is_after_cutoff(
    raw: Mapping[str, Any],
    snapshot_dt: Optional[datetime],
    *,
    tenant_id: str = "",
    runtime_id: str = "",
    capital_pool_id: str = "",
    persona_id: str = "",
    binding_id: str = "",
    allowed_binding_ids: Optional[Set[str]] = None,
) -> Tuple[Optional[datetime], bool]:
    """Return ``(raw_pnl_at_dt, after_cutoff)`` checking pnl_at, pnl_observed_at, and scoped provenance."""
    raw_pnl_at_val = raw.get("pnl_at") or raw.get("pnl_as_of")
    raw_pnl_at_dt = parse_rfc3339(raw_pnl_at_val) if raw_pnl_at_val not in (None, "") else None
    if snapshot_dt is None:
        return raw_pnl_at_dt, False
    if raw_pnl_at_dt is not None and raw_pnl_at_dt > snapshot_dt:
        return raw_pnl_at_dt, True
    raw_pnl_obs = raw.get("pnl_observed_at")
    raw_pnl_obs_in_cutoff = False
    if raw_pnl_obs not in (None, ""):
        if _explicit_mark_timestamp_reason(
            raw_pnl_obs,
            snapshot_dt,
            invalid_reason="mark_observed_at_invalid",
        ) is not None:
            return raw_pnl_at_dt, True
        raw_pnl_obs_in_cutoff = True

    scoped_obs = [
        obs
        for obs in (raw.get("quarter_equity_observations") or [])
        if _observation_matches_account_scope(
            obs,
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=capital_pool_id,
            persona_id=persona_id,
            binding_id=binding_id,
            allowed_binding_ids=allowed_binding_ids,
        )
    ]

    pnl_event_id = _clean_ledger_id(raw.get("pnl_event_id"))
    if pnl_event_id:
        id_matched = [obs for obs in scoped_obs if _clean_ledger_id(obs.get("event_id")) == pnl_event_id]
        if id_matched:
            return raw_pnl_at_dt, any(_observation_after_cutoff(obs, snapshot_dt) for obs in id_matched)

    if raw_pnl_at_dt is not None:
        fact_matches = [
            obs
            for obs in scoped_obs
            if _raw_pnl_matches_observation_facts(raw, obs, raw_pnl_at_dt=raw_pnl_at_dt)
        ]
        known_fact_matches = [obs for obs in fact_matches if obs.get("status") == "known"]
        if known_fact_matches:
            return raw_pnl_at_dt, any(
                _observation_after_cutoff(obs, snapshot_dt) for obs in known_fact_matches
            )
        unknown_fact_matches = [obs for obs in fact_matches if obs.get("status") != "known"]
        if unknown_fact_matches and any(
            _observation_after_cutoff(obs, snapshot_dt) for obs in unknown_fact_matches
        ):
            return raw_pnl_at_dt, True

        raw_pnl_bid = _clean_ledger_id(raw.get("pnl_binding_id"))
        open_pos_keys = _open_position_mark_keys(raw)

        def _mark_taints_unpaired_scalar(
            mark: Any,
            *,
            mark_keys: Set[str],
            require_open_match: bool,
        ) -> bool:
            if not isinstance(mark, Mapping):
                return False
            if not _observation_matches_account_scope(
                mark,
                tenant_id=tenant_id,
                runtime_id=runtime_id,
                capital_pool_id=capital_pool_id,
                persona_id=persona_id,
                binding_id=binding_id,
                allowed_binding_ids=allowed_binding_ids,
            ):
                return False
            mark_bid = _clean_ledger_id(mark.get("runtime_binding_id") or mark.get("binding_id"))
            if raw_pnl_bid and mark_bid and raw_pnl_bid != mark_bid:
                return False
            mark_at_val = next((mark.get(k) for k in _MARK_TIME_KEYS if mark.get(k) not in (None, "")), None)
            mark_at_dt = parse_rfc3339(mark_at_val) if mark_at_val is not None else None
            if _mark_entry_cutoff_reason(mark, snapshot_dt)[0] is None:
                return False
            if mark_at_dt is not None and mark_at_dt == raw_pnl_at_dt:
                return True
            if mark_at_dt is not None and mark_at_dt < raw_pnl_at_dt:
                if (
                    require_open_match
                    and open_pos_keys is not None
                    and mark_keys
                    and mark_keys.isdisjoint(open_pos_keys)
                ):
                    return False
                return True
            # Later or invalid post-cutoff mark supersedes single-slot mark provenance.
            if raw_pnl_obs_in_cutoff:
                return False
            if open_pos_keys is not None:
                return bool(open_pos_keys and mark_keys and not mark_keys.isdisjoint(open_pos_keys))
            return not require_open_match

        raw_marks_map = raw.get("_marks_by_symbol")
        if isinstance(raw_marks_map, Mapping):
            for mark_key, mark in raw_marks_map.items():
                if not isinstance(mark, Mapping):
                    continue
                mark_keys = {
                    k
                    for k in (
                        _clean_ledger_id(mark_key),
                        _clean_ledger_id(mark.get("symbol")),
                        _clean_ledger_id(mark.get("instrument_id")),
                    )
                    if k
                }
                if _mark_taints_unpaired_scalar(mark, mark_keys=mark_keys, require_open_match=True):
                    return raw_pnl_at_dt, True

        raw_mark_refs = raw.get("mark_refs")
        if isinstance(raw_mark_refs, list):
            for mark in raw_mark_refs:
                if not isinstance(mark, Mapping):
                    continue
                mark_keys = {
                    k
                    for k in (
                        _clean_ledger_id(mark.get("symbol")),
                        _clean_ledger_id(mark.get("instrument_id")),
                    )
                    if k
                }
                if _mark_taints_unpaired_scalar(mark, mark_keys=mark_keys, require_open_match=False):
                    return raw_pnl_at_dt, True

        def _check_compact_open_position(pos: Mapping[str, Any], *, fallback_symbol: str = "") -> bool:
            raw_qty = pos.get("quantity") if pos.get("quantity") is not None else pos.get("net_quantity")
            qty = finite_number(raw_qty)
            if qty is not None and abs(qty) <= 1e-12:
                return False
            pos_keys = set(_position_lookup_keys(pos, fallback_symbol=fallback_symbol))
            if _mark_taints_unpaired_scalar(pos, mark_keys=pos_keys, require_open_match=False):
                return True
            nested_mark = pos.get("mark")
            if isinstance(nested_mark, Mapping):
                inherited = {
                    k: pos.get(k)
                    for k in (
                        "tenant_id",
                        "runtime_id",
                        "capital_pool_id",
                        "pool_id",
                        "persona_id",
                        "servant_persona_id",
                        "runtime_binding_id",
                        "binding_id",
                    )
                    if pos.get(k) not in (None, "")
                }
                if _mark_taints_unpaired_scalar(
                    {**inherited, **nested_mark},
                    mark_keys=pos_keys,
                    require_open_match=False,
                ):
                    return True
            return False

        perf = raw.get("performance_telemetry") if isinstance(raw.get("performance_telemetry"), Mapping) else None
        for container in (raw, perf):
            if not isinstance(container, Mapping):
                continue
            for key in _TELEMETRY_POSITION_COLLECTION_KEYS:
                for pos in _iter_position_mappings(container.get(key), preserve_map_symbol=True):
                    if _check_compact_open_position(pos):
                        return raw_pnl_at_dt, True
            for key in _TELEMETRY_SINGLE_POSITION_KEYS:
                value = container.get(key)
                if isinstance(value, Mapping) and _check_compact_open_position(value):
                    return raw_pnl_at_dt, True

        raw_by_underlying = raw.get("positions_by_underlying")
        if isinstance(raw_by_underlying, Mapping):
            for sym_key, group in raw_by_underlying.items():
                if isinstance(group, Mapping) and isinstance(group.get("instruments"), list):
                    for inst in group["instruments"]:
                        if isinstance(inst, Mapping) and _check_compact_open_position(
                            inst, fallback_symbol=str(sym_key)
                        ):
                            return raw_pnl_at_dt, True

    return raw_pnl_at_dt, False


def _collect_future_mark_reasons_by_key(
    raw: Optional[Mapping[str, Any]],
    snapshot_dt: Optional[datetime],
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Index position keys whose mark or mark-observation timestamps exceed snapshot_dt."""
    if snapshot_dt is None or not isinstance(raw, Mapping):
        return {}, {}
    reasons: Dict[str, str] = {}
    observed_reasons: Dict[str, str] = {}
    raw_marks = raw.get("_marks_by_symbol")
    if isinstance(raw_marks, Mapping):
        for mark_key, mark in raw_marks.items():
            if not isinstance(mark, Mapping):
                continue
            reason, from_obs = _mark_entry_cutoff_reason(mark, snapshot_dt)
            if reason is not None:
                mark_keys = [
                    _clean_ledger_id(mark_key),
                    _clean_ledger_id(mark.get("symbol")),
                    _clean_ledger_id(mark.get("instrument_id")),
                ]
                for k in mark_keys:
                    if not k:
                        continue
                    if k == _clean_ledger_id(mark_key):
                        reasons[k] = reason
                        if from_obs:
                            observed_reasons[k] = reason
                    else:
                        reasons.setdefault(k, reason)
                        if from_obs:
                            observed_reasons.setdefault(k, reason)

    perf = raw.get("performance_telemetry") if isinstance(raw.get("performance_telemetry"), Mapping) else None
    for container in (raw, perf):
        if not isinstance(container, Mapping):
            continue
        pos_items: List[Mapping[str, Any]] = []
        for key in _TELEMETRY_POSITION_COLLECTION_KEYS:
            pos_items.extend(_iter_position_mappings(container.get(key), preserve_map_symbol=True))
        for key in _TELEMETRY_SINGLE_POSITION_KEYS:
            value = container.get(key)
            if isinstance(value, Mapping):
                pos_items.append(value)
        for pos in pos_items:
            raw_mark_obj = pos.get("mark") if isinstance(pos.get("mark"), Mapping) else {}
            pos_mark_reason: Optional[str] = None
            for candidate in (
                pos.get("mark_as_of"),
                pos.get("marked_at"),
                pos.get("last_known_mark_as_of"),
                raw_mark_obj.get("as_of"),
                raw_mark_obj.get("mark_as_of"),
                raw_mark_obj.get("marked_at"),
                raw_mark_obj.get("last_known_mark_as_of"),
                raw_mark_obj.get("at"),
            ):
                pos_mark_reason = _explicit_mark_timestamp_reason(
                    candidate,
                    snapshot_dt,
                    invalid_reason="mark_as_of_invalid",
                )
                if pos_mark_reason is not None:
                    break
            pos_obs_reason: Optional[str] = None
            for candidate in (
                pos.get("mark_observed_at"),
                pos.get("last_known_mark_observed_at"),
                raw_mark_obj.get("observed_at"),
                raw_mark_obj.get("mark_observed_at"),
                raw_mark_obj.get("last_known_mark_observed_at"),
            ):
                pos_obs_reason = _explicit_mark_timestamp_reason(
                    candidate,
                    snapshot_dt,
                    invalid_reason="mark_observed_at_invalid",
                )
                if pos_obs_reason is not None:
                    break
            if pos_mark_reason is not None or pos_obs_reason is not None:
                combined = pos_mark_reason or pos_obs_reason
                assert combined is not None
                for k in _position_lookup_keys(pos):
                    reasons[k] = combined
                    if pos_obs_reason is not None:
                        observed_reasons[k] = pos_obs_reason

    if reasons or observed_reasons:
        raw_book = raw.get("ledger_book") if isinstance(raw.get("ledger_book"), Mapping) else None
        raw_facts = (
            raw_book.get("account_facts")
            if isinstance(raw_book, Mapping) and isinstance(raw_book.get("account_facts"), Mapping)
            else None
        )
        pos_sources = [
            *_iter_position_mappings(raw.get("positions")),
            *_iter_position_mappings(raw_facts.get("positions") if isinstance(raw_facts, Mapping) else None),
        ]
        for pos in pos_sources:
            lookup = _position_lookup_keys(pos)
            matched_reason = next((reasons[k] for k in lookup if k in reasons), None)
            if matched_reason is not None:
                for k in lookup:
                    reasons.setdefault(k, matched_reason)
            matched_obs_reason = next((observed_reasons[k] for k in lookup if k in observed_reasons), None)
            if matched_obs_reason is not None:
                for k in lookup:
                    observed_reasons.setdefault(k, matched_obs_reason)

    return reasons, observed_reasons


def _position_mark_cutoff_reason(
    position: Mapping[str, Any],
    snapshot_dt: Optional[datetime],
    *,
    future_mark_reasons_by_key: Optional[Mapping[str, str]] = None,
    future_mark_observed_reasons_by_key: Optional[Mapping[str, str]] = None,
    raw_pnl_after_cutoff: bool = False,
    fallback_symbol: str = "",
) -> Optional[str]:
    """Return an unavailable reason when a position's mark cannot be used at snapshot_dt."""
    if snapshot_dt is None or not isinstance(position, Mapping):
        return None
    raw_mark_obj = position.get("mark") if isinstance(position.get("mark"), Mapping) else {}
    saw_explicit_mark_ts = False
    for candidate in (
        position.get("mark_as_of"),
        position.get("marked_at"),
        position.get("last_known_mark_as_of"),
        raw_mark_obj.get("as_of"),
        raw_mark_obj.get("mark_as_of"),
        raw_mark_obj.get("marked_at"),
        raw_mark_obj.get("last_known_mark_as_of"),
        raw_mark_obj.get("at"),
    ):
        if candidate in (None, ""):
            continue
        saw_explicit_mark_ts = True
        reason = _explicit_mark_timestamp_reason(
            candidate,
            snapshot_dt,
            invalid_reason="mark_as_of_invalid",
        )
        if reason is not None:
            return reason
    saw_explicit_observed_ts = False
    for candidate in (
        position.get("mark_observed_at"),
        position.get("last_known_mark_observed_at"),
        raw_mark_obj.get("observed_at"),
        raw_mark_obj.get("mark_observed_at"),
        raw_mark_obj.get("last_known_mark_observed_at"),
    ):
        if candidate in (None, ""):
            continue
        saw_explicit_observed_ts = True
        reason = _explicit_mark_timestamp_reason(
            candidate,
            snapshot_dt,
            invalid_reason="mark_observed_at_invalid",
        )
        if reason is not None:
            return reason
    lookup_keys = _position_lookup_keys(position, fallback_symbol=fallback_symbol)
    if not saw_explicit_observed_ts and future_mark_observed_reasons_by_key:
        for key in lookup_keys:
            mapped = _clean_ledger_id(future_mark_observed_reasons_by_key.get(key))
            if mapped:
                return mapped
    if not saw_explicit_mark_ts:
        if future_mark_reasons_by_key:
            for key in lookup_keys:
                mapped = _clean_ledger_id(future_mark_reasons_by_key.get(key))
                if mapped:
                    return mapped
        if raw_pnl_after_cutoff and any(
            position.get(k) is not None for k in _POSITION_VALUATION_INDICATOR_KEYS
        ):
            return "mark_after_snapshot_cutoff"
    return None


def resolve_position_mark_cutoff_reason(
    position: Mapping[str, Any],
    ledger_pnl: Optional[Mapping[str, Any]],
) -> Optional[str]:
    """Public helper returning cutoff rejection reason for a projected position mark."""
    if not isinstance(position, Mapping) or not isinstance(ledger_pnl, Mapping):
        return None
    snapshot_dt = parse_rfc3339(ledger_pnl.get("snapshot_at")) if ledger_pnl.get("snapshot_at") else None
    if snapshot_dt is None:
        return None
    future_reasons = (
        ledger_pnl.get("_future_mark_reasons_by_key")
        if isinstance(ledger_pnl.get("_future_mark_reasons_by_key"), Mapping)
        else None
    )
    future_obs_reasons = (
        ledger_pnl.get("_future_mark_observed_reasons_by_key")
        if isinstance(ledger_pnl.get("_future_mark_observed_reasons_by_key"), Mapping)
        else None
    )
    return _position_mark_cutoff_reason(
        position,
        snapshot_dt,
        future_mark_reasons_by_key=future_reasons,
        future_mark_observed_reasons_by_key=future_obs_reasons,
        raw_pnl_after_cutoff=bool(ledger_pnl.get("_raw_pnl_after_cutoff")),
    )


def _last_fill_timestamp(last_fill: Mapping[str, Any]) -> Tuple[bool, Optional[datetime]]:
    raw_at = (
        last_fill.get("at")
        or last_fill.get("occurred_at")
        or last_fill.get("filled_at")
        or last_fill.get("created_at")
    )
    if raw_at in (None, ""):
        return False, None
    return True, parse_rfc3339(raw_at)


def resolve_cutoff_last_fill(
    raw: Optional[Mapping[str, Any]],
    ledger_pnl: Optional[Mapping[str, Any]],
) -> Optional[Any]:
    """Return raw.last_fill only when it belongs to the account scope and does not exceed snapshot_at."""
    if not isinstance(raw, Mapping) or not isinstance(ledger_pnl, Mapping):
        return None
    if ledger_pnl.get("scope_mismatch") or ledger_pnl.get("ledger_book_after_cutoff"):
        return None
    raw_last_fill = raw.get("last_fill")
    if raw_last_fill is None:
        return None
    snapshot_dt = parse_rfc3339(ledger_pnl.get("snapshot_at")) if ledger_pnl.get("snapshot_at") else None
    if isinstance(raw_last_fill, str):
        if not raw_last_fill.strip():
            return None
        if snapshot_dt is not None:
            lf_dt = parse_rfc3339(raw_last_fill)
            if lf_dt is None or lf_dt > snapshot_dt:
                return None
        return raw_last_fill
    if isinstance(raw_last_fill, Mapping):
        allowed_raw = ledger_pnl.get("_allowed_binding_ids")
        allowed_bindings = (
            set(allowed_raw) if isinstance(allowed_raw, (list, set, tuple, frozenset)) else None
        )
        if not _observation_matches_account_scope(
            raw_last_fill,
            tenant_id=_clean_ledger_id(ledger_pnl.get("tenant_id")),
            runtime_id=_clean_ledger_id(ledger_pnl.get("runtime_id")),
            capital_pool_id=_clean_ledger_id(ledger_pnl.get("capital_pool_id")),
            persona_id=_clean_ledger_id(ledger_pnl.get("persona_id")),
            binding_id=_clean_ledger_id(ledger_pnl.get("binding_id")),
            allowed_binding_ids=allowed_bindings,
        ):
            return None
        if snapshot_dt is not None:
            has_ts, lf_dt = _last_fill_timestamp(raw_last_fill)
            if has_ts and (lf_dt is None or lf_dt > snapshot_dt):
                return None
        return raw_last_fill
    return None if snapshot_dt is not None else raw_last_fill


def resolve_cutoff_total_trades(
    raw: Optional[Mapping[str, Any]],
    ledger_pnl: Optional[Mapping[str, Any]],
    *,
    summary: Optional[Mapping[str, Any]] = None,
) -> Optional[int]:
    """Return cutoff-safe total trades only from verified ledger fill_count or non-ledger telemetry."""
    if not isinstance(raw, Mapping) or not isinstance(ledger_pnl, Mapping):
        return None
    if (
        ledger_pnl.get("scope_mismatch")
        or ledger_pnl.get("ledger_book_after_cutoff")
        or ledger_pnl.get("ledger_book_refused")
    ):
        return None
    if ledger_pnl.get("fill_count") is not None:
        return _non_negative_int(ledger_pnl.get("fill_count"))
    if (
        isinstance(raw.get("ledger_book"), Mapping)
        or raw.get("positions_source") is not None
        or raw.get("quarter_equity_observations") is not None
    ):
        return None

    snapshot_dt = parse_rfc3339(ledger_pnl.get("snapshot_at")) if ledger_pnl.get("snapshot_at") else None
    if snapshot_dt is not None:
        raw_trades_at = raw.get("total_trades_at")
        if raw_trades_at not in (None, ""):
            trades_dt = parse_rfc3339(raw_trades_at)
            if trades_dt is None or trades_dt > snapshot_dt:
                return None
        allowed_raw = ledger_pnl.get("_allowed_binding_ids")
        allowed_bindings = (
            set(allowed_raw) if isinstance(allowed_raw, (list, set, tuple, frozenset)) else None
        )
        scope_kwargs: Dict[str, Any] = {
            "tenant_id": _clean_ledger_id(ledger_pnl.get("tenant_id")),
            "runtime_id": _clean_ledger_id(ledger_pnl.get("runtime_id")),
            "capital_pool_id": _clean_ledger_id(ledger_pnl.get("capital_pool_id")),
            "persona_id": _clean_ledger_id(ledger_pnl.get("persona_id")),
            "binding_id": _clean_ledger_id(ledger_pnl.get("binding_id")),
            "allowed_binding_ids": allowed_bindings,
        }
        raw_last_fill = raw.get("last_fill")
        if isinstance(raw_last_fill, Mapping):
            if _observation_matches_account_scope(raw_last_fill, **scope_kwargs):
                has_ts, lf_dt = _last_fill_timestamp(raw_last_fill)
                if has_ts and (lf_dt is None or lf_dt > snapshot_dt):
                    return None
        elif isinstance(raw_last_fill, str) and raw_last_fill.strip():
            lf_dt = parse_rfc3339(raw_last_fill)
            if lf_dt is None or lf_dt > snapshot_dt:
                return None
        raw_order_obs = raw.get("order_execution_observations")
        if isinstance(raw_order_obs, list):
            for obs in raw_order_obs:
                if not isinstance(obs, Mapping):
                    continue
                if _clean_ledger_id(obs.get("kind")).lower() != "fill":
                    continue
                if not _observation_matches_account_scope(obs, **scope_kwargs):
                    continue
                raw_obs_at = (
                    obs.get("as_of")
                    or obs.get("at")
                    or obs.get("occurred_at")
                    or obs.get("created_at")
                )
                if raw_obs_at in (None, ""):
                    return None
                obs_dt = parse_rfc3339(raw_obs_at)
                if obs_dt is None or obs_dt > snapshot_dt:
                    return None

    raw_trades = raw.get("total_trades")
    if raw_trades is None and isinstance(summary, Mapping):
        raw_trades = summary.get("total_trades")
    norm_trades = _non_negative_int(raw_trades)
    if norm_trades is not None:
        return norm_trades
    num_trades = finite_number(raw_trades)
    if num_trades is not None and num_trades >= 0 and float(num_trades).is_integer():
        return int(num_trades)
    return None


_FILL_CURRENCY_PROVENANCE_UNRESOLVED = "fill_currency_cutoff_provenance_unresolved"


def _collect_future_fill_currency_isolation(
    raw: Optional[Mapping[str, Any]],
    *,
    tenant_id: str = "",
    runtime_id: str = "",
    capital_pool_id: str = "",
    persona_id: str = "",
    binding_id: str = "",
    allowed_binding_ids: Optional[Set[str]] = None,
    facts: Optional[Mapping[str, Any]] = None,
    snapshot_dt: Optional[datetime] = None,
) -> Tuple[Set[str], bool, Optional[str]]:
    """Identify symbol/position keys whose fill-derived currency may come from fills after snapshot_dt."""
    if snapshot_dt is None or not isinstance(raw, Mapping):
        return set(), False, None
    raw_book = raw.get("ledger_book") if isinstance(raw.get("ledger_book"), Mapping) else None
    book_event_raw = raw_book.get("event_time") if isinstance(raw_book, Mapping) else None
    book_event_dt = parse_rfc3339(book_event_raw) if book_event_raw not in (None, "") else None
    eff_facts = (
        facts
        if isinstance(facts, Mapping)
        else (
            raw_book.get("account_facts")
            if isinstance(raw_book, Mapping) and isinstance(raw_book.get("account_facts"), Mapping)
            else None
        )
    )
    book_fill_count = _non_negative_int(eff_facts.get("fill_count")) if isinstance(eff_facts, Mapping) else None
    counted_fill_total = _non_negative_int(raw.get("_counted_fill_total"))
    raw_currency_map = raw.get("_currency_by_symbol")
    currency_map_keys: Set[str] = (
        {
            _clean_ledger_id(k)
            for k, v in raw_currency_map.items()
            if _clean_ledger_id(k) and normalize_iso_currency(v)
        }
        if isinstance(raw_currency_map, Mapping)
        else set()
    )

    lf_after_cutoff = False
    lf_before_or_at_cutoff = False
    last_fill_keys: Set[str] = set()
    pre_cutoff_last_fill_keys: Set[str] = set()
    raw_last_fill = raw.get("last_fill")
    if isinstance(raw_last_fill, Mapping):
        if _observation_matches_account_scope(
            raw_last_fill,
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=capital_pool_id,
            persona_id=persona_id,
            binding_id=binding_id,
            allowed_binding_ids=allowed_binding_ids,
        ):
            has_ts, lf_dt = _last_fill_timestamp(raw_last_fill)
            if has_ts:
                if lf_dt is None or lf_dt > snapshot_dt:
                    lf_after_cutoff = True
                    last_fill_keys.update(_position_lookup_keys(raw_last_fill))
                else:
                    lf_before_or_at_cutoff = True
                    pre_cutoff_last_fill_keys.update(_position_lookup_keys(raw_last_fill))
    elif isinstance(raw_last_fill, str) and raw_last_fill.strip():
        lf_dt = parse_rfc3339(raw_last_fill)
        if lf_dt is None or lf_dt > snapshot_dt:
            lf_after_cutoff = True
        else:
            lf_before_or_at_cutoff = True

    future_obs_fill_count = 0
    between_book_and_cutoff_obs_fills = 0
    pre_or_at_book_obs_fills = 0
    undated_obs_fill_count = 0
    raw_order_obs = raw.get("order_execution_observations")
    if isinstance(raw_order_obs, list):
        for obs in raw_order_obs:
            if not isinstance(obs, Mapping):
                continue
            if _clean_ledger_id(obs.get("kind")).lower() != "fill":
                continue
            if not _observation_matches_account_scope(
                obs,
                tenant_id=tenant_id,
                runtime_id=runtime_id,
                capital_pool_id=capital_pool_id,
                persona_id=persona_id,
                binding_id=binding_id,
                allowed_binding_ids=allowed_binding_ids,
            ):
                continue
            raw_obs_at = (
                obs.get("as_of")
                or obs.get("at")
                or obs.get("occurred_at")
                or obs.get("created_at")
            )
            if raw_obs_at in (None, ""):
                undated_obs_fill_count += 1
                continue
            obs_dt = parse_rfc3339(raw_obs_at)
            if obs_dt is None or obs_dt > snapshot_dt:
                future_obs_fill_count += 1
            elif book_event_dt is not None and obs_dt > book_event_dt:
                between_book_and_cutoff_obs_fills += 1
            else:
                pre_or_at_book_obs_fills += 1
    pre_cutoff_obs_fills = pre_or_at_book_obs_fills + between_book_and_cutoff_obs_fills

    if not (lf_after_cutoff or future_obs_fill_count > 0 or undated_obs_fill_count > 0):
        return set(), False, None

    since_book_entries: List[Tuple[int, str]] = []
    raw_since_book = raw.get("_fills_since_book")
    if isinstance(raw_since_book, Sequence) and not isinstance(raw_since_book, (str, bytes)):
        for entry in raw_since_book:
            if not isinstance(entry, Sequence) or isinstance(entry, (str, bytes)) or len(entry) < 2:
                continue
            entry_lfc = _non_negative_int(entry[0])
            entry_key = _clean_ledger_id(entry[1])
            if not entry_key:
                continue
            if book_fill_count is not None and entry_lfc is not None and entry_lfc <= book_fill_count:
                continue
            since_book_entries.append((entry_lfc if entry_lfc is not None else -1, entry_key))

    min_future_fills = max(future_obs_fill_count, 1 if lf_after_cutoff else 0)
    obs_total_fills = pre_cutoff_obs_fills + future_obs_fill_count
    counts_consistent = counted_fill_total is None or counted_fill_total == obs_total_fills
    valid_since_book = (
        all(lfc > 0 for lfc, _ in since_book_entries)
        and len({lfc for lfc, _ in since_book_entries}) == len(since_book_entries)
    )
    tainted_keys: Set[str] = set(last_fill_keys)
    drop_all = False
    provenance_reason: Optional[str] = None
    resolved = False

    if undated_obs_fill_count == 0:
        # E1: all projected fills are after cutoff.
        if (
            pre_cutoff_obs_fills == 0
            and not lf_before_or_at_cutoff
            and future_obs_fill_count > 0
            and (counted_fill_total is None or counted_fill_total <= future_obs_fill_count)
        ):
            tainted_keys.update(currency_map_keys)
            drop_all = True
            resolved = True
        # E3: all post-book fills are uniquely numbered in _fills_since_book.
        elif (
            future_obs_fill_count > 0
            and counts_consistent
            and valid_since_book
            and len(since_book_entries) == between_book_and_cutoff_obs_fills + future_obs_fill_count
        ):
            if between_book_and_cutoff_obs_fills == 0:
                tainted_keys.update(k for _, k in since_book_entries)
                future_keys = {k for _, k in since_book_entries}
                future_curr_keys = future_keys & currency_map_keys
                only_pre_book_keys = currency_map_keys - future_keys
                if (
                    pre_or_at_book_obs_fills > 0
                    and future_curr_keys
                    and (
                        counted_fill_total is None
                        or len(only_pre_book_keys) < pre_or_at_book_obs_fills
                    )
                ):
                    provenance_reason = _FILL_CURRENCY_PROVENANCE_UNRESOLVED
                resolved = True
            else:
                ordered_since = sorted(since_book_entries, key=lambda pair: pair[0])
                future_since = ordered_since[-future_obs_fill_count:]
                pre_since = ordered_since[:-future_obs_fill_count]
                if not lf_before_or_at_cutoff and (
                    not last_fill_keys or future_since[-1][1] in last_fill_keys
                ):
                    future_keys = {k for _, k in future_since}
                    pre_keys = {k for _, k in pre_since}
                    tainted_keys.update(future_keys)
                    future_curr_keys = future_keys & currency_map_keys
                    pre_overlap = bool(pre_keys & future_curr_keys)
                    only_pre_book_keys = currency_map_keys - future_keys - pre_keys
                    pre_book_unproven = bool(
                        pre_or_at_book_obs_fills > 0
                        and future_curr_keys
                        and (
                            counted_fill_total is None
                            or len(only_pre_book_keys) < pre_or_at_book_obs_fills
                        )
                    )
                    if pre_overlap or pre_book_unproven:
                        provenance_reason = _FILL_CURRENCY_PROVENANCE_UNRESOLVED
                    resolved = True
        # E2: single future fill identified by last_fill (when post-book fills are not all numbered).
        elif (
            min_future_fills == 1
            and future_obs_fill_count == 1
            and lf_after_cutoff
            and bool(last_fill_keys)
            and counts_consistent
            and len(since_book_entries) <= between_book_and_cutoff_obs_fills + future_obs_fill_count
            and not (
                between_book_and_cutoff_obs_fills == 0
                and any(k not in last_fill_keys for _, k in since_book_entries)
            )
        ):
            tainted_keys = set(last_fill_keys)
            future_curr_keys = last_fill_keys & currency_map_keys
            if future_curr_keys:
                proven_no_pre_overlap = False
                if (
                    counted_fill_total is not None
                    and len(currency_map_keys - last_fill_keys) == pre_cutoff_obs_fills
                ):
                    proven_no_pre_overlap = True
                elif (
                    valid_since_book
                    and len(since_book_entries) == between_book_and_cutoff_obs_fills
                ):
                    since_keys = {k for _, k in since_book_entries}
                    if not (since_keys & last_fill_keys):
                        if pre_or_at_book_obs_fills == 0:
                            proven_no_pre_overlap = True
                        elif (
                            counted_fill_total is not None
                            and len(currency_map_keys - last_fill_keys - since_keys)
                            == pre_or_at_book_obs_fills
                        ):
                            proven_no_pre_overlap = True
                if not proven_no_pre_overlap:
                    provenance_reason = _FILL_CURRENCY_PROVENANCE_UNRESOLVED
            resolved = True
        # E4: pigeonhole bijection for single pre-cutoff fill + out-of-order unnumbered future fill(s).
        elif (
            pre_cutoff_obs_fills == 1
            and future_obs_fill_count > 0
            and counted_fill_total is not None
            and counted_fill_total == pre_cutoff_obs_fills + future_obs_fill_count
            and lf_before_or_at_cutoff
            and bool(pre_cutoff_last_fill_keys)
        ):
            matched_pre_keys = currency_map_keys & pre_cutoff_last_fill_keys
            other_keys = currency_map_keys - pre_cutoff_last_fill_keys
            if not matched_pre_keys and len(other_keys) <= future_obs_fill_count:
                tainted_keys.update(other_keys)
                drop_all = True
                resolved = True
            elif len(matched_pre_keys) == 1 and len(other_keys) == future_obs_fill_count:
                tainted_keys.update(other_keys)
                drop_all = False
                resolved = True

    if not resolved:
        if not currency_map_keys:
            tainted_keys = set(last_fill_keys)
            drop_all = False
            provenance_reason = None
        elif (
            undated_obs_fill_count == 0
            and lf_before_or_at_cutoff
            and bool(pre_cutoff_last_fill_keys)
            and counted_fill_total is not None
            and counted_fill_total == pre_cutoff_obs_fills + future_obs_fill_count
            and len(currency_map_keys) == counted_fill_total
        ):
            # Preserve provable pre-cutoff last_fill currency so genuine conflicts still return mixed.
            tainted_keys.update(currency_map_keys - pre_cutoff_last_fill_keys)
            drop_all = False
            provenance_reason = _FILL_CURRENCY_PROVENANCE_UNRESOLVED
        else:
            drop_all = True
            tainted_keys.update(currency_map_keys)
            provenance_reason = _FILL_CURRENCY_PROVENANCE_UNRESOLVED

    if tainted_keys:
        expanded_keys = set(tainted_keys)
        pos_sources = [
            *_iter_position_mappings(raw.get("positions")),
            *_iter_position_mappings(eff_facts.get("positions") if isinstance(eff_facts, Mapping) else None),
        ]
        for pos in pos_sources:
            lookup = _position_lookup_keys(pos)
            if any(k in tainted_keys for k in lookup):
                expanded_keys.update(lookup)
        tainted_keys = expanded_keys

    return tainted_keys, drop_all, provenance_reason


def _strip_fill_currency_from_position(pos: Mapping[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in pos.items() if k not in _FUTURE_MARK_POSITION_CURRENCY_KEYS}


def _position_is_fill_currency_tainted(
    pos: Mapping[str, Any],
    *,
    tainted_fill_currency_keys: Optional[Set[str]] = None,
    drop_all_fill_currencies: bool = False,
    fallback_symbol: str = "",
) -> bool:
    if drop_all_fill_currencies:
        return True
    if not tainted_fill_currency_keys or not isinstance(pos, Mapping):
        return False
    return any(
        k in tainted_fill_currency_keys
        for k in _position_lookup_keys(pos, fallback_symbol=fallback_symbol)
    )


def _position_currency_is_fill_tainted(
    position: Mapping[str, Any],
    ledger_pnl: Optional[Mapping[str, Any]],
) -> bool:
    if not isinstance(position, Mapping) or not isinstance(ledger_pnl, Mapping):
        return False
    drop_all = bool(ledger_pnl.get("_drop_all_fill_currencies"))
    raw_keys = ledger_pnl.get("_future_fill_currency_keys")
    key_set = set(raw_keys) if isinstance(raw_keys, (list, set, tuple, frozenset)) else None
    return _position_is_fill_currency_tainted(
        position,
        tainted_fill_currency_keys=key_set,
        drop_all_fill_currencies=drop_all,
    )


def _strip_future_mark_from_position(pos: Mapping[str, Any]) -> Dict[str, Any]:
    drop_keys = _FUTURE_MARK_POSITION_KEYS | _FUTURE_MARK_POSITION_CURRENCY_KEYS
    return {k: v for k, v in pos.items() if k not in drop_keys}


def _sanitize_position_value_for_cutoff(
    value: Any,
    snapshot_dt: datetime,
    *,
    future_mark_reasons_by_key: Mapping[str, str],
    future_mark_observed_reasons_by_key: Optional[Mapping[str, str]] = None,
    raw_pnl_after_cutoff: bool,
    tainted_fill_currency_keys: Optional[Set[str]] = None,
    drop_all_fill_currencies: bool = False,
) -> Any:
    if isinstance(value, Mapping):
        sanitized_map: Dict[Any, Any] = {}
        for sym_key, item in value.items():
            if isinstance(item, Mapping):
                if (
                    _position_mark_cutoff_reason(
                        item,
                        snapshot_dt,
                        future_mark_reasons_by_key=future_mark_reasons_by_key,
                        future_mark_observed_reasons_by_key=future_mark_observed_reasons_by_key,
                        raw_pnl_after_cutoff=raw_pnl_after_cutoff,
                        fallback_symbol=str(sym_key),
                    )
                    is not None
                ):
                    sanitized_map[sym_key] = _strip_future_mark_from_position(item)
                elif _position_is_fill_currency_tainted(
                    item,
                    tainted_fill_currency_keys=tainted_fill_currency_keys,
                    drop_all_fill_currencies=drop_all_fill_currencies,
                    fallback_symbol=str(sym_key),
                ):
                    sanitized_map[sym_key] = _strip_fill_currency_from_position(item)
                else:
                    sanitized_map[sym_key] = item
            else:
                sanitized_map[sym_key] = item
        return sanitized_map
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        sanitized_list: List[Any] = []
        for item in value:
            if isinstance(item, Mapping):
                if (
                    _position_mark_cutoff_reason(
                        item,
                        snapshot_dt,
                        future_mark_reasons_by_key=future_mark_reasons_by_key,
                        future_mark_observed_reasons_by_key=future_mark_observed_reasons_by_key,
                        raw_pnl_after_cutoff=raw_pnl_after_cutoff,
                    )
                    is not None
                ):
                    sanitized_list.append(_strip_future_mark_from_position(item))
                elif _position_is_fill_currency_tainted(
                    item,
                    tainted_fill_currency_keys=tainted_fill_currency_keys,
                    drop_all_fill_currencies=drop_all_fill_currencies,
                ):
                    sanitized_list.append(_strip_fill_currency_from_position(item))
                else:
                    sanitized_list.append(item)
            else:
                sanitized_list.append(item)
        return sanitized_list
    return value


def _agora_mark_valuation_identity(raw_marks: Any) -> Any:
    """Reduce mark_refs to a provenance-free valuation tuple."""
    if raw_marks is None or raw_marks == []:
        return ()
    if not isinstance(raw_marks, list):
        return ("raw", type(raw_marks).__name__, json.dumps(raw_marks, sort_keys=True, default=str))
    normalized: Set[Any] = set()
    for mark in raw_marks:
        if not isinstance(mark, Mapping):
            normalized.add((1, type(mark).__name__, json.dumps(mark, sort_keys=True, default=str)))
            continue
        raw_symbol = _clean_ledger_id(mark.get("symbol"))
        price_num = finite_number(mark.get("price"))
        price_key = (0, round(float(price_num), 6)) if price_num is not None else (1, repr(mark.get("price")))
        as_of_dt = parse_rfc3339(mark.get("as_of"))
        as_of_key = (0, iso_z(as_of_dt)) if as_of_dt is not None else (1, _clean_ledger_id(mark.get("as_of")))
        curr_val = normalize_iso_currency(mark.get("quote_currency") or mark.get("currency"))
        curr_key = (0, curr_val) if curr_val is not None else (1, "")
        normalized.add((0, raw_symbol, price_key, as_of_key, curr_key))
    return tuple(sorted(normalized))


def _agora_observation_valuation_identity(sample: Mapping[str, Any]) -> Tuple[Any, ...]:
    """Compare same-timestamp observations by valuation identity, ignoring event_id and mark provenance."""
    pnl_num = finite_number(sample.get("pnl"))
    eq_num = finite_number(sample.get("equity"))
    init_num = finite_number(sample.get("initial_cash"))
    cash_num = finite_number(sample.get("cash"))
    curr = normalize_iso_currency(
        sample.get("currency") or sample.get("pnl_currency") or sample.get("ledger_currency")
    )
    if "fill_count" in sample:
        raw_fc = sample.get("fill_count")
        fill_key: Any = (isinstance(raw_fc, bool), raw_fc)
    else:
        fill_key = None
    ps_raw = sample.get("period_start_at")
    ps_dt = parse_rfc3339(ps_raw)
    period_key: Optional[str] = iso_z(ps_dt) if ps_dt is not None else (_clean_ledger_id(ps_raw) or None)
    obs_bid = _clean_ledger_id(sample.get("runtime_binding_id") or sample.get("binding_id"))
    marks_key = _agora_mark_valuation_identity(sample.get("mark_refs"))
    return (
        round(float(pnl_num), 6) if pnl_num is not None else None,
        round(float(eq_num), 6) if eq_num is not None else None,
        round(float(init_num), 6) if init_num is not None else None,
        round(float(cash_num), 6) if cash_num is not None else None,
        curr,
        fill_key,
        period_key,
        obs_bid,
        marks_key,
    )


def _agora_observation_sort_key(sample: Mapping[str, Any]) -> Tuple[str, str]:
    return (
        str(sample.get("event_id") or ""),
        json.dumps(dict(sample), sort_keys=True, separators=(",", ":"), default=str),
    )


def _ledger_positions_have_open(positions: Any) -> bool:
    """Return True if any ledger position row is non-flat or unparseable."""
    if not isinstance(positions, list):
        return True
    for row in positions:
        if not isinstance(row, Mapping):
            return True
        raw_qty = row.get("quantity") if row.get("quantity") is not None else row.get("net_quantity")
        qty = finite_number(raw_qty)
        if qty is None or abs(qty) > 1e-12:
            return True
    return False


def _extract_agora_known_ledger_observations(
    raw: Mapping[str, Any],
    *,
    tenant_id: str = "",
    runtime_id: str = "",
    capital_pool_id: str = "",
    persona_id: str = "",
    binding_id: str = "",
    allowed_binding_ids: Optional[Set[str]] = None,
    snapshot_dt: Optional[datetime] = None,
) -> Tuple[List[Tuple[datetime, Dict[str, Any]]], Optional[str], Optional[str], List[Dict[str, Any]]]:
    """Extract account-scoped ledger observations and reject same-timestamp valuation conflicts."""
    samples_by_at: Dict[datetime, Dict[str, Any]] = {}
    identity_by_at: Dict[datetime, Tuple[Any, ...]] = {}
    post_close_failure: Optional[str] = None
    conflict_reason: Optional[str] = None
    rejected_obs: List[Dict[str, Any]] = []

    for obs in raw.get("quarter_equity_observations") or []:
        if not _observation_matches_account_scope(
            obs,
            tenant_id=tenant_id,
            runtime_id=runtime_id,
            capital_pool_id=capital_pool_id,
            persona_id=persona_id,
            binding_id=binding_id,
            allowed_binding_ids=allowed_binding_ids,
        ):
            continue
        at = parse_rfc3339(obs.get("as_of"))
        if snapshot_dt is not None and _observation_after_cutoff(obs, snapshot_dt):
            continue
        obs_event_id = _clean_ledger_id(obs.get("event_id"))
        if obs.get("status") != "known":
            reason = _clean_ledger_id(obs.get("reason")) or "unknown_valuation_observation"
            if reason in {"marks_unavailable", "missing_market_marks"}:
                post_close_failure = reason
            rejected_obs.append({"at": at, "event_id": obs_event_id, "reason": reason})
            continue
        if obs.get("valuation_method") != "fill_cash_ledger_mark_to_market":
            rejected_obs.append({"at": at, "event_id": obs_event_id, "reason": "invalid_valuation_method"})
            continue
        if at is None:
            rejected_obs.append({"at": None, "event_id": obs_event_id, "reason": "invalid_valuation_period"})
            continue
        pnl = finite_number(obs.get("pnl"))
        equity = finite_number(obs.get("equity") if obs.get("equity") is not None else obs.get("portfolio_value"))
        initial_cash = finite_number(obs.get("initial_cash"))
        if pnl is None or equity is None or initial_cash is None or initial_cash <= 0:
            rejected_obs.append(
                {"at": at, "event_id": obs_event_id, "reason": "invalid_or_cash_flow_adjusted_equity"}
            )
            continue
        if not math.isclose(equity, initial_cash + pnl, rel_tol=1e-9, abs_tol=1e-6):
            rejected_obs.append(
                {"at": at, "event_id": obs_event_id, "reason": "invalid_or_cash_flow_adjusted_equity"}
            )
            continue
        normalized = {**obs, "as_of": iso_z(at), "pnl": pnl, "equity": equity, "initial_cash": initial_cash}
        val_id = _agora_observation_valuation_identity(normalized)
        previous = samples_by_at.get(at)
        if previous is not None:
            if identity_by_at[at] != val_id:
                conflict_reason = "conflicting_valuation_observation"
            elif _agora_observation_sort_key(normalized) < _agora_observation_sort_key(previous):
                samples_by_at[at] = normalized
        else:
            samples_by_at[at] = normalized
            identity_by_at[at] = val_id

    if conflict_reason is not None:
        return [], post_close_failure, conflict_reason, rejected_obs
    ordered = sorted(samples_by_at.items(), key=lambda pair: pair[0])
    return ordered, post_close_failure, None, rejected_obs


def _resolve_raw_telemetry_currency(
    raw: Mapping[str, Any],
    *,
    tenant_id: Optional[str] = None,
    runtime_id: Optional[str] = None,
    capital_pool_id: Optional[str] = None,
    persona_id: Optional[str] = None,
    binding_id: Optional[str] = None,
    allowed_binding_ids: Optional[Set[str]] = None,
    latest_obs: Optional[Mapping[str, Any]] = None,
    facts: Optional[Mapping[str, Any]] = None,
    paper_account: Optional[Mapping[str, Any]] = None,
    snapshot_dt: Optional[datetime] = None,
    future_fill_currency_keys: Optional[Set[str]] = None,
    drop_all_fill_currencies: Optional[bool] = None,
    fill_currency_provenance_reason: Optional[str] = None,
) -> Tuple[Optional[str], str, Optional[str]]:
    """Resolve currency from telemetry, summary, positions, scoped cutoff-filtered observations, and ledger book."""
    clean_tenant = _clean_ledger_id(tenant_id)
    clean_runtime = _clean_ledger_id(runtime_id)
    clean_pool = _clean_ledger_id(capital_pool_id)
    clean_persona = _clean_ledger_id(persona_id)
    clean_bid = _clean_ledger_id(binding_id)
    effective_allowed_bindings = (
        allowed_binding_ids
        if allowed_binding_ids is not None
        else _verified_lineage_binding_ids(raw, facts, clean_bid)
    )

    filtered_raw: Dict[str, Any] = dict(raw)
    mark_scope_kwargs: Dict[str, Any] = {
        "tenant_id": clean_tenant,
        "runtime_id": clean_runtime,
        "capital_pool_id": clean_pool,
        "persona_id": clean_persona,
        "binding_id": clean_bid,
        "allowed_binding_ids": effective_allowed_bindings,
        "snapshot_dt": snapshot_dt,
    }
    raw_obs = raw.get("quarter_equity_observations")
    if isinstance(raw_obs, list):
        filtered_obs: List[Any] = []
        for obs in raw_obs:
            if not _observation_matches_account_scope(
                obs,
                tenant_id=clean_tenant,
                runtime_id=clean_runtime,
                capital_pool_id=clean_pool,
                persona_id=clean_persona,
                binding_id=clean_bid,
                allowed_binding_ids=effective_allowed_bindings,
            ):
                continue
            obs_at = parse_rfc3339(obs.get("as_of"))
            if snapshot_dt is not None and (obs_at is None or _observation_after_cutoff(obs, snapshot_dt)):
                continue
            if obs_at is not None:
                obs_as_of_norm = iso_z(obs_at)
                if obs.get("as_of") != obs_as_of_norm:
                    obs = {**obs, "as_of": obs_as_of_norm}
            if isinstance(obs.get("mark_refs"), list):
                obs = {
                    **obs,
                    "mark_refs": [
                        ref
                        for ref in obs["mark_refs"]
                        if _mark_matches_scope_and_cutoff(ref, **mark_scope_kwargs)
                    ],
                }
            filtered_obs.append(obs)
        filtered_raw["quarter_equity_observations"] = filtered_obs

    filtered_marks_map: Dict[Any, Any] = {}
    raw_marks_map = raw.get("_marks_by_symbol")
    if isinstance(raw_marks_map, Mapping):
        filtered_marks_map = {
            sym: mark
            for sym, mark in raw_marks_map.items()
            if _mark_matches_scope_and_cutoff(mark, **mark_scope_kwargs)
        }
        filtered_raw["_marks_by_symbol"] = filtered_marks_map

    filtered_mark_refs: List[Any] = []
    raw_mark_refs = raw.get("mark_refs")
    if isinstance(raw_mark_refs, list):
        filtered_mark_refs = [
            ref
            for ref in raw_mark_refs
            if _mark_matches_scope_and_cutoff(ref, **mark_scope_kwargs)
        ]
        filtered_raw["mark_refs"] = filtered_mark_refs

    if effective_allowed_bindings:
        filtered_raw["paper_account_lineage_binding_ids"] = sorted(effective_allowed_bindings)
    raw_last_fill = raw.get("last_fill")
    if isinstance(raw_last_fill, Mapping):
        lf_scope_ok = _observation_matches_account_scope(
            raw_last_fill,
            tenant_id=clean_tenant,
            runtime_id=clean_runtime,
            capital_pool_id=clean_pool,
            persona_id=clean_persona,
            binding_id=clean_bid,
            allowed_binding_ids=effective_allowed_bindings,
        )
        lf_after_cutoff = False
        if snapshot_dt is not None:
            has_lf_ts, lf_at = _last_fill_timestamp(raw_last_fill)
            if has_lf_ts and (lf_at is None or lf_at > snapshot_dt):
                lf_after_cutoff = True
        if not lf_scope_ok or lf_after_cutoff:
            filtered_raw.pop("last_fill", None)
    elif isinstance(raw_last_fill, str) and raw_last_fill.strip() and snapshot_dt is not None:
        lf_at = parse_rfc3339(raw_last_fill)
        if lf_at is None or lf_at > snapshot_dt:
            filtered_raw.pop("last_fill", None)

    fill_provenance_reason: Optional[str] = fill_currency_provenance_reason
    if snapshot_dt is not None:
        raw_pnl_at_dt, raw_pnl_after_cutoff = _raw_pnl_is_after_cutoff(
            raw,
            snapshot_dt,
            tenant_id=clean_tenant,
            runtime_id=clean_runtime,
            capital_pool_id=clean_pool,
            persona_id=clean_persona,
            binding_id=clean_bid,
            allowed_binding_ids=effective_allowed_bindings,
        )
        if raw_pnl_after_cutoff:
            for key in (
                "pnl_currency",
                "pnl_currency_status",
                "pnl_at",
                "pnl_as_of",
                "pnl",
                "pnl_binding_id",
                "pnl_event_id",
                "initial_cash",
                "pnl_period_start_at",
            ):
                filtered_raw.pop(key, None)
            if isinstance(latest_obs, Mapping):
                if latest_obs.get("as_of"):
                    latest_obs_at = parse_rfc3339(latest_obs.get("as_of"))
                    filtered_raw["pnl_at"] = (
                        iso_z(latest_obs_at) if latest_obs_at is not None else latest_obs["as_of"]
                    )
                if latest_obs.get("pnl") is not None:
                    filtered_raw["pnl"] = latest_obs["pnl"]
            if isinstance(filtered_raw.get("metrics"), Mapping):
                filtered_raw["metrics"] = {
                    k: v
                    for k, v in filtered_raw["metrics"].items()
                    if k not in ("pnl_currency", "pnl_currency_status", "pnl", "pnl_at", "pnl_as_of")
                }
        elif raw_pnl_at_dt is not None and filtered_raw.get("pnl_at"):
            filtered_raw["pnl_at"] = iso_z(raw_pnl_at_dt)
        if isinstance(filtered_raw.get("metrics"), Mapping):
            metrics_map = filtered_raw["metrics"]
            metrics_at_val = (
                metrics_map.get("pnl_at")
                or metrics_map.get("pnl_as_of")
                or metrics_map.get("as_of")
            )
            metrics_at_dt = (
                parse_rfc3339(metrics_at_val) if metrics_at_val not in (None, "") else None
            )
            metrics_obs_val = metrics_map.get("pnl_observed_at")
            metrics_obs_after = (
                metrics_obs_val not in (None, "")
                and _explicit_mark_timestamp_reason(
                    metrics_obs_val,
                    snapshot_dt,
                    invalid_reason="mark_observed_at_invalid",
                )
                is not None
            )
            if (metrics_at_dt is not None and metrics_at_dt > snapshot_dt) or metrics_obs_after:
                filtered_raw["metrics"] = {
                    k: v
                    for k, v in metrics_map.items()
                    if k not in ("pnl_currency", "pnl_currency_status", "currency", "pnl", "pnl_at", "pnl_as_of")
                }
        if future_fill_currency_keys is None or drop_all_fill_currencies is None:
            tainted_fill_keys, drop_all_fills, fill_provenance_reason = _collect_future_fill_currency_isolation(
                raw,
                tenant_id=clean_tenant,
                runtime_id=clean_runtime,
                capital_pool_id=clean_pool,
                persona_id=clean_persona,
                binding_id=clean_bid,
                allowed_binding_ids=effective_allowed_bindings,
                facts=facts,
                snapshot_dt=snapshot_dt,
            )
        else:
            tainted_fill_keys = set(future_fill_currency_keys)
            drop_all_fills = bool(drop_all_fill_currencies)
            fill_provenance_reason = fill_currency_provenance_reason
        if drop_all_fills:
            filtered_raw.pop("_currency_by_symbol", None)
        elif tainted_fill_keys and isinstance(filtered_raw.get("_currency_by_symbol"), Mapping):
            filtered_raw["_currency_by_symbol"] = {
                sym_key: sym_curr
                for sym_key, sym_curr in filtered_raw["_currency_by_symbol"].items()
                if _clean_ledger_id(sym_key) not in tainted_fill_keys
            }
        future_mark_reasons_by_key, future_mark_observed_reasons_by_key = _collect_future_mark_reasons_by_key(
            raw, snapshot_dt
        )
        for pos_key in _TELEMETRY_POSITION_COLLECTION_KEYS:
            if pos_key in filtered_raw:
                filtered_raw[pos_key] = _sanitize_position_value_for_cutoff(
                    filtered_raw[pos_key],
                    snapshot_dt,
                    future_mark_reasons_by_key=future_mark_reasons_by_key,
                    future_mark_observed_reasons_by_key=future_mark_observed_reasons_by_key,
                    raw_pnl_after_cutoff=raw_pnl_after_cutoff,
                    tainted_fill_currency_keys=tainted_fill_keys,
                    drop_all_fill_currencies=drop_all_fills,
                )
        for pos_key in _TELEMETRY_SINGLE_POSITION_KEYS:
            single_pos = filtered_raw.get(pos_key)
            if isinstance(single_pos, Mapping):
                if (
                    _position_mark_cutoff_reason(
                        single_pos,
                        snapshot_dt,
                        future_mark_reasons_by_key=future_mark_reasons_by_key,
                        future_mark_observed_reasons_by_key=future_mark_observed_reasons_by_key,
                        raw_pnl_after_cutoff=raw_pnl_after_cutoff,
                    )
                    is not None
                ):
                    filtered_raw[pos_key] = _strip_future_mark_from_position(single_pos)
                elif _position_is_fill_currency_tainted(
                    single_pos,
                    tainted_fill_currency_keys=tainted_fill_keys,
                    drop_all_fill_currencies=drop_all_fills,
                ):
                    filtered_raw[pos_key] = _strip_fill_currency_from_position(single_pos)
        raw_perf = filtered_raw.get("performance_telemetry")
        if isinstance(raw_perf, Mapping):
            sanitized_perf = dict(raw_perf)
            for pos_key in _TELEMETRY_POSITION_COLLECTION_KEYS:
                if pos_key in sanitized_perf:
                    sanitized_perf[pos_key] = _sanitize_position_value_for_cutoff(
                        sanitized_perf[pos_key],
                        snapshot_dt,
                        future_mark_reasons_by_key=future_mark_reasons_by_key,
                        future_mark_observed_reasons_by_key=future_mark_observed_reasons_by_key,
                        raw_pnl_after_cutoff=raw_pnl_after_cutoff,
                        tainted_fill_currency_keys=tainted_fill_keys,
                        drop_all_fill_currencies=drop_all_fills,
                    )
            for pos_key in _TELEMETRY_SINGLE_POSITION_KEYS:
                single_pos = sanitized_perf.get(pos_key)
                if isinstance(single_pos, Mapping):
                    if (
                        _position_mark_cutoff_reason(
                            single_pos,
                            snapshot_dt,
                            future_mark_reasons_by_key=future_mark_reasons_by_key,
                            future_mark_observed_reasons_by_key=future_mark_observed_reasons_by_key,
                            raw_pnl_after_cutoff=raw_pnl_after_cutoff,
                        )
                        is not None
                    ):
                        sanitized_perf[pos_key] = _strip_future_mark_from_position(single_pos)
                    elif _position_is_fill_currency_tainted(
                        single_pos,
                        tainted_fill_currency_keys=tainted_fill_keys,
                        drop_all_fill_currencies=drop_all_fills,
                    ):
                        sanitized_perf[pos_key] = _strip_fill_currency_from_position(single_pos)
            filtered_raw["performance_telemetry"] = sanitized_perf
        raw_by_underlying = filtered_raw.get("positions_by_underlying")
        if isinstance(raw_by_underlying, Mapping):
            sanitized_by_underlying: Dict[Any, Any] = {}
            for sym_key, group in raw_by_underlying.items():
                if isinstance(group, Mapping) and isinstance(group.get("instruments"), list):
                    sanitized_instruments: List[Any] = []
                    for inst in group["instruments"]:
                        if isinstance(inst, Mapping):
                            if (
                                _position_mark_cutoff_reason(
                                    inst,
                                    snapshot_dt,
                                    future_mark_reasons_by_key=future_mark_reasons_by_key,
                                    future_mark_observed_reasons_by_key=future_mark_observed_reasons_by_key,
                                    raw_pnl_after_cutoff=False,
                                    fallback_symbol=str(sym_key),
                                )
                                is not None
                            ):
                                sanitized_instruments.append(_strip_future_mark_from_position(inst))
                            elif _position_is_fill_currency_tainted(
                                inst,
                                tainted_fill_currency_keys=tainted_fill_keys,
                                drop_all_fill_currencies=drop_all_fills,
                                fallback_symbol=str(sym_key),
                            ):
                                sanitized_instruments.append(_strip_fill_currency_from_position(inst))
                            else:
                                sanitized_instruments.append(inst)
                        else:
                            sanitized_instruments.append(inst)
                    sanitized_by_underlying[sym_key] = {**group, "instruments": sanitized_instruments}
                else:
                    sanitized_by_underlying[sym_key] = group
            filtered_raw["positions_by_underlying"] = sanitized_by_underlying
        if isinstance(filtered_raw.get("summary"), Mapping):
            raw_sum_map = filtered_raw["summary"]
            sum_at_val = raw_sum_map.get("pnl_at") or raw_sum_map.get("pnl_as_of")
            sum_at_dt = parse_rfc3339(sum_at_val) if sum_at_val not in (None, "") else None
            sum_obs_val = raw_sum_map.get("pnl_observed_at")
            sum_obs_after = (
                sum_obs_val not in (None, "")
                and _explicit_mark_timestamp_reason(
                    sum_obs_val,
                    snapshot_dt,
                    invalid_reason="mark_observed_at_invalid",
                )
                is not None
            )
            if (
                (sum_at_dt is not None and sum_at_dt > snapshot_dt)
                or sum_obs_after
                or (
                    raw_pnl_after_cutoff
                    and raw_pnl_at_dt is not None
                    and sum_at_dt is not None
                    and sum_at_dt == raw_pnl_at_dt
                )
            ):
                filtered_raw["summary"] = {
                    k: v
                    for k, v in raw_sum_map.items()
                    if k not in ("pnl_currency", "pnl_currency_status", "currency")
                }

    currency, currency_status, currency_reason = resolve_ledger_pnl_currency(
        filtered_raw, binding_id=clean_bid or None
    )
    has_mixed = currency_status == "mixed"
    all_currencies: set[str] = set()
    if currency:
        all_currencies.add(currency)

    def _add_curr(value: Any) -> bool:
        norm = normalize_iso_currency(value)
        if norm:
            all_currencies.add(norm)
            return True
        return False

    metrics_obj = filtered_raw.get("metrics") if isinstance(filtered_raw.get("metrics"), Mapping) else {}
    raw_account_facts = (
        filtered_raw.get("account_facts") if isinstance(filtered_raw.get("account_facts"), Mapping) else {}
    )
    if _clean_ledger_id(filtered_raw.get("pnl_currency_status")).lower() == "mixed":
        has_mixed = True
    if _clean_ledger_id(metrics_obj.get("pnl_currency_status")).lower() == "mixed":
        has_mixed = True
    for candidate in (
        filtered_raw.get("pnl_currency"),
        filtered_raw.get("currency"),
        filtered_raw.get("ledger_currency"),
        metrics_obj.get("pnl_currency"),
        metrics_obj.get("currency"),
        raw_account_facts.get("currency"),
        raw_account_facts.get("pnl_currency"),
    ):
        _add_curr(candidate)

    raw_summary = filtered_raw.get("summary") if isinstance(filtered_raw.get("summary"), Mapping) else {}
    if _clean_ledger_id(raw_summary.get("pnl_currency_status")).lower() == "mixed":
        has_mixed = True
    for candidate in (raw_summary.get("pnl_currency"), raw_summary.get("currency")):
        _add_curr(candidate)

    for mark in filtered_marks_map.values():
        _add_curr(mark.get("quote_currency"))
        _add_curr(mark.get("currency"))

    for ref in filtered_mark_refs:
        _add_curr(ref.get("quote_currency"))
        _add_curr(ref.get("currency"))

    for pos in collect_all_telemetry_position_records(filtered_raw, facts):
        if _clean_ledger_id(pos.get("pnl_currency_status")).lower() == "mixed":
            has_mixed = True
        for candidate in (
            pos.get("currency"),
            pos.get("pnl_currency"),
            pos.get("quote_currency"),
            pos.get("ledger_currency"),
        ):
            _add_curr(candidate)
        nested = _pm12_management_nested_dict(pos, "instrument", "asset", "contract")
        for candidate in (nested.get("currency"), nested.get("quote_currency"), nested.get("pnl_currency")):
            _add_curr(candidate)

    for collection_key in ("ledgers", "constituent_ledgers", "member_virtual_books"):
        items = raw.get(collection_key)
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                if _clean_ledger_id(item.get("pnl_currency_status")).lower() == "mixed":
                    has_mixed = True
                for candidate in (item.get("pnl_currency"), item.get("currency"), item.get("quote_currency")):
                    _add_curr(candidate)

    for observation in filtered_raw.get("quarter_equity_observations") or []:
        if not isinstance(observation, Mapping) or observation.get("status") != "known":
            continue
        raw_pnl_at_cmp = filtered_raw.get("pnl_at")
        obs_as_of_cmp = observation.get("as_of")
        if raw_pnl_at_cmp and obs_as_of_cmp:
            raw_pnl_cmp_dt = parse_rfc3339(raw_pnl_at_cmp)
            obs_cmp_dt = parse_rfc3339(obs_as_of_cmp)
            if raw_pnl_cmp_dt is not None and obs_cmp_dt is not None:
                if obs_cmp_dt != raw_pnl_cmp_dt:
                    continue
            elif obs_as_of_cmp != raw_pnl_at_cmp:
                continue
        if _clean_ledger_id(observation.get("pnl_currency_status")).lower() == "mixed":
            has_mixed = True
        for candidate in (
            observation.get("currency"),
            observation.get("pnl_currency"),
            observation.get("ledger_currency"),
        ):
            _add_curr(candidate)
        for ref in observation.get("mark_refs") or []:
            if isinstance(ref, Mapping):
                _add_curr(ref.get("quote_currency"))
                _add_curr(ref.get("currency"))

    has_explicit_override = False
    if isinstance(latest_obs, Mapping):
        if _clean_ledger_id(latest_obs.get("pnl_currency_status")).lower() == "mixed":
            has_mixed = True
        for candidate in (
            latest_obs.get("currency"),
            latest_obs.get("pnl_currency"),
            latest_obs.get("ledger_currency"),
        ):
            if _add_curr(candidate):
                has_explicit_override = True
        for ref in latest_obs.get("mark_refs") or []:
            if _mark_matches_scope_and_cutoff(ref, **mark_scope_kwargs):
                _add_curr(ref.get("quote_currency"))
                _add_curr(ref.get("currency"))

    raw_book = raw.get("ledger_book") if isinstance(raw.get("ledger_book"), Mapping) else None
    for obj in (facts, paper_account, raw_book):
        if not isinstance(obj, Mapping):
            continue
        if _clean_ledger_id(obj.get("pnl_currency_status")).lower() == "mixed":
            has_mixed = True
        for candidate in (obj.get("currency"), obj.get("pnl_currency"), obj.get("ledger_currency")):
            if _add_curr(candidate):
                has_explicit_override = True

    if has_mixed or len(all_currencies) > 1:
        return None, "mixed", "mixed_currency_without_fx"
    if fill_provenance_reason is not None:
        return None, "unknown", fill_provenance_reason
    if len(all_currencies) == 1:
        if (
            currency is None
            and currency_reason == "ambiguous_position_currency"
            and not has_explicit_override
        ):
            return None, "unknown", "ambiguous_position_currency"
        return next(iter(all_currencies)), "single_currency", None
    return None, currency_status, currency_reason


def _agora_ledger_valuation_fill_reason(
    raw: Mapping[str, Any],
    latest_obs: Optional[Mapping[str, Any]],
    *,
    raw_pnl_after_cutoff: bool = False,
) -> Optional[str]:
    """Require valid matching fill counts between a published ledger book and its valuation sample."""
    book = raw.get("ledger_book")
    if raw.get("positions_source") != "ledger_book" or not isinstance(book, Mapping):
        return None
    facts = book.get("account_facts")
    if not isinstance(facts, Mapping):
        return None
    in_window_raw_pnl = raw.get("pnl") if not raw_pnl_after_cutoff else None
    if latest_obs is None and in_window_raw_pnl is None:
        return None
    book_fills = facts.get("fill_count", book.get("fill_count"))
    if "fill_count" not in facts and "fill_count" not in book and "revision" not in book:
        # Compact, unversioned summaries expose only a summary-level count.
        book_fills = raw.get("ledger_fill_count")
    sample_fills = latest_obs.get("fill_count") if latest_obs else None
    if any(type(count) is not int or count < 0 for count in (book_fills, sample_fills)):
        return "ledger_valuation_fill_count_unavailable"
    if book_fills != sample_fills:
        return "ledger_valuation_fill_count_mismatch"
    return None


def read_agora_ledger_pnl_facts(
    raw: Optional[Mapping[str, Any]],
    *,
    expected_tenant_id: Optional[str] = None,
    expected_tenant_ids: Optional[Iterable[str]] = None,
    expected_runtime_id: Optional[str] = None,
    expected_runtime_ids: Optional[Iterable[str]] = None,
    expected_binding_id: Optional[str] = None,
    expected_binding_ids: Optional[Iterable[str]] = None,
    expected_capital_pool_id: Optional[str] = None,
    expected_capital_pool_ids: Optional[Iterable[str]] = None,
    expected_persona_id: Optional[str] = None,
    expected_persona_ids: Optional[Iterable[str]] = None,
    expected_currency: Optional[str] = None,
    expected_currencies: Optional[Iterable[str]] = None,
    snapshot_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Read net PnL and account facts strictly from ``ledger_book.account_facts``.

    Pure request-scoped helper aligned with Management ``trading_performance.py``
    and ``strategies/paper_results.py``. Never reads legacy top-level
    ``realized_pnl`` / ``unrealized_pnl`` fields and never coerces missing,
    refused, or mismatched ledger data to ``0``.
    """
    exp_tenant = _clean_ledger_id(expected_tenant_id)
    exp_tenant_set = {
        _clean_ledger_id(val)
        for val in (expected_tenant_ids or ())
        if _clean_ledger_id(val)
    }
    if exp_tenant:
        exp_tenant_set.add(exp_tenant)
    if len(exp_tenant_set) > 1:
        return _unavailable_ledger_pnl("account_tenant_mismatch", scope_mismatch=True)

    exp_runtime = _clean_ledger_id(expected_runtime_id)
    exp_runtime_set = {
        _clean_ledger_id(val)
        for val in (expected_runtime_ids or ())
        if _clean_ledger_id(val)
    }
    if exp_runtime:
        exp_runtime_set.add(exp_runtime)
    if len(exp_runtime_set) > 1:
        return _unavailable_ledger_pnl("account_runtime_mismatch", scope_mismatch=True)

    exp_pool = _clean_ledger_id(expected_capital_pool_id)
    exp_pool_set = {
        _clean_ledger_id(val)
        for val in (expected_capital_pool_ids or ())
        if _clean_ledger_id(val)
    }
    if exp_pool:
        exp_pool_set.add(exp_pool)
    if len(exp_pool_set) > 1:
        return _unavailable_ledger_pnl("account_pool_mismatch", scope_mismatch=True)

    exp_persona = _clean_ledger_id(expected_persona_id)
    exp_persona_set = {
        _clean_ledger_id(val)
        for val in (expected_persona_ids or ())
        if _clean_ledger_id(val)
    }
    if exp_persona:
        exp_persona_set.add(exp_persona)
    if len(exp_persona_set) > 1:
        return _unavailable_ledger_pnl("account_persona_mismatch", scope_mismatch=True)

    exp_binding = _clean_ledger_id(expected_binding_id)
    exp_binding_set = {
        _clean_ledger_id(val)
        for val in (expected_binding_ids or ())
        if _clean_ledger_id(val)
    }
    if exp_binding:
        exp_binding_set.add(exp_binding)
    if len(exp_binding_set) > 1:
        return _unavailable_ledger_pnl(
            "binding_mismatch",
            scope_mismatch=True,
            binding_id=exp_binding or sorted(exp_binding_set)[0],
        )

    if not isinstance(raw, Mapping) or not raw:
        return _unavailable_ledger_pnl("telemetry_unavailable")

    snapshot_dt = parse_rfc3339(snapshot_at) if snapshot_at else None
    snapshot_at_norm: Optional[str] = (
        iso_z(snapshot_dt) if snapshot_dt is not None else (_clean_ledger_id(snapshot_at) or None)
    )
    future_mark_reasons_by_key, future_mark_observed_reasons_by_key = _collect_future_mark_reasons_by_key(
        raw, snapshot_dt
    )
    raw_pnl_at, raw_pnl_after_cutoff = _raw_pnl_is_after_cutoff(raw, snapshot_dt)
    effective_tenant = ""
    effective_runtime = ""
    effective_pool = ""
    effective_persona = ""
    allowed_binding_ids: Set[str] = set()
    future_fill_currency_keys: Set[str] = set()
    drop_all_fill_currencies = False
    effective_drop_all_fill_currencies = False

    def _unavailable(reason: str, **kwargs: Any) -> Dict[str, Any]:
        return _unavailable_ledger_pnl(
            reason,
            snapshot_at=snapshot_at_norm,
            tenant_id=effective_tenant or None,
            runtime_id=effective_runtime or None,
            capital_pool_id=effective_pool or None,
            persona_id=effective_persona or None,
            allowed_binding_ids=allowed_binding_ids,
            future_mark_reasons_by_key=future_mark_reasons_by_key,
            future_mark_observed_reasons_by_key=future_mark_observed_reasons_by_key,
            raw_pnl_after_cutoff=raw_pnl_after_cutoff,
            future_fill_currency_keys=future_fill_currency_keys,
            drop_all_fill_currencies=effective_drop_all_fill_currencies,
            **kwargs,
        )

    book = raw.get("ledger_book") if isinstance(raw.get("ledger_book"), Mapping) else None
    pa = book.get("paper_account") if isinstance(book, Mapping) and isinstance(book.get("paper_account"), Mapping) else {}
    raw_facts = (
        book.get("account_facts")
        if isinstance(book, Mapping) and isinstance(book.get("account_facts"), Mapping)
        else None
    )

    exp_currency_set = {
        norm
        for val in (expected_currencies or ())
        for norm in [normalize_iso_currency(val)]
        if norm
    }
    single_exp_curr = normalize_iso_currency(expected_currency)
    if single_exp_curr:
        exp_currency_set.add(single_exp_curr)
    expected_currency_conflict = len(exp_currency_set) > 1
    effective_exp_currency = next(iter(exp_currency_set)) if len(exp_currency_set) == 1 else None

    scope_positions = _collect_position_scope_records(raw, raw_facts)

    tenant_ids = {
        val
        for val in (
            *exp_tenant_set,
            _clean_ledger_id(raw.get("tenant_id")),
            _clean_ledger_id(pa.get("tenant_id")),
            *(_clean_ledger_id(pos.get("tenant_id")) for pos in scope_positions),
        )
        if val
    }
    if len(tenant_ids) > 1:
        return _unavailable("account_tenant_mismatch", scope_mismatch=True)

    runtime_ids = {
        val
        for val in (
            *exp_runtime_set,
            _clean_ledger_id(raw.get("runtime_id")),
            _clean_ledger_id(pa.get("runtime_id")),
            *(_clean_ledger_id(pos.get("runtime_id")) for pos in scope_positions),
        )
        if val
    }
    if len(runtime_ids) > 1:
        return _unavailable("account_runtime_mismatch", scope_mismatch=True)

    pool_ids = {
        val
        for val in (
            *exp_pool_set,
            _clean_ledger_id(raw.get("capital_pool_id")),
            _clean_ledger_id(raw.get("pool_id")),
            _clean_ledger_id(pa.get("capital_pool_id")),
            _clean_ledger_id(pa.get("pool_id")),
            *(
                _clean_ledger_id(pos.get(key))
                for pos in scope_positions
                for key in ("capital_pool_id", "pool_id")
            ),
        )
        if val
    }
    if len(pool_ids) > 1:
        return _unavailable("account_pool_mismatch", scope_mismatch=True)

    persona_ids = {
        val
        for val in (
            *exp_persona_set,
            _clean_ledger_id(raw.get("persona_id")),
            _clean_ledger_id(pa.get("persona_id")),
            *(
                _clean_ledger_id(pos.get(key))
                for pos in scope_positions
                for key in ("persona_id", "servant_persona_id")
            ),
        )
        if val
    }
    if len(persona_ids) > 1:
        return _unavailable("account_persona_mismatch", scope_mismatch=True)

    effective_tenant = (
        exp_tenant
        or next(iter(exp_tenant_set), "")
        or _clean_ledger_id(raw.get("tenant_id"))
        or _clean_ledger_id(pa.get("tenant_id"))
    )
    effective_runtime = (
        exp_runtime
        or next(iter(exp_runtime_set), "")
        or _clean_ledger_id(raw.get("runtime_id"))
        or _clean_ledger_id(pa.get("runtime_id"))
    )
    effective_pool = (
        exp_pool
        or next(iter(exp_pool_set), "")
        or _clean_ledger_id(raw.get("capital_pool_id"))
        or _clean_ledger_id(raw.get("pool_id"))
        or _clean_ledger_id(pa.get("capital_pool_id"))
        or _clean_ledger_id(pa.get("pool_id"))
    )
    effective_persona = (
        exp_persona
        or next(iter(exp_persona_set), "")
        or _clean_ledger_id(raw.get("persona_id"))
        or _clean_ledger_id(pa.get("persona_id"))
    )

    raw_runtime_bid = _clean_ledger_id(raw.get("runtime_binding_id"))
    raw_legacy_bid = _clean_ledger_id(raw.get("binding_id"))
    pnl_bid = _clean_ledger_id(raw.get("pnl_binding_id"))
    book_bid = _clean_ledger_id(book.get("binding_id")) if isinstance(book, Mapping) else ""
    effective_bid = exp_binding or next(iter(exp_binding_set), "") or raw_runtime_bid or raw_legacy_bid or book_bid
    binding_ids = {
        val
        for val in (
            *exp_binding_set,
            raw_runtime_bid,
            raw_legacy_bid,
            pnl_bid,
            book_bid,
            *(
                _clean_ledger_id(pos.get(key))
                for pos in scope_positions
                for key in ("runtime_binding_id", "binding_id")
            ),
        )
        if val
    }
    if len(binding_ids) > 1:
        return _unavailable(
            "binding_mismatch",
            scope_mismatch=True,
            binding_id=effective_bid or None,
        )

    pa_deployment_mode = _clean_ledger_id(pa.get("deployment_mode")).lower()
    if pa_deployment_mode and pa_deployment_mode != "paper":
        return _unavailable(
            "paper_account_deployment_mode_mismatch",
            scope_mismatch=True,
            binding_id=effective_bid or None,
        )

    if isinstance(raw_facts, Mapping) and raw_facts.get("binding_lineage") is not None:
        raw_lineage = raw_facts.get("binding_lineage")
        if (
            not isinstance(raw_lineage, list)
            or not raw_lineage
            or any(not isinstance(item, str) or not item.strip() for item in raw_lineage)
        ):
            return _unavailable(
                "binding_lineage_invalid",
                scope_mismatch=True,
                binding_id=effective_bid or None,
            )
        if effective_bid and raw_lineage[-1].strip() != effective_bid:
            return _unavailable(
                "binding_mismatch",
                scope_mismatch=True,
                binding_id=effective_bid or None,
            )

    allowed_binding_ids = _verified_lineage_binding_ids(raw, raw_facts, effective_bid)
    raw_pnl_at, raw_pnl_after_cutoff = _raw_pnl_is_after_cutoff(
        raw,
        snapshot_dt,
        tenant_id=effective_tenant,
        runtime_id=effective_runtime,
        capital_pool_id=effective_pool,
        persona_id=effective_persona,
        binding_id=effective_bid,
        allowed_binding_ids=allowed_binding_ids,
    )
    future_fill_currency_keys, drop_all_fill_currencies, fill_currency_provenance_reason = (
        _collect_future_fill_currency_isolation(
            raw,
            tenant_id=effective_tenant,
            runtime_id=effective_runtime,
            capital_pool_id=effective_pool,
            persona_id=effective_persona,
            binding_id=effective_bid,
            allowed_binding_ids=allowed_binding_ids,
            facts=raw_facts,
            snapshot_dt=snapshot_dt,
        )
    )
    effective_drop_all_fill_currencies = bool(
        drop_all_fill_currencies or fill_currency_provenance_reason is not None
    )
    valuation_failure = (
        raw.get("_valuation_failure") if isinstance(raw.get("_valuation_failure"), Mapping) else None
    )
    valuation_failure_code = (
        _clean_ledger_id(valuation_failure.get("code") or valuation_failure.get("status")) or None
        if valuation_failure
        else None
    )
    known_obs, obs_post_close_failure, obs_conflict_reason, rejected_obs = (
        _extract_agora_known_ledger_observations(
            raw,
            tenant_id=effective_tenant,
            runtime_id=effective_runtime,
            capital_pool_id=effective_pool,
            persona_id=effective_persona,
            binding_id=effective_bid,
            allowed_binding_ids=allowed_binding_ids,
            snapshot_dt=snapshot_dt,
        )
    )
    if not valuation_failure_code and obs_post_close_failure:
        valuation_failure_code = obs_post_close_failure
    latest_obs: Optional[Dict[str, Any]] = known_obs[-1][1] if known_obs else None
    latest_obs_at: Optional[datetime] = known_obs[-1][0] if known_obs else None
    raw_pnl_event_id = _clean_ledger_id(raw.get("pnl_event_id"))
    rejected_valuation_reason: Optional[str] = None
    if rejected_obs:
        if raw_pnl_after_cutoff:
            matched_rejected = [
                item
                for item in rejected_obs
                if latest_obs_at is None or item["at"] is None or item["at"] >= latest_obs_at
            ]
        else:
            matched_rejected = (
                [item for item in rejected_obs if raw_pnl_event_id and item["event_id"] == raw_pnl_event_id]
                if raw_pnl_event_id
                else []
            )
            if not matched_rejected:
                matched_rejected = [
                    item
                    for item in rejected_obs
                    if raw_pnl_at is None or item["at"] is None or item["at"] >= raw_pnl_at
                ]
        if matched_rejected:
            matched_rejected.sort(
                key=lambda item: (
                    item["at"] is not None,
                    item["at"] or datetime.min.replace(tzinfo=timezone.utc),
                )
            )
            rejected_valuation_reason = matched_rejected[-1]["reason"]

    raw_currency, raw_currency_status, raw_currency_reason = _resolve_raw_telemetry_currency(
        raw,
        tenant_id=effective_tenant or None,
        runtime_id=effective_runtime or None,
        capital_pool_id=effective_pool or None,
        persona_id=effective_persona or None,
        binding_id=effective_bid or None,
        allowed_binding_ids=allowed_binding_ids,
        latest_obs=latest_obs,
        facts=raw_facts,
        paper_account=pa,
        snapshot_dt=snapshot_dt,
        future_fill_currency_keys=future_fill_currency_keys,
        drop_all_fill_currencies=drop_all_fill_currencies,
        fill_currency_provenance_reason=fill_currency_provenance_reason,
    )
    if raw_currency_status == "mixed":
        unavail_curr: Optional[str] = None
        unavail_curr_status = "mixed"
        unavail_curr_reason: Optional[str] = raw_currency_reason or "mixed_currency_without_fx"
    elif expected_currency_conflict or (
        effective_exp_currency and raw_currency and raw_currency != effective_exp_currency
    ):
        unavail_curr = None
        unavail_curr_status = "mismatch"
        unavail_curr_reason = "currency_mismatch"
    else:
        unavail_curr = raw_currency
        unavail_curr_status = raw_currency_status
        unavail_curr_reason = raw_currency_reason

    valuation_obs: Optional[Dict[str, Any]] = latest_obs
    valuation_fill_count_reason: Optional[str] = None
    valuation_funding_reason: Optional[str] = None
    raw_facts_initial = (
        finite_number(raw_facts.get("initial_cash"))
        if isinstance(raw_facts, Mapping)
        else None
    )
    raw_facts_cash = (
        finite_number(raw_facts.get("cash"))
        if isinstance(raw_facts, Mapping)
        else None
    )
    raw_facts_positions = (
        raw_facts.get("positions")
        if isinstance(raw_facts, Mapping)
        else None
    )
    if valuation_obs is not None or not rejected_valuation_reason:
        valuation_fill_count_reason = _agora_ledger_valuation_fill_reason(
            raw,
            valuation_obs,
            raw_pnl_after_cutoff=raw_pnl_after_cutoff,
        )
        if valuation_fill_count_reason is not None:
            valuation_obs = None
    if valuation_obs is not None:
        if raw_facts_initial is not None:
            obs_initial = finite_number(valuation_obs.get("initial_cash"))
            if (
                raw_facts_initial <= 0
                or obs_initial is None
                or obs_initial <= 0
                or not math.isclose(obs_initial, raw_facts_initial, rel_tol=1e-9, abs_tol=1e-6)
            ):
                valuation_obs = None
                valuation_funding_reason = "valuation_initial_cash_mismatch"
        if valuation_obs is not None and raw_facts_cash is not None:
            obs_cash = finite_number(valuation_obs.get("cash"))
            if obs_cash is not None and not math.isclose(obs_cash, raw_facts_cash, rel_tol=1e-9, abs_tol=1e-6):
                valuation_obs = None
                valuation_funding_reason = "valuation_cash_mismatch"
        if (
            valuation_obs is not None
            and raw_facts_cash is not None
            and isinstance(raw_facts_positions, list)
            and not _ledger_positions_have_open(raw_facts_positions)
        ):
            obs_equity = finite_number(valuation_obs.get("equity"))
            if obs_equity is not None and not math.isclose(obs_equity, raw_facts_cash, rel_tol=1e-9, abs_tol=1e-6):
                valuation_obs = None
                valuation_funding_reason = "valuation_cash_mismatch"

    valuation_pnl_num = finite_number(valuation_obs.get("pnl")) if valuation_obs else None
    initial_cash = finite_number(valuation_obs.get("initial_cash")) if valuation_obs else None
    equity_num = finite_number(valuation_obs.get("equity")) if valuation_obs else None
    if (
        valuation_pnl_num is None
        and not obs_conflict_reason
        and not valuation_fill_count_reason
        and not valuation_funding_reason
        and not rejected_valuation_reason
    ):
        if not raw_pnl_after_cutoff:
            valuation_pnl_num = finite_number(raw.get("pnl"))
            if valuation_pnl_num is not None:
                initial_cash = finite_number(raw.get("initial_cash"))
                raw_pv = raw.get("portfolio_value") if raw.get("portfolio_value") is not None else raw.get("equity")
                equity_num = finite_number(raw_pv)
                if equity_num is None and initial_cash is not None and initial_cash > 0:
                    equity_num = round(initial_cash + valuation_pnl_num, 6)
                if raw_facts_initial is not None and (
                    raw_facts_initial <= 0
                    or (
                        initial_cash is not None
                        and (
                            initial_cash <= 0
                            or not math.isclose(initial_cash, raw_facts_initial, rel_tol=1e-9, abs_tol=1e-6)
                        )
                    )
                ):
                    valuation_pnl_num = None
                    initial_cash = None
                    equity_num = None
                    valuation_funding_reason = "valuation_initial_cash_mismatch"
                elif (
                    initial_cash is not None
                    and initial_cash > 0
                    and equity_num is not None
                    and not math.isclose(equity_num, initial_cash + valuation_pnl_num, rel_tol=1e-9, abs_tol=1e-6)
                ):
                    valuation_pnl_num = None
                    initial_cash = None
                    equity_num = None
                    valuation_funding_reason = "invalid_or_cash_flow_adjusted_equity"
                elif raw_facts_cash is not None:
                    raw_cash = finite_number(raw.get("cash"))
                    if raw_cash is not None and not math.isclose(raw_cash, raw_facts_cash, rel_tol=1e-9, abs_tol=1e-6):
                        valuation_pnl_num = None
                        initial_cash = None
                        equity_num = None
                        valuation_funding_reason = "valuation_cash_mismatch"
                    elif (
                        isinstance(raw_facts_positions, list)
                        and not _ledger_positions_have_open(raw_facts_positions)
                        and equity_num is not None
                        and not math.isclose(equity_num, raw_facts_cash, rel_tol=1e-9, abs_tol=1e-6)
                    ):
                        valuation_pnl_num = None
                        initial_cash = None
                        equity_num = None
                        valuation_funding_reason = "valuation_cash_mismatch"
    if initial_cash is not None and initial_cash <= 0:
        initial_cash = None
    valuation_pnl = (
        normalize_zero(round(valuation_pnl_num, 6)) if valuation_pnl_num is not None else None
    )

    explicit_stale = _telemetry_is_explicitly_stale(raw)
    positions_source = _clean_ledger_id(raw.get("positions_source")) or None

    raw_dict = dict(raw)
    refusal_code = current_ledger_refusal(raw_dict)
    if not refusal_code and isinstance(book, Mapping) and book.get("event_time") is None:
        refusal = book.get("refusal")
        if isinstance(refusal, Mapping) and _clean_ledger_id(refusal.get("code")):
            refusal_code = _clean_ledger_id(refusal.get("code"))
    if refusal_code:
        return _unavailable(
            refusal_code,
            ledger_book_refused=True,
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            valuation_pnl=valuation_pnl,
            initial_cash=round(initial_cash, 6) if initial_cash is not None else None,
        )

    if positions_source != "ledger_book":
        unavail_reason = (
            unavail_curr_reason
            if unavail_curr_status in ("mixed", "mismatch") and unavail_curr_reason
            else (_clean_ledger_id(raw.get("positions_unavailable_reason")) or "ledger_book_unavailable")
        )
        return _unavailable(
            unavail_reason,
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            currency=unavail_curr,
            currency_status=unavail_curr_status,
            currency_reason=unavail_curr_reason,
            valuation_pnl=valuation_pnl,
            initial_cash=round(initial_cash, 6) if initial_cash is not None else None,
        )

    if snapshot_dt is not None and isinstance(book, Mapping):
        book_event_raw = book.get("event_time")
        book_event_dt = parse_rfc3339(book_event_raw) if book_event_raw not in (None, "") else None
        if book_event_dt is None:
            return _unavailable(
                "ledger_book_event_time_missing" if book_event_raw in (None, "") else "ledger_book_event_time_invalid",
                ledger_book_after_cutoff=True,
                stale=explicit_stale,
                positions_source=positions_source,
                binding_id=effective_bid or None,
            )
        if book_event_dt > snapshot_dt:
            return _unavailable(
                "ledger_book_after_snapshot_cutoff",
                ledger_book_after_cutoff=True,
                stale=explicit_stale,
                positions_source=positions_source,
                binding_id=effective_bid or None,
            )

    facts = ledger_facts(raw_dict)
    if facts is None:
        return _unavailable(
            "ledger_book_realized_pnl_unavailable",
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            valuation_pnl=valuation_pnl,
            initial_cash=round(initial_cash, 6) if initial_cash is not None else None,
        )

    facts_reason = facts.get("unavailable_reason")
    if isinstance(facts_reason, str) and facts_reason.strip():
        return _unavailable(
            facts_reason.strip(),
            ledger_book_refused=True,
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            valuation_pnl=valuation_pnl,
            initial_cash=round(initial_cash, 6) if initial_cash is not None else None,
        )

    if not isinstance(facts.get("positions"), list):
        return _unavailable(
            "paper_ledger_positions_unavailable",
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            valuation_pnl=valuation_pnl,
            initial_cash=round(initial_cash, 6) if initial_cash is not None else None,
        )

    if not book_bid:
        return _unavailable(
            "ledger_book_binding_id_missing",
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            valuation_pnl=valuation_pnl,
            initial_cash=round(initial_cash, 6) if initial_cash is not None else None,
        )

    raw_pa = book.get("paper_account") if isinstance(book, Mapping) else None
    required_pa_keys = ("tenant_id", "runtime_id", "capital_pool_id", "deployment_mode")
    if not isinstance(raw_pa, Mapping) or any(
        not isinstance(raw_pa.get(key), str) or not raw_pa.get(key).strip()
        for key in required_pa_keys
    ):
        return _unavailable(
            "ledger_book_paper_account_missing",
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            valuation_pnl=valuation_pnl,
            initial_cash=round(initial_cash, 6) if initial_cash is not None else None,
        )
    if _clean_ledger_id(raw_pa.get("deployment_mode")).lower() != "paper":
        return _unavailable(
            "paper_account_deployment_mode_mismatch",
            scope_mismatch=True,
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
        )

    book_rev = book.get("revision") if isinstance(book, Mapping) else None
    if isinstance(book_rev, bool) or not isinstance(book_rev, int) or book_rev < 0:
        return _unavailable(
            "ledger_book_revision_missing",
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            valuation_pnl=valuation_pnl,
            initial_cash=round(initial_cash, 6) if initial_cash is not None else None,
        )

    facts_rev = facts.get("ledger_revision")
    if isinstance(facts_rev, bool) or not isinstance(facts_rev, int) or facts_rev < 0:
        return _unavailable(
            "ledger_book_revision_missing",
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            ledger_revision=book_rev,
            valuation_pnl=valuation_pnl,
            initial_cash=round(initial_cash, 6) if initial_cash is not None else None,
        )
    if facts_rev != book_rev:
        return _unavailable(
            "ledger_book_revision_mismatch",
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            ledger_revision=book_rev,
            valuation_pnl=valuation_pnl,
            initial_cash=round(initial_cash, 6) if initial_cash is not None else None,
        )

    currency, currency_status, currency_reason = _resolve_raw_telemetry_currency(
        raw,
        tenant_id=effective_tenant or None,
        runtime_id=effective_runtime or None,
        capital_pool_id=effective_pool or None,
        persona_id=effective_persona or None,
        binding_id=effective_bid or None,
        allowed_binding_ids=allowed_binding_ids,
        latest_obs=latest_obs,
        facts=facts,
        paper_account=pa,
        snapshot_dt=snapshot_dt,
        future_fill_currency_keys=future_fill_currency_keys,
        drop_all_fill_currencies=drop_all_fill_currencies,
        fill_currency_provenance_reason=fill_currency_provenance_reason,
    )
    facts_fill_count = _non_negative_int(facts.get("fill_count"))

    if currency_status == "mixed":
        return _unavailable(
            currency_reason or "mixed_currency_without_fx",
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            ledger_revision=book_rev,
            currency=None,
            currency_status="mixed",
            currency_reason=currency_reason or "mixed_currency_without_fx",
            valuation_pnl=valuation_pnl,
            initial_cash=round(initial_cash, 6) if initial_cash is not None else None,
            fill_count=facts_fill_count,
        )
    if expected_currency_conflict:
        return _unavailable(
            "currency_mismatch",
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            ledger_revision=book_rev,
            currency=None,
            currency_status="mismatch",
            currency_reason="currency_mismatch",
            valuation_pnl=valuation_pnl,
            initial_cash=round(initial_cash, 6) if initial_cash is not None else None,
            fill_count=facts_fill_count,
        )
    if currency is None:
        return _unavailable(
            currency_reason or "missing_currency",
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            ledger_revision=book_rev,
            currency=None,
            currency_status="unknown",
            currency_reason=currency_reason or "missing_currency",
            valuation_pnl=valuation_pnl,
            initial_cash=round(initial_cash, 6) if initial_cash is not None else None,
            fill_count=facts_fill_count,
        )
    if effective_exp_currency and currency != effective_exp_currency:
        return _unavailable(
            "currency_mismatch",
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            ledger_revision=book_rev,
            currency=None,
            currency_status="mismatch",
            currency_reason="currency_mismatch",
            valuation_pnl=valuation_pnl,
            initial_cash=round(initial_cash, 6) if initial_cash is not None else None,
            fill_count=facts_fill_count,
        )

    if obs_conflict_reason:
        return _unavailable(
            obs_conflict_reason,
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            ledger_revision=book_rev,
            currency=currency,
            currency_status=currency_status,
            currency_reason=currency_reason,
            fill_count=facts_fill_count,
        )

    net_realized, realized_reason = _extract_fill_ledger_realized_pnl(raw)
    if realized_reason is not None or net_realized is None:
        return _unavailable(
            realized_reason or "ledger_book_realized_pnl_unavailable",
            stale=explicit_stale,
            positions_source=positions_source,
            binding_id=effective_bid or None,
            ledger_revision=book_rev,
            currency=currency,
            currency_status=currency_status,
            currency_reason=currency_reason,
            valuation_pnl=valuation_pnl,
            initial_cash=round(initial_cash, 6) if initial_cash is not None else None,
            fill_count=facts_fill_count,
        )
    realized_pnl = normalize_zero(net_realized)

    unavailable_reasons: Dict[str, str] = {}
    if valuation_pnl is not None:
        unrealized_pnl: Optional[float] = normalize_zero(round(valuation_pnl - realized_pnl, 6))
        valuation_unavail_reason: Optional[str] = None
    else:
        unrealized_pnl = None
        valuation_unavail_reason = (
            valuation_fill_count_reason
            or valuation_funding_reason
            or rejected_valuation_reason
            or valuation_failure_code
            or "missing_pnl"
        )
        unavailable_reasons["unrealized_pnl"] = valuation_unavail_reason
        unavailable_reasons["pnl"] = valuation_unavail_reason

    facts_initial = finite_number(facts.get("initial_cash"))
    if initial_cash is None and facts_initial is not None and facts_initial > 0:
        initial_cash = facts_initial
    if (
        initial_cash is None
        and not valuation_fill_count_reason
        and not valuation_funding_reason
        and not rejected_valuation_reason
        and not raw_pnl_after_cutoff
    ):
        raw_initial = finite_number(raw.get("initial_cash"))
        if raw_initial is not None and raw_initial > 0:
            initial_cash = raw_initial

    facts_cash = finite_number(facts.get("cash"))
    if facts_cash is not None:
        cash: Optional[float] = facts_cash
        cash_reason: Optional[str] = None
    else:
        cash, cash_reason = _extract_ledger_cash(raw, valuation_obs, equity_num, initial_cash)
    if cash is None and cash_reason:
        unavailable_reasons["cash"] = cash_reason

    if equity_num is None:
        unavailable_reasons["equity"] = (
            valuation_fill_count_reason
            or valuation_funding_reason
            or rejected_valuation_reason
            or valuation_failure_code
            or "missing_portfolio_value"
        )

    fill_count = _non_negative_int(facts.get("fill_count"))

    is_available = valuation_unavail_reason is None
    return {
        "available": is_available,
        "account_facts_valid": True,
        "status": "available" if is_available else "unavailable",
        "valuation_status": "stale" if explicit_stale else ("available" if is_available else "unavailable"),
        "stale": explicit_stale,
        "reason": valuation_unavail_reason,
        "scope_mismatch": False,
        "ledger_book_refused": False,
        "ledger_book_after_cutoff": False,
        "positions_source": "ledger_book",
        "tenant_id": effective_tenant or None,
        "runtime_id": effective_runtime or None,
        "capital_pool_id": effective_pool or None,
        "persona_id": effective_persona or None,
        "binding_id": effective_bid or None,
        "ledger_revision": book_rev,
        "currency": currency,
        "currency_status": currency_status,
        "currency_reason": currency_reason,
        "realized_pnl": realized_pnl,
        "unrealized_pnl": unrealized_pnl,
        "pnl": valuation_pnl,
        "valuation_pnl": valuation_pnl,
        "cash": normalize_zero(round(cash, 6)) if cash is not None else None,
        "initial_cash": round(initial_cash, 6) if initial_cash is not None else None,
        "equity": normalize_zero(round(equity_num, 6)) if equity_num is not None else None,
        "fill_count": fill_count,
        "account_facts": dict(facts),
        "unavailable_reasons": unavailable_reasons,
        "snapshot_at": snapshot_at_norm,
        "_allowed_binding_ids": sorted(allowed_binding_ids),
        "_future_mark_reasons_by_key": dict(future_mark_reasons_by_key),
        "_future_mark_observed_reasons_by_key": dict(future_mark_observed_reasons_by_key),
        "_raw_pnl_after_cutoff": raw_pnl_after_cutoff,
        "_future_fill_currency_keys": sorted(future_fill_currency_keys),
        "_drop_all_fill_currencies": bool(effective_drop_all_fill_currencies),
    }


def resolve_ledger_position_pnl_detail(
    position: Mapping[str, Any],
    ledger_pnl: Mapping[str, Any],
) -> Tuple[Optional[float], Optional[float], Optional[str], Optional[str]]:
    """Resolve per-position net realized/unrealized PnL and explicit unavailable reasons."""
    if not isinstance(position, Mapping) or not isinstance(ledger_pnl, Mapping):
        return None, None, "ledger_book_unavailable", "ledger_book_unavailable"
    raw_valid = ledger_pnl.get("account_facts_valid")
    account_facts_valid = bool(ledger_pnl.get("available")) if raw_valid is None else bool(raw_valid)
    if not account_facts_valid:
        reason = _clean_ledger_id(ledger_pnl.get("reason")) or "ledger_book_unavailable"
        return None, None, reason, reason

    af = ledger_pnl.get("account_facts")
    af_positions = af.get("positions") if isinstance(af, Mapping) else None
    if not isinstance(af_positions, list):
        return None, None, "paper_ledger_positions_unavailable", "paper_ledger_positions_unavailable"

    for pos_keys, ledger_key, mismatch_reason in (
        (("tenant_id",), "tenant_id", "account_tenant_mismatch"),
        (("runtime_id",), "runtime_id", "account_runtime_mismatch"),
        (("capital_pool_id", "pool_id"), "capital_pool_id", "account_pool_mismatch"),
        (("persona_id", "servant_persona_id"), "persona_id", "account_persona_mismatch"),
        (("runtime_binding_id", "binding_id"), "binding_id", "binding_mismatch"),
    ):
        expected_val = _clean_ledger_id(ledger_pnl.get(ledger_key))
        pos_vals = {
            _clean_ledger_id(position.get(k))
            for k in pos_keys
            if _clean_ledger_id(position.get(k))
        }
        if expected_val:
            pos_vals.add(expected_val)
        if len(pos_vals) > 1:
            return None, None, mismatch_reason, mismatch_reason

    mark_cutoff_reason = resolve_position_mark_cutoff_reason(position, ledger_pnl)
    ignore_pos_currency = (
        mark_cutoff_reason is not None
        or _position_currency_is_fill_tainted(position, ledger_pnl)
    )
    ledger_currency = normalize_iso_currency(ledger_pnl.get("currency"))
    pos_nested = _pm12_management_nested_dict(dict(position), "instrument", "asset", "contract")
    pos_currency_candidates: Tuple[Any, ...] = (
        (
            position.get("ledger_currency"),
            pos_nested.get("currency"),
            pos_nested.get("quote_currency"),
            pos_nested.get("pnl_currency"),
        )
        if ignore_pos_currency
        else (
            position.get("currency"),
            position.get("pnl_currency"),
            position.get("quote_currency"),
            position.get("ledger_currency"),
            pos_nested.get("currency"),
            pos_nested.get("quote_currency"),
            pos_nested.get("pnl_currency"),
        )
    )
    pos_currency_set = {
        norm
        for val in pos_currency_candidates
        for norm in [normalize_iso_currency(val)]
        if norm
    }
    if ledger_currency:
        pos_currency_set.add(ledger_currency)
    if (
        (not ignore_pos_currency and _clean_ledger_id(position.get("pnl_currency_status")).lower() == "mixed")
        or len(pos_currency_set) > 1
    ):
        return None, None, "mixed_currency_without_fx", "mixed_currency_without_fx"

    pos_inst = _clean_ledger_id(position.get("instrument_id"))
    pos_sym = _clean_ledger_id(position.get("symbol") or position.get("instrument") or position.get("ticker"))
    pos_kind = _clean_ledger_id(position.get("kind") or position.get("instrument_kind")).lower()

    matched: Optional[Mapping[str, Any]] = None
    if pos_inst:
        for row in af_positions:
            if not isinstance(row, Mapping):
                continue
            if _clean_ledger_id(row.get("instrument_id")) == pos_inst:
                matched = row
                break
    if matched is None and pos_sym and pos_kind != "stock_future":
        for row in af_positions:
            if not isinstance(row, Mapping):
                continue
            row_inst = _clean_ledger_id(row.get("instrument_id"))
            row_sym = _clean_ledger_id(row.get("symbol"))
            row_kind = _clean_ledger_id(row.get("kind") or row.get("instrument_kind")).lower()
            if (
                row_sym == pos_sym
                and row_kind != "stock_future"
                and (not pos_inst or not row_inst)
            ):
                matched = row
                break
    if matched is None:
        return None, None, "ledger_position_not_found", "ledger_position_not_found"

    matched_currency_set = {
        norm
        for val in (
            matched.get("currency"),
            matched.get("pnl_currency"),
            matched.get("quote_currency"),
            matched.get("ledger_currency"),
        )
        for norm in [normalize_iso_currency(val)]
        if norm
    }
    if ledger_currency:
        matched_currency_set.add(ledger_currency)
    if (
        _clean_ledger_id(matched.get("pnl_currency_status")).lower() == "mixed"
        or len(matched_currency_set) > 1
    ):
        return None, None, "mixed_currency_without_fx", "mixed_currency_without_fx"

    gross = finite_number(matched.get("realized_pnl"))
    costs = finite_number(matched.get("costs"))
    if gross is not None and costs is not None:
        pos_realized: Optional[float] = normalize_zero(round(gross - costs, 6))
        pos_realized_reason: Optional[str] = None
    else:
        pos_realized = None
        pos_realized_reason = "ledger_position_realized_pnl_unavailable"

    pos_unrealized: Optional[float] = None
    mark_unavail = _clean_ledger_id(position.get("mark_unavailable_reason"))
    raw_mark_obj = position.get("mark") if isinstance(position.get("mark"), Mapping) else {}
    pos_mark_price = finite_number(
        position.get("mark_price")
        if position.get("mark_price") is not None
        else (
            position.get("market_price")
            if position.get("market_price") is not None
            else (
                raw_mark_obj.get("price")
                if raw_mark_obj.get("price") is not None
                else raw_mark_obj.get("mark_price")
            )
        )
    )
    ledger_reasons = (
        ledger_pnl.get("unavailable_reasons")
        if isinstance(ledger_pnl.get("unavailable_reasons"), Mapping)
        else {}
    )
    if mark_cutoff_reason is not None:
        pos_unrealized_reason: Optional[str] = mark_cutoff_reason
    elif mark_unavail:
        pos_unrealized_reason = mark_unavail
    elif position.get("mark_stale") is True:
        pos_unrealized_reason = "mark_stale"
    elif pos_mark_price is None or pos_mark_price <= 0:
        pos_unrealized_reason = (
            _clean_ledger_id(ledger_reasons.get("unrealized_pnl"))
            or "mark_price_unavailable"
        )
    else:
        raw_unrealized = finite_number(position.get("unrealized_pnl"))
        if raw_unrealized is not None:
            pos_unrealized = normalize_zero(round(raw_unrealized, 6))
            pos_unrealized_reason = None
        else:
            pos_unrealized_reason = (
                _clean_ledger_id(ledger_reasons.get("unrealized_pnl"))
                or "mark_price_unavailable"
            )

    return pos_realized, pos_unrealized, pos_realized_reason, pos_unrealized_reason


def resolve_ledger_position_pnl(
    position: Mapping[str, Any],
    ledger_pnl: Mapping[str, Any],
) -> Tuple[Optional[float], Optional[float]]:
    """Resolve per-position net realized and mark-backed unrealized PnL from ledger facts."""
    pos_realized, pos_unrealized, _r_reason, _u_reason = resolve_ledger_position_pnl_detail(
        position, ledger_pnl
    )
    return pos_realized, pos_unrealized


def _pm12_select_pnl_rows(
    facts: Sequence[Mapping[str, Any]],
    *,
    position_level: bool = False,
) -> List[Mapping[str, Any]]:
    if position_level:
        return list(facts)
    grouped: Dict[str, List[Mapping[str, Any]]] = {}
    order: List[Tuple[str, Any]] = []
    for fact in facts:
        snapshot = fact.get("_account_ledger") if isinstance(fact.get("_account_ledger"), Mapping) else None
        account_key = _clean_ledger_id(snapshot.get("account_key")) if snapshot is not None else ""
        if not account_key:
            order.append(("fact", fact))
            continue
        if account_key not in grouped:
            grouped[account_key] = []
            order.append(("account", account_key))
        grouped[account_key].append(fact)

    selected: List[Mapping[str, Any]] = []
    for kind, item in order:
        if kind == "fact":
            selected.append(item)
            continue
        group = grouped[item]
        snapshot = group[0]["_account_ledger"]
        expected_count = snapshot.get("position_count")
        if isinstance(expected_count, int) and len(group) == expected_count:
            selected.append(snapshot)
        else:
            selected.extend(group)
    return selected


def _pm12_resolve_group_currency(
    rows: Sequence[Mapping[str, Any]],
) -> Tuple[Optional[str], str, Optional[str]]:
    if not rows:
        return None, "unknown", "no_facts"
    currencies: set[str] = set()
    has_mixed = False
    has_mismatch = False
    has_missing = False
    missing_reason: Optional[str] = None
    for row in rows:
        status = _clean_ledger_id(row.get("currency_status")).lower()
        if status == "mixed":
            has_mixed = True
        elif status == "mismatch":
            has_mismatch = True
        curr = normalize_iso_currency(row.get("currency"))
        if curr:
            currencies.add(curr)
        else:
            has_missing = True
            if missing_reason is None:
                row_reasons = row.get("unavailable_reasons") if isinstance(row.get("unavailable_reasons"), Mapping) else {}
                missing_reason = (
                    _clean_ledger_id(row.get("currency_reason"))
                    or _clean_ledger_id(row_reasons.get("currency"))
                    or _clean_ledger_id(row.get("ledger_pnl_unavailable_reason"))
                    or "missing_currency"
                )
    if has_mixed or len(currencies) > 1:
        return None, "mixed", "mixed_currency_without_fx"
    if has_mismatch:
        return None, "mismatch", "currency_mismatch"
    if has_missing or not currencies:
        return None, "unknown", missing_reason or "missing_currency"
    return next(iter(currencies)), "single_currency", None


def _pm12_ledger_metric_sum(
    rows: Sequence[Mapping[str, Any]],
    field: str,
) -> Tuple[Optional[float], Optional[str]]:
    if not rows:
        return None, "no_facts"
    for row in rows:
        if row.get("scope_mismatch") or row.get("ledger_book_refused"):
            reasons = row.get("unavailable_reasons") if isinstance(row.get("unavailable_reasons"), Mapping) else {}
            reason = (
                _clean_ledger_id(row.get("ledger_pnl_unavailable_reason"))
                or _clean_ledger_id(reasons.get(field))
                or ("ledger_book_refused" if row.get("ledger_book_refused") else "scope_mismatch")
            )
            return None, reason

    currency, currency_status, currency_reason = _pm12_resolve_group_currency(rows)
    if currency_status in ("mixed", "mismatch"):
        return None, currency_reason

    has_any_currency = any(normalize_iso_currency(row.get("currency")) is not None for row in rows)
    has_any_ledger_contract = any(
        bool(row.get("has_ledger_contract")) or row.get("ledger_revision") is not None
        for row in rows
    )
    values: List[float] = []
    for row in rows:
        val = finite_number(row.get(field))
        if val is None:
            reasons = row.get("unavailable_reasons") if isinstance(row.get("unavailable_reasons"), Mapping) else {}
            reason = (
                _clean_ledger_id(reasons.get(field))
                or (_clean_ledger_id(reasons.get("pnl")) if field == "total_pnl" else "")
                or _clean_ledger_id(row.get("ledger_pnl_unavailable_reason"))
                or f"missing_{field}"
            )
            return None, reason
        values.append(val)

    if currency is None:
        if (
            field == "total_pnl"
            and not has_any_currency
            and not has_any_ledger_contract
            and currency_reason not in (
                "ambiguous_position_currency",
                "mixed_currency_without_fx",
                "currency_mismatch",
            )
        ):
            return normalize_zero(round(sum(values), 6)), None
        return None, currency_reason or "missing_currency"

    return normalize_zero(round(sum(values), 6)), None


def pm12_metric_or_split(
    value: Any,
    fallback: Optional[float] = None,
    split_count: int = 1,
) -> Optional[float]:
    metric = _pm12_management_as_float(value)
    if metric is not None:
        return metric
    if fallback is None:
        return None
    return round(fallback / max(split_count, 1), 6)


def pm12_dimension_key(value: Any) -> str:
    key = str(value or "").strip()
    return key if key else "unassigned"


def pm12_attribution_dimension_label(
    dimension: str,
    key: str,
    *,
    personas_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
    strategies_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
    pools_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
) -> str:
    personas_map = personas_by_id or {}
    strategies_map = strategies_by_id or {}
    pools_map = pools_by_id or {}
    if key == "unassigned":
        return "Unassigned"
    if dimension == "persona":
        persona = personas_map.get(key, {})
        return str(persona.get("name") or persona.get("display_name") or key)
    if dimension == "strategy":
        strategy = strategies_map.get(key, {})
        return str(strategy.get("title") or strategy.get("name") or key)
    if dimension == "pool":
        pool = pools_map.get(key, {})
        return str(pool.get("name") or key)
    return key


def pm12_performance_attribution_sources(
    tenant_id: Optional[str] = None,
    *,
    read_store: Optional[Any] = None,
    list_persona_records: Optional[Callable[[Optional[str]], List[Dict[str, Any]]]] = None,
    list_strategy_summaries: Optional[Callable[[], List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    resolved_read_store = read_store

    if resolved_read_store is not None and hasattr(resolved_read_store, "list_runtime_bindings"):
        runtime_bindings = resolved_read_store.list_runtime_bindings(include_market_persona_defaults=True) or []
    else:
        runtime_bindings = []

    if resolved_read_store is not None and hasattr(resolved_read_store, "list_deployment_plans"):
        deployment_plans = resolved_read_store.list_deployment_plans() or []
    else:
        deployment_plans = []

    if resolved_read_store is not None and hasattr(resolved_read_store, "list_bindings"):
        bindings = resolved_read_store.list_bindings(include_market_persona_defaults=True) or []
    else:
        bindings = []

    if resolved_read_store is not None and hasattr(resolved_read_store, "list_capital_pools"):
        capital_pools = resolved_read_store.list_capital_pools(include_market_persona_defaults=True) or []
    else:
        capital_pools = []

    clean_tenant = str(tenant_id or "").strip()
    if list_persona_records is not None:
        personas = list_persona_records(clean_tenant or None)
    elif resolved_read_store is not None and hasattr(resolved_read_store, "list_personas"):
        from services.control_plane.bff.personas.service import _list_persona_records as personas_list_records
        personas = personas_list_records(clean_tenant or None, read_store=resolved_read_store)
    else:
        personas = []

    # Strategy rows are labelled lazily after paging (see
    # ``pm12_attribution_strategy_labels``); the full strategy registry list is
    # never read here.
    strategies: List[Dict[str, Any]] = []
    strategy_label_loader: Optional[Callable[[], Dict[str, Any]]] = None
    if list_strategy_summaries is not None:
        strategy_label_loader = None
        strategies = list(list_strategy_summaries() or [])
    elif resolved_read_store is not None and hasattr(resolved_read_store, "get_strategy_labels"):
        strategy_label_loader = resolved_read_store.get_strategy_labels

    plans_by_id = {
        _pm12_management_record_id(plan, "plan_id", "id"): plan
        for plan in deployment_plans
        if _pm12_management_record_id(plan, "plan_id", "id")
    }
    bindings_by_id = {
        _pm12_management_record_id(binding, "binding_id", "id", "persona_capital_binding_id"): binding
        for binding in bindings
        if _pm12_management_record_id(binding, "binding_id", "id", "persona_capital_binding_id")
    }
    pools_by_id = {
        _pm12_management_record_id(pool, "pool_id", "id"): pool
        for pool in capital_pools
        if _pm12_management_record_id(pool, "pool_id", "id")
    }
    personas_by_id = {
        _pm12_management_record_id(persona, "persona_id", "id"): persona
        for persona in personas
        if _pm12_management_record_id(persona, "persona_id", "id")
    }
    strategies_by_id = {
        _pm12_management_record_id(strategy, "strategy_id", "id"): strategy
        for strategy in strategies
        if _pm12_management_record_id(strategy, "strategy_id", "id")
    }

    telemetry_by_runtime_id: Dict[str, Dict[str, Any]] = {}
    telemetry_summaries: List[Any] = []
    if resolved_read_store is not None and hasattr(resolved_read_store, "list_telemetry_summaries"):
        try:
            telemetry_summaries = list(resolved_read_store.list_telemetry_summaries() or [])
        except Exception:
            telemetry_summaries = []
    has_bulk_telemetry_projection = bool(telemetry_summaries)
    for telemetry in telemetry_summaries:
        if not isinstance(telemetry, dict):
            continue
        runtime_id = _pm12_management_record_id(
            telemetry,
            "runtime_id",
            "runtimeId",
            "execution_runtime_id",
            "id",
        )
        if runtime_id:
            telemetry_by_runtime_id[runtime_id] = telemetry

    for runtime in runtime_bindings:
        runtime_id = _pm12_management_record_id(runtime, "runtime_id", "id", "binding_id")
        if not runtime_id:
            continue
        telemetry = telemetry_by_runtime_id.get(runtime_id)
        if telemetry is None and not has_bulk_telemetry_projection and resolved_read_store is not None and hasattr(resolved_read_store, "get_telemetry_summary"):
            telemetry = resolved_read_store.get_telemetry_summary(runtime_id)
        if telemetry is not None:
            telemetry_by_runtime_id[runtime_id] = telemetry

    return {
        "tenant_id": clean_tenant or None,
        "runtime_bindings": runtime_bindings,
        "deployment_plans": deployment_plans,
        "bindings": bindings,
        "capital_pools": capital_pools,
        "personas": personas,
        "strategies": strategies,
        "plans_by_id": plans_by_id,
        "bindings_by_id": bindings_by_id,
        "pools_by_id": pools_by_id,
        "personas_by_id": personas_by_id,
        "strategies_by_id": strategies_by_id,
        "strategy_label_loader": strategy_label_loader,
        "strategy_label_status": {},
        "telemetry_by_runtime_id": telemetry_by_runtime_id,
    }


def pm12_performance_attribution_facts(
    sources: Dict[str, Any],
    *,
    snapshot_at: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Build attribution facts from the latest runtime telemetry snapshots.

    Facts are not windowed; each one is stamped with the applied period
    (``latest``), never with a caller-requested window.
    """
    facts: List[Dict[str, Any]] = []
    plans_by_id = sources["plans_by_id"]
    bindings_by_id = sources["bindings_by_id"]
    pools_by_id = sources["pools_by_id"]
    telemetry_by_runtime_id = sources["telemetry_by_runtime_id"]
    scoped_tenant = str(sources.get("tenant_id") or "").strip()
    personas_by_id = sources["personas_by_id"]
    effective_snapshot_at = (
        str(snapshot_at or "").strip()
        or str(sources.get("snapshot_at") or "").strip()
        or None
    )

    for runtime_index, runtime in enumerate(sources["runtime_bindings"]):
        runtime_id = _pm12_management_record_id(runtime, "runtime_id", "id", "binding_id")
        runtime_binding_id = binding_id_of(runtime) if isinstance(runtime, Mapping) else ""
        runtime_binding_ids = explicit_binding_ids_of(runtime)
        plan_id = _pm12_management_record_id(runtime, "plan_id", "deployment_plan_id")
        plan = plans_by_id.get(plan_id, {})
        plan_binding_ids = [
            str(value).strip()
            for value in (plan.get("binding_ids") or [])
            if str(value).strip()
        ]
        persona_binding_id = (
            _pm12_management_record_id(runtime, "persona_capital_binding_id")
            or (plan_binding_ids[0] if plan_binding_ids else "")
        )
        persona_binding = bindings_by_id.get(persona_binding_id, {})
        runtime_capital_pool_id = str(
            _pm12_management_first_non_empty(
                _pm12_management_dict_value(runtime, "capital_pool_id", "pool_id"),
                _pm12_management_dict_value(plan, "capital_pool_id", "target_pool_id", "pool_id"),
                _pm12_management_dict_value(persona_binding, "capital_pool_id", "pool_id"),
            )
            or ""
        )
        canonical_runtime_persona_id = str(persona_binding.get("persona_id") or "").strip()
        runtime_persona_id = canonical_runtime_persona_id or str(runtime.get("persona_id") or "").strip()
        runtime_pool = pools_by_id.get(runtime_capital_pool_id, {})
        runtime_persona = personas_by_id.get(runtime_persona_id, {})
        runtime_persona_meta = (
            runtime_persona.get("metadata")
            if isinstance(runtime_persona, Mapping) and isinstance(runtime_persona.get("metadata"), Mapping)
            else None
        )
        expected_currencies = collect_expected_account_currencies(
            runtime if isinstance(runtime, Mapping) else None,
            runtime.get("metadata") if isinstance(runtime, Mapping) and isinstance(runtime.get("metadata"), Mapping) else None,
            plan if isinstance(plan, Mapping) else None,
            plan.get("metadata") if isinstance(plan, Mapping) and isinstance(plan.get("metadata"), Mapping) else None,
            persona_binding if isinstance(persona_binding, Mapping) else None,
            persona_binding.get("metadata") if isinstance(persona_binding, Mapping) and isinstance(persona_binding.get("metadata"), Mapping) else None,
            runtime_pool if isinstance(runtime_pool, Mapping) else None,
            runtime_pool.get("metadata") if isinstance(runtime_pool, Mapping) and isinstance(runtime_pool.get("metadata"), Mapping) else None,
            runtime_persona.get("starting_capital") if isinstance(runtime_persona, Mapping) and isinstance(runtime_persona.get("starting_capital"), Mapping) else None,
            runtime_persona_meta.get("starting_capital") if runtime_persona_meta and isinstance(runtime_persona_meta.get("starting_capital"), Mapping) else None,
        )
        telemetry = telemetry_by_runtime_id.get(runtime_id, {})
        summary = telemetry.get("summary") if isinstance(telemetry.get("summary"), dict) else {}

        runtime_meta = (
            runtime.get("metadata")
            if isinstance(runtime, Mapping) and isinstance(runtime.get("metadata"), Mapping)
            else {}
        )
        runtime_tenant_ids = {
            val
            for val in (
                scoped_tenant,
                _clean_ledger_id(runtime.get("tenant_id")),
                _clean_ledger_id(runtime_meta.get("tenant_id")),
            )
            if val
        }
        runtime_pool_ids = {
            val
            for val in (
                runtime_capital_pool_id,
                _clean_ledger_id(runtime.get("capital_pool_id")),
                _clean_ledger_id(runtime.get("pool_id")),
                _clean_ledger_id(runtime_meta.get("capital_pool_id")),
                _clean_ledger_id(runtime_meta.get("pool_id")),
            )
            if val
        }
        runtime_runtime_ids = {
            val
            for val in (
                runtime_id,
                _clean_ledger_id(runtime.get("runtime_id")),
                _clean_ledger_id(runtime_meta.get("runtime_id")),
            )
            if val
        }
        runtime_persona_ids = {
            val
            for val in (
                runtime_persona_id,
                canonical_runtime_persona_id,
                _clean_ledger_id(runtime.get("persona_id")),
                _clean_ledger_id(runtime.get("servant_persona_id")),
                _clean_ledger_id(runtime_meta.get("persona_id")),
                _clean_ledger_id(runtime_meta.get("servant_persona_id")),
            )
            if val
        }
        ledger_pnl = read_agora_ledger_pnl_facts(
            telemetry,
            expected_tenant_id=scoped_tenant or None,
            expected_tenant_ids=runtime_tenant_ids or None,
            expected_runtime_id=runtime_id or None,
            expected_runtime_ids=runtime_runtime_ids or None,
            expected_binding_id=runtime_binding_id or None,
            expected_binding_ids=runtime_binding_ids or None,
            expected_capital_pool_id=runtime_capital_pool_id or None,
            expected_capital_pool_ids=runtime_pool_ids or None,
            expected_persona_id=runtime_persona_id or None,
            expected_persona_ids=runtime_persona_ids or None,
            expected_currencies=expected_currencies or None,
            snapshot_at=effective_snapshot_at,
        )
        positions_unavailable = (
            ledger_pnl["scope_mismatch"]
            or ledger_pnl["ledger_book_refused"]
            or bool(ledger_pnl.get("ledger_book_after_cutoff"))
            or telemetry.get("positions_source") == "ledger_book_unavailable"
        )
        raw_positions = [] if positions_unavailable else _pm12_management_position_records(telemetry)
        has_real_positions = bool(raw_positions)
        positions = raw_positions if has_real_positions else [{}]
        split_count = len(positions)

        has_ledger_contract = (
            isinstance(telemetry.get("ledger_book"), Mapping)
            or telemetry.get("positions_source") is not None
            or telemetry.get("quarter_equity_observations") is not None
            or ledger_pnl["scope_mismatch"]
            or ledger_pnl["ledger_book_refused"]
            or bool(ledger_pnl.get("ledger_book_after_cutoff"))
            or ledger_pnl["currency_status"] in ("mixed", "mismatch")
        )
        if has_ledger_contract:
            runtime_pnl: Optional[float] = ledger_pnl["pnl"] if ledger_pnl["available"] else None
        else:
            runtime_pnl = _pm12_management_as_float(
                _pm12_management_first_non_empty(telemetry.get("pnl"), summary.get("total_pnl"))
            )
        runtime_unrealized_pnl = ledger_pnl["unrealized_pnl"]
        runtime_realized_pnl = ledger_pnl["realized_pnl"]
        resolved_trades_count = resolve_cutoff_total_trades(telemetry, ledger_pnl, summary=summary)
        runtime_trades: Optional[float] = (
            float(resolved_trades_count) if resolved_trades_count is not None else None
        )
        account_unavail_reasons = dict(ledger_pnl["unavailable_reasons"])
        if runtime_trades is None and (
            has_ledger_contract
            or ledger_pnl["scope_mismatch"]
            or ledger_pnl["ledger_book_refused"]
            or bool(ledger_pnl.get("ledger_book_after_cutoff"))
        ):
            account_unavail_reasons["total_trades"] = (
                ledger_pnl["reason"]
                or ("ledger_book_refused" if ledger_pnl["ledger_book_refused"] else None)
                or ("scope_mismatch" if ledger_pnl["scope_mismatch"] else None)
                or "total_trades_unavailable"
            )
        if runtime_pnl is None and "total_pnl" not in account_unavail_reasons:
            account_unavail_reasons["total_pnl"] = (
                ledger_pnl["reason"]
                or account_unavail_reasons.get("pnl")
                or "missing_pnl"
            )
        account_ledger_snapshot = {
            "account_key": f"{runtime_index}:{runtime_id or runtime_binding_id}",
            "position_count": split_count,
            "has_ledger_contract": has_ledger_contract,
            "realized_pnl": runtime_realized_pnl,
            "unrealized_pnl": runtime_unrealized_pnl,
            "total_pnl": runtime_pnl,
            "currency": ledger_pnl["currency"],
            "currency_status": ledger_pnl["currency_status"],
            "currency_reason": ledger_pnl["currency_reason"],
            "ledger_revision": ledger_pnl["ledger_revision"],
            "ledger_pnl_status": ledger_pnl["status"],
            "ledger_pnl_unavailable_reason": ledger_pnl["reason"],
            "ledger_book_refused": ledger_pnl["ledger_book_refused"],
            "scope_mismatch": ledger_pnl["scope_mismatch"],
            "unavailable_reasons": account_unavail_reasons,
        }

        for index, position in enumerate(positions):
            instrument = _pm12_management_nested_dict(position, "instrument", "asset", "contract")
            mark = _pm12_management_nested_dict(position, "mark", "mark_price", "market_price")
            capital_pool_id = str(
                runtime_capital_pool_id
                or _pm12_management_dict_value(position, "capital_pool_id", "pool_id")
                or ""
            )
            capital_pool = pools_by_id.get(capital_pool_id, {})
            canonical_persona_id = str(persona_binding.get("persona_id") or "").strip()
            if canonical_persona_id:
                persona_id = canonical_persona_id
            else:
                persona_id = str(runtime.get("persona_id") or "").strip()
            if scoped_tenant and persona_id and persona_id not in personas_by_id:
                continue
            strategy_id = str(
                _pm12_management_first_non_empty(
                    _pm12_management_dict_value(position, "strategy_id", "strategy_ref"),
                    _pm12_management_dict_value(runtime, "strategy_id", "strategy_ref"),
                    _pm12_management_dict_value(plan, "strategy_id", "strategy_ref"),
                    _pm12_management_dict_value(persona_binding, "strategy_id"),
                )
                or ""
            )
            symbol = str(
                _pm12_management_first_non_empty(
                    _pm12_management_dict_value(position, "symbol", "instrument_id", "asset_id", "contract_id"),
                    _pm12_management_dict_value(instrument, "symbol", "instrument_id", "asset_id", "contract_id"),
                    _pm12_management_dict_value(telemetry, "symbol", "instrument_id", "asset_id", "contract_id"),
                )
                or ""
            )
            instrument_id = str(
                _pm12_management_first_non_empty(
                    _pm12_management_dict_value(position, "instrument_id"),
                    _pm12_management_dict_value(instrument, "instrument_id"),
                )
                or ""
            )
            instrument_kind = str(
                _pm12_management_first_non_empty(
                    _pm12_management_dict_value(position, "kind", "instrument_kind"),
                    _pm12_management_dict_value(instrument, "kind", "instrument_kind"),
                )
                or ""
            )
            contract_month = str(
                _pm12_management_first_non_empty(
                    _pm12_management_dict_value(position, "contract_month"),
                    _pm12_management_dict_value(instrument, "contract_month"),
                )
                or ""
            )
            raw_multiplier = _pm12_management_as_float(
                _pm12_management_first_non_empty(
                    _pm12_management_dict_value(position, "multiplier"),
                    _pm12_management_dict_value(instrument, "multiplier"),
                )
            )
            # A cash share, or a row that never reported one, is valued one for one.
            multiplier = raw_multiplier if raw_multiplier is not None and raw_multiplier > 0 else 1.0
            margin_reserved = _pm12_management_as_float(
                _pm12_management_dict_value(position, "margin_reserved", "initial_margin_reserved")
            )
            broker_id = str(
                _pm12_management_first_non_empty(
                    _pm12_management_dict_value(position, "broker_id", "broker", "broker_ref"),
                    _pm12_management_dict_value(telemetry, "broker_id", "broker", "broker_ref"),
                    _pm12_management_dict_value(runtime, "broker_id", "broker", "broker_ref"),
                    _pm12_management_dict_value(plan, "broker_id", "broker", "broker_ref"),
                )
                or ""
            )
            regime = str(
                _pm12_management_first_non_empty(
                    _pm12_management_dict_value(position, "regime", "market_regime", "risk_regime"),
                    _pm12_management_dict_value(telemetry, "regime", "market_regime", "risk_regime"),
                    _pm12_management_dict_value(runtime, "regime", "market_regime", "risk_regime"),
                    _pm12_management_dict_value(plan, "regime", "market_regime", "risk_regime"),
                )
                or ""
            )
            quantity = _pm12_management_as_float(
                _pm12_management_first_non_empty(
                    _pm12_management_dict_value(position, "quantity", "qty", "net_quantity", "position_quantity"),
                    _pm12_management_dict_value(telemetry, "quantity", "position_quantity"),
                    _pm12_management_dict_value(summary, "quantity", "position_quantity"),
                )
            )
            pos_mark_cutoff_reason = (
                resolve_position_mark_cutoff_reason(position, ledger_pnl)
                if has_real_positions
                else None
            )
            if pos_mark_cutoff_reason is not None:
                mark_price = None
                market_value = None
                notional = None
                exposure = None
            else:
                mark_price = _pm12_management_as_float(
                    _pm12_management_first_non_empty(
                        _pm12_management_dict_value(position, "mark_price", "market_price", "last_price"),
                        _pm12_management_dict_value(mark, "price", "mark_price", "market_price", "last_price"),
                        _pm12_management_dict_value(telemetry, "mark_price", "market_price", "last_price"),
                        _pm12_management_dict_value(summary, "mark_price", "market_price", "last_price"),
                    )
                )
                market_value = _pm12_management_as_float(
                    _pm12_management_first_non_empty(
                        _pm12_management_dict_value(position, "market_value", "value"),
                        _pm12_management_dict_value(telemetry, "market_value"),
                        _pm12_management_dict_value(summary, "market_value"),
                    )
                )
                if market_value is None and quantity is not None and mark_price is not None:
                    market_value = round(quantity * multiplier * mark_price, 6)
                notional = _pm12_management_as_float(
                    _pm12_management_first_non_empty(
                        _pm12_management_dict_value(position, "notional", "gross_notional"),
                        _pm12_management_dict_value(telemetry, "notional", "gross_notional"),
                        _pm12_management_dict_value(summary, "notional", "gross_notional"),
                        market_value,
                    )
                )
                if notional is not None:
                    notional = abs(notional)
                exposure = _pm12_management_as_float(
                    _pm12_management_first_non_empty(
                        _pm12_management_dict_value(position, "exposure", "gross_exposure"),
                        _pm12_management_dict_value(telemetry, "exposure", "gross_exposure"),
                        _pm12_management_dict_value(summary, "exposure", "gross_exposure"),
                        notional,
                    )
                )
            if has_real_positions:
                if ledger_pnl["account_facts_valid"]:
                    pos_realized, pos_unrealized, pos_realized_reason, pos_unrealized_reason = (
                        resolve_ledger_position_pnl_detail(position, ledger_pnl)
                    )
                    realized_pnl = pos_realized
                    unrealized_pnl = pos_unrealized
                    total_pnl = (
                        normalize_zero(round(pos_realized + pos_unrealized, 6))
                        if pos_realized is not None and pos_unrealized is not None
                        else None
                    )
                    fact_unavail_reasons = dict(ledger_pnl["unavailable_reasons"])
                    if pos_realized_reason:
                        fact_unavail_reasons["realized_pnl"] = pos_realized_reason
                    else:
                        fact_unavail_reasons.pop("realized_pnl", None)
                    if pos_unrealized_reason:
                        fact_unavail_reasons["unrealized_pnl"] = pos_unrealized_reason
                    else:
                        fact_unavail_reasons.pop("unrealized_pnl", None)
                    if total_pnl is None:
                        fact_unavail_reasons["total_pnl"] = (
                            pos_realized_reason or pos_unrealized_reason or "missing_pnl"
                        )
                    else:
                        fact_unavail_reasons.pop("total_pnl", None)
                    fact_ledger_reason = pos_realized_reason or pos_unrealized_reason
                    fact_ledger_status = "available" if fact_ledger_reason is None else "unavailable"
                else:
                    realized_pnl = None
                    unrealized_pnl = None
                    total_pnl = (
                        None
                        if has_ledger_contract
                        else pm12_metric_or_split(
                            _pm12_management_first_non_empty(
                                _pm12_management_dict_value(position, "total_pnl", "pnl"),
                                _pm12_management_dict_value(position, "realized_plus_unrealized_pnl"),
                            ),
                            runtime_pnl,
                            split_count,
                        )
                    )
                    fact_unavail_reasons = dict(account_unavail_reasons)
                    fact_ledger_reason = ledger_pnl["reason"] or "ledger_book_unavailable"
                    fact_ledger_status = "unavailable"
            else:
                realized_pnl = runtime_realized_pnl
                unrealized_pnl = runtime_unrealized_pnl
                total_pnl = runtime_pnl
                fact_unavail_reasons = dict(account_unavail_reasons)
                fact_ledger_reason = ledger_pnl["reason"]
                fact_ledger_status = ledger_pnl["status"]
            drawdown = _pm12_management_as_float(
                _pm12_management_first_non_empty(
                    _pm12_management_dict_value(position, "drawdown", "max_drawdown"),
                    _pm12_management_dict_value(telemetry, "drawdown"),
                    _pm12_management_dict_value(summary, "max_drawdown"),
                )
            )
            value_at_risk = _pm12_management_as_float(
                _pm12_management_first_non_empty(
                    _pm12_management_first_float(
                        position,
                        "value_at_risk",
                        "valueAtRisk",
                        "var",
                        "VaR",
                        "risk.value_at_risk",
                        "risk.valueAtRisk",
                        "risk.var",
                    ),
                    _pm12_management_first_float(
                        telemetry,
                        "value_at_risk",
                        "valueAtRisk",
                        "var",
                        "VaR",
                        "risk.value_at_risk",
                        "risk.valueAtRisk",
                        "risk.var",
                        "summary.value_at_risk",
                        "summary.valueAtRisk",
                        "summary.var",
                    ),
                )
            )
            fill_rate = _pm12_management_as_float(
                _pm12_management_first_non_empty(
                    _pm12_management_dict_value(position, "fill_rate"),
                    _pm12_management_dict_value(telemetry, "fill_rate"),
                    _pm12_management_dict_value(summary, "fill_rate"),
                )
            )
            avg_slippage_bps = _pm12_management_as_float(
                _pm12_management_first_non_empty(
                    _pm12_management_dict_value(position, "avg_slippage_bps", "slippage_bps"),
                    _pm12_management_dict_value(telemetry, "avg_slippage_bps", "slippage_bps"),
                    _pm12_management_dict_value(summary, "avg_slippage_bps", "slippage_bps"),
                )
            )
            pos_raw_trades = (
                None
                if (
                    ledger_pnl["scope_mismatch"]
                    or ledger_pnl["ledger_book_refused"]
                    or bool(ledger_pnl.get("ledger_book_after_cutoff"))
                )
                else _pm12_management_dict_value(position, "total_trades", "trade_count", "trades")
            )
            total_trades = pm12_metric_or_split(
                pos_raw_trades,
                runtime_trades,
                split_count,
            )
            collected_at = str(
                _pm12_management_first_non_empty(
                    _pm12_management_dict_value(
                        position,
                        *(("collected_at", "updated_at") if pos_mark_cutoff_reason is not None else ("collected_at", "marked_at", "updated_at")),
                    ),
                    _pm12_management_dict_value(telemetry, "collected_at", "updated_at"),
                    _pm12_management_dict_value(summary, "collected_at", "updated_at"),
                )
                or ""
            )

            ignore_pos_currency = (
                pos_mark_cutoff_reason is not None
                or _position_currency_is_fill_tainted(position, ledger_pnl)
            )
            pos_currency_values: Tuple[Any, ...] = (
                (
                    normalize_iso_currency(ledger_pnl["currency"]),
                    normalize_iso_currency(position.get("ledger_currency")),
                    normalize_iso_currency(instrument.get("currency")),
                    normalize_iso_currency(instrument.get("quote_currency")),
                )
                if ignore_pos_currency
                else (
                    normalize_iso_currency(ledger_pnl["currency"]),
                    normalize_iso_currency(position.get("currency")),
                    normalize_iso_currency(position.get("pnl_currency")),
                    normalize_iso_currency(position.get("quote_currency")),
                    normalize_iso_currency(instrument.get("currency")),
                    normalize_iso_currency(instrument.get("quote_currency")),
                )
            )
            pos_currencies = {c for c in pos_currency_values if c}
            if ledger_pnl["currency_status"] == "mixed" or len(pos_currencies) > 1:
                fact_currency: Optional[str] = None
                fact_currency_status = "mixed"
                fact_currency_reason: Optional[str] = "mixed_currency_without_fx"
            elif ledger_pnl["currency_status"] == "mismatch":
                fact_currency = None
                fact_currency_status = "mismatch"
                fact_currency_reason = ledger_pnl["currency_reason"] or "currency_mismatch"
            elif len(pos_currencies) == 1:
                fact_currency = next(iter(pos_currencies))
                fact_currency_status = "single_currency"
                fact_currency_reason = None
            else:
                fact_currency = ledger_pnl["currency"]
                fact_currency_status = ledger_pnl["currency_status"]
                fact_currency_reason = ledger_pnl["currency_reason"]

            facts.append({
                "id": f"{runtime_id or runtime_binding_id or 'runtime'}:{index}",
                "period": PM12_ATTRIBUTION_APPLIED_PERIOD,
                "runtime_id": runtime_id,
                "runtime_binding_id": runtime_binding_id,
                "deployment_plan_id": plan_id or _pm12_management_record_id(plan, "plan_id", "id"),
                "persona_capital_binding_id": persona_binding_id,
                "capital_pool_id": capital_pool_id,
                "capital_pool_name": capital_pool.get("name") or capital_pool_id,
                "persona_id": persona_id,
                "strategy_id": strategy_id,
                "symbol": symbol,
                "instrument_id": instrument_id or None,
                "instrument_kind": instrument_kind or None,
                "contract_month": contract_month or None,
                "multiplier": multiplier,
                "margin_reserved": margin_reserved,
                "broker_id": broker_id,
                "regime": regime,
                "deployment_stage": str(
                    runtime.get("deployment_stage") or runtime.get("deployment_mode") or plan.get("target_stage") or ""
                ),
                "status": str(_pm12_management_first_non_empty(position.get("status"), runtime.get("status"), "unknown")),
                "total_pnl": total_pnl,
                "unrealized_pnl": unrealized_pnl,
                "realized_pnl": realized_pnl,
                "currency": fact_currency,
                "currency_status": fact_currency_status,
                "currency_reason": fact_currency_reason,
                "has_ledger_contract": has_ledger_contract,
                "ledger_book_refused": ledger_pnl["ledger_book_refused"],
                "scope_mismatch": ledger_pnl["scope_mismatch"],
                "ledger_revision": ledger_pnl["ledger_revision"],
                "ledger_pnl_status": fact_ledger_status,
                "ledger_pnl_unavailable_reason": fact_ledger_reason,
                "unavailable_reasons": fact_unavail_reasons,
                "_account_ledger": account_ledger_snapshot,
                "notional": notional,
                "market_value": market_value,
                "exposure": exposure,
                "drawdown": drawdown,
                "value_at_risk": value_at_risk,
                "fill_rate": fill_rate,
                "avg_slippage_bps": avg_slippage_bps,
                "total_trades": total_trades,
                "collected_at": collected_at or None,
                "telemetry_available": runtime_id in telemetry_by_runtime_id if runtime_id else False,
                "dimensions": {
                    "persona": pm12_dimension_key(persona_id),
                    "strategy": pm12_dimension_key(strategy_id),
                    "pool": pm12_dimension_key(capital_pool_id),
                    "asset": pm12_dimension_key(symbol),
                    "broker": pm12_dimension_key(broker_id),
                    "runtime": pm12_dimension_key(runtime_id or runtime_binding_id),
                    "regime": pm12_dimension_key(regime),
                    # A cash share keeps its symbol; a derivative is its own
                    # instrument so it never merges into its underlying.
                    "instrument": pm12_dimension_key(instrument_id or symbol),
                },
            })

    return facts


def pm12_attribution_retired_runtime_ids_without_data(sources: Dict[str, Any]) -> set[str]:
    """Runtime ids whose owner lifecycle is terminal and that report no attribution data.

    The RuntimeBinding ``status`` written by the runtime owner (and required by
    the release coordinator's ``retire_case``) is the lifecycle authority; the
    terminal set is the one Portfolio Book already uses.  A terminal runtime
    still reporting pnl, trades or positions is real history and is kept.
    """
    from services.control_plane.bff.pm12.service import _management_runtime_is_terminal

    telemetry_by_runtime_id = sources["telemetry_by_runtime_id"]
    retired_ids: set[str] = set()
    for runtime in sources["runtime_bindings"]:
        if not _management_runtime_is_terminal(runtime):
            continue
        runtime_id = _pm12_management_record_id(runtime, "runtime_id", "id", "binding_id")
        if not runtime_id:
            continue
        telemetry = telemetry_by_runtime_id.get(runtime_id) or {}
        summary = telemetry.get("summary") if isinstance(telemetry.get("summary"), dict) else {}
        pnl = _pm12_management_as_float(
            _pm12_management_first_non_empty(telemetry.get("pnl"), summary.get("total_pnl"))
        )
        trades = _pm12_management_as_float(
            _pm12_management_first_non_empty(telemetry.get("total_trades"), summary.get("total_trades"))
        )
        if pnl is None and trades is None and not _pm12_management_position_records(telemetry):
            retired_ids.add(runtime_id)
    return retired_ids


def pm12_metric_sum(facts: List[Dict[str, Any]], field: str) -> Optional[float]:
    values = [
        value
        for value in (_pm12_management_as_float(fact.get(field)) for fact in facts)
        if value is not None
    ]
    return round(sum(values), 6) if values else None


def pm12_metric_avg(facts: List[Dict[str, Any]], field: str) -> Optional[float]:
    values = [
        value
        for value in (_pm12_management_as_float(fact.get(field)) for fact in facts)
        if value is not None
    ]
    return _pm12_management_avg(values)


def pm12_attribution_metrics(
    facts: List[Dict[str, Any]],
    *,
    position_level: bool = False,
) -> Dict[str, Any]:
    drawdown_values = [
        value
        for value in (_pm12_management_as_float(fact.get("drawdown")) for fact in facts)
        if value is not None
    ]
    trade_total = pm12_metric_sum(facts, "total_trades")
    missing_trades_fact = next(
        (
            fact
            for fact in facts
            if fact.get("total_trades") is None
            and (
                fact.get("has_ledger_contract")
                or fact.get("ledger_book_refused")
                or fact.get("scope_mismatch")
            )
        ),
        None,
    )
    runtime_ids = sorted({
        str(fact.get("runtime_id") or "")
        for fact in facts
        if str(fact.get("runtime_id") or "")
    })
    telemetry_runtime_ids = sorted({
        str(fact.get("runtime_id") or "")
        for fact in facts
        if str(fact.get("runtime_id") or "") and fact.get("telemetry_available")
    })
    pnl_rows = _pm12_select_pnl_rows(facts, position_level=position_level)
    realized_sum, realized_reason = _pm12_ledger_metric_sum(pnl_rows, "realized_pnl")
    unrealized_sum, unrealized_reason = _pm12_ledger_metric_sum(pnl_rows, "unrealized_pnl")
    total_pnl_sum, total_pnl_reason = _pm12_ledger_metric_sum(pnl_rows, "total_pnl")
    currency, currency_status, currency_reason = _pm12_resolve_group_currency(pnl_rows)
    ledger_pnl_reason = realized_reason or unrealized_reason or total_pnl_reason
    unavailable_reasons: Dict[str, str] = {}
    if realized_reason:
        unavailable_reasons["realized_pnl"] = realized_reason
    if unrealized_reason:
        unavailable_reasons["unrealized_pnl"] = unrealized_reason
    if total_pnl_reason:
        unavailable_reasons["total_pnl"] = total_pnl_reason
    if currency is None and currency_reason:
        unavailable_reasons["currency"] = currency_reason
    if missing_trades_fact is not None:
        resolved_total_trades: Optional[int] = None
        missing_unavail = (
            missing_trades_fact.get("unavailable_reasons")
            if isinstance(missing_trades_fact.get("unavailable_reasons"), Mapping)
            else {}
        )
        unavailable_reasons["total_trades"] = (
            missing_unavail.get("total_trades")
            or missing_trades_fact.get("ledger_pnl_unavailable_reason")
            or "total_trades_unavailable"
        )
    else:
        resolved_total_trades = int(trade_total) if trade_total is not None else 0
    return {
        "runtime_count": len(runtime_ids),
        "telemetry_runtime_count": len(telemetry_runtime_ids),
        "holding_count": len(facts),
        "total_pnl": total_pnl_sum,
        "unrealized_pnl": unrealized_sum,
        "realized_pnl": realized_sum,
        "currency": currency,
        "currency_status": currency_status,
        "currency_reason": currency_reason,
        "ledger_pnl_status": "available" if ledger_pnl_reason is None else "unavailable",
        "ledger_pnl_unavailable_reason": ledger_pnl_reason,
        "realized_pnl_unavailable_reason": realized_reason,
        "unrealized_pnl_unavailable_reason": unrealized_reason,
        "total_pnl_unavailable_reason": total_pnl_reason,
        "unavailable_reasons": unavailable_reasons,
        "total_notional": pm12_metric_sum(facts, "notional"),
        "total_market_value": pm12_metric_sum(facts, "market_value"),
        "total_exposure": pm12_metric_sum(facts, "exposure"),
        "worst_drawdown": max(drawdown_values) if drawdown_values else None,
        "average_fill_rate": pm12_metric_avg(facts, "fill_rate"),
        "average_slippage_bps": pm12_metric_avg(facts, "avg_slippage_bps"),
        "total_trades": resolved_total_trades,
        "latest_telemetry_at": _pm12_management_latest_timestamp(facts, "collected_at"),
    }


def pm12_attribution_instrument_learning(sources: Dict[str, Any]) -> Dict[str, Any]:
    """Direction-hit and instrument-regret grades from counterfactual rows.

    Rows are the ``instrument_counterfactuals`` the telemetry runtime summary
    folds from ``persona_instrument_counterfactual`` events. Read-only; when no
    runtime carries rows every rate is ``None`` rather than a fabricated zero.
    """
    rows: List[Dict[str, Any]] = []
    for runtime_id in sorted(sources.get("telemetry_by_runtime_id") or {}):
        telemetry = sources["telemetry_by_runtime_id"][runtime_id]
        if not isinstance(telemetry, dict):
            continue
        nested = telemetry.get("summary") if isinstance(telemetry.get("summary"), dict) else {}
        for row in telemetry.get("instrument_counterfactuals") or nested.get("instrument_counterfactuals") or []:
            if isinstance(row, dict):
                # Decision ids are only unique within a runtime.
                rows.append({**row, "decision_id": f"{runtime_id}:{row.get('decision_id')}"})
    return grade_instrument_decisions(rows)


def pm12_attribution_instrument_breakdown(facts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Group attribution facts by traded instrument.

    A cash share is grouped under its symbol; a derivative is its own group
    under its ``instrument_id`` so it never merges into its underlying. Values
    in each group already carry the contract multiplier.
    """
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for fact in facts:
        key = pm12_dimension_key(fact.get("instrument_id") or fact.get("symbol"))
        grouped.setdefault(key, []).append(fact)
    breakdown: List[Dict[str, Any]] = []
    for key in sorted(grouped):
        group = grouped[key]
        head = group[0]
        total_pnl_sum, total_pnl_reason = _pm12_ledger_metric_sum(group, "total_pnl")
        unrealized_sum, unrealized_reason = _pm12_ledger_metric_sum(group, "unrealized_pnl")
        realized_sum, realized_reason = _pm12_ledger_metric_sum(group, "realized_pnl")
        currency, currency_status, currency_reason = _pm12_resolve_group_currency(group)
        ledger_pnl_reason = realized_reason or unrealized_reason or total_pnl_reason
        unavailable_reasons: Dict[str, str] = {}
        if realized_reason:
            unavailable_reasons["realized_pnl"] = realized_reason
        if unrealized_reason:
            unavailable_reasons["unrealized_pnl"] = unrealized_reason
        if total_pnl_reason:
            unavailable_reasons["total_pnl"] = total_pnl_reason
        if currency is None and currency_reason:
            unavailable_reasons["currency"] = currency_reason
        breakdown.append({
            "instrument_key": key,
            "instrument_id": head.get("instrument_id"),
            "symbol": head.get("symbol"),
            "instrument_kind": head.get("instrument_kind"),
            "contract_month": head.get("contract_month"),
            "multiplier": head.get("multiplier") if head.get("multiplier") is not None else 1.0,
            "margin_reserved": pm12_metric_sum(group, "margin_reserved"),
            "holding_count": len(group),
            "market_value": pm12_metric_sum(group, "market_value"),
            "total_notional": pm12_metric_sum(group, "notional"),
            "total_pnl": total_pnl_sum,
            "unrealized_pnl": unrealized_sum,
            "realized_pnl": realized_sum,
            "currency": currency,
            "currency_status": currency_status,
            "currency_reason": currency_reason,
            "ledger_pnl_status": "available" if ledger_pnl_reason is None else "unavailable",
            "ledger_pnl_unavailable_reason": ledger_pnl_reason,
            "realized_pnl_unavailable_reason": realized_reason,
            "unrealized_pnl_unavailable_reason": unrealized_reason,
            "total_pnl_unavailable_reason": total_pnl_reason,
            "unavailable_reasons": unavailable_reasons,
        })
    return breakdown


def pm12_performance_attribution_group_entries(
    facts: List[Dict[str, Any]],
    *,
    dimensions: List[str],
) -> List[Dict[str, Any]]:
    total_metrics = pm12_attribution_metrics(facts)
    portfolio_pnl = _pm12_management_as_float(total_metrics.get("total_pnl"))
    portfolio_notional = _pm12_management_as_float(total_metrics.get("total_notional"))
    entries: List[Dict[str, Any]] = []

    for dimension in dimensions:
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for fact in facts:
            dims = fact.get("dimensions") if isinstance(fact.get("dimensions"), dict) else {}
            key = pm12_dimension_key(dims.get(dimension))
            grouped.setdefault(key, []).append(fact)

        ranked_groups: List[tuple[str, List[Dict[str, Any]], Dict[str, Any]]] = []
        is_position_dimension = dimension in {"asset", "instrument"}
        for key, group_facts in grouped.items():
            ranked_groups.append(
                (key, group_facts, pm12_attribution_metrics(group_facts, position_level=is_position_dimension))
            )
        ranked_groups.sort(
            key=lambda item: (
                _pm12_management_as_float(item[2].get("total_pnl")) is None,
                -(_pm12_management_as_float(item[2].get("total_pnl")) or 0.0),
                item[0],
            )
        )

        for rank, (key, group_facts, metrics) in enumerate(ranked_groups, start=1):
            pnl = _pm12_management_as_float(metrics.get("total_pnl"))
            notional = _pm12_management_as_float(metrics.get("total_notional"))
            pnl_contribution = None
            if pnl is not None and portfolio_pnl not in (None, 0):
                pnl_contribution = round(pnl / portfolio_pnl, 6)
            notional_weight = None
            if notional is not None and portfolio_notional not in (None, 0):
                notional_weight = round(notional / portfolio_notional, 6)
            entries.append({
                "dimension": dimension,
                "dimension_key": key,
                "group_facts": group_facts,
                "metrics": metrics,
                "notional_weight": notional_weight,
                "pnl_contribution_pct": pnl_contribution,
                "rank": rank,
            })

    return entries


def pm12_performance_attribution_page_entries(
    facts: List[Dict[str, Any]],
    *,
    dimensions: List[str],
    page_token: Optional[str],
    page_size: int,
) -> tuple[List[Dict[str, Any]], int, Optional[str], Dict[str, Any]]:
    entries = pm12_performance_attribution_group_entries(facts, dimensions=dimensions)
    page_entries, next_page_token = _pm12_page_slice(entries, page_token, page_size)
    return page_entries, len(entries), next_page_token, pm12_attribution_metrics(facts)


def pm12_attribution_data_confidence(metrics: Dict[str, Any]) -> str:
    holding_count = int(metrics.get("holding_count") or 0)
    runtime_count = int(metrics.get("runtime_count") or 0)
    telemetry_runtime_count = int(metrics.get("telemetry_runtime_count") or 0)
    if holding_count <= 0:
        return "unavailable"
    if telemetry_runtime_count <= 0:
        return "partial"
    if runtime_count and telemetry_runtime_count < runtime_count:
        return "degraded"
    if _pm12_management_as_float(metrics.get("total_pnl")) is None:
        return "partial"
    return "formal"


def pm12_attribution_strategy_labels(
    entries: List[Dict[str, Any]],
    sources: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    """Strategy labels for the returned page only.

    Zero registry reads when the page has no strategy row; otherwise exactly one
    bounded label read.  A failed read keeps the strategy id as the label and
    records ``strategy_label_status`` so the response reports a degraded label
    source instead of failing.
    """
    labels: Dict[str, Dict[str, Any]] = dict(sources.get("strategies_by_id") or {})
    loader = sources.get("strategy_label_loader")
    status = sources.get("strategy_label_status")
    needs_labels = any(
        str(entry.get("dimension") or "") == "strategy"
        and str(entry.get("dimension_key") or "") not in ("", "unassigned")
        for entry in entries
    )
    if not needs_labels or loader is None:
        return labels
    try:
        loaded = loader()
        if not isinstance(loaded, dict):
            raise TypeError("strategy label read must return a dict")
    except Exception as exc:
        if isinstance(status, dict):
            status.update({"state": "degraded", "reason": type(exc).__name__})
        return labels
    for sid, label in loaded.items():
        if isinstance(label, dict):
            labels.setdefault(str(sid), label)
    if isinstance(status, dict):
        status.update({"state": "ok"})
    return labels


def pm12_performance_attribution_rows(
    entries: List[Dict[str, Any]],
    *,
    period_key: str,
    sources: Dict[str, Any],
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    strategy_labels = pm12_attribution_strategy_labels(entries, sources)

    for entry in entries:
        dimension = str(entry.get("dimension") or "")
        key = str(entry.get("dimension_key") or "")
        group_facts = entry.get("group_facts") if isinstance(entry.get("group_facts"), list) else []
        metrics = entry.get("metrics") if isinstance(entry.get("metrics"), dict) else {}
        runtime_ids = sorted({
            str(fact.get("runtime_id") or "")
            for fact in group_facts
            if str(fact.get("runtime_id") or "")
        })
        pool_ids = sorted({
            str(fact.get("capital_pool_id") or "")
            for fact in group_facts
            if str(fact.get("capital_pool_id") or "")
        })
        persona_ids = sorted({
            str(fact.get("persona_id") or "")
            for fact in group_facts
            if str(fact.get("persona_id") or "")
        })
        strategy_ids = sorted({
            str(fact.get("strategy_id") or "")
            for fact in group_facts
            if str(fact.get("strategy_id") or "")
        })
        label = pm12_attribution_dimension_label(
            dimension,
            key,
            personas_by_id=sources["personas_by_id"],
            strategies_by_id=strategy_labels,
            pools_by_id=sources["pools_by_id"],
        )
        data_confidence = pm12_attribution_data_confidence(metrics)
        rows.append({
            "id": f"pm12-performance-attribution-{dimension}-{key}",
            "dimension": dimension,
            "dimension_key": key,
            "label": label,
            "period": period_key,
            "data_confidence": data_confidence,
            "source_status": "ok" if data_confidence == "formal" else data_confidence,
            "rank": entry.get("rank"),
            "metrics": {
                **metrics,
                "data_confidence": data_confidence,
                "pnl_contribution_pct": entry.get("pnl_contribution_pct"),
                "notional_weight": entry.get("notional_weight"),
            },
            "total_pnl": metrics["total_pnl"],
            "pnl_contribution_pct": entry.get("pnl_contribution_pct"),
            "notional_weight": entry.get("notional_weight"),
            "runtime_count": metrics["runtime_count"],
            "holding_count": metrics["holding_count"],
            "source_refs": {
                "runtime_ids": runtime_ids,
                "capital_pool_ids": pool_ids,
                "persona_ids": persona_ids,
                "strategy_ids": strategy_ids,
            },
            "links": {
                "runtime": _pm12_management_link("/bff/runtimes", key) if dimension == "runtime" else None,
                "capital_pool": _pm12_management_link("/bff/capital-pools", key) if dimension == "pool" else None,
                "persona": _pm12_management_link("/bff/personas", key) if dimension == "persona" else None,
                "strategy": _pm12_management_link("/bff/strategies", key) if dimension == "strategy" else None,
            },
        })

    return rows


def pm12_attribution_test_scope_hiding(
    facts: List[Dict[str, Any]],
    personas_by_id: Mapping[str, Any],
) -> tuple:
    """Split facts of test-scoped personas out of ``facts``.

    Uses the persona records already read for this request (no extra read).
    Returns ``(kept_facts, hidden_persona_count, hidden_strategy_count)``; a
    strategy counts as hidden only when every persona it appears with is
    test-scoped.
    """
    from services.control_plane.bff.personas.fleet_classification import (
        DATA_SCOPE_TEST,
        classify_persona_data_scope,
    )

    test_ids = {
        str(pid)
        for pid, record in personas_by_id.items()
        if isinstance(record, Mapping)
        and classify_persona_data_scope(record)[0] == DATA_SCOPE_TEST
    }
    if not test_ids:
        return facts, 0, 0
    kept = [f for f in facts if str(f.get("persona_id") or "") not in test_ids]
    hidden = [f for f in facts if str(f.get("persona_id") or "") in test_ids]
    hidden_personas = {str(f.get("persona_id")) for f in hidden}
    kept_strategies = {str(f.get("strategy_id") or "") for f in kept}
    hidden_strategies = {
        str(f.get("strategy_id") or "") for f in hidden if str(f.get("strategy_id") or "")
    } - kept_strategies
    return kept, len(hidden_personas), len(hidden_strategies)


def pm12_performance_attribution_response(
    *,
    dimensions: List[str],
    period: str,
    page_token: Optional[str],
    page_size: int,
    data_id: str = "pm12-performance-attribution",
    surface_key: str = "performance_attribution",
    # Common filters:
    persona_id: Optional[str] = None,
    persona: Optional[str] = None,
    runtime_id: Optional[str] = None,
    runtime: Optional[str] = None,
    strategy_id: Optional[str] = None,
    strategy: Optional[str] = None,
    capital_pool_id: Optional[str] = None,
    pool: Optional[str] = None,
    sleeve_id: Optional[str] = None,
    sleeve: Optional[str] = None,
    artifact_id: Optional[str] = None,
    artifact: Optional[str] = None,
    broker_id: Optional[str] = None,
    broker: Optional[str] = None,
    stage: Optional[str] = None,
    as_of: Optional[str] = None,
    tenant_id: Optional[str] = None,
    include_test_personas: bool = False,
    utc_now: Optional[Callable[[], str]] = None,
    read_store: Optional[Any] = None,
    sources_fn: Optional[Callable[[Optional[str]], Dict[str, Any]]] = None,
    dataset_surface_status_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    aggregate_group_surface_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    performance_ranking_source_surface_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    snapshot_meta_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
    rows_fn: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    resolved_utc_now = utc_now or (lambda: datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
    snapshot_at = resolved_utc_now()
    period_scope = pm12_attribution_period_scope(period)
    period_key = period_scope["applied"]
    if sources_fn is not None:
        sources = sources_fn(tenant_id)
    else:
        sources = pm12_performance_attribution_sources(tenant_id, read_store=read_store)
    try:
        facts = pm12_performance_attribution_facts(sources, snapshot_at=snapshot_at)
    except TypeError as exc:
        if "snapshot_at" not in str(exc):
            raise
        facts = pm12_performance_attribution_facts({**sources, "snapshot_at": snapshot_at})
    unscoped_runtime_ids = {f.get("runtime_id") for f in facts}

    # These PM-12 functions serve Management, independently of Agora's owner-
    # scoped performance projections. Reuse the already-read persona directory;
    # explicit test diagnostics must not attribute a trader's private book to
    # the institutional cohort. Keep the shared fact builder unscoped.
    from services.control_plane.persona.persona_policy_resolver import non_trading_identity_source

    non_trading_ids = {
        str(pid) for pid, record in sources["personas_by_id"].items()
        if isinstance(record, Mapping) and non_trading_identity_source(record)
    }
    excluded_facts = [f for f in facts if str(f.get("persona_id") or "") in non_trading_ids]
    facts = [f for f in facts if str(f.get("persona_id") or "") not in non_trading_ids]
    hidden_non_trading_persona_count = len({f["persona_id"] for f in excluded_facts})

    # Default list scope: drop retired runtimes that never produced attribution
    # data, before filtering, grouping and paging so totals match rows.  An
    # explicit persona/runtime drill-down still returns them; the facts builder
    # itself stays unscoped for other readers such as the per-persona read model.
    if not any((persona_id, persona, runtime_id, runtime)):
        retired_runtime_ids = pm12_attribution_retired_runtime_ids_without_data(sources)
        if retired_runtime_ids:
            facts = [fact for fact in facts if fact.get("runtime_id") not in retired_runtime_ids]

    # Test-scoped personas (classify_persona_data_scope) are hidden by default,
    # never silently: the counts are reported in summary and meta, and
    # include_test_personas=true returns them.
    hidden_test_persona_count = 0
    hidden_test_strategy_count = 0
    if not include_test_personas:
        facts, hidden_test_persona_count, hidden_test_strategy_count = (
            pm12_attribution_test_scope_hiding(facts, sources["personas_by_id"])
        )
    excluded_runtime_ids = unscoped_runtime_ids - {f.get("runtime_id") for f in facts}

    # ``period`` is deliberately not passed: every fact carries the applied
    # period, so comparing it with itself would filter nothing while implying
    # a window.  The applied/requested period is reported in ``meta.period``.
    from services.control_plane.bff.personas.service import _filter_by_common_identifiers
    facts = _filter_by_common_identifiers(
        facts,
        persona_id=persona_id, persona=persona,
        runtime_id=runtime_id, runtime=runtime,
        strategy_id=strategy_id, strategy=strategy,
        capital_pool_id=capital_pool_id, pool=pool,
        sleeve_id=sleeve_id, sleeve=sleeve,
        artifact_id=artifact_id, artifact=artifact,
        broker_id=broker_id, broker=broker,
        stage=stage, as_of=as_of
    )

    page_entries, total, next_page_token, aggregate_metrics = pm12_performance_attribution_page_entries(
        facts,
        dimensions=dimensions,
        page_token=page_token,
        page_size=page_size,
    )
    projector = rows_fn or pm12_performance_attribution_rows
    page_items = projector(
        page_entries,
        period_key=period_key,
        sources=sources,
    )

    aggregate_fn = aggregate_group_surface_fn or (
        lambda key, surfs, **kw: canonical_performance_aggregate_group_surface(
            key, surfs, utc_now=resolved_utc_now, **kw
        )
    )
    ranking_fn = performance_ranking_source_surface_fn or canonical_performance_ranking_source_surface
    meta_fn = snapshot_meta_fn or (
        lambda snap: canonical_performance_snapshot_meta(snap, utc_now=resolved_utc_now)
    )

    def _dataset_status(dataset: str, **kwargs: Any) -> Dict[str, Any]:
        if dataset_surface_status_fn is not None:
            return dataset_surface_status_fn(dataset, snapshot_at=snapshot_at, **kwargs)
        return _default_dataset_surface_status(
            dataset,
            snapshot_at=snapshot_at,
            read_store=read_store,
            utc_now=resolved_utc_now,
            **kwargs,
        )

    source_surfaces = {
        "runtime_bindings": _dataset_status("runtime_bindings"),
        "telemetry_summaries": _dataset_status(
            "telemetry_summaries",
            has_data=bool(sources["telemetry_by_runtime_id"]) if sources["runtime_bindings"] else None,
            missing_message="Telemetry summaries unavailable for performance attribution runtimes.",
        ),
        "deployment_plans": _dataset_status("deployment_plans"),
        "persona_bindings": _dataset_status("persona_bindings"),
        "capital_pools": _dataset_status("capital_pools"),
        "personas": _dataset_status("personas"),
        "strategies": _dataset_status("strategy_specs"),
    }
    label_status = sources.get("strategy_label_status")
    if isinstance(label_status, dict) and label_status.get("state") == "degraded":
        strategies_surface = dict(source_surfaces["strategies"])
        strategies_surface["status"] = "degraded"
        strategies_surface["note"] = (
            "Strategy labels unavailable; strategy ids are shown as labels "
            f"({label_status.get('reason') or 'label read failed'})."
        )
        source_surfaces["strategies"] = strategies_surface
    attribution_surface = aggregate_fn(
        surface_key,
        list(source_surfaces.values()),
        snapshot_at=snapshot_at,
        unavailable_message="Performance attribution aggregate unavailable.",
        degraded_message="Performance attribution is degraded because one or more source surfaces are degraded.",
    )
    surfaces = {
        name: ranking_fn(surface, snapshot_at=snapshot_at)
        for name, surface in {
            surface_key: attribution_surface,
            **source_surfaces,
        }.items()
    }
    if surface_key != "performance_attribution":
        surfaces["performance_attribution"] = ranking_fn(attribution_surface, snapshot_at=snapshot_at)
    # Counterfactual grades exclude the same known persona cohort. Preserve
    # legacy telemetry without binding/class metadata, as for unknown personas.
    learning = pm12_attribution_instrument_learning({
        **sources,
        "telemetry_by_runtime_id": {
            rid: telemetry for rid, telemetry in sources["telemetry_by_runtime_id"].items()
            if rid not in excluded_runtime_ids
        },
    })
    summary = {
        "period": period_key,
        "dimensions": dimensions,
        "supported_dimensions": list(PM12_ATTRIBUTION_DIMENSIONS),
        "row_count": total,
        "returned_row_count": len(page_items),
        "runtime_count": aggregate_metrics["runtime_count"],
        "telemetry_runtime_count": aggregate_metrics["telemetry_runtime_count"],
        "holding_count": aggregate_metrics["holding_count"],
        "total_pnl": aggregate_metrics["total_pnl"],
        "realized_pnl": aggregate_metrics["realized_pnl"],
        "unrealized_pnl": aggregate_metrics["unrealized_pnl"],
        "currency": aggregate_metrics["currency"],
        "currency_status": aggregate_metrics["currency_status"],
        "currency_reason": aggregate_metrics["currency_reason"],
        "ledger_pnl_status": aggregate_metrics["ledger_pnl_status"],
        "ledger_pnl_unavailable_reason": aggregate_metrics["ledger_pnl_unavailable_reason"],
        "realized_pnl_unavailable_reason": aggregate_metrics["realized_pnl_unavailable_reason"],
        "unrealized_pnl_unavailable_reason": aggregate_metrics["unrealized_pnl_unavailable_reason"],
        "total_pnl_unavailable_reason": aggregate_metrics["total_pnl_unavailable_reason"],
        "unavailable_reasons": dict(aggregate_metrics["unavailable_reasons"]),
        "total_notional": aggregate_metrics["total_notional"],
        "total_exposure": aggregate_metrics["total_exposure"],
        "worst_drawdown": aggregate_metrics["worst_drawdown"],
        "average_fill_rate": aggregate_metrics["average_fill_rate"],
        "average_slippage_bps": aggregate_metrics["average_slippage_bps"],
        "total_trades": aggregate_metrics["total_trades"],
        "latest_telemetry_at": aggregate_metrics["latest_telemetry_at"],
        "basis": PM12_ATTRIBUTION_PERIOD_BASIS,
        "requested_period": period_scope["requested"],
        "period_windowed": period_scope["windowed"],
        "instrument_breakdown": pm12_attribution_instrument_breakdown(facts),
        "direction_hit_rate": learning["direction_hit_rate"],
        "instrument_regret": learning["instrument_regret"],
        "margin_use": learning["margin_use"],
        "instrument_learning": learning,
        "hidden_test_persona_count": hidden_test_persona_count,
        "hidden_non_trading_persona_count": hidden_non_trading_persona_count,
        "hidden_test_strategy_count": hidden_test_strategy_count,
        "include_test_personas": bool(include_test_personas),
    }
    data = {
        "id": data_id,
        "period": period_key,
        "dimensions": dimensions,
        "items": page_items,
        "summary": summary,
    }
    return {
        "data": data,
        "page_info": {
            "next_page_token": next_page_token,
            "total": total,
            "page_size": page_size,
        },
        "meta": {
            **meta_fn(snapshot_at),
            "surfaces": surfaces,
            "composition_sources": [
                "GET /api/v1/runtime-bindings",
                "GET /api/v1/telemetry/{runtime_id}/summary",
                "GET /api/v1/deployment-plans",
                "GET /api/v1/persona-capital-bindings",
                "GET /bff/capital-pools",
                "GET /bff/personas",
                "GET /api/registry/strategy-specs?view=persona_binding_labels",
            ],
            "period": period_scope,
            "dimensions": dimensions,
            "policy": "read_only_performance_attribution",
            "hidden_test_persona_count": hidden_test_persona_count,
            "hidden_non_trading_persona_count": hidden_non_trading_persona_count,
            "hidden_test_strategy_count": hidden_test_strategy_count,
        },
    }
