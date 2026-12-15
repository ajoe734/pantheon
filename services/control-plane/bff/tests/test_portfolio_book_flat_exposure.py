"""BFF-PORTFOLIO-BOOK-FLAT-EXPOSURE-20261208: flat books serve gross_exposure 0.0, never -1e-06 or -0.0.

Row shapes are the hosted capture cap-r90-1 (澄川 nav = cash = 99411.245313 with a half-unit
residue in the unrounded quarter-observation equity; 青禾 and 衡岳 exactly flat).
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Dict, Optional

import pytest

from services.control_plane.bff.management_read_models.trading_performance import (
    compute_trading_portfolio_totals,
    extract_binding_ledger_performance,
    normalize_zero,
)

NEG_ZERO_RE = re.compile(r"(?<![\d.])-0\.0(?![\d])")
SNAP = "2026-12-08T15:30:00Z"
AS_OF = "2026-12-08T05:30:00Z"


def _binding(persona_id: str, n: str) -> Dict[str, Any]:
    return {
        "id": f"rb-{n}", "binding_id": f"rb-{n}", "runtime_binding_id": f"rb-{n}",
        "runtime_id": f"rt-{n}", "persona_id": persona_id, "deployment_stage": "paper",
        "status": "paused", "capital_pool_id": f"pool-{n}",
    }


def _raw(n: str, equity: float, cash: float, *, initial_cash: float = 100000.0, fills: int = 0) -> Dict[str, Any]:
    pnl = equity - initial_cash
    return {
        "runtime_binding_id": f"rb-{n}",
        "quarter_equity_observations": [{
            "schema_version": "quarter_equity.v1", "status": "known", "reason": None,
            "runtime_id": f"rt-{n}", "binding_id": f"rb-{n}", "event_id": f"ev-{n}",
            "as_of": AS_OF, "period_start_at": "2026-11-18T01:06:00Z",
            "pnl": pnl, "equity": equity, "initial_cash": initial_cash, "cash": cash,
            "currency": "TWD", "fill_count": fills,
            "valuation_method": "fill_cash_ledger_mark_to_market",
        }],
        "ledger_fill_count": fills,
        "currency": "TWD",
    }


def _row(pid: str, n: str, equity: float, cash: float, fills: int = 0) -> Dict[str, Any]:
    return extract_binding_ledger_performance(
        _binding(pid, n), _raw(n, equity, cash, fills=fills), snapshot_at=SNAP, persona={"persona_id": pid, "name": n}
    )


CHENGCHUAN = ("persona-6507750312870d03a241", "cc", 99411.2453125, 99411.245313)
QINGHE = ("persona-2448c7053e33ea48da47", "qh", 101905.277125, 101905.277125)
HENGYUE = ("persona-ee7112a829d38b9135ac", "hy", 116455.284196, 116455.284196)


def _is_neg_zero(v: Optional[float]) -> bool:
    return v is not None and v == 0 and math.copysign(1.0, v) < 0


def test_half_unit_residue_row_serves_exact_zero_exposure() -> None:
    row = _row(*CHENGCHUAN)
    assert row["nav"] == 99411.245313
    assert row["cash"] == 99411.245313
    assert row["gross_exposure"] == 0.0
    assert not _is_neg_zero(row["gross_exposure"])
    assert math.copysign(1.0, row["gross_exposure"]) > 0


@pytest.mark.parametrize("spec", [QINGHE, HENGYUE])
def test_exactly_flat_rows_serve_zero(spec: Any) -> None:
    row = _row(*spec)
    assert row["gross_exposure"] == 0.0 and not _is_neg_zero(row["gross_exposure"])


def test_tiny_negative_residue_becomes_positive_zero_and_exposure_is_nav_minus_cash() -> None:
    row = _row("persona-x", "tn", 100000.0000004, 100000.0)
    assert row["gross_exposure"] == 0.0 and not _is_neg_zero(row["gross_exposure"])
    row = _row("persona-x", "tm", 99999.9999996, 100000.0)
    assert row["gross_exposure"] == 0.0 and not _is_neg_zero(row["gross_exposure"])


def test_open_position_exposure_is_served_nav_minus_served_cash() -> None:
    row = _row("persona-ee7112a829d38b9135ac", "op", 100843.08, 80048.0, fills=3)
    assert row["gross_exposure"] == round(row["nav"] - row["cash"], 6) == 20795.08


def test_three_flat_rows_summary_is_zero_exposure_zero_leverage_without_negative_zero() -> None:
    rows = [_row(*CHENGCHUAN), _row(*QINGHE), _row(*HENGYUE)]
    totals = compute_trading_portfolio_totals(rows)
    assert totals["grossExposure"] == 0.0 and not _is_neg_zero(totals["grossExposure"])
    assert totals["leverage"] == 0.0 and not _is_neg_zero(totals["leverage"])
    assert totals["currency"] == "TWD"
    assert not NEG_ZERO_RE.search(json.dumps(totals)) and "-1e-06" not in json.dumps(totals)
    for r in totals["persona_breakdown"]:
        assert r["gross_exposure"] == 0.0 and not _is_neg_zero(r["gross_exposure"])


def test_negative_zero_is_normalized_for_money_fields() -> None:
    assert normalize_zero(-0.0) == 0.0 and not _is_neg_zero(normalize_zero(-0.0))
    assert normalize_zero(None) is None
    assert normalize_zero(-1.5) == -1.5
    # flat pnl and unrealized pnl
    row = _row("persona-z", "zz", 100000.0, 100000.0)
    for key in ("pnl", "unrealized_pnl", "pnl_today", "nav", "cash", "gross_exposure"):
        assert not _is_neg_zero(row.get(key)), key
    assert not NEG_ZERO_RE.search(json.dumps({k: row[k] for k in ("pnl", "nav", "cash", "gross_exposure", "unrealized_pnl")}))


def test_unavailable_reasons_unchanged_when_cash_missing() -> None:
    raw = _raw("nc", 100000.0, 100000.0)
    del raw["quarter_equity_observations"][0]["cash"]
    row = extract_binding_ledger_performance(
        _binding("persona-nc", "nc"), raw, snapshot_at=SNAP, persona={"persona_id": "persona-nc", "name": "nc"}
    )
    assert row["gross_exposure"] is None
    assert row["unavailable_reasons"]["gross_exposure"] == "missing_ledger_cash"


def test_realized_pnl_negative_residue_is_served_as_positive_zero() -> None:
    raw = _raw("rp", 100000.0, 100000.0)
    raw["positions_source"] = "ledger_book"
    raw["ledger_book"] = {
        "account_facts": {"realized_pnl": -1e-9, "total_costs": 0.0},
    }
    row = extract_binding_ledger_performance(
        _binding("persona-rp", "rp"), raw, snapshot_at=SNAP, persona={"persona_id": "persona-rp", "name": "rp"}
    )
    assert row["realized_pnl"] == 0.0 and not _is_neg_zero(row["realized_pnl"])
    totals = compute_trading_portfolio_totals([row])
    assert all(not _is_neg_zero(r.get("realized_pnl")) for r in totals["persona_breakdown"])
    assert not NEG_ZERO_RE.search(json.dumps(totals["persona_breakdown"]))
