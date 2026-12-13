"""Agora trading room common models, context, and projections."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any, AsyncGenerator, Callable, Dict, List, Literal, Optional

from fastapi import APIRouter, Cookie, Header, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ...widget_registry import (
    DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS,
    RUNTIME_ADAPTER_REGISTRY_VERSION as _RUNTIME_ADAPTER_REGISTRY_VERSION,
    _FORBIDDEN_INTERACTIONS,
    _SENSITIVITY_RANK,
    _validate_widget_spec as _validate_registry_widget_spec,
    load_registry,
    plugin_pin_errors as _plugin_pin_errors,
    validate_chart_spec_v2 as _validate_chart_spec_v2,
    validate_widget_spec_any,
)
from integrations.openclaw.skills.agora.trading_room_workspace import (
    DEFAULT_STRATEGY_LENS,
    STRATEGY_LENS_CONFIGS,
    WINNER_BRANCH_VIEW_IDS as _GENERATOR_WINNER_BRANCH_VIEW_IDS,
    InstalledWorkspaceTemplateInput,
    WorkspaceGenerationInput,
    WorkspaceGenerationResult,
    build_chart_spec_v1,
    build_placement,
    build_views_from_lens,
    generate_trading_room_workspace_proposal,
    get_strategy_lens,
    list_strategy_lenses,
)
from ..store import TradingRoomStore, make_trading_room_store


# ---------------------------------------------------------------------------
# SSE Buffers and Subscribers (per process)
# ---------------------------------------------------------------------------

_TR_SSE_BUFFER_SIZE = 500
_trading_room_sse_buffers: Dict[str, deque] = {}
_trading_room_sse_subscribers: Dict[str, List[asyncio.Queue]] = {}


def _tr_scope_key(scope: Dict[str, str]) -> str:
    return f"{scope['tenant_id']}:{scope['user_id']}"


def _tr_event_id() -> str:
    return f"trevt-{uuid.uuid4().hex[:16]}"


def _tr_sse_format(event: Dict[str, Any]) -> str:
    return (
        f"id: {event['id']}\n"
        f"event: {event['type']}\n"
        f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
    )


def _tr_buffer(scope_key: str) -> deque:
    return _trading_room_sse_buffers.setdefault(scope_key, deque(maxlen=_TR_SSE_BUFFER_SIZE))


def _tr_subscribers(scope_key: str) -> List[asyncio.Queue]:
    return _trading_room_sse_subscribers.setdefault(scope_key, [])


def _tr_publish(scope: Dict[str, str], event_type: str, data: Dict[str, Any], timestamp: str) -> str:
    scope_key = _tr_scope_key(scope)
    event_id = _tr_event_id()
    event = {
        "id": event_id,
        "type": event_type,
        "timestamp": timestamp,
        "data": {"scope": {"tenant_id": scope["tenant_id"], "user_id": scope["user_id"]}, **data},
    }
    _tr_buffer(scope_key).append((event_id, event))
    for queue in list(_tr_subscribers(scope_key)):
        try:
            queue.put_nowait(event)
        except (asyncio.QueueFull, Exception):
            pass
    return event_id


def _tr_replay_after(scope_key: str, last_event_id: str) -> List[Dict[str, Any]]:
    found = False
    replayed: List[Dict[str, Any]] = []
    for event_id, event in _trading_room_sse_buffers.get(scope_key, ()):
        if found:
            replayed.append(event)
        elif event_id == last_event_id:
            found = True
    return replayed


def _get_store() -> TradingRoomStore:
    from ..service import get_default_trading_room_store
    return get_default_trading_room_store()


# ---------------------------------------------------------------------------
# Pydantic models — aligned field-for-field with v4 schemas
# ---------------------------------------------------------------------------

class EvidenceRef(BaseModel):
    ref_type: str
    ref_id: str = Field(min_length=1)
    summary: Optional[str] = None
    data_cutoff: Optional[str] = None


class ConfidenceAssessment(BaseModel):
    value: float = Field(ge=0, le=1)
    basis: Literal["model", "statistical", "heuristic", "mixed"]
    calibration_state: Literal["calibrated", "partially_calibrated", "uncalibrated"]
    sample_size: Optional[int] = Field(default=None, ge=0)
    source_ref: Optional[str] = None


class ProbabilityForecast(BaseModel):
    target_outcome: str
    horizon: str
    value: float = Field(ge=0, le=1)
    ci_lower: Optional[float] = Field(default=None, ge=0, le=1)
    ci_upper: Optional[float] = Field(default=None, ge=0, le=1)
    model_ref: Optional[str] = None
    as_of: Optional[str] = None


class ExpectedValue(BaseModel):
    horizon: str
    unit: Literal["pct_return", "currency", "risk_units"]
    gross: float
    cost: float
    net: float
    downside: float
    expected_shortfall: Optional[float] = None


class RationaleItem(BaseModel):
    claim: str
    confidence: float = Field(ge=0, le=1)
    evidence_refs: List[EvidenceRef] = Field(default_factory=list)


class RiskNote(BaseModel):
    severity: Literal["info", "watch", "warning", "high", "critical"]
    domain: str
    summary: str
    mitigation: Optional[str] = None


class InvalidationState(BaseModel):
    conditions: List[str]
    current_state: Literal["valid", "watch", "invalidated"]
    last_checked_at: Optional[str] = None


class SuggestedSize(BaseModel):
    size_hint: Optional[Literal["small", "medium", "large", "full_position"]] = None
    portfolio_pct: Optional[float] = Field(default=None, ge=0, le=1)
    non_binding: Literal[True] = True


class TriggerInfo(BaseModel):
    rule_id: Optional[str] = None
    summary: Optional[str] = None
    current_value: Optional[Any] = None
    threshold: Optional[Any] = None
    distance_to_trigger: Optional[float] = None


class DecisionEventSubject(BaseModel):
    symbol: str
    asset_class: Optional[str] = None
    venue: Optional[str] = None


class TradingDecisionEvent(BaseModel):
    """Aligned with services/control-plane/specs/agora/v4/trading_decision_event.schema.json."""
    spec_version: Literal["1.0"] = "1.0"
    decision_event_id: str
    dedupe_key: Optional[str] = None
    event_kind: Literal["entry", "add", "reduce", "exit", "review"]
    origin: Literal["strategy_signal", "risk_rule", "position_rule", "servant_analysis", "trader_request"]
    strategy_id: str
    strategy_spec_registry_id: str
    candidate_ref: Optional[str] = None
    position_ref: Optional[str] = None
    subject: DecisionEventSubject
    state: Literal["approaching", "triggered", "pending_review", "decided", "expired", "invalidated", "superseded"]
    trigger: Optional[TriggerInfo] = None
    triggered_at: str
    expires_at: Optional[str] = None
    confidence: ConfidenceAssessment
    probability: ProbabilityForecast
    expected_value: ExpectedValue
    rationale: List[RationaleItem] = Field(min_length=1)
    risk_notes: List[RiskNote] = Field(default_factory=list)
    evidence_refs: List[EvidenceRef] = Field(default_factory=list)
    invalidation: InvalidationState
    suggested_action: Literal["enter", "add", "reduce", "exit", "review", "no_action"]
    suggested_size: Optional[SuggestedSize] = None
    position_snapshot: Optional[Dict[str, Any]] = None
    intent_ref: Optional[str] = None
    decision_state: Optional[Literal[
        "pending", "approved_by_trader", "rejected_by_trader",
        "deferred", "expired", "handed_off", "superseded"
    ]] = None
    data_cutoff: Optional[str] = None
    no_order_route_proof: Literal["agora_decision_support_only"] = "agora_decision_support_only"


class PendingEventCounts(BaseModel):
    entry: int = Field(default=0, ge=0)
    add: int = Field(default=0, ge=0)
    reduce: int = Field(default=0, ge=0)
    exit: int = Field(default=0, ge=0)
    review: int = Field(default=0, ge=0)


class TradingRoomStrategy(BaseModel):
    strategy_id: str
    strategy_spec_registry_id: str
    title: str
    readiness_state: Literal["blocked", "conditional", "ready", "stale"]
    dashboard_recipe_id: Optional[str] = None
    monitoring_state: Literal["inactive", "shadow", "paper_requested", "monitoring", "paused"]
    candidate_count: Optional[int] = Field(default=None, ge=0)
    position_count: Optional[int] = Field(default=None, ge=0)
    pending_event_counts: PendingEventCounts = Field(default_factory=PendingEventCounts)
    shadow_status: Optional[str] = None
    performance_summary: Optional[Dict[str, Any]] = None
    staleness_reasons: List[str] = Field(default_factory=list)


class QueueSummary(BaseModel):
    entry: int = Field(ge=0)
    add: int = Field(ge=0)
    reduce: int = Field(ge=0)
    exit: int = Field(ge=0)
    review: int = Field(ge=0)


class RiskSummary(BaseModel):
    state: Literal["normal", "watch", "warning", "critical"]
    summary: Optional[str] = None
    alerts: List[str] = Field(default_factory=list)


class TradingRoomAggregate(BaseModel):
    """Aligned with services/control-plane/specs/agora/v4/trading_room_aggregate.schema.json."""
    spec_version: Literal["1.0"] = "1.0"
    user_scope_ref: str
    strategies: List[TradingRoomStrategy] = Field(default_factory=list)
    queue_summary: QueueSummary
    top_decision_events: List[TradingDecisionEvent] = Field(default_factory=list)
    position_summaries: List[Dict[str, Any]] = Field(default_factory=list)
    risk_summary: RiskSummary
    snapshot_at: str
    data_cutoff: str


class TraderDecisionRequest(BaseModel):
    decision: Literal["approve", "reject", "defer", "modify", "shadow"]
    rationale: Optional[str] = None
    modifications: Optional[Dict[str, Any]] = None
    # Shadow mode (A4): optional, kept as recorded in the Agora decision lock.
    execution_observation_kind: Optional[str] = None
    account_id: Optional[str] = None
    broker_ids: Optional[List[str]] = None


class TradingIntentSubject(BaseModel):
    symbol: str = Field(min_length=1)
    asset_class: Optional[str] = None
    venue: Optional[str] = None
    strategy_ref: Optional[str] = None


class TradingIntent(BaseModel):
    """Aligned with services/control-plane/specs/agora/trading_intent.schema.json."""
    spec_version: Literal["1.0"] = "1.0"
    intent_id: str
    operator_id: str
    persona_id: Optional[str] = None
    session_id: Optional[str] = None
    intent_type: Literal[
        "buy_interest",
        "sell_interest",
        "hold_decision",
        "reduce_exposure",
        "increase_exposure",
        "hedge_intent",
        "exit_intent",
        "entry_interest",
    ]
    direction: Literal["long", "short", "neutral", "reduce", "exit"]
    subject: TradingIntentSubject
    rationale: Optional[str] = None
    size_hint: Optional[Literal["small", "medium", "large", "full_position"]] = None
    timeframe_hint: Optional[str] = None
    confidence: Optional[float] = Field(default=None, ge=0, le=1)
    linked_event_ids: List[str] = Field(default_factory=list)
    learning_eligible: bool = True
    no_order_route_proof: Literal["agora_intent_record_only"] = "agora_intent_record_only"
    expressed_at: str
    metadata: Optional[Dict[str, Any]] = None


class GovernedActionProposal(BaseModel):
    action: Optional[Literal["enter", "add", "reduce", "exit", "review"]] = None
    symbol: Optional[str] = None
    direction: Optional[str] = None
    size_hint: Optional[str] = None
    portfolio_pct: Optional[float] = None
    # Paper execution (AGORA-PAPER-INTENT-EXECUTION-20261127): the trader's
    # confirmed size (shares) and optional limit. Agora still routes no order;
    # the paper execution owner validates and executes in the trader's paper book.
    quantity: Optional[float] = None
    limit_price: Optional[float] = None
    non_binding: Literal[True] = True


class GovernedIntentHandoffRequest(BaseModel):
    """Request body for POST /bff/agora/trading-intents/{intent_id}/handoffs.

    Field-aligned with services/control-plane/specs/agora/v15/governed_intent_handoff.schema.json
    (bundle v1.14; supersedes the frozen v4 bytes).
    """
    spec_version: Literal["1.0"] = "1.0"
    handoff_id: str
    intent_id: str
    decision_event_id: Optional[str] = None
    requested_stage: Literal["shadow", "paper", "canary", "live"]
    handoff_type: Literal["shadow_start", "paper_execution_request", "promotion_review_request"]
    state: Literal["draft", "submitted", "accepted", "rejected", "expired", "withdrawn", "converted"]
    strategy_id: str
    strategy_spec_registry_id: str
    requested_by: Dict[str, Any]
    evidence_refs: List[EvidenceRef] = Field(default_factory=list)
    no_order_route_proof: Literal["agora_request_only_no_order_route"] = "agora_request_only_no_order_route"
    created_at: str
    target_queue: Optional[Literal["paper_execution", "promotion_review"]] = None
    required_gate_refs: List[str] = Field(default_factory=list)
    action_proposal: Optional[GovernedActionProposal] = None
    rationale: Optional[str] = None
    risk_summary: Optional[str] = None
    management_handoff_ref: Optional[str] = None
    deployment_plan_ref: Optional[str] = None
    runtime_binding_ref: Optional[str] = None
    correlation_id: Optional[str] = None
    updated_at: Optional[str] = None
    expires_at: Optional[str] = None


# ---------------------------------------------------------------------------
# Trading Room workspace proposal helpers — V11 dynamic UI contract subset
# ---------------------------------------------------------------------------

_WORKSPACE_CAPABILITY = "agora.trading.v1"

DESK_WORKSPACE_ID_PREFIX = "trw_desk_"
DESK_WORKSPACE_STRATEGY_ID = "__desk__"
DESK_WORKSPACE_STRATEGY_VERSION = "desk-v1"
DESK_WORKSPACE_DEFAULT_VIEW_ID = "desk_overview"
DESK_WORKSPACE_DEFAULT_CREATED_AT = "2026-01-01T00:00:00Z"
POSITION_ACTION_QUEUE_WIDGET_TYPE = "position_action_queue"
DESK_POSITION_ACTION_QUEUE_WIDGET_ID = "desk_position_action_queue"
OVERVIEW_POSITION_ACTION_QUEUE_WIDGET_ID = "overview_position_action_queue"

_DEFAULT_PROPOSAL_REGISTRY_VERSION = DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS
_PINNED_REGISTRY_CACHE: Dict[str, tuple[Dict[str, Any], str]] = {}


def _load_pinned_widget_registry(
    registry_version: str = _DEFAULT_PROPOSAL_REGISTRY_VERSION,
) -> tuple[Dict[str, Any], str]:
    """Load an exact pinned widget registry release (widget_registry.v2 by default)."""
    if registry_version not in _PINNED_REGISTRY_CACHE:
        _PINNED_REGISTRY_CACHE[registry_version] = load_registry(registry_version)
    return _PINNED_REGISTRY_CACHE[registry_version]


_WINNER_BRANCH_VIEW_IDS = _GENERATOR_WINNER_BRANCH_VIEW_IDS

_VIEW_ALLOWED_FIELDS = frozenset({
    "id",
    "viewKind",
    "title",
    "titleKey",
    "purpose",
    "purposeKey",
    "order",
    "layoutTemplate",
    "thumbnailRef",
    "widgetCount",
    "rationale",
    "rationaleKey",
    "dataAvailability",
    "warnings",
    "warningCodes",
    "widgets",
})

# WidgetSpec 2.2 pin / runtime-adapter fields, in every spelling clients send.
_WIDGET_RUNTIME_FIELD_ALIASES: Dict[str, tuple] = {
    "spec_version": ("spec_version", "specVersion"),
    "registry_version": ("registry_version", "registryVersion"),
    "registry_checksum": ("registry_checksum", "registryChecksum"),
    "dependency_pins": ("dependency_pins", "dependencyPins", "runtimePins", "runtime_pins"),
    "render_mode": ("render_mode", "renderMode"),
    "renderer_adapter": ("renderer_adapter", "rendererAdapter"),
    "plugin": ("plugin",),
}
_WIDGET_RUNTIME_FIELDS = frozenset(a for aliases in _WIDGET_RUNTIME_FIELD_ALIASES.values() for a in aliases)
_VEGA_PIN_KEYS = ("vega_lite", "vega", "vega_interpreter")
_EXACT_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$")

_WIDGET_ALLOWED_FIELDS = _WIDGET_RUNTIME_FIELDS | frozenset({
    "id",
    "widgetType",
    "title",
    "titleKey",
    "purpose",
    "purposeKey",
    "whyIncluded",
    "whyIncludedKey",
    "dataSource",
    "dataAvailability",
    "query",
    "chartSpec",
    "interactions",
    "placement",
    "minSize",
    "maxSize",
    "sensitivity",
    "visible",
})

_PLACEMENT_ALLOWED_FIELDS = frozenset({
    "x",
    "y",
    "width",
    "height",
    "minWidth",
    "minHeight",
    "maxWidth",
    "maxHeight",
})

_LAYOUT_OPS = frozenset({
    "move_widget",
    "resize_widget",
    "remove_widget",
    "add_registered_widget",
    "replace_chart_spec",
    "update_widget_query",
})

_DATA_AVAILABILITY_VALUES = frozenset({"full", "partial", "missing"})

# Widget-revision preview vocabulary used before the full/partial/missing
# rename; persisted proposals or an out-of-date caller may still send these.
_LEGACY_DATA_AVAILABILITY_ALIASES = {
    "complete": "full",
    "unavailable": "missing",
}


def _normalize_data_availability_value(value: Any) -> Any:
    if isinstance(value, str):
        return _LEGACY_DATA_AVAILABILITY_ALIASES.get(value.strip().lower(), value)
    return value


def _normalize_widget_data_availability(widget: Dict[str, Any]) -> None:
    if "dataAvailability" in widget:
        widget["dataAvailability"] = _normalize_data_availability_value(widget["dataAvailability"])


def _normalize_views_legacy_data_availability(views: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Migrate persisted pre-rename complete/unavailable dataAvailability values
    to full/missing wherever a raw store record surfaces them (workspace load,
    version rollback), so legacy records don't 422 on unrelated mutations that
    revalidate the whole view."""
    for view in views:
        if "dataAvailability" in view:
            view["dataAvailability"] = _normalize_data_availability_value(view["dataAvailability"])
        for widget in view.get("widgets") or []:
            _normalize_widget_data_availability(widget)
    return views


def _desk_workspace_id(tenant_id: str, user_id: str) -> str:
    """Deterministic desk workspace id scoped per (tenant_id, user_id)."""
    seed = f"agora-desk-workspace:v1:{tenant_id}:{user_id}".encode("utf-8")
    digest = hashlib.sha256(seed).hexdigest()[:16]
    return f"{DESK_WORKSPACE_ID_PREFIX}{digest}"


def _is_desk_workspace_id(workspace_id: str) -> bool:
    return str(workspace_id or "").startswith(DESK_WORKSPACE_ID_PREFIX)


def _next_widget_placement(
    view: Dict[str, Any],
    *,
    width: int = 12,
    height: int = 4,
) -> Dict[str, int]:
    """Place a newly added widget below existing widgets in the 12-column grid."""
    bottom_y = 0
    for widget in view.get("widgets") or []:
        if not isinstance(widget, dict):
            continue
        placement = widget.get("placement")
        if not isinstance(placement, dict):
            continue
        wy = placement.get("y")
        wh = placement.get("height")
        if isinstance(wy, int) and isinstance(wh, int) and wy >= 0 and wh >= 1:
            bottom_y = max(bottom_y, wy + wh)
    return _placement(0, bottom_y, width, height)


def _unique_widget_id(views: List[Dict[str, Any]], preferred_id: str) -> str:
    existing = {
        str(widget.get("id") or "")
        for view in views
        if isinstance(view, dict)
        for widget in (view.get("widgets") or [])
        if isinstance(widget, dict)
    }
    if preferred_id not in existing:
        return preferred_id
    suffix = 2
    while f"{preferred_id}_{suffix}" in existing:
        suffix += 1
    return f"{preferred_id}_{suffix}"


def _build_position_action_queue_widget(
    *,
    wid: str,
    placement: Dict[str, int],
    data_source: str = "agora.positions.summary",
    data_availability: str = "partial",
    query_filters: Optional[Dict[str, Any]] = None,
    registry_version: str = _DEFAULT_PROPOSAL_REGISTRY_VERSION,
) -> Dict[str, Any]:
    """Construct a registry-valid visible position_action_queue widget."""
    widget = _widget(
        wid=wid,
        widget_type=POSITION_ACTION_QUEUE_WIDGET_TYPE,
        title="部位動作隊列",
        purpose="持倉待裁示與風險事件",
        why_included="將持倉動作呈現為工作區內可移動與可隱藏的元件。",
        data_source=data_source,
        chart_kind="table",
        placement=placement,
        interactions=[
            "open_position",
            "send_to_shadow",
            "create_journal_note",
            "request_widget_revision",
        ],
        query_filters=query_filters or {},
        registry_version=registry_version,
    )
    widget["dataAvailability"] = _normalize_data_availability_value(data_availability)
    widget_key = f"agora.tradingRoom.widgets.{wid}"
    widget["titleKey"] = f"{widget_key}.title"
    widget["purposeKey"] = f"{widget_key}.purpose"
    widget["whyIncludedKey"] = f"{widget_key}.whyIncluded"
    widget["visible"] = True
    return widget


def _build_default_desk_workspace(
    *,
    tenant_id: str,
    user_id: str,
    registry_version: str = _DEFAULT_PROPOSAL_REGISTRY_VERSION,
) -> Dict[str, Any]:
    """Build the deterministic unpersisted desk workspace for a trader without a strategy."""
    widget = _build_position_action_queue_widget(
        wid=DESK_POSITION_ACTION_QUEUE_WIDGET_ID,
        placement=_placement(0, 0, 12, 6),
        data_source="agora.positions.summary",
        data_availability="partial",
        query_filters={},
        registry_version=registry_version,
    )
    view = _normalize_view({
        "id": DESK_WORKSPACE_DEFAULT_VIEW_ID,
        "title": "交易桌面",
        "purpose": "尚無策略時檢視持倉與部位動作隊列。",
        "order": 1,
        "layoutTemplate": "desk_default_grid",
        "rationale": "Default trader desk view surfacing current holdings and position actions.",
        "dataAvailability": "partial",
        "warnings": ["Position data is scoped to the current trader and remains decision-support only."],
        "widgets": [widget],
    })
    return {
        "id": _desk_workspace_id(tenant_id, user_id),
        "userId": user_id,
        "strategyId": DESK_WORKSPACE_STRATEGY_ID,
        "strategyVersion": DESK_WORKSPACE_STRATEGY_VERSION,
        "dashboardVersion": 1,
        "activeViewId": DESK_WORKSPACE_DEFAULT_VIEW_ID,
        "views": [view],
        "status": "active",
        "generatedBy": "trading_servant",
        "createdAt": DESK_WORKSPACE_DEFAULT_CREATED_AT,
        "updatedAt": DESK_WORKSPACE_DEFAULT_CREATED_AT,
    }


def _workspace_has_position_action_queue(views: List[Dict[str, Any]]) -> bool:
    for view in views:
        if not isinstance(view, dict):
            continue
        for widget in view.get("widgets") or []:
            if isinstance(widget, dict) and widget.get("widgetType") == POSITION_ACTION_QUEUE_WIDGET_TYPE:
                return True
    return False


def _ensure_workspace_position_action_queue(workspace: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure a persisted workspace has a position_action_queue widget on read.

    If any view already carries a position_action_queue widget (including one the
    trader hid with visible=False), leave it untouched so hidden widgets stay hidden.
    Otherwise append one visible position_action_queue widget to the first view in
    the returned copy only (never persisted until the next explicit mutation).
    """
    views = workspace.get("views") or []
    if not isinstance(views, list) or not views or not isinstance(views[0], dict):
        return workspace
    if _workspace_has_position_action_queue(views):
        return workspace

    first_view = views[0]
    strategy_id = str(workspace.get("strategyId") or "").strip()
    strategy_version = str(workspace.get("strategyVersion") or "").strip()
    is_desk = strategy_id == DESK_WORKSPACE_STRATEGY_ID
    preferred_wid = (
        DESK_POSITION_ACTION_QUEUE_WIDGET_ID if is_desk else OVERVIEW_POSITION_ACTION_QUEUE_WIDGET_ID
    )
    wid = _unique_widget_id(views, preferred_wid)
    query_filters: Dict[str, Any] = {}
    if not is_desk:
        if strategy_id:
            query_filters["strategyId"] = strategy_id
        if strategy_version:
            query_filters["strategyVersion"] = strategy_version

    widget = _build_position_action_queue_widget(
        wid=wid,
        placement=_next_widget_placement(first_view, width=12, height=4),
        data_source="agora.positions.summary",
        data_availability="partial",
        query_filters=query_filters,
    )
    widgets = first_view.get("widgets")
    if not isinstance(widgets, list):
        widgets = []
        first_view["widgets"] = widgets
    widgets.append(widget)
    first_view["widgetCount"] = len(widgets)
    return workspace


def _normalize_workspace_for_read(workspace: Dict[str, Any]) -> Dict[str, Any]:
    """Apply read-only workspace normalizations (legacy dataAvailability + holdings widget)."""
    _normalize_views_legacy_data_availability(workspace.get("views") or [])
    _ensure_workspace_position_action_queue(workspace)
    return workspace


def _normalize_revision_proposal_legacy_data_availability(proposal: Dict[str, Any]) -> Dict[str, Any]:
    if "dataAvailability" in proposal:
        proposal["dataAvailability"] = _normalize_data_availability_value(proposal["dataAvailability"])
    for spec_key in ("beforeSpec", "proposedSpec"):
        spec = proposal.get(spec_key)
        if isinstance(spec, dict):
            _normalize_widget_data_availability(spec)
    return proposal


def _stable_hash(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def _decision_event_etag(event: Dict[str, Any]) -> str:
    return f'"tr-decision:{event["decision_event_id"]}:{_stable_hash(event)}"'


def _proposal_etag(proposal: Dict[str, Any]) -> str:
    return f'"tr-proposal:{proposal["proposalId"]}:{_stable_hash(proposal)[:8]}"'


def _workspace_etag(workspace: Dict[str, Any]) -> str:
    return f'"tr-workspace:{workspace["id"]}:v{workspace["dashboardVersion"]}:{_stable_hash(workspace)[:8]}"'


def _revision_proposal_etag(proposal: Dict[str, Any]) -> str:
    return f'"tr-widget-revision:{proposal["id"]}:{proposal["status"]}:{_stable_hash(proposal)[:8]}"'


def _version_etag(version: Dict[str, Any]) -> str:
    return f'"tr-dashboard-version:{version["id"]}:{_stable_hash(version)[:8]}"'


def _chart_spec(kind: str, *, click_kind: str = "request_widget_revision") -> Dict[str, Any]:
    return build_chart_spec_v1(kind, click_kind=click_kind)


def _placement(x: int, y: int, width: int, height: int) -> Dict[str, int]:
    return build_placement(x, y, width, height)


def _widget(
    *,
    wid: str,
    widget_type: str,
    title: str,
    purpose: str,
    why_included: str,
    data_source: str,
    chart_kind: str,
    placement: Dict[str, int],
    interactions: List[str],
    query_filters: Optional[Dict[str, Any]] = None,
    registry_version: str = _DEFAULT_PROPOSAL_REGISTRY_VERSION,
) -> Dict[str, Any]:
    registry_entries, _checksum = _load_pinned_widget_registry(registry_version)
    entry = registry_entries.get(widget_type) or {}
    sensitivity = str(entry.get("sensitivity") or "user_private")
    return {
        "id": wid,
        "widgetType": widget_type,
        "title": title,
        "purpose": purpose,
        "whyIncluded": why_included,
        "dataSource": data_source,
        "query": {
            "filters": query_filters or {},
            "sort": {},
            "limit": 250 if chart_kind in {"network", "sankey"} else 500,
            "window": "20d",
        },
        "chartSpec": _chart_spec(chart_kind),
        "interactions": [{"kind": kind} for kind in interactions],
        "placement": placement,
        "minSize": {"width": placement["minWidth"], "height": placement["minHeight"]},
        "maxSize": {"width": placement["maxWidth"], "height": placement["maxHeight"]},
        "sensitivity": sensitivity,
        "visible": True,
    }


def _workspace_scope(identity: Any) -> Dict[str, str]:
    from ...identity.scope import resolve_canonical_agora_scope, AgoraScopeResolutionError
    try:
        tenant_id, user_id = resolve_canonical_agora_scope(identity)
        return {"tenant_id": tenant_id, "user_id": user_id}
    except AgoraScopeResolutionError as exc:
        from fastapi import HTTPException
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


def _record_visible_to_scope(record: Dict[str, Any], scope: Dict[str, str]) -> bool:
    return (
        str(record.get("tenant_id") or "") == scope["tenant_id"]
        and str(record.get("user_id") or "") == scope["user_id"]
    )


def _gate_state(readiness: Dict[str, Any], gate_name: str) -> str:
    for gate in readiness.get("gates") or []:
        if gate.get("gate") == gate_name:
            return str(gate.get("state") or "")
    return ""


def _ready_strategy_projection(
    *,
    session: Dict[str, Any],
    readiness: Dict[str, Any],
    events: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    if readiness.get("highest_ready_gate") != "trading_room":
        return None
    if _gate_state(readiness, "trading_room") != "ready":
        return None

    strategy_id = str(readiness.get("strategy_id") or session.get("strategy_id") or "").strip()
    registry_id = str(
        readiness.get("strategy_spec_registry_id")
        or session.get("active_strategy_spec_registry_id")
        or strategy_id
    ).strip()
    if not strategy_id or not registry_id:
        return None

    counts: Dict[str, int] = {"entry": 0, "add": 0, "reduce": 0, "exit": 0, "review": 0}
    for ev in events:
        if ev.get("strategy_id") != strategy_id:
            continue
        kind = ev.get("event_kind")
        if kind in counts:
            counts[kind] += 1

    version_id = str(
        readiness.get("workshop_version_id")
        or session.get("selected_version_id")
        or registry_id
    ).strip()
    dashboard_recipe_id = f"agora-trading-{strategy_id}-{version_id}".replace(" ", "-")
    title = str(session.get("title") or "").strip() or f"Ready strategy {strategy_id}"
    evidence_refs = [
        dict(ref)
        for ref in readiness.get("evidence_refs") or []
        if isinstance(ref, dict)
    ]

    return {
        "summary": {
            "strategy_id": strategy_id,
            "strategy_spec_registry_id": registry_id,
            "title": title,
            "readiness_state": "ready",
            "dashboard_recipe_id": dashboard_recipe_id,
            "monitoring_state": "monitoring",
            "candidate_count": 0,
            "position_count": 0,
            "pending_event_counts": counts,
            "staleness_reasons": list(readiness.get("staleness_reasons") or []),
        },
        "detail": {
            "strategy_id": strategy_id,
            "strategy_spec_registry_id": registry_id,
            "strategy_version": version_id,
            "workshop_id": session.get("workshop_id"),
            "workshop_version_id": version_id,
            "assessment_id": readiness.get("assessment_id"),
            "assessment_version": readiness.get("assessment_version"),
            "readiness_state": "ready",
            "highest_ready_gate": "trading_room",
            "readiness_gates": readiness.get("gates") or [],
            "evidence_refs": evidence_refs,
            "dashboard_recipe_id": dashboard_recipe_id,
            "workspace_template_ref": f"winner-branch:{strategy_id}:{version_id}",
            "pending_event_counts": counts,
            "monitoring_state": "monitoring",
        },
    }


def _list_ready_strategy_projections(
    *,
    workshop_store: Any,
    scope: Dict[str, str],
    events: List[Dict[str, Any]],
    assessed_at: str,
) -> List[Dict[str, Any]]:
    if workshop_store is None or not hasattr(workshop_store, "list_sessions"):
        return []
    sessions, _next_cursor = workshop_store.list_sessions(
        user_id=scope["user_id"],
        tenant_id=scope["tenant_id"],
        status=None,
        limit=100,
    )
    projections: List[Dict[str, Any]] = []
    for session in sessions:
        workshop_id = str(session.get("workshop_id") or "")
        if not workshop_id:
            continue
        readiness = (
            workshop_store.get_latest_readiness_assessment(workshop_id)
            if hasattr(workshop_store, "get_latest_readiness_assessment")
            else None
        )
        if not isinstance(readiness, dict) and (
            hasattr(workshop_store, "list_events")
            and hasattr(workshop_store, "get_latest_completeness_snapshot")
        ):
            from ...strategy_workshop.readiness import build_readiness_assessment

            readiness = build_readiness_assessment(
                session=session,
                events=workshop_store.list_events(workshop_id),
                snapshot=workshop_store.get_latest_completeness_snapshot(workshop_id),
                assessed_at=assessed_at,
                assessment_version=1,
            )
        if not isinstance(readiness, dict):
            continue
        projection = _ready_strategy_projection(
            session=session,
            readiness=readiness,
            events=events,
        )
        if projection is not None:
            projections.append(projection)
    projections.sort(key=lambda item: str(item["summary"].get("strategy_id") or ""))
    return projections


def _widget_runtime_value(widget: Dict[str, Any], name: str) -> Any:
    for alias in _WIDGET_RUNTIME_FIELD_ALIASES[name]:
        if widget.get(alias) is not None:
            return widget[alias]
    return None


def _widget_dependency_pins(widget: Dict[str, Any]) -> Dict[str, Any]:
    pins = _widget_runtime_value(widget, "dependency_pins")
    return pins if isinstance(pins, dict) else {}


def _widget_declared_registry_values(widget: Dict[str, Any], field: str) -> List[Any]:
    """Every distinct registry ``version`` / ``checksum`` the widget declares."""
    declared = [widget.get(a) for a in _WIDGET_RUNTIME_FIELD_ALIASES[f"registry_{field}"]]
    registry_pin = _widget_dependency_pins(widget).get("registry")
    if isinstance(registry_pin, dict):
        declared.append(registry_pin.get(field))
    values: List[Any] = []
    for value in declared:
        if value is not None and value not in values:
            values.append(value)
    return values


def _widget_renderer_adapter(widget: Dict[str, Any]) -> Any:
    chart = widget.get("chartSpec")
    return _widget_runtime_value(widget, "renderer_adapter") or (
        chart.get("adapter") if isinstance(chart, dict) else None
    )


def _is_plugin_widget(widget: Dict[str, Any]) -> bool:
    return (
        _widget_renderer_adapter(widget) == "plugin"
        or _widget_runtime_value(widget, "render_mode") == "plugin"
        or widget.get("plugin") is not None
        or _widget_dependency_pins(widget).get("plugin") is not None
    )


def _is_vega_widget(widget: Dict[str, Any]) -> bool:
    return _widget_renderer_adapter(widget) == "vega_lite" or _widget_dependency_pins(widget).get("vega") is not None


def _resolve_widget_registry_version(widgets: List[Dict[str, Any]], fallback: Optional[str] = None) -> Any:
    """Declared pin first, then ``fallback``; else v4 for vega_lite/plugin widgets, v2 otherwise."""
    for widget in widgets:
        declared = _widget_declared_registry_values(widget, "version")
        if declared:
            return declared[0]
    if fallback:
        return fallback
    if any(_is_plugin_widget(w) or _is_vega_widget(w) for w in widgets):
        return _RUNTIME_ADAPTER_REGISTRY_VERSION
    return _DEFAULT_PROPOSAL_REGISTRY_VERSION


def _validate_widget_runtime_fields(
    widget: Dict[str, Any], entry: Dict[str, Any], *, checksum: str, path: str
) -> List[str]:
    """Fail closed on pin conflicts, unapproved plugins and unpinned Vega runtimes."""
    chart = widget.get("chartSpec")
    # Checked before the legacy early return: explicit chart version/adapter reach the dependency lock.
    errors: List[str] = []
    declared: List[Any] = []
    adapters = [widget[a] for a in _WIDGET_RUNTIME_FIELD_ALIASES["renderer_adapter"] if widget.get(a) is not None]
    if isinstance(chart, dict):
        if chart.get("adapter") is not None:
            adapters.append(chart["adapter"])
        declared = [chart[k] for k in ("spec_version", "version") if chart.get(k) is not None]
        if any(not isinstance(v, str) or v not in ("1.0", "2.0", "2.1") for v in declared):
            errors.append(f"{path}.chartSpec.spec_version is unsupported")
        elif len(set(declared)) > 1:
            errors.append(f"{path}.chartSpec.spec_version aliases disagree")
        chart_adapter = chart.get("adapter")
        known = entry.get("allowed_renderer_adapters") or ["echarts", "vega_lite", "plugin"]
        if chart_adapter is not None and (not isinstance(chart_adapter, str) or chart_adapter not in known):
            errors.append(f"{path}.chartSpec.adapter {chart_adapter!r} is not allowed")
    if any(value != adapters[0] for value in adapters[1:]):
        errors.append(f"{path}: renderer adapter declarations disagree")
    if not (_WIDGET_RUNTIME_FIELDS & set(widget)) and not _is_vega_widget(widget):
        return errors
    for name, aliases in _WIDGET_RUNTIME_FIELD_ALIASES.items():
        present = [widget[a] for a in aliases if widget.get(a) is not None]
        if any(value != present[0] for value in present[1:]):
            errors.append(f"{path}.{name} aliases disagree")
    if len(_widget_declared_registry_values(widget, "version")) > 1:
        errors.append(f"{path} declares conflicting registry versions")
    if any(value != checksum for value in _widget_declared_registry_values(widget, "checksum")):
        errors.append(f"{path}: registry checksum does not match the pinned release")
    if _widget_runtime_value(widget, "spec_version") not in (None, "2.0", "2.1", "2.2"):
        errors.append(f"{path}.spec_version is unsupported")

    raw_pins = _widget_runtime_value(widget, "dependency_pins")
    pins = _widget_dependency_pins(widget)
    if raw_pins is not None and not isinstance(raw_pins, dict):
        errors.append(f"{path}.dependency_pins must be an object")
    if set(pins) - {"registry", "vega", "plugin"}:
        errors.append(f"{path}.dependency_pins has unsupported fields")

    adapter = _widget_renderer_adapter(widget)
    if adapter is not None and adapter not in (entry.get("allowed_renderer_adapters") or []):
        errors.append(f"{path}: renderer adapter {adapter!r} is not allowed for this widget in the pinned registry")
    mode = _widget_runtime_value(widget, "render_mode")

    if _is_plugin_widget(widget):
        plugin = widget.get("plugin")
        if entry.get("renderer") != "plugin" or mode not in (None, "plugin") or adapter not in (None, "plugin"):
            errors.append(f"{path}: plugin rendering is not approved for this widget")
        errors.extend(f"{path}: {e['message']}" for e in _plugin_pin_errors(plugin, entry.get("plugin")))
        dep_plugin = pins.get("plugin")
        if dep_plugin is not None and (
            not isinstance(dep_plugin, dict)
            or not isinstance(plugin, dict)
            or dep_plugin != {k: v for k, v in plugin.items() if k != "config"}
        ):
            errors.append(f"{path}.dependency_pins.plugin must match plugin")
    elif mode is not None and mode != entry.get("renderer"):
        errors.append(f"{path}: render_mode {mode!r} does not match registry renderer {entry.get('renderer')!r}")

    if _is_vega_widget(widget):
        vega = pins.get("vega")
        if adapter != "vega_lite":
            errors.append(f"{path}: Vega pins require the explicit vega_lite renderer adapter")
        if not isinstance(vega, dict) or set(vega) != set(_VEGA_PIN_KEYS) or not all(
            isinstance(vega[k], str) and _EXACT_VERSION_RE.match(vega[k]) for k in _VEGA_PIN_KEYS
        ):
            errors.append(f"{path}: vega_lite widget requires exact vega pins")

    if any(v in ("2.0", "2.1") for v in declared):  # either spelling; a version-only 2.x chart fails the schema
        errors.extend(
            f"{path}.chartSpec: {e['message']}"
            for e in _validate_chart_spec_v2(chart, entry, version=next(v for v in declared if v in ("2.0", "2.1")))
        )
    return errors


def _to_registry_widget_spec(
    widget: Dict[str, Any], *, created_at: str, registry_version: str = _DEFAULT_PROPOSAL_REGISTRY_VERSION
) -> Dict[str, Any]:
    runtime = {
        name: _widget_runtime_value(widget, name)
        for name in ("registry_checksum", "dependency_pins", "render_mode", "renderer_adapter", "plugin")
    }
    declared_spec = _widget_runtime_value(widget, "spec_version")
    successor = declared_spec in ("2.1", "2.2")
    # Successor specs are validated exactly as submitted (a chartless builtin/plugin gets no dummy chart);
    # only legacy 2.0 projections default empty containers.
    containers = {
        target: widget.get(source) if successor else widget.get(source) or empty()
        for target, source, empty in (
            ("query", "query", dict), ("chart_spec", "chartSpec", dict), ("interactions", "interactions", list)
        )
        if not (successor and source == "chartSpec" and source not in widget)
    }
    return {
        **{name: value for name, value in runtime.items() if value is not None},
        # Preserve an explicitly declared WidgetSpec version (2.1 / 2.2); undeclared legacy
        # items stay 2.0 and are never silently relabelled.
        "spec_version": declared_spec if successor else "2.0",
        "widget_id": widget.get("id"),
        "widget_type": widget.get("widgetType"),
        "title": widget.get("title"),
        "description": widget.get("purpose"),
        "why_this_widget": widget.get("whyIncluded"),
        "data_source_id": widget.get("dataSource"),
        **containers,
        "sensitivity": widget.get("sensitivity"),
        "can_export": False,
        "registry_version": registry_version,
        "layout_constraints": {
            "min_w": (widget.get("minSize") or {}).get("width"),
            "min_h": (widget.get("minSize") or {}).get("height"),
            "max_w": (widget.get("maxSize") or {}).get("width"),
            "max_h": (widget.get("maxSize") or {}).get("height"),
        },
        "version": 1,
        "created_at": created_at,
    }


def _validate_size_object(value: Any, *, path: str) -> List[str]:
    if not isinstance(value, dict):
        return [f"{path} must be an object"]
    errors: List[str] = []
    for key in ("width", "height"):
        raw = value.get(key)
        if not isinstance(raw, int) or raw < 1:
            errors.append(f"{path}.{key} must be a positive integer")
    extra = set(value) - {"width", "height"}
    if extra:
        errors.append(f"{path} has unsupported fields: {sorted(extra)}")
    return errors


def _validate_placement(value: Any) -> List[str]:
    if not isinstance(value, dict):
        return ["placement must be an object"]
    errors: List[str] = []
    missing = [key for key in ("x", "y", "width", "height", "minWidth", "minHeight") if key not in value]
    if missing:
        errors.append(f"placement missing required fields: {missing}")
    for key in ("x", "y", "width", "height", "minWidth", "minHeight", "maxWidth", "maxHeight"):
        if key not in value:
            continue
        raw = value.get(key)
        minimum = 0 if key in {"x", "y"} else 1
        if not isinstance(raw, int) or raw < minimum:
            errors.append(f"placement.{key} must be an integer >= {minimum}")
    extra = set(value) - _PLACEMENT_ALLOWED_FIELDS
    if extra:
        errors.append(f"placement has unsupported fields: {sorted(extra)}")
    return errors


def _validate_widget(
    widget: Any,
    *,
    now: str,
    path: str = "widget",
    require_data_availability: bool = False,
    registry_version: Optional[str] = None,
) -> List[str]:
    """Validate against the widget's own registry pin, else ``registry_version``, else the inferred default."""
    if not isinstance(widget, dict):
        return [f"{path} must be an object"]
    errors: List[str] = []
    missing = [
        key for key in (
            "id",
            "widgetType",
            "title",
            "purpose",
            "whyIncluded",
            "dataSource",
            "query",
            "chartSpec",
            "interactions",
            "placement",
            "minSize",
            "maxSize",
            "sensitivity",
        )
        if key not in widget
    ]
    # 2.1/2.2 require a chart only in chart_spec render mode, which the versioned validator enforces.
    if "chartSpec" in missing and _widget_runtime_value(widget, "spec_version") in ("2.1", "2.2"):
        missing.remove("chartSpec")
    if require_data_availability and "dataAvailability" not in widget:
        missing.append("dataAvailability")
    if missing:
        errors.append(f"{path} missing required fields: {missing}")
    extra = set(widget) - _WIDGET_ALLOWED_FIELDS
    if extra:
        errors.append(f"{path} has unsupported fields: {sorted(extra)}")
    if any(isinstance(widget.get(key), str) and not widget.get(key).strip() for key in ("id", "widgetType", "title")):
        errors.append(f"{path}.id/widgetType/title must be non-empty")
    if "dataAvailability" in widget and widget.get("dataAvailability") not in _DATA_AVAILABILITY_VALUES:
        errors.append(f"{path}.dataAvailability must be one of {sorted(_DATA_AVAILABILITY_VALUES)}")
    errors.extend(_validate_placement(widget.get("placement")))
    errors.extend(_validate_size_object(widget.get("minSize"), path=f"{path}.minSize"))
    errors.extend(_validate_size_object(widget.get("maxSize"), path=f"{path}.maxSize"))

    interactions = widget.get("interactions")
    for interaction in interactions if isinstance(interactions, list) else []:
        kind = interaction.get("kind") if isinstance(interaction, dict) else None
        if kind in _FORBIDDEN_INTERACTIONS:
            errors.append(f"{path}.interactions contains forbidden interaction {kind!r}")

    registry_version = _resolve_widget_registry_version([widget], registry_version)
    try:
        pinned_entries, checksum = _load_pinned_widget_registry(registry_version)
    except (KeyError, TypeError):
        errors.append(f"{path}: unsupported registry_version {registry_version!r}")
        return errors

    widget_type = str(widget.get("widgetType") or "")
    entry = pinned_entries.get(widget_type)
    if entry is None:
        errors.append(f"{path}: Widget type '{widget_type}' not found in {registry_version}")
    else:
        errors.extend(_validate_widget_runtime_fields(widget, entry, checksum=checksum, path=path))
        release_state = str((entry.get("release") or {}).get("state") or "").strip().lower()
        if release_state == "revoked":
            errors.append(f"{path}: Widget type '{widget_type}' is revoked in {registry_version}")
        elif entry.get("status") != "active" or (release_state and release_state != "active"):
            errors.append(f"{path}: Widget type '{widget_type}' is not active in {registry_version}")
        entry_sensitivity = str(entry.get("sensitivity") or "")
        widget_sensitivity = str(widget.get("sensitivity") or "")
        if entry_sensitivity and (
            _SENSITIVITY_RANK.get(widget_sensitivity, -1) < _SENSITIVITY_RANK.get(entry_sensitivity, 0)
        ):
            errors.append(
                f"{path}: Widget sensitivity '{widget_sensitivity}' is lower than registry minimum '{entry_sensitivity}'"
            )

    registry_result = validate_widget_spec_any(
        _to_registry_widget_spec(widget, created_at=now, registry_version=registry_version)
    )
    if not registry_result["valid"]:
        errors.extend(f"{path}: {item['message']}" for item in registry_result["errors"])
    return errors


def _validate_view(
    view: Any,
    *,
    now: str,
    path: str = "view",
    require_data_availability: bool = False,
    registry_version: Optional[str] = None,
) -> List[str]:
    if not isinstance(view, dict):
        return [f"{path} must be an object"]
    errors: List[str] = []
    missing = [
        key for key in ("id", "title", "purpose", "order", "layoutTemplate", "widgets")
        if key not in view
    ]
    if require_data_availability and "dataAvailability" not in view:
        missing.append("dataAvailability")
    if missing:
        errors.append(f"{path} missing required fields: {missing}")
    extra = set(view) - _VIEW_ALLOWED_FIELDS
    if extra:
        errors.append(f"{path} has unsupported fields: {sorted(extra)}")
    if "order" in view and (not isinstance(view.get("order"), int) or view["order"] < 1):
        errors.append(f"{path}.order must be a positive integer")
    if "dataAvailability" in view and view.get("dataAvailability") not in _DATA_AVAILABILITY_VALUES:
        errors.append(f"{path}.dataAvailability must be one of {sorted(_DATA_AVAILABILITY_VALUES)}")
    widgets = view.get("widgets") or []
    if not isinstance(widgets, list):
        errors.append(f"{path}.widgets must be an array")
    else:
        for index, widget in enumerate(widgets):
            errors.extend(
                _validate_widget(
                    widget,
                    now=now,
                    path=f"{path}.widgets[{index}]",
                    require_data_availability=require_data_availability,
                    registry_version=registry_version,
                )
            )
        if "widgetCount" in view and view.get("widgetCount") != len(widgets):
            errors.append(f"{path}.widgetCount must equal widgets length")
    return errors


_WARNING_TEXT_TO_CODE = {
    "Some branch relationships and migration data use inferred confidence.": "inferred_confidence",
    "Restricted relationship graph data is shown as evidence-strength context only.": "restricted_relationship_context",
    "Event lead views state statistical association only.": "statistical_association_only",
    "Position data is scoped to the current trader and remains decision-support only.": "trader_scoped_decision_support",
}


def _normalize_view(view: Dict[str, Any]) -> Dict[str, Any]:
    normalized = copy.deepcopy(view)
    widgets = normalized.get("widgets") or []
    view_key = f"agora.tradingRoom.views.{normalized['id']}"
    normalized.setdefault("viewKind", normalized["id"])
    normalized.setdefault("titleKey", f"{view_key}.title")
    normalized.setdefault("purposeKey", f"{view_key}.purpose")
    normalized.setdefault("rationaleKey", f"{view_key}.rationale")

    warning_codes = []
    for index, warning in enumerate(normalized.get("warnings") or []):
        code = _WARNING_TEXT_TO_CODE.get(warning)
        if not code:
            code = f"{normalized['id']}.warning.{index + 1}"
        warning_codes.append(code)
    normalized.setdefault("warningCodes", warning_codes)
    if "dataAvailability" in normalized:
        normalized["dataAvailability"] = _normalize_data_availability_value(normalized["dataAvailability"])
    for widget in widgets:
        widget_key = f"agora.tradingRoom.widgets.{widget['id']}"
        widget.setdefault("titleKey", f"{widget_key}.title")
        widget.setdefault("purposeKey", f"{widget_key}.purpose")
        widget.setdefault("whyIncludedKey", f"{widget_key}.whyIncluded")
        _normalize_widget_data_availability(widget)
    normalized["widgetCount"] = len(widgets)
    normalized.setdefault("warnings", [])
    return normalized


def _workspace_data_freshness(
    *,
    store: TradingRoomStore,
    strategy_id: str,
    evidence_refs: List[str],
    reported: Dict[str, Any],
    tenant_id: str,
    user_id: str,
    workshop_store: Optional[Any] = None,
    assessed_at: str = "",
) -> Dict[str, Any]:
    """Combine caller source-health evidence with locally queryable surfaces.

    Every key in the result is assigned from local BFF truth, never from
    ``reported`` -- a caller cannot forge ``full``/``partial`` for any
    source. Sources this deployment has no local verification path for
    (workshop store unwired, or one of the nine source families the BFF
    does not query at all) are conservatively reported as ``missing``
    rather than trusting caller-supplied health.
    """
    resolved = copy.deepcopy(reported)
    events = store.list_decision_events(
        page_size=10_000, scope={"tenant_id": tenant_id, "user_id": user_id},
    ).get("items") or []
    strategy_events = [
        event
        for event in events
        if str((event.get("subject") or {}).get("strategy_id") or event.get("strategy_id") or "")
        == strategy_id
    ]
    resolved["agora.trading.events"] = {
        "wired": True,
        "rowCount": len(strategy_events),
        "reason": "scoped TradingRoomStore decision-event query",
    }
    has_ready_strategy = False
    verified_evidence_ref_ids: Optional[set] = None
    if workshop_store is not None and hasattr(workshop_store, "list_sessions"):
        verified_evidence_ref_ids = set()
        matched_sessions: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        # Page through every session in scope and collect every session that
        # matches this strategy_id -- a matching session may not be on the
        # first page, and the caller's own strategy may have more than one
        # session (e.g. an older non-ready session alongside a newer ready
        # one), so stopping at the first match found can hide a later ready
        # session behind an earlier non-ready one.
        for _ in range(1000):  # hard bound against a runaway/looping cursor
            try:
                page, cursor = workshop_store.list_sessions(
                    user_id=user_id,
                    tenant_id=tenant_id,
                    status=None,
                    cursor=cursor,
                    limit=100,
                )
            except Exception:
                page, cursor = [], None
            matched_sessions.extend(
                session
                for session in page
                if str(session.get("strategy_id") or "").strip() == strategy_id
            )
            if not cursor:
                break
        for matched_session in matched_sessions:
            workshop_id = str(matched_session.get("workshop_id") or "")
            if not workshop_id:
                continue
            readiness: Optional[Dict[str, Any]] = (
                workshop_store.get_latest_readiness_assessment(workshop_id)
                if hasattr(workshop_store, "get_latest_readiness_assessment")
                else None
            )
            if not isinstance(readiness, dict) and (
                hasattr(workshop_store, "list_events")
                and hasattr(workshop_store, "get_latest_completeness_snapshot")
            ):
                from ...strategy_workshop.readiness import build_readiness_assessment

                try:
                    readiness = build_readiness_assessment(
                        session=matched_session,
                        events=workshop_store.list_events(workshop_id),
                        snapshot=workshop_store.get_latest_completeness_snapshot(workshop_id),
                        assessed_at=assessed_at,
                        assessment_version=1,
                    )
                except Exception:
                    readiness = None
            if isinstance(readiness, dict) and _gate_state(readiness, "trading_room") == "ready":
                has_ready_strategy = True
                for ref in readiness.get("evidence_refs") or []:
                    if isinstance(ref, dict):
                        ref_id = str(ref.get("ref_id") or "").strip()
                        if ref_id:
                            verified_evidence_ref_ids.add(ref_id)
                break
    resolved["agora.strategy.summary"] = {
        "wired": workshop_store is not None,
        "rowCount": 1 if has_ready_strategy else 0,
        "reason": (
            "ready StrategySpec version (trading_room gate ready) used for workspace generation"
            if workshop_store is not None
            else "workshop store not wired in current BFF deployment; readiness cannot be verified"
        ),
    }
    if verified_evidence_ref_ids is None:
        # workshop_store isn't wired in this deployment at all -- there is no
        # local signal to cross-check evidence refs against, so this source
        # is conservatively unverified rather than trusting the
        # caller-supplied evidence_refs count (same posture as the nine
        # unwired sources below).
        resolved["agora.research.evidence_refs"] = {
            "wired": False,
            "rowCount": 0,
            "reason": "workshop store not wired in current BFF deployment; evidence refs cannot be verified",
        }
    else:
        verified_count = sum(
            1 for ref in evidence_refs if str(ref).strip() in verified_evidence_ref_ids
        )
        resolved["agora.research.evidence_refs"] = {
            "wired": True,
            "rowCount": verified_count,
            "reason": "workspace generation evidence refs verified against the scoped ready readiness assessment",
        }
    registry_entries, _checksum = _load_pinned_widget_registry()
    locally_verified_sources = {
        "agora.trading.events",
        "agora.strategy.summary",
        "agora.research.evidence_refs",
    }
    all_known_sources = {
        source
        for entry in registry_entries.values()
        for source in (entry.get("allowed_data_sources") or ())
        if source and source not in locally_verified_sources
    }
    for source in all_known_sources:
        # The BFF has no local query path for any of these sources today --
        # always report them as unverified/missing regardless of what the
        # caller claims, rather than trusting a caller-forged `wired`/
        # `rowCount` via setdefault.
        resolved[source] = {
            "wired": False,
            "rowCount": 0,
            "reason": f"source {source} is not wired in current BFF deployment",
        }
    return resolved


def _find_widget(workspace: Dict[str, Any], widget_id: str) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    for view in workspace.get("views") or []:
        for widget in view.get("widgets") or []:
            if widget.get("id") == widget_id:
                return view, widget
    return None, None


def _find_view(workspace: Dict[str, Any], view_id: str) -> Optional[Dict[str, Any]]:
    for view in workspace.get("views") or []:
        if view.get("id") == view_id:
            return view
    return None


def _extract_strategy_version(body: Dict[str, Any]) -> str:
    return str(
        body.get("strategyVersion")
        or body.get("strategy_version")
        or body.get("strategy_version_id")
        or ""
    ).strip()


def _build_strategy_lens_views(
    lens_id: str,
    strategy_id: str,
    strategy_version: str,
    *,
    registry_version: str = _DEFAULT_PROPOSAL_REGISTRY_VERSION,
) -> List[Dict[str, Any]]:
    registry_entries, _checksum = _load_pinned_widget_registry(registry_version)
    lens = get_strategy_lens(lens_id)
    views = build_views_from_lens(
        lens,
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        widget_registry=registry_entries,
    )
    return [_normalize_view(view) for view in views]


def _build_winner_branch_views(strategy_id: str, strategy_version: str) -> List[Dict[str, Any]]:
    """Backward-compatible wrapper delegating to the common strategy-lens factory."""
    return _build_strategy_lens_views(DEFAULT_STRATEGY_LENS, strategy_id, strategy_version)


def _generate_workspace_proposal(
    *,
    strategy_id: str,
    strategy_version: str,
    proposal_id: str,
    now: str,
    personalization_hints: Dict[str, Any],
    evidence_refs: List[str],
    data_freshness: Dict[str, Any],
    trading_room_ready: bool,
    strategy_lens: Optional[str] = None,
    installed_template: Optional[Any] = None,
    allowed_data_sources: Optional[List[str]] = None,
    recipient_bindings: Optional[Dict[str, Any]] = None,
    registry_version: str = _DEFAULT_PROPOSAL_REGISTRY_VERSION,
    registry_checksum: Optional[str] = None,
    supported_renderers: Optional[List[str]] = None,
    renderer_fallbacks: Optional[Dict[str, Dict[str, Any]]] = None,
) -> WorkspaceGenerationResult:
    try:
        registry_entries, canonical_checksum = _load_pinned_widget_registry(registry_version)
    except KeyError:
        msg = f"unsupported registry_version {registry_version!r}"
        return WorkspaceGenerationResult(
            status="blocked",
            proposal=None,
            blocking_reasons=[msg],
            validation_errors=[msg],
            evidence_refs=list(evidence_refs or ()),
            data_freshness=dict(data_freshness or {}),
            registry_version=registry_version,
            registry_checksum=registry_checksum,
            resolution_states=[{
                "path": "registry",
                "state": "incompatible_registry",
                "reason": msg,
            }],
        )

    if registry_checksum is not None and str(registry_checksum).strip() != canonical_checksum:
        msg = (
            f"registry_checksum mismatch for {registry_version}: "
            f"expected pinned checksum {canonical_checksum}"
        )
        return WorkspaceGenerationResult(
            status="blocked",
            proposal=None,
            blocking_reasons=[msg],
            validation_errors=[msg],
            evidence_refs=list(evidence_refs or ()),
            data_freshness=dict(data_freshness or {}),
            registry_version=registry_version,
            registry_checksum=canonical_checksum,
            resolution_states=[{
                "path": "registry",
                "state": "incompatible_registry",
                "reason": msg,
            }],
        )

    result = generate_trading_room_workspace_proposal(
        WorkspaceGenerationInput(
            strategy_id=strategy_id,
            strategy_version=strategy_version,
            proposal_id=proposal_id,
            generated_at=now,
            personalization_hints=personalization_hints,
            evidence_refs=evidence_refs,
            data_freshness=data_freshness,
            trading_room_ready=trading_room_ready,
            strategy_lens=strategy_lens,
            installed_template=installed_template,
            allowed_data_sources=allowed_data_sources,
            recipient_bindings=recipient_bindings or {},
            registry_version=registry_version,
            registry_checksum=canonical_checksum,
        ),
        view_factory=None,
        widget_registry=registry_entries,
        validate_widget=lambda widget: _validate_widget(
            widget,
            now=now,
            registry_version=registry_version,
        ),
        registry_version=registry_version,
        registry_checksum=canonical_checksum,
        supported_renderers=supported_renderers,
        renderer_fallbacks=renderer_fallbacks,
    )
    if result.status == "completed" and isinstance(result.proposal, dict):
        _ensure_proposal_first_view_position_action_queue(
            result.proposal,
            strategy_id=strategy_id,
            strategy_version=strategy_version,
            now=now,
            data_freshness=data_freshness,
            allowed_data_sources=allowed_data_sources,
            registry_version=registry_version,
        )
    return result


def _aggregate_data_availability(statuses: List[str]) -> str:
    if not statuses:
        return "missing"
    unique = set(statuses)
    if unique == {"full"}:
        return "full"
    if unique == {"missing"}:
        return "missing"
    return "partial"


def _freshness_status_for_source(data_source: str, data_freshness: Dict[str, Any]) -> tuple[str, str, str]:
    info = data_freshness.get(data_source)
    if isinstance(info, dict):
        if info.get("wired") is False:
            return (
                "missing",
                "source_not_wired",
                str(info.get("reason") or f"source {data_source} is not wired in current BFF deployment"),
            )
        if info.get("wired") is True:
            row_count = info.get("rowCount")
            if isinstance(row_count, int) and row_count > 0:
                return (
                    "full",
                    "source_ready",
                    str(info.get("reason") or f"source {data_source} has live rows"),
                )
            return (
                "partial",
                "source_empty",
                str(info.get("reason") or f"source {data_source} is wired with zero rows"),
            )
    return (
        "missing",
        "source_unverified",
        f"source {data_source} availability was not verified",
    )


def _ensure_proposal_first_view_position_action_queue(
    proposal: Dict[str, Any],
    *,
    strategy_id: str,
    strategy_version: str,
    now: str,
    data_freshness: Dict[str, Any],
    allowed_data_sources: Optional[List[str]],
    registry_version: str,
) -> None:
    """Ensure every completed strategy workspace proposal includes one visible
    position_action_queue widget in its first view."""
    views = proposal.get("views") or []
    if not isinstance(views, list) or not views or not isinstance(views[0], dict):
        return
    first_view = views[0]
    first_widgets = first_view.get("widgets") or []
    if any(
        isinstance(w, dict) and w.get("widgetType") == POSITION_ACTION_QUEUE_WIDGET_TYPE
        for w in first_widgets
    ):
        return

    chosen_source = "agora.positions.summary"
    if allowed_data_sources is not None:
        allowed_set = {str(s).strip() for s in allowed_data_sources if str(s).strip()}
        if "agora.positions.summary" in allowed_set:
            chosen_source = "agora.positions.summary"
        elif "agora.trading.events" in allowed_set:
            chosen_source = "agora.trading.events"
        else:
            return

    da = proposal.get("dataAvailability") if isinstance(proposal.get("dataAvailability"), dict) else None
    sources_list = da.get("sources") if isinstance(da, dict) and isinstance(da.get("sources"), list) else []
    source_statuses = {
        str(row.get("dataSource") or ""): str(row.get("status") or "missing")
        for row in sources_list
        if isinstance(row, dict)
    }
    if chosen_source in source_statuses:
        widget_availability = source_statuses[chosen_source]
    else:
        widget_availability, reason_code, reason = _freshness_status_for_source(chosen_source, data_freshness)
        if da is not None:
            sources_list.append({
                "dataSource": chosen_source,
                "status": widget_availability,
                "reasonCode": reason_code,
                "reason": reason,
            })
            da["status"] = _aggregate_data_availability([
                str(row.get("status") or "missing")
                for row in sources_list
                if isinstance(row, dict)
            ])

    wid = _unique_widget_id(views, OVERVIEW_POSITION_ACTION_QUEUE_WIDGET_ID)
    widget = _build_position_action_queue_widget(
        wid=wid,
        placement=_next_widget_placement(first_view, width=12, height=4),
        data_source=chosen_source,
        data_availability=widget_availability,
        query_filters={"strategyId": strategy_id, "strategyVersion": strategy_version},
        registry_version=registry_version,
    )
    errors = _validate_widget(
        widget,
        now=now,
        require_data_availability=True,
        registry_version=registry_version,
    )
    if errors:
        return
    if not isinstance(first_view.get("widgets"), list):
        first_view["widgets"] = []
    first_view["widgets"].append(widget)
    first_view["widgetCount"] = len(first_view["widgets"])
    first_view["dataAvailability"] = _aggregate_data_availability([
        str(w.get("dataAvailability") or "missing")
        for w in first_view["widgets"]
        if isinstance(w, dict)
    ])


# Alias WorkspaceCompiler per AGORA-TRADING-AUTH-20260813 acceptance criteria
WorkspaceCompiler = _generate_workspace_proposal


def _workspace_from_proposal(
    *,
    proposal: Dict[str, Any],
    workspace_id: str,
    user_id: str,
    now: str,
) -> Dict[str, Any]:
    views = copy.deepcopy(proposal["views"])
    return {
        "id": workspace_id,
        "userId": user_id,
        "strategyId": proposal["strategyId"],
        "strategyVersion": proposal["strategyVersion"],
        "dashboardVersion": 1,
        "activeViewId": views[0]["id"],
        "views": views,
        "status": "active",
        "generatedBy": "trading_servant",
        "createdAt": now,
        "updatedAt": now,
    }


def _touch_workspace(workspace: Dict[str, Any], *, now: str, generated_by: str = "user_modified") -> Dict[str, Any]:
    touched = copy.deepcopy(workspace)
    touched["dashboardVersion"] = int(touched.get("dashboardVersion") or 0) + 1
    touched["generatedBy"] = generated_by
    touched["status"] = "active"
    touched["updatedAt"] = now
    for view in touched.get("views") or []:
        view["widgetCount"] = len(view.get("widgets") or [])
    return touched


def _apply_workspace_layout_ops(
    workspace: Dict[str, Any],
    operations: List[Dict[str, Any]],
    *,
    now: str,
) -> tuple[Optional[Dict[str, Any]], List[str]]:
    updated = copy.deepcopy(workspace)
    errors: List[str] = []

    for index, op in enumerate(operations):
        if not isinstance(op, dict):
            errors.append(f"operations[{index}] must be an object")
            continue
        op_name = str(op.get("kind") or op.get("op") or "").strip()
        widget_id = str(op.get("widgetId") or op.get("widget_id") or "").strip()
        payload = op.get("payload") or {}
        if not isinstance(payload, dict):
            errors.append(f"operations[{index}].payload must be an object")
            continue
        if op_name not in _LAYOUT_OPS:
            errors.append(f"operations[{index}] has unsupported kind {op_name!r}")
            continue
        if op_name != "add_registered_widget" and not widget_id:
            errors.append(f"operations[{index}].widgetId is required")
            continue

        _view, widget = _find_widget(updated, widget_id) if widget_id else (None, None)
        if op_name in {"move_widget", "resize_widget", "remove_widget", "replace_chart_spec", "update_widget_query"}:
            if widget is None:
                errors.append(f"operations[{index}] references unknown widget {widget_id!r}")
                continue

        if op_name == "move_widget":
            placement = widget.setdefault("placement", {})
            if "x" in payload:
                placement["x"] = payload["x"]
            if "y" in payload:
                placement["y"] = payload["y"]

        elif op_name == "resize_widget":
            placement = widget.setdefault("placement", {})
            if "width" in payload:
                placement["width"] = payload["width"]
            if "height" in payload:
                placement["height"] = payload["height"]
            if "w" in payload:
                placement["width"] = payload["w"]
            if "h" in payload:
                placement["height"] = payload["h"]

        elif op_name == "remove_widget":
            widget["visible"] = False

        elif op_name == "add_registered_widget":
            restore_id = str(payload.get("widgetId") or payload.get("widget_id") or "").strip()
            if restore_id:
                _restore_view, restore_widget = _find_widget(updated, restore_id)
                if restore_widget is None:
                    errors.append(f"operations[{index}] references unknown restorable widget {restore_id!r}")
                    continue
                restore_widget["visible"] = True
                continue

            view_id = str(payload.get("viewId") or payload.get("view_id") or "").strip()
            widget_spec = payload.get("widgetSpec") or payload.get("widget_spec") or {}
            target_view = _find_view(updated, view_id)
            if target_view is None:
                errors.append(f"operations[{index}] references unknown view {view_id!r}")
                continue
            if not isinstance(widget_spec, dict):
                errors.append(f"operations[{index}].payload.widgetSpec must be an object")
                continue
            _normalize_widget_data_availability(widget_spec)
            widget_errors = _validate_widget(
                widget_spec,
                now=now,
                path=f"operations[{index}].payload.widgetSpec",
                require_data_availability=True,
            )
            if widget_errors:
                errors.extend(widget_errors)
                continue
            target_view.setdefault("widgets", []).append(widget_spec)

        elif op_name == "replace_chart_spec":
            widget["chartSpec"] = payload.get("chartSpec") or payload.get("chart_spec") or {}

        elif op_name == "update_widget_query":
            widget["query"] = payload.get("query") or {}

    if errors:
        return None, errors

    for view in updated.get("views") or []:
        view["widgetCount"] = len(view.get("widgets") or [])

    validation_errors: List[str] = []
    for view_index, view in enumerate(updated.get("views") or []):
        validation_errors.extend(_validate_view(view, now=now, path=f"views[{view_index}]"))
    if validation_errors:
        return None, validation_errors

    return _touch_workspace(updated, now=now), []




# ---------------------------------------------------------------------------
# Trading Room Route Context
# ---------------------------------------------------------------------------

class StoreWorkspacePreviewPort:
    """Narrow Workspace preview/read port for LibraryService (no direct TradingRoomStore coupling)."""

    def __init__(self, *, service: Any, store: Any) -> None:
        self._service = service
        self._store = store

    def load_workspace_for_identity(self, workspace_id: str, identity: Any) -> Dict[str, Any]:
        workspace, _scope = self._service.load_workspace_for_identity(workspace_id=workspace_id, identity=identity)
        return workspace

    def get_preview(self, preview_id: str) -> Optional[Dict[str, Any]]:
        return self._store.get_library_preview(preview_id)

    def put_preview(
        self,
        row: Dict[str, Any],
        *,
        now: str,
        workspace: Optional[Dict[str, Any]] = None,
        proposal_views: Optional[List[Dict[str, Any]]] = None,
        registry_version: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self._store.put_library_preview(
            row, now=now, workspace=workspace, proposal_views=proposal_views, registry_version=registry_version
        )

    def update_preview_status(self, preview_id: str, status: str) -> None:
        self._store.update_library_preview_status(preview_id, status)

    def prune_previews(self, now: str, *, tenant_id: Optional[str] = None) -> tuple[int, List[str]]:
        return self._store.prune_library_previews(now, tenant_id=tenant_id)


@dataclass
class TradingRoomRouteContext:
    extract_identity: Callable[..., Any]
    require_read_role: Callable[..., None]
    bff_error: Callable[..., HTTPException]
    utc_now: Callable[[], str]
    require_write_role: Optional[Callable[..., None]] = None
    service: Optional[Any] = None
    workshop_store: Optional[Any] = None

    def __init__(
        self,
        *,
        extract_identity: Callable[..., Any],
        require_read_role: Callable[..., None],
        bff_error: Callable[..., HTTPException],
        utc_now: Callable[[], str],
        service: Optional[Any] = None,
        require_write_role: Optional[Callable[..., None]] = None,
        workshop_store: Optional[Any] = None,
        trading_room_store: Optional[Any] = None,
        library_repository: Optional[Any] = None,
        workspace_revision_port: Optional[Any] = None,
        uow_factory: Optional[Callable[[], Any]] = None,
        workspace_preview_port: Optional[Any] = None,
        **kwargs: Any,
    ):
        self.extract_identity = extract_identity
        self.require_read_role = require_read_role
        self.bff_error = bff_error
        self.utc_now = utc_now
        self.require_write_role = require_write_role
        self.workshop_store = workshop_store
        if service is not None:
            self.service = service
        else:
            from ..service import TradingRoomService
            resolved_store = trading_room_store or kwargs.get("store")
            self.service = TradingRoomService(
                store=resolved_store,
                workshop_store=workshop_store,
                utc_now=utc_now,
                bff_error=bff_error,
                decision_lock_owner=kwargs.get("decision_lock_owner"),
                attribution_client_factory=kwargs.get("attribution_client_factory"),
                imitation_candidate_reader=kwargs.get("imitation_candidate_reader"),
            )
        from ..library_repository import MemoryLibraryRepository, PostgresLibraryRepository
        from ..transaction import postgres_transaction
        from ..workspace_revision_port import StoreWorkspaceRevisionPort

        backing_store = self.service.store
        if library_repository is not None:
            self.library_repository = library_repository
        elif getattr(backing_store, "schema", None) and getattr(backing_store, "_connect", None):
            self.library_repository = PostgresLibraryRepository(
                backing_store.schema, connect=backing_store._connect
            )
        else:
            self.library_repository = MemoryLibraryRepository(backing_store)

        self.workspace_revision_port = (
            workspace_revision_port
            if workspace_revision_port is not None
            else StoreWorkspaceRevisionPort(backing_store)
        )
        if uow_factory is not None:
            self.uow_factory = uow_factory
        elif getattr(backing_store, "schema", None) and getattr(backing_store, "_connect", None):
            self.uow_factory = lambda _c=backing_store._connect: postgres_transaction(_c)
        else:
            self.uow_factory = backing_store.transaction

        self.workspace_preview_port = (
            workspace_preview_port
            if workspace_preview_port is not None
            else StoreWorkspacePreviewPort(service=self.service, store=backing_store)
        )

    def _check_write_auth(self, identity: Any) -> None:
        if self.require_write_role is not None:
            self.require_write_role(identity)

    def _meta(
        self,
        capability: str = "agora.trading.v1",
        *,
        snapshot_at: Optional[str] = None,
        **extra: Any,
    ) -> Dict[str, Any]:
        meta = {"snapshot_at": snapshot_at or self.utc_now(), "capability": capability}
        meta.update({key: value for key, value in extra.items() if value is not None})
        return meta

    def _error_code_enum(self) -> Any:
        return self.service._error_code_enum()

    def _require_idempotency_key(self, key: Optional[str]) -> str:
        clean = str(key or "").strip()
        if clean:
            return clean
        ErrorCode = self._error_code_enum()
        raise self.bff_error(
            400,
            ErrorCode.VALIDATION_FAILED,
            "Idempotency-Key header is required",
            "missing_idempotency_key",
            suggestion="Supply a UUID v4 in the Idempotency-Key request header",
        )

    def _require_x_request_id(self, key: Optional[str]) -> str:
        clean = str(key or "").strip()
        if clean:
            return clean
        ErrorCode = self._error_code_enum()
        raise self.bff_error(
            400,
            ErrorCode.VALIDATION_FAILED,
            "X-Request-Id header is required",
            "missing_x_request_id",
            suggestion="Supply a stable request identifier in X-Request-Id",
        )

    def _require_if_match(self, header: Optional[str]) -> str:
        clean = str(header or "").strip()
        if clean:
            return clean
        ErrorCode = self._error_code_enum()
        raise self.bff_error(
            428,
            ErrorCode.PRECONDITION_FAILED,
            "If-Match header is required",
            "missing_if_match",
            suggestion="GET the intent or event first and supply the returned ETag in If-Match",
        )

    def _idempotency_scope(self, identity: Any, endpoint: str) -> str:
        scope = _workspace_scope(identity)
        return f"{scope['tenant_id']}:{scope['user_id'] or 'unknown'}:{endpoint}"


    def _validation_failed(self, errors: List[str], *, status_code: int = 422) -> None:
        self.service.validation_failed(errors, status_code=status_code)

    def _raise_workspace_forbidden(self, resource: str, resource_id: str) -> None:
        self.service.raise_workspace_forbidden(resource, resource_id)

    def _load_proposal_for_identity(
        self,
        *,
        strategy_id: str,
        proposal_id: str,
        identity: Dict[str, Any],
    ) -> tuple[Dict[str, Any], Dict[str, str]]:
        return self.service.load_proposal_for_identity(
            strategy_id=strategy_id,
            proposal_id=proposal_id,
            identity=identity,
        )

    def _load_workspace_for_identity(
        self,
        *,
        workspace_id: str,
        identity: Dict[str, Any],
    ) -> tuple[Dict[str, Any], Dict[str, str]]:
        return self.service.load_workspace_for_identity(
            workspace_id=workspace_id,
            identity=identity,
        )

    def _load_revision_proposal_for_identity(
        self,
        *,
        proposal_id: str,
        identity: Dict[str, Any],
    ) -> tuple[Dict[str, Any], Dict[str, str]]:
        return self.service.load_revision_proposal_for_identity(
            proposal_id=proposal_id,
            identity=identity,
        )

    def _require_workspace_etag(self, if_match: Optional[str], workspace: Dict[str, Any]) -> str:
        return self.service.require_workspace_etag(if_match, workspace)

    def _persist_workspace_with_version(
        self,
        workspace: Dict[str, Any],
        *,
        scope: Dict[str, str],
        change_summary: str,
        generated_by: Optional[str] = None,
        changed_by: Optional[str] = None,
        reason: Optional[str] = None,
        affected_views: Optional[List[str]] = None,
        affected_widgets: Optional[List[str]] = None,
        effect_evaluation: Optional[str] = None,
        source_revision_proposal_id: Optional[str] = None,
        rollback_of_version_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.service.persist_workspace_with_version(
            workspace,
            scope=scope,
            change_summary=change_summary,
            generated_by=generated_by,
            changed_by=changed_by,
            reason=reason,
            affected_views=affected_views,
            affected_widgets=affected_widgets,
            effect_evaluation=effect_evaluation,
            source_revision_proposal_id=source_revision_proposal_id,
            rollback_of_version_id=rollback_of_version_id,
        )

    def _affected_widgets_from_operations(self, operations: List[Dict[str, Any]]) -> List[str]:
        return self.service.affected_widgets_from_operations(operations)

    def _handoff_stage_rule(self, stage: str) -> Dict[str, str]:
        return self.service._handoff_stage_rule(stage)

    def _intent_type_for_action(self, action: str) -> str:
        return self.service._intent_type_for_action(action)

    def _direction_for_action(self, action: str, modifications: Dict[str, Any]) -> str:
        return self.service._direction_for_action(action, modifications)

    def _rationale_text(self, event: Dict[str, Any], fallback: Optional[str]) -> Optional[str]:
        return self.service._rationale_text(event, fallback)

    def _intent_from_decision(self, **kwargs: Any) -> Dict[str, Any]:
        return self.service._intent_from_decision(**kwargs)

    # Public aliases for callers
    check_write_auth = _check_write_auth
    meta = _meta
    error_code_enum = _error_code_enum
    require_idempotency_key = _require_idempotency_key
    require_x_request_id = _require_x_request_id
    require_if_match = _require_if_match
    idempotency_scope = _idempotency_scope
    validation_failed = _validation_failed
    raise_workspace_forbidden = _raise_workspace_forbidden
    load_proposal_for_identity = _load_proposal_for_identity
    load_workspace_for_identity = _load_workspace_for_identity
    load_revision_proposal_for_identity = _load_revision_proposal_for_identity
    require_workspace_etag = _require_workspace_etag
    persist_workspace_with_version = _persist_workspace_with_version
    affected_widgets_from_operations = _affected_widgets_from_operations
    handoff_stage_rule = _handoff_stage_rule
    intent_type_for_action = _intent_type_for_action
    direction_for_action = _direction_for_action
    rationale_text = _rationale_text
    intent_from_decision = _intent_from_decision

