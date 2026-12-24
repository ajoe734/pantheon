from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft7Validator

from persona_registry import Persona
from persona_strategy_discovery import (
    PersonaStrategyDiscoveryService,
    discover_for_demand,
    extract_persona_strategy_profile,
)
from services.search.filters import E2E_CONNECTOR_ID_PREFIXES
from services.source_ingestion.strategy_seed_builder import (
    StrategySpecSeed,
    StrategySpecSeedStatus,
)


def _persona(**overrides) -> Persona:
    data = {
        "persona_id": "persona-momentum",
        "name": "Momentum Research Persona",
        "mandate": "Research TWSE equity momentum strategies",
        "strategy_family": "momentum",
        "lifecycle_state": "research_only",
        "status": "active",
        "created_at": "2026-06-10T00:00:00Z",
        "metadata": {
            "market_scope": ["TWSE"],
            "asset_classes": ["equity"],
            "holding_periods": ["swing"],
            "allowed_research_backends": ["qlib"],
            "allowed_source_scopes": ["open"],
            "data_availability_scope": ["ohlcv", "return labels"],
            "risk_level": "medium",
        },
    }
    data.update(overrides)
    return Persona(**data)


def _seed(**overrides) -> StrategySpecSeed:
    data = {
        "seed_id": "seed-twse-momentum",
        "source_id": "src-openalex-momentum",
        "evidence_bundle_id": "bundle-momentum-001",
        "hypothesis": "TWSE equity momentum persists over swing holding periods.",
        "asset_class": ["equity"],
        "market_scope": ["TWSE"],
        "holding_period": "swing",
        "required_data": ["ohlcv", "return labels"],
        "backend_hint": "qlib",
        "feature_hints": ["momentum"],
        "label_hints": ["forward returns"],
        "risk_notes": ["medium"],
        "confidence": 0.86,
        "status": StrategySpecSeedStatus.DRAFT,
        "source_ids": ["src-openalex-momentum"],
        "evidence_item_ids": ["evitem-momentum-001"],
        "citation_refs": ["doi:10/example"],
        "trace_refs": ["trace-momentum-001"],
        "created_at": "2026-06-10T00:00:00Z",
        "metadata": {
            "strategy_family": "momentum",
            "source_license_scope": "open",
            "access_scope": ["research", "strategy_seed"],
            "entitlement_tags": [],
            "source_status": "active",
            "execution_route": "none",
            "data_backfill_available": False,
        },
    }
    data.update(overrides)
    return StrategySpecSeed(**data)


def _schema() -> dict:
    root = Path(__file__).resolve().parents[3]
    return json.loads((root / "docs/contracts/persona_strategy_match.schema.json").read_text())


def test_profile_extraction_uses_persona_and_route_policy_fields() -> None:
    profile = extract_persona_strategy_profile(
        _persona(),
        route_policy={
            "policy_id": "route-policy-001",
            "allowed_source_scopes": ["open"],
            "allowed_research_backends": ["qlib"],
            "data_availability_scope": ["twse ohlcv"],
        },
    )

    assert profile.persona_id == "persona-momentum"
    assert "momentum" in profile.strategy_families
    assert "twse" in profile.preferred_markets
    assert "equity" in profile.asset_classes
    assert "qlib" in profile.backend_preferences
    assert profile.blockers == ()


def test_deterministic_seed_match_is_explainable_and_schema_valid() -> None:
    profile = extract_persona_strategy_profile(_persona())
    matches = PersonaStrategyDiscoveryService().match_candidates(
        profile,
        strategy_seeds=[_seed()],
        created_at="2026-06-10T00:00:00Z",
    )

    assert len(matches) == 1
    match = matches[0]
    payload = match.to_dict()
    assert payload["matched_object_type"] == "strategy_spec_seed"
    assert payload["score"] >= 80
    assert payload["rank"] == 1
    assert payload["recommended_action"]["type"] == "promote_seed_candidate"
    assert payload["metadata"]["blockers"] == []
    assert "research_discovery" in payload["allowed_use"]
    assert "live_runtime" not in payload["allowed_use"]
    assert any(field["field"] == "strategy_family" for field in payload["matched_fields"])
    assert payload["score_breakdown"]["total"] == match.score_breakdown.total

    Draft7Validator(_schema()).validate(payload)


def test_negative_memory_warning_surfaces_on_seed_card_metadata() -> None:
    profile = extract_persona_strategy_profile(_persona())
    warned_seed = _seed(
        negative_memory_match={
            "warning_level": "warning",
            "similarity": 0.46,
            "reason": "Partial postmortem overlap.",
            "matched_memory_id": "pm-warning",
            "matched_memory_kind": "postmortem",
            "matched_terms": ["twse", "momentum"],
        }
    )

    payload = PersonaStrategyDiscoveryService().match_candidates(
        profile,
        strategy_seeds=[warned_seed],
        created_at="2026-06-10T00:00:00Z",
    )[0].to_dict()

    assert payload["metadata"]["negative_memory_match"]["warning_level"] == "warning"
    assert payload["metadata"]["negative_memory_match"]["matched_memory_id"] == "pm-warning"
    assert payload["metadata"]["blockers"] == []
    assert payload["recommended_action"]["type"] == "promote_seed_candidate"
    Draft7Validator(_schema()).validate(payload)


def test_negative_memory_blocking_match_blocks_seed_promotion() -> None:
    profile = extract_persona_strategy_profile(_persona())
    blocked_seed = _seed(
        negative_memory_match={
            "warning_level": "blocking",
            "similarity": 0.91,
            "reason": "Seed duplicates a failed postmortem.",
            "matched_memory_id": "pm-blocking",
            "matched_memory_kind": "postmortem",
            "matched_terms": ["twse", "momentum", "lightgbm"],
        }
    )

    payload = PersonaStrategyDiscoveryService().match_candidates(
        profile,
        strategy_seeds=[blocked_seed],
        created_at="2026-06-10T00:00:00Z",
    )[0].to_dict()

    assert payload["status"] == "ignored"
    assert "negative_memory_blocking_match" in payload["metadata"]["blockers"]
    assert payload["recommended_action"]["type"] == "ignore"


def test_hard_blockers_are_reported_without_deployment_authority() -> None:
    profile = extract_persona_strategy_profile(
        _persona(
            lifecycle_state="retired",
            metadata={
                "market_scope": ["TWSE"],
                "asset_classes": ["equity"],
                "allowed_research_backends": ["qlib"],
                "allowed_source_scopes": ["open"],
                "data_availability_scope": ["ohlcv"],
                "risk_level": "low",
            },
        )
    )
    blocked_seed = _seed(
        seed_id="seed-blocked",
        required_data=["news events"],
        status=StrategySpecSeedStatus.REJECTED,
        metadata={
            "strategy_family": "momentum",
            "source_license_scope": "restricted",
            "access_scope": ["display_only"],
            "source_status": "disabled",
            "execution_route": "live",
            "data_backfill_available": False,
        },
    )

    match = PersonaStrategyDiscoveryService().match_candidates(
        profile,
        strategy_seeds=[blocked_seed],
        created_at="2026-06-10T00:00:00Z",
    )[0]
    payload = match.to_dict()

    assert payload["status"] == "ignored"
    assert payload["score"] <= 49
    assert "persona_lifecycle_not_research_capable" in payload["metadata"]["blockers"]
    assert "seed_status_rejected" in payload["metadata"]["blockers"]
    assert "license_does_not_allow_research_use" in payload["metadata"]["blockers"]
    assert "source_status_disabled" in payload["metadata"]["blockers"]
    assert "required_data_unavailable" in payload["metadata"]["blockers"]
    assert "strategy_requires_execution_route_during_discovery" in payload["metadata"]["blockers"]
    assert payload["recommended_action"]["type"] == "ignore"
    assert payload["metadata"]["execution_route"] == "none"


def test_strategy_spec_candidate_can_recommend_rapid_eval() -> None:
    profile = extract_persona_strategy_profile(_persona())
    spec = {
        "strategy_id": "strat-twse-momentum",
        "title": "TWSE Momentum Rotation",
        "hypothesis": "Momentum rotation remains effective on TWSE equities.",
        "lifecycle_state": "approved",
        "market_scope": {
            "symbols": ["2330", "2317"],
            "venues": ["TWSE"],
            "asset_classes": ["equity"],
            "frequency": "daily",
        },
        "data_dependencies": [
            {"ref": "ohlcv", "kind": "dataset"},
            {"ref": "return labels", "kind": "feature_set"},
        ],
        "execution_profile": {
            "signal_schema_version": "research-signal-v1",
            "quantity_type": "PERCENT_PORTFOLIO",
            "execution_mode_hint": "paper",
            "rebalance_cadence": "swing",
        },
        "governance": {"approval_required": True, "risk_profile": "medium"},
        "provenance": {
            "source_kind": "workflow",
            "source_refs": ["note-momentum"],
            "created_at": "2026-06-09T00:00:00Z",
        },
        "citation_bundle": {
            "evidence_refs": [{"ref_id": "evref-momentum-001"}],
        },
    }

    match = PersonaStrategyDiscoveryService().match_candidates(
        profile,
        strategy_specs=[spec],
        created_at="2026-06-10T00:00:00Z",
    )[0]

    assert match.matched_object_type == "strategy_spec"
    assert match.recommended_action.type == "run_rapid_eval"
    assert match.blockers == ()


def _admitted_spec(strategy_id: str, **mechanism) -> dict:
    return {
        "strategy_id": strategy_id,
        "title": "TWSE Momentum Rotation",
        "hypothesis": "Momentum rotation remains effective on TWSE equities.",
        "lifecycle_state": "approved",
        "market_scope": {"symbols": ["2330"], "venues": ["TWSE"], "asset_classes": ["equity"],
                         "frequency": "daily"},
        "data_dependencies": [{"ref": "ohlcv", "kind": "dataset"},
                              {"ref": "return labels", "kind": "feature_set"}],
        "execution_profile": {"signal_schema_version": "research-signal-v1",
                              "quantity_type": "PERCENT_PORTFOLIO", "execution_mode_hint": "paper",
                              "rebalance_cadence": "swing"},
        "governance": {"approval_required": True, "risk_profile": "medium"},
        "provenance": {"source_kind": "workflow", "source_refs": ["note-momentum"],
                       "created_at": "2026-06-09T00:00:00Z"},
        "citation_bundle": {"evidence_refs": [{"ref_id": "evref-momentum-001"}]},
        **mechanism,
    }


def test_stored_empty_pool_demand_skips_dataset_filter_and_preserves_scorer_backfill() -> None:
    demand = {"short_measure": "no_live_members", "missing_datasets": ["tw_broker_top", "tw_price_daily"]}
    result = discover_for_demand(_persona(), demand, strategy_seeds=[_seed(required_data=["order book"])])
    assert result["excluded"] == []
    assert result["backfill_datasets"] == []
    match, = result["matches"]
    assert match["recommended_action"]["type"] == "request_data_backfill"
    assert [row["dataset"] for row in match["missing_data"]] == ["order book"]
    assert demand["missing_datasets"] == ["tw_broker_top", "tw_price_daily"]


def test_empty_pool_keeps_the_scorers_ranking_scores_and_actions() -> None:
    persona = _persona()
    inputs = {
        "strategy_seeds": [_seed(), _seed(seed_id="other", required_data=["order book"])],
        "strategy_specs": [_admitted_spec("spec")],
        "created_at": "2026-12-15T00:00:00Z",
        "discovery_session_id": "test-demand",
    }
    expected = PersonaStrategyDiscoveryService().match_candidates(extract_persona_strategy_profile(persona), **inputs)
    demand = {"short_measure": "no_live_members", "missing_datasets": ["tw_price_daily"]}
    assert discover_for_demand(persona, demand, **inputs)["matches"] == [m.to_dict() for m in expected]


def test_live_pool_compares_dataset_ids_on_both_sides() -> None:
    demand = {"short_measure": "effective_bets", "missing_datasets": ["dataset:tw_price_daily.open"]}
    result = discover_for_demand(
        _persona(), demand,
        strategy_seeds=[
            _seed(seed_id="field", required_data=["tw_price_daily.close"]),
            _seed(seed_id="adjusted", required_data=["tw_price_daily_adjusted"]),
            _seed(seed_id="placeholder", required_data=["governed source evidence"]),
        ],
        strategy_specs=[_admitted_spec("spec", data_dependencies=[{"ref": "source-ingest:tw_price_daily"}])],
    )
    assert {m["matched_object_id"] for m in result["matches"]} == {"field", "spec"}
    assert result["excluded"] == [
        {"matched_object_id": name, "reason": "missing_datasets_not_required"}
        for name in ("adjusted", "placeholder")
    ]


@pytest.mark.parametrize("measure", ["no_live_members", "effective_bets"])
def test_demand_excludes_test_and_provisioning_provenance_only(measure: str) -> None:
    specs = [
        _admitted_spec(f"spec-{i}", provenance={"source_refs": ["normal", prefix + "probe"]})
        for i, prefix in enumerate((*E2E_CONNECTOR_ID_PREFIXES, "persona-provisioning:"))
    ]
    specs.append(_admitted_spec("simulation", metadata={"risk_notes": ["source is_real=false"]}))
    result = discover_for_demand(
        _persona(), {"short_measure": measure, "missing_datasets": ["ohlcv"]},
        strategy_seeds=[
            _seed(seed_id="probe", source_id=E2E_CONNECTOR_ID_PREFIXES[0] + "probe"),
            _seed(seed_id="fixture", risk_notes=["medium", "fixture not_market_evidence"]),
        ],
        strategy_specs=[*specs, _admitted_spec("real", title="persona-provisioning: is_real=false")],
    )
    assert [m["matched_object_id"] for m in result["matches"]] == ["real"]
    assert result["excluded"] == [
        {"matched_object_id": name, "reason": "test_or_provisioning"}
        for name in ("probe", "fixture", *(spec["strategy_id"] for spec in specs))
    ]


def test_mechanism_support_feeds_evidence_quality_and_untested_ranks_lower() -> None:
    profile = extract_persona_strategy_profile(_persona())
    specs = [
        _admitted_spec("strat-untested", mechanism_status="mechanism_untested", mechanism_support=None),
        _admitted_spec("strat-half", mechanism_status="tested", mechanism_support=0.5),
        _admitted_spec("strat-supported", mechanism_status="tested", mechanism_support=1.0),
        _admitted_spec("strat-plain"),  # no mechanism record at all behaves as untested
    ]
    matches = PersonaStrategyDiscoveryService().match_candidates(
        profile, strategy_specs=specs, created_at="2026-06-10T00:00:00Z"
    )
    by_id = {m.matched_object_id: m for m in matches}
    quality = {k: v.score_breakdown.evidence_quality for k, v in by_id.items()}
    assert quality["strat-supported"] == quality["strat-untested"] + 3.0
    assert quality["strat-half"] == quality["strat-untested"] + 1.5
    assert quality["strat-plain"] == quality["strat-untested"]
    # equal in every other factor: supported ranks above untested, untested is not blocked
    assert by_id["strat-supported"].rank < by_id["strat-untested"].rank
    assert by_id["strat-untested"].blockers == ()
    assert by_id["strat-untested"].recommended_action.type == "run_rapid_eval"


def test_nested_gate_mechanism_record_and_contradicted_blocker() -> None:
    profile = extract_persona_strategy_profile(_persona())
    supported = _admitted_spec("strat-nested", mechanism={"mechanism_status": "tested", "mechanism_support": 1.0})
    contradicted = _admitted_spec("strat-contradicted", mechanism_status="contradicted", mechanism_support=0.0)
    matches = PersonaStrategyDiscoveryService().match_candidates(
        profile, strategy_specs=[supported, contradicted], created_at="2026-06-10T00:00:00Z"
    )
    by_id = {m.matched_object_id: m for m in matches}
    assert by_id["strat-nested"].score_breakdown.evidence_quality > 0
    assert "mechanism_contradicted" in by_id["strat-contradicted"].blockers
    assert by_id["strat-contradicted"].recommended_action.type == "ignore"


def test_gate_to_registry_to_persona_ranks_supported_above_untested_without_injection(monkeypatch) -> None:
    """Real gate -> promotion/draft builders -> registry read projection -> persona scorer."""
    import urllib.parse  # noqa: F401
    from services.control_plane.bff.command_adapters import base as adapter_base
    from services.control_plane.bff.core import owner_reads
    from services.control_plane.bff.ports.research_knowledge_source import (
        DefaultResearchKnowledgeSourcePort,
    )
    from services.registry.promotion.gate import PromotionGate
    from services.research.replication.gate import create_promotion_request
    from services.research.replication.tests.test_gate_mechanism import EVENT, evaluate, gate_request

    items = []
    for sid, predictions in (("strat-gate-untested", None), ("strat-gate-supported", [EVENT("-")])):
        gate, response = evaluate(predictions, mechanism_alpha=0.5)
        assert response.passed
        spec = _admitted_spec(sid)
        promotion = create_promotion_request(response, gate_request(gate, None).proposed_strategy_spec)
        draft = PromotionGate.build_draft_entry_from_replication_request(
            promotion, strategy_id=sid, checksum="sha256:test"
        )
        # the registry stores the draft entry; the spec rides in metadata beside the gate's record
        items.append({
            **{k: v for k, v in draft.items() if k != "metadata"},
            "metadata": {**draft.get("metadata", {}), "strategy_spec": spec},
            "artifact_state": "approved",
            "owner_tenant": "tenant-dev",
        })

    monkeypatch.setattr(adapter_base, "http_request_json", lambda *a, **k: items)
    monkeypatch.setattr(adapter_base, "registry_url", lambda path: "http://registry" + path)
    monkeypatch.setattr(owner_reads, "verified_caller_tenant", lambda **k: "tenant-dev")
    token = owner_reads.authorization.set("Bearer test")
    try:
        specs = DefaultResearchKnowledgeSourcePort()._fetch_canonical_strategy_specs_uncached()
    finally:
        owner_reads.authorization.reset(token)

    projected = {s["strategy_id"]: s["metadata"] for s in specs}
    assert projected["strat-gate-supported"]["mechanism_support"] == 1.0
    assert projected["strat-gate-untested"].get("mechanism_support") is None

    matches = PersonaStrategyDiscoveryService().match_candidates(
        extract_persona_strategy_profile(_persona()),
        strategy_specs=specs,
        created_at="2026-06-10T00:00:00Z",
    )
    by_id = {m.matched_object_id: m for m in matches}
    supported, untested = by_id["strat-gate-supported"], by_id["strat-gate-untested"]
    assert supported.score_breakdown.evidence_quality == untested.score_breakdown.evidence_quality + 3.0
    assert supported.rank < untested.rank
    assert untested.blockers == ()


def test_declared_strategy_families_come_only_from_structured_fields_and_pass_schema() -> None:
    profile = extract_persona_strategy_profile(_persona())
    validator = Draft7Validator(_schema())

    declared_seed = _seed(
        seed_id="seed-declared",
        hypothesis="Alpha beta carry delta equity factor gamma hedge persists.",
        feature_hints=["alpha", "beta", "carry"],
        metadata={
            "strategy_family": "mean-reversion",
            "strategy_families": ["momentum, volume", "mean-reversion"],
            "source_license_scope": "open",
            "access_scope": ["research", "strategy_seed"],
            "entitlement_tags": [],
            "source_status": "active",
            "execution_route": "none",
        },
    )
    undeclared_seed = _seed(
        seed_id="seed-undeclared",
        hypothesis="Alpha beta momentum persists.",
        feature_hints=["momentum", "alpha"],
        metadata={
            "source_license_scope": "open",
            "access_scope": ["research", "strategy_seed"],
            "entitlement_tags": [],
            "source_status": "active",
            "execution_route": "none",
        },
    )
    declared_spec = _admitted_spec(
        "spec-declared",
        title="Alpha Beta Carry Delta Equity Factor Gamma Hedge",
        hypothesis="Additional narrative words.",
        provenance={"source_kind": "workflow", "source_refs": ["note-1"], "created_at": "2026-06-09T00:00:00Z"},
        family="Mean-Reversion",
        metadata={"strategy_family": "momentum"},
    )
    undeclared_spec = _admitted_spec(
        "spec-undeclared",
        title="Alpha Beta Momentum Carry",
        hypothesis="Momentum persists.",
        provenance={"source_kind": "workflow", "source_refs": ["note-2"], "created_at": "2026-06-09T00:00:00Z"},
    )

    matches = PersonaStrategyDiscoveryService().match_candidates(
        profile,
        strategy_seeds=[declared_seed, undeclared_seed],
        strategy_specs=[declared_spec, undeclared_spec],
        created_at="2026-06-10T00:00:00Z",
    )
    by_id = {m.matched_object_id: m.to_dict() for m in matches}
    for payload in by_id.values():
        validator.validate(payload)

    assert by_id["seed-declared"]["metadata"]["declared_strategy_families"] == [
        "mean_reversion",
        "momentum",
        "volume",
    ]
    assert by_id["seed-undeclared"]["metadata"]["declared_strategy_families"] == []
    assert by_id["spec-declared"]["metadata"]["declared_strategy_families"] == [
        "momentum",
        "mean_reversion",
    ]
    assert by_id["spec-undeclared"]["metadata"]["declared_strategy_families"] == []


def test_declared_strategy_families_do_not_change_scoring_thresholds_or_ranking() -> None:
    profile = extract_persona_strategy_profile(_persona())
    long_title_spec = _admitted_spec(
        "spec-long",
        title="Alpha Beta Carry Delta Equity Factor Gamma Hedge",
        hypothesis="Additional narrative words persist.",
        lifecycle_state="draft",
        market_scope={"symbols": ["2330"], "venues": ["NYSE"], "asset_classes": ["futures"], "frequency": "daily"},
        data_dependencies=[{"ref": "ohlcv", "kind": "dataset"}],
        execution_profile={"signal_schema_version": "research-signal-v1", "quantity_type": "PERCENT_PORTFOLIO",
                           "execution_mode_hint": "paper", "rebalance_cadence": "intraday"},
        governance={"approval_required": True, "risk_profile": "high"},
        metadata={"strategy_family": "momentum"},
    )
    undeclared_spec = _admitted_spec(
        "spec-text",
        title="Alpha Beta Momentum Carry",
        hypothesis="Momentum persists.",
        lifecycle_state="draft",
        market_scope={"symbols": ["2330"], "venues": ["NYSE"], "asset_classes": ["futures"], "frequency": "daily"},
        data_dependencies=[{"ref": "ohlcv", "kind": "dataset"}],
        execution_profile={"signal_schema_version": "research-signal-v1", "quantity_type": "PERCENT_PORTFOLIO",
                           "execution_mode_hint": "paper", "rebalance_cadence": "intraday"},
        governance={"approval_required": True, "risk_profile": "high"},
    )
    undeclared_seed = _seed(
        seed_id="seed-text",
        hypothesis="Alpha beta momentum carry persists.",
        feature_hints=["momentum"],
        confidence=0.45,
        market_scope=["NYSE"],
        asset_class=["futures"],
        holding_period="intraday",
        required_data=["ohlcv"],
        backend_hint=None,
        risk_notes=["high"],
        metadata={
            "source_license_scope": "open",
            "access_scope": ["research", "strategy_seed"],
            "entitlement_tags": [],
            "source_status": "active",
            "execution_route": "none",
        },
    )

    matches = PersonaStrategyDiscoveryService().match_candidates(
        profile,
        strategy_seeds=[undeclared_seed],
        strategy_specs=[long_title_spec, undeclared_spec],
        created_at="2026-06-10T00:00:00Z",
    )
    assert [(m.matched_object_id, m.rank, m.score, m.recommended_action.type) for m in matches] == [
        ("seed-text", 1, 59.5, "create_research_ticket"),
        ("spec-long", 2, 56.0, "create_research_ticket"),
        ("spec-text", 3, 56.0, "create_research_ticket"),
    ]
