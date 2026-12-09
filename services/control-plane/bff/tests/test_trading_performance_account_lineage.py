"""Trading performance read model honours the verified paper-account lineage (#8370)."""
from __future__ import annotations

from services.control_plane.bff.management_read_models.trading_performance import (
    extract_binding_ledger_performance,
)

OLD, NEW = "rb-d2ad01c55c6b4d249260c1f93f74def5", "rb-2a0ee9b30df6470685761d85511e188f"
SNAP = "2026-12-09T19:23:00Z"
BINDING = {"runtime_id": "rt-3b65a843", "runtime_binding_id": NEW, "persona_id": "p1", "status": "active"}


def _obs(bid, at, equity, runtime_id="rt-3b65a843"):
    return {
        "runtime_id": runtime_id, "binding_id": bid, "status": "known",
        "valuation_method": "fill_cash_ledger_mark_to_market", "as_of": at,
        "initial_cash": 100000, "equity": equity, "pnl": equity - 100000,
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
