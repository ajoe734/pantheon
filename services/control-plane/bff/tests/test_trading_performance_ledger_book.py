"""Account realized PnL reads the published runtime ledger book (RC4 WP4.4 step 3a).

Summaries are built by the real telemetry store from a published book, so the key that names the source
(``positions_source``) and the ``ledger_book`` shape are the ones telemetry writes. The four net realized
values are the hosted accounts of 2026-12-12; how each net splits into gross and costs, and into symbols,
is synthetic (only the net is exact in every ledger).
"""
from __future__ import annotations

import copy
import math

import pytest

from services.control_plane.bff.management_read_models.trading_performance import (
    compute_trading_portfolio_totals,
    extract_binding_ledger_performance,
)
from services.control_plane.bff.personas.service import _capital_pool_totals
from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
from services.telemetry.test_runtime_summary_ledger_book import REFUSED, ROW_2330, facts, heartbeat

SNAP = "2026-12-12T03:00:00Z"
PERSONA_RT = "rt-persona-paper-9a93b9d77c9fb6cbafb8"


# runtime -> (pool, total pnl, net realized, book gross, book costs, rows)
ACCOUNTS = {
    "rt-3252fa75": ("pool-a", -588.754688, -588.754688, -500.0, 88.754688, ()),
    "rt-3b65a843": ("pool-b", 16455.284196, 16455.284196, 16700.0, 244.715804, ()),
    "rt-ad81501b": ("pool-a", 1905.277125, 1905.277125, 2000.0, 94.722875, ()),
    PERSONA_RT: ("pool-b", 69.505, -30.495, 0.0, 30.495, (ROW_2330,)),
}
UNREALIZED = {"rt-3252fa75": 0.0, "rt-3b65a843": 0.0, "rt-ad81501b": 0.0, PERSONA_RT: 100.0}


def _binding(runtime_id):
    return {"runtime_id": runtime_id, "runtime_binding_id": "rb-" + runtime_id, "persona_id": "p-" + runtime_id,
            "capital_pool_id": ACCOUNTS[runtime_id][0], "deployment_stage": "paper", "status": "active"}


def _summary(runtime_id, book_facts=None):
    pool, pnl, _net, gross, costs, rows = ACCOUNTS[runtime_id]
    binding_id = "rb-" + runtime_id
    if book_facts is None:
        book_facts = {**facts(5, rows=rows, binding_lineage=(binding_id,)), "realized_pnl": gross,
                      "total_costs": costs}
    store = RuntimeSummaryProjectionStore(None)
    event = heartbeat(book_facts, binding=binding_id, at="2026-12-12T02:00:00Z")
    event.update(runtime_id=runtime_id, capital_pool_id=pool)
    store.project_event(event)
    raw = copy.deepcopy(next(iter(store._summaries.values())))
    raw["quarter_equity_observations"] = [{
        "runtime_id": runtime_id, "binding_id": binding_id, "status": "known",
        "valuation_method": "fill_cash_ledger_mark_to_market", "as_of": "2026-12-12T02:00:00Z",
        "initial_cash": 100000.0, "equity": 100000.0 + pnl, "pnl": pnl, "cash": 100000.0 + pnl,
        "period_start_at": "2026-10-01T00:00:00Z", "currency": "TWD", "fill_count": book_facts["fill_count"],
    }]
    return raw


def _perf(runtime_id, raw):
    return extract_binding_ledger_performance(_binding(runtime_id), raw, snapshot_at=SNAP)


def _replay_flat_book(*, revalued, reverse):
    runtime_id = "rt-ad81501b"
    binding = _binding(runtime_id)
    bid = binding["runtime_binding_id"]
    events = []
    for revision, minute, count, net in ((5, 0, 2, 95.0), (6, 2, 4, 195.0)):
        cash = 1_000_000.0 + net
        published = facts(revision, cash=cash, rows=(), binding_lineage=(bid,))
        published.update(fill_count=count, realized_pnl=net + 5.0, total_costs=5.0)
        event = heartbeat(published, n=revision, binding=bid, at=f"2026-12-12T02:0{minute}:00Z")
        event.update(runtime_id=runtime_id, capital_pool_id=binding["capital_pool_id"])
        events.append(event)
        if revision == 6 and not revalued:
            break
        at = f"2026-12-12T02:0{minute + 1}:00Z"
        events.append({
            **event, "event_id": f"valuation-{revision}", "event_type": "pnl_snapshot",
            "created_at": at, "pnl_as_of": at,
            "metrics": {"pnl": net, "pnl_currency": "TWD", "portfolio_value": cash, "cash": cash,
                        "initial_cash": published["initial_cash"], "pnl_period_start_at": "2026-10-01T00:00:00Z",
                        "valuation_mark_count": 0, "fill_count": count},
            "metadata": {"valuation_method": "fill_cash_ledger_mark_to_market", "mark_refs": []},
        })
    store = RuntimeSummaryProjectionStore(None)
    for event in reversed(events) if reverse else events:
        store.project_event(event)
    return store.get(runtime_id)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("revalued", [False, True])
def test_valuation_must_cover_the_published_book_fills(reverse, revalued):
    raw = _replay_flat_book(revalued=revalued, reverse=reverse)
    book = raw["ledger_book"]
    assert book["revision"] == book["account_facts"]["ledger_revision"] == 6
    assert book["paper_account"]["capital_pool_id"] == "pool-a"
    assert book["binding_id"] == "rb-rt-ad81501b"
    assert book["account_facts"]["fill_count"] == 4
    assert raw["quarter_equity_observations"][-1]["fill_count"] == (4 if revalued else 2)
    assert raw["pnl"] == (195.0 if revalued else 95.0)
    raw.update(realized_pnl=999.0, unrealized_pnl=888.0)
    row = _perf("rt-ad81501b", raw)
    assert row["currency"] == "TWD"
    assert row["realized_pnl"] == 195.0
    if revalued:
        assert row["as_of"] == "2026-12-12T02:03:00Z"
        assert row["valuation_status"] == "current"
        assert (row["pnl"], row["unrealized_pnl"]) == (195.0, 0.0)
    else:
        assert (row["pnl"], row["unrealized_pnl"]) == (None, None)
        assert row["valuation_status"] == "unavailable"
        assert not row["has_valued_sample"]
        totals = compute_trading_portfolio_totals([row])
        for result, keys in ((row, ("pnl", "unrealized_pnl")), (totals, ("total_pnl", "unrealizedPnl"))):
            for key in keys:
                assert result[key] is None
                assert result["unavailable_reasons"][key] == "ledger_valuation_fill_count_mismatch"


@pytest.mark.parametrize("field,reason", [
    ("tenant_id", "ledger_book_account_mismatch"),
    ("runtime_id", "ledger_book_account_mismatch"),
    ("capital_pool_id", "ledger_book_account_mismatch"),
    ("binding_id", "binding_mismatch"),
    ("revision", "ledger_book_revision_mismatch"),
])
def test_matching_count_does_not_admit_a_conflicting_book(field, reason):
    raw = _replay_flat_book(revalued=True, reverse=False)
    book = raw["ledger_book"]
    if field in book["paper_account"]:
        book["paper_account"][field] = "other"
    else:
        book[field] = 5 if field == "revision" else "other"
    row = _perf("rt-ad81501b", raw)
    for key in ("realized_pnl", "pnl", "unrealized_pnl"):
        assert row[key] is None
        assert row["unavailable_reasons"][key] == reason


def test_matching_fills_cannot_reconcile_conflicting_currencies():
    raw = _replay_flat_book(revalued=True, reverse=False)
    raw["pnl_currency"] = "USD"
    row = _perf("rt-ad81501b", raw)
    assert row["currency_status"] == "mixed"
    assert row["pnl"] is row["unrealized_pnl"] is None
    assert row["unavailable_reasons"]["pnl"] == "mixed_currency_without_fx"


def test_only_a_matching_predecessor_in_the_verified_lineage_can_supply_the_valuation():
    raw = _replay_flat_book(revalued=True, reverse=False)
    raw["quarter_equity_observations"][-1]["binding_id"] = "rb-prev"
    assert _perf("rt-ad81501b", raw)["pnl"] is None
    raw["paper_account_lineage_binding_ids"].insert(0, "rb-prev")
    assert _perf("rt-ad81501b", raw)["pnl"] == 195.0


@pytest.mark.parametrize("count", [None, True, -1, 4.0, "4"])
@pytest.mark.parametrize("side", ["book", "valuation"])
def test_unusable_fill_count_cannot_be_replaced_by_summary_count(side, count):
    raw = _replay_flat_book(revalued=True, reverse=False)
    source = raw["ledger_book"]["account_facts"] if side == "book" else raw["quarter_equity_observations"][-1]
    source["fill_count"] = count
    raw["unrealized_pnl"] = 888.0
    row = _perf("rt-ad81501b", raw)
    assert row["realized_pnl"] == 195.0
    for field in ("pnl", "unrealized_pnl"):
        assert row[field] is None
        assert row["unavailable_reasons"][field] == "ledger_valuation_fill_count_unavailable"


def test_summary_pnl_alone_cannot_prove_which_fills_it_values():
    raw = _replay_flat_book(revalued=False, reverse=False)
    del raw["quarter_equity_observations"]
    raw["unrealized_pnl"] = -100.0
    row = _perf("rt-ad81501b", raw)
    assert row["realized_pnl"] == 195.0
    assert row["pnl"] is row["unrealized_pnl"] is None
    assert row["unavailable_reasons"]["pnl"] == "ledger_valuation_fill_count_unavailable"


@pytest.mark.parametrize("legacy_data", [False, True])
def test_four_hosted_accounts_and_their_sums_use_the_published_book(legacy_data):
    rows = []
    for runtime_id in ACCOUNTS:
        raw = _summary(runtime_id)
        assert raw["positions_source"] == "ledger_book"
        if runtime_id == PERSONA_RT:
            assert raw["positions"][0]["quantity"] == ROW_2330["quantity"]
        if legacy_data:
            raw["realized_pnl"] = 999.0
        row = _perf(runtime_id, raw)
        assert row["realized_pnl"] == pytest.approx(ACCOUNTS[runtime_id][2], abs=1e-6), runtime_id
        assert row["unrealized_pnl"] == pytest.approx(UNREALIZED[runtime_id], abs=1e-6), runtime_id
        rows.append(row)
    totals = compute_trading_portfolio_totals(rows)
    assert totals["unrealizedPnl"] == pytest.approx(100.0, abs=1e-6)
    assert totals["total_pnl"] == pytest.approx(17841.311633, abs=1e-6)
    pools = {}
    for pool_id in ("pool-a", "pool-b"):
        pools[pool_id] = _capital_pool_totals([r for r in rows if r["capital_pool_id"] == pool_id])
    assert pools["pool-a"]["realized_pnl"] == pytest.approx(1316.522437, abs=1e-6)
    assert pools["pool-a"]["unrealized_pnl"] == pytest.approx(0.0, abs=1e-6)
    assert pools["pool-b"]["realized_pnl"] == pytest.approx(16424.789196, abs=1e-6)
    assert pools["pool-b"]["unrealized_pnl"] == pytest.approx(100.0, abs=1e-6)


def test_missing_source_with_stored_books_keeps_valuation_but_no_pnl_split():
    rows = []
    for runtime_id in ACCOUNTS:
        raw = _summary(runtime_id)
        raw.pop("positions_source")
        row = _perf(runtime_id, raw)
        assert row["pnl"] == pytest.approx(ACCOUNTS[runtime_id][1], abs=1e-6)
        assert row["realized_pnl"] is None
        assert row["unrealized_pnl"] is None
        assert row["unavailable_reasons"]["realized_pnl"] == "ledger_book_unavailable"
        rows.append(row)
    totals = compute_trading_portfolio_totals(rows)
    assert totals["total_pnl"] == pytest.approx(17841.311633, abs=1e-6)
    assert totals["unrealizedPnl"] is None
    assert totals["unavailable_reasons"]["unrealizedPnl"] == "ledger_book_unavailable"
    for item in totals["persona_breakdown"]:
        assert item["realized_pnl"] is None
        assert item["unavailable_reasons"]["realized_pnl"] == "ledger_book_unavailable"


def test_a_used_book_is_not_changed_by_a_stray_summary_value():
    raw = _summary("rt-3b65a843")
    raw.update(realized_pnl=999.0)
    row = _perf("rt-3b65a843", raw)
    assert row["realized_pnl"] == pytest.approx(16455.284196, abs=1e-6)
    assert "realized_pnl" not in row["unavailable_reasons"]


def test_only_the_net_of_the_book_is_used_and_published():
    raw = _summary("rt-ad81501b")
    # Another gross/cost split with the same net (a closed segment without fill costs): same result.
    raw["ledger_book"]["account_facts"].update(realized_pnl=1905.277125 + 7.0, total_costs=7.0)
    row = _perf("rt-ad81501b", raw)
    assert row["realized_pnl"] == pytest.approx(1905.277125, abs=1e-6)
    assert not {"total_costs", "gross_realized_pnl", "costs"} & set(row)


def test_refused_or_null_positions_book_gives_no_realized_pnl_and_names_the_book():
    for book_facts in (None, {**facts(6, rows=None, reason="paper_ledger_rows_unreadable",
                                      binding_lineage=("rb-rt-ad81501b",))}):
        raw = _summary("rt-ad81501b", book_facts)
        if book_facts is None:  # a refusal newer than the stored book
            store = RuntimeSummaryProjectionStore(None)
            for n, published in enumerate((facts(5), REFUSED), start=1):
                store.project_event(heartbeat(published, n=n, at=f"2026-12-12T02:00:{n:02d}Z",
                                              binding="rb-rt-ad81501b"))
            refused = next(iter(store._summaries.values()))
            raw.update(positions_source=refused["positions_source"], ledger_book=refused["ledger_book"])
        raw.update(realized_pnl=999.0, unrealized_pnl=888.0)
        assert raw["positions_source"] == "ledger_book_unavailable"
        row = _perf("rt-ad81501b", raw)
        assert row["realized_pnl"] is None
        assert row["unrealized_pnl"] is None
        assert row["unavailable_reasons"]["realized_pnl"] == "ledger_book_unavailable"
        assert row["unavailable_reasons"]["unrealized_pnl"] == "ledger_book_unavailable"


@pytest.mark.parametrize("field", ["realized_pnl", "total_costs"])
@pytest.mark.parametrize("value", [None, float("nan"), float("inf"), -float("inf"), True, "invalid"])
def test_invalid_book_totals_never_use_legacy_values(field, value):
    raw = _summary(PERSONA_RT)
    raw["ledger_book"]["account_facts"][field] = value
    raw["realized_pnl"] = 999.0
    row = _perf(PERSONA_RT, raw)
    assert row["realized_pnl"] is None
    assert row["unavailable_reasons"]["realized_pnl"] == "ledger_book_realized_pnl_unavailable"


@pytest.mark.parametrize("field", ["ledger_book", "account_facts", "realized_pnl", "total_costs"])
def test_missing_book_data_never_uses_legacy_values(field):
    raw = _summary("rt-ad81501b")
    book = raw["ledger_book"]
    if field == "ledger_book":
        del raw[field]
    elif field == "account_facts":
        del book[field]
    else:
        del book["account_facts"][field]
    raw["realized_pnl"] = 999.0
    row = _perf("rt-ad81501b", raw)
    assert row["realized_pnl"] is None
    assert row["unavailable_reasons"]["realized_pnl"] == "ledger_book_realized_pnl_unavailable"


@pytest.mark.parametrize("source", ["recompute", None, "unknown", "ledger_book_superseded"])
def test_non_book_or_missing_source_rejects_every_legacy_value(source):
    raw = _summary("rt-ad81501b")
    raw["ledger_book"]["account_facts"].update(realized_pnl=5000.0, total_costs=1.0)
    if source is None:
        raw.pop("positions_source")
    else:
        raw["positions_source"] = source

    def assert_unavailable(summary):
        row = _perf("rt-ad81501b", summary)
        assert row["realized_pnl"] is None
        assert row["unavailable_reasons"]["realized_pnl"] == "ledger_book_unavailable"

    assert_unavailable({**raw, "realized_pnl": 12.5})
    assert_unavailable(raw)
    raw.update(positions=[{"symbol": "2330.TW", "quantity": 1.0, "realized_pnl": 3.0}], positions_status=None)
    assert_unavailable(raw)
    raw.pop("ledger_book")
    raw.update(positions=[], position_count=0, ledger_fill_count=0, executed_trade_count=0)
    assert_unavailable(raw)


def test_newer_book_supersedes_a_stored_book_even_when_its_totals_are_finite():
    store = RuntimeSummaryProjectionStore(None)
    old = "rt-ad81501b"
    old_binding = "rb-" + old
    first = heartbeat(facts(5, binding_lineage=(old_binding,)), binding=old_binding)
    store.project_event({**first, "runtime_id": old})
    newer = heartbeat(facts(6, binding_lineage=(old_binding, "rb-new")), binding="rb-new", n=2,
                      at="2026-12-04T01:00:15Z")
    store.project_event({**newer, "runtime_id": "rt-new"})
    raw = next(item for item in store._summaries.values() if item["runtime_id"] == old)
    assert raw["positions_source"] == "ledger_book_unavailable"
    assert raw["positions_unavailable_reason"] == "ledger_book_superseded"
    assert raw["ledger_book"]["account_facts"]["total_costs"] == 30.495
    row = _perf(old, {**raw, "realized_pnl": 12.5})
    assert row["realized_pnl"] is None
    assert row["unavailable_reasons"]["realized_pnl"] == "ledger_book_unavailable"


def test_published_tiny_negative_net_is_normalized_to_positive_zero():
    raw = _summary("rt-ad81501b")
    raw["ledger_book"]["account_facts"].update(realized_pnl=0.0, total_costs=1e-9)
    row = _perf("rt-ad81501b", raw)
    assert row["realized_pnl"] == 0.0
    assert math.copysign(1, row["realized_pnl"]) == 1


@pytest.mark.parametrize("source", [None, "unknown"])
def test_a_present_null_or_unknown_source_gives_no_value_instead_of_a_book_value(source):
    raw = _summary("rt-ad81501b", facts(6, rows=None, reason="paper_ledger_rows_unreadable",
                                        binding_lineage=("rb-rt-ad81501b",)))
    raw["positions_status"] = "unavailable"
    raw["positions_source"] = source
    row = _perf("rt-ad81501b", raw)
    assert row["realized_pnl"] is None
    assert row["unavailable_reasons"]["realized_pnl"] == "ledger_book_unavailable"


@pytest.mark.parametrize("raw, reason", [
    (None, "telemetry_unavailable"),
    ({}, "telemetry_unavailable"),
    ({"runtime_binding_id": "other"}, "binding_mismatch"),
    ({"pnl_binding_id": "other"}, "binding_mismatch"),
])
def test_early_valuation_refusals_also_explain_missing_realized_pnl(raw, reason):
    row = _perf("rt-ad81501b", raw)
    assert row["realized_pnl"] is None
    assert row["unavailable_reasons"]["realized_pnl"] == reason


def test_a_summary_that_never_received_a_book_gives_a_reason_not_zero_realized_pnl():
    """Fills alone no longer make a ledger: telemetry has no book, so realized pnl is unavailable, never 0."""
    runtime_id = "rt-ad81501b"
    store = RuntimeSummaryProjectionStore(None)
    store.project_event({
        "event_id": "evt-fill-1", "event_type": "paper_fill_simulated", "created_at": "2026-12-12T01:00:00Z",
        "tenant_id": "default", "runtime_id": runtime_id, "binding_id": "rb-" + runtime_id,
        "capital_pool_id": "pool-a", "deployment_stage": "paper", "environment": "paper",
        "metrics": {"fill_quantity": 10.0, "fill_price": 2140.0, "action": "buy", "submitted_to_broker": True},
        "metadata": {"symbol": "2330.TW", "ledger_fill_count": 1, "ledger_cash": 978_600.0},
    })
    raw = copy.deepcopy(next(iter(store._summaries.values())))
    assert raw["positions_source"] == "ledger_book_unavailable"
    assert raw["positions_unavailable_reason"] == "ledger_book_missing"
    assert raw["positions"] == [] and raw["position_count"] is None
    assert "ledger_book" not in raw
    raw["quarter_equity_observations"] = _summary(runtime_id)["quarter_equity_observations"]
    row = _perf(runtime_id, raw)
    assert row["realized_pnl"] is None and row["realized_pnl"] != 0
    assert row["unrealized_pnl"] is None
    assert row["unavailable_reasons"]["realized_pnl"] == "ledger_book_unavailable"
