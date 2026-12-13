"""RC4 WP4.4 3b-1: summary facts that no longer depend on the telemetry recompute.

Every test runs with the history recovery switched off (no history source is set, so it returns nothing)
and asserts no value that only the recovery could supply. Event shapes follow the runtime emitter:
``heartbeat`` is liveness only; ``runtime_state_snapshot`` carries ``account_facts`` and is sent only on change.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from services.execution.lean_runtime.expression_inputs import build_expression_inputs
from services.execution.lean_runtime.test_expression_inputs import POLICY, _pool
from services.capital.risk_policy import RiskPolicy
from services.telemetry import runtime_summary as rs
from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

ROW_2330 = {  # hosted Agora row shape
    "instrument_id": "eq:2330", "symbol": "2330.TW", "normalised_underlying": "2330", "kind": "cash_share",
    "contract": None, "contract_month": None, "multiplier": 1.0, "quantity": 10.0,
    "average_entry_price": 2140.0, "costs": 30.495, "realized_pnl": 0.0, "status": "open",
    "opened_session": "2026-12-03", "last_fill_session": "2026-12-03"}
ROW_QFF = {
    "instrument_id": "ssf:QFF:202611", "symbol": "2330.TW", "normalised_underlying": "2330",
    "kind": "stock_future", "contract": "QFF", "contract_month": "202611", "multiplier": 100.0,
    "quantity": -1.0, "average_entry_price": 2247.0, "costs": 40.0, "realized_pnl": 0.0, "status": "open",
    "opened_session": "2026-11-12", "last_fill_session": "2026-11-12"}
REFUSAL_CODES = ("paper_ledger_load_error", "paper_ledger_binding_error", "paper_ledger_persist_error",
                 "paper_ledger_restore_error")


def facts(revision=5, *, cash=978_000.0, fill_count=1, lineage=("rb",), rows=(ROW_2330,)):
    return {
        "initial_cash": 1_000_000.0, "cash": cash, "fill_count": fill_count, "ledger_revision": revision,
        "realized_pnl": 0.0, "total_costs": 30.495, "positions": [dict(r) for r in rows],
        "binding_lineage": list(lineage) if lineage else None,
        "turnover_by_session": {"2026-12-03": 21400.0}, "unavailable_reason": None}


def refusal(code):
    return {"initial_cash": None, "cash": None, "fill_count": None, "ledger_revision": None, "realized_pnl": None,
            "total_costs": None, "positions": None, "binding_lineage": None, "turnover_by_session": None,
            "unavailable_reason": code}


class Feed:
    """Builds the events a paper runtime sends and projects them into one store."""

    def __init__(self):
        self.store = RuntimeSummaryProjectionStore(None)
        self.n = 0

    def event(self, event_type, *, binding="rb", metadata=None, metrics=None, event_id=None, at=None, parent=None):
        self.n += 1
        ev = {"event_id": event_id or f"ev-{self.n}", "event_type": event_type,
              "created_at": at or f"2026-12-04T01:{self.n // 60:02d}:{self.n % 60:02d}Z",
              "tenant_id": "default", "runtime_id": "rt", "capital_pool_id": "pool", "binding_id": binding,
              "deployment_stage": "paper", "environment": "paper", "metrics": metrics or {},
              "metadata": metadata or {}}
        if parent:
            ev["rollback_parent"] = parent
        return ev

    def send(self, event):
        self.store.project_event(event)
        return self.summary

    @property
    def summary(self):
        return next(iter(self.store._summaries.values()))

    def heartbeat(self, binding="rb", *, parent=None, **kw):
        meta = {"runtime_package": "paper_execution_runtime", "runtime_heartbeat": {
            "connectivity_status": "connected", "broker_status": "not_applicable"}}
        return self.send(self.event("heartbeat", binding=binding, metadata=meta, parent=parent, **kw))

    def snapshot(self, account_facts, binding="rb", *, parent=None, perf=None, **kw):
        meta = {"runtime_package": "paper_execution_runtime", "state_digest": f"d{self.n}",
                "account_facts": account_facts, "member_virtual_books": []}
        if perf:
            meta["performance_telemetry"] = perf
        return self.send(self.event("runtime_state_snapshot", binding=binding, metadata=meta,
                                    metrics={"state_snapshot": 1}, parent=parent, **kw))

    def fill(self, lfc, qty, price, *, binding="rb", cash=None, symbol="2330.TW", event_id=None, extra=None, **kw):
        meta = {"symbol": symbol, "sim_fill_flag": True, "currency": "TWD", "broker": "paper-broker",
                "ledger_fill_count": lfc, "decision_id": f"dec-{lfc}", "reason_code": "alpha_entry",
                **({"ledger_cash": cash} if cash is not None else {}), **(extra or {})}
        return self.send(self.event("paper_fill_simulated", binding=binding, metadata=meta, event_id=event_id,
                                    metrics={"fill_quantity": qty, "fill_price": price}, **kw))

    def valuation(self, pf, binding="rb", *, valued_at="2026-12-04T05:00:00Z", **kw):
        meta = {"valuation_as_of": valued_at, "position_facts": pf, "mark_refs": []}
        return self.send(self.event("pnl_snapshot", binding=binding, metadata=meta, at=valued_at,
                                    metrics={"pnl": 0.0, "fill_count": 1}, **kw))


def held_account(feed):
    """Binding rb: one fill with its labels, a book, a quarter observation and an order observation."""
    feed.fill(1, 10.0, 2140.0, cash=978_000.0)
    feed.snapshot(facts(5), perf={"status": "marks_unavailable", "attempted_at": "2026-12-04T02:00:00Z"})
    return feed.summary


class BookCash(unittest.TestCase):
    def test_cash_and_fill_count_come_from_the_used_book_and_follow_cash_without_a_fill(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0, cash=970_000.0)  # the recompute's own number differs from the book
        out = feed.snapshot(facts(5, cash=978_000.0, fill_count=1))
        self.assertEqual(out["positions_source"], "ledger_book")
        self.assertEqual((out["ledger_cash"], out["ledger_cash_fill_count"]), (978_000.0, 1))
        # futures expiry settlement moves cash with no fill: only the book can carry it
        feed.send(feed.event("paper_futures_settled", metadata={"instrument_id": "ssf:QFF:202611",
                                                                 "realized_pnl": 500.0}))
        out = feed.snapshot(facts(6, cash=978_500.0, fill_count=1))
        self.assertEqual((out["ledger_cash"], out["ledger_cash_fill_count"]), (978_500.0, 1))
        # a corporate action cash in lieu: again no fill, again only the book
        feed.send(feed.event("paper_corporate_action_adjusted", metadata={"kind": "cash_share", "symbol": "2330"}))
        out = feed.snapshot(facts(7, cash=979_250.0, fill_count=1))
        self.assertEqual((out["ledger_cash"], out["ledger_cash_fill_count"]), (979_250.0, 1))
        # a later fill event does not move it back before the book catches up
        out = feed.fill(2, 1.0, 2140.0, cash=900_000.0)
        self.assertEqual((out["ledger_cash"], out["ledger_cash_fill_count"]), (979_250.0, 1))

    def test_unchanged_resends_do_not_move_the_cash_stamp(self):
        feed = Feed()
        first = feed.snapshot(facts(5))["ledger_cash_as_of"]
        self.assertEqual(feed.snapshot(facts(5))["ledger_cash_as_of"], first)

    def test_expression_inputs_keep_working_with_the_recovery_off(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0)  # a fill event that carries no ledger_cash at all
        summary = feed.snapshot(facts(5, cash=978_000.0, fill_count=1))
        self.assertNotIn("_paper_account", summary)
        with patch.object(RuntimeSummaryProjectionStore, "_recover_paper_account_book",
                          return_value=None):
            inputs = build_expression_inputs(
                pool=_pool(), policy=RiskPolicy.from_mapping(POLICY),
                summary={**summary, "positions": [{**summary["positions"][0], "mark_price": 2150.0}]})
        self.assertEqual(inputs["risk_budget"]["equity"], 978_000.0 + 21_500.0)

    def test_without_a_book_todays_recompute_cash_is_kept(self):
        feed = Feed()
        out = feed.fill(1, 10.0, 2140.0, cash=970_000.0)
        self.assertEqual((out["positions_source"], out["ledger_cash"]), ("recompute", 970_000.0))


class ForwardReplacement(unittest.TestCase):
    def rollover(self, lineage, *, account=None):
        feed = Feed()
        held_account(feed)
        before = feed.summary
        out = feed.snapshot(account if account is not None else facts(6, lineage=lineage), binding="rb2",
                            parent="rb")
        return feed, before, out

    def test_lineage_containing_the_previous_binding_keeps_series_book_labels_and_counters(self):
        with patch.object(RuntimeSummaryProjectionStore, "_recover_paper_account_book",
                          return_value=None):
            feed, before, out = self.rollover(("rb", "rb2"))
        self.assertEqual(out["binding_id"], "rb2")
        self.assertEqual(out["quarter_equity_observations"], before["quarter_equity_observations"])
        self.assertEqual(out["order_execution_observations"], before["order_execution_observations"])
        self.assertTrue(out["quarter_equity_observations"] and out["order_execution_observations"])
        self.assertEqual((out["ledger_book"]["binding_id"], out["ledger_book"]["revision"]), ("rb2", 6))
        self.assertEqual(out["paper_account_lineage_binding_ids"], ["rb", "rb2"])
        self.assertEqual((out["executed_trade_count"], out["total_trades"]), (1, 1))
        self.assertEqual(out["last_fill"]["symbol"], "2330.TW")
        row = out["positions"][0]
        self.assertEqual((row["currency"], row["broker_id"], row["decision_id"], row["reason_code"]),
                         ("TWD", "paper-broker", "dec-1", "alpha_entry"))
        self.assertEqual(out["_currency_by_symbol"], {"2330.TW": "TWD"})
        self.assertNotIn(rs._BINDING_SWITCH_KEY, out)

    def test_lineage_without_the_previous_binding_resets_as_today(self):
        _, _, out = self.rollover(("other", "rb2"))
        self.assertNotIn("quarter_equity_observations", out)
        self.assertNotIn("order_execution_observations", out)
        for key in ("_currency_by_symbol", "_broker_by_symbol", "_decision_by_key", "executed_trade_count"):
            self.assertNotIn(key, out)
        self.assertEqual(out["ledger_book"]["account_facts"]["binding_lineage"], ["other", "rb2"])
        self.assertNotIn("currency", out["positions"][0])

    def test_null_lineage_never_reuses_the_old_series(self):
        _, _, out = self.rollover(None)
        self.assertNotIn("quarter_equity_observations", out)
        self.assertNotIn("order_execution_observations", out)
        self.assertNotIn("_currency_by_symbol", out)
        self.assertIsNone(out["ledger_book"]["account_facts"]["binding_lineage"])

    def test_a_summary_without_a_book_keeps_todays_reset(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0, cash=970_000.0)
        feed.snapshot({"initial_cash": 1.0, "cash": 1.0, "fill_count": 1})  # an older runtime: no revision
        out = feed.heartbeat("rb2", parent="rb")
        self.assertNotIn("order_execution_observations", out)
        self.assertNotIn(rs._BINDING_SWITCH_KEY, out)
        self.assertNotEqual(out.get("positions_source"), "ledger_book_unavailable")


class WaitingForTheNewBook(unittest.TestCase):
    def switched(self):
        feed = Feed()
        held_account(feed)
        feed.heartbeat("rb2", parent="rb")
        return feed

    def test_heartbeat_first_shows_nothing_of_the_previous_book_and_keeps_the_series_aside(self):
        feed = self.switched()
        out = feed.summary
        self.assertEqual((out["positions_source"], out["positions_status"], out["positions"]),
                         ("ledger_book_unavailable", "unavailable", []))
        self.assertEqual(out["positions_unavailable_reason"], "ledger_book_awaiting_after_binding_switch")
        for key in ("ledger_book", "ledger_cash", "ledger_cash_fill_count", "quarter_equity_observations",
                    "order_execution_observations", "paper_account_lineage_binding_ids", "_currency_by_symbol"):
            self.assertNotIn(key, out)
        self.assertTrue(out[rs._BINDING_SWITCH_KEY]["held"]["quarter_equity_observations"])
        # the new binding's own observation is never mixed with the held ones while waiting
        feed.snapshot(facts(6, lineage=("rb", "rb2")), binding="rb2")
        self.assertNotIn(rs._BINDING_SWITCH_KEY, feed.summary)

    def test_a_proving_book_resolves_and_merges_the_new_bindings_own_rows(self):
        feed = self.switched()
        feed.snapshot(refusal("paper_ledger_persist_error") | {"unavailable_reason": "paper_ledger_book_unsaved"},
                      binding="rb2")
        feed.fill(2, 1.0, 2150.0, binding="rb2", cash=1.0)  # a fill of the new binding during the wait
        own = feed.summary["order_execution_observations"]
        self.assertEqual({r["binding_id"] for r in own}, {"rb2"})
        out = feed.snapshot(facts(6, lineage=("rb", "rb2"), fill_count=2), binding="rb2")
        self.assertEqual({r["binding_id"] for r in out["order_execution_observations"]}, {"rb", "rb2"})
        self.assertEqual(out["executed_trade_count"], 2)
        self.assertEqual(out["_currency_by_symbol"], {"2330.TW": "TWD"})
        self.assertEqual(out["positions_source"], "ledger_book")
        self.assertEqual((out["ledger_cash"], out["ledger_cash_fill_count"]), (978_000.0, 2))

    def test_a_book_that_does_not_prove_resets_the_waiting_series(self):
        for lineage in (("other", "rb2"), None):
            feed = self.switched()
            out = feed.snapshot(facts(6, lineage=lineage), binding="rb2")
            self.assertNotIn(rs._BINDING_SWITCH_KEY, out)
            self.assertNotIn("quarter_equity_observations", out)
            self.assertFalse([r for r in out.get("order_execution_observations", []) if r["binding_id"] == "rb"])
            self.assertNotIn("_currency_by_symbol", out)
            self.assertEqual(out["ledger_book"]["binding_id"], "rb2")

    def test_four_distinct_heartbeats_show_the_bound_and_three_do_not(self):
        feed = self.switched()  # the first accepted event of the new binding is heartbeat 1
        reason = lambda: feed.summary["positions_unavailable_reason"]  # noqa: E731
        feed.heartbeat("rb2")
        feed.heartbeat("rb2")
        self.assertEqual(reason(), "ledger_book_awaiting_after_binding_switch")
        feed.heartbeat("rb2")
        self.assertEqual(reason(), "ledger_book_pending_after_binding_switch")  # unchanged snapshot or none at all
        self.assertEqual(feed.summary["positions_status"], "unavailable")
        self.assertNotIn("ledger_cash", feed.summary)
        out = feed.snapshot(facts(6, lineage=("rb", "rb2")), binding="rb2")  # still resolves after the bound
        self.assertEqual((out["positions_source"], len(out["positions"])), ("ledger_book", 1))
        self.assertTrue(out["quarter_equity_observations"])

    def test_duplicate_and_stale_heartbeats_do_not_count(self):
        feed = Feed()
        held_account(feed)
        feed.heartbeat("rb2", parent="rb", event_id="h1", at="2026-12-04T03:00:10Z")
        feed.heartbeat("rb2", event_id="h1", at="2026-12-04T03:00:20Z")  # the same event again
        feed.heartbeat("rb2", event_id="h2", at="2026-12-04T03:00:05Z")  # older than the last counted
        feed.heartbeat("rb2", event_id="h3", at="2026-12-04T03:00:30Z")
        self.assertEqual(feed.summary[rs._BINDING_SWITCH_KEY]["heartbeat_ids"], ["h1", "h3"])
        feed.heartbeat("rb2", event_id="h4", at="2026-12-04T03:00:40Z")
        self.assertEqual(feed.summary["positions_unavailable_reason"], "ledger_book_awaiting_after_binding_switch")
        feed.heartbeat("rb2", event_id="h5", at="2026-12-04T03:00:50Z")
        self.assertEqual(feed.summary["positions_unavailable_reason"], "ledger_book_pending_after_binding_switch")
        # a heartbeat of the replaced binding is rejected and never counts
        feed.heartbeat("rb", event_id="old", at="2026-12-04T03:01:00Z")
        self.assertNotIn("old", feed.summary[rs._BINDING_SWITCH_KEY]["heartbeat_ids"])

    def test_a_snapshot_with_unsaved_facts_leaves_the_wait_pending_and_counts_nothing(self):
        feed = self.switched()
        unsaved = refusal("paper_ledger_book_unsaved")
        feed.snapshot(unsaved, binding="rb2")
        out = feed.summary
        self.assertEqual(out["positions_unavailable_reason"], "ledger_book_awaiting_after_binding_switch")
        self.assertEqual(len(out[rs._BINDING_SWITCH_KEY]["heartbeat_ids"]), 1)
        for _ in range(3):
            feed.heartbeat("rb2")
        self.assertEqual(feed.summary["positions_unavailable_reason"], "ledger_book_pending_after_binding_switch")
        self.assertNotIn("ledger_book", feed.summary)

    def test_a_heartbeat_that_explicitly_carries_unsaved_facts_means_the_same(self):
        feed = Feed()
        held_account(feed)
        meta = {"runtime_heartbeat": {"connectivity_status": "connected"},
                "account_facts": refusal("paper_ledger_book_unsaved")}
        for i in range(4):
            feed.send(feed.event("heartbeat", binding="rb2", metadata=meta, parent="rb" if i == 0 else None))
        self.assertEqual(feed.summary["positions_unavailable_reason"], "ledger_book_pending_after_binding_switch")
        self.assertNotIn("ledger_book", feed.summary)

    def test_each_refusal_is_shown_at_once_and_is_never_pending(self):
        for code in REFUSAL_CODES:
            with self.subTest(code=code, first="snapshot"):
                feed = Feed()
                held_account(feed)
                out = feed.snapshot(refusal(code), binding="rb2", parent="rb")  # the first event of the binding
                self.assertEqual((out["positions_status"], out["positions_unavailable_reason"]),
                                 ("unavailable", code))
                self.assertEqual(out["positions"], [])
            with self.subTest(code=code, first="heartbeat"):
                feed = self.switched()
                self.assertNotEqual(feed.summary["positions_unavailable_reason"], code)
                out = feed.snapshot(refusal(code), binding="rb2")
                self.assertEqual(out["positions_unavailable_reason"], code)
                for _ in range(5):  # more heartbeats never turn it into the pending reason
                    feed.heartbeat("rb2")
                self.assertEqual(feed.summary["positions_unavailable_reason"], code)
                self.assertNotIn("ledger_cash", feed.summary)
                # a later proving book still resolves it
                out = feed.snapshot(facts(6, lineage=("rb", "rb2")), binding="rb2")
                self.assertEqual(out["positions_source"], "ledger_book")
                self.assertTrue(out["quarter_equity_observations"])

    def test_another_replacement_while_waiting_needs_the_whole_chain_in_the_lineage(self):
        feed = self.switched()  # rb -> rb2, no book yet
        feed.heartbeat("rb2")
        out = feed.heartbeat("rb3", parent="rb2")  # rb2 is replaced before it ever published
        switch = out[rs._BINDING_SWITCH_KEY]
        self.assertEqual((switch["chain"], switch["heartbeat_ids"].__len__()), (["rb", "rb2"], 1))
        self.assertTrue(switch["held"]["quarter_equity_observations"])
        proved = feed.snapshot(facts(7, lineage=("rb", "rb2", "rb3")), binding="rb3")
        self.assertTrue(proved["quarter_equity_observations"])
        self.assertEqual(proved["positions_source"], "ledger_book")
        # the same chain without rb2 in the lineage cannot prove continuity
        feed = self.switched()
        feed.heartbeat("rb3", parent="rb2")
        broken = feed.snapshot(facts(7, lineage=("rb", "rb3")), binding="rb3")
        self.assertNotIn("quarter_equity_observations", broken)
        self.assertNotIn(rs._BINDING_SWITCH_KEY, broken)

    def test_old_binding_book_is_never_extended_while_waiting(self):
        feed = self.switched()
        out = feed.snapshot(facts(5, cash=1.0), binding="rb")  # a late snapshot of the replaced binding
        self.assertNotEqual(out.get("ledger_cash"), 1.0)
        self.assertNotIn("ledger_book", out)


class Labels(unittest.TestCase):
    def test_label_maps_are_bounded_at_200_rows_and_keep_open_positions(self):
        feed = Feed()
        for i in range(260):
            feed.fill(i + 1, 1.0, 10.0, symbol=f"{1000 + i}.TW")
        out = feed.summary
        for key in ("_currency_by_symbol", "_broker_by_symbol", "_decision_by_key", "_instrument_by_key"):
            if key in out:
                self.assertLessEqual(len(out[key]), 200, key)
        self.assertIn("1259.TW", out["_currency_by_symbol"])


class MarginFromTheValuation(unittest.TestCase):
    def future_feed(self):
        feed = Feed()
        feed.fill(1, -1.0, 2247.0, symbol="2330.TW", extra={
            "instrument_id": "ssf:QFF:202611", "kind": "stock_future", "contract_month": "202611",
            "multiplier": 100.0, "initial_margin_reserved": 40_000.0})
        feed.snapshot(facts(5, rows=(ROW_QFF,), lineage=("rb",)))
        return feed

    def test_fill_metadata_is_used_until_a_runtime_sends_the_valuation_margin(self):
        feed = self.future_feed()
        self.assertEqual(feed.summary["positions"][0]["margin_reserved"], 40_000.0)
        out = feed.valuation([{"symbol": "ssf:QFF:202611", "quantity": -1.0, "multiplier": 100.0,
                               "mark_price": 2300.0, "initial_margin_reserved": None,
                               "maintenance_margin_required": None, "notional": -230000.0}])
        self.assertEqual(out["positions"][0]["margin_reserved"], 40_000.0)  # a null falls back

    def test_the_latest_valuation_margin_wins_and_older_ones_do_not(self):
        feed = self.future_feed()
        row = {"symbol": "ssf:QFF:202611", "quantity": -1.0, "multiplier": 100.0, "mark_price": 2300.0,
               "maintenance_margin_required": 30_000.0, "notional": -230000.0}
        out = feed.valuation([{**row, "initial_margin_reserved": 46_000.0}], valued_at="2026-12-04T05:00:00Z")
        self.assertEqual(out["positions"][0]["margin_reserved"], 46_000.0)
        out = feed.valuation([{**row, "initial_margin_reserved": 41_000.0}], valued_at="2026-12-04T04:00:00Z")
        self.assertEqual(out["positions"][0]["margin_reserved"], 46_000.0)  # older valuation ignored
        out = feed.valuation([{**row, "initial_margin_reserved": 48_000.0}], valued_at="2026-12-04T06:00:00Z")
        self.assertEqual(out["positions"][0]["margin_reserved"], 48_000.0)


class FillIdentity(unittest.TestCase):
    def test_a_replayed_fill_event_counts_once_even_when_the_cost_state_is_withheld(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0, event_id="fill-1")
        feed.fill(2, 5.0, 2150.0, event_id="fill-2")
        feed.summary["_cost_withheld"] = True  # cost state is no longer a reason to count twice
        feed.fill(2, 5.0, 2150.0, event_id="fill-2")  # the same event redelivered
        out = feed.fill(2, 5.0, 2150.0, event_id="fill-2-again")  # the same ledger fill sequence
        self.assertEqual((out["executed_trade_count"], out["total_trades"]), (2, 2))
        self.assertEqual(out["_positions_by_symbol"], {"2330.TW": 15.0})
        self.assertEqual(out["last_fill"]["quantity"], 5.0)
        out = feed.fill(3, 1.0, 2160.0, event_id="fill-3")
        self.assertEqual(out["executed_trade_count"], 3)

    def test_a_fill_without_a_ledger_sequence_is_still_deduplicated_by_event_id(self):
        feed = Feed()
        for _ in range(3):
            out = feed.send(feed.event("paper_fill_simulated", event_id="fill-x",
                                       metadata={"symbol": "2330.TW", "sim_fill_flag": True},
                                       metrics={"fill_quantity": 1.0, "fill_price": 10.0}))
        self.assertEqual(out["executed_trade_count"], 1)

    def test_a_summary_that_predates_the_identity_list_is_seeded_once_from_the_applied_fills(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0, event_id="fill-1")
        feed.fill(2, 5.0, 2150.0, event_id="fill-2")
        feed.summary.pop("_counted_fill_ids")  # as persisted before this release
        out = feed.fill(2, 5.0, 2150.0, event_id="fill-2")
        self.assertEqual(out["executed_trade_count"], 2)

    def test_the_identity_list_is_bounded(self):
        feed = Feed()
        for i in range(1100):
            feed.fill(i + 1, 1.0, 10.0, event_id=f"f{i}")
        self.assertLessEqual(len(feed.summary["_counted_fill_ids"]), rs._COUNTED_FILL_IDS_LIMIT)
        self.assertEqual(feed.summary["executed_trade_count"], 1100)


# The four current hosted accounts (2026-12-12 16:2xZ): book cash and fill count, rows on the account.
HOSTED_ACCOUNTS = (
    ("rt-3252fa75", 99_411.2453125, 6, ()), ("rt-3b65a843", 116_455.28419624998, 8, ()),
    ("rt-ad81501b", 101_905.27712500001, 8, ()), ("rt-persona-paper-9a93b9d77c9fb6cbafb8", 9_978_569.505, 1,
                                                  (ROW_2330,)))
# Keys that name the binding generation itself, or are timestamps of the event that crossed it.
BINDING_SCOPED_KEYS = {
    "binding_id", "runtime_binding_id", "_retired_binding_ids", "_binding_effective_at", "_binding_effective_source",
    "_binding_first_event_at", "_binding_latest_event_at", "_binding_boundary_at", "_binding_boundary_source",
    "last_event_id", "last_event_type", "last_event_at", "collected_at", "projection_updated_at", "trace_id",
    "last_lifecycle_identity", "recent_lifecycle_event_ids", "ledger_book", "last_heartbeat_at",
    "last_heartbeat_event_id", "health_summary", "state", "connectivity_status", "broker_status",
    "fill_rate", "fill_rate_at", "fill_rate_binding_id", "fill_rate_event_id", "fill_rate_details",
    "ledger_cash_as_of", "last_fill", "member_virtual_books", "quarter_equity_observations",
    "order_execution_observations", "_pool_risk_account_facts", "_pool_risk_policy_facts", "pnl", "pnl_at",
}
# Not carried across the replacement, by design: the recompute's own state (3b-2 deletes it) and the
# lineage, which is the book's (["rb", "rb2"]) and not the recompute's.
RECOMPUTE_ONLY_KEYS = {
    "_book_fill_log", "_book_fill_log_complete", "_cost_by_symbol", "_cost_applied_fill_count",
    "_positions_by_symbol", "paper_account_lineage_binding_ids",
}


def replay(feed, runtime_id, cash, fills, rows, lineage, binding):
    feed.n = 0
    for i in range(fills):
        feed.send({**feed.event("order_submitted", binding=binding, metrics={"order_quantity": 1.0}),
                   "runtime_id": runtime_id})
        feed.send({**feed.event("paper_fill_simulated", binding=binding, event_id=f"{runtime_id}-f{i}", metadata={
            "symbol": "2330.TW", "sim_fill_flag": True, "currency": "TWD", "broker": "paper-broker",
            "ledger_fill_count": i + 1, "decision_id": f"dec-{i}", "reason_code": "alpha_entry"},
            metrics={"fill_quantity": 1.0, "fill_price": 100.0, "order_quantity": 1.0}), "runtime_id": runtime_id})
    feed.send({**feed.event("runtime_state_snapshot", binding="rb", metrics={"state_snapshot": 1}, metadata={
        "account_facts": facts(8, cash=cash, fill_count=fills, lineage=("rb",), rows=rows)}), "runtime_id": runtime_id})
    book = {**facts(9, cash=cash, fill_count=fills, lineage=lineage, rows=rows)}
    return {**feed.event("runtime_state_snapshot", binding=binding, parent="rb" if binding == "rb2" else None,
                         metadata={"account_facts": book}, metrics={"state_snapshot": 1}), "runtime_id": runtime_id}


class HostedShapedReplay(unittest.TestCase):
    def run_account(self, runtime_id, cash, fills, rows, *, replaced):
        feed = Feed()
        feed.store = RuntimeSummaryProjectionStore(None)
        with patch.object(RuntimeSummaryProjectionStore, "_recover_paper_account_book", return_value=None):
            snap = replay(feed, runtime_id, cash, fills, rows, ("rb", "rb2") if replaced else ("rb",), "rb")
            if replaced:  # the same account after a pool publish: binding rb -> rb2, book on a snapshot
                feed.send({**feed.event("heartbeat", binding="rb2", parent="rb",
                                        metadata={"runtime_heartbeat": {"connectivity_status": "connected"}}),
                           "runtime_id": runtime_id})
                snap = {**snap, "binding_id": "rb2", "rollback_parent": "rb"}
            feed.send(snap)
        return next(iter(feed.store._summaries.values()))

    def test_replacement_gives_the_same_cash_rows_counters_labels_and_lineage_fill_rate_as_today(self):
        for runtime_id, cash, fills, rows in HOSTED_ACCOUNTS:
            with self.subTest(runtime_id):
                today = self.run_account(runtime_id, cash, fills, rows, replaced=False)
                after = self.run_account(runtime_id, cash, fills, rows, replaced=True)
                self.assertAlmostEqual(after["ledger_cash"], cash, places=6)
                self.assertEqual((after["ledger_cash"], after["ledger_cash_fill_count"]),
                                 (today["ledger_cash"], today["ledger_cash_fill_count"]))
                self.assertEqual(after["positions"], today["positions"])
                self.assertEqual(after["quarter_equity_observations"] if "quarter_equity_observations" in after else None,
                                 today.get("quarter_equity_observations"))
                self.assertEqual(
                    sorted((r["kind"], r["order_id"]) for r in after["order_execution_observations"]),
                    sorted((r["kind"], r["order_id"]) for r in today["order_execution_observations"]))
                for key in ("executed_trade_count", "total_trades", "_currency_by_symbol", "_broker_by_symbol",
                            "_decision_by_key", "paper_account_lineage_binding_ids" if not rows else "positions_source"):
                    if key == "paper_account_lineage_binding_ids":
                        continue
                    self.assertEqual(after.get(key), today.get(key), key)
                def lineage_record(summary):  # what the BFF persona reader does with the published lineage
                    lineage = summary.get("paper_account_lineage_binding_ids") or []
                    ok = all(f["binding_id"] in lineage for f in summary["order_execution_observations"])
                    return {k: v for k, v in summary.items() if not (ok and k == "binding_id")}
                fill_rate_after = rs.period_fill_rate([runtime_id], [lineage_record(after)])
                self.assertEqual(fill_rate_after["fill_rate_details"]["status"], "known")
                self.assertEqual(fill_rate_after, rs.period_fill_rate([runtime_id], [lineage_record(today)]))
                differing = {k for k in set(today) | set(after) if today.get(k) != after.get(k)}
                self.assertLessEqual(differing - BINDING_SCOPED_KEYS, RECOMPUTE_ONLY_KEYS, sorted(differing))


if __name__ == "__main__":
    unittest.main()
