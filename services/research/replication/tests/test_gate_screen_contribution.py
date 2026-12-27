"""Screen contribution test in the replication gate, on recorded official TWSE bars.

Every test goes through ``ReplicationGate.evaluate_candidate`` (the production entry
point, which also runs the real vectorbt protocol). Market data is the recorded
fixture; the only mutations are explicit, named test-side injections.
"""
import copy
import json
from datetime import datetime
from pathlib import Path

import pytest

from services.registry.strategy_artifact import strategy_artifact_checksum
from services.registry.test_candidate_pool import screen_artifact
from services.research.replication.gate import ReplicationGate
from services.research.replication.gate_config import GateConfig
from services.research.replication import test_gate as gate_tests

FIXTURE = Path(__file__).parents[1] / "fixtures" / "recorded_screen_contribution_tw.json"

# The recorded slice is two months, not two years: relax only the history/round-trip
# minimums. The 70/30 split, folds, costs and deflation are the production defaults.
SHORT_HISTORY = dict(min_pit_history_days=30, min_pit_history_bars=20, min_oos_round_trips=1)


def recorded_market(*, attest_coverage: bool):
    market = json.loads(FIXTURE.read_text())["market"]
    if attest_coverage:  # test-only coverage attestation; the recording itself attests none
        market["includes_delisted"] = market["includes_suspended"] = True
    return market


def dataset(market):
    records = [
        {"instrument": symbol, "date": bar["event_time"][:10],
         **{k: bar[k] for k in ("open", "high", "low", "close", "volume")}}
        for symbol, payload in market["symbols"].items() for bar in payload["bars"]
    ]
    return {"dataset_id": "recorded-twse-screen-contribution", "strategy_id": "screen-contribution",
            "data_frequency": "daily", "source_dataset_refs": market["source_refs"],
            "records": records, "candidate_pool_market": market}


def artifact(side="top", pool_count=None):
    art = screen_artifact()
    art["parameters"]["symbols"] = ["2330.TW"]
    art["strategy_logic"]["screen"]["steps"][1]["side"] = side
    if pool_count is not None:
        art["parameters"]["pool_count"] = pool_count
        for control in art["mutation_surface"]["controls"]:
            if control["parameter_key"] == "pool_count":
                control["current_value"] = pool_count
    return art


def adds_nothing_artifact():
    """A rank that keeps the whole governed boundary cannot beat the same rules over that boundary.

    Independent of the daily fill convention: the screened pool equals the control pool, so the
    contribution is exactly zero whatever the recorded returns are.
    """
    return artifact("bottom", pool_count=3)


def build_request(art, ds, *, with_dataset=True):
    request = gate_tests.TestReplicationGate._build_request(None)
    request.backtest_evaluation = None
    request.research_handoff["strategy_artifact"] = art
    if with_dataset:
        request.research_handoff["backtest_dataset"] = ds
    request.metadata = {
        "strategy_artifact_checksum": strategy_artifact_checksum(art),
        "dataset_version_id": ds["dataset_id"],
    }
    return request


def backtest_result(response):
    return next(r for r in response.results if r.criterion_id == "real_backtest_validation")


def evaluate(art, *, attest=True, with_dataset=True, **config):
    gate = ReplicationGate(config=GateConfig(**{**SHORT_HISTORY, **config}))
    request = build_request(art, dataset(recorded_market(attest_coverage=attest)),
                            with_dataset=with_dataset)
    response = gate.evaluate_candidate(request)
    return gate, request, response, backtest_result(response)


def test_screen_that_beats_whole_boundary_control_is_measured_and_both_variants_count():
    # Excluding non-selected (non-trading) symbols from the aggregate Sharpe yields
    # a finite screened OOS Sharpe, so the primary oos_sharpe comparison applies.
    gate, request, response, result = evaluate(artifact("top", pool_count=2))
    contribution = result.details["screen_contribution"]
    assert contribution["status"] == "contributes"
    assert contribution["comparison_metric"] == "oos_sharpe"
    assert contribution["screened_oos_sharpe"] > contribution["control_oos_sharpe"]
    assert contribution["oos_improvement"] == pytest.approx(
        contribution["screened_oos_sharpe"] - contribution["control_oos_sharpe"])
    assert contribution["boundary_symbols"] == ["0050.TW", "2317.TW", "2330.TW"]
    # screen variant + entry variant each incremented the family counter
    assert contribution["trial_accounting"] == {
        "screen_variant_trials": 1, "entry_variant_trials": 1, "family_trial_count_after": 2}
    assert gate.get_family_trial_count(result.details["family_id"]) == 2
    assert result.details["trial_count"] == 2
    # the admission record carries the measurement
    assert response.metadata["backtest_summary"]["screen_contribution"] == contribution
    # the control is a persisted run bound to the entry-only artifact checksum
    control = gate.backtest_run_store.get(contribution["control_backtest_run_id"])
    assert control["artifact_checksum"] == contribution["control_artifact_checksum"]
    # the primary checks still ran on the screened candidate
    assert {"oos_sharpe_positive_after_costs", "walk_forward_consistent_across_folds"} <= set(
        result.details["checks"])


def test_recorded_price_screen_selects_and_trades_0050():
    """Keep the price-only baseline independent of fundamentals coverage."""
    _, request, response, result = evaluate(artifact("top", pool_count=2))
    evaluation = request.backtest_evaluation
    assert evaluation["status"] == "completed"
    assert evaluation["backend"] == "vectorbt_portfolio"
    bundle = evaluation["artifact_bundle"]

    # Use the actual screened run, since 0050 also appears in the benchmark and control.
    sessions = request.research_handoff["backtest_dataset"]["candidate_pool_market"]["trading_sessions"]
    snapshots = bundle["candidate_pool_snapshots"]
    assert len(snapshots) == len(sessions) == 39
    expected = {day: ["0050.TW", "2317.TW"] for day in sessions}
    expected["2026-09-01"] = []  # no prior session in the recording
    for day in ("2026-09-17", "2026-10-01", "2026-10-16", "2026-10-27"):
        expected[day] = ["0050.TW", "2330.TW"]
    assert {s["as_of"]: s["members"] for s in snapshots} == expected

    etf = bundle["per_instrument_metrics"]["0050.TW"]
    assert (etf["buy_fill_count"], etf["sell_fill_count"], etf["trade_count"]) == (10, 9, 19)
    assert etf["total_fees_paid"] == pytest.approx(3620.137139, abs=1e-6)
    assert etf["total_return"] == pytest.approx(-0.03294, abs=1e-6)
    assert bundle["aggregate_metrics"]["total_trades"] == 46
    oos = evaluation["out_of_sample"]
    assert (oos["trade_count"], oos["round_trips"]) == (14, 6)
    assert oos["per_instrument_metrics"]["0050.TW"]["trade_count"] == 5
    assert oos["sharpe_ratio"] == pytest.approx(-4.831756, abs=1e-6)
    assert oos["total_return"] == pytest.approx(-0.0319, abs=1e-6)
    assert oos["max_drawdown"] == pytest.approx(0.04927, abs=1e-6)

    # Beating the whole boundary still leaves a negative after-cost Sharpe.
    contribution = result.details["screen_contribution"]
    assert contribution["status"] == "contributes"
    assert contribution["control_oos_sharpe"] == pytest.approx(-9.05793, abs=1e-6)
    assert contribution["oos_improvement"] == pytest.approx(4.226174, abs=1e-6)
    assert not result.passed and result.details["status"] == "failed"
    assert set(result.details["failed_checks"]) == {
        "oos_sharpe_positive_after_costs",
        "oos_sharpe_exceeds_deflated_threshold",
        "walk_forward_consistent_across_folds",
        # Buy-and-hold is unchanged (-4.007426); the screened Sharpe no longer beats it once exits settle
        # actual inventory (the old -3.643227 included a 2330 short no rule declared).
        "oos_sharpe_beats_buy_and_hold",
    }
    assert response.admission_status.value == "rejected"


def test_screen_that_adds_nothing_is_dropped_and_reregistered_entry_only():
    # A screen that keeps the whole boundary cannot beat the same rules over the whole boundary.
    gate, request, response, result = evaluate(adds_nothing_artifact())
    contribution = result.details["screen_contribution"]
    assert contribution["oos_improvement"] <= 0.0
    assert contribution["status"] == "screen_dropped"
    assert not result.passed and result.details["status"] == "screen_dropped"
    assert response.admission_status.value == "rejected"
    registration = contribution["re_registration"]
    assert registration["candidate_kind"] == "entry_only"
    # entry-only: no selection step remains, only the governed daily boundary
    (only_step,) = registration["strategy_artifact"]["strategy_logic"]["screen"]["steps"]
    assert only_step["kind"] == "filter"
    assert registration["strategy_artifact"]["parameters"]["symbols"] == contribution["boundary_symbols"]
    assert registration["artifact_checksum"] == strategy_artifact_checksum(
        registration["strategy_artifact"])
    assert registration["reason"] in response.summary
    assert contribution["trial_accounting"]["entry_variant_trials"] == 1
    assert gate.get_family_trial_count(result.details["family_id"]) == 2
    # the re-registered entry-only version is bound to a persisted run
    assert gate.backtest_run_store.get(registration["backtest_run_id"]) is not None


def test_survivorship_limited_history_is_not_admitted_and_reason_recorded():
    gate, request, response, result = evaluate(artifact("top"), attest=False)
    assert response.admission_status.value == "rejected"
    assert not result.passed
    assert result.details["status"] == "survivorship_limited"
    assert result.details["survivorship_limited"] is True
    assert "delisted and suspended" in result.details["reason"]
    assert result.details["reason"] in response.summary
    assert gate.get_family_trial_count(request.candidate_id) == 0


def test_screened_candidate_without_market_dataset_fails_closed():
    gate, _, response, result = evaluate(artifact("top"), with_dataset=False)
    # no dataset and no recorded evaluation: no backtest can exist
    assert not result.passed and response.admission_status.value == "rejected"


def test_screened_evaluation_without_control_inputs_fails_closed():
    """A pre-computed screened evaluation cannot be admitted without the control inputs."""
    gate = ReplicationGate(config=GateConfig(**SHORT_HISTORY))
    art, ds = artifact("top"), dataset(recorded_market(attest_coverage=True))
    request = build_request(art, ds)
    first = gate.evaluate_candidate(request)  # runs and persists the protocol
    evaluation = copy.deepcopy(request.backtest_evaluation)
    assert evaluation["status"] == "completed"
    bare = build_request(art, ds, with_dataset=False)
    bare.backtest_evaluation = evaluation
    result = backtest_result(gate.evaluate_candidate(bare))
    assert not result.passed
    assert result.details["reason"] == "screen_contribution_inputs_missing"
    assert first is not None


def test_candidate_without_screen_keeps_primary_checks_and_counts_one_trial():

    gate = ReplicationGate()
    request = gate_tests.TestReplicationGate._build_request(None)
    gate_tests._bind_run(request, gate)
    result = backtest_result(gate.evaluate_candidate(request))
    assert "screen_contribution" not in result.details
    assert result.details["trial_count"] == 1
    assert gate.get_family_trial_count(result.details["family_id"]) == 1


def test_control_keeps_daily_boundary_exclusions_for_suspended_symbols():
    """0050 is suspended on every recorded day (test-side injection of the flag only).

    The screened run already excludes it; the whole-boundary control must too, so a
    suspended name can neither trade in the control nor flatter the contribution.
    """
    from services.registry.candidate_pool import build_candidate_pool_snapshot

    market = recorded_market(attest_coverage=True)
    for bar in market["symbols"]["0050.TW"]["bars"]:
        bar["suspended"] = True
    gate = ReplicationGate(config=GateConfig(**SHORT_HISTORY))
    ds = dataset(market)
    request = build_request(artifact("top"), ds)
    result = backtest_result(gate.evaluate_candidate(request))
    contribution = result.details["screen_contribution"]
    control_run = gate.backtest_run_store.get(contribution["control_backtest_run_id"])
    assert control_run is not None
    control_art = ReplicationGate._whole_boundary_control_artifact(
        artifact("top"), contribution["boundary_symbols"])
    session = market["trading_sessions"][-1]
    snapshot = build_candidate_pool_snapshot(control_art, market, f"{session}T23:00:00+08:00")
    assert "0050.TW" not in snapshot["members"]
    assert {"symbol": "0050.TW", "reason": "suspended"} in snapshot["excluded"]
    # and the control run itself never takes a position in the suspended symbol
    from services.research.vectorbt.adapter import vectorbt_adapter as va
    prepared = va.GovernedVectorbtInputAdapter().prepare(ds)
    views = va._screened_artifact_view_sequence(prepared, control_art)
    inst = next(i for i in views if i.startswith("0050"))
    assert {v["action"] for v in views[inst]} == {"HOLD"}


def test_durable_entry_only_registration_resubmits_without_being_dropped_again():
    _, _, _, dropped = evaluate(adds_nothing_artifact())
    registration = dropped.details["screen_contribution"]["re_registration"]
    entry_only = registration["strategy_artifact"]
    # round-trip through durable JSON, as a stored registration would be
    entry_only = json.loads(json.dumps(entry_only))
    gate, _, response, result = evaluate(entry_only)
    # no screen-contribution comparison applies, and it is not dropped again
    assert "screen_contribution" not in result.details
    assert result.details.get("status") != "screen_dropped"
    assert "screen_contribution" not in response.metadata["backtest_summary"]
    # all primary admission checks still ran
    assert {"oos_sharpe_positive_after_costs", "walk_forward_consistent_across_folds"} <= set(
        result.details["checks"])
    assert gate.get_family_trial_count(result.details["family_id"]) == 1
    # governed daily boundary eligibility and min_size are retained
    screen = entry_only["strategy_logic"]["screen"]
    assert "min_size" in screen and len(screen["steps"]) == 1


def test_forged_entry_only_form_with_a_selection_step_is_still_a_screen():
    art = adds_nothing_artifact()  # real selection step: must not bypass the contribution test
    art["strategy_logic"]["screen"]["entry_only"] = True
    _, _, response, result = evaluate(art)
    # the unvalidated flag never grants entry-only treatment: not admitted
    assert not result.passed
    assert response.admission_status.value == "rejected"


def _colliding_selection_artifact():
    """Schema-valid artifact whose existing `screen_control_close` input is a real selection."""
    _, _, _, dropped = evaluate(adds_nothing_artifact())
    art = json.loads(json.dumps(dropped.details["screen_contribution"]["re_registration"]["strategy_artifact"]))
    logic = art["strategy_logic"]
    name = logic["screen"]["steps"][0]["expression"]["args"][0]["ref"]
    for inp in logic["inputs"]:
        if inp["name"] == name:
            inp.update(dataset="tw_institutional_flows", field="foreign_net_shares",
                       availability_lag_days=0)
    return art, name


def test_colliding_non_canonical_control_input_is_not_entry_only_and_is_preserved():
    art, name = _colliding_selection_artifact()
    assert not ReplicationGate._is_registered_entry_only(art)
    control = ReplicationGate._whole_boundary_control_artifact(art, ["2330.TW"])
    by_name = {i["name"]: i for i in control["strategy_logic"]["inputs"]}
    # existing binding is untouched; the control uses a fresh canonical close input
    assert by_name[name]["dataset"] == "tw_institutional_flows"
    ref = control["strategy_logic"]["screen"]["steps"][0]["expression"]["args"][0]["ref"]
    assert ref != name and by_name[ref]["dataset"] == "tw_price_daily" and by_name[ref]["field"] == "close"


def test_canonical_entry_only_form_stays_a_fixed_point():
    _, _, _, dropped = evaluate(adds_nothing_artifact())
    entry_only = json.loads(json.dumps(dropped.details["screen_contribution"]["re_registration"]["strategy_artifact"]))
    assert ReplicationGate._is_registered_entry_only(entry_only)


def test_colliding_selection_input_still_gets_contribution_comparison():
    art, _ = _colliding_selection_artifact()
    art["parameters"]["symbols"] = ["2330.TW"]
    assert ReplicationGate._screen_inputs(
        build_request(art, dataset(recorded_market(attest_coverage=True))),
        {"artifact_bundle": {}},
    ) is not None


# --- Unmodified default screen is selection-free (GATE-DEFAULT-SCREEN-SELECTION-FREE-20261205) ---

TEMPLATE_FIXTURE = (Path(__file__).parents[2] / "tests" / "fixtures" / "template_demand_tw_bars.json")


def _compiled_default_artifact():
    from services.registry.alpha_template import load_library_templates
    from services.research.template_demand_search import compile_template

    ds = json.loads(TEMPLATE_FIXTURE.read_text())["dataset"]
    template = next(t for t in load_library_templates() if t["template_id"] == "qlib_alpha158:KMID")
    art = compile_template(
        template, universe=["2330.TW", "0050.TW"],
        demand={"tenant_id": "t", "demand_id": "rd-1"}, source_ref="registry:x", dataset=ds,
    )
    return art


def _inputs(art):
    request = build_request(art, dataset(recorded_market(attest_coverage=True)))
    return ReplicationGate._screen_inputs(request, {})


def test_compiled_template_default_screen_has_no_screen_inputs():
    assert _inputs(_compiled_default_artifact()) is None


def test_default_screen_with_real_selection_step_is_still_compared():
    art = _compiled_default_artifact()
    art["strategy_logic"]["screen"]["steps"].append(
        {"kind": "rank", "side": "top", "refresh": "daily",
         "count": {"const_param": "hc_default_min_size"}, "expression": {"ref": "hc_default_close"}})
    assert _inputs(art) is not None


def test_modified_default_constant_is_still_compared():
    art = _compiled_default_artifact()
    art["parameters"]["hc_default_min_size"] = 5
    assert _inputs(art) is not None


def _hypothesis_compiler_default_artifact():
    """Gate artifact built through the real HypothesisCompiler for a card without screen_idea.

    The proposer is a stub returning a valid proposal (the template's own signal rules, no
    screen); the compiler pairs the code-owned default screen. Only the registry shell and the
    TW execution parameters are taken from the template artifact.
    """
    from services.source_ingestion.hypothesis_compiler import COMPILED, CompilerStore, HypothesisCompiler

    base = _compiled_default_artifact()
    logic = copy.deepcopy(base["strategy_logic"])
    for key in ("screen",):
        logic.pop(key)
    logic["inputs"] = [i for i in logic["inputs"] if not i["name"].startswith("hc_default_")]
    execution_keys = {"market", "symbols", "bar_frequency", "data_source", "order_quantity",
                      "quantity_type"}
    params = {k: v for k, v in base["parameters"].items()
              if not k.startswith("hc_default_") and k not in execution_keys}
    controls = [c for c in base["mutation_surface"]["controls"]
                if not c["parameter_key"].startswith("hc_default_")]
    proposal = {"outcome": "factor_rule", "strategy_logic": logic, "parameters": params,
                "mutation_surface": {"controls": controls, "immutable_parameters": []}}
    span = "span 1"
    card = {"claim": "claim 1", "testability": "testable",
            "cited_spans": [{"source_record_id": "src-1", "start": 0, "end": len(span),
                             "exact_text": span}]}
    assert "screen_idea" not in card
    outcome = HypothesisCompiler(lambda c, cat: copy.deepcopy(proposal), CompilerStore()).compile(card)
    assert outcome.status == COMPILED, outcome.reason
    draft = outcome.artifact
    assert draft["default_pairing"]["screen"] == "whole_governed_tw_boundary.v1"
    art = copy.deepcopy(base)
    art["strategy_logic"] = draft["strategy_logic"]
    art["parameters"] = {**draft["parameters"],
                         **{k: base["parameters"][k] for k in execution_keys}}
    art["mutation_surface"] = {
        "controls": draft["mutation_surface"]["controls"],
        "immutable_parameters": [k for k in art["parameters"] if k in execution_keys],
    }
    return art


def test_hypothesis_compiler_default_draft_matches_template_candidate():
    art = _hypothesis_compiler_default_artifact()
    assert ReplicationGate._is_unmodified_default_screen(art)
    assert _inputs(art) is None
    art["parameters"]["symbols"] = ["2330.TW"]
    gate, request, response, result = evaluate(art)
    assert result.details.get("status") != "screen_dropped"
    assert "screen_contribution" not in result.details
    assert {
        "oos_sharpe_exceeds_deflated_threshold",
        "oos_max_drawdown_within_mandate",
        "oos_minimum_round_trips_met",
    } <= set(result.details["checks"])
    assert gate.get_family_trial_count(result.details["family_id"]) == 1


def test_default_screen_with_real_selection_step_can_still_be_screen_dropped():
    # Default screen plus a real rank step that keeps the whole 3-symbol boundary: the screened
    # pool equals the control pool, so the contribution is exactly zero and the screen is dropped.
    art = _compiled_default_artifact()
    art["parameters"]["symbols"] = ["2330.TW"]
    art["strategy_logic"]["screen"]["steps"].append(
        {"kind": "rank", "side": "bottom", "refresh": "daily",
         "count": {"const_param": "hc_default_min_size"}, "expression": {"ref": "hc_default_close"}})
    assert _inputs(art) is not None
    gate, request, response, result = evaluate(art)
    contribution = result.details["screen_contribution"]
    assert contribution["oos_improvement"] <= 0.0
    assert contribution["status"] == "screen_dropped"
    assert not result.passed and result.details["status"] == "screen_dropped"
    assert contribution["trial_accounting"]["family_trial_count_after"] == 2
    assert gate.get_family_trial_count(result.details["family_id"]) == 2


def test_default_screened_candidate_reaches_criteria_with_one_family_trial():
    art = _compiled_default_artifact()
    art["parameters"]["symbols"] = ["2330.TW"]
    gate, request, response, result = evaluate(art)
    assert result.details.get("status") != "screen_dropped"
    assert "screen_contribution" not in result.details
    assert {
        "oos_sharpe_exceeds_deflated_threshold",
        "oos_max_drawdown_within_mandate",
        "oos_minimum_round_trips_met",
    } <= set(result.details["checks"])
    # before: 2 (screen + entry variant); after: one trial for the single evaluation
    assert gate.get_family_trial_count(result.details["family_id"]) == 1
