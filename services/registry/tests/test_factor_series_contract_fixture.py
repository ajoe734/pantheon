"""Frozen parity: evaluate_factor_series == canonical evaluator on factor_series_parity.v1."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from services.registry import factor_rule as fr

_DOC = json.loads((Path(__file__).parent / "fixtures" / "factor_series_parity.v1.json").read_text())
_STAMPS = [p["timestamp"] for p in _DOC["inputs"]["close"]]
_CLOSES = tuple(p["value"] for p in _DOC["inputs"]["close"])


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
    assert warmup == case["warmup_count"]
    last = case["evaluate_factor_expression_last"]
    if last is None:
        assert points[-1][1] is None
    else:
        assert points[-1][1] == pytest.approx(last)
    assert all(v is None or math.isfinite(v) for _, v in points)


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
