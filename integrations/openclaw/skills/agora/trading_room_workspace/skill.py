"""agora-trading-room-workspace skill.

Builds declarative TradingRoomWorkspaceProposal payloads through a single
generalized view_factory seam supporting multiple strategy lenses and installed
Workspace Template Library versions, validated against a pinned canonical
widget registry release (widget_registry.v2 by default).

Unsupported renderers, revoked/inactive components, and unauthorized data
sources produce explicit pre-apply resolution states; executable frontend code
is never generated and active workspaces are never mutated before accept.
"""
from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from .lenses import (
    DEFAULT_STRATEGY_LENS,
    STRATEGY_LENS_CONFIGS,
    InstalledWorkspaceTemplateInput,
    StrategyLensConfig,
    build_views_from_installed_template,
    get_strategy_lens,
    is_pinned_version,
    list_strategy_lenses,
    make_view_factory,
)


DEFAULT_REGISTRY_VERSION = "widget_registry.v2"

WINNER_BRANCH_VIEW_IDS = STRATEGY_LENS_CONFIGS["winner_branch"].required_view_ids

SUPPORTED_RENDERERS = frozenset({"chart_spec", "builtin"})

FORBIDDEN_INTERACTIONS = frozenset({
    "place_order",
    "enable_live",
    "change_capital_binding",
    "invoke_broker",
    "write_runtime_binding",
    "open_management_route",
})

_SENSITIVITY_RANK: Mapping[str, int] = {
    "public_market": 0,
    "user_private": 1,
    "broker_sensitive": 2,
    "restricted": 3,
}

MAX_WIDGET_BYTES = 128 * 1024
MAX_CHART_DEPTH = 4
MAX_CHART_LEAVES = 8
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

FORBIDDEN_PERSONALIZATION_KEYS = frozenset(
    {"rawHtml", "raw_html", "javascript", "react", "html", "rawPrompt", "raw_prompt"}
)
FORBIDDEN_CONTENT_PATTERNS = (
    "<script",
    "javascript:",
    "data:text/html",
    "dangerouslysetinnerhtml",
    "eval(",
    "new function",
    "http://",
    "https://",
    "ws://",
    "wss://",
    "mcp://",
    "/bff/",
    "pantheon-worker",
    "openclaw",
)
FORBIDDEN_AUTHORITY_KEYS = frozenset({
    "tenant_id",
    "user_id",
    "account_id",
    "broker_id",
    "client_account",
    "role",
    "roles",
    "authority",
    "grant",
    "grants",
    "token",
    "access_token",
    "api_key",
    "secret",
    "password",
    "cookie",
    "dsn",
    "scope",
    "permissions",
    "actor",
    "principal",
    "session_id",
})

DECISION_SUPPORT_WARNING = (
    "Workspace is decision-support only; it cannot route orders, bind capital, or mutate runtime bindings."
)
STATISTICAL_ASSOCIATION_WARNING = (
    "Relationship, migration, and event-lead widgets represent evidence strength and statistical association only."
)
BASE_PROPOSAL_WARNINGS = (
    DECISION_SUPPORT_WARNING,
    STATISTICAL_ASSOCIATION_WARNING,
)
_ASSOCIATION_DATA_SOURCES = frozenset({
    "winner_branch.identity_probability",
    "winner_branch.related_branch_flow",
    "winner_branch.event_lead",
})


@dataclass(frozen=True)
class WorkspaceGenerationInput:
    strategy_id: str
    strategy_version: str
    proposal_id: str
    generated_at: str
    personalization_hints: Mapping[str, Any] = field(default_factory=dict)
    evidence_refs: Sequence[str] = field(default_factory=tuple)
    data_freshness: Mapping[str, Any] = field(default_factory=dict)
    trading_room_ready: bool = True
    strategy_lens: str | None = None
    installed_template: InstalledWorkspaceTemplateInput | Mapping[str, Any] | None = None
    allowed_data_sources: Sequence[str] | None = None
    recipient_bindings: Mapping[str, Any] = field(default_factory=dict)
    registry_version: str = DEFAULT_REGISTRY_VERSION
    registry_checksum: str | None = None


@dataclass(frozen=True)
class WorkspaceGenerationResult:
    status: str
    proposal: dict[str, Any] | None = None
    blocking_reasons: list[str] = field(default_factory=list)
    validation_errors: list[str] = field(default_factory=list)
    validation_warnings: list[str] = field(default_factory=list)
    supported_fallbacks: list[dict[str, Any]] = field(default_factory=list)
    component_task_requests: list[dict[str, Any]] = field(default_factory=list)
    evidence_refs: list[str] = field(default_factory=list)
    data_freshness: dict[str, Any] = field(default_factory=dict)
    source_kind: str = "strategy_lens"
    strategy_lens: str | None = None
    template_ref: dict[str, Any] | None = None
    registry_version: str = DEFAULT_REGISTRY_VERSION
    registry_checksum: str | None = None
    resolution_states: list[dict[str, Any]] = field(default_factory=list)

    def meta(self) -> dict[str, Any]:
        return {
            "skill": "agora-trading-room-workspace",
            "status": self.status,
            "sourceKind": self.source_kind,
            "strategyLens": self.strategy_lens,
            "templateRef": self.template_ref,
            "registryVersion": self.registry_version,
            "registryChecksum": self.registry_checksum,
            "evidenceRefs": self.evidence_refs,
            "dataFreshness": self.data_freshness,
            "supportedFallbacks": self.supported_fallbacks,
            "componentTaskRequests": self.component_task_requests,
            "resolutionStates": self.resolution_states,
            "validationWarnings": self.validation_warnings,
            "blockingReasons": self.blocking_reasons,
        }


ViewFactory = Callable[[WorkspaceGenerationInput], Sequence[Mapping[str, Any]]]
WidgetValidator = Callable[[dict[str, Any]], Sequence[str]]


def generate_trading_room_workspace_proposal(
    input_data: WorkspaceGenerationInput,
    *,
    view_factory: ViewFactory | None = None,
    widget_registry: Mapping[str, Mapping[str, Any]],
    validate_widget: WidgetValidator,
    required_view_ids: Sequence[str] | None = None,
    renderer_fallbacks: Mapping[str, Mapping[str, Any]] | None = None,
    registry_version: str | None = None,
    registry_checksum: str | None = None,
    supported_renderers: Sequence[str] | None = None,
    allowed_data_sources: Sequence[str] | None = None,
    rationale: str | None = None,
    rationale_key: str | None = None,
    base_warnings: Sequence[str] | None = None,
    base_warning_codes: Sequence[str] | None = None,
) -> WorkspaceGenerationResult:
    """Generate a complete, registry-validated TradingRoomWorkspaceProposal.

    Supports configured strategy lenses (>=2), installed Workspace Template
    Library inputs, and custom injected view factories through the single
    view_factory seam. Every widget is checked against the pinned canonical
    registry release, renderer capabilities, and recipient access context
    before a preview proposal is returned.
    """
    evidence_refs = _normalized_string_list(input_data.evidence_refs)
    data_freshness = dict(input_data.data_freshness or {})
    effective_registry_version = str(
        registry_version if registry_version is not None else input_data.registry_version
    ).strip()
    effective_registry_checksum = (
        str(registry_checksum).strip()
        if registry_checksum is not None
        else (str(input_data.registry_checksum).strip() if input_data.registry_checksum is not None else None)
    )
    effective_supported_renderers = (
        frozenset(supported_renderers) if supported_renderers is not None else SUPPORTED_RENDERERS
    )
    raw_allowed_sources = (
        allowed_data_sources if allowed_data_sources is not None else input_data.allowed_data_sources
    )
    effective_allowed_sources = (
        frozenset(str(s).strip() for s in raw_allowed_sources if str(s).strip())
        if raw_allowed_sources is not None
        else None
    )

    if not input_data.trading_room_ready:
        return WorkspaceGenerationResult(
            status="blocked",
            blocking_reasons=["strategy version is not ready for Trading Room workspace generation"],
            evidence_refs=evidence_refs,
            data_freshness=data_freshness,
            registry_version=effective_registry_version or DEFAULT_REGISTRY_VERSION,
            registry_checksum=effective_registry_checksum,
        )

    validation_errors: list[str] = []
    validation_warnings: list[str] = []
    blocking_reasons: list[str] = []
    supported_fallbacks: list[dict[str, Any]] = []
    component_task_requests: list[dict[str, Any]] = []
    resolution_states: list[dict[str, Any]] = []
    renderer_fallbacks = renderer_fallbacks or {}

    if not is_pinned_version(effective_registry_version):
        msg = f"registry_version {effective_registry_version!r} must be a concrete pinned release"
        resolution_states.append({
            "path": "registry",
            "state": "incompatible_registry",
            "reason": msg,
        })
        return WorkspaceGenerationResult(
            status="blocked",
            proposal=None,
            blocking_reasons=[msg],
            validation_errors=[msg],
            evidence_refs=evidence_refs,
            data_freshness=data_freshness,
            registry_version=effective_registry_version,
            registry_checksum=effective_registry_checksum,
            resolution_states=resolution_states,
        )

    if effective_registry_checksum is not None and not _SHA256_RE.match(effective_registry_checksum):
        msg = "registry_checksum must be formatted as sha256:<64-hex>"
        resolution_states.append({
            "path": "registry",
            "state": "incompatible_registry",
            "reason": msg,
        })
        return WorkspaceGenerationResult(
            status="blocked",
            proposal=None,
            blocking_reasons=[msg],
            validation_errors=[msg],
            evidence_refs=evidence_refs,
            data_freshness=data_freshness,
            registry_version=effective_registry_version,
            registry_checksum=effective_registry_checksum,
            resolution_states=resolution_states,
        )

    # Resolve source mode: installed Library template, strategy lens config, or injected view_factory.
    source_kind = "custom_view_factory"
    resolved_lens: StrategyLensConfig | None = None
    resolved_template: InstalledWorkspaceTemplateInput | None = None
    template_ref: dict[str, Any] | None = None
    effective_required_view_ids: tuple[str, ...] | None = (
        tuple(required_view_ids) if required_view_ids is not None else None
    )
    extra_warning_codes: list[str] = []
    extra_warnings: list[str] = []

    if input_data.installed_template is not None:
        source_kind = "library_template"
        resolved_template = (
            input_data.installed_template
            if isinstance(input_data.installed_template, InstalledWorkspaceTemplateInput)
            else InstalledWorkspaceTemplateInput.from_mapping(input_data.installed_template)
        )
        template_ref = resolved_template.ref()
        tmpl_errors, tmpl_warnings, tmpl_warning_codes, tmpl_resolutions = _validate_installed_template_pin(
            resolved_template,
            registry_version=effective_registry_version,
            registry_checksum=effective_registry_checksum,
            widget_registry=widget_registry,
        )
        validation_errors.extend(tmpl_errors)
        validation_warnings.extend(tmpl_warnings)
        extra_warning_codes.extend(tmpl_warning_codes)
        resolution_states.extend(tmpl_resolutions)
        if tmpl_errors:
            return WorkspaceGenerationResult(
                status="blocked",
                proposal=None,
                blocking_reasons=list(tmpl_errors),
                validation_errors=validation_errors,
                validation_warnings=validation_warnings,
                evidence_refs=evidence_refs,
                data_freshness=data_freshness,
                source_kind=source_kind,
                template_ref=template_ref,
                registry_version=effective_registry_version,
                registry_checksum=effective_registry_checksum,
                resolution_states=resolution_states,
            )

    if view_factory is None:
        if resolved_template is not None:
            raw_views, build_errors = build_views_from_installed_template(
                resolved_template,
                strategy_id=input_data.strategy_id,
                strategy_version=input_data.strategy_version,
                recipient_bindings=input_data.recipient_bindings,
            )
            if build_errors:
                return WorkspaceGenerationResult(
                    status="blocked",
                    proposal=None,
                    blocking_reasons=list(build_errors),
                    validation_errors=build_errors,
                    validation_warnings=validation_warnings,
                    evidence_refs=evidence_refs,
                    data_freshness=data_freshness,
                    source_kind=source_kind,
                    template_ref=template_ref,
                    registry_version=effective_registry_version,
                    registry_checksum=effective_registry_checksum,
                    resolution_states=resolution_states,
                )
            views = [copy.deepcopy(dict(view)) for view in raw_views]
        else:
            source_kind = "strategy_lens"
            lens_id = str(input_data.strategy_lens or DEFAULT_STRATEGY_LENS).strip().lower()
            try:
                resolved_lens = get_strategy_lens(lens_id)
            except KeyError:
                msg = (
                    f"Unknown strategy lens {lens_id!r}; supported lenses: "
                    f"{list(list_strategy_lenses())}"
                )
                return WorkspaceGenerationResult(
                    status="blocked",
                    proposal=None,
                    blocking_reasons=[msg],
                    validation_errors=[msg],
                    evidence_refs=evidence_refs,
                    data_freshness=data_freshness,
                    source_kind=source_kind,
                    strategy_lens=lens_id,
                    registry_version=effective_registry_version,
                    registry_checksum=effective_registry_checksum,
                    resolution_states=resolution_states,
                )
            if effective_required_view_ids is None:
                effective_required_view_ids = resolved_lens.required_view_ids
            lens_factory = make_view_factory(
                strategy_lens=resolved_lens,
                widget_registry=widget_registry,
            )
            views = [copy.deepcopy(dict(view)) for view in lens_factory(input_data)]
    else:
        if resolved_template is None and input_data.strategy_lens:
            lens_id = str(input_data.strategy_lens).strip().lower()
            if lens_id in STRATEGY_LENS_CONFIGS:
                resolved_lens = STRATEGY_LENS_CONFIGS[lens_id]
                source_kind = "strategy_lens"
        views = [copy.deepcopy(dict(view)) for view in view_factory(input_data)]

    actual_view_ids = tuple(str(view.get("id") or "") for view in views)
    if not views:
        validation_errors.append("proposal must include at least one view")
    elif any(not vid.strip() for vid in actual_view_ids):
        validation_errors.append("every proposal view must declare a non-empty id")
    elif len(set(actual_view_ids)) != len(actual_view_ids):
        validation_errors.append(f"proposal view ids must be unique; got {list(actual_view_ids)}")
    if effective_required_view_ids is not None and actual_view_ids != effective_required_view_ids:
        validation_errors.append(
            f"proposal view ids {list(actual_view_ids)} do not match expected view set {list(effective_required_view_ids)}"
        )

    for view_index, view in enumerate(views):
        widgets = view.get("widgets") or []
        if not isinstance(widgets, list):
            validation_errors.append(f"views[{view_index}].widgets must be an array")
            continue
        resolved_widgets: list[dict[str, Any]] = []
        for widget_index, raw_widget in enumerate(widgets):
            path = f"views[{view_index}].widgets[{widget_index}]"
            if not isinstance(raw_widget, dict):
                validation_errors.append(f"{path} must be an object")
                continue
            resolved = _resolve_widget_renderer(
                raw_widget,
                widget_registry=widget_registry,
                registry_version=effective_registry_version,
                supported_renderers=effective_supported_renderers,
                renderer_fallbacks=renderer_fallbacks,
                supported_fallbacks=supported_fallbacks,
                component_task_requests=component_task_requests,
                resolution_states=resolution_states,
                validation_errors=validation_errors,
                path=path,
            )
            if resolved is None:
                continue
            errors = _validate_widget_registry_rules(
                resolved,
                widget_registry=widget_registry,
                registry_version=effective_registry_version,
                supported_renderers=effective_supported_renderers,
                allowed_data_sources=effective_allowed_sources,
                resolution_states=resolution_states,
                path=path,
            )
            errors.extend(str(error) for error in validate_widget(resolved))
            if errors:
                validation_errors.extend(errors)
                continue
            resolved_widgets.append(resolved)
        view["widgets"] = resolved_widgets
        view["widgetCount"] = len(resolved_widgets)
        view.setdefault("warnings", [])

    if component_task_requests:
        validation_warnings.append(
            "One or more requested widget renderers need a new component task before production rendering."
        )
    if validation_errors or component_task_requests:
        blocking_reasons.extend(validation_errors)
        if component_task_requests and not blocking_reasons:
            blocking_reasons.append(
                "One or more requested widget renderers are not supported by the current Trading Room runtime."
            )
        return WorkspaceGenerationResult(
            status="blocked",
            proposal=None,
            blocking_reasons=blocking_reasons,
            validation_errors=validation_errors,
            validation_warnings=validation_warnings,
            component_task_requests=component_task_requests,
            supported_fallbacks=supported_fallbacks,
            evidence_refs=evidence_refs,
            data_freshness=data_freshness,
            source_kind=source_kind,
            strategy_lens=resolved_lens.lens_id if resolved_lens else input_data.strategy_lens,
            template_ref=template_ref,
            registry_version=effective_registry_version,
            registry_checksum=effective_registry_checksum,
            resolution_states=resolution_states,
        )

    personalization, personalization_warnings = _sanitize_personalization(
        input_data.personalization_hints
    )
    validation_warnings.extend(personalization_warnings)
    data_availability = _build_data_availability(
        views,
        evidence_refs=evidence_refs,
        data_freshness=data_freshness,
    )
    source_statuses = {
        row["dataSource"]: row["status"] for row in data_availability["sources"]
    }
    used_sources: set[str] = set()
    for view in views:
        widget_statuses: list[str] = []
        for widget in view.get("widgets") or []:
            src = str(widget.get("dataSource") or "")
            if src:
                used_sources.add(src)
            status = source_statuses.get(src, "missing")
            widget["dataAvailability"] = status
            widget_statuses.append(status)
        view["dataAvailability"] = _aggregate_availability(widget_statuses)

    resolved_rationale_key, resolved_rationale = _resolve_proposal_rationale(
        rationale_key=rationale_key,
        rationale=rationale,
        lens=resolved_lens,
        template=resolved_template,
    )
    warning_codes, warnings = _resolve_proposal_warnings(
        base_warning_codes=base_warning_codes,
        base_warnings=base_warnings,
        lens=resolved_lens,
        template=resolved_template,
        used_sources=used_sources,
        extra_warning_codes=extra_warning_codes,
        extra_warnings=extra_warnings,
        validation_warnings=validation_warnings,
        personalization_warnings=personalization_warnings,
    )

    proposal = {
        "strategyId": input_data.strategy_id,
        "strategyVersion": input_data.strategy_version,
        "proposalId": input_data.proposal_id,
        "generatedAt": input_data.generated_at,
        "status": "preview",
        "views": views,
        "rationaleKey": resolved_rationale_key,
        "rationale": resolved_rationale,
        "dataAvailability": data_availability,
        "warningCodes": warning_codes,
        "warnings": warnings,
        "personalizationApplied": {
            "status": "applied" if personalization else "not_applied",
            "items": [
                {"key": str(key), "value": value}
                for key, value in sorted(personalization.items())
            ],
        },
    }
    return WorkspaceGenerationResult(
        status="completed",
        proposal=proposal,
        validation_warnings=validation_warnings,
        supported_fallbacks=supported_fallbacks,
        evidence_refs=evidence_refs,
        data_freshness=data_freshness,
        source_kind=source_kind,
        strategy_lens=resolved_lens.lens_id if resolved_lens else input_data.strategy_lens,
        template_ref=template_ref,
        registry_version=effective_registry_version,
        registry_checksum=effective_registry_checksum,
        resolution_states=resolution_states,
    )


def _resolve_proposal_rationale(
    *,
    rationale_key: str | None,
    rationale: str | None,
    lens: StrategyLensConfig | None,
    template: InstalledWorkspaceTemplateInput | None,
) -> tuple[str, str]:
    if rationale_key and rationale:
        return rationale_key, rationale
    if template is not None:
        key = rationale_key or template.rationale_key or "agora.tradingRoom.proposal.template.rationale"
        text = rationale or template.rationale or (
            f"Generated from installed Workspace Template {template.template_id} "
            f"(release {template.release_version}) validated against the pinned widget registry."
        )
        return key, text
    if lens is not None:
        return rationale_key or lens.rationale_key, rationale or lens.rationale
    return (
        rationale_key or "agora.tradingRoom.proposal.rationale",
        rationale
        or "Generated Trading Room workspace proposal validated against the pinned widget registry.",
    )


def _resolve_proposal_warnings(
    *,
    base_warning_codes: Sequence[str] | None,
    base_warnings: Sequence[str] | None,
    lens: StrategyLensConfig | None,
    template: InstalledWorkspaceTemplateInput | None,
    used_sources: set[str],
    extra_warning_codes: Sequence[str],
    extra_warnings: Sequence[str],
    validation_warnings: Sequence[str],
    personalization_warnings: Sequence[str],
) -> tuple[list[str], list[str]]:
    codes: list[str] = []
    messages: list[str] = []

    def _add(code: str | None, msg: str | None) -> None:
        if code and code not in codes:
            codes.append(code)
        if msg and msg not in messages:
            messages.append(msg)

    if base_warning_codes is not None or base_warnings is not None:
        for code in base_warning_codes or ():
            _add(str(code), None)
        for msg in base_warnings or ():
            _add(None, str(msg))
    else:
        _add("decision_support_only", DECISION_SUPPORT_WARNING)
        if lens is not None:
            for code in lens.warning_codes:
                _add(code, None)
            for msg in lens.warnings:
                _add(None, msg)
        elif template is not None:
            for code in template.warning_codes:
                _add(code, None)
            for msg in template.warnings:
                _add(None, msg)
        if used_sources & _ASSOCIATION_DATA_SOURCES:
            _add("statistical_association_only", STATISTICAL_ASSOCIATION_WARNING)

    for code in extra_warning_codes:
        _add(code, None)
    if personalization_warnings:
        _add("unsafe_personalization_ignored", None)
    for msg in extra_warnings:
        _add(None, msg)
    for msg in validation_warnings:
        _add(None, msg)
    return codes, messages


def _validate_installed_template_pin(
    template: InstalledWorkspaceTemplateInput,
    *,
    registry_version: str,
    registry_checksum: str | None,
    widget_registry: Mapping[str, Mapping[str, Any]],
) -> tuple[list[str], list[str], list[str], list[dict[str, Any]]]:
    errors: list[str] = []
    warnings: list[str] = []
    warning_codes: list[str] = []
    resolutions: list[dict[str, Any]] = []

    if not template.template_id:
        errors.append("installed template requires a non-empty templateId")
    if not template.release_id:
        errors.append("installed template requires a non-empty releaseId")
    if not is_pinned_version(template.release_version):
        errors.append(
            f"library_unpinned_dependency_rejected: installed template releaseVersion "
            f"{template.release_version!r} must be an exact pinned version"
        )

    state = template.publication_state
    if state == "revoked":
        msg = (
            f"library_release_revoked: installed template release {template.release_id!r} "
            f"is revoked and cannot be activated"
        )
        errors.append(msg)
        resolutions.append({
            "path": "installed_template",
            "templateId": template.template_id,
            "releaseId": template.release_id,
            "state": "revoked_template",
            "reason": msg,
        })
    elif state == "unlisted":
        msg = (
            f"library_release_unlisted: unlisted template release {template.release_id!r} "
            f"cannot create a new workspace proposal"
        )
        errors.append(msg)
        resolutions.append({
            "path": "installed_template",
            "templateId": template.template_id,
            "releaseId": template.release_id,
            "state": "unlisted_template",
            "reason": msg,
        })
    elif state == "deprecated":
        if not template.acknowledge_deprecation:
            msg = (
                f"library_release_deprecated_ack_required: deprecated template release "
                f"{template.release_id!r} requires explicit acknowledgement before preview"
            )
            errors.append(msg)
            resolutions.append({
                "path": "installed_template",
                "templateId": template.template_id,
                "releaseId": template.release_id,
                "state": "deprecated_template_unacknowledged",
                "reason": msg,
            })
        else:
            warning_codes.append("deprecated_template_release")
            warnings.append(
                f"Installed template release {template.release_id} ({template.release_version}) is deprecated; consider upgrading after preview."
            )
    elif state != "published":
        errors.append(f"installed template publicationState {state!r} is not supported")

    if not is_pinned_version(template.registry_version):
        msg = (
            f"library_unpinned_dependency_rejected: installed template registryVersion "
            f"{template.registry_version!r} must be pinned"
        )
        errors.append(msg)
        resolutions.append({
            "path": "installed_template.registryVersion",
            "state": "incompatible_registry",
            "reason": msg,
        })
    elif template.registry_version != registry_version:
        msg = (
            f"library_schema_or_registry_incompatible: installed template pins "
            f"{template.registry_version!r}, expected {registry_version!r}"
        )
        errors.append(msg)
        resolutions.append({
            "path": "installed_template.registryVersion",
            "state": "incompatible_registry",
            "reason": msg,
        })

    if template.registry_checksum is not None:
        if not _SHA256_RE.match(template.registry_checksum):
            msg = "installed template registryChecksum must be formatted as sha256:<64-hex>"
            errors.append(msg)
            resolutions.append({
                "path": "installed_template.registryChecksum",
                "state": "incompatible_registry",
                "reason": msg,
            })
        elif registry_checksum is None:
            msg = "cannot verify installed template registryChecksum without a pinned registry checksum"
            errors.append(msg)
            resolutions.append({
                "path": "installed_template.registryChecksum",
                "state": "incompatible_registry",
                "reason": msg,
            })
        elif template.registry_checksum != registry_checksum:
            msg = (
                "library_schema_or_registry_incompatible: installed template registryChecksum "
                "does not match the pinned canonical widget registry"
            )
            errors.append(msg)
            resolutions.append({
                "path": "installed_template.registryChecksum",
                "state": "incompatible_registry",
                "reason": msg,
            })

    if template.dependency_lock is not None:
        lock_reg = template.dependency_lock.get("registry")
        if isinstance(lock_reg, Mapping):
            lock_ver = lock_reg.get("registry_version", lock_reg.get("version"))
            lock_sum = lock_reg.get("registry_checksum", lock_reg.get("checksum"))
            if lock_ver is not None:
                if not is_pinned_version(lock_ver) or str(lock_ver).strip() != registry_version:
                    errors.append(
                        f"library_schema_or_registry_incompatible: dependency_lock.registry version "
                        f"{lock_ver!r} does not match pinned {registry_version!r}"
                    )
            if lock_sum is not None and registry_checksum is not None:
                norm_sum = str(lock_sum).strip()
                if norm_sum != registry_checksum:
                    errors.append(
                        "library_schema_or_registry_incompatible: dependency_lock.registry checksum mismatch"
                    )

        for idx, plugin_pin in enumerate(template.dependency_lock.get("plugins") or ()):
            if not isinstance(plugin_pin, Mapping):
                errors.append(f"dependency_lock.plugins[{idx}] must be an object")
                continue
            p_ver = plugin_pin.get("plugin_version")
            host_ver = plugin_pin.get("host_api_version")
            digest = str(plugin_pin.get("artifact_digest") or "")
            if not is_pinned_version(p_ver) or not is_pinned_version(host_ver):
                errors.append(
                    f"library_unpinned_dependency_rejected: dependency_lock.plugins[{idx}] requires exact plugin_version and host_api_version"
                )
            if not _SHA256_RE.match(digest):
                errors.append(
                    f"dependency_lock.plugins[{idx}].artifact_digest must be sha256:<64-hex>"
                )
            wt = str(plugin_pin.get("widget_type") or "")
            if wt and wt in widget_registry:
                entry = widget_registry[wt]
                desc = entry.get("plugin") if isinstance(entry, Mapping) else None
                if not isinstance(desc, Mapping):
                    errors.append(
                        f"dependency_lock.plugins[{idx}]: widget type {wt!r} has no plugin descriptor in {registry_version}"
                    )
                else:
                    for key in ("plugin_id", "plugin_version", "artifact_digest", "host_api_version"):
                        if key in plugin_pin and plugin_pin[key] != desc.get(key):
                            errors.append(
                                f"dependency_lock.plugins[{idx}].{key} does not match pinned registry descriptor"
                            )

        for idx, rule_pin in enumerate(template.dependency_lock.get("factor_rules") or ()):
            if not isinstance(rule_pin, Mapping):
                errors.append(f"dependency_lock.factor_rules[{idx}] must be an object")
                continue
            if not is_pinned_version(rule_pin.get("rule_version")):
                errors.append(
                    f"library_unpinned_dependency_rejected: dependency_lock.factor_rules[{idx}].rule_version must be pinned"
                )

    return errors, warnings, warning_codes, resolutions


def _resolve_widget_renderer(
    widget: Mapping[str, Any],
    *,
    widget_registry: Mapping[str, Mapping[str, Any]],
    registry_version: str,
    supported_renderers: frozenset[str],
    renderer_fallbacks: Mapping[str, Mapping[str, Any]],
    supported_fallbacks: list[dict[str, Any]],
    component_task_requests: list[dict[str, Any]],
    resolution_states: list[dict[str, Any]],
    validation_errors: list[str],
    path: str,
) -> dict[str, Any] | None:
    widget_type = str(widget.get("widgetType") or "")
    widget_id = str(widget.get("id") or "")
    data_source = str(widget.get("dataSource") or "")
    entry = widget_registry.get(widget_type)

    if entry is not None:
        release = entry.get("release") if isinstance(entry.get("release"), Mapping) else {}
        release_state = str(release.get("state") or "").strip().lower()
        if release_state == "revoked":
            msg = f"{path}: widget type {widget_type!r} is revoked in {registry_version}"
            resolution_states.append({
                "path": path,
                "widgetId": widget_id,
                "widgetType": widget_type,
                "dataSource": data_source,
                "state": "revoked_widget",
                "reason": msg,
            })
            validation_errors.append(msg)
            return None

    renderer = str((entry or {}).get("renderer") or "")
    if entry and renderer in supported_renderers:
        return copy.deepcopy(dict(widget))

    fallback = renderer_fallbacks.get(widget_type)
    if fallback:
        candidate = _apply_fallback(widget, fallback)
        reason = f"renderer {renderer or '<missing>'} is not supported by the Trading Room renderer allowlist"
        supported_fallbacks.append({
            "path": path,
            "originalWidgetType": widget_type,
            "fallbackWidgetType": candidate.get("widgetType"),
            "fallbackChartKind": (candidate.get("chartSpec") or {}).get("kind"),
            "reason": reason,
        })
        resolution_states.append({
            "path": path,
            "widgetId": widget_id,
            "widgetType": widget_type,
            "fallbackWidgetType": candidate.get("widgetType"),
            "dataSource": candidate.get("dataSource"),
            "state": "fallback_applied",
            "reason": reason,
        })
        return candidate

    if entry is None:
        msg = f"{path}: widget type {widget_type!r} not found in {registry_version}"
        resolution_states.append({
            "path": path,
            "widgetId": widget_id,
            "widgetType": widget_type,
            "dataSource": data_source,
            "state": "unregistered_widget",
            "reason": msg,
        })
        validation_errors.append(msg)
        return None

    reason = "No supported ChartSpec fallback is registered for this widget renderer."
    component_task_requests.append({
        "path": path,
        "requestedWidgetType": widget_type,
        "requestedRenderer": renderer or "<missing>",
        "reason": reason,
        "componentTaskType": "frontend_widget_renderer",
    })
    resolution_states.append({
        "path": path,
        "widgetId": widget_id,
        "widgetType": widget_type,
        "requestedRenderer": renderer or "<missing>",
        "dataSource": data_source,
        "state": "unsupported_renderer",
        "reason": reason,
    })
    return None


def _apply_fallback(widget: Mapping[str, Any], fallback: Mapping[str, Any]) -> dict[str, Any]:
    candidate = copy.deepcopy(dict(widget))
    if fallback.get("widgetType"):
        candidate["widgetType"] = fallback["widgetType"]
    if fallback.get("title"):
        candidate["title"] = fallback["title"]
    if fallback.get("purpose"):
        candidate["purpose"] = fallback["purpose"]
    if fallback.get("whyIncluded"):
        candidate["whyIncluded"] = fallback["whyIncluded"]
    else:
        candidate["whyIncluded"] = (
            f"{candidate.get('whyIncluded', '')} Supported renderer fallback applied.".strip()
        )
    if fallback.get("dataSource"):
        candidate["dataSource"] = fallback["dataSource"]
    chart_spec = copy.deepcopy(candidate.get("chartSpec") or {})
    if fallback.get("chartKind"):
        chart_spec["kind"] = fallback["chartKind"]
    chart_spec.setdefault("spec_version", "1.0")
    chart_spec.setdefault("encodings", {})
    chart_spec.setdefault("transforms", [])
    chart_spec.setdefault("tooltip_fields", [])
    chart_spec.setdefault("thresholds", [])
    chart_spec.setdefault("click_action", {"kind": "request_widget_revision"})
    chart_spec.setdefault("options", {})
    candidate["chartSpec"] = chart_spec
    return candidate


def _validate_chart_spec_against_entry(
    chart_spec: Any,
    *,
    entry: Mapping[str, Any],
    widget_type: str,
    path: str,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(chart_spec, Mapping):
        return [f"{path}.chartSpec must be an object"]

    spec_version = str(chart_spec.get("spec_version") or "1.0")
    allowed_chart_kinds = set(entry.get("allowed_chart_kinds") or [])
    allowed_transforms = set(entry.get("allowed_transforms") or [])
    allowed_interactions = set(entry.get("allowed_interactions") or [])

    if spec_version == "1.0":
        chart_kind = str(chart_spec.get("kind") or "")
        if chart_kind not in allowed_chart_kinds:
            errors.append(
                f"{path}: chart kind {chart_kind!r} is not allowed for widget type {widget_type!r}"
            )
        for t in chart_spec.get("transforms") or []:
            t_type = t.get("type") if isinstance(t, Mapping) else None
            if t_type and allowed_transforms and t_type not in allowed_transforms:
                errors.append(
                    f"{path}: transform {t_type!r} is not allowed for widget type {widget_type!r}"
                )
        click_action = chart_spec.get("click_action")
        if isinstance(click_action, Mapping):
            click_kind = str(click_action.get("kind") or "")
            if click_kind in FORBIDDEN_INTERACTIONS:
                errors.append(f"{path}: click_action {click_kind!r} is forbidden")
        return errors

    if spec_version == "2.0":
        root = chart_spec.get("chart")
        if not isinstance(root, Mapping):
            return [f"{path}.chartSpec.chart must be an object for ChartSpec 2.0"]
        comp = entry.get("allowed_composition") or {}
        node_ids: list[str] = []
        leaf_count = [0]
        max_depth = [0]

        def _visit(node: Any, depth: int) -> None:
            if not isinstance(node, Mapping):
                errors.append(f"{path}.chartSpec.chart contains a non-object node")
                return
            max_depth[0] = max(max_depth[0], depth)
            nid = node.get("node_id")
            if isinstance(nid, str):
                node_ids.append(nid)
            nt = node.get("node_type")
            if nt in ("layer", "facet", "concat") and not comp.get(nt):
                errors.append(
                    f"{path}: composition {nt!r} is not allowed for widget type {widget_type!r}"
                )
            if nt == "leaf":
                leaf_count[0] += 1
                kind = str(node.get("kind") or "")
                if kind not in allowed_chart_kinds:
                    errors.append(
                        f"{path}: chart kind {kind!r} is not allowed for widget type {widget_type!r}"
                    )
                for t in node.get("transforms") or []:
                    t_type = t.get("type") if isinstance(t, Mapping) else None
                    if t_type and allowed_transforms and t_type not in allowed_transforms:
                        errors.append(
                            f"{path}: transform {t_type!r} is not allowed for widget type {widget_type!r}"
                        )
            elif nt == "facet":
                _visit(node.get("child"), depth + 1)
            elif nt in ("layer", "concat"):
                for child in node.get("children") or []:
                    _visit(child, depth + 1)
            else:
                errors.append(f"{path}: unsupported ChartSpec 2.0 node_type {nt!r}")

        _visit(root, 1)
        if max_depth[0] > MAX_CHART_DEPTH:
            errors.append(f"{path}: ChartSpec composition depth {max_depth[0]} exceeds {MAX_CHART_DEPTH}")
        if leaf_count[0] > MAX_CHART_LEAVES:
            errors.append(f"{path}: ChartSpec leaf count {leaf_count[0]} exceeds {MAX_CHART_LEAVES}")
        if len(set(node_ids)) != len(node_ids):
            errors.append(f"{path}: ChartSpec node_id values must be unique")
        for it in chart_spec.get("interactions") or []:
            kind = it.get("kind") if isinstance(it, Mapping) else None
            if kind in FORBIDDEN_INTERACTIONS:
                errors.append(f"{path}: ChartSpec interaction {kind!r} is forbidden")
            elif allowed_interactions and kind not in allowed_interactions:
                errors.append(
                    f"{path}: ChartSpec interaction {kind!r} is not allowed for widget type {widget_type!r}"
                )
        return errors

    return [f"{path}: unsupported chartSpec.spec_version {spec_version!r}"]


def _validate_widget_registry_rules(
    widget: Mapping[str, Any],
    *,
    widget_registry: Mapping[str, Mapping[str, Any]],
    registry_version: str,
    supported_renderers: frozenset[str],
    allowed_data_sources: frozenset[str] | None,
    resolution_states: list[dict[str, Any]],
    path: str,
) -> list[str]:
    errors: list[str] = []
    widget_type = str(widget.get("widgetType") or "")
    widget_id = str(widget.get("id") or "")
    data_source = str(widget.get("dataSource") or "")
    entry = widget_registry.get(widget_type)
    if not entry:
        msg = f"{path}: widget type {widget_type!r} not found in {registry_version}"
        resolution_states.append({
            "path": path,
            "widgetId": widget_id,
            "widgetType": widget_type,
            "dataSource": data_source,
            "state": "unregistered_widget",
            "reason": msg,
        })
        return [msg]

    release = entry.get("release") if isinstance(entry.get("release"), Mapping) else {}
    release_state = str(release.get("state") or "").strip().lower()
    if release_state == "revoked":
        msg = f"{path}: widget type {widget_type!r} is revoked in {registry_version}"
        resolution_states.append({
            "path": path,
            "widgetId": widget_id,
            "widgetType": widget_type,
            "dataSource": data_source,
            "state": "revoked_widget",
            "reason": msg,
        })
        errors.append(msg)
    elif entry.get("status") != "active" or (release_state and release_state != "active"):
        msg = f"{path}: widget type {widget_type!r} is not active in {registry_version}"
        resolution_states.append({
            "path": path,
            "widgetId": widget_id,
            "widgetType": widget_type,
            "dataSource": data_source,
            "state": "inactive_widget",
            "reason": msg,
        })
        errors.append(msg)

    renderer = str(entry.get("renderer") or "")
    if renderer not in supported_renderers:
        errors.append(f"{path}: renderer {renderer!r} is not supported")

    renderer_adapter = widget.get("rendererAdapter", widget.get("renderer_adapter"))
    allowed_adapters = entry.get("allowed_renderer_adapters")
    if renderer_adapter is not None and allowed_adapters is not None:
        if renderer_adapter not in allowed_adapters:
            errors.append(
                f"{path}: renderer adapter {renderer_adapter!r} is not allowed for widget type {widget_type!r}"
            )

    if renderer == "plugin":
        desc = entry.get("plugin") if isinstance(entry.get("plugin"), Mapping) else None
        if desc is None:
            errors.append(f"{path}: plugin widget type {widget_type!r} lacks a registry plugin descriptor")
        elif isinstance(widget.get("plugin"), Mapping):
            for key in ("plugin_id", "plugin_version", "artifact_digest", "host_api_version"):
                if widget["plugin"].get(key) != desc.get(key):
                    errors.append(f"{path}: plugin.{key} does not match pinned {registry_version} descriptor")
        if "chartSpec" in widget and desc is not None and not desc.get("accepts_chart_spec"):
            errors.append(f"{path}: plugin widget type {widget_type!r} does not declare accepts_chart_spec")
        elif "chartSpec" in widget:
            errors.extend(
                _validate_chart_spec_against_entry(
                    widget.get("chartSpec"),
                    entry=entry,
                    widget_type=widget_type,
                    path=path,
                )
            )
    else:
        errors.extend(
            _validate_chart_spec_against_entry(
                widget.get("chartSpec"),
                entry=entry,
                widget_type=widget_type,
                path=path,
            )
        )

    entry_allowed_sources = set(entry.get("allowed_data_sources") or [])
    if data_source not in entry_allowed_sources:
        errors.append(
            f"{path}: data source {data_source!r} is not allowed for widget type {widget_type!r}"
        )
    elif allowed_data_sources is not None and data_source not in allowed_data_sources:
        msg = (
            f"{path}: data capability {data_source!r} is not authorized in the current workspace access context"
        )
        resolution_states.append({
            "path": path,
            "widgetId": widget_id,
            "widgetType": widget_type,
            "dataSource": data_source,
            "state": "denied_data_source",
            "reason": msg,
        })
        errors.append(msg)

    allowed_interactions = set(entry.get("allowed_interactions") or [])
    for interaction in widget.get("interactions") or []:
        kind = interaction.get("kind") if isinstance(interaction, dict) else None
        if kind in FORBIDDEN_INTERACTIONS:
            errors.append(f"{path}: interaction {kind!r} is forbidden")
        elif kind not in allowed_interactions:
            errors.append(
                f"{path}: interaction {kind!r} is not allowed for widget type {widget_type!r}"
            )

    widget_sensitivity = str(widget.get("sensitivity") or "")
    entry_sensitivity = str(entry.get("sensitivity") or "")
    if entry_sensitivity and (
        _SENSITIVITY_RANK.get(widget_sensitivity, -1) < _SENSITIVITY_RANK.get(entry_sensitivity, 0)
    ):
        errors.append(
            f"{path}: widget sensitivity {widget_sensitivity!r} is lower than registry minimum {entry_sensitivity!r}"
        )

    query = widget.get("query") if isinstance(widget.get("query"), Mapping) else {}
    limit = query.get("limit")
    if isinstance(limit, int) and not isinstance(limit, bool):
        if limit > 10000:
            errors.append(f"{path}: query.limit {limit} exceeds maximum 10000")
        chart_kind = str((widget.get("chartSpec") or {}).get("kind") or "")
        if chart_kind in {"network", "sankey"} and limit > 500:
            errors.append(f"{path}: {chart_kind} query.limit {limit} exceeds 500-node maximum")

    try:
        serialized_bytes = len(json.dumps(widget, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        if serialized_bytes > MAX_WIDGET_BYTES:
            errors.append(f"{path}: widget configuration exceeds {MAX_WIDGET_BYTES} bytes")
    except TypeError:
        errors.append(f"{path}: widget configuration must be JSON-serializable")

    bad_authority = _first_forbidden_authority_key(widget)
    if bad_authority:
        errors.append(f"{path}: forbidden authority field {bad_authority!r} detected")

    forbidden = _first_forbidden_content(widget)
    if forbidden:
        errors.append(f"{path}: forbidden executable content pattern {forbidden!r} detected")
    return errors


def _first_forbidden_authority_key(value: Any, path: str = "") -> str | None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_text = str(key)
            if key_text.lower() in FORBIDDEN_AUTHORITY_KEYS:
                return f"{path}.{key_text}" if path else key_text
            nested = _first_forbidden_authority_key(item, f"{path}.{key_text}" if path else key_text)
            if nested:
                return nested
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            nested = _first_forbidden_authority_key(item, f"{path}[{idx}]")
            if nested:
                return nested
    return None


def _first_forbidden_content(value: Any) -> str | None:
    try:
        serialized = json.dumps(value, sort_keys=True, ensure_ascii=False).lower()
    except TypeError:
        serialized = str(value).lower()
    for pattern in FORBIDDEN_CONTENT_PATTERNS:
        if pattern in serialized:
            return pattern
    return None


def _sanitize_personalization(
    personalization_hints: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    sanitized: dict[str, Any] = {}
    dropped: list[str] = []
    for key, value in (personalization_hints or {}).items():
        key_text = str(key)
        if (
            key_text in FORBIDDEN_PERSONALIZATION_KEYS
            or key_text.lower() in FORBIDDEN_AUTHORITY_KEYS
            or _first_forbidden_content(value)
        ):
            dropped.append(key_text)
            continue
        sanitized[key_text] = value
    warnings = []
    if dropped:
        warnings.append(f"Unsafe personalization hints ignored: {sorted(dropped)}")
    return sanitized, warnings


def _build_data_availability(
    views: Sequence[Mapping[str, Any]],
    *,
    evidence_refs: Sequence[str],
    data_freshness: Mapping[str, Any],
) -> dict[str, Any]:
    ordered_sources: list[str] = []
    for view in views:
        for widget in view.get("widgets") or []:
            data_source = str(widget.get("dataSource") or "")
            if data_source and data_source not in ordered_sources:
                ordered_sources.append(data_source)

    source_rows = [
        _source_availability(source, evidence_refs=evidence_refs, data_freshness=data_freshness)
        for source in ordered_sources
    ]
    status = _aggregate_availability([row["status"] for row in source_rows])
    return {"status": status, "sources": source_rows}


def _aggregate_availability(statuses: Sequence[str]) -> str:
    status_set = set(statuses)
    if status_set == {"full"}:
        return "full"
    if not status_set or status_set == {"missing"}:
        return "missing"
    return "partial"


def _source_availability(
    data_source: str,
    *,
    evidence_refs: Sequence[str],
    data_freshness: Mapping[str, Any],
) -> dict[str, str]:
    freshness = data_freshness.get(data_source)
    status = "missing"
    reason_parts: list[str] = []
    if isinstance(freshness, Mapping):
        requested_status = str(freshness.get("status") or freshness.get("state") or "").strip().lower()
        wired = freshness.get("wired")
        row_count = freshness.get("rowCount", freshness.get("row_count"))
        if wired is False or requested_status in {"unavailable", "missing", "not_wired", "not_configured"}:
            status = "missing"
        elif requested_status in {"partial", "degraded", "stale"}:
            status = "partial"
        elif requested_status in {"complete", "full", "healthy", "ok", "read_ok"}:
            status = "full"
        elif wired is True and isinstance(row_count, int):
            status = "full" if row_count > 0 else "partial"
        elif wired is True:
            status = "partial"
        if freshness.get("reason"):
            reason_parts.append(str(freshness["reason"]))
        if isinstance(row_count, int):
            reason_parts.append(f"rowCount={row_count}")
        for key in ("asOf", "as_of", "dataCutoff", "data_cutoff", "lag"):
            if freshness.get(key):
                reason_parts.append(f"{key}={freshness[key]}")
    elif freshness:
        reason_parts.append(f"freshness={freshness}")
        status = "partial"
    else:
        reason_parts.append("source health not reported; backing surface is not confirmed wired")
    if evidence_refs:
        reason_parts.append("evidenceRefs=" + ",".join(evidence_refs[:5]))
    return {
        "dataSource": data_source,
        "status": status,
        "reasonCode": "strategy_projection_freshness",
        "reason": "; ".join(reason_parts),
    }


def _normalized_string_list(values: Sequence[Any]) -> list[str]:
    return [str(value).strip() for value in values if str(value).strip()]
