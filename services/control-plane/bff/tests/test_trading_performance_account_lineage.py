"""Trading performance read model honours the verified paper-account lineage (#8370)."""
from __future__ import annotations

from services.control_plane.bff.management_read_models.service import (
    _pulse_performance,
    _trading_pulse_ranked_items,
)
from services.control_plane.bff.management_read_models.trading_performance import (
    compute_trading_portfolio_totals,
    extract_binding_ledger_performance,
    resolve_ledger_pnl_currency,
)

OLD, NEW = "rb-d2ad01c55c6b4d249260c1f93f74def5", "rb-2a0ee9b30df6470685761d85511e188f"
SNAP = "2026-12-09T19:23:00Z"
BINDING = {"runtime_id": "rt-3b65a843", "runtime_binding_id": NEW, "persona_id": "p1", "status": "active"}


def _obs(bid, at, equity, runtime_id="rt-3b65a843"):
    return {
        "runtime_id": runtime_id, "binding_id": bid, "status": "known",
        "valuation_method": "fill_cash_ledger_mark_to_market", "as_of": at,
        "initial_cash": 100000, "equity": equity, "pnl": equity - 100000,
        "period_start_at": "2026-10-01T00:00:00Z", "currency": "USD",
    }


def _raw(observations, lineage=(OLD, NEW)):
    raw = {
        "runtime_id": "rt-3b65a843", "runtime_binding_id": NEW,
        "ledger_cash": 116455.28, "ledger_fill_count": 8,
        "quarter_equity_observations": observations,
    }
    if lineage is not None:
        raw["paper_account_lineage_binding_ids"] = list(lineage)
    return raw


def _perf(raw):
    return extract_binding_ledger_performance(BINDING, raw, snapshot_at=SNAP)


def test_flat_book_after_rollover_values_from_predecessor_sample():
    perf = _perf(_raw([_obs(OLD, "2026-12-03T23:36:20Z", 116455.28)]))
    assert perf["valuation_status"] != "unavailable"
    assert perf["has_valued_sample"] is True
    assert perf["initial_cash"] == 100000
    assert perf["portfolio_value"] == 116455.28


def test_sample_outside_lineage_is_ignored():
    perf = _perf(_raw([_obs("rb-other", "2026-12-03T23:36:20Z", 116455.28)]))
    assert perf["has_valued_sample"] is False
    assert perf["portfolio_value"] is None


def test_malformed_lineage_is_ignored():
    for lineage in ([OLD, 5], [OLD, ""], None):
        perf = _perf(_raw([_obs(OLD, "2026-12-03T23:36:20Z", 116455.28)], lineage=lineage))
        assert perf["has_valued_sample"] is False


def test_runtime_id_must_still_match():
    perf = _perf(_raw([_obs(OLD, "2026-12-03T23:36:20Z", 116455.28, runtime_id="rt-other")]))
    assert perf["has_valued_sample"] is False


def test_newer_new_binding_sample_wins():
    perf = _perf(_raw([
        _obs(OLD, "2026-12-03T23:36:20Z", 116455.28),
        _obs(NEW, "2026-12-08T10:00:00Z", 117000.0),
    ]))
    assert perf["portfolio_value"] == 117000.0


def _row(raw):
    row = {
        "runtime_id": "rt-3b65a843", "runtime_binding_id": NEW, "persona_id": "p1",
        "status": "active", "deployment_stage": "paper",
    }
    _pulse_performance(row, raw, SNAP)
    return row


def test_flat_book_after_rollover_is_ranking_eligible_and_in_portfolio_nav():
    row = _row(_raw([_obs(OLD, "2026-12-03T23:36:20Z", 116455.28)]))
    assert row["performance_context"]["valuation_status"] != "unavailable"
    assert row["performance_context"]["metric_reasons"].get("pnl_currency") is None
    assert row["pnl_currency"] == "USD"
    ranked = _trading_pulse_ranked_items(
        [row], metric="pnl", descending=True, limit=5, block_id="b",
    )
    assert [r["runtime_id"] for r in ranked] == ["rt-3b65a843"]
    assert ranked[0]["ranking_eligible"] is True
    totals = compute_trading_portfolio_totals([row])
    assert totals["totalNav"] == 116455.28


def test_currency_resolution_honours_lineage_observations():
    obs = [_obs(OLD, "2026-12-03T23:36:20Z", 116455.28)]
    raw = _raw(obs)
    raw["pnl_at"] = "2026-12-03T23:36:20Z"
    assert resolve_ledger_pnl_currency(raw, binding_id=NEW)[:2] == ("USD", "single_currency")
    # predecessor currency conflicting with a newer-binding currency is mixed
    other = _obs(NEW, "2026-12-03T23:36:20Z", 116455.28)
    other["currency"] = "TWD"
    raw["quarter_equity_observations"] = obs + [other]
    assert resolve_ledger_pnl_currency(raw, binding_id=NEW)[1] == "mixed"
    # outside the lineage: ignored
    raw = _raw(obs, lineage=None)
    raw["pnl_at"] = "2026-12-03T23:36:20Z"
    assert resolve_ledger_pnl_currency(raw, binding_id=NEW)[0] is None
