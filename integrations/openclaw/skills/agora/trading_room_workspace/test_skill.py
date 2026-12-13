"""Tests for the Trading Room workspace generator skill (WP-3 generalized view_factory)."""
from __future__ import annotations

import copy
from typing import Any

from integrations.openclaw.skills.agora.trading_room_workspace import (
    STRATEGY_LENS_CONFIGS,
    WINNER_BRANCH_VIEW_IDS,
    InstalledWorkspaceTemplateInput,
    WorkspaceGenerationInput,
    generate_trading_room_workspace_proposal,
    list_strategy_lenses,
)
from services.control_plane.bff.agora.widget_registry import (
    DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS,
    load_registry,
)


def _registry() -> dict[str, dict[str, Any]]:
    return {
        "candidate_table": {
            "renderer": "chart_spec",
            "allowed_renderer_adapters": ["echarts"],
            "allowed_chart_kinds": ["table", "bar"],
            "allowed_data_sources": [
                "agora.candidate.members",
                "winner_branch.score_breakdown",
                "winner_branch.related_branch_flow",
            ],
            "allowed_interactions": ["open_candidate", "request_widget_revision"],
            "sensitivity": "user_private",
            "status": "active",
            "release": {"state": "active"},
        },
        "unsupported_graph": {
            "renderer": "custom_react",
            "allowed_chart_kinds": ["network"],
            "allowed_data_sources": ["agora.candidate.members"],
            "allowed_interactions": ["open_candidate", "request_widget_revision"],
            "sensitivity": "user_private",
            "status": "active",
            "release": {"state": "active"},
        },
        "revoked_panel": {
            "renderer": "chart_spec",
            "allowed_chart_kinds": ["table"],
            "allowed_data_sources": ["agora.candidate.members"],
            "allowed_interactions": ["request_widget_revision"],
            "sensitivity": "user_private",
            "status": "revoked",
            "release": {"state": "revoked"},
        },
    }


def _widget(**overrides: Any) -> dict[str, Any]:
    widget = {
        "id": "candidate_table",
        "widgetType": "candidate_table",
        "title": "Candidate Table",
        "purpose": "Compare candidates.",
        "whyIncluded": "Required for candidate review.",
        "dataSource": "agora.candidate.members",
        "query": {"filters": {}, "sort": {}, "limit": 100, "window": "20d"},
        "chartSpec": {
            "spec_version": "1.0",
            "kind": "table",
            "encodings": {},
            "transforms": [],
            "tooltip_fields": [],
            "thresholds": [],
            "click_action": {"kind": "request_widget_revision"},
            "options": {},
        },
        "interactions": [{"kind": "open_candidate"}, {"kind": "request_widget_revision"}],
        "placement": {"x": 0, "y": 0, "width": 4, "height": 3, "minWidth": 2, "minHeight": 2},
        "minSize": {"width": 2, "height": 2},
        "maxSize": {"width": 12, "height": 8},
        "sensitivity": "user_private",
        "visible": True,
    }
    widget.update(overrides)
    return widget


def _view_factory(widget: dict[str, Any]):
    def _factory(_input_data: WorkspaceGenerationInput) -> list[dict[str, Any]]:
        return [
            {
                "id": "test_view",
                "title": "Test View",
                "purpose": "Test generated view.",
                "order": 1,
                "layoutTemplate": "test_grid",
                "widgets": [widget],
            }
        ]

    return _factory


def _no_extra_errors(_widget: dict[str, Any]) -> list[str]:
    return []


def _input(**overrides: Any) -> WorkspaceGenerationInput:
    base = {
        "strategy_id": "strat-wb",
        "strategy_version": "V4",
        "proposal_id": "trp-test",
        "generated_at": "2026-06-29T00:00:00Z",
        "trading_room_ready": True,
    }
    base.update(overrides)
    return WorkspaceGenerationInput(**base)


def _installed_template(
    *,
    registry_version: str,
    registry_checksum: str | None,
    **overrides: Any,
) -> InstalledWorkspaceTemplateInput:
    v2_widget = _widget(
        id="tpl_breakout_queue",
        widgetType="breakout_candidate_queue",
        title="Template Breakout Queue",
        purpose="Track recipient breakout candidates.",
        whyIncluded="Included from installed Workspace Template.",
        dataSource="agora.candidate.members",
        query={
            "filters": {"strategyId": "author-original-strategy", "strategyVersion": "V0"},
            "sort": {},
            "limit": 100,
            "window": "20d",
        },
        interactions=[{"kind": "open_candidate"}, {"kind": "request_widget_revision"}],
    )
    base: dict[str, Any] = {
        "template_id": "tmpl-momentum-starter",
        "release_id": "librel_momentum_1_0_0",
        "release_version": "1.0.0",
        "title": "Momentum Starter Template",
        "registry_version": registry_version,
        "registry_checksum": registry_checksum,
        "publication_state": "published",
        "parameter_slots": {
            "window": {"default": "15d", "required": False},
            "sectorFilter": {"default": "all", "required": False},
        },
        "views": (
            {
                "id": "template_focus",
                "title": "Template Focus View",
                "purpose": "Recipient-bound view from installed template.",
                "order": 1,
                "layoutTemplate": "template_focus_grid",
                "rationale": "Reusable workspace template view.",
                "widgets": [v2_widget],
            },
        ),
    }
    base.update(overrides)
    return InstalledWorkspaceTemplateInput(**base)


def test_generator_preserves_evidence_freshness_and_filters_unsafe_personalization():
    result = generate_trading_room_workspace_proposal(
        _input(
            evidence_refs=["ev-001"],
            data_freshness={
                "agora.candidate.members": {
                    "status": "complete",
                    "dataCutoff": "2026-06-28T23:00:00Z",
                }
            },
            personalization_hints={"density": "compact", "javascript": "alert(1)"},
        ),
        view_factory=_view_factory(_widget()),
        widget_registry=_registry(),
        validate_widget=_no_extra_errors,
    )

    assert result.status == "completed"
    assert result.proposal is not None
    proposal = result.proposal
    assert proposal["rationaleKey"] == "agora.tradingRoom.proposal.rationale"
    # Winner-Branch-only statistical_association_only warning is retired for non-Winner-Branch views.
    assert proposal["warningCodes"] == [
        "decision_support_only",
        "unsafe_personalization_ignored",
    ]
    assert proposal["personalizationApplied"]["items"] == [{"key": "density", "value": "compact"}]
    assert "Unsafe personalization hints ignored" in proposal["warnings"][-1]
    source = proposal["dataAvailability"]["sources"][0]
    assert source["reasonCode"] == "strategy_projection_freshness"
    assert source["status"] == "full"
    assert "ev-001" in source["reason"]
    assert "2026-06-28T23:00:00Z" in source["reason"]
    assert result.meta()["evidenceRefs"] == ["ev-001"]
    assert result.meta()["registryVersion"] == DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS


def test_generator_derives_widget_and_view_availability_from_source_evidence():
    widgets = [
        _widget(id="full", dataSource="agora.candidate.members"),
        _widget(id="degraded", dataSource="winner_branch.score_breakdown"),
        _widget(id="missing", dataSource="winner_branch.related_branch_flow"),
    ]

    def view_factory(_input_data: WorkspaceGenerationInput) -> list[dict[str, Any]]:
        return [{
            "id": "test_view",
            "title": "Test View",
            "purpose": "Test generated view.",
            "order": 1,
            "layoutTemplate": "test_grid",
            "widgets": widgets,
        }]

    result = generate_trading_room_workspace_proposal(
        _input(data_freshness={
            "agora.candidate.members": {"wired": True, "rowCount": 4},
            "winner_branch.score_breakdown": {"status": "degraded", "wired": True},
            "winner_branch.related_branch_flow": {"wired": False},
        }),
        view_factory=view_factory,
        widget_registry=_registry(),
        validate_widget=_no_extra_errors,
        required_view_ids=("test_view",),
    )

    assert result.status == "completed"
    assert result.proposal is not None
    view = result.proposal["views"][0]
    assert [widget["dataAvailability"] for widget in view["widgets"]] == [
        "full",
        "partial",
        "missing",
    ]
    assert view["dataAvailability"] == "partial"
    assert result.proposal["dataAvailability"]["status"] == "partial"
    assert "statistical_association_only" in result.proposal["warningCodes"]


def test_generator_does_not_claim_unreported_source_is_partial():
    result = generate_trading_room_workspace_proposal(
        _input(),
        view_factory=_view_factory(_widget()),
        widget_registry=_registry(),
        validate_widget=_no_extra_errors,
        required_view_ids=("test_view",),
    )

    assert result.status == "completed"
    assert result.proposal is not None
    assert result.proposal["views"][0]["widgets"][0]["dataAvailability"] == "missing"
    assert result.proposal["views"][0]["dataAvailability"] == "missing"
    assert result.proposal["dataAvailability"]["status"] == "missing"


def test_generator_uses_supported_fallback_for_unsupported_renderer():
    result = generate_trading_room_workspace_proposal(
        _input(),
        view_factory=_view_factory(
            _widget(
                widgetType="unsupported_graph",
                chartSpec={**_widget()["chartSpec"], "kind": "network"},
            )
        ),
        widget_registry=_registry(),
        validate_widget=_no_extra_errors,
        required_view_ids=("test_view",),
        renderer_fallbacks={
            "unsupported_graph": {
                "widgetType": "candidate_table",
                "chartKind": "table",
                "title": "Candidate Table Fallback",
                "whyIncluded": "Existing table fallback for unsupported renderer.",
            }
        },
    )

    assert result.status == "completed"
    assert result.proposal is not None
    widget = result.proposal["views"][0]["widgets"][0]
    assert widget["widgetType"] == "candidate_table"
    assert widget["chartSpec"]["kind"] == "table"
    assert result.supported_fallbacks[0]["originalWidgetType"] == "unsupported_graph"
    assert result.resolution_states[0]["state"] == "fallback_applied"
    assert result.component_task_requests == []


def test_generator_returns_component_task_request_without_fallback():
    result = generate_trading_room_workspace_proposal(
        _input(),
        view_factory=_view_factory(
            _widget(
                widgetType="unsupported_graph",
                chartSpec={**_widget()["chartSpec"], "kind": "network"},
            )
        ),
        widget_registry=_registry(),
        validate_widget=_no_extra_errors,
        required_view_ids=("test_view",),
    )

    assert result.status == "blocked"
    assert result.proposal is None
    assert result.component_task_requests[0]["requestedWidgetType"] == "unsupported_graph"
    assert result.component_task_requests[0]["componentTaskType"] == "frontend_widget_renderer"
    assert result.resolution_states[0]["state"] == "unsupported_renderer"


def test_generator_blocks_bad_data_source_and_executable_content():
    bad_widget = _widget(
        dataSource="https://example.invalid/raw",
        chartSpec={**_widget()["chartSpec"], "options": {"formatter": "<script>alert(1)</script>"}},
    )
    result = generate_trading_room_workspace_proposal(
        _input(),
        view_factory=_view_factory(bad_widget),
        widget_registry=_registry(),
        validate_widget=_no_extra_errors,
        required_view_ids=("test_view",),
    )

    assert result.status == "blocked"
    assert any("data source" in error for error in result.validation_errors)
    assert any("forbidden executable content" in error for error in result.validation_errors)


def test_strategy_lenses_validate_against_pinned_widget_registry_v2():
    entries_v2, checksum_v2 = load_registry(DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS)
    lenses = list_strategy_lenses()
    assert len(lenses) >= 2
    assert {"winner_branch", "breakout_momentum", "statistical_arbitrage"} <= set(lenses)

    for lens_id in lenses:
        result = generate_trading_room_workspace_proposal(
            _input(
                strategy_id=f"strat-{lens_id}",
                strategy_lens=lens_id,
                registry_version=DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS,
                registry_checksum=checksum_v2,
            ),
            widget_registry=entries_v2,
            validate_widget=_no_extra_errors,
        )
        assert result.status == "completed", (lens_id, result.validation_errors)
        assert result.proposal is not None
        assert result.proposal["status"] == "preview"
        assert result.source_kind == "strategy_lens"
        assert result.strategy_lens == lens_id
        assert result.meta()["registryVersion"] == "widget_registry.v2"
        assert result.meta()["registryChecksum"] == checksum_v2
        actual_ids = tuple(v["id"] for v in result.proposal["views"])
        assert actual_ids == STRATEGY_LENS_CONFIGS[lens_id].required_view_ids

        if lens_id == "winner_branch":
            assert actual_ids == WINNER_BRANCH_VIEW_IDS
            assert result.proposal["warningCodes"] == [
                "decision_support_only",
                "statistical_association_only",
            ]
        else:
            assert actual_ids != WINNER_BRANCH_VIEW_IDS
            assert result.proposal["warningCodes"] == ["decision_support_only"]


def test_unknown_strategy_lens_is_blocked():
    entries_v2, checksum_v2 = load_registry(DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS)
    result = generate_trading_room_workspace_proposal(
        _input(
            strategy_lens="nonexistent_lens",
            registry_version=DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS,
            registry_checksum=checksum_v2,
        ),
        widget_registry=entries_v2,
        validate_widget=_no_extra_errors,
    )
    assert result.status == "blocked"
    assert result.proposal is None
    assert any("Unknown strategy lens" in err for err in result.validation_errors)


def test_installed_library_template_rebinds_recipient_context_without_mutation():
    entries_v2, checksum_v2 = load_registry(DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS)
    template = _installed_template(
        registry_version="widget_registry.v2",
        registry_checksum=checksum_v2,
        dependency_lock={
            "lock_schema_version": "1.0",
            "registry": {
                "registry_version": "widget_registry.v2",
                "registry_checksum": checksum_v2,
            },
            "factor_rules": [{"rule_ref": "rule.breakout.v1", "rule_version": "1.2.0"}],
        },
    )
    snapshot_before = copy.deepcopy(template.views)

    result = generate_trading_room_workspace_proposal(
        _input(
            strategy_id="strat-recipient-001",
            strategy_version="V9",
            installed_template=template,
            recipient_bindings={"window": "60d", "sectorFilter": "semiconductors"},
            registry_version="widget_registry.v2",
            registry_checksum=checksum_v2,
        ),
        widget_registry=entries_v2,
        validate_widget=_no_extra_errors,
    )

    assert result.status == "completed", result.validation_errors
    assert result.proposal is not None
    assert result.proposal["status"] == "preview"
    assert result.source_kind == "library_template"
    assert result.template_ref is not None
    assert result.template_ref["releaseId"] == "librel_momentum_1_0_0"
    widget = result.proposal["views"][0]["widgets"][0]
    assert widget["query"]["filters"]["strategyId"] == "strat-recipient-001"
    assert widget["query"]["filters"]["strategyVersion"] == "V9"
    assert widget["query"]["filters"]["sectorFilter"] == "semiconductors"
    assert widget["query"]["window"] == "60d"
    # Input template must never be mutated.
    assert template.views == snapshot_before


def test_installed_library_template_rejects_unpinned_revoked_unlisted_and_drifted():
    entries_v2, checksum_v2 = load_registry(DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS)

    unpinned = _installed_template(
        registry_version="widget_registry.v2",
        registry_checksum=checksum_v2,
        release_version="latest",
    )
    res_unpinned = generate_trading_room_workspace_proposal(
        _input(installed_template=unpinned, registry_checksum=checksum_v2),
        widget_registry=entries_v2,
        validate_widget=_no_extra_errors,
    )
    assert res_unpinned.status == "blocked"
    assert any("library_unpinned_dependency_rejected" in e for e in res_unpinned.validation_errors)

    drifted = _installed_template(
        registry_version="widget_registry.v2",
        registry_checksum="sha256:" + "0" * 64,
    )
    res_drifted = generate_trading_room_workspace_proposal(
        _input(installed_template=drifted, registry_checksum=checksum_v2),
        widget_registry=entries_v2,
        validate_widget=_no_extra_errors,
    )
    assert res_drifted.status == "blocked"
    assert any(r["state"] == "incompatible_registry" for r in res_drifted.resolution_states)

    revoked = _installed_template(
        registry_version="widget_registry.v2",
        registry_checksum=checksum_v2,
        publication_state="revoked",
    )
    res_revoked = generate_trading_room_workspace_proposal(
        _input(installed_template=revoked, registry_checksum=checksum_v2),
        widget_registry=entries_v2,
        validate_widget=_no_extra_errors,
    )
    assert res_revoked.status == "blocked"
    assert any(r["state"] == "revoked_template" for r in res_revoked.resolution_states)

    unlisted = _installed_template(
        registry_version="widget_registry.v2",
        registry_checksum=checksum_v2,
        publication_state="unlisted",
    )
    res_unlisted = generate_trading_room_workspace_proposal(
        _input(installed_template=unlisted, registry_checksum=checksum_v2),
        widget_registry=entries_v2,
        validate_widget=_no_extra_errors,
    )
    assert res_unlisted.status == "blocked"
    assert any(r["state"] == "unlisted_template" for r in res_unlisted.resolution_states)

    deprecated = _installed_template(
        registry_version="widget_registry.v2",
        registry_checksum=checksum_v2,
        publication_state="deprecated",
        acknowledge_deprecation=False,
    )
    res_dep_blocked = generate_trading_room_workspace_proposal(
        _input(installed_template=deprecated, registry_checksum=checksum_v2),
        widget_registry=entries_v2,
        validate_widget=_no_extra_errors,
    )
    assert res_dep_blocked.status == "blocked"
    assert any(r["state"] == "deprecated_template_unacknowledged" for r in res_dep_blocked.resolution_states)

    deprecated_ack = _installed_template(
        registry_version="widget_registry.v2",
        registry_checksum=checksum_v2,
        publication_state="deprecated",
        acknowledge_deprecation=True,
    )
    res_dep_ok = generate_trading_room_workspace_proposal(
        _input(installed_template=deprecated_ack, registry_checksum=checksum_v2),
        widget_registry=entries_v2,
        validate_widget=_no_extra_errors,
    )
    assert res_dep_ok.status == "completed"
    assert "deprecated_template_release" in res_dep_ok.proposal["warningCodes"]


def test_installed_template_rejects_author_authority_keys_and_undeclared_bindings():
    entries_v2, checksum_v2 = load_registry(DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS)
    poisoned_widget = _widget(
        id="tpl_poisoned",
        widgetType="breakout_candidate_queue",
        dataSource="agora.candidate.members",
        query={"filters": {"tenant_id": "author-tenant"}, "sort": {}, "limit": 50, "window": "20d"},
        interactions=[{"kind": "open_candidate"}],
    )
    poisoned = _installed_template(
        registry_version="widget_registry.v2",
        registry_checksum=checksum_v2,
        views=(
            {
                "id": "template_focus",
                "title": "Template Focus View",
                "purpose": "Poisoned view.",
                "order": 1,
                "layoutTemplate": "template_focus_grid",
                "widgets": [poisoned_widget],
            },
        ),
    )
    res_poisoned = generate_trading_room_workspace_proposal(
        _input(installed_template=poisoned, registry_checksum=checksum_v2),
        widget_registry=entries_v2,
        validate_widget=_no_extra_errors,
    )
    assert res_poisoned.status == "blocked"
    assert any("forbidden authority" in e for e in res_poisoned.validation_errors)

    valid_tpl = _installed_template(
        registry_version="widget_registry.v2",
        registry_checksum=checksum_v2,
    )
    res_undeclared = generate_trading_room_workspace_proposal(
        _input(
            installed_template=valid_tpl,
            recipient_bindings={"unlistedSlot": "x"},
            registry_checksum=checksum_v2,
        ),
        widget_registry=entries_v2,
        validate_widget=_no_extra_errors,
    )
    assert res_undeclared.status == "blocked"
    assert any("not declared in template parameterSlots" in e for e in res_undeclared.validation_errors)


def test_access_context_denial_and_revoked_widget_produce_explicit_resolution_states():
    entries_v2, checksum_v2 = load_registry(DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS)
    denied = generate_trading_room_workspace_proposal(
        _input(
            strategy_lens="breakout_momentum",
            allowed_data_sources=("agora.strategy.summary", "agora.trading.events"),
            registry_version="widget_registry.v2",
            registry_checksum=checksum_v2,
        ),
        widget_registry=entries_v2,
        validate_widget=_no_extra_errors,
    )
    assert denied.status == "blocked"
    assert denied.proposal is None
    denied_states = [r for r in denied.resolution_states if r["state"] == "denied_data_source"]
    assert denied_states
    assert any(r["dataSource"] == "market.ohlcv" for r in denied_states)
    # Product-safe Agora vocabulary only: no internal URLs or Pantheon/MCP names.
    joined_errors = " ".join(denied.validation_errors).lower()
    assert "pantheon" not in joined_errors
    assert "mcp" not in joined_errors
    assert "/bff/" not in joined_errors

    # Revoked widget cannot be silently replaced by a renderer fallback.
    revoked_res = generate_trading_room_workspace_proposal(
        _input(),
        view_factory=_view_factory(_widget(id="rev1", widgetType="revoked_panel")),
        widget_registry=_registry(),
        validate_widget=_no_extra_errors,
        renderer_fallbacks={
            "revoked_panel": {"widgetType": "candidate_table", "chartKind": "table"}
        },
    )
    assert revoked_res.status == "blocked"
    assert revoked_res.supported_fallbacks == []
    assert any(r["state"] == "revoked_widget" for r in revoked_res.resolution_states)


def test_rejects_unpinned_registry_version_and_sensitivity_downgrade():
    entries_v2, checksum_v2 = load_registry(DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS)
    res_latest = generate_trading_room_workspace_proposal(
        _input(registry_version="latest"),
        widget_registry=entries_v2,
        validate_widget=_no_extra_errors,
    )
    assert res_latest.status == "blocked"
    assert any(r["state"] == "incompatible_registry" for r in res_latest.resolution_states)

    downgraded = _widget(
        id="pos_downgraded",
        widgetType="position_action_queue",
        dataSource="agora.positions.summary",
        interactions=[{"kind": "open_position"}, {"kind": "request_widget_revision"}],
        sensitivity="public_market",
    )
    res_sens = generate_trading_room_workspace_proposal(
        _input(registry_version="widget_registry.v2", registry_checksum=checksum_v2),
        view_factory=_view_factory(downgraded),
        widget_registry=entries_v2,
        validate_widget=_no_extra_errors,
    )
    assert res_sens.status == "blocked"
    assert any("sensitivity" in e for e in res_sens.validation_errors)


def test_chart_spec_v2_composition_validated_against_widget_registry_v2():
    entries_v2, checksum_v2 = load_registry(DEFAULT_REGISTRY_VERSION_FOR_NEW_RECORDS)
    layered_widget = _widget(
        id="layered_price_flow",
        widgetType="branch_flow_price_overlay",
        dataSource="winner_branch.branch_flow_daily",
        interactions=[{"kind": "cross_highlight"}, {"kind": "request_widget_revision"}],
        chartSpec={
            "spec_version": "2.0",
            "chart": {
                "node_type": "layer",
                "node_id": "root",
                "children": [
                    {
                        "node_type": "leaf",
                        "node_id": "price",
                        "kind": "line",
                        "encodings": {
                            "x": {"field": "trade_date", "type": "temporal"},
                            "y": {"field": "close", "type": "quantitative"},
                        },
                    },
                    {
                        "node_type": "leaf",
                        "node_id": "flow",
                        "kind": "area",
                        "encodings": {
                            "x": {"field": "trade_date", "type": "temporal"},
                            "y": {"field": "cumulative_net_value", "type": "quantitative"},
                        },
                    },
                ],
            },
            "interactions": [{"kind": "cross_highlight", "args": {"group_id": "g1"}}],
        },
    )
    ok = generate_trading_room_workspace_proposal(
        _input(registry_version="widget_registry.v2", registry_checksum=checksum_v2),
        view_factory=_view_factory(layered_widget),
        widget_registry=entries_v2,
        validate_widget=_no_extra_errors,
    )
    assert ok.status == "completed", ok.validation_errors

    bad_version = copy.deepcopy(layered_widget)
    bad_version["chartSpec"]["spec_version"] = "2.5"
    rejected = generate_trading_room_workspace_proposal(
        _input(registry_version="widget_registry.v2", registry_checksum=checksum_v2),
        view_factory=_view_factory(bad_version),
        widget_registry=entries_v2,
        validate_widget=_no_extra_errors,
    )
    assert rejected.status == "blocked"
    assert any("unsupported chartSpec.spec_version" in e for e in rejected.validation_errors)
