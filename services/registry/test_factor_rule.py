"""Unit tests for services.registry.factor_rule (factor_rule_v1 grammar and evaluator)."""

from __future__ import annotations

import copy
import math
from datetime import date, timedelta
from typing import Any

import pytest

from services.registry import factor_rule as fr

from services.registry.factor_rule import (
    CROSS_SECTIONAL_OPERATORS,
    DESIGN_9_2_OPERATORS,
    FactorRuleValidationError,
    FeatureDefinition,
    INTRADAY_PRICE_VOLUME_DATASETS,
    PLAN_3_4_TIME_SERIES_OPERATORS,
    PRICE_VOLUME_DATASETS,
    TIME_SERIES_OPERATORS,
    _lookup_raw_feature,
    evaluate_factor_expression,
    evaluate_factor_rule_action,
    evaluate_factor_rule_view,
    get_feature_definition,
    list_feature_definitions,
    parse_factor_expression,
    register_feature_definition,
    required_history_bars,
    resolve_point_in_time_inputs,
    validate_factor_rule_logic,
)
from services.registry.strategy_artifact import (
    StrategyArtifactValidationError,
    evaluate_strategy_action,
    evaluate_strategy_view,
    mutate_strategy_artifact,
    validate_strategy_artifact,
)


def test_direct_factor_interpreters_cannot_ignore_a_screen():
    from services.registry.test_candidate_pool import screen_artifact, recorded_market
    from services.registry.candidate_pool import MARKET_FEATURE_KEY

    artifact = screen_artifact()
    with pytest.raises(FactorRuleValidationError, match="decision symbol"):
        evaluate_factor_rule_view(artifact, [1, 2], decision_time="2026-09-02")
    view = evaluate_factor_rule_view(
        artifact, None, symbol="2317.TW", decision_time="2026-09-02",
        features={MARKET_FEATURE_KEY: recorded_market()},
    )
    assert view["action"] == "BUY"
    assert "candidate_pool_digest" in view


def test_screen_cadence_uses_source_catalogue_dataset_and_provider_periods():
    assert get_feature_definition("tw_macro_cbc", "policy_rate").release_cadence == "monthly"
    assert get_feature_definition("tw_macro_cbc", "usd_twd").release_cadence == "daily"
    assert get_feature_definition("tw_macro_dgbas", "gdp_yoy").release_cadence == "quarterly"


def _sample_factor_rule_artifact() -> dict[str, Any]:
    return {
        "artifact_schema_version": "1.0",
        "artifact_id": "strat-tw-rev-yoy-factor-v1-001",
        "strategy_id": "tw_rev_yoy_factor_v1",
        "version": "1.0.0",
        "algorithm_ref": {
            "engine": "lean",
            "repository": "ajoe734/pantheon-lean",
            "commit": "5ad0249432459c119f26718007e083808ef7995d",
            "path": "Algorithm.Python/pantheon_algo/base.py",
            "entrypoint": "pantheon_algo.base:PantheonAlgoBase",
            "signal_interface": "services.execution.lean_runtime.paper_signal_producer:Strategy",
            "signal_schema_version": "1.0",
            "logic_interpreter": "services.registry.strategy_artifact:evaluate_strategy_action",
        },
        "strategy_logic": {
            "kind": "factor_rule_v1",
            "inputs": [
                {
                    "name": "rev_yoy",
                    "dataset": "tw_monthly_revenue",
                    "field": "yoy",
                    "availability_lag_days": 10,
                }
            ],
            "signal": {
                "op": "ts_zscore",
                "args": [{"ref": "rev_yoy"}, {"const_param": "z_window"}],
            },
            "entry": {
                "long_when": {
                    "op": "gt",
                    "args": [{"ref": "signal"}, {"const_param": "entry_z"}],
                },
                "short_when": None,
            },
            "exit": {
                "max_holding_bars": {"const_param": "hold_bars"},
                "flat_when": {
                    "op": "lt",
                    "args": [{"ref": "signal"}, {"const_param": "exit_z"}],
                },
            },
            "strength": {
                "op": "clip01",
                "args": [
                    {
                        "op": "div",
                        "args": [
                            {"op": "abs", "args": [{"ref": "signal"}]},
                            {"const_param": "strength_scale"},
                        ],
                    }
                ],
            },
        },
        "parameters": {
            "market": "TW",
            "symbols": ["2330.TW", "2317.TW"],
            "bar_frequency": "1d",
            "data_source": "twse_openapi",
            "order_quantity": 1000,
            "quantity_type": "SHARES",
            "z_window": 4,
            "entry_z": 0.8,
            "exit_z": -0.5,
            "hold_bars": 3,
            "strength_scale": 2.0,
        },
        "mutation_surface": {
            "controls": [
                {
                    "parameter_key": "z_window",
                    "value_type": "integer",
                    "current_value": 4,
                    "allowed_range": {"min": 2, "max": 24},
                    "step": 1,
                },
                {
                    "parameter_key": "entry_z",
                    "value_type": "number",
                    "current_value": 0.8,
                    "allowed_range": {"min": 0.2, "max": 3.0},
                    "step": 0.1,
                },
                {
                    "parameter_key": "exit_z",
                    "value_type": "number",
                    "current_value": -0.5,
                    "allowed_range": {"min": -2.5, "max": 0.5},
                    "step": 0.1,
                },
                {
                    "parameter_key": "hold_bars",
                    "value_type": "integer",
                    "current_value": 3,
                    "allowed_range": {"min": 1, "max": 20},
                    "step": 1,
                },
                {
                    "parameter_key": "strength_scale",
                    "value_type": "number",
                    "current_value": 2.0,
                    "allowed_range": {"min": 0.5, "max": 5.0},
                    "step": 0.5,
                },
            ],
            "immutable_parameters": [
                "market",
                "symbols",
                "bar_frequency",
                "data_source",
                "order_quantity",
                "quantity_type",
            ],
        },
        "lineage": {
            "source_run_ids": ["run-factor-seed-001"],
            "source_dataset_refs": ["tw_monthly_revenue:2026-11"],
            "source_strategy_spec_id": "spec-tw-rev-yoy-v1",
        },
        "provenance_refs": ["evidence:tw-rev-yoy-001"],
    }


def test_operator_sets_match_design_9_2_and_plan_3_4() -> None:
    expected_design_9_2 = {
        "lag",
        "delta",
        "pct_change",
        "ts_mean",
        "ts_std",
        "ts_zscore",
        "ts_rank",
        "ts_min",
        "ts_max",
        "ratio",
        "add",
        "sub",
        "mul",
        "div",
        "abs",
        "sign",
        "clip01",
        "gt",
        "lt",
        "and",
        "or",
        "not",
    }
    expected_plan_3_4 = {
        "ts_sum",
        "ts_corr",
        "ts_cov",
        "ts_slope",
        "ts_rsquare",
        "ts_resi",
        "ts_quantile",
        "ts_argmax",
        "ts_argmin",
        "ts_decay_linear",
        "log",
        "signed_power",
        "max2",
        "min2",
    }
    expected_cross_sectional = {"cs_rank", "cs_scale", "industry_neutralize"}

    assert DESIGN_9_2_OPERATORS == expected_design_9_2
    assert PLAN_3_4_TIME_SERIES_OPERATORS == expected_plan_3_4
    assert TIME_SERIES_OPERATORS == expected_design_9_2 | expected_plan_3_4
    assert len(TIME_SERIES_OPERATORS) == 36
    assert CROSS_SECTIONAL_OPERATORS == expected_cross_sectional


def test_every_design_9_2_and_plan_3_4_operator_evaluates_correctly() -> None:
    env = {
        "x": [10.0, 12.0, 15.0, 14.0, 20.0],
        "y": [2.0, 3.0, 5.0, 4.0, 8.0],
    }
    params = {
        "k1": 1,
        "k2": 2,
        "d3": 3,
        "d4": 4,
        "d5": 5,
        "c2": 2.0,
        "c_neg": -3.5,
        "c05": 0.5,
        "c0": 0.0,
        "c1": 1.0,
        "q50": 0.5,
    }

    # lag, delta, pct_change
    assert evaluate_factor_expression(
        {"op": "lag", "args": [{"ref": "x"}, {"const_param": "k2"}]}, env, params
    ) == pytest.approx(15.0)
    assert evaluate_factor_expression(
        {"op": "delta", "args": [{"ref": "x"}, {"const_param": "k2"}]}, env, params
    ) == pytest.approx(5.0)
    assert evaluate_factor_expression(
        {"op": "pct_change", "args": [{"ref": "x"}, {"const_param": "k1"}]}, env, params
    ) == pytest.approx((20.0 - 14.0) / 14.0)

    # ts_mean, ts_std, ts_zscore, ts_rank, ts_min, ts_max, ts_sum
    w4 = [12.0, 15.0, 14.0, 20.0]
    m4 = sum(w4) / 4.0
    s4 = math.sqrt(sum((v - m4) ** 2 for v in w4) / 4.0)
    assert evaluate_factor_expression(
        {"op": "ts_mean", "args": [{"ref": "x"}, {"const_param": "d4"}]}, env, params
    ) == pytest.approx(m4)
    assert evaluate_factor_expression(
        {"op": "ts_std", "args": [{"ref": "x"}, {"const_param": "d4"}]}, env, params
    ) == pytest.approx(s4)
    assert evaluate_factor_expression(
        {"op": "ts_zscore", "args": [{"ref": "x"}, {"const_param": "d4"}]}, env, params
    ) == pytest.approx((20.0 - m4) / s4)
    assert evaluate_factor_expression(
        {"op": "ts_rank", "args": [{"ref": "x"}, {"const_param": "d4"}]}, env, params
    ) == pytest.approx(1.0)
    assert evaluate_factor_expression(
        {"op": "ts_min", "args": [{"ref": "x"}, {"const_param": "d4"}]}, env, params
    ) == pytest.approx(12.0)
    assert evaluate_factor_expression(
        {"op": "ts_max", "args": [{"ref": "x"}, {"const_param": "d4"}]}, env, params
    ) == pytest.approx(20.0)
    assert evaluate_factor_expression(
        {"op": "ts_sum", "args": [{"ref": "x"}, {"const_param": "d4"}]}, env, params
    ) == pytest.approx(sum(w4))

    # ts_corr, ts_cov
    wy4 = [3.0, 5.0, 4.0, 8.0]
    my4 = sum(wy4) / 4.0
    sy4 = math.sqrt(sum((v - my4) ** 2 for v in wy4) / 4.0)
    cov4 = sum((w4[i] - m4) * (wy4[i] - my4) for i in range(4)) / 4.0
    assert evaluate_factor_expression(
        {"op": "ts_cov", "args": [{"ref": "x"}, {"ref": "y"}, {"const_param": "d4"}]},
        env,
        params,
    ) == pytest.approx(cov4)
    assert evaluate_factor_expression(
        {"op": "ts_corr", "args": [{"ref": "x"}, {"ref": "y"}, {"const_param": "d4"}]},
        env,
        params,
    ) == pytest.approx(cov4 / (s4 * sy4))

    # ts_slope, ts_rsquare, ts_resi on perfectly linear series [2, 4, 6, 8]
    lin_env = {"lin": [0.0, 2.0, 4.0, 6.0, 8.0]}
    assert evaluate_factor_expression(
        {"op": "ts_slope", "args": [{"ref": "lin"}, {"const_param": "d4"}]},
        lin_env,
        params,
    ) == pytest.approx(2.0)
    assert evaluate_factor_expression(
        {"op": "ts_rsquare", "args": [{"ref": "lin"}, {"const_param": "d4"}]},
        lin_env,
        params,
    ) == pytest.approx(1.0)
    assert evaluate_factor_expression(
        {"op": "ts_resi", "args": [{"ref": "lin"}, {"const_param": "d4"}]},
        lin_env,
        params,
    ) == pytest.approx(0.0, abs=1e-9)

    # ts_quantile, ts_argmax, ts_argmin, ts_decay_linear
    assert evaluate_factor_expression(
        {
            "op": "ts_quantile",
            "args": [{"ref": "x"}, {"const_param": "d4"}, {"const_param": "q50"}],
        },
        env,
        params,
    ) == pytest.approx(14.5)
    assert evaluate_factor_expression(
        {"op": "ts_argmax", "args": [{"ref": "x"}, {"const_param": "d4"}]}, env, params
    ) == pytest.approx(3.0)
    assert evaluate_factor_expression(
        {"op": "ts_argmin", "args": [{"ref": "x"}, {"const_param": "d4"}]}, env, params
    ) == pytest.approx(0.0)
    expected_decay = (1 * 12.0 + 2 * 15.0 + 3 * 14.0 + 4 * 20.0) / 10.0
    assert evaluate_factor_expression(
        {"op": "ts_decay_linear", "args": [{"ref": "x"}, {"const_param": "d4"}]},
        env,
        params,
    ) == pytest.approx(expected_decay)

    # ratio, add, sub, mul, div, abs, sign, clip01, log, signed_power, max2, min2
    assert evaluate_factor_expression(
        {"op": "ratio", "args": [{"ref": "x"}, {"ref": "y"}]}, env, params
    ) == pytest.approx(20.0 / 8.0)
    assert evaluate_factor_expression(
        {"op": "add", "args": [{"ref": "x"}, {"ref": "y"}]}, env, params
    ) == pytest.approx(28.0)
    assert evaluate_factor_expression(
        {"op": "sub", "args": [{"ref": "x"}, {"ref": "y"}]}, env, params
    ) == pytest.approx(12.0)
    assert evaluate_factor_expression(
        {"op": "mul", "args": [{"ref": "x"}, {"ref": "y"}]}, env, params
    ) == pytest.approx(160.0)
    assert evaluate_factor_expression(
        {"op": "div", "args": [{"ref": "x"}, {"ref": "y"}]}, env, params
    ) == pytest.approx(2.5)
    assert evaluate_factor_expression(
        {"op": "abs", "args": [{"const_param": "c_neg"}]}, env, params
    ) == pytest.approx(3.5)
    assert evaluate_factor_expression(
        {"op": "sign", "args": [{"const_param": "c_neg"}]}, env, params
    ) == pytest.approx(-1.0)
    assert evaluate_factor_expression(
        {"op": "clip01", "args": [{"const_param": "c2"}]}, env, params
    ) == pytest.approx(1.0)
    assert evaluate_factor_expression(
        {"op": "log", "args": [{"ref": "x"}]}, env, params
    ) == pytest.approx(math.log(20.0))
    assert evaluate_factor_expression(
        {
            "op": "signed_power",
            "args": [{"const_param": "c_neg"}, {"const_param": "c2"}],
        },
        env,
        params,
    ) == pytest.approx(-(3.5**2))
    assert evaluate_factor_expression(
        {"op": "max2", "args": [{"ref": "x"}, {"ref": "y"}]}, env, params
    ) == pytest.approx(20.0)
    assert evaluate_factor_expression(
        {"op": "min2", "args": [{"ref": "x"}, {"ref": "y"}]}, env, params
    ) == pytest.approx(8.0)

    # gt, lt, and, or, not
    assert evaluate_factor_expression(
        {"op": "gt", "args": [{"ref": "x"}, {"ref": "y"}]}, env, params
    ) == pytest.approx(1.0)
    assert evaluate_factor_expression(
        {"op": "lt", "args": [{"ref": "x"}, {"ref": "y"}]}, env, params
    ) == pytest.approx(0.0)
    assert evaluate_factor_expression(
        {"op": "and", "args": [{"const_param": "c1"}, {"const_param": "c05"}]},
        env,
        params,
    ) == pytest.approx(1.0)
    assert evaluate_factor_expression(
        {"op": "or", "args": [{"const_param": "c0"}, {"const_param": "c05"}]},
        env,
        params,
    ) == pytest.approx(1.0)
    assert evaluate_factor_expression(
        {"op": "not", "args": [{"const_param": "c0"}]}, env, params
    ) == pytest.approx(1.0)


def test_unknown_and_cross_sectional_operators_rejected_by_evaluator() -> None:
    env = {"x": [1.0, 2.0, 3.0, 4.0]}
    params = {"w": 2}

    with pytest.raises(FactorRuleValidationError, match="unknown factor operator"):
        parse_factor_expression({"op": "ema_magic", "args": [{"ref": "x"}]})

    for cs_op in ("cs_rank", "cs_scale", "industry_neutralize"):
        # Parsed when allow_cross_sectional=True (e.g. for AlphaTemplate storage)
        parsed = parse_factor_expression(
            {"op": cs_op, "args": [{"ref": "x"}]},
            allow_cross_sectional=True,
        )
        assert parsed["op"] == cs_op

        # Rejected when allow_cross_sectional=False or evaluated per-symbol
        with pytest.raises(
            FactorRuleValidationError,
            match=f"cross-sectional operator '{cs_op}' is not allowed",
        ):
            parse_factor_expression({"op": cs_op, "args": [{"ref": "x"}]})

        with pytest.raises(
            FactorRuleValidationError,
            match=f"cross-sectional operator '{cs_op}' is not allowed",
        ):
            evaluate_factor_expression(
                {"op": cs_op, "args": [{"ref": "x"}]}, env, params
            )

        artifact = _sample_factor_rule_artifact()
        artifact["strategy_logic"]["signal"] = {"op": cs_op, "args": [{"ref": "rev_yoy"}]}
        with pytest.raises(
            StrategyArtifactValidationError,
            match=f"cross-sectional operator '{cs_op}' is not allowed",
        ):
            validate_strategy_artifact(artifact)


def test_point_in_time_inputs_hide_future_observations() -> None:
    artifact = _sample_factor_rule_artifact()
    closes = [500.0, 505.0, 510.0, 515.0, 520.0]

    base_observations = [
        {"event_time": "2026-01-31", "available_time": "2026-02-10T09:00:00Z", "value": 10.0},
        {"event_time": "2026-02-28", "available_time": "2026-03-10T09:00:00Z", "value": 12.0},
        {"event_time": "2026-03-31", "available_time": "2026-04-10T09:00:00Z", "value": 11.0},
        {"event_time": "2026-04-30", "available_time": "2026-05-10T09:00:00Z", "value": 18.0},
    ]
    # A future observation (May revenue available on 2026-06-10) with an extreme value
    # that would flip the signal from BUY to SELL if it were leaked early.
    with_future_outlier = [
        *base_observations,
        {"event_time": "2026-05-31", "available_time": "2026-06-10T09:00:00Z", "value": -500.0},
    ]

    decision_time_may = "2026-05-15T13:30:00Z"
    view_without_future = evaluate_strategy_view(
        artifact,
        closes,
        features={"rev_yoy": base_observations},
        decision_time=decision_time_may,
    )
    view_with_future = evaluate_strategy_view(
        artifact,
        closes,
        features={"rev_yoy": with_future_outlier},
        decision_time=decision_time_may,
    )

    assert view_without_future == view_with_future
    assert view_with_future["action"] == "BUY"
    assert view_with_future["direction"] == "LONG"

    # Once decision_time reaches 2026-06-10T09:00:00Z, the May observation becomes visible
    view_in_june = evaluate_strategy_view(
        artifact,
        closes,
        features={"rev_yoy": with_future_outlier},
        decision_time="2026-06-10T09:00:00Z",
    )
    assert view_in_june["action"] == "SELL"
    assert view_in_june["signal"] < -1.0


def test_availability_lag_days_enforced_even_when_available_time_is_earlier() -> None:
    artifact = _sample_factor_rule_artifact()
    closes = [100.0, 101.0, 102.0, 103.0]
    # 4th observation has event_time 2026-04-30; lag is 10 days -> effective available 2026-05-10
    obs = [
        {"event_time": "2026-01-31", "available_time": "2026-01-31", "value": 10.0},
        {"event_time": "2026-02-28", "available_time": "2026-02-28", "value": 12.0},
        {"event_time": "2026-03-31", "available_time": "2026-03-31", "value": 11.0},
        {"event_time": "2026-04-30", "available_time": "2026-05-02T00:00:00Z", "value": 20.0},
    ]
    # On 2026-05-05, only 3 observations are visible, which is less than z_window=4
    with pytest.raises(StrategyArtifactValidationError, match="requires sufficient"):
        evaluate_strategy_action(
            artifact,
            closes,
            features={"rev_yoy": obs},
            decision_time="2026-05-05T00:00:00Z",
        )

    # On 2026-05-10, the 4th observation becomes visible
    action = evaluate_strategy_action(
        artifact,
        closes,
        features={"rev_yoy": obs},
        decision_time="2026-05-10T00:00:00Z",
    )
    assert action == "BUY"


def test_numeric_constants_must_be_declared_mutable_controls_and_structure_is_immutable() -> None:
    artifact = _sample_factor_rule_artifact()
    validate_strategy_artifact(artifact)

    # 1. Bare numeric literal inside expression is rejected
    bad_literal = copy.deepcopy(artifact)
    bad_literal["strategy_logic"]["signal"] = {
        "op": "ts_zscore",
        "args": [{"ref": "rev_yoy"}, 4],
    }
    with pytest.raises(
        StrategyArtifactValidationError,
        match="numeric constants in factor_rule_v1 must be declared as",
    ):
        validate_strategy_artifact(bad_literal)

    # 2. const_param classified as immutable instead of mutable control is rejected
    bad_immutable = copy.deepcopy(artifact)
    bad_immutable["mutation_surface"]["controls"] = [
        c
        for c in bad_immutable["mutation_surface"]["controls"]
        if c["parameter_key"] != "entry_z"
    ]
    bad_immutable["mutation_surface"]["immutable_parameters"].append("entry_z")
    with pytest.raises(
        StrategyArtifactValidationError,
        match="must be a mutable control",
    ):
        validate_strategy_artifact(bad_immutable)

    # 3. Mutating a declared control succeeds and keeps strategy_logic structure identical
    child = mutate_strategy_artifact(
        artifact,
        new_artifact_id="strat-tw-rev-yoy-factor-v1-002",
        new_version="1.0.1",
        parameter_updates={"entry_z": 1.0, "z_window": 5},
        source_run_ids=["run-mutate-001"],
    )
    assert child["strategy_logic"] == artifact["strategy_logic"]
    assert child["parameters"]["entry_z"] == 1.0
    assert child["parameters"]["z_window"] == 5


def test_max_holding_bars_triggers_exit_after_hold_window() -> None:
    artifact = _sample_factor_rule_artifact()
    # hold_bars is 3; sequence of 7 observations where bar 3 (index 3) enters LONG,
    # bars 4 and 5 stay in the HOLD band (z-score between -0.5 and 0.8),
    # and bar 6 (3rd held bar) triggers max_holding_bars exit -> SELL.
    series = [10.0, 10.0, 10.0, 20.0, 15.0, 15.0, 15.0]
    closes = [100.0] * len(series)

    base = date(2026, 1, 1)
    observations = [
        {
            "event_time": (base + timedelta(days=30 * i)).isoformat(),
            "available_time": (base + timedelta(days=30 * i)).isoformat(),
            "value": v,
        }
        for i, v in enumerate(series)
    ]
    actions = [
        evaluate_factor_rule_action(
            artifact,
            closes[: i + 1],
            features={"rev_yoy": observations[: i + 1]},
            decision_time=(base + timedelta(days=30 * i + 15)).isoformat(),
        )
        for i in range(3, len(series))
    ]
    assert actions == ["BUY", "HOLD", "HOLD", "SELL"]


def test_vwap_derivation_and_feature_catalogue() -> None:
    register_feature_definition(
        FeatureDefinition(
            dataset="tw_custom_test_ds",
            field="score",
            min_availability_lag_days=2,
            description="Test custom feature",
        )
    )
    defn = get_feature_definition("tw_custom_test_ds", "score")
    assert defn is not None
    assert defn.min_availability_lag_days == 2
    assert any(d.dataset == "tw_monthly_revenue" for d in list_feature_definitions())

    logic = {
        "kind": "factor_rule_v1",
        "inputs": [],
        "signal": {"op": "ratio", "args": [{"ref": "close"}, {"ref": "vwap"}]},
        "entry": {"long_when": {"op": "gt", "args": [{"ref": "signal"}, {"const_param": "th"}]}, "short_when": None},
        "exit": {"max_holding_bars": None, "flat_when": {"op": "lt", "args": [{"ref": "signal"}, {"const_param": "th"}]}},
        "strength": {"op": "clip01", "args": [{"ref": "signal"}]},
    }
    env = resolve_point_in_time_inputs(
        logic,
        [100.0, 105.0],
        features={
            "TradeValue": [1000.0, 2000.0],
            "TradeVolume": [10.0, 20.0],
        },
    )
    assert env["vwap"] == (100.0, 100.0)
    assert required_history_bars(logic, {"th": 1.0}) == 1


@pytest.mark.parametrize("dataset,field,name,key", [
    ("tw_index_daily", "close", "index_px", "close"),
    ("tw_index_daily", "close", "close", "close"),
    ("tw_monthly_revenue", "yoy", "rev_yoy", "yoy"),
    ("tw_monthly_revenue", "yoy", "volume", "volume"),
    ("tw_monthly_revenue", "yoy", "TradeValue", "TradeValue"),
    ("tw_quarterly_statements", "eps", "revenue", "revenue"),
    ("tw_institutional_flows", "foreign_net_shares", "foreign_net_shares", "foreign_net_shares"),
    ("tw_price_1m", "close", "close", "close"),
    ("TWSE_Normalized", "eps", "eps", "eps"),
    ("TWSE_Normalized", "close", "volume", "volume"),
])
def test_non_daily_input_cannot_borrow_a_bare_field(dataset, field, name, key):
    rows = [{"event_time": "2026-03-31T08:00:00Z", "available_time": "2026-04-01T08:00:00Z", "value": 99}]
    spec = {"name": name, "dataset": dataset, "field": field}
    assert _lookup_raw_feature({key: rows}, **spec) is None
    with pytest.raises(FactorRuleValidationError, match=rf"needs_data:{dataset}\.{field}"):
        resolve_point_in_time_inputs(
            {"inputs": [spec]}, [101], features={key: rows}, decision_time="2026-06-01T10:00:00Z"
        )


def test_registering_a_conflicting_field_disables_an_existing_alias(monkeypatch):
    from services.registry import factor_rule as fr

    monkeypatch.setattr(fr, "_FEATURE_CATALOGUE", fr._FEATURE_CATALOGUE.copy())
    monkeypatch.setattr(fr, "_FIELD_OWNER", fr._FIELD_OWNER.copy())
    spec = {"name": "custom_score", "dataset": "tw_monthly_revenue", "field": "yoy"}
    features = {"custom_score": [99]}
    assert _lookup_raw_feature(features, **spec) == [99]

    register_feature_definition(FeatureDefinition(dataset="other_feed", field="custom_score"))
    assert _lookup_raw_feature(features, **spec) is None
    register_feature_definition(FeatureDefinition(dataset="tw_monthly_revenue", field="custom_score"))
    assert _lookup_raw_feature(features, **spec) is None
    features["tw_monthly_revenue.yoy"] = [2]
    assert _lookup_raw_feature(features, **spec) == [2]


@pytest.mark.parametrize("field", ["close", "vwap"])
def test_non_daily_input_cannot_borrow_closes_or_derived_vwap(field):
    spec = {"name": "index_px", "dataset": "tw_index_daily", "field": field}
    with pytest.raises(FactorRuleValidationError, match=rf"needs_data:tw_index_daily\.{field}"):
        resolve_point_in_time_inputs(
            {"inputs": [spec]}, [101], features={"TradeValue": [500], "TradeVolume": [10]}
        )


def test_shared_evaluator_reports_missing_fundamental_despite_matching_daily_name():
    artifact = _sample_factor_rule_artifact()
    logic = artifact["strategy_logic"]
    logic["inputs"][0]["name"] = "close"
    logic["signal"] = {"ref": "close"}
    daily = [{"event_time": "2026-04-01", "available_time": "2026-04-01", "value": 99}]
    with pytest.raises(FactorRuleValidationError, match=r"needs_data:tw_monthly_revenue\.yoy"):
        evaluate_factor_rule_view(artifact, [101], features={"close": daily}, decision_time="2026-05-16")


@pytest.mark.parametrize("layout", ["dot", "colon", "nested"])
@pytest.mark.parametrize("name", ["close", "rev_yoy"])
def test_qualified_fundamental_wins_and_respects_available_time(layout, name):
    artifact = _sample_factor_rule_artifact()
    logic = artifact["strategy_logic"]
    logic["inputs"][0]["name"] = name
    logic["signal"] = {"ref": name}
    daily = [{"event_time": "2026-04-01", "available_time": "2026-04-01", "value": 99}]
    filing = [{"event_time": "2026-03-31", "available_time": "2026-05-16T10:00:00Z", "value": 2}]
    features = {name: daily}
    if layout == "nested":
        features["tw_monthly_revenue"] = {"yoy": filing}
    else:
        features["tw_monthly_revenue.yoy" if layout == "dot" else "tw_monthly_revenue:yoy"] = filing
    with pytest.raises(FactorRuleValidationError, match="no visible observations"):
        evaluate_factor_rule_view(artifact, [101], features=features, decision_time="2026-05-16T09:59:59Z")
    for decision in ("2026-05-16T10:00:00Z", "2026-05-16T10:00:01Z"):
        view = evaluate_factor_rule_view(artifact, [101], features=features, decision_time=decision)
        assert view["signal"] == 2


@pytest.mark.parametrize("dataset", sorted(PRICE_VOLUME_DATASETS - INTRADAY_PRICE_VOLUME_DATASETS))
def test_daily_price_aliases_keep_field_close_and_vwap_fallbacks(dataset):
    inputs = [{"name": f"stock_{field}", "dataset": dataset, "field": field}
              for field in ("open", "close", "vwap")]
    env = resolve_point_in_time_inputs(
        {"inputs": inputs}, [101], features={"open": [98], "TradeValue": [500], "TradeVolume": [10]}
    )
    assert (env["stock_open"], env["stock_close"], env["stock_vwap"]) == ((98,), (101,), (50,))


def test_normalized_daily_panel_resolves_aligned_price_columns_together():
    fields = ("open", "high", "low", "close", "volume", "vwap")
    inputs = [{"name": field, "dataset": "TWSE_Normalized", "field": field} for field in fields]
    features = {
        field: [{"event_time": day, "available_time": day, "value": i + offset}
                for day, offset in (("2026-05-18", 0), ("2026-05-19", 10))]
        for i, field in enumerate(fields, 1)
    }
    env = resolve_point_in_time_inputs(
        {"inputs": inputs}, None, features=features, decision_time="2026-05-18"
    )
    assert env == {field: (float(i),) for i, field in enumerate(fields, 1)}


def test_daily_vwap_cannot_come_from_a_preceding_fundamental_alias():
    inputs = [
        {"name": "vwap", "dataset": "tw_quarterly_statements", "field": "eps"},
        {"name": "stock_vwap", "dataset": "tw_price_daily", "field": "vwap"},
    ]
    filing = [{"event_time": "2026-03-31", "available_time": "2026-05-16", "value": 2}]
    env = resolve_point_in_time_inputs(
        {"inputs": inputs}, [101], features={"tw_quarterly_statements.eps": filing}, decision_time="2026-06-01"
    )
    assert env["vwap"] == (2,)
    assert env["stock_vwap"] == (101,)


def test_dated_minute_alias_keeps_priority_over_generated_column():
    spec = {"name": "px", "dataset": "tw_price_5m", "field": "close"}
    row = {"event_time": "2026-05-18T01:05:00Z", "available_time": "2026-05-18T01:05:00Z", "value": 1}
    features = {"px": [dict(row, value=2)], "tw_price_5m": {"close": [row]}}
    env = resolve_point_in_time_inputs(
        {"inputs": [spec]}, None, features=features, decision_time="2026-05-18T01:10:00Z"
    )
    assert env["px"] == (2,)


def test_shared_evaluator_rejects_timestamp_free_catalogued_feature() -> None:
    artifact = _sample_factor_rule_artifact()
    with pytest.raises(FactorRuleValidationError, match="event_time and available_time"):
        evaluate_factor_rule_view(
            artifact,
            [100.0] * 4,
            features={"rev_yoy": [10.0, 12.0, 11.0, 19.0]},
            decision_time="2026-01-01",
        )


def test_shared_evaluator_rejects_uncatalogued_dataset() -> None:
    artifact = _sample_factor_rule_artifact()
    artifact["strategy_logic"]["inputs"][0]["dataset"] = "tw_not_in_catalogue"
    with pytest.raises(FactorRuleValidationError, match="governed feature catalogue"):
        evaluate_factor_rule_view(
            artifact,
            [100.0] * 4,
            features={"rev_yoy": [10.0, 12.0, 11.0, 19.0]},
            decision_time="2026-01-01",
        )


def test_price_only_factor_rule_does_not_require_decision_time() -> None:
    artifact = _sample_factor_rule_artifact()
    inp = artifact["strategy_logic"]["inputs"][0]
    inp.update({"name": "close", "dataset": "tw_price_daily", "field": "close"})
    inp["availability_lag_days"] = 0
    artifact["strategy_logic"]["signal"]["args"][0] = {"ref": "close"}
    view = evaluate_factor_rule_view(artifact, [10.0, 11.0, 10.5, 18.0])
    assert view is not None
    # Non-price inputs still require a decision_time.
    artifact2 = _sample_factor_rule_artifact()
    with pytest.raises(FactorRuleValidationError):
        evaluate_factor_rule_view(
            artifact2,
            [100.0] * 4,
            features={"rev_yoy": [{"value": 1.0, "event_time": "2026-01-01", "available_time": "2026-01-02"}]},
        )


# --- structural mutation operators (EVOLUTION-AUTO-CONSUMER-SEARCH) ---------

def _mutate(operator: str | None, seed: int = 7, artifact: dict[str, Any] | None = None):
    import random
    from services.registry import factor_rule as fr

    from services.registry.factor_rule import mutate_factor_rule_structure

    art = artifact or _sample_factor_rule_artifact()
    return art, mutate_factor_rule_structure(
        art["strategy_logic"],
        art["parameters"],
        art["mutation_surface"]["controls"],
        rng=random.Random(seed),
        operator=operator,
    )


@pytest.mark.parametrize("operator", ["change_window", "swap_operator", "add_filter", "change_exit"])
def test_structural_mutation_produces_valid_artifact_and_leaves_parent_untouched(operator: str) -> None:
    parent = _sample_factor_rule_artifact()
    snapshot = copy.deepcopy(parent)
    art, result = _mutate(operator, artifact=parent)
    assert parent == snapshot
    child = copy.deepcopy(parent)
    child["strategy_logic"] = result["strategy_logic"]
    child["parameters"] = result["parameters"]
    child["mutation_surface"]["controls"] = result["controls"]
    child["artifact_id"] = "strat-child"
    child["version"] = "1.0.1"
    child["lineage"]["parent_registry_ids"] = [parent["artifact_id"]]
    validate_strategy_artifact(child)
    assert result["mutation"]["operator"] == operator
    assert (result["strategy_logic"], result["parameters"]) != (parent["strategy_logic"], parent["parameters"])


def test_add_filter_uses_catalogue_feature_and_declared_controls_then_remove_restores() -> None:
    parent, added = _mutate("add_filter")
    desc = added["mutation"]
    assert get_feature_definition(desc["dataset"], desc["field"]) is not None
    keys = {c["parameter_key"] for c in added["controls"]}
    assert set(desc["parameters"]) <= keys
    lag = next(i for i in added["strategy_logic"]["inputs"] if i["name"] == desc["input"])
    assert lag["availability_lag_days"] >= get_feature_definition(desc["dataset"], desc["field"]).min_availability_lag_days

    import random
    from services.registry import factor_rule as fr

    from services.registry.factor_rule import mutate_factor_rule_structure

    removed = mutate_factor_rule_structure(
        added["strategy_logic"], added["parameters"], added["controls"],
        rng=random.Random(1), operator="remove_filter",
    )
    assert removed["strategy_logic"] == parent["strategy_logic"]
    assert removed["parameters"] == parent["parameters"]


def test_remove_filter_without_added_filter_is_refused() -> None:
    from services.registry.factor_rule import FactorRuleMutationError

    with pytest.raises(FactorRuleMutationError):
        _mutate("remove_filter")


def test_unseeded_choice_is_deterministic_for_a_seed() -> None:
    assert _mutate(None, seed=3)[1] == _mutate(None, seed=3)[1]


def test_repeated_mutation_decisions_register_unique_family_revisions_in_the_real_registry(monkeypatch) -> None:
    """Siblings of one parent get distinct immutable versions; a stale allocation is a 409, a fresh one registers."""
    from fastapi.testclient import TestClient

    from services.governance.test_approval_authority import configure_registry_unit_auth, registry_unit_headers
    from services.registry.service import app
    from services.registry.storage import reset_store
    from services.research.alpha_replication import evolution_search as es

    configure_registry_unit_auth(monkeypatch)
    reset_store()
    try:
        parent = _sample_factor_rule_artifact()
        with TestClient(app, headers=registry_unit_headers()) as client:
            def post(artifact: dict[str, Any]):
                return client.post("/api/registry/strategy-artifacts", json={
                    "registry_id": artifact["artifact_id"], "artifact_state": "candidate", "strategy_artifact": artifact})

            assert post(parent).status_code == 200
            versions = []
            for n in range(3):
                listed = client.get(f"/api/registry/strategies/{parent['strategy_id']}/strategy-artifacts").json()
                known = [row["entry"]["version"] for row in listed]
                child, _ = es.build_child_artifact(
                    parent, decision_id=f"evd-real-{n}", kind="mutate", existing_versions=known,
                    structural_operator="change_window")
                response = post(child)
                assert response.status_code == 200, response.text
                versions.append(child["version"])
            assert versions == ["1.1.0", "1.2.0", "1.3.0"]
            stale, _ = es.build_child_artifact(parent, decision_id="evd-real-stale", kind="mutate",
                                               structural_operator="change_window")  # no family view: 1.1.0 again
            assert stale["version"] == "1.1.0"
            assert post(stale).status_code == 409
    finally:
        reset_store()


def test_regime_index_and_breadth_features_are_governed_inputs() -> None:
    for dataset, field in (("tw_index_daily", "close"), ("tw_index_daily", "open"),
                           ("tw_market_breadth_daily", "whole_market_advancers"),
                           ("tw_market_breadth_daily", "stocks_limit_down")):
        definition = get_feature_definition(dataset, field)
        assert definition is not None and definition.min_availability_lag_days == 0
    assert get_feature_definition("tw_index_daily", "volume") is None


def test_tx_daily_front_month_series_are_mirrored_with_declared_lag() -> None:
    from services.source_ingestion.feature_catalogue import lag_days_for

    for name in ("tx_front_month_settlement_price", "tx_total_open_interest"):
        definition = get_feature_definition("taifex_market_tx_daily", name)
        assert definition.min_availability_lag_days == lag_days_for("taifex_market_tx_daily", name) == 0
        assert definition.release_cadence == "daily"


def test_trailing_bars_required_bounds_every_operator_exactly():
    """The latest value over the last L bars equals the latest value over the whole history."""
    import random
    from services.registry import factor_rule as fr

    ops = sorted(fr.TIME_SERIES_OPERATORS)
    rng = random.Random(20261202)
    close = [100.0 + rng.uniform(-5, 5) for _ in range(120)]
    open_ = [c + rng.uniform(-1, 1) for c in close]
    env = {"close": tuple(close), "open": tuple(open_)}
    parameters = {"w": 5, "k": 3, "q": 0.3}
    w, k, q = ({"const_param": n} for n in ("w", "k", "q"))
    c, o = {"ref": "close"}, {"ref": "open"}
    nodes = []
    for op in ops:
        arity = fr.OPERATOR_ARITY[op]
        if op in {"lag", "delta", "pct_change"}:
            nodes.append({"op": op, "args": [c, k]})
        elif op == "ts_quantile":
            nodes.append({"op": op, "args": [c, w, q]})
        elif op in {"ts_corr", "ts_cov"}:
            nodes.append({"op": op, "args": [c, o, w]})
        elif op.startswith("ts_"):
            nodes.append({"op": op, "args": [c, w]})
        elif arity == 1:
            nodes.append({"op": op, "args": [{"op": "sub", "args": [c, o]}]})
        else:
            nodes.append({"op": op, "args": [c, o]})
    nodes.append({"op": "ts_mean", "args": [{"op": "delta", "args": [{"op": "sub", "args": [c, o]}, k]}, w]})
    nodes.append({"op": "gt", "args": [{"op": "ts_zscore", "args": [c, w]}, {"op": "lag", "args": [o, k]}]})
    checked = 0
    for node in nodes:
        try:
            parsed = fr.parse_factor_expression(node, allow_literal_constants=False)
        except fr.FactorRuleValidationError:
            continue
        need = fr.trailing_bars_required(parsed, parameters)
        assert need is not None, node
        try:
            full = fr.evaluate_factor_expression(parsed, env, parameters)
        except fr.FactorRuleValidationError:
            full = None
        for extra in (0, 1):
            tail = {name: series[-(need + extra):] for name, series in env.items()}
            try:
                trimmed = fr.evaluate_factor_expression(parsed, tail, parameters)
            except fr.FactorRuleValidationError:
                trimmed = None
            assert trimmed == full, (node, need, extra)
        checked += 1
    assert checked >= 30
    assert fr.trailing_bars_required({"op": "mystery", "args": []}, parameters) is None
    assert fr.trailing_bars_required({"ref": "signal"}, parameters) is None


def test_evaluator_semantics_version_pinning_and_constant_corr_rsquare() -> None:
    from services.registry import factor_rule as fr

    const_env = {"a": [5.0, 5.0, 5.0], "b": [1.0, 2.0, 3.0]}
    corr_node = {"op": "ts_corr", "args": [{"ref": "a"}, {"ref": "b"}, {"const_param": "w"}]}
    rsq_node = {"op": "ts_rsquare", "args": [{"ref": "a"}, {"const_param": "w"}]}

    # Explicitly pinned v1 preserves legacy scalar 0.0 compatibility.
    assert evaluate_factor_expression(
        corr_node, const_env, {"w": 3}, evaluator_semantics_version=fr.EVALUATOR_SEMANTICS_V1
    ) == 0.0
    assert evaluate_factor_expression(
        rsq_node, const_env, {"w": 3}, evaluator_semantics_version=fr.EVALUATOR_SEMANTICS_V1
    ) == 0.0
    # Default scalar path remains pinned to v1.
    assert evaluate_factor_expression(corr_node, const_env, {"w": 3}) == 0.0
    assert evaluate_factor_expression(rsq_node, const_env, {"w": 3}) == 0.0

    # Under v2, undefined constant-series ts_corr and ts_rsquare are null (zero_variance), not 0.0.
    with pytest.raises(FactorRuleValidationError, match="zero_variance"):
        evaluate_factor_expression(
            corr_node, const_env, {"w": 3}, evaluator_semantics_version=fr.EVALUATOR_SEMANTICS_V2
        )
    with pytest.raises(FactorRuleValidationError, match="zero_variance"):
        evaluate_factor_expression(
            rsq_node, const_env, {"w": 3}, evaluator_semantics_version=fr.EVALUATOR_SEMANTICS_V2
        )

    # Legitimate zeros remain 0.0 under v2 as well as v1.
    zero_corr_env = {"a": [1.0, 2.0, 3.0], "b": [1.0, 3.0, 1.0]}
    assert evaluate_factor_expression(
        corr_node, zero_corr_env, {"w": 3}, evaluator_semantics_version=fr.EVALUATOR_SEMANTICS_V2
    ) == pytest.approx(0.0, abs=1e-12)
    assert evaluate_factor_expression(
        rsq_node, {"a": [1.0, 3.0, 1.0]}, {"w": 3}, evaluator_semantics_version=fr.EVALUATOR_SEMANTICS_V2
    ) == pytest.approx(0.0, abs=1e-12)

    # Nullable input raises controlled FactorRuleValidationError (never TypeError).
    with pytest.raises(FactorRuleValidationError, match="missing_input"):
        evaluate_factor_expression(
            {"ref": "a"}, {"a": [1.0, None]}, {}, evaluator_semantics_version=fr.EVALUATOR_SEMANTICS_V2
        )

    # Unknown version fails closed everywhere.
    with pytest.raises(FactorRuleValidationError) as exc_info:
        evaluate_factor_expression(
            {"ref": "a"}, const_env, {}, evaluator_semantics_version="factor_rule_eval.v0"
        )
    assert exc_info.value.code == "EVALUATOR_VERSION_UNSUPPORTED"


def test_evaluate_factor_rule_view_explicit_v1_vs_v2_semantics() -> None:
    from services.registry import factor_rule as fr

    artifact = _sample_factor_rule_artifact()
    # Constant revenue series triggers zero-variance ts_zscore on signal.
    const_obs = [
        {"event_time": "2026-01-31", "available_time": "2026-02-10T09:00:00Z", "value": 10.0},
        {"event_time": "2026-02-28", "available_time": "2026-03-10T09:00:00Z", "value": 10.0},
        {"event_time": "2026-03-31", "available_time": "2026-04-10T09:00:00Z", "value": 10.0},
        {"event_time": "2026-04-30", "available_time": "2026-05-10T09:00:00Z", "value": 10.0},
    ]
    # v1 (default) retains legacy 0.0 z-score -> HOLD.
    view_v1 = evaluate_factor_rule_view(
        artifact,
        [100.0] * 4,
        features={"rev_yoy": const_obs},
        decision_time="2026-05-15T13:30:00Z",
        evaluator_semantics_version=fr.EVALUATOR_SEMANTICS_V1,
    )
    assert view_v1["signal"] == 0.0 and view_v1["action"] == "HOLD"

    # v2 rejects undefined zero-variance signal rather than emitting fake 0.0.
    with pytest.raises(FactorRuleValidationError, match="sufficient point-in-time history"):
        evaluate_factor_rule_view(
            artifact,
            [100.0] * 4,
            features={"rev_yoy": const_obs},
            decision_time="2026-05-15T13:30:00Z",
            evaluator_semantics_version=fr.EVALUATOR_SEMANTICS_V2,
        )


def test_validity_reason_enum_and_warmup_count_helper() -> None:
    from services.registry import factor_rule as fr

    assert set(fr.VALIDITY_REASON_CATEGORY.keys()) == set(fr.VALIDITY_REASONS)
    assert set(fr.VALIDITY_REASON_CATEGORY.values()) == {
        "ok",
        "warmup",
        "missing_input",
        "pit_unavailable",
        "arithmetic_undefined",
    }
    pts = (
        fr.FactorSeriesPoint("2026-11-02T05:30:00Z", None, fr.VALIDITY_REASON_INSUFFICIENT_HISTORY),
        fr.FactorSeriesPoint("2026-11-03T05:30:00Z", None, fr.VALIDITY_REASON_ZERO_DENOMINATOR),
        fr.FactorSeriesPoint("2026-11-04T05:30:00Z", 1.0, None),
        fr.FactorSeriesPoint("2026-11-05T05:30:00Z", 1.0, None),
    )
    assert fr.compute_warmup_count(pts) == 1
    assert fr.compute_warmup_count(pts[1:]) == 0


def _price_only_artifact():
    artifact = _sample_factor_rule_artifact()
    artifact["strategy_logic"] = {
        "kind": "factor_rule_v1",
        "inputs": [{"name": "price", "dataset": "tw_price_daily", "field": "close", "availability_lag_days": 0}],
        "signal": {"ref": "price"},
        "entry": {"long_when": {"op": "gt", "args": [{"ref": "signal"}, {"const_param": "entry_z"}]},
                  "short_when": None},
        "exit": {"max_holding_bars": {"const_param": "hold_bars"}, "flat_when": None},
        "strength": {"op": "clip01", "args": [{"ref": "signal"}]},
    }
    return artifact


NOW = "2026-06-01T08:00:00Z"


def test_rule_eval_reuse_validates_once_and_replays_position_per_call():
    artifact = _price_only_artifact()
    calls = {"n": 0}
    reuse = fr.RuleEvalReuse()
    original = fr.validate_factor_rule_logic
    closes = [100.0 + i for i in range(60)]

    def run(direction, held, reuse_key="k"):
        return fr.evaluate_factor_rule_view(
            artifact, closes, decision_time=NOW, current_direction=direction, holding_bars=held,
            include_position_state=True, _reuse=reuse, _reuse_key=reuse_key)

    import unittest.mock as mock
    with mock.patch.object(fr, "validate_factor_rule_logic", side_effect=lambda *a, **k: (
            calls.__setitem__("n", calls["n"] + 1), original(*a, **k))[1]):
        results = [run("FLAT", 0), run("LONG", 3), run("SHORT", 1), run("FLAT", 0)]
    assert calls["n"] == 1
    for (direction, held), got in zip([("FLAT", 0), ("LONG", 3), ("SHORT", 1), ("FLAT", 0)], results):
        assert got == fr.evaluate_factor_rule_view(
            artifact, closes, decision_time=NOW, current_direction=direction, holding_bars=held, include_position_state=True)


def test_rule_eval_reuse_does_not_apply_without_a_supplied_position():
    artifact = _price_only_artifact()
    closes = [100.0 + i for i in range(60)]
    reuse = fr.RuleEvalReuse()
    got = fr.evaluate_factor_rule_view(artifact, closes, decision_time=NOW, _reuse=reuse, _reuse_key="k", include_position_state=True)
    assert got == fr.evaluate_factor_rule_view(artifact, closes, decision_time=NOW, include_position_state=True)
    assert not reuse.has_last_bar("k")


def test_rule_eval_reuse_replays_the_same_validation_error():
    artifact = _price_only_artifact()
    reuse = fr.RuleEvalReuse()
    short = [100.0, float("nan")]
    messages = []
    for _ in range(2):
        with pytest.raises(fr.FactorRuleValidationError) as caught:
            fr.evaluate_factor_rule_view(artifact, short, decision_time=NOW, current_direction="FLAT", holding_bars=0,
                                         _reuse=reuse, _reuse_key="k")
        messages.append(str(caught.value))
    with pytest.raises(fr.FactorRuleValidationError) as direct:
        fr.evaluate_factor_rule_view(artifact, short, decision_time=NOW, current_direction="FLAT", holding_bars=0)
    assert messages == [str(direct.value)] * 2
