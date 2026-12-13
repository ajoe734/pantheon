"""Declarative strategy-lens configurations and installed-template view factory.

Replaces Winner-Branch-only view builders with a single configuration-driven
factory seam shared by the OpenClaw trading_room_workspace skill and the Agora
Trading Room BFF proposal bridge. No separate Workspace Compiler service or
parallel proposal store is introduced.
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence


DEFAULT_STRATEGY_LENS = "winner_branch"

DEFAULT_WARNING_TEXT_TO_CODE: Mapping[str, str] = {
    "Some branch relationships and migration data use inferred confidence.": "inferred_confidence",
    "Restricted relationship graph data is shown as evidence-strength context only.": "restricted_relationship_context",
    "Event lead views state statistical association only.": "statistical_association_only",
    "Position data is scoped to the current trader and remains decision-support only.": "trader_scoped_decision_support",
}

UNPINNED_VERSION_TOKENS = frozenset({"latest", "*", "any", "next", "canary"})
_UNPINNED_PREFIXES = ("^", "~", ">=", "<=", ">", "<")

_SLOT_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_.-]{0,63}$")

_FORBIDDEN_TEMPLATE_AUTHORITY_KEYS = frozenset({
    "tenant_id",
    "tenantid",
    "user_id",
    "userid",
    "account_id",
    "accountid",
    "broker_id",
    "brokerid",
    "client_account",
    "clientaccount",
    "authorization",
    "api_key",
    "apikey",
    "secret",
    "token",
    "access_token",
    "accesstoken",
    "cookie",
    "password",
    "dsn",
    "role",
    "roles",
    "authority",
    "grant",
    "grants",
    "permissions",
    "scope",
    "actor",
    "principal",
    "session_id",
    "sessionid",
    "rows",
    "records",
    "series_data",
    "seriesdata",
})

_ALLOWED_BINDING_QUERY_KEYS = frozenset({"window", "limit", "sort"})


@dataclass(frozen=True)
class WidgetTemplateConfig:
    widget_id: str
    widget_type: str
    title: str
    purpose: str
    why_included: str
    data_source: str
    chart_kind: str
    placement: tuple[int, int, int, int]
    interactions: tuple[str, ...]
    click_kind: str = "request_widget_revision"
    limit: int | None = None
    window: str = "20d"
    extra_filters: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ViewTemplateConfig:
    view_id: str
    title: str
    purpose: str
    order: int
    layout_template: str
    thumbnail_ref: str
    rationale: str
    warnings: tuple[str, ...] = ()
    widgets: tuple[WidgetTemplateConfig, ...] = ()


@dataclass(frozen=True)
class StrategyLensConfig:
    lens_id: str
    title: str
    rationale_key: str
    rationale: str
    views: tuple[ViewTemplateConfig, ...]
    warning_codes: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def required_view_ids(self) -> tuple[str, ...]:
        return tuple(view.view_id for view in self.views)


@dataclass(frozen=True)
class InstalledWorkspaceTemplateInput:
    """Installed Workspace Template Library version entering the proposal flow."""

    template_id: str
    release_id: str
    release_version: str
    views: tuple[Mapping[str, Any], ...]
    title: str = ""
    rationale: str = ""
    rationale_key: str = "agora.tradingRoom.proposal.template.rationale"
    registry_version: str = "widget_registry.v2"
    registry_checksum: str | None = None
    publication_state: str = "published"
    acknowledge_deprecation: bool = False
    dependency_lock: Mapping[str, Any] | None = None
    parameter_slots: Mapping[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    warning_codes: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "InstalledWorkspaceTemplateInput":
        views_raw = raw.get("views")
        views_tuple = tuple(views_raw) if isinstance(views_raw, Sequence) and not isinstance(views_raw, (str, bytes)) else ()
        warnings_raw = raw.get("warnings") or ()
        warning_codes_raw = raw.get("warningCodes", raw.get("warning_codes")) or ()
        dep_lock = raw.get("dependencyLock", raw.get("dependency_lock"))
        param_slots = raw.get("parameterSlots", raw.get("parameter_slots")) or {}
        return cls(
            template_id=str(raw.get("templateId", raw.get("template_id", raw.get("assetId", raw.get("asset_id", "")))) or "").strip(),
            release_id=str(raw.get("releaseId", raw.get("release_id", "")) or "").strip(),
            release_version=str(raw.get("releaseVersion", raw.get("release_version", "")) or "").strip(),
            views=views_tuple,
            title=str(raw.get("title") or "").strip(),
            rationale=str(raw.get("rationale") or "").strip(),
            rationale_key=str(
                raw.get("rationaleKey", raw.get("rationale_key"))
                or "agora.tradingRoom.proposal.template.rationale"
            ).strip(),
            registry_version=str(
                raw.get("registryVersion", raw.get("registry_version"))
                or "widget_registry.v2"
            ).strip(),
            registry_checksum=(
                str(raw.get("registryChecksum", raw.get("registry_checksum"))).strip()
                if raw.get("registryChecksum", raw.get("registry_checksum")) is not None
                else None
            ),
            publication_state=str(
                raw.get("publicationState", raw.get("publication_state")) or "published"
            ).strip().lower(),
            acknowledge_deprecation=bool(
                raw.get("acknowledgeDeprecation", raw.get("acknowledge_deprecation", False))
            ),
            dependency_lock=dict(dep_lock) if isinstance(dep_lock, Mapping) else None,
            parameter_slots=dict(param_slots) if isinstance(param_slots, Mapping) else {},
            warnings=tuple(str(w) for w in warnings_raw if str(w).strip()),
            warning_codes=tuple(str(c) for c in warning_codes_raw if str(c).strip()),
        )

    def ref(self) -> dict[str, Any]:
        return {
            "templateId": self.template_id,
            "releaseId": self.release_id,
            "releaseVersion": self.release_version,
            "registryVersion": self.registry_version,
            "registryChecksum": self.registry_checksum,
            "publicationState": self.publication_state,
        }


def is_pinned_version(value: Any) -> bool:
    """Return True iff value is a concrete pinned version identifier (never latest/range)."""
    if not isinstance(value, str):
        return False
    token = value.strip()
    if not token:
        return False
    low = token.lower()
    if low in UNPINNED_VERSION_TOKENS:
        return False
    if any(low.startswith(prefix) for prefix in _UNPINNED_PREFIXES):
        return False
    if "*" in low or "||" in low or " " in low:
        return False
    return True


def build_chart_spec_v1(kind: str, *, click_kind: str = "request_widget_revision") -> dict[str, Any]:
    encodings_by_kind: dict[str, dict[str, dict[str, str]]] = {
        "area": {
            "x": {"field": "trade_date", "type": "temporal"},
            "y": {"field": "value", "type": "quantitative"},
        },
        "bar": {
            "x": {"field": "label", "type": "nominal"},
            "y": {"field": "value", "type": "quantitative"},
        },
        "candlestick": {
            "time": {"field": "trade_date", "type": "temporal"},
            "open": {"field": "open", "type": "quantitative"},
            "high": {"field": "high", "type": "quantitative"},
            "low": {"field": "low", "type": "quantitative"},
            "close": {"field": "close", "type": "quantitative"},
            "volume": {"field": "volume", "type": "quantitative"},
        },
        "gauge": {
            "label": {"field": "metric", "type": "nominal"},
            "value": {"field": "value", "type": "quantitative"},
        },
        "heatmap": {
            "row": {"field": "branch_cluster", "type": "nominal"},
            "column": {"field": "trade_date", "type": "temporal"},
            "value": {"field": "net_flow", "type": "quantitative"},
        },
        "line": {
            "x": {"field": "trade_date", "type": "temporal"},
            "y": {"field": "value", "type": "quantitative"},
        },
        "metric": {
            "label": {"field": "metric", "type": "nominal"},
            "value": {"field": "value", "type": "quantitative"},
        },
        "network": {
            "source": {"field": "source", "type": "nominal"},
            "target": {"field": "target", "type": "nominal"},
            "value": {"field": "weight", "type": "quantitative"},
        },
        "sankey": {
            "source": {"field": "source", "type": "nominal"},
            "target": {"field": "target", "type": "nominal"},
            "value": {"field": "flow", "type": "quantitative"},
        },
        "scatter": {
            "x": {"field": "probability", "type": "quantitative"},
            "y": {"field": "expected_value", "type": "quantitative"},
            "size": {"field": "liquidity", "type": "quantitative"},
            "color": {"field": "confidence", "type": "quantitative"},
        },
        "stacked_bar": {
            "x": {"field": "label", "type": "nominal"},
            "y": {"field": "value", "type": "quantitative"},
            "color": {"field": "category", "type": "nominal"},
        },
        "table": {},
        "timeline": {
            "time": {"field": "event_time", "type": "temporal"},
            "label": {"field": "event_label", "type": "nominal"},
        },
    }
    return {
        "spec_version": "1.0",
        "kind": kind,
        "encodings": copy.deepcopy(encodings_by_kind.get(kind, {})),
        "transforms": [],
        "tooltip_fields": [],
        "thresholds": [],
        "click_action": {"kind": click_kind},
        "options": {},
    }


def build_placement(x: int, y: int, width: int, height: int) -> dict[str, int]:
    return {
        "x": x,
        "y": y,
        "width": width,
        "height": height,
        "minWidth": min(width, 3),
        "minHeight": min(height, 2),
        "maxWidth": 12,
        "maxHeight": 8,
    }


def normalize_generated_view(view: Mapping[str, Any]) -> dict[str, Any]:
    """Attach stable Agora i18n keys, warning codes, and widget counts."""
    normalized = copy.deepcopy(dict(view))
    widgets = normalized.get("widgets") or []
    view_id = str(normalized.get("id") or "")
    view_key = f"agora.tradingRoom.views.{view_id}"
    normalized.setdefault("viewKind", view_id)
    normalized.setdefault("titleKey", f"{view_key}.title")
    normalized.setdefault("purposeKey", f"{view_key}.purpose")
    normalized.setdefault("rationaleKey", f"{view_key}.rationale")

    warning_codes: list[str] = []
    for index, warning in enumerate(normalized.get("warnings") or []):
        code = DEFAULT_WARNING_TEXT_TO_CODE.get(str(warning))
        if not code:
            code = f"{view_id}.warning.{index + 1}"
        warning_codes.append(code)
    normalized.setdefault("warningCodes", warning_codes)
    for widget in widgets:
        if not isinstance(widget, dict):
            continue
        widget_id = str(widget.get("id") or "")
        widget_key = f"agora.tradingRoom.widgets.{widget_id}"
        widget.setdefault("titleKey", f"{widget_key}.title")
        widget.setdefault("purposeKey", f"{widget_key}.purpose")
        widget.setdefault("whyIncludedKey", f"{widget_key}.whyIncluded")
    normalized["widgetCount"] = len(widgets) if isinstance(widgets, list) else 0
    normalized.setdefault("warnings", [])
    return normalized


def build_widget_from_config(
    config: WidgetTemplateConfig,
    *,
    base_filters: Mapping[str, Any],
    widget_registry: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    entry = (widget_registry or {}).get(config.widget_type) or {}
    sensitivity = str(entry.get("sensitivity") or "user_private")
    placement = build_placement(*config.placement)
    limit = (
        config.limit
        if config.limit is not None
        else (250 if config.chart_kind in {"network", "sankey"} else 500)
    )
    filters = dict(base_filters)
    filters.update(config.extra_filters)
    return {
        "id": config.widget_id,
        "widgetType": config.widget_type,
        "title": config.title,
        "purpose": config.purpose,
        "whyIncluded": config.why_included,
        "dataSource": config.data_source,
        "query": {
            "filters": filters,
            "sort": {},
            "limit": limit,
            "window": config.window,
        },
        "chartSpec": build_chart_spec_v1(config.chart_kind, click_kind=config.click_kind),
        "interactions": [{"kind": kind} for kind in config.interactions],
        "placement": placement,
        "minSize": {"width": placement["minWidth"], "height": placement["minHeight"]},
        "maxSize": {"width": placement["maxWidth"], "height": placement["maxHeight"]},
        "sensitivity": sensitivity,
        "visible": True,
    }


def build_views_from_lens(
    lens: StrategyLensConfig,
    *,
    strategy_id: str,
    strategy_version: str,
    widget_registry: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    base_filters = {"strategyId": strategy_id, "strategyVersion": strategy_version}
    views: list[dict[str, Any]] = []
    for view_cfg in lens.views:
        raw_view: dict[str, Any] = {
            "id": view_cfg.view_id,
            "title": view_cfg.title,
            "purpose": view_cfg.purpose,
            "order": view_cfg.order,
            "layoutTemplate": view_cfg.layout_template,
            "thumbnailRef": view_cfg.thumbnail_ref,
            "rationale": view_cfg.rationale,
            "warnings": list(view_cfg.warnings),
            "widgets": [
                build_widget_from_config(
                    widget_cfg,
                    base_filters=base_filters,
                    widget_registry=widget_registry,
                )
                for widget_cfg in view_cfg.widgets
            ],
        }
        views.append(normalize_generated_view(raw_view))
    return views


def _find_forbidden_authority_key(node: Any, path: str = "") -> str | None:
    if isinstance(node, Mapping):
        for key, value in node.items():
            key_text = str(key)
            if key_text.lower() in _FORBIDDEN_TEMPLATE_AUTHORITY_KEYS:
                return f"{path}.{key_text}" if path else key_text
            nested = _find_forbidden_authority_key(value, f"{path}.{key_text}" if path else key_text)
            if nested:
                return nested
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            nested = _find_forbidden_authority_key(item, f"{path}[{idx}]")
            if nested:
                return nested
    return None


def build_views_from_installed_template(
    template: InstalledWorkspaceTemplateInput,
    *,
    strategy_id: str,
    strategy_version: str,
    recipient_bindings: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Materialize recipient-bound views from an installed Workspace Template.

    Never mutates the template input. Strips/rejects author-bound authority keys
    and always rebinds strategyId/strategyVersion to the recipient's strategy.
    """
    errors: list[str] = []
    if not template.views:
        return [], ["installed template must declare at least one view"]

    bad_template_key = _find_forbidden_authority_key(list(template.views), "installed_template.views")
    if bad_template_key:
        errors.append(f"installed template contains forbidden authority or embedded data field: {bad_template_key}")

    bindings = dict(recipient_bindings or {})
    bad_binding_key = _find_forbidden_authority_key(bindings, "recipient_bindings")
    if bad_binding_key:
        errors.append(f"recipient bindings contain forbidden authority field: {bad_binding_key}")

    declared_slots = dict(template.parameter_slots or {})
    for key in bindings:
        if not _SLOT_NAME_RE.match(str(key)):
            errors.append(f"recipient binding key {key!r} is invalid")
        elif declared_slots and key not in declared_slots and key not in _ALLOWED_BINDING_QUERY_KEYS:
            errors.append(
                f"recipient binding {key!r} is not declared in template parameterSlots"
            )

    effective_bindings: dict[str, Any] = {}
    for slot_name, slot_spec in declared_slots.items():
        if isinstance(slot_spec, Mapping) and "default" in slot_spec:
            effective_bindings[slot_name] = copy.deepcopy(slot_spec["default"])
        elif not isinstance(slot_spec, Mapping):
            effective_bindings[slot_name] = copy.deepcopy(slot_spec)
    effective_bindings.update(copy.deepcopy(bindings))

    for slot_name, slot_spec in declared_slots.items():
        if isinstance(slot_spec, Mapping) and slot_spec.get("required") and slot_name not in effective_bindings:
            errors.append(f"missing required recipient binding for parameter slot {slot_name!r}")

    if errors:
        return [], errors

    views: list[dict[str, Any]] = []
    for index, raw_view in enumerate(template.views):
        if not isinstance(raw_view, Mapping):
            errors.append(f"installed_template.views[{index}] must be an object")
            continue
        view = copy.deepcopy(dict(raw_view))
        view.setdefault("order", index + 1)
        widgets = view.get("widgets")
        if isinstance(widgets, list):
            for widget in widgets:
                if not isinstance(widget, dict):
                    continue
                query = widget.get("query")
                if not isinstance(query, dict):
                    query = {"filters": {}}
                    widget["query"] = query
                filters = query.get("filters")
                if not isinstance(filters, dict):
                    filters = {}
                filters = dict(filters)
                # Always bind recipient strategy context, overriding any author value.
                filters["strategyId"] = strategy_id
                filters["strategyVersion"] = strategy_version
                for b_key, b_val in effective_bindings.items():
                    if b_key == "window" and isinstance(b_val, str) and b_val.strip():
                        query["window"] = b_val.strip()
                    elif b_key == "limit" and isinstance(b_val, int) and not isinstance(b_val, bool):
                        query["limit"] = b_val
                    elif b_key == "sort" and isinstance(b_val, Mapping):
                        query["sort"] = dict(b_val)
                    elif b_key not in {"strategyId", "strategyVersion"}:
                        filters[b_key] = copy.deepcopy(b_val)
                query["filters"] = filters
                query.setdefault("sort", {})
        views.append(normalize_generated_view(view))
    return views, errors


# ---------------------------------------------------------------------------
# Strategy lens registry (>=2 lenses; Winner Branch compatibility preserved)
# ---------------------------------------------------------------------------

_WINNER_BRANCH_LENS = StrategyLensConfig(
    lens_id="winner_branch",
    title="Winner Branch",
    rationale_key="agora.tradingRoom.proposal.rationale",
    rationale=(
        "Generated from the V11 Winner Branch Trading Room contract: seven strategy-specific "
        "views covering overview, entry, branch intelligence, migration, event lead, positions, and evidence."
    ),
    warning_codes=("statistical_association_only",),
    warnings=(
        "Relationship, migration, and event-lead widgets represent evidence strength and statistical association only.",
    ),
    views=(
        ViewTemplateConfig(
            view_id="strategy_overview",
            title="Strategy overview",
            purpose="Understand today's strategy state within ten seconds.",
            order=1,
            layout_template="winner_branch_overview_grid",
            thumbnail_ref="winner_branch/overview",
            rationale="Summarize candidates, strategy health, decision queues, events, and capital-migration alerts.",
            warnings=("Some branch relationships and migration data use inferred confidence.",),
            widgets=(
                WidgetTemplateConfig(
                    widget_id="overview_candidate_funnel",
                    widget_type="candidate_funnel",
                    title="Candidate Funnel",
                    purpose="Track new, pending, monitored, Shadow, positioned, and removed candidates.",
                    why_included="V11 View A requires a candidate funnel for day-level status.",
                    data_source="agora.candidate.members",
                    chart_kind="sankey",
                    placement=(0, 0, 4, 3),
                    interactions=("filter_workspace", "open_candidate", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="overview_strategy_health",
                    widget_type="confidence_decomposition",
                    title="Strategy Health",
                    purpose="Show OOS stability, regime, data status, and today's risk.",
                    why_included="V11 requires a strategy health widget in the overview.",
                    data_source="winner_branch.score_breakdown",
                    chart_kind="gauge",
                    placement=(4, 0, 4, 3),
                    interactions=("open_evidence", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="overview_candidate_ranking",
                    widget_type="candidate_ranking_table",
                    title="Top Candidate Ranking",
                    purpose="Rank candidates by Winner Branch Score, confidence, EV, and liquidity.",
                    why_included="V11 View A requires top candidate and EV context.",
                    data_source="agora.candidate.members",
                    chart_kind="table",
                    placement=(0, 3, 6, 4),
                    interactions=("open_candidate", "add_to_monitoring", "send_to_shadow", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="overview_decision_queue",
                    widget_type="signal_decision_queue",
                    title="Decision Queue",
                    purpose="List entry, add, reduce, exit, and insufficient-data decisions.",
                    why_included="V11 View A requires the pending decision queue.",
                    data_source="agora.trading.events",
                    chart_kind="table",
                    placement=(6, 3, 6, 4),
                    interactions=("open_strategy", "open_position", "send_to_shadow", "request_more_research", "request_widget_revision"),
                ),
            ),
        ),
        ViewTemplateConfig(
            view_id="candidates_entry",
            title="Candidates and entry",
            purpose="Handle unpositioned candidates, approaching signals, and pending decisions.",
            order=2,
            layout_template="winner_branch_candidate_entry_grid",
            thumbnail_ref="winner_branch/candidates-entry",
            rationale="Place candidate ranking, entry readiness, probability/EV, and signal timelines on one page.",
            widgets=(
                WidgetTemplateConfig(
                    widget_id="entry_candidate_table",
                    widget_type="candidate_ranking_table",
                    title="Candidate Ranking Table",
                    purpose="Show candidate rank, score, confidence, after-cost EV, and entry readiness.",
                    why_included="V11 View B requires the primary candidate table.",
                    data_source="agora.candidate.members",
                    chart_kind="table",
                    placement=(0, 0, 7, 4),
                    interactions=("open_candidate", "add_to_monitoring", "park_candidate", "request_more_research", "send_to_shadow", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="entry_probability_ev",
                    widget_type="expected_value_distribution",
                    title="Probability / EV Scatter",
                    purpose="Compare 20-day upside probability, after-cost EV, liquidity, and confidence.",
                    why_included="V11 View B requires a probability x EV view.",
                    data_source="winner_branch.score_breakdown",
                    chart_kind="scatter",
                    placement=(7, 0, 5, 4),
                    interactions=("open_candidate", "send_to_shadow", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="entry_signal_timeline",
                    widget_type="branch_flow_price_overlay",
                    title="Candidate Signal Timeline",
                    purpose="Present candidate signals, branch changes, price, and event changes.",
                    why_included="V11 View B requires a candidate signal timeline.",
                    data_source="winner_branch.branch_flow_daily",
                    chart_kind="line",
                    placement=(0, 4, 12, 3),
                    interactions=("open_candidate", "cross_highlight", "request_widget_revision"),
                ),
            ),
        ),
        ViewTemplateConfig(
            view_id="winner_branch_intelligence",
            title="Winner branch intelligence",
            purpose="Understand which branches are trustworthy, why, and when they fail.",
            order=3,
            layout_template="winner_branch_intelligence_grid",
            thumbnail_ref="winner_branch/intelligence",
            rationale="Expand branch rankings, score decomposition, historical horizons, and calibration reliability.",
            widgets=(
                WidgetTemplateConfig(
                    widget_id="branch_leaderboard",
                    widget_type="winner_branch_scoreboard",
                    title="Winner Branch Leaderboard",
                    purpose="Rank winner branches and show recent availability.",
                    why_included="V11 View C requires a winner branch leaderboard.",
                    data_source="winner_branch.branch_profitability",
                    chart_kind="table",
                    placement=(0, 0, 6, 4),
                    interactions=("open_candidate", "open_evidence", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="branch_score_breakdown",
                    widget_type="winner_branch_score_breakdown",
                    title="Score Component Breakdown",
                    purpose="Break down profitability, consistency, timing, event lead, relationship alignment, and penalties.",
                    why_included="V11 View C requires the Score Breakdown widget.",
                    data_source="winner_branch.score_breakdown",
                    chart_kind="bar",
                    placement=(6, 0, 6, 4),
                    interactions=("open_evidence", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="branch_profitability_horizon",
                    widget_type="branch_profitability_table",
                    title="Historical Outcome by Horizon",
                    purpose="Compare historical outcomes over 5, 20, 60, and 120 days.",
                    why_included="V11 View C requires horizon comparison.",
                    data_source="winner_branch.branch_profitability",
                    chart_kind="table",
                    placement=(0, 4, 6, 3),
                    interactions=("open_evidence", "filter_workspace", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="branch_stability",
                    widget_type="confidence_decomposition",
                    title="Branch Stability / Regime View",
                    purpose="Observe branch stability and regime transitions.",
                    why_included="V11 View C requires reliability and regime context.",
                    data_source="winner_branch.score_breakdown",
                    chart_kind="bar",
                    placement=(6, 4, 6, 3),
                    interactions=("open_evidence", "request_widget_revision"),
                ),
            ),
        ),
        ViewTemplateConfig(
            view_id="related_party_flow_migration",
            title="Branch relationships and capital migration",
            purpose="Handle sparse single-branch observations, migration, related-branch selling, and identity probability.",
            order=4,
            layout_template="winner_branch_flow_migration_grid",
            thumbnail_ref="winner_branch/flow-migration",
            rationale="Review related-party probability, branch clusters, capital migration, and counter-evidence together.",
            warnings=("Restricted relationship graph data is shown as evidence-strength context only.",),
            widgets=(
                WidgetTemplateConfig(
                    widget_id="migration_relationship_graph",
                    widget_type="insider_branch_probability_graph",
                    title="Relationship Probability Graph",
                    purpose="Show related-party and branch match probability with supporting and counter-evidence.",
                    why_included="V11 View D requires relationship probability graph.",
                    data_source="winner_branch.identity_probability",
                    chart_kind="network",
                    placement=(0, 0, 6, 4),
                    interactions=("open_evidence", "filter_workspace", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="migration_branch_network",
                    widget_type="related_branch_network",
                    title="Branch Cluster Network",
                    purpose="Show same-broker, co-occurrence, same-symbol migration, and reverse flow.",
                    why_included="V11 View D requires branch cluster network.",
                    data_source="winner_branch.related_branch_flow",
                    chart_kind="network",
                    placement=(6, 0, 6, 4),
                    interactions=("open_evidence", "filter_workspace", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="migration_sankey",
                    widget_type="branch_migration_sankey",
                    title="Migration Alert Table",
                    purpose="Track branch-cluster capital migration and distribution alerts.",
                    why_included="V11 View D requires migration alerts.",
                    data_source="winner_branch.related_branch_flow",
                    chart_kind="sankey",
                    placement=(0, 4, 5, 3),
                    interactions=("open_evidence", "filter_workspace", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="migration_unified_flow",
                    widget_type="branch_flow_price_overlay",
                    title="Unified Flow Timeline",
                    purpose="Compare single-branch net flow, cluster-adjusted net flow, price, and volume.",
                    why_included="V11 View D requires unified flow timeline.",
                    data_source="winner_branch.branch_flow_daily",
                    chart_kind="line",
                    placement=(5, 4, 7, 3),
                    interactions=("open_candidate", "cross_highlight", "request_widget_revision"),
                ),
            ),
        ),
        ViewTemplateConfig(
            view_id="event_lead",
            title="Event lead",
            purpose="Assess whether branch anomalies show pre-event information lead and credible evidence.",
            order=5,
            layout_template="winner_branch_event_lead_grid",
            thumbnail_ref="winner_branch/event-lead",
            rationale="Use information-lead proxies, statistical association, and evidence strength without alleging misconduct.",
            warnings=("Event lead views state statistical association only.",),
            widgets=(
                WidgetTemplateConfig(
                    widget_id="event_lead_distribution",
                    widget_type="event_lead_distribution",
                    title="Lead-Time Distribution",
                    purpose="Show the lead-time distribution from anomalous trading to events.",
                    why_included="V11 View E requires lead-time distribution.",
                    data_source="winner_branch.event_lead",
                    chart_kind="bar",
                    placement=(0, 0, 6, 4),
                    interactions=("open_evidence", "filter_workspace", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="event_lead_timeline",
                    widget_type="event_lead_timeline",
                    title="Upcoming / Historical Event Timeline",
                    purpose="Connect anomalous branch trading to events over the next three to six months.",
                    why_included="V11 View E requires event timeline.",
                    data_source="winner_branch.event_lead",
                    chart_kind="timeline",
                    placement=(6, 0, 6, 4),
                    interactions=("open_evidence", "filter_workspace", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="event_lead_confidence",
                    widget_type="confidence_decomposition",
                    title="Information Lead Confidence Summary",
                    purpose="Indicate information-lead proxies and evidence strength.",
                    why_included="V11 View E requires confidence summary.",
                    data_source="winner_branch.score_breakdown",
                    chart_kind="gauge",
                    placement=(0, 4, 12, 3),
                    interactions=("open_evidence", "request_widget_revision"),
                ),
            ),
        ),
        ViewTemplateConfig(
            view_id="positions_exit",
            title="Positions, adds, reductions, and exits",
            purpose="Present current positions alongside upcoming exit and adjustment trades.",
            order=6,
            layout_template="winner_branch_positions_exit_grid",
            thumbnail_ref="winner_branch/positions-exit",
            rationale="Present positions, action queues, thesis health, exposure, and invalidation conditions together.",
            warnings=("Position data is scoped to the current trader and remains decision-support only.",),
            widgets=(
                WidgetTemplateConfig(
                    widget_id="positions_current_table",
                    widget_type="position_action_queue",
                    title="Current Positions Table",
                    purpose="Show positions, cost, PnL, entry/current score, thesis health, and next action.",
                    why_included="V11 View F requires current positions and next action context.",
                    data_source="agora.positions.summary",
                    chart_kind="table",
                    placement=(0, 0, 6, 4),
                    interactions=("open_position", "send_to_shadow", "create_journal_note", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="positions_action_queue",
                    widget_type="signal_decision_queue",
                    title="Add / Reduce / Exit Queue",
                    purpose="List recommended actions, triggers, adjustment size, deadlines, and confidence.",
                    why_included="V11 View F requires add/reduce/exit queue.",
                    data_source="agora.trading.events",
                    chart_kind="table",
                    placement=(6, 0, 6, 4),
                    interactions=("open_strategy", "open_position", "send_to_shadow", "request_more_research", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="positions_pyramid_plan",
                    widget_type="position_pyramid_plan",
                    title="Portfolio Exposure & Correlation",
                    purpose="Present position exposure, cluster concentration, and correlation risk.",
                    why_included="V11 View F requires portfolio exposure and risk context.",
                    data_source="agora.strategy.summary",
                    chart_kind="table",
                    placement=(0, 4, 6, 3),
                    interactions=("open_strategy", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="positions_shadow_comparison",
                    widget_type="shadow_scoreboard",
                    title="Shadow Alternative Comparison",
                    purpose="Compare the primary version with its Shadow alternative.",
                    why_included="V11 View F requires Shadow alternative comparison.",
                    data_source="agora.shadow.outcomes",
                    chart_kind="bar",
                    placement=(6, 4, 6, 3),
                    interactions=("open_shadow_record", "open_evidence", "request_widget_revision"),
                ),
            ),
        ),
        ViewTemplateConfig(
            view_id="evidence_monitoring",
            title="Evidence and monitoring rules",
            purpose="Explain the strategy rules behind the workspace and its alerts.",
            order=7,
            layout_template="winner_branch_evidence_monitoring_grid",
            thumbnail_ref="winner_branch/evidence-monitoring",
            rationale="Retain the strategy-version summary, monitoring rules, data freshness, evidence, and recent rule changes.",
            widgets=(
                WidgetTemplateConfig(
                    widget_id="evidence_trace",
                    widget_type="evidence_trace",
                    title="Evidence References",
                    purpose="Show strategy rules, research evidence, and data cutoff.",
                    why_included="V11 View G requires evidence references.",
                    data_source="agora.research.evidence_refs",
                    chart_kind="table",
                    placement=(0, 0, 7, 4),
                    interactions=("open_evidence", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="evidence_monitoring_rules",
                    widget_type="confidence_decomposition",
                    title="Active Monitoring Rules",
                    purpose="Present active monitoring thresholds and data freshness.",
                    why_included="V11 View G requires active monitoring rules and data freshness.",
                    data_source="winner_branch.score_breakdown",
                    chart_kind="bar",
                    placement=(7, 0, 5, 4),
                    interactions=("open_evidence", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="evidence_recent_rule_changes",
                    widget_type="evidence_trace",
                    title="Recent Rule Changes",
                    purpose="Show recent rule changes and their reasons.",
                    why_included="V11 View G requires dashboard change evidence context.",
                    data_source="agora.research.evidence_refs",
                    chart_kind="table",
                    placement=(0, 4, 12, 3),
                    interactions=("open_evidence", "request_widget_revision"),
                ),
            ),
        ),
    ),
)


_BREAKOUT_MOMENTUM_LENS = StrategyLensConfig(
    lens_id="breakout_momentum",
    title="Breakout & Momentum",
    rationale_key="agora.tradingRoom.proposal.breakoutMomentum.rationale",
    rationale=(
        "Generated from the Breakout & Momentum strategy lens: four views covering strategy overview, "
        "price/volume breakout setups and catalysts, positions and liquidity execution, and evidence."
    ),
    views=(
        ViewTemplateConfig(
            view_id="strategy_overview",
            title="Strategy overview",
            purpose="Summarize strategy status, risk invalidation, and pending signal decisions.",
            order=1,
            layout_template="breakout_momentum_overview_grid",
            thumbnail_ref="breakout_momentum/overview",
            rationale="Surface strategy readiness, risk limits, and live decision queue before inspecting setups.",
            widgets=(
                WidgetTemplateConfig(
                    widget_id="momentum_strategy_status",
                    widget_type="strategy_status_summary",
                    title="Strategy Status Summary",
                    purpose="Display current strategy readiness, monitoring state, and active signal count.",
                    why_included="Overview requires top-level strategy health context.",
                    data_source="agora.strategy.summary",
                    chart_kind="metric",
                    placement=(0, 0, 4, 3),
                    interactions=("open_strategy", "open_evidence", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="momentum_risk_invalidation",
                    widget_type="risk_invalidation_panel",
                    title="Risk & Invalidation Guardrails",
                    purpose="Track drawdown thresholds and invalidation conditions for active momentum setups.",
                    why_included="Overview requires explicit risk and invalidation status.",
                    data_source="agora.strategy.summary",
                    chart_kind="gauge",
                    placement=(4, 0, 4, 3),
                    interactions=("open_strategy", "open_evidence", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="momentum_decision_queue",
                    widget_type="signal_decision_queue",
                    title="Signal Decision Queue",
                    purpose="List pending breakout entry, add, reduce, and exit decisions.",
                    why_included="Overview requires the pending trader decision queue.",
                    data_source="agora.trading.events",
                    chart_kind="table",
                    placement=(0, 3, 12, 4),
                    interactions=("open_strategy", "open_position", "send_to_shadow", "request_more_research", "request_widget_revision"),
                ),
            ),
        ),
        ViewTemplateConfig(
            view_id="breakout_setups",
            title="Breakout setups and catalysts",
            purpose="Inspect breakout candidates, OHLCV setups, relative strength, and news catalysts.",
            order=2,
            layout_template="breakout_momentum_setups_grid",
            thumbnail_ref="breakout_momentum/setups",
            rationale="Combine candidate breakout queues, price structure, cross-sectional momentum, and catalyst timing.",
            widgets=(
                WidgetTemplateConfig(
                    widget_id="momentum_breakout_queue",
                    widget_type="breakout_candidate_queue",
                    title="Breakout Candidate Queue",
                    purpose="Rank candidates approaching resistance or volume-confirmed breakout triggers.",
                    why_included="Breakout lens centers on actionable breakout setups.",
                    data_source="agora.candidate.members",
                    chart_kind="table",
                    placement=(0, 0, 6, 4),
                    interactions=("open_candidate", "add_to_monitoring", "send_to_shadow", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="momentum_candlestick_setup",
                    widget_type="candlestick_setup",
                    title="Candlestick Breakout Setup",
                    purpose="Inspect OHLCV price action, volume expansion, and breakout levels.",
                    why_included="Price-action verification is required before approving breakout entries.",
                    data_source="market.ohlcv",
                    chart_kind="candlestick",
                    placement=(6, 0, 6, 4),
                    interactions=("open_candidate", "send_to_shadow", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="momentum_relative_return_matrix",
                    widget_type="relative_return_matrix",
                    title="Relative Return Matrix",
                    purpose="Compare cross-sectional momentum and relative strength across horizons.",
                    why_included="Relative strength confirms leadership across peer instruments.",
                    data_source="market.relative_returns",
                    chart_kind="heatmap",
                    placement=(0, 4, 6, 3),
                    interactions=("open_candidate", "filter_workspace", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="momentum_catalyst_timeline",
                    widget_type="catalyst_timeline",
                    title="Catalyst Timeline",
                    purpose="Align upcoming corporate events and news catalysts with technical setups.",
                    why_included="Catalyst timing helps identify event risk around breakout entries.",
                    data_source="market.news_catalysts",
                    chart_kind="timeline",
                    placement=(6, 4, 6, 3),
                    interactions=("open_candidate", "create_journal_note", "request_widget_revision"),
                ),
            ),
        ),
        ViewTemplateConfig(
            view_id="positions_execution",
            title="Positions and liquidity capacity",
            purpose="Monitor active positions, liquidity capacity, and Shadow comparison.",
            order=3,
            layout_template="breakout_momentum_positions_grid",
            thumbnail_ref="breakout_momentum/positions",
            rationale="Pair active trader positions with market liquidity constraints and Shadow benchmarks.",
            warnings=("Position data is scoped to the current trader and remains decision-support only.",),
            widgets=(
                WidgetTemplateConfig(
                    widget_id="momentum_positions_queue",
                    widget_type="position_action_queue",
                    title="Position Action Queue",
                    purpose="Review open positions, stop/trail levels, and adjustment triggers.",
                    why_included="Active momentum positions require disciplined stop and exit review.",
                    data_source="agora.positions.summary",
                    chart_kind="table",
                    placement=(0, 0, 7, 4),
                    interactions=("open_position", "send_to_shadow", "create_journal_note", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="momentum_liquidity_capacity",
                    widget_type="liquidity_capacity",
                    title="Liquidity Capacity",
                    purpose="Evaluate average daily volume and execution capacity for breakout candidates.",
                    why_included="Liquidity bounds help avoid chasing thin breakouts.",
                    data_source="market.liquidity",
                    chart_kind="bar",
                    placement=(7, 0, 5, 4),
                    interactions=("open_candidate", "open_position", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="momentum_shadow_scoreboard",
                    widget_type="shadow_scoreboard",
                    title="Shadow Scoreboard",
                    purpose="Compare active momentum rules against Shadow alternatives.",
                    why_included="Shadow comparison tracks rule efficacy without live execution risk.",
                    data_source="agora.shadow.outcomes",
                    chart_kind="bar",
                    placement=(0, 4, 12, 3),
                    interactions=("open_shadow_record", "open_evidence", "request_widget_revision"),
                ),
            ),
        ),
        ViewTemplateConfig(
            view_id="evidence_monitoring",
            title="Evidence and research lineage",
            purpose="Trace research runs, backtest summaries, and strategy evidence references.",
            order=4,
            layout_template="breakout_momentum_evidence_grid",
            thumbnail_ref="breakout_momentum/evidence",
            rationale="Keep formal research summaries and strategy evidence linked to the active workspace.",
            widgets=(
                WidgetTemplateConfig(
                    widget_id="momentum_evidence_trace",
                    widget_type="evidence_trace",
                    title="Evidence References",
                    purpose="Show governed strategy rules, research evidence, and data freshness.",
                    why_included="Evidence lineage explains why each monitoring threshold exists.",
                    data_source="agora.research.evidence_refs",
                    chart_kind="table",
                    placement=(0, 0, 7, 4),
                    interactions=("open_evidence", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="momentum_backtest_summary",
                    widget_type="backtest_summary",
                    title="Backtest Summary",
                    purpose="Review historical strategy return, drawdown, and hit-rate metrics.",
                    why_included="Provides research context for active breakout parameters.",
                    data_source="agora.research.run_summary",
                    chart_kind="bar",
                    placement=(7, 0, 5, 4),
                    interactions=("open_research_run", "open_evidence", "request_widget_revision"),
                ),
            ),
        ),
    ),
)


_STATISTICAL_ARBITRAGE_LENS = StrategyLensConfig(
    lens_id="statistical_arbitrage",
    title="Statistical Arbitrage & Regime",
    rationale_key="agora.tradingRoom.proposal.statisticalArbitrage.rationale",
    rationale=(
        "Generated from the Statistical Arbitrage & Regime strategy lens: four views covering strategy overview, "
        "spread z-scores and cointegration/regime stability, positions and slippage impact, and evidence."
    ),
    views=(
        ViewTemplateConfig(
            view_id="strategy_overview",
            title="Strategy overview",
            purpose="Summarize statistical arbitrage readiness, risk invalidation, and signal queue.",
            order=1,
            layout_template="stat_arb_overview_grid",
            thumbnail_ref="statistical_arbitrage/overview",
            rationale="Surface strategy state, invalidation rules, and triggered spread decisions.",
            widgets=(
                WidgetTemplateConfig(
                    widget_id="stat_arb_strategy_status",
                    widget_type="strategy_status_summary",
                    title="Strategy Status Summary",
                    purpose="Display active pair universe readiness and monitoring status.",
                    why_included="Overview requires top-level strategy health.",
                    data_source="agora.strategy.summary",
                    chart_kind="metric",
                    placement=(0, 0, 4, 3),
                    interactions=("open_strategy", "open_evidence", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="stat_arb_risk_invalidation",
                    widget_type="risk_invalidation_panel",
                    title="Spread Risk & Invalidation",
                    purpose="Track cointegration breakdown alerts and exposure guardrails.",
                    why_included="Mean-reversion strategies require explicit structural-break invalidation.",
                    data_source="agora.strategy.summary",
                    chart_kind="table",
                    placement=(4, 0, 8, 3),
                    interactions=("open_strategy", "open_evidence", "request_more_research", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="stat_arb_decision_queue",
                    widget_type="signal_decision_queue",
                    title="Signal Decision Queue",
                    purpose="List pending spread entry, hedge rebalance, and convergence exit decisions.",
                    why_included="Overview requires the pending trader decision queue.",
                    data_source="agora.trading.events",
                    chart_kind="table",
                    placement=(0, 3, 12, 4),
                    interactions=("open_strategy", "open_position", "send_to_shadow", "request_more_research", "request_widget_revision"),
                ),
            ),
        ),
        ViewTemplateConfig(
            view_id="spread_regime",
            title="Spread z-score and regime diagnostics",
            purpose="Inspect spread mean reversion, cointegration stability, and volatility regimes.",
            order=2,
            layout_template="stat_arb_spread_regime_grid",
            thumbnail_ref="statistical_arbitrage/spread-regime",
            rationale="Combine spread z-score tracking with cointegration and regime probability diagnostics.",
            widgets=(
                WidgetTemplateConfig(
                    widget_id="stat_arb_spread_zscore",
                    widget_type="spread_zscore",
                    title="Spread Z-Score",
                    purpose="Monitor standardized spread deviations relative to entry and exit bands.",
                    why_included="Primary signal monitor for mean-reversion pair entries and exits.",
                    data_source="stats.cointegration",
                    chart_kind="line",
                    placement=(0, 0, 6, 4),
                    interactions=("open_strategy", "send_to_shadow", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="stat_arb_cointegration_stability",
                    widget_type="cointegration_stability",
                    title="Cointegration Stability",
                    purpose="Track rolling cointegration p-values and hedge-ratio drift.",
                    why_included="Detects breakdown in pair relationships before increasing exposure.",
                    data_source="stats.cointegration",
                    chart_kind="heatmap",
                    placement=(6, 0, 6, 4),
                    interactions=("open_evidence", "request_more_research", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="stat_arb_regime_probability",
                    widget_type="regime_probability",
                    title="Regime Probability",
                    purpose="Estimate probabilities across mean-reverting versus trending regimes.",
                    why_included="Regime shifts govern whether spread deviations should be faded.",
                    data_source="stats.regime",
                    chart_kind="area",
                    placement=(0, 4, 6, 3),
                    interactions=("filter_workspace", "open_evidence", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="stat_arb_volatility_regime",
                    widget_type="volatility_regime",
                    title="Volatility Regime",
                    purpose="Observe realized and regime-conditioned volatility transitions.",
                    why_included="Volatility scaling informs position sizing and stop thresholds.",
                    data_source="stats.regime",
                    chart_kind="line",
                    placement=(6, 4, 6, 3),
                    interactions=("filter_workspace", "open_evidence", "request_widget_revision"),
                ),
            ),
        ),
        ViewTemplateConfig(
            view_id="positions_execution",
            title="Positions and execution impact",
            purpose="Monitor active pair positions, expected slippage impact, and Shadow outcomes.",
            order=3,
            layout_template="stat_arb_positions_grid",
            thumbnail_ref="statistical_arbitrage/positions",
            rationale="Review open spread positions alongside execution slippage and Shadow tracking.",
            warnings=("Position data is scoped to the current trader and remains decision-support only.",),
            widgets=(
                WidgetTemplateConfig(
                    widget_id="stat_arb_positions_queue",
                    widget_type="position_action_queue",
                    title="Position Action Queue",
                    purpose="Review open pair positions, PnL, hedge balance, and exit triggers.",
                    why_included="Tracks active positions requiring trader review.",
                    data_source="agora.positions.summary",
                    chart_kind="table",
                    placement=(0, 0, 7, 4),
                    interactions=("open_position", "send_to_shadow", "create_journal_note", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="stat_arb_slippage_impact",
                    widget_type="slippage_impact",
                    title="Slippage Impact",
                    purpose="Estimate transaction cost and market impact relative to expected spread edge.",
                    why_included="Statistical arbitrage edge depends on net-of-cost execution.",
                    data_source="execution.slippage_capacity",
                    chart_kind="scatter",
                    placement=(7, 0, 5, 4),
                    interactions=("open_strategy", "open_position", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="stat_arb_shadow_scoreboard",
                    widget_type="shadow_scoreboard",
                    title="Shadow Scoreboard",
                    purpose="Compare active statistical arbitrage version against Shadow alternatives.",
                    why_included="Tracks parameter stability across Shadow runs.",
                    data_source="agora.shadow.outcomes",
                    chart_kind="bar",
                    placement=(0, 4, 12, 3),
                    interactions=("open_shadow_record", "open_evidence", "request_widget_revision"),
                ),
            ),
        ),
        ViewTemplateConfig(
            view_id="evidence_monitoring",
            title="Evidence and version comparison",
            purpose="Inspect evidence references and compare strategy versions.",
            order=4,
            layout_template="stat_arb_evidence_grid",
            thumbnail_ref="statistical_arbitrage/evidence",
            rationale="Maintain evidence traceability and version comparison for recalibrated parameters.",
            widgets=(
                WidgetTemplateConfig(
                    widget_id="stat_arb_evidence_trace",
                    widget_type="evidence_trace",
                    title="Evidence References",
                    purpose="Show governed statistical tests, evidence references, and data cutoffs.",
                    why_included="Evidence lineage documents cointegration and regime assumptions.",
                    data_source="agora.research.evidence_refs",
                    chart_kind="table",
                    placement=(0, 0, 7, 4),
                    interactions=("open_evidence", "request_widget_revision"),
                ),
                WidgetTemplateConfig(
                    widget_id="stat_arb_version_comparison",
                    widget_type="version_comparison",
                    title="Strategy Version Comparison",
                    purpose="Compare current hedge/threshold version against prior strategy revisions.",
                    why_included="Supports explicit version review before applying recalibrations.",
                    data_source="agora.strategy.summary",
                    chart_kind="table",
                    placement=(7, 0, 5, 4),
                    interactions=("open_strategy", "open_research_run", "request_widget_revision"),
                ),
            ),
        ),
    ),
)


STRATEGY_LENS_CONFIGS: Mapping[str, StrategyLensConfig] = {
    _WINNER_BRANCH_LENS.lens_id: _WINNER_BRANCH_LENS,
    _BREAKOUT_MOMENTUM_LENS.lens_id: _BREAKOUT_MOMENTUM_LENS,
    _STATISTICAL_ARBITRAGE_LENS.lens_id: _STATISTICAL_ARBITRAGE_LENS,
}


def list_strategy_lenses() -> tuple[str, ...]:
    return tuple(STRATEGY_LENS_CONFIGS.keys())


def get_strategy_lens(lens_id: str) -> StrategyLensConfig:
    normalized = str(lens_id or "").strip().lower()
    if normalized not in STRATEGY_LENS_CONFIGS:
        raise KeyError(lens_id)
    return STRATEGY_LENS_CONFIGS[normalized]


def make_view_factory(
    *,
    strategy_lens: str | StrategyLensConfig | None = None,
    installed_template: InstalledWorkspaceTemplateInput | Mapping[str, Any] | None = None,
    widget_registry: Mapping[str, Mapping[str, Any]] | None = None,
) -> Callable[[Any], list[dict[str, Any]]]:
    """Return a single view_factory callable for either a strategy lens or installed template."""
    if installed_template is not None:
        template = (
            installed_template
            if isinstance(installed_template, InstalledWorkspaceTemplateInput)
            else InstalledWorkspaceTemplateInput.from_mapping(installed_template)
        )

        def _template_factory(input_data: Any) -> list[dict[str, Any]]:
            views, errors = build_views_from_installed_template(
                template,
                strategy_id=input_data.strategy_id,
                strategy_version=input_data.strategy_version,
                recipient_bindings=getattr(input_data, "recipient_bindings", None),
            )
            if errors:
                raise ValueError("; ".join(errors))
            return views

        return _template_factory

    lens = (
        strategy_lens
        if isinstance(strategy_lens, StrategyLensConfig)
        else get_strategy_lens(strategy_lens or DEFAULT_STRATEGY_LENS)
    )

    def _lens_factory(input_data: Any) -> list[dict[str, Any]]:
        return build_views_from_lens(
            lens,
            strategy_id=input_data.strategy_id,
            strategy_version=input_data.strategy_version,
            widget_registry=widget_registry,
        )

    return _lens_factory
