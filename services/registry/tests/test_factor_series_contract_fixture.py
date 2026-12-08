"""Frozen parity and v2 contract tests for services.registry.factor_rule."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from services.registry import factor_rule as fr

_FIXTURES_DIR = Path(__file__).parent / "fixtures"
_DOC = json.loads((_FIXTURES_DIR / "factor_series_parity.v1.json").read_text())
_V2_DOC = json.loads((_FIXTURES_DIR / "factor_series_semantics.v2.json").read_text())
_STAMPS = [p["timestamp"] for p in _DOC["inputs"]["close"]]
_CLOSES = tuple(p["value"] for p in _DOC["inputs"]["close"])

# In factor_series_parity.v1.json, arithmetic-null cases recorded the legacy leading-null
# count rather than structural warmup; v2 distinguishes arithmetic nulls (warmup_count=0).
_V1_ARITHMETIC_ONLY_CASES = {"div_zero_denominator_is_null", "null_log_nonpositive"}


@pytest.mark.parametrize("case_id", sorted(_DOC["cases"]))
def test_series_matches_frozen_fixture(case_id):
    case = _DOC["cases"][case_id]
    points, warmup = fr.evaluate_factor_series(
        case["expression"], {"close": _CLOSES}, case["parameters"], _STAMPS
    )
    assert [t for t, _ in points] == _STAMPS
    for (_, value), exp in zip(points, case["expected_points"]):
        if exp["value"] is None:
            assert value is None  # null, never zero-filled
        else:
            assert value == pytest.approx(exp["value"], abs=1e-9)
    expected_warmup = 0 if case_id in _V1_ARITHMETIC_ONLY_CASES else case["warmup_count"]
    assert warmup == expected_warmup
    last = case["evaluate_factor_expression_last"]
    if last is None:
        assert points[-1][1] is None
    else:
        assert points[-1][1] == pytest.approx(last)
    assert all(v is None or math.isfinite(v) for _, v in points)


@pytest.mark.parametrize("case_id", sorted(_V2_DOC["cases"]))
def test_v2_semantic_contract_fixture(case_id):
    case = _V2_DOC["cases"][case_id]
    result = fr.evaluate_factor_series_detailed(
        case["expression"],
        case["inputs"],
        case["parameters"],
        case["timestamps"],
        case.get("input_timestamps"),
        evaluator_semantics_version=fr.EVALUATOR_SEMANTICS_V2,
    )
    assert result.evaluator_semantics_version == fr.EVALUATOR_SEMANTICS_V2
    assert result.warmup_count == case["warmup_count"]
    assert len(result.points) == len(case["expected_points"])
    for got, exp in zip(result.points, case["expected_points"]):
        assert got.timestamp == exp["timestamp"]
        assert got.validity_reason == exp["validity_reason"]
        if exp["value"] is None:
            assert got.value is None
        else:
            assert got.value == pytest.approx(exp["value"], abs=1e-9)
            assert math.isfinite(got.value)
    # Wire payload must never contain NaN/Infinity.
    json.dumps(result.to_point_dicts(), allow_nan=False)


def test_digest_is_stable_and_parameter_sensitive():
    e = {"op": "ts_mean", "args": [{"ref": "close"}, {"const_param": "w"}]}
    assert fr.factor_rule_digest(e, {"w": 3}) == fr.factor_rule_digest(e, {"w": 3})
    assert fr.factor_rule_digest(e, {"w": 3}) != fr.factor_rule_digest(e, {"w": 4})


def test_scalar_only_expression_broadcasts_across_timestamps():
    points, warmup = fr.evaluate_factor_series(
        {"const_param": "k"}, {"close": _CLOSES}, {"k": 2.5}, _STAMPS
    )
    assert [t for t, _ in points] == _STAMPS
    assert all(v == 2.5 for _, v in points) and warmup == 0


def test_timestamp_join_aligns_on_utc_not_tail_index():
    stamps = ["2026-11-02T00:00:00Z", "2026-11-03T00:00:00Z", "2026-11-04T00:00:00Z"]
    expr = {"op": "add", "args": [{"ref": "a"}, {"ref": "b"}]}
    # b is missing the first bar and uses a +08:00 offset for the same instants.
    points, _ = fr.evaluate_factor_series(
        expr, {"a": (1.0, 2.0, 3.0), "b": (20.0, 30.0)}, {}, stamps,
        {"b": ["2026-11-03T08:00:00+08:00", "2026-11-04T00:00:00Z"]},
    )
    assert [v for _, v in points] == [None, 22.0, 33.0]


def test_unaligned_lengths_without_axis_are_rejected():
    expr = {"op": "add", "args": [{"ref": "a"}, {"ref": "b"}]}
    with pytest.raises(fr.FactorRuleValidationError):
        fr.evaluate_factor_series(expr, {"a": (1.0, 2.0, 3.0), "b": (1.0, 2.0)}, {}, ["2026-11-02", "2026-11-03", "2026-11-04"])


def test_zero_denominator_is_null_in_series_but_zero_in_live_evaluator():
    stamps = ["2026-11-02", "2026-11-03", "2026-11-04"]
    for op_node in (
        {"op": "div", "args": [{"ref": "a"}, {"ref": "z"}]},
        {"op": "ratio", "args": [{"ref": "a"}, {"ref": "z"}]},
    ):
        pts, _ = fr.evaluate_factor_series(op_node, {"a": (1.0, 2.0, 3.0), "z": (0.0, 0.0, 0.0)}, {}, stamps)
        assert all(v is None for _, v in pts)
    pc, _ = fr.evaluate_factor_series(
        {"op": "pct_change", "args": [{"ref": "a"}, {"const_param": "k"}]}, {"a": (0.0, 1.0, 2.0)}, {"k": 1}, stamps)
    assert pc[1][1] is None and pc[2][1] == 1.0
    zs, _ = fr.evaluate_factor_series(
        {"op": "ts_zscore", "args": [{"ref": "a"}, {"const_param": "w"}]}, {"a": (5.0, 5.0, 5.0)}, {"w": 3}, stamps)
    assert zs[2][1] is None


def test_zero_denominator_live_evaluator_stays_zero():
    env = {"a": (1.0, 2.0, 3.0), "z": (0.0, 0.0, 0.0)}
    expr = {"op": "div", "args": [{"ref": "a"}, {"ref": "z"}]}
    assert fr.evaluate_factor_expression(expr, env, {}) == 0.0
    pts, _ = fr.evaluate_factor_series(expr, env, {}, ["2026-11-02", "2026-11-03", "2026-11-04"])
    assert pts[-1][1] is None


def test_join_handles_none_inputs_and_rejects_non_monotonic_axes():
    stamps = ["2026-11-02", "2026-11-03", "2026-11-04"]
    expr = {"op": "add", "args": [{"ref": "a"}, {"ref": "b"}]}
    pts, _ = fr.evaluate_factor_series(expr, {"a": (1.0, None, 3.0), "b": (1.0, 1.0, 1.0)}, {}, stamps)
    assert [v for _, v in pts] == [2.0, None, 4.0]
    with pytest.raises(fr.FactorRuleValidationError):
        fr.evaluate_factor_series(expr, {"a": (1.0, 2.0), "b": (1.0, 1.0)}, {}, stamps[::-1][:2])
    with pytest.raises(fr.FactorRuleValidationError):
        fr.evaluate_factor_series(expr, {"a": (1.0, 2.0, 3.0), "b": (1.0, 2.0)}, {}, stamps,
                                  {"b": ["2026-11-04", "2026-11-03"]})


def test_rolling_cost_sums_across_ast():
    e = {"op": "add", "args": [
        {"op": "ts_mean", "args": [{"ref": "c"}, {"const_param": "w"}]},
        {"op": "ts_std", "args": [{"ref": "c"}, {"const_param": "w"}]}]}
    single = fr.rolling_cost({"op": "ts_mean", "args": [{"ref": "c"}, {"const_param": "w"}]}, {"w": 10}, 100)
    assert fr.rolling_cost(e, {"w": 10}, 100) > 2 * single - 1


def test_no_unversioned_contextvar_split_and_explicit_version_pin():
    # Unversioned ContextVar semantic split is replaced by explicit evaluator_semantics_version.
    assert not hasattr(fr, "_NULL_ON_ZERO_DENOM")
    stamps = ["2026-11-02T05:30:00Z", "2026-11-03T05:30:00Z", "2026-11-04T05:30:00Z"]
    env = {"a": [5.0, 5.0, 5.0], "b": [1.0, 2.0, 3.0], "z": [0.0, 0.0, 0.0]}

    # Same AST evaluated under explicitly pinned v1 vs v2.
    for expr, params in (
        ({"op": "div", "args": [{"ref": "b"}, {"ref": "z"}]}, {}),
        ({"op": "ts_zscore", "args": [{"ref": "a"}, {"const_param": "w"}]}, {"w": 2}),
        ({"op": "ts_corr", "args": [{"ref": "a"}, {"ref": "b"}, {"const_param": "w"}]}, {"w": 2}),
        ({"op": "ts_rsquare", "args": [{"ref": "a"}, {"const_param": "w"}]}, {"w": 2}),
    ):
        v1 = fr.evaluate_factor_series_detailed(
            expr, env, params, stamps, evaluator_semantics_version=fr.EVALUATOR_SEMANTICS_V1
        )
        v2 = fr.evaluate_factor_series_detailed(
            expr, env, params, stamps, evaluator_semantics_version=fr.EVALUATOR_SEMANTICS_V2
        )
        assert v1.evaluator_semantics_version == fr.EVALUATOR_SEMANTICS_V1
        assert v2.evaluator_semantics_version == fr.EVALUATOR_SEMANTICS_V2
        assert v1.points[-1].value == 0.0 and v1.points[-1].validity_reason is None
        assert v2.points[-1].value is None and v2.points[-1].validity_reason in {
            fr.VALIDITY_REASON_ZERO_DENOMINATOR,
            fr.VALIDITY_REASON_ZERO_VARIANCE,
        }
        # F14: identical rule_digest, distinct execution identity per semantics version.
        assert fr.factor_rule_digest(expr, params) == fr.factor_rule_digest(expr, params)
        d1 = fr.factor_execution_digest(
            expr, params, evaluator_semantics_version=fr.EVALUATOR_SEMANTICS_V1, dataset_version="ds1"
        )
        d2 = fr.factor_execution_digest(
            expr, params, evaluator_semantics_version=fr.EVALUATOR_SEMANTICS_V2, dataset_version="ds1"
        )
        assert d1 != d2

    # Unknown evaluator_semantics_version fails closed with EVALUATOR_VERSION_UNSUPPORTED.
    with pytest.raises(fr.FactorRuleValidationError) as exc_info:
        fr.evaluate_factor_series_detailed(
            {"ref": "a"}, env, {}, stamps, evaluator_semantics_version="factor_rule_eval.v99"
        )
    assert exc_info.value.code == "EVALUATOR_VERSION_UNSUPPORTED"


def test_f5_constant_ols_and_stats_preserve_legitimate_zeros():
    stamps = ["2026-11-02T05:30:00Z", "2026-11-03T05:30:00Z", "2026-11-04T05:30:00Z"]
    env = {"c": [5.0, 5.0, 5.0], "x": [1.0, 2.0, 3.0]}
    for op in ("ts_std", "ts_slope", "ts_resi"):
        res = fr.evaluate_factor_series_detailed(
            {"op": op, "args": [{"ref": "c"}, {"const_param": "w"}]},
            env,
            {"w": 2},
            stamps,
        )
        assert [p.value for p in res.points] == [None, 0.0, 0.0]
        assert [p.validity_reason for p in res.points] == [
            fr.VALIDITY_REASON_INSUFFICIENT_HISTORY,
            None,
            None,
        ]
        assert res.warmup_count == 1
    cov = fr.evaluate_factor_series_detailed(
        {"op": "ts_cov", "args": [{"ref": "c"}, {"ref": "x"}, {"const_param": "w"}]},
        env,
        {"w": 2},
        stamps,
    )
    assert [p.value for p in cov.points] == [None, 0.0, 0.0]
    assert [p.validity_reason for p in cov.points] == [
        fr.VALIDITY_REASON_INSUFFICIENT_HISTORY,
        None,
        None,
    ]
    assert cov.warmup_count == 1


def test_f7_equal_length_different_timestamps_join_not_positional():
    axis = [
        "2026-11-02T05:30:00Z",
        "2026-11-03T05:30:00Z",
        "2026-11-04T05:30:00Z",
        "2026-11-05T05:30:00Z",
    ]
    # Both a and b have length 3, but on different timestamps!
    res = fr.evaluate_factor_series_detailed(
        {"op": "add", "args": [{"ref": "a"}, {"ref": "b"}]},
        {"a": [10.0, 20.0, 30.0], "b": [1.0, 2.0, 3.0]},
        {},
        axis,
        input_timestamps={
            "a": ["2026-11-02T05:30:00Z", "2026-11-03T05:30:00Z", "2026-11-04T05:30:00Z"],
            "b": ["2026-11-03T05:30:00Z", "2026-11-04T05:30:00Z", "2026-11-05T05:30:00Z"],
        },
    )
    assert [p.value for p in res.points] == [None, 21.0, 32.0, None]
    assert [p.validity_reason for p in res.points] == [
        fr.VALIDITY_REASON_MISSING_INPUT,
        None,
        None,
        fr.VALIDITY_REASON_MISSING_INPUT,
    ]
    assert res.warmup_count == 0


def test_f8_and_f9_per_bar_pit_and_governed_lag_policy():
    t1, t2, t3 = "2026-11-02T05:30:00Z", "2026-11-03T05:30:00Z", "2026-11-04T05:30:00Z"
    axis = [t1, t2, t3]

    # F8: event at t1, available at t3, governed lag allows t2 (1 day) -> only eligible at t3.
    f8 = fr.evaluate_factor_series_detailed(
        {"ref": "rev"},
        {"rev": [{"event_time": t1, "available_time": t3, "value": 42.0}]},
        {},
        axis,
        input_lags={"rev": fr.InputPITPolicy(lag_value=1, lag_unit="days", projection="latest_as_of")},
    )
    assert [p.value for p in f8.points] == [None, None, 42.0]
    assert [p.validity_reason for p in f8.points] == [
        fr.VALIDITY_REASON_NOT_YET_AVAILABLE,
        fr.VALIDITY_REASON_NOT_YET_AVAILABLE,
        None,
    ]
    assert f8.warmup_count == 0

    # F9: event at t1, available at t1, governed lag is 2 days (reaches t3) -> only eligible at t3.
    f9 = fr.evaluate_factor_series_detailed(
        {"ref": "rev"},
        {"rev": [{"event_time": t1, "available_time": t1, "value": 99.0}]},
        {},
        axis,
        input_lags={"rev": fr.InputPITPolicy(lag_value=2, lag_unit="days", projection="latest_as_of")},
    )
    assert [p.value for p in f9.points] == [None, None, 99.0]
    assert [p.validity_reason for p in f9.points] == [
        fr.VALIDITY_REASON_NOT_YET_AVAILABLE,
        fr.VALIDITY_REASON_NOT_YET_AVAILABLE,
        None,
    ]
    assert f9.warmup_count == 0


def test_f15_later_history_eligibility_without_rewriting_earlier_bar():
    # Bar 1 observation is only available at bar 2: must NEVER be visible on bar 1,
    # but may contribute to bar 2's lag/window history once eligible at bar 2.
    t0, t1, t2 = "2026-11-02T05:30:00Z", "2026-11-03T05:30:00Z", "2026-11-04T05:30:00Z"
    axis = [t0, t1, t2]
    avail = [t0, t2, t2]
    env = {"x": [10.0, 20.0, 30.0]}

    direct = fr.evaluate_factor_series_detailed({"ref": "x"}, env, {}, axis, available_at=avail)
    assert [p.value for p in direct.points] == [10.0, None, 30.0]
    assert [p.validity_reason for p in direct.points] == [
        None,
        fr.VALIDITY_REASON_NOT_YET_AVAILABLE,
        None,
    ]

    lagged = fr.evaluate_factor_series_detailed(
        {"op": "lag", "args": [{"ref": "x"}, {"const_param": "k"}]},
        env,
        {"k": 1},
        axis,
        available_at=avail,
    )
    assert [p.value for p in lagged.points] == [None, 10.0, 20.0]
    assert [p.validity_reason for p in lagged.points] == [
        fr.VALIDITY_REASON_INSUFFICIENT_HISTORY,
        None,
        None,
    ]
    assert lagged.warmup_count == 1

    rolling = fr.evaluate_factor_series_detailed(
        {"op": "ts_mean", "args": [{"ref": "x"}, {"const_param": "w"}]},
        env,
        {"w": 2},
        axis,
        available_at=avail,
    )
    assert [p.value for p in rolling.points] == [None, None, 25.0]
    assert [p.validity_reason for p in rolling.points] == [
        fr.VALIDITY_REASON_INSUFFICIENT_HISTORY,
        fr.VALIDITY_REASON_NOT_YET_AVAILABLE,
        None,
    ]
    assert rolling.warmup_count == 1


def test_late_revision_and_cutoff_never_leak_backward():
    t0, t1, t2 = "2026-11-02T05:30:00Z", "2026-11-03T05:30:00Z", "2026-11-04T05:30:00Z"
    axis = [t0, t1, t2]
    # t0 initially published as 10.0 at t0, then revised to 100.0 at t2.
    obs = [
        {"event_time": t0, "available_time": t0, "value": 10.0},
        {"event_time": t0, "available_time": t2, "value": 100.0},
        {"event_time": t1, "available_time": t1, "value": 20.0},
        {"event_time": t2, "available_time": t2, "value": 30.0},
    ]
    res = fr.evaluate_factor_series_detailed(
        {"op": "ts_mean", "args": [{"ref": "x"}, {"const_param": "w"}]},
        {"x": obs},
        {"w": 2},
        axis,
    )
    # Bar 1 uses original 10.0 + 20.0 = 15.0 (revision at t2 did NOT leak to t1!).
    assert res.points[1].value == pytest.approx(15.0)
    # Bar 2 uses t1 (20.0) + t2 (30.0) = 25.0.
    assert res.points[2].value == pytest.approx(25.0)

    # Window 3 at bar 2 sees revised t0 (100.0) + 20.0 + 30.0 = 50.0, while bar 1 stays warmup.
    res3 = fr.evaluate_factor_series_detailed(
        {"op": "ts_mean", "args": [{"ref": "x"}, {"const_param": "w"}]},
        {"x": obs},
        {"w": 3},
        axis,
    )
    assert res3.points[2].value == pytest.approx(50.0)

    # Cutoff at t1 hides observations only available at t2 even for bar 2.
    clipped = fr.evaluate_factor_series_detailed(
        {"ref": "x"}, {"x": obs}, {}, axis, cutoff=t1
    )
    assert [p.value for p in clipped.points] == [10.0, 20.0, None]
    assert clipped.points[2].validity_reason == fr.VALIDITY_REASON_NOT_YET_AVAILABLE


def test_f10_nullable_non_finite_and_unsupported_types():
    stamps = ["2026-11-02T05:30:00Z", "2026-11-03T05:30:00Z", "2026-11-04T05:30:00Z"]
    res = fr.evaluate_factor_series_detailed(
        {"op": "log", "args": [{"ref": "x"}]},
        {"x": [None, 0.0, float("inf")]},
        {},
        stamps,
    )
    assert [p.value for p in res.points] == [None, None, None]
    assert [p.validity_reason for p in res.points] == [
        fr.VALIDITY_REASON_MISSING_INPUT,
        fr.VALIDITY_REASON_NON_FINITE,
        fr.VALIDITY_REASON_NON_FINITE,
    ]
    assert res.warmup_count == 0
    json.dumps(res.to_point_dicts(), allow_nan=False)

    for bad_val in ("10.0", True, [1.0]):
        with pytest.raises(fr.FactorRuleValidationError) as exc_info:
            fr.evaluate_factor_series_detailed({"ref": "x"}, {"x": [1.0, bad_val, 3.0]}, {}, stamps)
        assert exc_info.value.code == "INVALID_REQUEST"


def test_f11_and_f12_axis_ordering_and_pit_metadata_fail_closed():
    t0, t1 = "2026-11-02T05:30:00Z", "2026-11-03T05:30:00Z"

    # F11: duplicate / unsorted timestamps fail with INVALID_TIME_AXIS.
    with pytest.raises(fr.FactorRuleValidationError) as e_dup:
        fr.evaluate_factor_series_detailed({"ref": "x"}, {"x": [1.0, 2.0]}, {}, [t0, t0])
    assert e_dup.value.code == "INVALID_TIME_AXIS"

    with pytest.raises(fr.FactorRuleValidationError) as e_unsorted:
        fr.evaluate_factor_series_detailed(
            {"ref": "x"},
            {"x": [{"event_time": t1, "available_time": t1, "value": 2.0},
                   {"event_time": t0, "available_time": t0, "value": 1.0}]},
            {},
            [t0, t1],
        )
    assert e_unsorted.value.code == "INVALID_TIME_AXIS"

    # F12: require_pit_metadata=True fails closed on missing calendar, policy, lag, or available_at.
    with pytest.raises(fr.FactorRuleValidationError) as e_cal:
        fr.evaluate_factor_series_detailed(
            {"ref": "x"}, {"x": [1.0, 2.0]}, {}, [t0, t1],
            available_at=[t0, t1],
            input_lags={"x": fr.InputPITPolicy(lag_value=0, lag_unit="days")},
            pit_policy_version="pit.v1",
            require_pit_metadata=True,
        )
    assert e_cal.value.code == "INVALID_TIME_AXIS"

    with pytest.raises(fr.FactorRuleValidationError) as e_pit:
        fr.evaluate_factor_series_detailed(
            {"ref": "x"}, {"x": [1.0, 2.0]}, {}, [t0, t1],
            calendar_id="TWSE",
            calendar_version="2026.1",
            pit_policy_version="pit.v1",
            require_pit_metadata=True,
        )
    assert e_pit.value.code == "PIT_METADATA_REQUIRED"

    # Below-catalogue lag or available_time < event_time fails with PIT_VIOLATION.
    with pytest.raises(fr.FactorRuleValidationError) as e_lag:
        fr.evaluate_factor_series_detailed(
            {"ref": "rev"},
            {"rev": [1.0, 2.0]},
            {},
            [t0, t1],
            available_at=[t0, t1],
            input_lags={
                "rev": fr.InputPITPolicy(
                    lag_value=2, lag_unit="days", dataset="tw_monthly_revenue", field="yoy"
                )
            },
        )
    assert e_lag.value.code == "PIT_VIOLATION"

    with pytest.raises(fr.FactorRuleValidationError) as e_early:
        fr.evaluate_factor_series_detailed(
            {"ref": "x"}, {"x": [1.0, 2.0]}, {}, [t0, t1], available_at=[t0, t0]
        )
    assert e_early.value.code == "PIT_VIOLATION"


def test_validity_reason_precedence_and_intraday_session_reset():
    # Precedence: insufficient_history > not_yet_available > missing_input > arithmetic (arg order).
    t0, t1, t2 = "2026-11-02T05:30:00Z", "2026-11-03T05:30:00Z", "2026-11-04T05:30:00Z"
    axis = [t0, t1, t2]
    expr = {
        "op": "add",
        "args": [
            {"op": "div", "args": [{"ref": "a"}, {"ref": "z"}]},
            {"op": "ts_mean", "args": [{"ref": "b"}, {"const_param": "w"}]},
        ],
    }
    res = fr.evaluate_factor_series_detailed(
        expr,
        {"a": [1.0, 2.0, 3.0], "z": [0.0, 0.0, 0.0], "b": [10.0, None, 30.0]},
        {"w": 2},
        axis,
        available_at={"a": [t0, t1, t2], "z": [t0, t1, t2], "b": [t0, t1, t2]},
    )
    # Bar 0: zero_denominator vs insufficient_history -> insufficient_history wins.
    # Bar 1: zero_denominator vs missing_input -> missing_input wins.
    # Bar 2: zero_denominator vs missing_input (b[1] is None in window [b[1], b[2]]) -> missing_input wins.
    assert [p.validity_reason for p in res.points] == [
        fr.VALIDITY_REASON_INSUFFICIENT_HISTORY,
        fr.VALIDITY_REASON_MISSING_INPUT,
        fr.VALIDITY_REASON_MISSING_INPUT,
    ]
    assert res.warmup_count == 1

    # Intraday session reset: 1m bars across Asia/Taipei overnight gap do not bleed across days.
    m_axis = [
        "2026-11-02T05:29:00Z",  # 13:29 Taipei Day 1
        "2026-11-03T01:00:00Z",  # 09:00 Taipei Day 2
        "2026-11-03T01:01:00Z",  # 09:01 Taipei Day 2
    ]
    intra = fr.evaluate_factor_series_detailed(
        {"op": "ts_mean", "args": [{"ref": "c"}, {"const_param": "w"}]},
        {"c": [100.0, 200.0, 202.0]},
        {"w": 2},
        m_axis,
        available_at=m_axis,
        input_lags={"c": fr.InputPITPolicy(lag_value=0, lag_unit="minutes", cross_session=False)},
    )
    assert [p.value for p in intra.points] == [None, None, 201.0]
    assert [p.validity_reason for p in intra.points] == [
        fr.VALIDITY_REASON_INSUFFICIENT_HISTORY,
        fr.VALIDITY_REASON_INSUFFICIENT_HISTORY,
        None,
    ]
    assert intra.warmup_count == 2
