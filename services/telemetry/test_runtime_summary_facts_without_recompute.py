"""RC4 WP4.4 3b-1: summary facts that no longer depend on the telemetry recompute.

Telemetry keeps no second book: positions, cost basis, realized pnl and cash are the published runtime ledger
book's, and every other served fact (fills counted once, labels, series, replacement lineage) is asserted with
no other source. Event shapes follow the runtime emitter:
``heartbeat`` is liveness only; ``runtime_state_snapshot`` carries ``account_facts`` and is sent only on change.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from services.execution.lean_runtime.expression_inputs import build_expression_inputs
from services.execution.lean_runtime.paper_runtime import ledger_book_from_state, paper_account_identity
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


class PublishedSplitMarks(unittest.TestCase):
    action = {
        "action_id": "TWSE:0050:split:2025-06-18", "action_type": "split", "venue": "TWSE",
        "symbol": "0050", "effective_date": "2025-06-18", "kind": "cash_share",
        "quantity_factor": 4.0, "price_factor": 47.16 / 188.65, "reference_price": 47.16,
        "capital_return": 0.0, "ledger_committed": True, "ledger_fill_count": 1, "ledger_cash": 811350.0,
    }

    def setUp(self):
        # Keep the historical Taiwan market session fixed for the price assertions.
        fresh = patch.object(rs, "is_portfolio_mark_fresh", return_value=True)
        fresh.start()
        self.addCleanup(fresh.stop)

    @staticmethod
    def book(feed, split):
        row = dict(ROW_2330, instrument_id="eq:0050", symbol="0050.TW", normalised_underlying="0050",
                   quantity=4000.0 if split else 1000.0, average_entry_price=47.16 if split else 188.65,
                   costs=0.0, opened_session="2025-06-10", last_fill_session="2025-06-10")
        book = dict(facts(6 if split else 5, cash=811350.0, rows=(row,)), total_costs=0.0,
                    turnover_by_session={"2025-06-10": 188650.0})
        return feed.snapshot(book, at="2025-06-18T01:00:10Z" if split else "2025-06-10T01:05:10Z")

    @staticmethod
    def mark(feed, price, at, *, as_of="2025-06-17T05:30:00Z", ids=None):
        ref = {"symbol": "0050.TW", "price": price, "as_of": as_of, "source_ref": f"source-ingest://q/{as_of}"}
        if ids is not None:
            ref["adjusted_action_ids"] = ids
        return feed.send(feed.event("pnl_snapshot", at=at, metadata={"valuation_as_of": as_of, "mark_refs": [ref]},
                                    metrics={"pnl": 0.0, "fill_count": 1, "initial_cash": 1e6}))

    def assert_adjusted(self, summary):
        row, = summary["positions"]
        self.assertEqual((row["quantity"], row["mark_price"], row["market_value"]), (4000, 47.16, 188640))
        self.assertEqual(summary["_marks_by_symbol"]["0050.TW"]["_adjusted_action_ids"], [self.action["action_id"]])

    def test_split_is_applied_once_with_an_older_or_missing_quote_and_on_replay(self):
        for prior in (True, False):
            with self.subTest(older_quote=prior):
                feed = Feed()
                feed.fill(1, 1000.0, 188.65, cash=811350.0, symbol="0050.TW", at="2025-06-10T01:05:00Z")
                self.book(feed, False)
                if prior:
                    self.mark(feed, 188.65, "2025-06-17T05:21:00Z", as_of="2025-06-17T05:20:00Z")
                action = feed.event("paper_corporate_action_adjusted", at="2025-06-18T01:00:00Z",
                                    metadata=self.action, metrics={"action": "corporate_action_adjusted"})
                seen = feed.send(action)
                self.assertIn(self.action["action_id"], seen[rs._ACTIONS_SEEN_KEY])
                if prior:  # the old-unit quote is not shown as current once the action is known
                    row, = seen["positions"]
                    self.assertEqual(row["mark_unavailable_reason"], "corporate_action_quote_pending")
                    self.assertNotIn("mark_price", row)
                self.book(feed, True)
                self.assert_adjusted(self.mark(feed, 47.16, "2025-06-18T01:00:20Z", ids=[self.action["action_id"]]))
                self.assert_adjusted(feed.send(action))
                ex = self.mark(feed, 47.5, "2025-06-18T06:50:00Z", as_of="2025-06-18T05:30:00Z")
                self.assertEqual(ex["positions"][0]["market_value"], 190000)
                self.assertNotIn("_adjusted_action_ids", ex["_marks_by_symbol"]["0050.TW"])

    def test_same_quote_time_prefers_the_adjusted_units_in_either_order_without_local_action(self):
        for adjusted_first in (False, True):
            feed = Feed()
            self.book(feed, True)
            for adjusted in (adjusted_first, not adjusted_first):
                self.mark(feed, 47.16 if adjusted else 188.65,
                          "2025-06-18T01:00:20Z" if adjusted else "2025-06-17T06:50:00Z",
                          ids=[self.action["action_id"]] if adjusted else None)
            self.assert_adjusted(feed.summary)
            for ids in (None, [], ["unrelated"], [self.action["action_id"]], [None]):
                self.assert_adjusted(self.mark(feed, 188.65, "2025-06-18T01:00:30Z", ids=ids))


class BookCash(unittest.TestCase):
    def test_cash_and_fill_count_come_from_the_used_book_and_follow_cash_without_a_fill(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0, cash=970_000.0)  # the fill event's own cash differs from the book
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

    def test_expression_inputs_read_the_book_cash_and_rows(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0)  # a fill event that carries no ledger_cash at all
        summary = feed.snapshot(facts(5, cash=978_000.0, fill_count=1))
        inputs = build_expression_inputs(
            pool=_pool(), policy=RiskPolicy.from_mapping(POLICY),
            summary={**summary, "positions": [{**summary["positions"][0], "mark_price": 2150.0}]})
        self.assertEqual(inputs["risk_budget"]["equity"], 978_000.0 + 21_500.0)

    def test_without_a_book_there_is_no_cash_and_the_fills_cash_is_not_used(self):
        feed = Feed()
        out = feed.fill(1, 10.0, 2140.0, cash=970_000.0)
        self.assertEqual((out["positions_source"], out["positions_unavailable_reason"]),
                         ("ledger_book_unavailable", "ledger_book_missing"))
        for key in ("ledger_cash", "ledger_cash_fill_count", "ledger_cash_as_of"):
            self.assertNotIn(key, out)  # absent, never 0 and never the cash a fill event carried
        self.assertEqual((out["executed_trade_count"], out["last_fill"]["symbol"]), (1, "2330.TW"))


class ForwardReplacement(unittest.TestCase):
    def rollover(self, lineage, *, account=None):
        feed = Feed()
        held_account(feed)
        before = feed.summary
        out = feed.snapshot(account if account is not None else facts(6, lineage=lineage), binding="rb2",
                            parent="rb")
        return feed, before, out

    def test_lineage_containing_the_previous_binding_keeps_series_book_labels_and_counters(self):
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
        for key in ("_currency_by_symbol", "_broker_by_symbol", "_decision_by_key", "_counted_fill_ids", "last_fill"):
            self.assertNotIn(key, out)
        self.assertEqual(out[rs._COUNTED_FILL_TOTAL_KEY], 0)
        # the counters are only the new account's own book count: nothing of the old account's fills
        self.assertEqual((out["executed_trade_count"], out["total_trades"]),
                         (out["ledger_book"]["account_facts"]["fill_count"],) * 2)
        self.assertEqual(out["ledger_book"]["account_facts"]["binding_lineage"], ["other", "rb2"])
        self.assertNotIn("currency", out["positions"][0])

    def test_null_lineage_never_reuses_the_old_series(self):
        _, _, out = self.rollover(None)
        self.assertNotIn("quarter_equity_observations", out)
        self.assertNotIn("order_execution_observations", out)
        self.assertNotIn("_currency_by_symbol", out)
        self.assertIsNone(out["ledger_book"]["account_facts"]["binding_lineage"])

    def test_a_summary_without_a_book_resets_and_reads_the_book_as_missing(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0, cash=970_000.0)
        feed.snapshot({"initial_cash": 1.0, "cash": 1.0, "fill_count": 1})  # an older runtime: no revision
        out = feed.heartbeat("rb2", parent="rb")
        self.assertNotIn("order_execution_observations", out)
        self.assertNotIn(rs._BINDING_SWITCH_KEY, out)
        for key in ("executed_trade_count", "_counted_fill_ids", "_currency_by_symbol", "last_fill"):
            self.assertNotIn(key, out)  # nothing proves it is the same account: no old fill carries over
        # there was no book to wait for: the summary does not wait, it says the book is missing
        self.assertEqual((out["positions_source"], out["positions_unavailable_reason"]),
                         ("ledger_book_unavailable", "ledger_book_missing"))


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
        # only the refusal is kept (no revision, no rows, no cash): nothing of the old book comes back
        self.assertEqual((feed.summary["ledger_book"]["revision"], feed.summary["ledger_book"]["account_facts"]),
                         (None, {}))
        self.assertNotIn("ledger_cash", feed.summary)

    def test_a_heartbeat_that_explicitly_carries_unsaved_facts_means_the_same(self):
        feed = Feed()
        held_account(feed)
        meta = {"runtime_heartbeat": {"connectivity_status": "connected"},
                "account_facts": refusal("paper_ledger_book_unsaved")}
        for i in range(4):
            feed.send(feed.event("heartbeat", binding="rb2", metadata=meta, parent="rb" if i == 0 else None))
        self.assertEqual(feed.summary["positions_unavailable_reason"], "ledger_book_pending_after_binding_switch")
        self.assertIsNone(feed.summary["ledger_book"]["revision"])
        self.assertNotIn("ledger_cash", feed.summary)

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
    ACCOUNT = paper_account_identity({"tenant_id": "default", "runtime_id": "rt",
                                      "capital_pool_id": "pool", "deployment_mode": "paper"})
    COUNTER_KEYS = ("executed_trade_count", "total_trades", "last_fill", "ledger_fill_count", "_counted_fill_ids",
                    "_counted_fill_through", "_counted_fill_ahead", rs._COUNTED_FILL_TOTAL_KEY, "_currency_by_symbol",
                    "_broker_by_symbol", "_decision_by_key", "_instrument_by_key", "_fills_since_book")

    def test_single_binding_book_uses_event_identity_and_refuses_another_pools_fill(self):
        feed = Feed()
        account = self.ACCOUNT
        out = feed.snapshot(facts(5, rows=(), fill_count=0, cash=1_000_000))
        self.assertEqual(out["ledger_book"]["paper_account"], account)
        out = feed.fill(1, 10, 2140, extra={"paper_account": account})
        self.assertEqual(out["executed_trade_count"], 1)

    def test_a_fill_of_another_paper_account_changes_no_counter_label_or_series(self):
        import copy
        feed = Feed()
        feed.snapshot(facts(5, rows=(), fill_count=0, cash=1_000_000))
        feed.fill(1, 10, 2140, extra={"paper_account": self.ACCOUNT})
        before = copy.deepcopy(feed.summary)
        other = {**self.ACCOUNT, "capital_pool_id": "other"}
        for n, account in enumerate((other, {**self.ACCOUNT, "tenant_id": "other-tenant"},
                                     {**self.ACCOUNT, "runtime_id": "rt-other"}), start=2):
            out = feed.fill(n, 5, 220, symbol="2317.TW", event_id=f"foreign-{n}", extra={"paper_account": account})
            for key in self.COUNTER_KEYS:
                self.assertEqual(out.get(key), before.get(key), (n, key))
            self.assertNotIn("2317.TW", out["_currency_by_symbol"])
            self.assertEqual((out["executed_trade_count"], out["total_trades"], out["last_fill"]["symbol"]),
                             (1, 1, "2330.TW"))
        # nothing of the foreign fill is served in a series either (positions/cash are the book's)
        self.assertEqual((out["positions"], out["position_count"], out["ledger_cash"]), ([], 0, 1_000_000))
        # a redelivery of the foreign fill id by the same account still counts once afterwards
        out = feed.fill(2, 5, 220, symbol="2317.TW", event_id="foreign-2", extra={"paper_account": self.ACCOUNT})
        self.assertEqual(out["executed_trade_count"], 2)
        out = feed.fill(2, 5, 220, symbol="2317.TW", event_id="foreign-2", extra={"paper_account": self.ACCOUNT})
        self.assertEqual((out["executed_trade_count"], out["total_trades"]), (2, 2))

    def test_a_replayed_fill_event_counts_once_without_any_book(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0, event_id="fill-1")
        feed.fill(2, 5.0, 2150.0, event_id="fill-2")
        feed.fill(2, 5.0, 2150.0, event_id="fill-2")  # the same event redelivered
        out = feed.fill(2, 5.0, 2150.0, event_id="fill-2-again")  # the same ledger fill sequence
        self.assertEqual((out["executed_trade_count"], out["total_trades"]), (2, 2))
        self.assertEqual((out["positions"], out["position_count"], out["positions_unavailable_reason"]),
                         ([], None, "ledger_book_missing"))  # the fills never make a position
        self.assertEqual(out["last_fill"]["quantity"], 5.0)
        out = feed.fill(3, 1.0, 2160.0, event_id="fill-3")
        self.assertEqual(out["executed_trade_count"], 3)

    def test_a_duplicated_and_a_late_fill_count_once_beside_a_book(self):
        feed = Feed()
        feed.snapshot(facts(5, rows=(), fill_count=0, cash=1_000_000))
        feed.fill(2, 5.0, 2150.0, event_id="fill-2")  # arrives before fill 1
        feed.fill(1, 10.0, 2140.0, event_id="fill-1")  # late: still counted
        for _ in range(2):
            out = feed.fill(1, 10.0, 2140.0, event_id="fill-1")  # redelivered
        out = feed.fill(2, 5.0, 2150.0, event_id="fill-2-again")
        self.assertEqual((out["executed_trade_count"], out["total_trades"], out[rs._COUNTED_FILL_TOTAL_KEY]),
                         (2, 2, 2))
        self.assertEqual(out["last_fill"]["quantity"], 5.0)  # the late fill 1 does not become the last fill
        # the book's own count wins when it is higher (a fill whose event never arrived)
        out = feed.snapshot(facts(6, rows=(), fill_count=3, cash=1.0))
        self.assertEqual((out["executed_trade_count"], out["total_trades"], out[rs._COUNTED_FILL_TOTAL_KEY]),
                         (3, 3, 2))

    def test_a_fill_without_a_ledger_sequence_is_still_deduplicated_by_event_id(self):
        feed = Feed()
        for _ in range(3):
            out = feed.send(feed.event("paper_fill_simulated", event_id="fill-x",
                                       metadata={"symbol": "2330.TW", "sim_fill_flag": True},
                                       metrics={"fill_quantity": 1.0, "fill_price": 10.0}))
        self.assertEqual(out["executed_trade_count"], 1)

    def test_the_identity_list_is_bounded(self):
        feed = Feed()
        for i in range(1100):
            feed.fill(i + 1, 1.0, 10.0, event_id=f"f{i}")
        self.assertLessEqual(len(feed.summary["_counted_fill_ids"]), rs._COUNTED_FILL_IDS_LIMIT)
        self.assertEqual(feed.summary["executed_trade_count"], 1100)


# The four current hosted accounts (2026-12-12 16:2xZ): book cash and fill count; the last holds 2330.TW.
HOSTED_ACCOUNTS = (
    ("rt-3252fa75", 99_411.2453125, 6), ("rt-3b65a843", 116_455.28419624998, 8),
    ("rt-ad81501b", 101_905.27712500001, 8), ("rt-persona-paper-9a93b9d77c9fb6cbafb8", 9_978_569.505, 1),
)


class RecordedBookReplay(unittest.TestCase):
    """Dec 10 saved ledgers with Dec 15 bindings and totals. Pool names and revisions are fixture values."""

    # Gross PnL, costs, binding IDs (shortened), SHA-256 of the entire served JSON from 53435be0a8.
    cases = (
        (-531.0, 57.754687499999996, ["rb-7f3c1be5", "rb-a2cb762c", "rb-8d0d3156", "rb-37140a33"],
         "54d5c4c4e1605b272ba900ba52eea7d3e2865cd15af2510cd55456549048fecc"),
        (16614.850000000002, 159.56580375, ["rb-3516fc86", "rb-2b0df305", "rb-d2ad01c5", "rb-2a0ee9b3"],
         "0835a15ddd8868071272e83e817c5f9839ff7d42748a956ee299309d6707b171"),
        (1995.0, 89.722875, ["rb-3823397e", "rb-eb74118d", "rb-4da67abc", "rb-202ac7f5"],
         "f3b70a3581d8106e24b41e7eaa225455c23ac29dc4a0d692ffa8f518b40ccf9e"),
        (0.0, 30.495, ["rb-95ca4efd"],
         "117246f27219abb707d27272e390ce734cd643255a7cc2603425860267fa324e"),
    )

    @staticmethod
    def replay(index):
        runtime, cash, fills = HOSTED_ACCOUNTS[index]
        gross, costs, lineage, _ = RecordedBookReplay.cases[index]
        held = len(lineage) == 1
        account = {"tenant_id": "tenant-dev", "runtime_id": runtime,
                   "capital_pool_id": f"pool-{index}", "deployment_mode": "paper"}
        saved = {
            "initial_cash": 10_000_000.0 if held else 100_000.0, "cash": cash, "fill_count": fills,
            "realized_pnl": gross, "total_costs": costs, "binding_lineage": lineage,
            "instrument_positions": [dict(ROW_2330, opened_session="2026-12-07", last_fill_session="2026-12-07")]
            if held else [],
            "turnover_by_session": {"2026-12-07": 21400.0} if held else None,
        }
        book = dict(ledger_book_from_state(saved), ledger_revision=1797317730000 + index)
        feed = Feed()
        base = {k: v for k, v in account.items() if k != "deployment_mode"}
        with patch.object(rs, "utc_now_rfc3339", return_value="2026-12-15T06:56:00Z"):
            feed.send({**feed.event("heartbeat", binding=lineage[-1], at="2026-12-15T06:55:29Z",
                                    metadata={"runtime_heartbeat": {"connectivity_status": "connected",
                                                                    "broker_status": "not_applicable"}}), **base})
            feed.send({**feed.event("runtime_state_snapshot", binding=lineage[-1],
                                    at="2026-12-15T06:55:44Z" if held else "2026-12-15T06:55:30Z",
                                    metrics={"state_snapshot": 1},
                                    metadata={"runtime_package": "paper_execution_runtime", "account_facts": book,
                                              "member_virtual_books": []}), **base})
            return feed.store.get(runtime, tenant_id="tenant-dev",
                                  now=datetime(2026, 12, 15, 6, 56, tzinfo=timezone.utc)), account

    def test_every_served_key_matches_dev_except_the_identity_and_the_book_lifted_counters(self):
        for index, (_, _, lineage, digest) in enumerate(self.cases):
            with self.subTest(runtime=HOSTED_ACCOUNTS[index][0]):
                served, account = self.replay(index)
                self.assertEqual(served["ledger_book"]["paper_account"], account)
                self.assertEqual(served["paper_account_lineage_binding_ids"], lineage)
                if len(lineage) == 1:
                    served["ledger_book"]["paper_account"] = None
                # The only keys that differ from the recorded dev output are the fill counters, which are now
                # lifted to the book's own fill_count (a telemetry that saw no fill event still reports them).
                fills = HOSTED_ACCOUNTS[index][2]
                self.assertEqual((served.pop("executed_trade_count"), served.pop("total_trades"),
                                  served.pop(rs._COUNTED_FILL_TOTAL_KEY)), (fills, fills, 0))
                for retired in RETIRED_KEYS:
                    self.assertNotIn(retired, served)
                if len(lineage) > 1:
                    # the recorded dev output of the three multi-binding accounts also held the two identity keys
                    # of the retired recovery; they are put back here only to compare every other key to it
                    served.update(_paper_account=account, _paper_account_lineage=lineage)
                encoded = json.dumps(served, sort_keys=True, separators=(",", ":")).encode()
                self.assertEqual(hashlib.sha256(encoded).hexdigest(), digest)


class HostedShapedReplay(unittest.TestCase):
    """One emitter-shaped stream per hosted account (fills, decisions, snapshots, heartbeats, a replacement)."""

    @classmethod
    def sequence(cls, runtime_id, cash, fills):
        from services.execution.lean_runtime.test_paper_runtime import PaperAccountCarryTest as F
        flat = runtime_id != HOSTED_ACCOUNTS[3][0]
        price, quantity = (100.0, 1.0) if flat else (2140.0, 10.0)
        rows = []
        for n in range(1, fills + 1):
            qty = quantity if (n % 2 == 1) else -quantity  # flat accounts end flat: buy, sell, buy, sell ...
            row = F.fill(f"{runtime_id}-f{n}", "old", n, qty, price, n)
            row["metadata"].update(order_id=f"{runtime_id}-o{n}", decision_id=f"dec-{n}", currency="TWD", broker="paper-broker", sim_fill_flag=True,
                                   instrument_id="eq:2330", kind="cash_share", multiplier=1.0)
            row["metrics"].update(order_quantity=abs(qty))
            rows.append(row)
        rows[0]["metadata"]["ledger_initial_cash"] = cash + (0.0 if flat else quantity * price)
        return rows, ("2330.TW", quantity, price) if not flat else None

    @staticmethod
    def event(row, event_type, binding, event_id, at, metadata, metrics):
        base = {k: row[k] for k in ("tenant_id", "runtime_id", "capital_pool_id", "deployment_stage")}
        return {**base, "event_id": event_id, "event_type": event_type, "binding_id": binding, "created_at": at,
                "metrics": metrics, "metadata": metadata,
                **({"rollback_parent": "old"} if binding == "new" else {})}

    @classmethod
    def liveness(cls, row, binding, event_id, at):
        meta = {"runtime_heartbeat": {"connectivity_status": "connected", "broker_status": "not_applicable"}}
        return cls.event(row, "heartbeat", binding, event_id, at, meta, {"heartbeat": 1})

    @classmethod
    def snapshot(cls, row, binding, event_id, at, account_facts, perf=None):
        meta = {"state_digest": event_id, "account_facts": account_facts, "member_virtual_books": [],
                **({"performance_telemetry": {"status": perf, "attempted_at": at}} if perf else {})}
        return cls.event(row, "runtime_state_snapshot", binding, event_id, at, meta, {"state_snapshot": 1})

    @classmethod
    def stream(cls, runtime_id, cash, fills):
        """Fills, then per tick a heartbeat (liveness) and, on change, a state snapshot; then the replacement."""
        rows, held = cls.sequence(runtime_id, cash, fills)
        base = rows[0]
        book = lambda revision, lineage: facts(  # noqa: E731
            revision, cash=cash, fill_count=fills, lineage=lineage,
            rows=() if held is None else (dict(ROW_2330, quantity=held[1], average_entry_price=held[2],
                                              costs=0.0),))
        def decided(row):  # the reason_code is on the trade_decision only, never on the fill
            meta = {"decision_id": row["metadata"]["decision_id"],
                    "expression_decision": {"instrument_id": "eq:2330", "reason_code": "long_cash"}}
            return cls.event(row, "trade_decision", "old", f"{row['event_id']}-d", row["created_at"], meta, {})

        return rows, [
            *[event for row in rows for event in (decided(row), row)],
            cls.liveness(base, "old", "q1", "2026-12-01T11:00:00Z"),
            cls.snapshot(base, "old", "book-old", "2026-12-01T11:00:00Z", book(8, ("old",)), "marks_unavailable"),
            cls.liveness(base, "old", "q2", "2026-12-01T11:05:00Z"),
            cls.snapshot(base, "old", "perf-old", "2026-12-01T11:05:00Z", book(8, ("old",)),
                         "invalid_drawdown_series"),
            cls.liveness(base, "new", "h1", "2026-12-02T10:00:00Z"),
            cls.liveness(base, "new", "h2", "2026-12-02T10:01:00Z"),
            cls.snapshot(base, "new", "book-new", "2026-12-02T10:02:00Z", book(9, ("old", "new"))),
            cls.liveness(base, "new", "h3", "2026-12-02T10:03:00Z"),  # liveness again after the new binding's book
        ]

    def run_account(self, runtime_id, cash, fills):
        _rows, events = self.stream(runtime_id, cash, fills)
        store = RuntimeSummaryProjectionStore(None)
        out = None
        for event in events:
            out = store.project_event(event)
        return _clone(out)

    @staticmethod
    def lineage_fill_rate(runtime_id, summary):
        lineage = summary.get("paper_account_lineage_binding_ids") or []
        ok = all(f["binding_id"] in lineage for f in summary.get("order_execution_observations", []))
        record = {k: v for k, v in summary.items() if not (ok and k == "binding_id")}
        return rs.period_fill_rate([summary["runtime_id"]], [record])

    def test_replacement_serves_the_book_series_labels_and_counters_of_each_hosted_account(self):
        for runtime_id, cash, fills in HOSTED_ACCOUNTS:
            with self.subTest(runtime_id):
                held = runtime_id == HOSTED_ACCOUNTS[3][0]
                out = self.run_account(runtime_id, cash, fills)
                for key in RETIRED_KEYS:
                    self.assertNotIn(key, out)
                self.assertEqual(out["_decision_by_key"]["2330.TW"],
                                 {"decision_id": f"dec-{fills}", "reason_code": "long_cash"})
                self.assertEqual([r["reason_code"] for r in out["positions"]], ["long_cash"] if held else [])
                self.assertEqual(out["positions_source"], "ledger_book")
                self.assertEqual(out["paper_account_lineage_binding_ids"], ["old", "new"])
                # a non empty series and linked orders are exercised
                self.assertEqual(len(out["quarter_equity_observations"]), 2)
                kinds = {r["kind"] for r in out["order_execution_observations"]}
                self.assertEqual(kinds, {"submission", "fill"})
                self.assertEqual(len(out["order_execution_observations"]), 2 * fills)
                self.assertAlmostEqual(out["ledger_cash"], cash, places=6)
                self.assertEqual(out["ledger_cash_fill_count"], fills)
                self.assertEqual((out["executed_trade_count"], out["total_trades"]), (fills, fills))
                self.assertEqual(out["_currency_by_symbol"], {"2330.TW": "TWD"})
                self.assertEqual(out["_broker_by_symbol"], {"2330.TW": "paper-broker"})
                self.assertEqual(out["last_fill"]["symbol"], "2330.TW")
                rate = self.lineage_fill_rate(runtime_id, out)
                self.assertEqual(rate["fill_rate_details"]["status"], "known")


class PublishedPredecessorWaitsForItsBook(unittest.TestCase):
    """A published predecessor shows nothing of its book until the new binding's own book (or refusal) arrives."""

    def setUp(self):
        from services.execution.lean_runtime.test_paper_runtime import PaperAccountCarryTest as F
        self.rows = [F.fill("old-f1", "old", 1, 6, 100, 1)]
        self.rows[0]["metadata"].update(ledger_initial_cash=100000, fee=1, tax=0, order_id="o1")
        self.rows[0]["metrics"].update(order_quantity=6)
        self.bindings = F.bindings()
        self.store = RuntimeSummaryProjectionStore(None)
        self.base = self.rows[0]
        self.hb = HostedShapedReplay.liveness
        self.snap = HostedShapedReplay.snapshot
        self.n = 0
        self.store.project_event(self.rows[0])
        self.send(self.hb(self.base, "old", "q1", "2026-12-02T08:00:00Z"))
        self.send(self.snap(self.base, "old", "book-old", "2026-12-02T08:05:00Z",
                            facts(5, cash=99_399.0, lineage=("old",)), "marks_unavailable"))

    def send(self, event):
        return self.store.project_event(event)

    def heartbeat(self, minute):
        self.n += 1
        return self.send(self.hb(self.base, "new", f"h{self.n}", f"2026-12-02T10:{minute:02d}:00Z"))

    def snapshot(self, account_facts, minute):
        self.n += 1
        return self.send(self.snap(self.base, "new", f"s{self.n}", f"2026-12-02T10:{minute:02d}:00Z",
                                   account_facts))

    def third_binding(self, event_type, minute, account_facts=None):
        """The account moves on once more: old -> new -> third, all forward replacements."""
        if len(self.bindings) == 2:
            new = self.bindings[1]
            self.bindings[1] = {**new, "status": "retired", "retired_at": "2026-12-03T09:00:00Z"}
            self.bindings.append({**new, "binding_id": "third", "effective_at": "2026-12-03T09:00:00Z",
                                  "metadata": {**new["metadata"], "replacement_parent_binding_id": "new"}})
        self.n += 1
        at = f"2026-12-03T10:{minute:02d}:00Z"
        event = (self.hb(self.base, "third", f"t{self.n}", at) if event_type == "heartbeat"
                 else self.snap(self.base, "third", f"t{self.n}", at, account_facts))
        return self.send({**event, "rollback_parent": "new"})

    def test_a_discarded_predecessor_series_never_comes_back_after_a_third_replacement(self):
        for first in ("heartbeat", "snapshot"):  # resolved after a wait, or at once
            with self.subTest(first=first):
                self.setUp()
                second = _clone(self.rows[0])
                second.update(event_id="old-f2", created_at="2026-12-01T10:05:00Z")
                second["metadata"].update(order_id="o2", ledger_fill_count=2)
                self.send(second)
                self.heartbeat(0)
                self.snapshot(facts(6, lineage=("old", "new")), 1)
                out = self.heartbeat(2)
                self.assertEqual(len(out["order_execution_observations"]), 4)
                if first == "heartbeat":
                    self.third_binding("heartbeat", 0)
                out = self.third_binding("snapshot", 1, facts(7, lineage=None))
                self.assertEqual(out.get("order_execution_observations", []), [])
                # later liveness of the third binding, however often, brings none of the old facts back
                for minute in (2, 3, 4, 5):
                    out = self.third_binding("heartbeat", minute)
                self.assertEqual(out.get("order_execution_observations", []), [])
                self.assertNotIn("quarter_equity_observations", out)
                self.assertNotIn("paper_account_lineage_binding_ids", out)
                self.assertEqual((out["positions_source"], out["ledger_book"]["binding_id"]),
                                 ("ledger_book", "third"))

    def test_a_liveness_heartbeat_does_not_bring_back_the_old_book(self):
        out = self.heartbeat(0)
        self.assertEqual(out["binding_id"], "new")
        self.assertEqual((out["positions_source"], out["positions_status"]),
                         ("ledger_book_unavailable", "unavailable"))
        self.assertEqual(out["positions_unavailable_reason"], "ledger_book_awaiting_after_binding_switch")
        for key in ("ledger_book", "ledger_cash", "quarter_equity_observations", "order_execution_observations",
                    "paper_account_lineage_binding_ids", "_paper_account", "executed_trade_count"):
            self.assertNotIn(key, out)
        for minute in (1, 2):
            out = self.heartbeat(minute)  # the wait lasts; nothing of the old book returns
        self.assertNotIn("ledger_book", out)
        out = self.snapshot(facts(6, cash=99_399.0, lineage=("old", "new")), 3)  # a proving book resolves
        self.assertEqual(out["positions_source"], "ledger_book")
        self.assertEqual(out["paper_account_lineage_binding_ids"], ["old", "new"])
        self.assertEqual([r["binding_id"] for r in out["quarter_equity_observations"]], ["old"])
        self.assertTrue(out["order_execution_observations"])

    def test_an_unsaved_snapshot_and_four_heartbeats_show_the_bound(self):
        self.heartbeat(0)
        self.snapshot(refusal("paper_ledger_book_unsaved"), 1)
        for minute in (2, 3, 4):
            out = self.heartbeat(minute)
        self.assertEqual(out["positions_unavailable_reason"], "ledger_book_pending_after_binding_switch")

    def test_a_null_lineage_book_never_reuses_the_old_series_or_order_facts(self):
        self.heartbeat(0)
        out = self.snapshot(facts(6, lineage=None), 1)
        self.assertEqual(out["positions_source"], "ledger_book")
        self.assertNotIn("quarter_equity_observations", out)
        self.assertFalse([r for r in out.get("order_execution_observations", []) if r["binding_id"] == "old"])
        out = self.heartbeat(2)  # later liveness does not bring them back
        self.assertFalse([r for r in out.get("order_execution_observations", []) if r["binding_id"] == "old"])
        self.assertNotIn("quarter_equity_observations", out)

    def test_the_first_event_of_the_new_binding_being_a_null_lineage_book_does_not_reuse_either(self):
        out = self.snapshot(facts(6, lineage=None), 0)
        self.assertNotIn("quarter_equity_observations", out)
        self.assertFalse([r for r in out.get("order_execution_observations", []) if r["binding_id"] == "old"])

    def test_a_stale_unsaved_snapshot_never_clears_a_newer_refusal(self):
        self.heartbeat(0)
        self.snapshot(refusal("paper_ledger_load_error"), 2)  # 10:02
        stale = self.snap(self.base, "new", "stale-unsaved", "2026-12-02T10:01:00Z", refusal("paper_ledger_book_unsaved"))
        self.send(stale)
        for minute in (3, 4, 5, 6):
            out = self.heartbeat(minute)
        self.assertEqual(out["positions_unavailable_reason"], "paper_ledger_load_error")

    def test_a_delayed_proving_book_never_hides_a_newer_refusal_and_a_fresh_one_resolves_it(self):
        self.heartbeat(0)
        self.snapshot(refusal("paper_ledger_persist_error"), 2)
        out = self.snapshot(facts(6, cash=99_399.0, lineage=("old", "new")), 1)  # delayed, older than 10:02
        for out in (out, self.heartbeat(3)):
            self.assertEqual((out["positions_source"], out["positions_unavailable_reason"]),
                             ("ledger_book_unavailable", "paper_ledger_persist_error"))
            for key in ("ledger_cash", "quarter_equity_observations"):
                self.assertNotIn(key, out)
            # the delayed book is not stored: only the newer refusal is, with no revision, rows or cash
            self.assertEqual((out["ledger_book"]["revision"], out["ledger_book"]["account_facts"]), (None, {}))
            self.assertTrue(out[rs._BINDING_SWITCH_KEY]["held"]["quarter_equity_observations"])
        out = self.snapshot(facts(7, cash=99_398.0, lineage=("old", "new")), 4)
        self.assertEqual((out["positions_source"], out["ledger_cash"]), ("ledger_book", 99_398.0))
        self.assertTrue(out["quarter_equity_observations"])

    def _setup_with_labeled_old_book(self, *, with_old_book=True):
        from services.execution.lean_runtime.paper_runtime import paper_account_identity
        from services.execution.lean_runtime.test_paper_runtime import PaperAccountCarryTest as F
        identity = paper_account_identity(self.bindings[-1])
        self.rows = [self.rows[0]]
        self.rows[0]["metadata"].update(
            currency="TWD", broker="paper-broker", decision_id="dec-1", reason_code="alpha_entry",
        )
        self.base = self.rows[0]
        self.store = RuntimeSummaryProjectionStore(None)
        self.n = 0
        row_2330 = {
            **ROW_2330, "quantity": 6.0, "average_entry_price": 100.0, "costs": 1.0,
            "opened_session": "2026-12-01", "last_fill_session": "2026-12-01",
        }
        row_qff = {
            **ROW_QFF, "instrument_id": "ssf:QFF:202612", "contract_month": "202612",
            "multiplier": 2000.0, "quantity": 1.0, "average_entry_price": 100.0, "costs": 2.0,
            "opened_session": "2026-12-02", "last_fill_session": "2026-12-02",
        }
        row_2317 = {
            **ROW_2330, "instrument_id": "eq:2317", "symbol": "2317.TW", "normalised_underlying": "2317",
            "quantity": 5.0, "average_entry_price": 200.0, "costs": 1.0,
            "opened_session": "2026-12-02", "last_fill_session": "2026-12-02",
        }

        def saved_and_book(revision, fill_count, cash, lineage, rows):
            total_costs = round(sum(float(r.get("costs") or 0.0) for r in rows), 6)
            saved = {
                "initial_cash": 100_000.0, "cash": cash, "fill_count": fill_count,
                "ledger_revision": revision, "realized_pnl": 0.0, "total_costs": total_costs,
                "instrument_positions": rows, "binding_lineage": list(lineage),
                "turnover_by_session": {"2026-12-02": 1600.0},
            }
            return saved, {**ledger_book_from_state(saved), "ledger_revision": revision}

        def future_fill(minute=2):
            ev = F.fill("new-qff-2", "new", 2, 1, 100, minute)
            ev["created_at"] = f"2026-12-02T10:{minute:02d}:00Z"
            ev["metadata"].update(
                symbol="2330.TW", instrument_id="ssf:QFF:202612", kind="stock_future",
                contract_month="202612", multiplier=2000.0, initial_margin_reserved=40_000.0,
                currency="TWD", broker="paper-broker", decision_id="dec-2", reason_code="fut_entry",
                fee=2, tax=0, paper_account=identity, ledger_cash=99_397.0,
            )
            return ev

        def eq_fill(minute=5):
            ev = F.fill("new-2317-3", "new", 3, 5, 200, minute)
            ev["created_at"] = f"2026-12-02T10:{minute:02d}:00Z"
            ev["metadata"].update(
                symbol="2317.TW", currency="TWD", broker="paper-broker",
                decision_id="dec-3", reason_code="eq_entry", fee=1, tax=0,
                paper_account=identity, ledger_cash=98_396.0,
            )
            return ev

        self.send(self.rows[0])
        if with_old_book:
            self.send(self.hb(self.base, "old", "q1", "2026-12-02T08:00:00Z"))
            _, old_book = saved_and_book(5, 1, 99_399.0, ("old",), [row_2330])
            self.send(self.snap(self.base, "old", "book-old", "2026-12-02T08:05:00Z",
                                old_book, "marks_unavailable"))
        return identity, row_2330, row_qff, row_2317, saved_and_book, future_fill, eq_fill

    def test_post_proof_futures_keep_new_fill_facts_replay_and_probe(self):
        compare_account = _probe_compare_account()
        identity, row_2330, row_qff, row_2317, saved_and_book, future_fill, eq_fill = (
            self._setup_with_labeled_old_book()
        )
        self.heartbeat(0)
        self.snapshot(refusal("paper_ledger_book_unsaved"), 1)
        f2 = future_fill(2)
        self.rows.append(f2)
        out = self.send(f2)
        self.assertEqual((out["executed_trade_count"], out["total_trades"]), (1, 1))  # held old fill waits
        self.heartbeat(3)
        saved_2, book_2 = saved_and_book(6, 2, 99_397.0, ("old", "new"), [row_2330, row_qff])
        out = self.snapshot(book_2, 4)
        self.assertEqual((out["positions_source"], out["executed_trade_count"], out["total_trades"]),
                         ("ledger_book", 2, 2))
        self.assertEqual(compare_account(saved_2, out, self.bindings[1]), [])

        out = self.heartbeat(5)
        self.assertEqual(out["positions_source"], "ledger_book")
        self.assertNotIn("positions_status", out)

        # New fill #3 and snapshot #3 must update counters, last_fill, labels and probe.
        f3 = eq_fill(6)
        self.rows.append(f3)
        out = self.send(f3)
        saved_3, book_3 = saved_and_book(7, 3, 98_396.0, ("old", "new"), [row_2330, row_qff, row_2317])
        out = self.snapshot(book_3, 7)
        self.assertEqual((out["executed_trade_count"], out["total_trades"], out["ledger_cash_fill_count"]),
                         (3, 3, 3))
        self.assertEqual(out["last_fill"]["symbol"], "2317.TW")
        self.assertEqual(out["positions_source"], "ledger_book")
        self.assertEqual(compare_account(saved_3, out, self.bindings[1]), [])
        by_key = {(r["instrument_id"] if r.get("kind") == "stock_future" else r["symbol"]): r for r in out["positions"]}
        self.assertEqual((by_key["2317.TW"]["currency"], by_key["2317.TW"]["broker_id"],
                          by_key["2317.TW"]["decision_id"], by_key["2317.TW"]["reason_code"]),
                         ("TWD", "paper-broker", "dec-3", "eq_entry"))
        self.assertEqual(by_key["ssf:QFF:202612"]["margin_reserved"], 40_000.0)

        # Replaying #3 or #2 (same event_id or fresh event_id with same ledger_fill_count) must not double-count.
        for replay_ev in (f3, {**f3, "event_id": "new-2317-3-replay"},
                          f2, {**f2, "event_id": "new-qff-2-replay"}):
            out = self.send(replay_ev)
            self.assertEqual((out["executed_trade_count"], out["total_trades"]), (3, 3))
            self.assertEqual(out["last_fill"]["symbol"], "2317.TW")
        self.assertEqual(compare_account(saved_3, out, self.bindings[1]), [])

    def test_post_proof_future_fill_keeps_fallback_margin_labels_and_probe(self):
        compare_account = _probe_compare_account()
        _identity, row_2330, row_qff, _row_2317, saved_and_book, future_fill, _eq_fill = (
            self._setup_with_labeled_old_book()
        )
        self.heartbeat(0)
        self.snapshot(refusal("paper_ledger_book_unsaved"), 1)
        f2 = future_fill(2)
        # Future fill is already in durable history before telemetry sees the fill event.
        self.rows.append(f2)
        self.heartbeat(3)
        saved_2, book_2 = saved_and_book(6, 2, 99_397.0, ("old", "new"), [row_2330, row_qff])
        out = self.snapshot(book_2, 4)
        self.assertEqual(out["positions_source"], "ledger_book")
        out = self.heartbeat(5)
        before_qff = next(r for r in out["positions"] if r.get("instrument_id") == "ssf:QFF:202612")
        self.assertEqual(before_qff["margin_reserved"], 0.0)

        # Now the stock-future fill arrives for the first time after proof+refusal.
        out = self.send(f2)
        self.assertEqual((out["executed_trade_count"], out["total_trades"]), (2, 2))
        self.assertEqual(out["last_fill"]["instrument_id"], "ssf:QFF:202612")
        qff = next(r for r in out["positions"] if r.get("instrument_id") == "ssf:QFF:202612")
        self.assertEqual((qff["margin_reserved"], qff["currency"], qff["broker_id"],
                          qff["decision_id"], qff["reason_code"]),
                         (40_000.0, "TWD", "paper-broker", "dec-2", "fut_entry"))
        self.assertEqual(compare_account(saved_2, out, self.bindings[1]), [])

        for replay_ev in (f2, {**f2, "event_id": "new-qff-2-replay"}):
            out = self.send(replay_ev)
            self.assertEqual((out["executed_trade_count"], out["total_trades"]), (2, 2))
        qff = next(r for r in out["positions"] if r.get("instrument_id") == "ssf:QFF:202612")
        self.assertEqual(qff["margin_reserved"], 40_000.0)

    def test_a_fill_of_another_account_is_ignored_with_or_without_a_published_book(self):
        with self.subTest("mismatch_on_published_book"):
            identity, row_2330, row_qff, _row_2317, saved_and_book, future_fill, eq_fill = (
                self._setup_with_labeled_old_book()
            )
            self.heartbeat(0)
            f2 = future_fill(2)
            self.send(f2)
            _, book_2 = saved_and_book(6, 2, 99_397.0, ("old", "new"), [row_2330, row_qff])
            self.snapshot(book_2, 4)
            before = self.heartbeat(5)
            bad = eq_fill(6)
            bad["metadata"]["paper_account"] = {**identity, "capital_pool_id": "wrong-pool"}
            out = self.send(bad)
            self.assertEqual((out["executed_trade_count"], out["total_trades"]), (2, 2))
            self.assertEqual(out["last_fill"]["instrument_id"], "ssf:QFF:202612")
            self.assertNotIn("2317.TW", out.get("_currency_by_symbol") or {})
            self.assertEqual([r["instrument_id"] for r in out["positions"]],
                             [r["instrument_id"] for r in before["positions"]])

        with self.subTest("mismatch_is_per_fill_and_never_gates_the_next_fill_of_the_account"):
            identity, row_2330, _row_qff, _row_2317, saved_and_book, _future_fill, eq_fill = (
                self._setup_with_labeled_old_book()
            )
            self.heartbeat(0)
            _, book_1 = saved_and_book(6, 1, 99_399.0, ("old", "new"), [row_2330])
            self.snapshot(book_1, 1)
            ok = self.heartbeat(2)
            self.assertEqual(ok["ledger_book"]["paper_account"], identity)
            bad = eq_fill(3)
            bad["metadata"].update(ledger_fill_count=2, paper_account={**identity, "capital_pool_id": "wrong-pool"})
            out = self.send(bad)
            self.assertEqual((out["executed_trade_count"], out["total_trades"]), (1, 1))
            self.assertNotIn("2317.TW", out.get("_currency_by_symbol") or {})
            # the same ledger sequence from the right account is still unseen, so it counts (once)
            next_fill = eq_fill(4)
            next_fill["event_id"] = "new-2317-2b"
            next_fill["metadata"]["ledger_fill_count"] = 2
            for _ in range(2):
                out = self.send(next_fill)
            self.assertEqual((out["executed_trade_count"], out["total_trades"]), (2, 2))
            self.assertEqual(out["_currency_by_symbol"].get("2317.TW"), "TWD")

        with self.subTest("no_book_counts_the_fills_and_serves_no_position"):
            _identity, _row_2330, _row_qff, _row_2317, _saved_and_book, future_fill, eq_fill = (
                self._setup_with_labeled_old_book(with_old_book=False)
            )
            f2 = future_fill(2)
            out = self.heartbeat(0)
            self.assertEqual((out["positions_status"], out["positions"], out["positions_unavailable_reason"]),
                             ("unavailable", [], "ledger_book_missing"))
            out = self.send(f2)
            out = self.send(eq_fill(3))
            self.assertEqual((out["positions_status"], out["positions"], out["position_count"]),
                             ("unavailable", [], None))
            # the first fill belonged to the replaced binding and nothing proves the same account: the series
            # restarts with the new binding's own two fills
            self.assertEqual((out["executed_trade_count"], out["total_trades"]), (2, 2))
            self.assertEqual(out["_currency_by_symbol"].get("2317.TW"), "TWD")  # labels wait for a book
            self.assertNotIn("ledger_cash", out)


class StaleSnapshots(unittest.TestCase):
    def test_a_stale_unsaved_snapshot_never_clears_a_newer_refusal_without_a_book(self):
        feed = Feed()
        held_account(feed)
        feed.heartbeat("rb2", parent="rb")
        feed.snapshot(refusal("paper_ledger_load_error"), binding="rb2", at="2026-12-04T09:02:00Z")
        feed.snapshot(refusal("paper_ledger_book_unsaved"), binding="rb2", at="2026-12-04T09:01:00Z")
        for minute in (3, 4, 5, 6):
            feed.heartbeat("rb2", at=f"2026-12-04T09:0{minute}:00Z")
        self.assertEqual(feed.summary["positions_unavailable_reason"], "paper_ledger_load_error")
        # a newer unsaved snapshot does clear it: the runtime is saving again
        feed.snapshot(refusal("paper_ledger_book_unsaved"), binding="rb2", at="2026-12-04T09:07:00Z")
        self.assertEqual(feed.summary["positions_unavailable_reason"], "ledger_book_pending_after_binding_switch")

    def test_a_delayed_book_keeps_the_refusal_even_when_it_would_not_prove(self):
        for lineage in (("rb", "rb2"), None):
            with self.subTest(lineage=lineage):
                feed = Feed()
                held_account(feed)
                feed.heartbeat("rb2", parent="rb", at="2026-12-04T09:00:00Z")
                feed.snapshot(refusal("paper_ledger_persist_error"), binding="rb2", at="2026-12-04T09:02:00Z")
                out = feed.snapshot(facts(6, lineage=lineage), binding="rb2", at="2026-12-04T09:01:00Z")
                self.assertEqual(out["positions_unavailable_reason"], "paper_ledger_persist_error")
                # only the newer refusal is stored (no revision, no rows): the delayed book is not kept
                self.assertEqual((out["ledger_book"]["revision"], out["ledger_book"]["account_facts"]), (None, {}))
                self.assertTrue(out[rs._BINDING_SWITCH_KEY]["held"]["quarter_equity_observations"])
                out = feed.snapshot(facts(7, lineage=("rb", "rb2")), binding="rb2", at="2026-12-04T09:03:00Z")
                self.assertEqual(out["positions_source"], "ledger_book")
                self.assertTrue(out["quarter_equity_observations"])


class FillSequenceCoverage(unittest.TestCase):
    def test_a_replay_past_the_event_id_window_is_still_counted_once(self):
        feed = Feed()
        for n in range(1, 502):
            feed.fill(n, 1.0, 10.0, event_id=f"fill-{n}")
        feed.snapshot(facts(5, fill_count=501, cash=1.0))
        with patch.object(rs, "_COUNTED_FILL_IDS_LIMIT", 100):  # the id window no longer holds the oldest ids
            feed.fill(502, 1.0, 10.0, event_id="fill-502")
        feed.summary["_counted_fill_ids"] = feed.summary["_counted_fill_ids"][-10:]
        for replay_id, number in (("fill-1", 1), ("replay-of-1", 1), ("fill-250", 250)):
            out = feed.fill(number, 1.0, 10.0, event_id=replay_id)
        self.assertEqual((out["executed_trade_count"], out["total_trades"]), (502, 502))
        self.assertEqual(out["_counted_fill_through"], 502)

    def test_a_run_above_a_gap_longer_than_the_id_window_is_still_covered_after_the_gap_closes(self):
        feed = Feed()
        for n in range(2, 1004):
            feed.fill(n, 1.0, 10.0, event_id=f"f{n}")
        feed.fill(1, 1.0, 10.0, event_id="f1")
        feed.snapshot(facts(5, fill_count=1003, cash=1.0))
        self.assertNotIn("f2", feed.summary["_counted_fill_ids"])
        out = feed.fill(2, 1.0, 10.0, event_id="f2")
        self.assertEqual((out["executed_trade_count"], out["total_trades"]), (1003, 1003))
        self.assertEqual((out["_counted_fill_through"], out["_counted_fill_ahead"]), (1003, "0"))

    def test_many_gaps_never_hide_an_unseen_fill_and_never_count_one_twice(self):
        feed = Feed()
        evens = list(range(2, 516, 2))  # 257 separate gaps
        for n in evens:
            feed.fill(n, 1.0, 10.0, event_id=f"f{n}")
        for n in (3, 5, 1):  # first deliveries inside the gaps
            out = feed.fill(n, 1.0, 10.0, event_id=f"f{n}")
        self.assertEqual((out["executed_trade_count"], out["total_trades"]), (260, 260))
        feed.summary["_counted_fill_ids"] = []  # replays beyond the event id window
        for n in (1, 2, 3, 5, 514):
            out = feed.fill(n, 1.0, 10.0, event_id=f"again-{n}")
        self.assertEqual(out["executed_trade_count"], 260)
        for n in range(7, 516, 2):  # every remaining hole is still open
            out = feed.fill(n, 1.0, 10.0, event_id=f"f{n}")
        self.assertEqual(out["executed_trade_count"], 515)
        self.assertEqual((out["_counted_fill_through"], out["_counted_fill_ahead"]), (515, "0"))

    def test_the_state_is_bounded_and_a_number_beyond_the_window_marks_no_gap(self):
        feed = Feed()
        with patch.object(rs, "_COUNTED_FILL_WINDOW", 8):
            for n in (2, 9, 100):  # fill 1 is late; 100 is beyond the window
                out = feed.fill(n, 1.0, 10.0, event_id=f"f{n}")
            self.assertLess(int(out["_counted_fill_ahead"], 16), 1 << 8)
            out = feed.fill(100, 1.0, 10.0, event_id="f100")
            self.assertEqual(out["executed_trade_count"], 3)
            for n in (1, 3):
                out = feed.fill(n, 1.0, 10.0, event_id=f"f{n}")
        self.assertEqual((out["executed_trade_count"], out["_counted_fill_through"]), (5, 3))


def _probe_compare_account():
    path = Path(__file__).resolve().parents[2] / "acceptance" / "probes" / "paper-ledger-published-positions"
    loader = importlib.machinery.SourceFileLoader("paper_ledger_published_positions_probe_r2", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module.compare_account


class OpenRowLabelsSurviveEviction(unittest.TestCase):
    def test_a_still_open_row_keeps_its_labels_through_a_proven_replacement_and_a_new_symbol(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0)  # 2330.TW stays open
        n = 1
        for i in range(199):  # 199 other symbols are opened and closed again
            n += 2
            feed.fill(n - 1, 1.0, 10.0, symbol=f"{3000 + i}.TW")
            feed.fill(n, -1.0, 10.0, symbol=f"{3000 + i}.TW")
        feed.snapshot(facts(5, fill_count=n, lineage=("rb",)))
        self.assertEqual(len(feed.summary["_currency_by_symbol"]), 200)
        feed.snapshot(facts(6, fill_count=n, lineage=("rb", "rb2")), binding="rb2", parent="rb")
        out = feed.fill(n + 1, 1.0, 50.0, binding="rb2", symbol="9999.TW")
        row = next(r for r in out["positions"] if r["symbol"] == "2330.TW")
        self.assertEqual((row["currency"], row["broker_id"], row["decision_id"], row["reason_code"]),
                         ("TWD", "paper-broker", "dec-1", "alpha_entry"))
        for key in ("_currency_by_symbol", "_broker_by_symbol", "_decision_by_key"):
            self.assertLessEqual(len(out[key]), 200)
            self.assertIn("2330.TW", out[key])

    def test_the_merge_after_a_wait_protects_the_open_rows_of_the_book_that_resolves_it(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0)
        for i in range(199):
            feed.fill(2 + i, 1.0, 10.0, symbol=f"{3000 + i}.TW")
        feed.snapshot(facts(5, fill_count=200, lineage=("rb",)))
        feed.heartbeat("rb2", parent="rb")  # wait: the old maps are held
        for i in range(5):  # the new binding labels more symbols while it waits
            feed.fill(201 + i, 1.0, 10.0, binding="rb2", symbol=f"{4000 + i}.TW")
        out = feed.snapshot(facts(6, fill_count=205, lineage=("rb", "rb2")), binding="rb2")
        self.assertIn("2330.TW", out["_currency_by_symbol"])
        self.assertLessEqual(len(out["_currency_by_symbol"]), 200)
        self.assertEqual(out["positions"][0]["currency"], "TWD")

    def test_chained_replacements_while_waiting_keep_the_labels_of_the_held_books_open_rows(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0)  # 2330.TW stays open
        n = 1
        for i in range(199):
            n += 2
            feed.fill(n - 1, 1.0, 10.0, symbol=f"{3000 + i}.TW")
            feed.fill(n, -1.0, 10.0, symbol=f"{3000 + i}.TW")
        feed.snapshot(facts(5, fill_count=n, lineage=("rb",)))
        chain = ["rb"]
        for binding in ("rb2", "rb3", "rb4"):
            feed.heartbeat(binding, parent=chain[-1])
            n += 2
            feed.fill(n - 1, 1.0, 10.0, binding=binding, symbol=f"{binding}.TW")
            feed.fill(n, -1.0, 10.0, binding=binding, symbol=f"{binding}.TW")
            chain.append(binding)
        out = feed.snapshot(facts(6, fill_count=n, lineage=tuple(chain)), binding="rb4")
        row = out["positions"][0]
        self.assertEqual((row["currency"], row["broker_id"], row["decision_id"], row["reason_code"]),
                         ("TWD", "paper-broker", "dec-1", "alpha_entry"))
        for key in ("_currency_by_symbol", "_broker_by_symbol", "_decision_by_key"):
            self.assertLessEqual(len(out[key]), 200)
            self.assertIn("rb4.TW", out[key])


    def test_published_open_rows_outrank_a_sold_row_under_the_cap(self):
        def row(sym):
            return {**ROW_2330, "instrument_id": f"eq:{sym[:4]}", "symbol": sym, "quantity": 10.0}
        syms = [f"{2000 + i}.TW" for i in range(200)]
        feed = Feed()
        for i, sym in enumerate(syms):
            feed.fill(i + 1, 10.0, 100.0, symbol=sym)
        feed.snapshot(facts(5, fill_count=200, lineage=("rb",), rows=[row(s) for s in syms]))
        feed.heartbeat("rb2", parent="rb")
        feed.snapshot(facts(6, fill_count=200, lineage=("rb", "rb2"), rows=[row(s) for s in syms]), binding="rb2")
        # the whole 2199.TW position is sold: its label is evicted before the still open rows' labels
        feed.fill(201, -10.0, 100.0, binding="rb2", symbol="2199.TW")
        feed.snapshot(facts(7, fill_count=201, lineage=("rb", "rb2"), rows=[row(s) for s in syms[:199]]),
                      binding="rb2")
        feed.fill(202, 10.0, 100.0, binding="rb2", symbol="2200.TW")
        out = feed.snapshot(facts(8, fill_count=202, lineage=("rb", "rb2"),
                                  rows=[row(s) for s in [*syms[:199], "2200.TW"]]), binding="rb2")
        self.assertEqual(len(out["positions"]), 200)
        for key in ("_currency_by_symbol", "_broker_by_symbol", "_decision_by_key"):
            self.assertLessEqual(len(out[key]), 200)
            self.assertIn("2000.TW", out[key])
        first = next(r for r in out["positions"] if r["symbol"] == "2000.TW")
        self.assertEqual((first["currency"], first["broker_id"], first["decision_id"], first["reason_code"]),
                         ("TWD", "paper-broker", "dec-1", "alpha_entry"))

    def test_an_expiry_settlement_before_the_next_book_keeps_every_open_rows_labels(self):
        def row(sym):
            return {**ROW_2330, "instrument_id": f"eq:{sym[:4]}", "symbol": sym, "quantity": 10.0}
        syms = [f"{2000 + i}.TW" for i in range(199)]
        future = {**ROW_QFF, "instrument_id": "ssf:QFF:202612", "contract_month": "202612"}
        rows = [*(row(s) for s in syms), future]
        after = [row(s) for s in [*syms, "2200.TW"]]
        for snapshot_after_settlement in (False, True):
            with self.subTest(snapshot_after_settlement=snapshot_after_settlement):
                feed = Feed()
                for i, sym in enumerate(syms):
                    feed.fill(i + 1, 10.0, 100.0, symbol=sym)
                feed.fill(200, -1.0, 2247.0, extra={
                    "instrument_id": "ssf:QFF:202612", "kind": "stock_future", "multiplier": 100.0})
                feed.snapshot(facts(200, fill_count=200, lineage=("rb",), rows=rows))
                meta = {"runtime_binding_effective_at": "2026-12-04T01:04:00Z"}
                feed.send(feed.event("heartbeat", binding="rb2", metadata=meta, at="2026-12-04T01:04:00Z"))
                feed.snapshot(facts(201, fill_count=200, lineage=("rb", "rb2"), rows=rows), binding="rb2")
                # the settlement event itself changes nothing: only the book carries the settlement
                before = feed.summary["positions"]
                feed.send(feed.event("paper_futures_settled", binding="rb2", metadata={
                    "instrument_id": "ssf:QFF:202612", "realized_pnl": 500.0}))
                self.assertEqual(feed.summary["positions"], before)
                if snapshot_after_settlement:
                    feed.snapshot(facts(202, fill_count=200, lineage=("rb", "rb2"), rows=rows[:-1]),
                                  binding="rb2")
                feed.fill(201, 10.0, 100.0, binding="rb2", symbol="2200.TW")
                feed.heartbeat("rb2")
                out = feed.snapshot(facts(203, fill_count=201, lineage=("rb", "rb2"), rows=after),
                                    binding="rb2")
                self.assert_first_row_keeps_its_labels(out)
                self.assertNotIn("ssf:QFF:202612", out["_currency_by_symbol"])
                self.assertNotIn(rs._LABEL_SPILL_KEY, out)

    def assert_first_row_keeps_its_labels(self, out):
        self.assertEqual(len(out["positions"]), 200)
        for key in ("_currency_by_symbol", "_broker_by_symbol", "_decision_by_key"):
            self.assertLessEqual(len(out[key]), 200)
            self.assertIn("2000.TW", out[key])
        first = next(r for r in out["positions"] if r["symbol"] == "2000.TW")
        self.assertEqual((first["currency"], first["broker_id"], first["decision_id"], first["reason_code"]),
                         ("TWD", "paper-broker", "dec-1", "alpha_entry"))

    def full_book_after_replacement(self, effective_at=False):
        def row(sym):
            return {**ROW_2330, "instrument_id": f"eq:{sym[:4]}", "symbol": sym, "quantity": 10.0}
        syms = [f"{2000 + i}.TW" for i in range(200)]
        rows = [row(s) for s in syms]
        after = [*rows[:199], row("2200.TW")]
        feed = Feed()
        for i, sym in enumerate(syms):
            feed.fill(i + 1, 10.0, 100.0, symbol=sym)
        feed.snapshot(facts(5, fill_count=200, lineage=("rb",), rows=rows))
        if effective_at:
            meta = {"runtime_binding_effective_at": "2026-12-04T01:04:00Z"}
            feed.send(feed.event("heartbeat", binding="rb2", metadata=meta, at="2026-12-04T01:04:00Z"))
        else:
            feed.heartbeat("rb2", parent="rb")
        feed.snapshot(facts(6, fill_count=200, lineage=("rb", "rb2"), rows=rows), binding="rb2")
        return feed, rows, after

    def test_a_row_sold_between_snapshots_is_evicted_before_a_still_open_one(self):
        for effective_at in (False, True):
            with self.subTest(effective_at=effective_at):
                feed, _, after = self.full_book_after_replacement(effective_at)
                feed.fill(201, -10.0, 100.0, binding="rb2", symbol="2199.TW")
                feed.fill(202, 10.0, 100.0, binding="rb2", symbol="2200.TW")  # no snapshot in between
                feed.heartbeat("rb2")
                out = feed.snapshot(facts(8, fill_count=202, lineage=("rb", "rb2"), rows=after), binding="rb2")
                self.assertEqual(out["binding_id"], "rb2")
                self.assertNotIn("2199.TW", out["_currency_by_symbol"])
                self.assert_first_row_keeps_its_labels(out)

    def test_fills_newer_than_the_held_book_count_while_a_replacement_waits(self):
        for chained in (False, True):
            with self.subTest(chained=chained):
                feed, _, after = self.full_book_after_replacement()
                feed.fill(201, -10.0, 100.0, binding="rb2", symbol="2199.TW")  # no snapshot of this sale
                feed.heartbeat("rb3", parent="rb2")
                binding, lineage = "rb3", ("rb", "rb2", "rb3")
                feed.fill(202, 10.0, 100.0, binding="rb3", symbol="2200.TW")
                if chained:
                    feed.heartbeat("rb4", parent="rb3")
                    binding, lineage = "rb4", (*lineage, "rb4")
                out = feed.snapshot(facts(8, fill_count=202, lineage=lineage, rows=after), binding=binding)
                self.assert_first_row_keeps_its_labels(out)

    def test_a_book_over_the_row_limit_keeps_the_labels_until_a_book_names_the_open_rows(self):
        def published(revision, fill_count, rows):
            book = ledger_book_from_state({
                "initial_cash": 1_000_000.0, "cash": 978_000.0, "fill_count": fill_count,
                "instrument_positions": rows, "binding_lineage": ["rb", "rb2"]})
            return {**book, "ledger_revision": revision}

        feed, rows, after = self.full_book_after_replacement(True)

        def check_bound():
            for key in rs._LABEL_MAP_KEYS:
                self.assertLessEqual(len(feed.summary.get(key) or {}), 200)
                self.assertLessEqual(len(feed.summary.get(rs._LABEL_SPILL_KEY, {}).get(key) or {}), 200)

        check_bound()
        feed.fill(201, 10.0, 100.0, binding="rb2", symbol="2200.TW")
        check_bound()
        over = published(7, 201, [*rows, after[-1]])
        self.assertEqual((over["positions"], over["unavailable_reason"]),
                         (None, "paper_account_position_row_limit"))
        feed.snapshot(over, binding="rb2")
        check_bound()
        feed.heartbeat("rb2")
        check_bound()
        feed.fill(202, -10.0, 100.0, binding="rb2", symbol="2199.TW")
        check_bound()
        for revision in (8, 9):
            out = feed.snapshot(published(revision, 202, after), binding="rb2")
            self.assert_first_row_keeps_its_labels(out)
            self.assertNotIn("2199.TW", out["_currency_by_symbol"])
            self.assertNotIn(rs._LABEL_SPILL_KEY, out)
            feed.heartbeat("rb2")

    def test_the_fill_record_holds_only_fills_newer_than_the_book_and_no_book_keeps_none(self):
        feed = Feed()
        self.assertNotIn("_fills_since_book", feed.fill(1, 10.0, 2140.0))
        feed.snapshot(facts(5))
        self.assertEqual(feed.fill(2, 1.0, 2140.0)["_fills_since_book"], [[2, "2330.TW", 1.0]])
        feed.snapshot(facts(6, fill_count=2))
        self.assertEqual(feed.fill(3, 1.0, 2140.0)["_fills_since_book"], [[3, "2330.TW", 1.0]])

    def test_a_buy_delivered_before_the_sale_it_followed_keeps_every_open_rows_labels(self):
        for effective_at in (False, True):
            for buy_first in (False, True):
                for snapshot_in_gap in (False, True):
                    with self.subTest(effective_at=effective_at, buy_first=buy_first, snapshot_in_gap=snapshot_in_gap):
                        feed, _, after = self.full_book_after_replacement(effective_at)
                        fills = [(201, -10.0, "2199.TW", "2026-12-04T02:00:01Z"),
                                 (202, 10.0, "2200.TW", "2026-12-04T02:00:02Z")]
                        late = fills[::-1] if buy_first else fills
                        final = facts(8, fill_count=202, lineage=("rb", "rb2"), rows=after)
                        for i, (lfc, qty, symbol, at) in enumerate(late):
                            feed.fill(lfc, qty, 100.0, binding="rb2", symbol=symbol, at=at)
                            if i == 0 and snapshot_in_gap:  # the book can resolve the rows before the late fill
                                self.assert_first_row_keeps_its_labels(feed.snapshot(
                                    final, binding="rb2", at="2026-12-04T02:00:03Z"))
                            for key in rs._LABEL_MAP_KEYS:
                                self.assertLessEqual(len(feed.summary.get(key) or {}), 200)
                        out = feed.snapshot(final, binding="rb2", at="2026-12-04T02:00:04Z")
                        self.assert_first_row_keeps_its_labels(out)
                        for row in out["positions"][:-1]:
                            self.assertEqual((row["currency"], row["broker_id"], row["reason_code"]),
                                             ("TWD", "paper-broker", "alpha_entry"), row["symbol"])
                            self.assertTrue(row["decision_id"])
                        self.assertEqual(out["positions"][-1]["currency"], "TWD")
                        self.assertNotIn("2199.TW", out["_currency_by_symbol"])
                        self.assertNotIn(rs._LABEL_SPILL_KEY, out)  # nothing is staged once the gap closed

    def test_the_staged_labels_are_bounded_while_a_fill_never_arrives(self):
        feed = Feed()
        for i in range(460):  # fill 1 is lost, so the gap never closes
            feed.fill(i + 2, 1.0, 10.0, symbol=f"{1000 + i}.TW")
        out = feed.summary
        for key in rs._LABEL_MAP_KEYS[:3]:
            self.assertEqual((len(out[key]), len(out[rs._LABEL_SPILL_KEY][key])), (200, 200), key)

    def test_labels_staged_before_a_replacement_wait_survive_it(self):
        for chained in (False, True):
            with self.subTest(chained=chained):
                feed, _, after = self.full_book_after_replacement()
                feed.fill(202, 10.0, 100.0, binding="rb2", symbol="2200.TW")  # 201 is still on its way
                feed.heartbeat("rb3", parent="rb2")
                binding, lineage = "rb3", ("rb", "rb2", "rb3")
                if chained:
                    feed.heartbeat("rb4", parent="rb3")
                    binding, lineage = "rb4", (*lineage, "rb4")
                out = feed.snapshot(facts(8, fill_count=202, lineage=lineage, rows=after), binding=binding)
                self.assert_first_row_keeps_its_labels(out)

    @staticmethod
    def _saved_and_published(revision, fill_count, lineage, rows):
        total_costs = round(sum(float(r.get("costs") or 0.0) for r in rows), 6) if rows else 0.0
        saved = {
            "initial_cash": 1_000_000.0, "cash": 978_000.0, "fill_count": fill_count,
            "ledger_revision": revision, "realized_pnl": 0.0, "total_costs": total_costs,
            "instrument_positions": rows, "binding_lineage": list(lineage),
            "turnover_by_session": {"2026-12-03": 21400.0},
        }
        book = ledger_book_from_state(saved)
        return saved, {**book, "ledger_revision": revision}

    @staticmethod
    def _binding_for(binding_id):
        return {"binding_id": binding_id, "runtime_id": "rt", "capital_pool_id": "pool",
                "deployment_mode": "paper", "status": "active"}

    def test_no_book_rows_and_first_book_keep_labels_after_201_buys_and_sale(self):
        compare_account = _probe_compare_account()
        def row(sym):
            return {**ROW_2330, "instrument_id": f"eq:{sym[:4]}", "normalised_underlying": sym[:4],
                    "symbol": sym, "quantity": 10.0}
        syms = [f"{2000 + i}.TW" for i in range(201)]
        first_200 = [row(s) for s in syms[:200]]

        feed = Feed()
        for i, sym in enumerate(syms):
            out = feed.fill(i + 1, 10.0, 100.0, symbol=sym)
        for key in rs._LABEL_MAP_KEYS:
            self.assertLessEqual(len(feed.summary.get(key) or {}), 200)
            self.assertLessEqual(len((feed.summary.get(rs._LABEL_SPILL_KEY) or {}).get(key) or {}), 200)
        self.assertLessEqual(len(feed.summary.get("_pre_book_open_qty") or {}), 400)
        # before a book there is no row at all, the labels are only kept for the book's rows
        self.assertEqual((out["positions"], out["positions_unavailable_reason"]), ([], "ledger_book_missing"))
        out = feed.fill(202, -10.0, 100.0, symbol="2200.TW")
        self.assertEqual(out["positions"], [])
        for key in ("_currency_by_symbol", "_broker_by_symbol", "_decision_by_key"):
            self.assertIn("2000.TW", out[key])

        saved_rb, book_rb = self._saved_and_published(5, 202, ["rb"], first_200)
        out = feed.snapshot(book_rb, binding="rb")
        self.assert_first_row_keeps_its_labels(out)
        self.assertNotIn("2200.TW", out["_currency_by_symbol"])
        self.assertNotIn(rs._LABEL_SPILL_KEY, out)
        self.assertNotIn("_pre_book_open_qty", out)
        self.assertEqual(compare_account(saved_rb, out, self._binding_for("rb")), [])

        feed.heartbeat("rb2", parent="rb")
        saved_rb2, book_rb2 = self._saved_and_published(6, 202, ["rb", "rb2"], first_200)
        out = feed.snapshot(book_rb2, binding="rb2")
        self.assert_first_row_keeps_its_labels(out)
        self.assertEqual(compare_account(saved_rb2, out, self._binding_for("rb2")), [])

    def test_round_trips_before_first_book_keep_held_row_labels(self):
        compare_account = _probe_compare_account()
        for pairs in (200, 450):
            with self.subTest(pairs=pairs):
                feed = Feed()
                feed.fill(1, 10.0, 100.0, symbol="2330.TW")
                n = 1
                for i in range(pairs):
                    sym = f"{3000 + i}.TW"
                    feed.fill(n + 1, 1.0, 100.0, symbol=sym)
                    feed.fill(n + 2, -1.0, 100.0, symbol=sym)
                    n += 2

                for key in rs._LABEL_MAP_KEYS:
                    self.assertLessEqual(len(feed.summary.get(key) or {}), 200)
                    self.assertLessEqual(len((feed.summary.get(rs._LABEL_SPILL_KEY) or {}).get(key) or {}), 200)
                self.assertLessEqual(len(feed.summary.get("_pre_book_open_qty") or {}), 2)

                saved_rb, book_rb = self._saved_and_published(5, n, ["rb"], [ROW_2330])
                out = feed.snapshot(book_rb, binding="rb")
                row = out["positions"][0]
                self.assertEqual((row["currency"], row["broker_id"], row["decision_id"], row["reason_code"]),
                                 ("TWD", "paper-broker", "dec-1", "alpha_entry"))
                self.assertNotIn(rs._LABEL_SPILL_KEY, out)
                self.assertNotIn("_pre_book_open_qty", out)
                self.assertEqual(compare_account(saved_rb, out, self._binding_for("rb")), [])

                feed.heartbeat("rb2", parent="rb")
                saved_rb2, book_rb2 = self._saved_and_published(6, n, ["rb", "rb2"], [ROW_2330])
                out = feed.snapshot(book_rb2, binding="rb2")
                row = out["positions"][0]
                self.assertEqual((row["currency"], row["broker_id"], row["decision_id"], row["reason_code"]),
                                 ("TWD", "paper-broker", "dec-1", "alpha_entry"))
                self.assertEqual(compare_account(saved_rb2, out, self._binding_for("rb2")), [])


class FillLabels(unittest.TestCase):
    def test_a_new_decision_replaces_the_label_and_never_inherits_the_old_reason_code(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0)  # decision dec-1, reason alpha_entry
        self.assertEqual(feed.summary["_decision_by_key"],
                         {"2330.TW": {"decision_id": "dec-1", "reason_code": "alpha_entry"}})
        feed.fill(2, 1.0, 2140.0, extra={"reason_code": None, "decision_id": "dec-2"})
        self.assertEqual(feed.summary["_decision_by_key"], {"2330.TW": {"decision_id": "dec-2"}})
        feed.fill(3, 1.0, 2140.0, symbol="2317.TW")
        self.assertEqual(feed.summary["_decision_by_key"]["2317.TW"],
                         {"decision_id": "dec-3", "reason_code": "alpha_entry"})
        self.assertEqual(feed.summary["_decision_by_key"]["2330.TW"], {"decision_id": "dec-2"})


class LoadedBookCashNormalization(unittest.TestCase):
    """AC1 on upgrade: persisted full JSON and JSON + delta journal normalize book cash on load before reads."""

    @staticmethod
    def _summary_key(summary):
        return json.dumps(
            (str(summary["tenant_id"]).strip(), str(summary["runtime_id"]).strip()),
            separators=(",", ":"),
            ensure_ascii=False,
        )

    @staticmethod
    def _write_persisted(path, summaries, delta_records=()):
        by_key = {LoadedBookCashNormalization._summary_key(s): s for s in summaries}
        path.write_text(json.dumps(by_key, indent=2, sort_keys=True), encoding="utf-8")
        delta_path = path.with_name(f"{path.name}.delta.jsonl")
        if delta_records:
            delta_path.write_text(
                "".join(json.dumps(rec, separators=(",", ":"), sort_keys=True) + "\n" for rec in delta_records),
                encoding="utf-8",
            )
        elif delta_path.exists():
            delta_path.unlink()

    @staticmethod
    def _settled_stock_future_case(tmp_dir):
        from services.execution.lean_runtime.instrument_candidates import governed_twse_holidays
        from services.execution.lean_runtime.paper_runtime import (
            PaperExecutionAlgorithm,
            paper_account_identity,
        )
        from services.execution.lean_runtime import test_paper_runtime as tpr

        bindings = tpr.PaperAccountCarryTest.native_bindings()
        binding = bindings[-1]
        identity = paper_account_identity(binding)
        base = {k: v for k, v in identity.items() if k != "deployment_mode"}
        events = []
        state_path = Path(tmp_dir) / "ledger.json"
        algo = PaperExecutionAlgorithm(
            initial_cash=1_000_000.0,
            state_path=state_path,
            event_sink=events.append,
            in_process_broker=True,
            holidays=governed_twse_holidays("2026-11-18"),
            risk_policy=tpr.TEST_POOL_RECORD["risk_policy"],
        )
        algo._ensure_starting_cash()
        algo._ledger_started_at = "2026-11-01T00:00:00Z"
        algo._paper_account, algo._binding_lineage = dict(identity), ["new"]
        algo._performance_binding_id = algo._default_persona_binding_id = "new"
        algo._current_signal_metadata = {}
        algo.SetCurrentSignalContext({
            "instrument_id": "ssf:QFF:202611", "kind": "stock_future", "contract": "QFF",
            "contract_month": "202611", "multiplier": 100.0, "persona_binding_id": "new",
            "price_basis": "futures_daily_settlement_prev_session", "futures_settlement_price": 2247.0,
            "price_date": "2026-11-11", "trade_date": "2026-11-12",
        })
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW", signal_id="s-sell", side="sell", quantity=1.0,
            quantity_type="CONTRACTS", action="SELL",
        )
        open_book = algo.published_ledger_book()
        algo.MarkFuturesSession("2026-11-16", {"ssf:QFF:202611": 2230.0})
        algo.SettleExpiringFutures("2026-11-18", final_settlement_source=None)
        algo.SettleExpiringFutures("2026-11-18", final_settlement_source=[{
            "Date": "20261118", "ContractCode": "QFF", "SettlementMonth": "202611", "SettlementPrice": "2215.40",
        }])
        settled_book = algo.published_ledger_book()
        saved_ledger = json.loads(state_path.read_text(encoding="utf-8"))
        open_at = "2026-12-09T23:00:00Z"
        settled_at = "2026-12-09T23:05:00Z"
        open_stored_book = {
            "revision": open_book["ledger_revision"],
            "event_time": open_at,
            "binding_id": "new",
            "paper_account": None,
            "account_facts": {key: open_book.get(key) for key in rs._LEDGER_BOOK_KEYS},
            "refusal": None,
        }
        settled_stored_book = {
            "revision": settled_book["ledger_revision"],
            "event_time": settled_at,
            "binding_id": "new",
            "paper_account": None,
            "account_facts": {key: settled_book.get(key) for key in rs._LEDGER_BOOK_KEYS},
            "refusal": None,
        }
        open_summary = {
            **base,
            "binding_id": "new",
            "runtime_binding_id": "new",
            "deployment_stage": "paper",
            "environment": "paper",
            "state": "active",
            "connectivity_status": "connected",
            "last_heartbeat_at": settled_at,
            "positions_source": "ledger_book",
            "positions_status": "known",
            "positions": [{"symbol": "2330.TW", "instrument_id": "ssf:QFF:202611", "quantity": -1.0}],
            "position_count": 1,
            "paper_account_lineage_binding_ids": ["new"],
            "ledger_fill_count": 1,
            "executed_trade_count": 1,
            "ledger_cash": 999990.506,
            "ledger_cash_fill_count": 1,
            "ledger_cash_as_of": open_at,
            "ledger_book": open_stored_book,
        }
        settled_stale_summary = {
            **open_summary,
            "positions": [],
            "position_count": 0,
            "ledger_book": settled_stored_book,
        }
        return binding, saved_ledger, open_summary, settled_stale_summary, settled_book, settled_at

    def test_settled_future_upgrade_from_full_json_and_delta_journal_before_next_event(self):
        compare_account = _probe_compare_account()
        with tempfile.TemporaryDirectory() as tmp_dir:
            binding, saved_ledger, open_summary, settled_stale_summary, settled_book, settled_at = (
                self._settled_stock_future_case(tmp_dir)
            )
            now = datetime(2026, 12, 9, 23, 5, 30, tzinfo=timezone.utc)
            rt_id = settled_stale_summary["runtime_id"]
            tenant_id = settled_stale_summary["tenant_id"]

            # Form A: persisted full JSON only -> zero writes on load.
            full_path = Path(tmp_dir) / "full_summaries.json"
            self._write_persisted(full_path, [settled_stale_summary])
            raw_before = full_path.read_bytes()
            store_full = RuntimeSummaryProjectionStore(full_path)
            self.assertEqual((store_full._full_persist_count, store_full._delta_persist_count), (0, 0))
            self.assertFalse(full_path.with_name(f"{full_path.name}.delta.jsonl").exists())
            self.assertEqual(full_path.read_bytes(), raw_before)
            for got in (
                store_full.get(rt_id, tenant_id=tenant_id),
                store_full.get(rt_id, tenant_id=tenant_id, now=now),
                store_full.list(tenant_id=tenant_id)[0],
                store_full.list(tenant_id=tenant_id, now=now)[0],
            ):
                self.assertAlmostEqual(got["ledger_cash"], settled_book["cash"], places=6)
                self.assertEqual(got["ledger_cash_fill_count"], 1)
                self.assertEqual(got["ledger_cash_as_of"], settled_at)
                self.assertEqual(compare_account(saved_ledger, got, binding), [])

            # Form B: persisted base JSON + delta journal -> normalized after delta replay.
            delta_path = Path(tmp_dir) / "delta_summaries.json"
            skey = self._summary_key(open_summary)
            self._write_persisted(
                delta_path,
                [open_summary],
                delta_records=[{
                    "op": "patch",
                    "key": skey,
                    "set": {
                        "positions": [],
                        "position_count": 0,
                        "ledger_book": settled_stale_summary["ledger_book"],
                    },
                }],
            )
            store_delta = RuntimeSummaryProjectionStore(delta_path)
            self.assertEqual((store_delta._full_persist_count, store_delta._delta_persist_count), (1, 0))
            for got in (
                store_delta.get(rt_id, tenant_id=tenant_id),
                store_delta.get(rt_id, tenant_id=tenant_id, now=now),
                store_delta.list(tenant_id=tenant_id)[0],
                store_delta.list(tenant_id=tenant_id, now=now)[0],
            ):
                self.assertAlmostEqual(got["ledger_cash"], settled_book["cash"], places=6)
                self.assertEqual(got["ledger_cash_fill_count"], 1)
                self.assertEqual(got["ledger_cash_as_of"], settled_at)
                self.assertEqual(compare_account(saved_ledger, got, binding), [])

    def test_absent_stale_and_matching_cash_or_count_in_both_persisted_forms(self):
        base_book = {
            "revision": 5,
            "event_time": "2026-12-04T02:00:00Z",
            "binding_id": "rb",
            "paper_account": None,
            "account_facts": facts(5, cash=978_000.0, fill_count=2),
            "refusal": None,
        }
        cases = (
            ("absent", {}, 978_000.0, 2, "2026-12-04T02:00:00Z"),
            ("stale_count", {"ledger_cash": 978_000.0, "ledger_cash_fill_count": 1,
                             "ledger_cash_as_of": "2026-12-04T01:00:00Z"},
             978_000.0, 2, "2026-12-04T02:00:00Z"),
            ("bool_count", {"ledger_cash": 978_000.0, "ledger_cash_fill_count": True,
                            "ledger_cash_as_of": "2026-12-04T01:00:00Z"},
             978_000.0, 2, "2026-12-04T02:00:00Z"),
            ("matching_preserves_as_of", {"ledger_cash": 978_000.0, "ledger_cash_fill_count": 2,
                                          "ledger_cash_as_of": "2026-12-04T01:30:00Z"},
             978_000.0, 2, "2026-12-04T01:30:00Z"),
            ("matching_missing_as_of", {"ledger_cash": 978_000.0, "ledger_cash_fill_count": 2},
             978_000.0, 2, "2026-12-04T02:00:00Z"),
        )
        for name, extra, want_cash, want_count, want_as_of in cases:
            for form in ("full", "delta"):
                with self.subTest(case=name, form=form), tempfile.TemporaryDirectory() as tmp_dir:
                    path = Path(tmp_dir) / "summaries.json"
                    base = {
                        "tenant_id": "default", "runtime_id": f"rt-{name}", "binding_id": "rb",
                        "positions_source": "ledger_book", "positions_status": "known",
                        "positions": [dict(ROW_2330)], "ledger_book": _clone(base_book),
                    }
                    if form == "full":
                        self._write_persisted(path, [{**base, **extra}])
                        raw_before = path.read_bytes()
                        store = RuntimeSummaryProjectionStore(path)
                        self.assertEqual((store._full_persist_count, store._delta_persist_count), (0, 0))
                        self.assertEqual(path.read_bytes(), raw_before)
                    else:
                        skey = self._summary_key(base)
                        self._write_persisted(
                            path,
                            [{**base, "ledger_cash": 1.0, "ledger_cash_fill_count": 0}],
                            delta_records=[{
                                "op": "patch",
                                "key": skey,
                                "set": extra,
                                "unset": [k for k in rs._LEDGER_CASH_KEYS if k not in extra],
                            }],
                        )
                        store = RuntimeSummaryProjectionStore(path)
                        self.assertEqual((store._full_persist_count, store._delta_persist_count), (1, 0))
                    for got in (store.get(f"rt-{name}", tenant_id="default"), store.list(tenant_id="default")[0]):
                        self.assertEqual(got["ledger_cash"], want_cash)
                        self.assertEqual(got["ledger_cash_fill_count"], want_count)
                        self.assertEqual(got["ledger_cash_as_of"], want_as_of)

    def test_preserves_unavailable_superseded_and_clears_pending_switch_on_load(self):
        for form in ("full", "delta"):
            with self.subTest(form=form), tempfile.TemporaryDirectory() as tmp_dir:
                path = Path(tmp_dir) / "summaries.json"
                no_book = {
                    "tenant_id": "default", "runtime_id": "rt-nobook", "binding_id": "rb",
                    "positions_source": "ledger_book_unavailable", "positions_status": "unavailable",
                    "positions_unavailable_reason": "ledger_book_missing", "positions": [],
                }
                refused = {
                    "tenant_id": "default", "runtime_id": "rt-refused", "binding_id": "rb",
                    "positions_source": "ledger_book_unavailable", "positions_status": "unavailable",
                    "positions_unavailable_reason": "paper_ledger_persist_error", "positions": [],
                    "ledger_cash": 555_000.0, "ledger_cash_fill_count": 4,
                    "ledger_cash_as_of": "2026-12-04T01:05:00Z",
                    "ledger_book": {
                        "revision": 5, "event_time": "2026-12-04T01:00:00Z", "binding_id": "rb",
                        "paper_account": None, "account_facts": facts(5, cash=978_000.0, fill_count=1),
                        "refusal": {"code": "paper_ledger_persist_error", "at": "2026-12-04T01:05:00Z"},
                    },
                }
                pending_switch = {
                    "tenant_id": "default", "runtime_id": "rt-switch", "binding_id": "rb2",
                    "positions_source": "ledger_book_unavailable", "positions_status": "unavailable",
                    "positions_unavailable_reason": "ledger_book_awaiting_after_binding_switch", "positions": [],
                    "ledger_cash": 777_000.0, "ledger_cash_fill_count": 1,
                    "ledger_cash_as_of": "2026-12-04T01:00:00Z",
                    rs._BINDING_SWITCH_KEY: {"chain": ["rb"], "heartbeat_ids": ["h1"], "held": {}},
                }
                superseded_old = {
                    "tenant_id": "default", "runtime_id": "rt-old", "binding_id": "rb",
                    "positions_source": "ledger_book", "positions_status": "known", "positions": [],
                    "ledger_cash": 888_000.0, "ledger_cash_fill_count": 1,
                    "ledger_cash_as_of": "2026-12-04T01:00:00Z",
                    "ledger_book": {
                        "revision": 5, "event_time": "2026-12-04T01:00:00Z", "binding_id": "rb",
                        "paper_account": None, "account_facts": facts(5, cash=978_000.0, fill_count=1, lineage=("rb",)),
                        "refusal": None,
                    },
                }
                newer = {
                    "tenant_id": "default", "runtime_id": "rt-new", "binding_id": "rb2",
                    "positions_source": "ledger_book", "positions_status": "known", "positions": [],
                    "ledger_cash": 1.0, "ledger_cash_fill_count": 0,
                    "ledger_cash_as_of": "2026-12-04T01:00:00Z",
                    "ledger_book": {
                        "revision": 6, "event_time": "2026-12-04T02:00:00Z", "binding_id": "rb2",
                        "paper_account": None,
                        "account_facts": facts(6, cash=990_000.0, fill_count=2, lineage=("rb", "rb2")),
                        "refusal": None,
                    },
                }
                summaries = [no_book, refused, pending_switch, superseded_old, newer]
                if form == "full":
                    self._write_persisted(path, summaries)
                    raw_before = path.read_bytes()
                    store = RuntimeSummaryProjectionStore(path)
                    self.assertEqual((store._full_persist_count, store._delta_persist_count), (0, 0))
                    self.assertEqual(path.read_bytes(), raw_before)
                else:
                    self._write_persisted(
                        path,
                        summaries[:-1],
                        delta_records=[{"op": "set", "key": self._summary_key(newer), "summary": newer}],
                    )
                    store = RuntimeSummaryProjectionStore(path)
                    self.assertEqual((store._full_persist_count, store._delta_persist_count), (1, 0))

                got_nobook = store.get("rt-nobook", tenant_id="default")
                self.assertEqual((got_nobook["positions_source"], got_nobook["positions_unavailable_reason"]),
                                 ("ledger_book_unavailable", "ledger_book_missing"))
                self.assertNotIn("ledger_cash", got_nobook)
                got_refused = store.get("rt-refused", tenant_id="default")
                self.assertEqual((got_refused["positions_status"], got_refused["positions_unavailable_reason"],
                                  got_refused["ledger_cash"]), ("unavailable", "paper_ledger_persist_error", 555_000.0))
                got_switch = store.get("rt-switch", tenant_id="default")
                self.assertNotIn("ledger_cash", got_switch)
                self.assertNotIn("ledger_cash_fill_count", got_switch)
                self.assertNotIn("ledger_cash_as_of", got_switch)
                got_old = store.get("rt-old", tenant_id="default")
                self.assertEqual(got_old["ledger_cash"], 888_000.0)
                got_new = store.get("rt-new", tenant_id="default")
                self.assertEqual((got_new["ledger_cash"], got_new["ledger_cash_fill_count"],
                                  got_new["ledger_cash_as_of"]), (990_000.0, 2, "2026-12-04T02:00:00Z"))

    def _event_after_upgrade(self, summary, *, event_type, account_facts=None):
        metadata = {"runtime_package": "paper_execution_runtime", "state_digest": "d-after-upgrade",
                    "member_virtual_books": []}
        if account_facts is not None:
            metadata["account_facts"] = account_facts
        return {
            "event_id": "ev-after-upgrade", "event_type": event_type, "created_at": "2026-12-09T23:06:00Z",
            "tenant_id": summary["tenant_id"], "runtime_id": summary["runtime_id"],
            "capital_pool_id": summary["capital_pool_id"], "binding_id": "new", "deployment_stage": "paper",
            "environment": "paper", "metrics": {"state_snapshot": 1}, "metadata": metadata,
        }

    def test_zero_write_load_normalization_is_persisted_on_next_delta_patch(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            _, _, _, settled_stale_summary, settled_book, settled_at = self._settled_stock_future_case(tmp_dir)
            path = Path(tmp_dir) / "summaries.json"
            self._write_persisted(path, [settled_stale_summary])
            store = RuntimeSummaryProjectionStore(path)
            self.assertEqual((store._full_persist_count, store._delta_persist_count), (0, 0))
            # A later liveness patch must still carry the normalized cash keys into the delta journal.
            store.project_event(self._event_after_upgrade(settled_stale_summary, event_type="heartbeat"))
            reloaded = RuntimeSummaryProjectionStore(path)
            got = reloaded.get(settled_stale_summary["runtime_id"], tenant_id=settled_stale_summary["tenant_id"])
            self.assertAlmostEqual(got["ledger_cash"], settled_book["cash"], places=6)
            self.assertEqual(got["ledger_cash_fill_count"], 1)
            self.assertEqual(got["ledger_cash_as_of"], settled_at)

    def test_a_refusal_patch_after_upgrade_persists_that_no_cash_is_served(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            _, _, _, settled_stale_summary, _, _ = self._settled_stock_future_case(tmp_dir)
            path = Path(tmp_dir) / "summaries.json"
            self._write_persisted(path, [settled_stale_summary])
            store = RuntimeSummaryProjectionStore(path)
            out = store.project_event(self._event_after_upgrade(
                settled_stale_summary, event_type="runtime_state_snapshot",
                account_facts=refusal("paper_ledger_persist_error")))
            self.assertEqual((out["positions_unavailable_reason"], "ledger_cash" in out),
                             ("paper_ledger_persist_error", False))
            reloaded = RuntimeSummaryProjectionStore(path)
            got = reloaded.get(settled_stale_summary["runtime_id"], tenant_id=settled_stale_summary["tenant_id"])
            self.assertEqual((got["positions_unavailable_reason"], got["positions"], got["position_count"]),
                             ("paper_ledger_persist_error", [], None))
            for key in ("ledger_cash", "ledger_cash_fill_count", "ledger_cash_as_of"):
                self.assertNotIn(key, got)


RETIRED_KEYS = tuple(rs._RETIRED_STATE_KEYS)


def _previous_release_summary(feed):
    """A summary as the previous release stored it: no book, the second book (recompute) and its mark served."""
    summary = _clone(feed.summary)
    for key in ("_counted_fill_ids", "_counted_fill_through", "_counted_fill_ahead", rs._COUNTED_FILL_TOTAL_KEY):
        summary.pop(key, None)
    row = {"symbol": "2330.TW", "quantity": 15.0, "average_price": 2143.333333, "costs": 45.0,
           "gross_realized_pnl": 0.0, "realized_pnl": -45.0, "mark_price": 2150.0, "market_value": 32250.0,
           "unrealized_pnl": 100.0, "currency": "TWD", "broker_id": "paper-broker"}
    summary.update({
        "positions_source": "recompute", "positions": [row], "position_count": 1,
        "positions_by_underlying": {"2330.TW": {"net_delta_units": 15.0}},
        "ledger_cash": 967_000.0, "ledger_cash_fill_count": 2, "ledger_cash_as_of": "2026-12-04T01:00:02Z",
        "executed_trade_count": 3, "total_trades": 3, "ledger_fill_count": 2,
        "_marks_by_symbol": {"2330.TW": {"price": 2150.0, "as_of": "2026-12-04T00:59:00Z",
                                         "source_ref": "quote:1", "binding_id": "rb"}},
        "_positions_by_symbol": {"2330.TW": 15.0},
        "_cost_by_symbol": {"2330.TW": {"average_price": 2143.333333, "realized_pnl": 0.0, "costs": 45.0}},
        "_cost_applied_fill_count": 2, "_cost_pending_fills": {"4": {"symbol": "2330.TW"}},
        "_cost_withheld": False,
        "_book_fill_log": [{"event_id": "fill-1", "symbol": "2330.TW", "quantity": 10.0},
                           {"event_id": "fill-2", "symbol": "2330.TW", "quantity": 5.0}],
        "_book_fill_log_complete": True, "_corporate_action_log": [], "_futures_settlement_log": [],
        "_applied_corporate_action_ids": [], "_corporate_action_order_error": None,
        "_paper_account_recovery_error": "paper_account_history_page_timeout",
        "_paper_account_recovery_error_class": "TimeoutError",
        "_paper_account_replayed_event_ids": ["fill-1", "fill-2"], "_paper_account_fill_watermark": 2,
        "_paper_account_pending_fill_counts": {}, "_paper_account": {"tenant_id": "default"},
        "_paper_account_lineage": ["rb"],
    })
    summary.pop("ledger_book", None)
    return summary


class RetiredStateOnLoad(unittest.TestCase):
    """A state file of the previous release: the second book is dropped once and no old row or mark is served."""

    def _file(self, tmp_dir, summary):
        path = Path(tmp_dir) / "summaries.json"
        LoadedBookCashNormalization._write_persisted(path, [summary])
        return path

    def _previous(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0, event_id="fill-1")
        feed.fill(2, 5.0, 2150.0, event_id="fill-2")
        feed.heartbeat()
        return _previous_release_summary(feed)

    def test_retired_summary_without_a_book_is_unavailable_and_serves_no_old_mark(self):
        summary = self._previous()
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = self._file(tmp_dir, summary)
            store = RuntimeSummaryProjectionStore(path)
            late = rs._parse_rfc3339("2026-12-20T00:00:00Z")  # the last event is days old
            for got in (store.get("rt", tenant_id="default"), store.get("rt", tenant_id="default", now=late),
                        store.list(tenant_id="default")[0], store.list(tenant_id="default", now=late)[0]):
                self.assertEqual((got["positions_source"], got["positions_status"],
                                  got["positions_unavailable_reason"]),
                                 ("ledger_book_unavailable", "unavailable", "ledger_book_missing"))
                self.assertEqual((got["positions"], got["position_count"]), ([], None))
                self.assertNotIn("positions_by_underlying", got)
                self.assertNotIn("mark_price", json.dumps(got["positions"]))
                self.assertNotIn("ledger_book", got)
                self.assertNotIn("paper_account_lineage_binding_ids", got)
                for key in RETIRED_KEYS:
                    self.assertNotIn(key, got)
                self.assertEqual(got["executed_trade_count"], 3)  # the fills' own counters are kept

    
    def test_retired_summary_without_a_book_serves_no_cash_of_the_second_book(self):  # no-book summary
        summary = self._previous()
        with tempfile.TemporaryDirectory() as tmp_dir:
            store = RuntimeSummaryProjectionStore(self._file(tmp_dir, summary))
        got = store.get("rt", tenant_id="default")
        for key in ("ledger_cash", "ledger_cash_fill_count", "ledger_cash_as_of"):
            self.assertNotIn(key, got)  # no book: the cash is absent, never the retired recompute's number

    def test_loading_drops_the_retired_keys_once_and_the_next_full_persist_writes_a_file_without_them(self):
        summary = self._previous()
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = self._file(tmp_dir, summary)
            raw_before = path.read_text(encoding="utf-8")
            self.assertTrue(all(f'"{key}"' in raw_before for key in RETIRED_KEYS if key in summary))
            store = RuntimeSummaryProjectionStore(path)
            self.assertEqual((store._full_persist_count, store._delta_persist_count), (0, 0))
            self.assertEqual(path.read_text(encoding="utf-8"), raw_before)  # loading writes nothing
            self.assertTrue(store._dirty_since_full_persist)
            kept = store._summaries[next(iter(store._summaries))]
            for key in RETIRED_KEYS:
                self.assertNotIn(key, kept)
            store.close()  # the full persist
            raw_after = path.read_text(encoding="utf-8")
            for key in RETIRED_KEYS:
                self.assertNotIn(f'"{key}"', raw_after)
            written = json.loads(raw_after)[next(iter(json.loads(raw_after)))]
            self.assertEqual((written["positions_source"], written["positions_unavailable_reason"], written["positions"]),
                             ("ledger_book_unavailable", "ledger_book_missing", []))
            # a second start of the rewritten file drops nothing more and changes nothing
            again = RuntimeSummaryProjectionStore(path)
            self.assertFalse(again._dirty_since_full_persist)
            self.assertEqual(again.get("rt", tenant_id="default"), store.get("rt", tenant_id="default"))

    def test_loaded_with_a_delta_journal_the_retired_keys_are_dropped_too(self):
        summary = self._previous()
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = self._file(tmp_dir, summary)
            key = LoadedBookCashNormalization._summary_key(summary)
            path.with_name(f"{path.name}.delta.jsonl").write_text(json.dumps(
                {"op": "patch", "key": key, "set": {"_cost_applied_fill_count": 2, "executed_trade_count": 3,
                                                    "_paper_account_recovery_error": "x"}},
                separators=(",", ":")) + "\n", encoding="utf-8")
            store = RuntimeSummaryProjectionStore(path)
            got = store.get("rt", tenant_id="default")
            self.assertEqual(got["positions_unavailable_reason"], "ledger_book_missing")
            for retired in RETIRED_KEYS:
                self.assertNotIn(retired, got)
            self.assertNotIn("_cost_applied_fill_count", path.read_text(encoding="utf-8"))

    def test_a_summary_that_predates_the_identity_list_is_seeded_once_from_the_retired_fill_state(self):
        summary = self._previous()
        # fill 4 was applied ahead of fill 3 (the retired pending map); 1 and 2 are in the retired fill log
        summary["_cost_pending_fills"] = {"4": {"symbol": "2330.TW", "quantity": 1.0}}
        with tempfile.TemporaryDirectory() as tmp_dir:
            store = RuntimeSummaryProjectionStore(self._file(tmp_dir, summary))
        feed = Feed()
        feed.store = store
        kept = feed.summary
        self.assertEqual((kept["_counted_fill_ids"], kept["_counted_fill_through"]), (["fill-1", "fill-2"], 2))
        self.assertEqual(int(kept["_counted_fill_ahead"], 16), 0b10)
        # redeliveries by event id or by ledger sequence count nothing, for the fills before and the one ahead
        for lfc, event_id in ((2, "fill-2"), (1, "again-1"), (4, "again-4"), (2, "again-2")):
            out = feed.fill(lfc, 5.0, 2150.0, event_id=event_id)
            self.assertEqual((out["executed_trade_count"], out["total_trades"]), (3, 3), (lfc, event_id))
        out = feed.fill(3, 1.0, 2160.0, event_id="fill-3")  # the unseen one counts once, and closes the gap
        self.assertEqual((out["executed_trade_count"], out["total_trades"]), (4, 4))
        self.assertEqual((out["_counted_fill_through"], out["_counted_fill_ahead"]), (4, "0"))
        out = feed.fill(3, 1.0, 2160.0, event_id="fill-3-again")
        self.assertEqual(out["executed_trade_count"], 4)

    def test_a_summary_without_the_fill_log_is_seeded_from_the_applied_fill_count(self):
        summary = self._previous()
        summary.pop("_book_fill_log")
        summary["_cost_pending_fills"] = {}
        with tempfile.TemporaryDirectory() as tmp_dir:
            store = RuntimeSummaryProjectionStore(self._file(tmp_dir, summary))
        feed = Feed()
        feed.store = store
        out = feed.fill(2, 5.0, 2150.0, event_id="unseen-id-of-fill-2")  # counted by its sequence only
        self.assertEqual(out["executed_trade_count"], 3)
        out = feed.fill(3, 1.0, 2160.0, event_id="fill-3")
        self.assertEqual(out["executed_trade_count"], 4)


class StartWithoutStoredState(unittest.TestCase):
    """A telemetry start with no state file: nothing is served until the runtime publishes a book."""

    UNAVAILABLE = ("ledger_book_unavailable", "unavailable", [], None, "ledger_book_missing")

    def served(self, out):
        return (out["positions_source"], out["positions_status"], out["positions"], out["position_count"],
                out["positions_unavailable_reason"])

    def test_everything_reads_unavailable_until_the_first_book_and_the_book_then_decides(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0, cash=978_000.0)
        out = feed.heartbeat()
        self.assertEqual(self.served(out), self.UNAVAILABLE)
        for key in ("ledger_book", "ledger_cash", "ledger_cash_fill_count", "ledger_cash_as_of",
                    "paper_account_lineage_binding_ids", "positions_by_underlying"):
            self.assertNotIn(key, out)
        feed.fill(2, 5.0, 2150.0)
        out = feed.valuation([{"symbol": "2330.TW", "instrument_id": "eq:2330", "kind": "cash_share"}])
        self.assertEqual(self.served(out), self.UNAVAILABLE)  # a valuation never makes a position
        # the book covers 7 fills of which this telemetry saw 2: it was started late
        book = facts(7, fill_count=7, cash=912_345.5, rows=(ROW_2330,))
        out = feed.snapshot(book)
        self.assertEqual(out["positions_source"], "ledger_book")
        self.assertEqual([(r["symbol"], r["quantity"], r["average_price"], r["costs"]) for r in out["positions"]],
                         [("2330.TW", 10.0, 2140.0, 30.495)])
        self.assertEqual((out["position_count"], out["ledger_cash"], out["ledger_cash_fill_count"]), (1, 912_345.5, 7))
        self.assertEqual(out["ledger_book"]["account_facts"]["fill_count"], 7)
        # the counters are never below the book's own fill count
        self.assertEqual((out["executed_trade_count"], out["total_trades"], out["ledger_fill_count"]), (7, 7, 7))
        self.assertEqual(out["last_fill"]["quantity"], 5.0)

    def test_the_first_book_below_the_fills_counted_does_not_lower_the_counters(self):
        feed = Feed()
        for n in (1, 2, 3):
            feed.fill(n, 1.0, 2140.0)
        out = feed.snapshot(facts(5, fill_count=2))  # the book's fill_count is behind: the event arrived first
        self.assertEqual((out["executed_trade_count"], out["total_trades"]), (3, 3))
        self.assertEqual(out["ledger_cash_fill_count"], 2)  # the cash stamp is the book's own
        out = feed.snapshot(facts(6, fill_count=3))
        self.assertEqual((out["executed_trade_count"], out["total_trades"], out["ledger_cash_fill_count"]), (3, 3, 3))

    def test_a_first_refusal_is_served_as_the_reason_and_the_first_book_replaces_it(self):
        feed = Feed()
        feed.fill(1, 10.0, 2140.0)
        out = feed.snapshot(refusal("paper_ledger_load_error"))
        self.assertEqual(self.served(out), ("ledger_book_unavailable", "unavailable", [], None,
                                            "paper_ledger_load_error"))
        self.assertEqual((out["ledger_book"]["revision"], out["ledger_book"]["account_facts"]), (None, {}))
        out = feed.snapshot(facts(5))
        self.assertEqual((out["positions_source"], out["position_count"], out["ledger_book"]["refusal"]),
                         ("ledger_book", 1, None))


def _clone(value):
    import copy
    return copy.deepcopy(value)


if __name__ == "__main__":
    unittest.main()
