"""Frozen parity fixture for the Agora Factor-series contract (AGORA-VIZ-SD-DATA-FACTOR-20261207).

Pins the canonical evaluator's per-bar series (NaN warm-up/invalid -> JSON null) so a future
bounded series read path must match ``factor_rule._eval_node_series`` and never coerce null to 0.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from services.registry import factor_rule as fr

_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "docs/04/agora_visualization_pantheon_analytics_oss_audit_2026-12-07/fixtures/factor_series_parity.v1.json"
)
_DOC = json.loads(_FIXTURE.read_text())
_CLOSES = tuple(p["value"] for p in _DOC["inputs"]["close"])


@pytest.mark.parametrize("case_id", sorted(_DOC["cases"]))
def test_series_matches_frozen_fixture(case_id):
    case = _DOC["cases"][case_id]
    parsed = fr.parse_factor_expression(
        case["expression"], allow_cross_sectional=False, allow_literal_constants=False
    )
    series, _ = fr._eval_node_series(parsed, {"close": _CLOSES}, case["parameters"])
    expected = case["expected_points"]
    assert len(series) == len(expected) == len(_CLOSES)
    for value, point in zip(series, expected):
        if point["value"] is None:
            assert not math.isfinite(value)
        else:
            assert value == pytest.approx(point["value"], abs=1e-9)
    warmup = 0
    for point in expected:
        if point["value"] is not None:
            break
        warmup += 1
    assert warmup == case["warmup_count"]
    last = case["evaluate_factor_expression_last"]
    assert fr.evaluate_factor_expression(case["expression"], {"close": _CLOSES}, case["parameters"]) == pytest.approx(last)
