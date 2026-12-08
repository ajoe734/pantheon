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
    assert points[-1][1] == pytest.approx(case["evaluate_factor_expression_last"])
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
