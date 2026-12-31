"""Trading performance read model honours the verified paper-account lineage (#8370)."""
from __future__ import annotations

import pytest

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


_VALUED_AT = "2026-12-08T10:00:00Z"


def _gap(at, bid=NEW, **patch):
    return {"runtime_id": "rt-3b65a843", "binding_id": bid, "status": "unknown",
            "reason": "marks_unavailable", "as_of": at, **patch}


@pytest.mark.parametrize("newest_first", [False, True])
@pytest.mark.parametrize("failed_bid", [NEW, OLD])
def test_marks_gap_older_than_the_served_sample_is_history(failed_bid, newest_first):
    observations = [_gap("2026-12-08T09:00:00Z", failed_bid), _obs(NEW, _VALUED_AT, 117000.0)]
    raw = _raw(observations[::-1] if newest_first else observations)
    clean = _perf(_raw([_obs(NEW, _VALUED_AT, 117000.0)]))
    perf = _perf(raw)
    assert perf["valuation_status"] == "current"
    assert perf["valuation_failure_reason"] is None
    assert (perf["as_of"], perf["pnl"]) == (clean["as_of"], clean["pnl"])
    assert len(raw["quarter_equity_observations"]) == 2
    assert _row(raw)["performance_context"]["valuation_status"] == "current"


@pytest.mark.parametrize("gap", [
    _gap("2026-12-08T11:00:00Z"),
    _gap(_VALUED_AT),
    _gap("2026-12-08T18:00:00+08:00"),
    _gap(None),
    _gap("not-a-time"),
    _gap("2026-12-08T09:00:00Z", ""),
], ids=["newer", "same_instant", "same_instant_offset", "undated", "unreadable", "unowned"])
@pytest.mark.parametrize("newest_first", [False, True])
def test_marks_gap_not_provably_superseded_stays_current_failure(gap, newest_first):
    observations = [gap, _obs(NEW, _VALUED_AT, 117000.0)]
    perf = _perf(_raw(observations[::-1] if newest_first else observations))
    assert perf["valuation_status"] == "last_valued_sample"
    assert perf["valuation_failure_reason"] == "marks_unavailable"


@pytest.mark.parametrize("sample", [
    _obs("rb-other", "2026-12-08T12:00:00Z", 118000.0),
    _obs(NEW, "2026-12-08T12:00:00Z", 118000.0, runtime_id="rt-other"),
    _obs("", "2026-12-08T12:00:00Z", 118000.0),
], ids=["other_binding", "other_runtime", "unowned"])
def test_another_books_later_sample_supersedes_nothing(sample):
    perf = _perf(_raw([_obs(NEW, _VALUED_AT, 117000.0), _gap("2026-12-08T11:00:00Z"), sample]))
    assert perf["valuation_status"] == "last_valued_sample"


def test_an_outstanding_valuation_failure_outlives_a_superseded_gap():
    raw = _raw([_gap("2026-12-08T09:00:00Z"), _obs(NEW, _VALUED_AT, 117000.0)])
    raw["_valuation_failure"] = {"code": "missing_market_marks", "at": "2026-12-08T11:00:00Z"}
    perf = _perf(raw)
    assert perf["valuation_status"] == "last_valued_sample"
    assert perf["valuation_failure_reason"] == "missing_market_marks"


# _perf reads at SNAP; _row serves the same snapshot or a later one.
@pytest.mark.parametrize("newest_first", [False, True])
@pytest.mark.parametrize("later", [[], [_obs(NEW, "2026-12-09T19:23:02Z", 118000.0)]],
                         ids=["no_later_sample", "later_sample"])
@pytest.mark.parametrize("failed_at", ["2026-12-09T19:23:01Z", "2026-12-10T03:23:01+08:00"])
def test_a_marks_gap_after_the_snapshot_is_not_in_it(failed_at, later, newest_first):
    observations = [_obs(NEW, _VALUED_AT, 117000.0), _gap(failed_at), *later]
    raw = _raw(observations[::-1] if newest_first else observations)
    perf = _perf(raw)
    assert (perf["valuation_status"], perf["valuation_failure_reason"]) == ("current", None)
    assert _row(raw)["performance_context"]["valuation_status"] == "current"


@pytest.mark.parametrize("failed_at", [SNAP, "2026-12-10T03:23:00+08:00"])
def test_a_marks_gap_at_the_snapshot_instant_is_in_it(failed_at):
    perf = _perf(_raw([_obs(NEW, _VALUED_AT, 117000.0), _gap(failed_at)]))
    assert perf["valuation_status"] == "last_valued_sample"
    assert perf["valuation_failure_reason"] == "marks_unavailable"
