"""Tests for telemetry-owned runtime status projection."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore, _store_ledger_book


class TestPaperAccountSummaryCarry(unittest.TestCase):
    """Binding replacement of a paper account: the proof of continuity is the incoming ledger book's lineage.

    Books are the real ones: PaperExecutionAlgorithm replays the account fills and publishes the book the
    runtime sends in ``account_facts`` (ledger_book_from_state). Telemetry no longer recovers a book from
    event history.
    """

    def setUp(self):
        from services.execution.lean_runtime.test_paper_runtime import PaperAccountCarryTest
        self.fixture = PaperAccountCarryTest
        self.bindings = self.fixture.bindings()
        self.rows = [self.fixture.fill("buy", "old", 1, 6, 100, 1)]
        self.rows[0]["metadata"].update(ledger_initial_cash=100000, fee=1, tax=0)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._built = 0

    def real_book(self, events=None, bindings=None, *, revision=None):
        """The book the runtime publishes for ``events`` replayed over ``bindings`` (the active one last)."""
        from services.execution.lean_runtime.paper_runtime import PaperExecutionAlgorithm
        bindings = bindings or self.bindings
        self._built += 1
        algo = PaperExecutionAlgorithm(state_path=str(Path(self._tmp.name) / f"book-{self._built}.json"))
        history = {"complete": True, "events": list(events or self.rows), "initial_cash": 100000}
        self.assertTrue(algo.BindPerformanceAccount(bindings[-1], bindings, history=history),
                        algo.performance_ledger()["state_binding_error"])
        book = algo.published_ledger_book()
        return {**book, "ledger_revision": 100 + self._built}

    def facts_for(self, binding):
        if binding == "old":
            return self.real_book(self.rows, self.bindings[:1])
        return self.real_book(self.rows, self.bindings)

    def heartbeat(self, binding="new", facts="book"):
        event = dict(self.rows[0], event_id="heartbeat-" + binding, event_type="heartbeat",
                     binding_id=binding, created_at="2026-12-02T10:00:00Z", metrics={"heartbeat": 1})
        event["metadata"] = {}
        if facts == "book":
            facts = self.facts_for(binding)
        if facts is not None:
            event["metadata"]["account_facts"] = facts
        return event

    def series_store(self, path=None):
        store = RuntimeSummaryProjectionStore(path)
        store.project_event(self.rows[0])
        for status in ("marks_unavailable", "invalid_ledger"):
            event = self.heartbeat("old")
            event["event_id"] = status
            event["metadata"]["performance_telemetry"] = {
                "status": status, "attempted_at": event["created_at"]}
            store.project_event(event)
        return store

    def test_verified_forward_keeps_original_series_and_publishes_lineage_on_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.json"
            store = self.series_store(path)
            before = store.get(self.rows[0]["runtime_id"], tenant_id=self.rows[0]["tenant_id"])
            summary = store.project_event(self.heartbeat())
            self.assertEqual(summary["paper_account_lineage_binding_ids"], ["old", "new"])
            for key in ("quarter_equity_observations", "order_execution_observations"):
                self.assertTrue(before[key])
                self.assertEqual(summary[key], before[key])
            self.assertEqual([row["reason"] for row in summary["quarter_equity_observations"]],
                             ["marks_unavailable", "invalid_ledger"])
            # Latest scalars remain scoped to the successor, even with old facts.
            self.assertIsNone(summary["fill_rate"])
            self.assertNotIn("pnl", summary)
            self.assertNotIn("drawdown", summary)
            new_order = self.heartbeat()
            new_order.update(event_type="order_rejection", event_id="new-order",
                             metrics={"order_quantity": 4})
            summary = store.project_event(new_order)
            self.assertEqual(summary["fill_rate_details"]["denominator"], 4)
            self.assertEqual(summary["order_execution_observations"][:-1], before["order_execution_observations"])
            unknown = self.heartbeat()
            unknown["metadata"]["performance_telemetry"] = {
                "status": "marks_unavailable", "attempted_at": unknown["created_at"]}
            summary = store.project_event(unknown)
            self.assertEqual(summary["quarter_equity_observations"][:-1], before["quarter_equity_observations"])
            self.assertEqual(summary["quarter_equity_observations"][-1]["binding_id"], "new")
            restarted = RuntimeSummaryProjectionStore(path)
            after = restarted.project_event(self.heartbeat())
            for key in ("quarter_equity_observations", "order_execution_observations",
                        "paper_account_lineage_binding_ids"):
                self.assertEqual(after[key], summary[key])
            # A rejected predecessor reclaim cannot erase the accepted carry.
            late = restarted.project_event(self.heartbeat("old"))
            self.assertEqual(late["binding_id"], "new")
            self.assertEqual(late["paper_account_lineage_binding_ids"], ["old", "new"])

    def test_unverified_forward_and_missing_book_clear_series_and_public_lineage(self):
        # "unverified": the replacement's book does not name the previous binding. "no_book": the replacement
        # event carries no book (the old recovery that could prove it is deleted), so the old book stays
        # pending and nothing of it is shown.
        for failure in ("unverified", "no_book"):
            with self.subTest(failure=failure):
                store = self.series_store()
                # Simulate an earlier carry field: an unverified replacement
                # must remove it along with the historical series.
                current = next(iter(store._summaries.values()))
                current["paper_account_lineage_binding_ids"] = ["ancestor", "old"]
                if failure == "unverified":
                    facts = {**self.facts_for("new"), "binding_lineage": ["new"]}
                else:
                    facts = None
                event = self.heartbeat(facts=facts)
                event["metadata"]["runtime_binding_effective_at"] = event["created_at"]
                summary = store.project_event(event)
                self.assertEqual(summary["binding_id"], "new")
                for key in ("quarter_equity_observations", "order_execution_observations"):
                    self.assertFalse(summary.get(key), key)
                if failure == "unverified":
                    # Only the new binding's own lineage is public, never the ancestors of the old one.
                    self.assertEqual(summary["paper_account_lineage_binding_ids"], ["new"])
                else:
                    self.assertNotIn("paper_account_lineage_binding_ids", summary)
                    self.assertEqual(summary["positions"], [])
                    self.assertEqual(summary["positions_unavailable_reason"],
                                     "ledger_book_awaiting_after_binding_switch")

    def test_verified_forward_drops_foreign_binding_samples_only(self):
        store = self.series_store()
        current = next(iter(store._summaries.values()))
        for key in ("quarter_equity_observations", "order_execution_observations"):
            current[key].append({**current[key][0], "binding_id": "foreign"})
        summary = store.project_event(self.heartbeat())
        for key in ("quarter_equity_observations", "order_execution_observations"):
            self.assertTrue(summary[key])
            self.assertEqual({row["binding_id"] for row in summary[key]}, {"old"})

    def test_carried_series_trim_previous_quarter_boundary_and_delayed_replay(self):
        store = self.series_store()
        current = next(iter(store._summaries.values()))
        times = ["2026-06-30T23:59:59Z", "2026-07-01T00:00:00Z",
                 "2026-10-01T00:00:00Z", "2026-12-02T09:59:59Z"]
        expected = {}
        for key in ("quarter_equity_observations", "order_execution_observations"):
            current[key] = [{**current[key][0], "as_of": at, "event_id": at} for at in times]
            expected[key] = current[key][1:]
        summary = store.project_event(self.heartbeat())
        for key, rows in expected.items():
            self.assertEqual(summary[key], rows)
        # Jan 1 moves the lower boundary to Oct 1, including on a heartbeat
        # that appends no fact. Subsequent old deliveries cannot undo pruning.
        event = self.heartbeat()
        event["created_at"] = "2027-01-01T00:00:00Z"
        store.project_event(event)
        delayed = self.heartbeat()
        delayed["metadata"]["performance_telemetry"] = {
            "status": "invalid_ledger", "attempted_at": "2026-07-01T00:00:00Z"}
        summary = store.project_event(delayed)
        for key, rows in expected.items():
            self.assertEqual(summary[key], rows[1:])

    def test_forward_rollover_keeps_account_book_then_sell_closes_long_and_retry_is_idempotent(self):
        from services.execution.lean_runtime.paper_runtime import paper_account_identity
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summaries.json"
            store = RuntimeSummaryProjectionStore(path)
            store.project_event(self.rows[0])
            summary = store.project_event(self.heartbeat())
            self.assertEqual(summary["executed_trade_count"], 1)
            self.assertEqual(summary["total_trades"], 1)
            self.assertEqual(summary["ledger_cash"], 99399)
            self.assertEqual(summary["positions"][0]["quantity"], 6)
            self.assertEqual(summary["positions"][0]["average_price"], 100)
            self.assertEqual(summary["positions"][0]["realized_pnl"], -1)
            self.assertNotIn("mark_price", summary["positions"][0])
            sell = self.fixture.fill("sell", "new", 2, -6, 110, 2)
            sell["metadata"].update(paper_account=paper_account_identity(self.bindings[-1]),
                                   ledger_cash=100057, fee=2, tax=0)
            for event in (sell, sell, dict(sell, event_id="retry-new-id"), self.heartbeat()):
                summary = store.project_event(event)
            # The fill is counted once (event id and ledger fill identity) but moves no position or cash.
            self.assertEqual(summary["executed_trade_count"], 2)
            self.assertEqual(summary["ledger_cash"], 99399)
            self.assertEqual(summary["positions"][0]["quantity"], 6)
            # The runtime's next book carries the sale: flat, cash 100057, realized 60, costs 3.
            self.rows.append(sell)
            closed = self.facts_for("new")
            self.assertEqual((closed["positions"], closed["cash"], closed["realized_pnl"], closed["total_costs"]),
                             ([], 100057, 60, 3))
            summary = store.project_event(self.heartbeat(facts=closed) | {"event_id": "heartbeat-closed"})
            self.assertEqual(summary["executed_trade_count"], 2)
            self.assertEqual(summary["ledger_cash"], 100057)
            self.assertEqual(summary["positions"], [])
            self.assertEqual(summary["position_count"], 0)
            self.assertEqual(summary["positions_source"], "ledger_book")
            store.close()
            restarted = RuntimeSummaryProjectionStore(path)
            summary = restarted.project_event(self.heartbeat(facts=closed) | {"event_id": "heartbeat-closed-2"})
            self.assertEqual(summary["executed_trade_count"], 2)
            self.assertEqual(summary["positions"], [])
            self.assertEqual(summary["ledger_cash"], 100057)
            late = restarted.project_event(dict(self.rows[0], event_id="late-parent"))
            self.assertEqual(late["binding_id"], "new")

    def test_counter_takes_the_book_fill_count_when_a_reset_summary_counted_fewer_fills(self):
        # Converted from the history recovery of an already reset summary: the successor's own fill was
        # counted from its event, the predecessor's is only known through the book's fill_count.
        second = self.fixture.fill("new-buy", "new", 1, 2, 110, 2)
        self.rows.append(second)
        store = RuntimeSummaryProjectionStore()
        store.project_event(second)  # pre-release reset, missing predecessor
        summary = store.project_event(self.heartbeat())
        self.assertEqual(summary["executed_trade_count"], 2)
        self.assertEqual(summary["positions"][0]["quantity"], 8)
        self.assertEqual(summary["positions"][0]["average_price"], 102.5)
        self.assertEqual(summary["ledger_cash"], 99179)
        summary = store.project_event(second)  # legacy retry is recognized by ID
        self.assertEqual(summary["executed_trade_count"], 2)
        self.assertEqual(summary["positions"][0]["quantity"], 8)

    def test_out_of_order_successor_fills_never_move_the_book_and_retries_do_not_inflate(self):
        from services.execution.lean_runtime.paper_runtime import paper_account_identity
        store = RuntimeSummaryProjectionStore()
        store.project_event(self.heartbeat())
        account = paper_account_identity(self.bindings[-1])
        second = self.fixture.fill("fill-2", "new", 2, 2, 110, 2)
        third = self.fixture.fill("fill-3", "new", 3, -1, 120, 3)
        for event in (second, third):
            event["metadata"]["paper_account"] = account
        # Fill 3 before fill 2: no gap is withheld, the served book is still the runtime's published one.
        after_third = store.project_event(third)
        self.assertNotIn("positions_status", after_third)
        self.assertEqual(after_third["positions"][0]["quantity"], 6)
        counted = after_third["executed_trade_count"]
        self.assertEqual(store.project_event(third)["executed_trade_count"], counted)
        after_second = store.project_event(second)
        self.assertEqual(after_second["executed_trade_count"], counted + 1)
        self.assertEqual(after_second["positions"][0]["quantity"], 6)
        self.assertEqual(after_second["ledger_cash"], 99399)
        # Replays by event id or by ledger fill identity never inflate the counter.
        for replay in (second, dict(second, event_id="fill-2-retry"), third):
            self.assertEqual(store.project_event(replay)["executed_trade_count"], counted + 1)
        # The runtime's book after the three fills (6 + 2 - 1) is what the summary then serves.
        self.rows.extend([second, third])
        book = self.facts_for("new")
        self.assertEqual(book["fill_count"], 3)
        fixed = store.project_event(self.heartbeat(facts=book) | {"event_id": "heartbeat-three-fills"})
        self.assertEqual(fixed["positions"][0]["quantity"], 7)
        self.assertEqual(fixed["executed_trade_count"], 3)
        self.assertNotIn("positions_status", fixed)

    def test_refused_books_serve_unavailable_with_the_runtime_code_and_never_a_partial_book(self):
        # Converted from the history recovery refusals (duplicate fills, trailing gap, page limit): the runtime
        # now refuses and publishes the fixed code; telemetry shows no rows, no count, no error class.
        for code in ("paper_account_fill_history_incomplete", "paper_account_committed_fill_sequence_gap",
                     "paper_account_fill_history_unreadable", "paper_account_durable_history_unavailable"):
            with self.subTest(code=code):
                refused = {"initial_cash": None, "cash": None, "fill_count": None, "ledger_revision": None,
                           "realized_pnl": None, "total_costs": None, "positions": None,
                           "binding_lineage": None, "turnover_by_session": None, "unavailable_reason": code}
                store = RuntimeSummaryProjectionStore()
                for _ in range(2):
                    summary = store.project_event(self.heartbeat(facts=refused))
                    self.assertEqual(summary["positions_status"], "unavailable")
                    self.assertEqual(summary["positions_unavailable_reason"], code)
                    self.assertNotIn("positions_unavailable_error_class", summary)
                    self.assertEqual(summary["positions"], [])
                    self.assertIsNone(summary["position_count"])
                    self.assertNotIn("executed_trade_count", summary)
                    self.assertNotIn("ledger_cash", summary)
                # A published book afterwards replaces the refusal.
                summary = store.project_event(self.heartbeat(facts=self.facts_for("new")) | {
                    "event_id": "heartbeat-after-refusal", "created_at": "2026-12-02T10:01:00Z"})
                self.assertNotIn("positions_status", summary)
                self.assertNotIn("positions_unavailable_reason", summary)
                self.assertEqual(summary["positions"][0]["quantity"], 6)
                self.assertEqual(summary["ledger_cash"], 99399)
                self.assertEqual(summary["executed_trade_count"], 1)

    def test_replacement_is_refused_unless_the_incoming_book_lineage_proves_the_previous_binding(self):
        """Refused cases (the summary stays on the previous binding and its book):

        no book in the event; a refusal instead of a book; a lineage without the previous binding or none;
        the previous binding listed after (not before) the new one; the new binding not last; a foreign
        capital pool; a non paper stage. A foreign tenant is another summary and never touches this one.
        """
        import copy
        refusal = {"initial_cash": None, "cash": None, "fill_count": None, "ledger_revision": None,
                   "realized_pnl": None, "total_costs": None, "positions": None, "binding_lineage": None,
                   "turnover_by_session": None, "unavailable_reason": "paper_account_fill_history_incomplete"}

        def with_lineage(lineage):
            facts = self.facts_for("new")
            facts["binding_lineage"] = lineage
            return facts

        cases = {
            "no_book": {"facts": None},
            "refusal_instead_of_book": {"facts": refusal},
            "lineage_without_previous": {"facts": with_lineage(["new"])},
            "lineage_missing": {"facts": with_lineage(None)},
            "previous_listed_after_new": {"facts": with_lineage(["new", "old"])},
            "new_binding_not_last": {"facts": with_lineage(["old", "new", "later"])},
            "unrelated_lineage": {"facts": with_lineage(["other", "new"])},
            "foreign_capital_pool": {"event": {"capital_pool_id": "foreign"}},
            "not_paper_stage": {"event": {"deployment_stage": "live"}},
        }
        for label, case in cases.items():
            with self.subTest(case=label):
                store = self.series_store()
                before = store.get(self.rows[0]["runtime_id"], tenant_id=self.rows[0]["tenant_id"])
                event = self.heartbeat(facts=case["facts"]) if "facts" in case else self.heartbeat()
                event.update(copy.deepcopy(case.get("event", {})))
                summary = store.project_event(event)
                self.assertEqual(summary["binding_id"], "old")
                self.assertEqual(summary["ledger_book"], before["ledger_book"])
                self.assertEqual(summary["positions"], before["positions"])
                self.assertEqual(summary["paper_account_lineage_binding_ids"], ["old"])
                self.assertEqual(summary["quarter_equity_observations"], before["quarter_equity_observations"])
                self.assertNotIn("_retired_binding_ids", summary)
                self.assertEqual(summary["projection_diagnostics"]["binding_rollover_rejection_count"], 1)
        with self.subTest(case="foreign_tenant"):
            store = self.series_store()
            before = store.get(self.rows[0]["runtime_id"], tenant_id=self.rows[0]["tenant_id"])
            event = self.heartbeat()
            event["tenant_id"] = "foreign"
            foreign = store.project_event(event)
            after = store.get(self.rows[0]["runtime_id"], tenant_id=self.rows[0]["tenant_id"])
            self.assertEqual(after, before)
            # The foreign tenant's own summary is a fresh account: nothing of ours is carried into it.
            self.assertFalse(foreign.get("quarter_equity_observations"))
            self.assertFalse(foreign.get("order_execution_observations"))

    def test_replacement_is_accepted_when_the_incoming_book_lineage_contains_the_previous_binding(self):
        """Accepted cases (the ordering rule alone refuses these events, no binding effective time sent):

        the book lineage ends with the new binding and lists the previous one before it, with the same
        tenant and capital pool: directly, or with older ancestors in front.
        """
        for label, lineage in (("direct_parent", ["old", "new"]), ("with_ancestors", ["ancestor", "old", "new"])):
            with self.subTest(case=label):
                store = self.series_store()
                before = store.get(self.rows[0]["runtime_id"], tenant_id=self.rows[0]["tenant_id"])
                facts = self.facts_for("new")
                facts["binding_lineage"] = lineage
                summary = store.project_event(self.heartbeat(facts=facts))
                self.assertEqual(summary["binding_id"], "new")
                self.assertEqual(summary["_retired_binding_ids"], ["old"])
                self.assertEqual(summary["paper_account_lineage_binding_ids"], lineage)
                self.assertEqual(summary["ledger_book"]["binding_id"], "new")
                self.assertEqual(summary["positions"][0]["quantity"], 6)
                self.assertEqual(summary["ledger_cash"], 99399)
                for key in ("quarter_equity_observations", "order_execution_observations"):
                    self.assertEqual(summary[key], before[key])
                self.assertNotIn("projection_diagnostics", summary)
                # The retired predecessor cannot take the summary back, even with its own book.
                late = store.project_event(self.heartbeat("old"))
                self.assertEqual(late["binding_id"], "new")
                self.assertEqual(late["paper_account_lineage_binding_ids"], lineage)

    def test_closed_ancestor_segments_serve_the_runtime_book_cash_holdings_and_counts(self):
        from unittest.mock import Mock
        from services.execution.lean_runtime.paper_runtime import PaperExecutionAlgorithm
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader

        fixtures = self.fixture.hosted_closed_segment_fixtures()
        for runtime_id, case in fixtures.items():
            with self.subTest(runtime_id=runtime_id):
                bindings = case["bindings"]
                rows = list(case["fills"]) + [case["snapshot"]]
                source = Mock()
                source.paper_account_snapshot.side_effect = lambda *_, r=rows: {"complete": True, "events": r}
                history = CanonicalFillHistoryReader(None, source).complete_paper_account_history(
                    bindings[-1], bindings)
                self.assertTrue(history["complete"], history)
                algo = PaperExecutionAlgorithm(state_path=str(Path(self._tmp.name) / f"{runtime_id}.json"))
                self.assertTrue(algo.BindPerformanceAccount(bindings[-1], bindings, history=history),
                                algo.performance_ledger()["state_binding_error"])
                book = algo.published_ledger_book()
                store = RuntimeSummaryProjectionStore()
                active = bindings[-1]
                hb = {
                    "event_id": f"hb-{runtime_id}",
                    "event_type": "heartbeat",
                    "binding_id": active["binding_id"],
                    "tenant_id": "tenant-dev",
                    "runtime_id": runtime_id,
                    "capital_pool_id": active["capital_pool_id"],
                    "deployment_stage": "paper",
                    "created_at": "2026-12-03T08:00:00Z",
                    "metrics": {"heartbeat": 1},
                    "metadata": {"account_facts": book},
                }
                summary = store.project_event(hb)
                self.assertEqual(summary["executed_trade_count"], case["expected_fill_count"])
                self.assertEqual(summary["ledger_fill_count"], case["expected_fill_count"])
                self.assertAlmostEqual(summary["ledger_cash"], case["expected_cash"], places=6)
                self.assertEqual(
                    {p["symbol"]: p["quantity"] for p in summary["positions"]},
                    case["expected_holdings"],
                )
                self.assertNotIn("positions_status", summary)
                facts = summary["ledger_book"]["account_facts"]
                self.assertAlmostEqual(facts["total_costs"], case["expected_total_costs"], places=6)
                self.assertAlmostEqual(facts["realized_pnl"], case["expected_realized_pnl"], places=6)
                self.assertEqual(summary["paper_account_lineage_binding_ids"], [b["binding_id"] for b in bindings])

    def test_closed_ancestor_segment_known_cost_agrees_with_runtime_ledger(self):
        import copy
        from unittest.mock import Mock
        from services.execution.lean_runtime.paper_runtime import (
            PaperExecutionAlgorithm, paper_account_identity,
        )
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader

        qh = self.fixture.hosted_closed_segment_fixtures()["rt-ad81501b"]
        bindings = copy.deepcopy(qh["bindings"])
        fills = copy.deepcopy(qh["fills"])
        snap = copy.deepcopy(qh["snapshot"])
        for i in range(4):
            fills[i]["metadata"]["fee"] = 0.0
            fills[i]["metadata"]["tax"] = 0.0
            fills[i]["metadata"]["ledger_cash"] -= 7.0
        fills[0]["metadata"]["fee"] = 7.0
        del fills[1]["metadata"]["fee"]
        del fills[1]["metadata"]["tax"]
        snap["metrics"]["cash"] -= 7.0
        snap["metrics"]["pnl"] -= 7.0
        rows = list(fills) + [snap]

        source = Mock()
        source.paper_account_snapshot.side_effect = lambda *_: {"complete": True, "events": rows}
        reader = CanonicalFillHistoryReader(None, source)
        history = reader.complete_paper_account_history(bindings[-1], bindings)
        self.assertTrue(history["complete"], history)
        replay = PaperExecutionAlgorithm._replay_account_fills(
            paper_account_identity(bindings[-1]),
            history["binding_lineage"],
            history["events"],
            history["initial_cash"],
            pnl_snapshots=history.get("pnl_snapshots"),
        )
        algo = PaperExecutionAlgorithm(state_path=str(Path(self._tmp.name) / "known-cost.json"))
        self.assertTrue(algo.BindPerformanceAccount(bindings[-1], bindings, history=history),
                        algo.performance_ledger()["state_binding_error"])
        store = RuntimeSummaryProjectionStore()
        active = bindings[-1]
        summary = store.project_event({
            "event_id": "hb-known-cost",
            "event_type": "heartbeat",
            "binding_id": active["binding_id"],
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-ad81501b",
            "capital_pool_id": active["capital_pool_id"],
            "deployment_stage": "paper",
            "created_at": "2026-12-03T08:00:00Z",
            "metrics": {"heartbeat": 1},
            "metadata": {"account_facts": algo.published_ledger_book()},
        })
        facts = summary["ledger_book"]["account_facts"]
        self.assertAlmostEqual(summary["ledger_cash"], 88667.09, places=6)
        self.assertAlmostEqual(facts["total_costs"], 84.91, places=6)
        self.assertAlmostEqual(facts["realized_pnl"], 1730.0, places=6)
        self.assertAlmostEqual(replay._total_costs, facts["total_costs"], places=6)
        self.assertAlmostEqual(replay._realized_pnl, facts["realized_pnl"], places=6)
        self.assertAlmostEqual(replay._cash, summary["ledger_cash"], places=6)

    def test_closed_ancestor_segment_mismatch_serves_the_runtime_refusal_not_positions(self):
        # The history misses the closed segment's snapshot: the runtime refuses the account and publishes the
        # fixed code. Telemetry no longer recomputes (or guesses) a book from the same fills.
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader
        from unittest.mock import Mock

        qh = self.fixture.hosted_closed_segment_fixtures()["rt-ad81501b"]
        bindings = qh["bindings"]
        source = Mock()
        source.paper_account_snapshot.side_effect = lambda *_: {"complete": True, "events": list(qh["fills"])}
        history = CanonicalFillHistoryReader(None, source).complete_paper_account_history(bindings[-1], bindings)
        self.assertFalse(history["complete"])
        code = history["reason"]
        self.assertEqual(code, "paper_account_closed_segment_snapshot_missing")
        refusal = {"initial_cash": None, "cash": None, "fill_count": None, "ledger_revision": None,
                   "realized_pnl": None, "total_costs": None, "positions": None, "binding_lineage": None,
                   "turnover_by_session": None, "unavailable_reason": code}
        store = RuntimeSummaryProjectionStore()
        active = bindings[-1]
        summary = store.project_event({
            "event_id": "hb-missing-snap",
            "event_type": "heartbeat",
            "binding_id": active["binding_id"],
            "tenant_id": "tenant-dev",
            "runtime_id": "rt-ad81501b",
            "capital_pool_id": active["capital_pool_id"],
            "deployment_stage": "paper",
            "created_at": "2026-12-03T08:00:00Z",
            "metrics": {"heartbeat": 1},
            "metadata": {"account_facts": refusal},
        })
        self.assertEqual(summary["positions_status"], "unavailable")
        self.assertEqual(summary["positions_unavailable_reason"], "paper_account_closed_segment_snapshot_missing")
        self.assertNotIn("positions_unavailable_error_class", summary)
        self.assertEqual(summary["positions"], [])

    def test_refusal_reasons_carry_no_error_class_and_a_complete_book_has_no_unavailable_fields(self):
        # Converted from the history-read failure reasons: the runtime's fixed codes are shown unchanged.
        for expected_reason in ("paper_account_durable_history_unavailable", "paper_account_history_deadline",
                                "paper_account_fill_history_unreadable", "paper_account_history_page_limit"):
            with self.subTest(expected_reason=expected_reason):
                refusal = {"initial_cash": None, "cash": None, "fill_count": None, "ledger_revision": None,
                           "realized_pnl": None, "total_costs": None, "positions": None,
                           "binding_lineage": None, "turnover_by_session": None,
                           "unavailable_reason": expected_reason}
                store = RuntimeSummaryProjectionStore()
                summary = store.project_event(self.heartbeat(facts=refusal))
                self.assertEqual(summary["positions_status"], "unavailable")
                self.assertEqual(summary["positions_unavailable_reason"], expected_reason)
                self.assertNotIn("positions_unavailable_error_class", summary)
                fetched = store.get(summary["runtime_id"], tenant_id=summary["tenant_id"])
                self.assertEqual(fetched["positions_unavailable_reason"], expected_reason)
                self.assertNotIn("positions_unavailable_error_class", fetched)

        # A complete book has no unavailable fields and matches the exact rebuilt book.
        store = RuntimeSummaryProjectionStore()
        summary = store.project_event(self.heartbeat())
        self.assertNotIn("positions_status", summary)
        self.assertNotIn("positions_unavailable_reason", summary)
        self.assertNotIn("positions_unavailable_error_class", summary)
        self.assertEqual(summary["executed_trade_count"], 1)
        self.assertEqual(summary["positions"][0]["quantity"], 6)
        self.assertEqual(summary["ledger_cash"], 99399)


def _quarter_valuation_event(at, equity, *, runtime_id="return-runtime-0", started_at="2026-10-01T00:00:00Z", fills=1):
    event = _event("pnl_snapshot", created_at=at)
    event.update(runtime_id=runtime_id, event_id=f"valuation-{at}-{equity}", pnl_as_of=at)
    event["metrics"] = {
        "pnl": equity - 1000.0, "portfolio_value": equity, "initial_cash": 1000.0,
        "cash": 0.0, "pnl_period_start_at": started_at, "pnl_currency": "TWD",
        "valuation_mark_count": 1, "fill_count": fills,
    }
    event["metadata"].update({
        "valuation_method": "fill_cash_ledger_mark_to_market", "valuation_as_of": at,
        "mark_refs": [{"symbol": "TEST.US", "price": equity, "as_of": at,
                       "source_ref": "local-owner-test-quote"}],
    })
    return event


def test_quarter_equity_history_survives_replay_out_of_order_and_restart(tmp_path):
    path = str(tmp_path / "quarter.json")
    store = RuntimeSummaryProjectionStore(path=path)
    last = _quarter_valuation_event("2026-12-15T00:00:00Z", 1200.0)
    store.project_event(last)
    decline = _quarter_valuation_event("2026-11-01T00:00:00Z", 800.0)
    store.project_event(decline)
    store.project_event({**decline, "event_id": "retry-with-new-id"})
    summary = RuntimeSummaryProjectionStore(path=path).get("return-runtime-0")
    assert summary["pnl"] == 200.0
    assert [p["equity"] for p in summary["quarter_equity_observations"]] == [800.0, 1200.0]
    assert [p["event_id"] for p in summary["quarter_equity_observations"]] == [decline["event_id"], last["event_id"]]


def test_quarter_equity_keeps_conflicts_and_missing_mark_attempts(tmp_path):
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "quarter.json"))
    event = _quarter_valuation_event("2026-11-01T00:00:00Z", 800.0)
    store.project_event(event)
    store.project_event(_quarter_valuation_event("2026-11-01T00:00:00Z", 850.0))
    heartbeat = _event(created_at="2026-11-02T00:00:00Z")
    heartbeat["runtime_id"] = "return-runtime-0"
    heartbeat["metadata"]["performance_telemetry"] = {"status": "marks_unavailable", "attempted_at": heartbeat["created_at"]}
    summary = store.project_event(heartbeat)
    assert len(summary["quarter_equity_observations"]) == 3
    assert summary["quarter_equity_observations"][-1]["reason"] == "marks_unavailable"


def test_quarter_equity_history_is_scoped_to_tenant_and_binding(tmp_path):
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "quarter.json"))
    first = _quarter_valuation_event("2026-11-01T00:00:00Z", 800.0)
    first["tenant_id"] = "tenant-a"
    first["metadata"]["runtime_binding_effective_at"] = "2026-10-01T00:00:00Z"
    store.project_event(first)
    other_tenant = _quarter_valuation_event("2026-11-01T00:00:00Z", 900.0)
    other_tenant["tenant_id"] = "tenant-b"
    store.project_event(other_tenant)
    assert store.get("return-runtime-0", tenant_id="tenant-a")["quarter_equity_observations"][0]["equity"] == 800.0
    assert store.get("return-runtime-0", tenant_id="tenant-b")["quarter_equity_observations"][0]["equity"] == 900.0
    newer = _quarter_valuation_event("2026-12-01T00:00:00Z", 1100.0)
    newer.update(tenant_id="tenant-a", binding_id="new-binding")
    newer["metadata"]["runtime_binding_effective_at"] = "2026-12-01T00:00:00Z"
    summary = store.project_event(newer)
    assert len(summary["quarter_equity_observations"]) == 1
    assert summary["quarter_equity_observations"][0]["binding_id"] == "new-binding"


def _event(event_type: str = "heartbeat", *, created_at: str = "2026-05-01T00:00:00Z", stage: str = "paper"):
    return {
        "event_id": f"evt-{stage}-{event_type}",
        "event_type": event_type,
        "created_at": created_at,
        "deployment_stage": stage,
        "environment": stage,
        "binding_id": f"rtb-{stage}-001",
        "runtime_id": f"rt-{stage}-001",
        "capital_pool_id": f"pool-{stage}-001",
        "artifact_id": f"artifact-{stage}-001",
        "artifact_version": "1.0.0",
        "plan_id": f"plan-{stage}-001",
        "persona_capital_binding_id": f"pcb-{stage}-001",
        "target": {"strategy_id": f"strategy-{stage}-001"},
        "metrics": {"heartbeat": 1} if event_type == "heartbeat" else {"action": event_type},
        "metadata": {
            "engine_bridge_repo": "ajoe734/pantheon-lean.git",
            "engine_bridge_path": "pantheon/lean",
            "engine_bridge_commit": "abc1234",
            "runtime_adapter_version": "0.1.0",
        },
    }


def _runtime_heartbeat_event(stage: str = "paper"):
    event = _event(created_at="2026-05-01T00:00:05Z", stage=stage)
    event["metrics"].update({"queue_lag_ms": 3, "event_delivery_lag_ms": 8})
    event["metadata"].update(
        {
            "source_type": "runtime_heartbeat",
            "runtime_heartbeat": {
                "connectivity_status": "connected",
                "broker_status": "ok",
                "queue_lag_ms": 3,
                "event_delivery_lag_ms": 8,
                "health_summary": {"runtime": "ok"},
            },
            "connectivity_status": "connected",
            "broker_status": "ok",
        }
    )
    return event


def _lifecycle_event(
    event_id: str,
    *,
    created_at: str,
    sequence_no: int,
    aggregate_id: str = "tj-paper-001",
):
    event = _event("position_snapshot", created_at=created_at)
    event.update(
        {
            "event_id": event_id,
            "tenant_id": "tenant-001",
            "environment": "paper",
            "execution_mode": "paper",
            "trace_id": "trace-paper-001",
            "signal_id": "signal-paper-001",
            "run_id": "run-paper-001",
            "loop_run_id": "lr-run-paper-001",
            "aggregate_type": "trade_journey",
            "aggregate_id": aggregate_id,
            "sequence_no": sequence_no,
            "causal_parent_id": f"parent-{event_id}",
            "source_mode": "live",
            "authority_refs": {"persona_id": "persona-paper-001"},
            "correlation_envelope": {
                "schema_version": "trade-journey-envelope/1",
                "tenant_id": "tenant-001",
                "environment": "paper",
                "journey_id": aggregate_id,
                "correlation_id": "corr-paper-001",
                "trace_id": "trace-paper-001",
                "event_id": event_id,
                "causation_event_id": f"parent-{event_id}",
                "producer": "execution.paper_runtime",
                "event_time": created_at,
                "received_at": created_at,
                "producer_revision": 1,
            },
        }
    )
    event["metadata"].update(
        {
            "persona_id": "persona-paper-001",
            "signal_id": "signal-paper-001",
            "run_id": "run-paper-001",
            "sequence_no": sequence_no,
        }
    )
    return event


class RuntimeSummaryProjectionStoreTest(unittest.TestCase):
    def test_heartbeat_updates_runtime_summary_identity_and_bridge(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)

        summary = store.project_event(_event())

        self.assertIsNotNone(summary)
        self.assertEqual(summary["runtime_id"], "rt-paper-001")
        self.assertEqual(summary["runtime_binding_id"], "rtb-paper-001")
        self.assertEqual(summary["deployment_stage"], "paper")
        self.assertEqual(summary["last_heartbeat_at"], "2026-05-01T00:00:00Z")
        self.assertEqual(summary["state"], "active")
        self.assertEqual(summary["engine_bridge_repo"], "ajoe734/pantheon-lean.git")
        self.assertEqual(summary["engine_bridge_commit"], "abc1234")
        self.assertEqual(summary["health_summary"]["telemetry"], "ok")
        self.assertEqual(summary["health_summary"]["paper_runtime"], "ok")

    def test_runtime_heartbeat_status_fields_are_projected(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)

        summary = store.project_event(_runtime_heartbeat_event())

        self.assertEqual(summary["last_heartbeat_at"], "2026-05-01T00:00:05Z")
        self.assertEqual(summary["connectivity_status"], "connected")
        self.assertEqual(summary["broker_status"], "ok")
        self.assertEqual(summary["queue_lag_ms"], 3)
        self.assertEqual(summary["event_delivery_lag_ms"], 8)
        self.assertEqual(summary["reported_health_summary"], {"runtime": "ok"})
        self.assertEqual(summary["health_summary"]["broker"], "ok")

    def test_trace_and_correlation_envelope_are_safely_projected(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "runtime_summaries.json"
            store = RuntimeSummaryProjectionStore(path, heartbeat_stale_after_seconds=60)
            event = _runtime_heartbeat_event()
            event["trace_id"] = "trace-paper-001"
            event["correlation_envelope"] = {
                "schema_version": "trade-journey-envelope/1",
                "tenant_id": "tenant-001",
                "environment": "paper",
                "journey_id": "tj-paper-001",
                "correlation_id": "corr-paper-001",
                "trace_id": "trace-paper-001",
                "event_id": "corr-event-paper-001",
                "causation_event_id": "signal-paper-001",
                "producer": "execution.paper_runtime",
                "event_time": "2026-05-01T00:00:05Z",
                "received_at": "2026-05-01T00:00:05Z",
                "producer_revision": 1,
            }

            summary = store.project_event(event)
            event["correlation_envelope"]["trace_id"] = "mutated-after-projection"
            reloaded = RuntimeSummaryProjectionStore(path, heartbeat_stale_after_seconds=60)

            self.assertEqual(summary["trace_id"], "trace-paper-001")
            self.assertEqual(
                reloaded.get("rt-paper-001")["correlation_envelope"]["trace_id"],
                "trace-paper-001",
            )

    def test_last_lifecycle_identity_survives_later_heartbeat(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "runtime_summaries.json"
            store = RuntimeSummaryProjectionStore(
                path,
                heartbeat_stale_after_seconds=60,
            )
            lifecycle = _lifecycle_event(
                "position-paper-001",
                created_at="2026-05-01T00:00:04Z",
                sequence_no=5,
            )

            store.project_event(lifecycle)
            heartbeat = _runtime_heartbeat_event()
            heartbeat["tenant_id"] = "tenant-001"
            summary = store.project_event(heartbeat)
            reloaded = RuntimeSummaryProjectionStore(
                path,
                heartbeat_stale_after_seconds=60,
            ).get("rt-paper-001")

            identity = summary["last_lifecycle_identity"]
            self.assertEqual(identity["event_id"], lifecycle["event_id"])
            self.assertEqual(identity["sequence_no"], 5)
            self.assertEqual(
                identity["correlation_envelope"]["journey_id"],
                "tj-paper-001",
            )
            self.assertEqual(
                summary["recent_lifecycle_event_ids"],
                [lifecycle["event_id"]],
            )
            self.assertEqual(summary["last_event_type"], "heartbeat")
            self.assertEqual(summary["trace_id"], "trace-paper-001")
            self.assertEqual(summary["tenant_id"], "tenant-001")
            self.assertEqual(summary["aggregate_id"], "tj-paper-001")
            self.assertEqual(summary["sequence_no"], 5)
            self.assertEqual(
                summary["correlation_envelope"]["journey_id"],
                "tj-paper-001",
            )
            self.assertEqual(reloaded["trace_id"], "trace-paper-001")
            self.assertEqual(reloaded["aggregate_id"], "tj-paper-001")

    def test_same_runtime_id_is_isolated_by_tenant_across_restart_list_and_get(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "runtime_summaries.json"
            store = RuntimeSummaryProjectionStore(
                path,
                heartbeat_stale_after_seconds=60,
            )
            lifecycle = _lifecycle_event(
                "position-tenant-alpha-001",
                created_at="2026-05-01T00:00:04Z",
                sequence_no=5,
            )
            beta_heartbeat = _runtime_heartbeat_event()
            beta_heartbeat.update(
                {
                    "event_id": "heartbeat-tenant-beta-001",
                    "tenant_id": "tenant-beta",
                }
            )

            store.project_event(lifecycle)
            beta_summary = store.project_event(beta_heartbeat)

            alpha_summary = store.get(
                "rt-paper-001",
                tenant_id="tenant-001",
            )
            self.assertEqual(alpha_summary["last_event_id"], lifecycle["event_id"])
            self.assertEqual(alpha_summary["trace_id"], "trace-paper-001")
            self.assertEqual(
                alpha_summary["last_lifecycle_identity"]["event_id"],
                lifecycle["event_id"],
            )
            self.assertEqual(beta_summary["tenant_id"], "tenant-beta")
            self.assertEqual(
                beta_summary["last_heartbeat_event_id"],
                beta_heartbeat["event_id"],
            )
            self.assertNotIn("last_lifecycle_identity", beta_summary)
            self.assertIsNone(store.get("rt-paper-001"))
            self.assertEqual(
                [item["tenant_id"] for item in store.list(tenant_id="tenant-001")],
                ["tenant-001"],
            )
            self.assertEqual(
                [item["tenant_id"] for item in store.list(tenant_id="tenant-beta")],
                ["tenant-beta"],
            )

            reloaded = RuntimeSummaryProjectionStore(
                path,
                heartbeat_stale_after_seconds=60,
            )
            reloaded_alpha = reloaded.get(
                "rt-paper-001",
                tenant_id="tenant-001",
            )
            reloaded_beta = reloaded.get(
                "rt-paper-001",
                tenant_id="tenant-beta",
            )
            self.assertEqual(reloaded_alpha["last_event_id"], lifecycle["event_id"])
            self.assertEqual(reloaded_alpha["tenant_id"], "tenant-001")
            self.assertEqual(
                reloaded_beta["last_heartbeat_event_id"],
                beta_heartbeat["event_id"],
            )
            self.assertEqual(reloaded_beta["tenant_id"], "tenant-beta")
            self.assertIsNone(reloaded.get("rt-paper-001"))
            self.assertEqual(len(reloaded.list()), 2)

    def test_six_runtime_summaries_keep_consumer_identity_after_restart(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "runtime_summaries.json"
            store = RuntimeSummaryProjectionStore(
                path,
                heartbeat_stale_after_seconds=60,
            )

            expected: dict[str, tuple[str, str]] = {}
            for index in range(1, 7):
                runtime_id = f"rt-paper-{index:03d}"
                trace_id = f"trace-paper-{index:03d}"
                journey_id = f"tj-paper-{index:03d}"
                binding_id = f"rtb-paper-{index:03d}"
                lifecycle = _lifecycle_event(
                    f"position-paper-{index:03d}",
                    created_at=f"2026-05-01T00:00:{index:02d}Z",
                    sequence_no=index,
                    aggregate_id=journey_id,
                )
                lifecycle.update(
                    {
                        "runtime_id": runtime_id,
                        "binding_id": binding_id,
                        "trace_id": trace_id,
                        "aggregate_id": journey_id,
                    }
                )
                lifecycle["correlation_envelope"].update(
                    {
                        "journey_id": journey_id,
                        "trace_id": trace_id,
                    }
                )
                store.project_event(lifecycle)

                heartbeat = _runtime_heartbeat_event()
                heartbeat.update(
                    {
                        "event_id": f"heartbeat-paper-{index:03d}",
                        "runtime_id": runtime_id,
                        "binding_id": binding_id,
                        "tenant_id": "tenant-001",
                        "created_at": f"2026-05-01T00:01:{index:02d}Z",
                    }
                )
                store.project_event(heartbeat)
                expected[runtime_id] = (trace_id, journey_id)

            summaries = RuntimeSummaryProjectionStore(
                path,
                heartbeat_stale_after_seconds=60,
            ).list()

            self.assertEqual(len(summaries), 6)
            for summary in summaries:
                trace_id, journey_id = expected[summary["runtime_id"]]
                self.assertEqual(summary["last_event_type"], "heartbeat")
                self.assertEqual(summary["tenant_id"], "tenant-001")
                self.assertEqual(summary["trace_id"], trace_id)
                self.assertEqual(summary["aggregate_type"], "trade_journey")
                self.assertEqual(summary["aggregate_id"], journey_id)
                self.assertEqual(
                    summary["correlation_envelope"]["journey_id"],
                    journey_id,
                )
                self.assertEqual(
                    summary["last_lifecycle_identity"]["trace_id"],
                    trace_id,
                )

    def test_recent_lifecycle_event_ids_are_ordered_deduplicated_and_bounded(self):
        store = RuntimeSummaryProjectionStore(
            heartbeat_stale_after_seconds=60,
            recent_lifecycle_event_limit=3,
        )
        for index in range(5):
            store.project_event(
                _lifecycle_event(
                    f"evt-lifecycle-{index}",
                    created_at=f"2026-05-01T00:00:0{index}Z",
                    sequence_no=index + 1,
                )
            )

        summary = store.project_event(
            _lifecycle_event(
                "evt-lifecycle-3",
                created_at="2026-05-01T00:00:06Z",
                sequence_no=4,
            )
        )

        self.assertEqual(
            summary["recent_lifecycle_event_ids"],
            ["evt-lifecycle-2", "evt-lifecycle-4", "evt-lifecycle-3"],
        )
        self.assertEqual(store.stats()["recent_lifecycle_event_limit"], 3)

    def test_binding_rollover_clears_recent_lifecycle_event_ids(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        old = _lifecycle_event(
            "evt-old-binding-lifecycle",
            created_at="2026-05-01T00:00:01Z",
            sequence_no=1,
        )
        old["metadata"]["runtime_binding_effective_at"] = "2026-05-01T00:00:00Z"
        store.project_event(old)

        new = _event("heartbeat", created_at="2026-05-01T00:10:01Z")
        new.update(
            {
                "event_id": "evt-new-binding-heartbeat",
                "binding_id": "rtb-paper-002",
                "artifact_id": "artifact-paper-002",
                "artifact_version": "2.0.0",
                "plan_id": "plan-paper-002",
            }
        )
        new["metadata"]["runtime_binding_effective_at"] = "2026-05-01T00:10:00Z"
        summary = store.project_event(new)

        self.assertEqual(summary["binding_id"], "rtb-paper-002")
        self.assertNotIn("recent_lifecycle_event_ids", summary)
        self.assertNotIn("last_lifecycle_identity", summary)

    def test_deploy_completed_sets_runtime_active_without_fabricating_heartbeat(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)

        summary = store.project_event(_event("deploy_completed"))

        self.assertEqual(summary["state"], "active")
        self.assertNotIn("last_heartbeat_at", summary)
        self.assertEqual(summary["health_summary"]["telemetry"], "degraded")

    def test_stale_heartbeat_returns_degraded_summary(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        store.project_event(_event(created_at="2026-05-01T00:00:00Z", stage="paper"))

        summary = store.get(
            "rt-paper-001",
            now=datetime(2026, 5, 1, 0, 2, 1, tzinfo=timezone.utc),
        )

        self.assertEqual(summary["state"], "degraded")
        self.assertEqual(summary["health_summary"]["telemetry"], "degraded")
        self.assertEqual(summary["staleness"]["threshold_seconds"], 60)

    def test_projection_persists_as_bff_readable_json(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "runtime_summaries.json"
            store = RuntimeSummaryProjectionStore(path, heartbeat_stale_after_seconds=60)
            store.project_event(_event())

            reloaded = RuntimeSummaryProjectionStore(path, heartbeat_stale_after_seconds=60)

            self.assertEqual(
                reloaded.get("rt-paper-001")["runtime_binding_id"],
                "rtb-paper-001",
            )

    def test_canary_event_projects_canary_runtime_summary(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)

        summary = store.project_event(_event(stage="canary"))

        self.assertIsNotNone(summary)
        self.assertEqual(summary["runtime_id"], "rt-canary-001")
        self.assertEqual(summary["runtime_binding_id"], "rtb-canary-001")
        self.assertEqual(summary["deployment_stage"], "canary")
        self.assertEqual(summary["state"], "active")
        self.assertEqual(summary["health_summary"]["canary_runtime"], "ok")
        self.assertEqual(summary["health_summary"]["telemetry"], "ok")
        self.assertNotIn("paper_runtime", summary["health_summary"])

    def test_live_event_projects_live_runtime_summary(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)

        summary = store.project_event(_event(stage="live"))

        self.assertIsNotNone(summary)
        self.assertEqual(summary["runtime_id"], "rt-live-001")
        self.assertEqual(summary["deployment_stage"], "live")
        self.assertEqual(summary["health_summary"]["live_runtime"], "ok")
        self.assertNotIn("canary_runtime", summary["health_summary"])
        self.assertNotIn("paper_runtime", summary["health_summary"])

    def test_frozen_event_projects_frozen_runtime_summary(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)

        summary = store.project_event(_event(stage="frozen"))

        self.assertIsNotNone(summary)
        self.assertEqual(summary["deployment_stage"], "frozen")
        self.assertEqual(summary["health_summary"]["frozen_runtime"], "ok")

    def test_unknown_stage_event_is_rejected(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)

        event = _event()
        event["deployment_stage"] = "simulation"
        result = store.project_event(event)

        self.assertIsNone(result)

    def test_performance_metrics_prefer_independent_explicit_as_of_timestamps(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        event = _event("pnl_snapshot", created_at="2026-05-01T00:10:00Z")
        event["metrics"] = {"pnl": 125.5, "drawdown_pct": 0.08}
        event["pnl_as_of"] = "2026-05-01T00:08:00Z"
        event["drawdown_as_of"] = "2026-05-01T00:09:00+00:00"

        summary = store.project_event(event)

        self.assertEqual(summary["pnl"], 125.5)
        self.assertEqual(summary["pnl_at"], "2026-05-01T00:08:00Z")
        self.assertEqual(summary["drawdown"], 0.08)
        self.assertEqual(summary["drawdown_at"], "2026-05-01T00:09:00+00:00")

    def test_drawdown_snapshot_sharpe_ratio_projects_with_provenance(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        event = _event("drawdown_snapshot", created_at="2026-05-01T00:10:00Z")
        event["metrics"] = {"drawdown_pct": 0.05, "sharpe_ratio": 1.75}

        summary = store.project_event(event)

        self.assertEqual(summary["sharpe_ratio"], 1.75)
        self.assertEqual(summary["sharpe_ratio_at"], "2026-05-01T00:10:00Z")
        self.assertEqual(summary["sharpe_ratio_binding_id"], "rtb-paper-001")

    def test_performance_metrics_fall_back_to_created_at_for_legacy_events(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        event = _event("drawdown_snapshot", created_at="2026-05-01T00:10:00Z")
        event["metrics"] = {"pnl": -25.0, "drawdown_pct": 0.12}

        summary = store.project_event(event)

        self.assertEqual(summary["pnl_at"], "2026-05-01T00:10:00Z")
        self.assertEqual(summary["drawdown_at"], "2026-05-01T00:10:00Z")

    def test_invalid_explicit_metric_as_of_falls_back_to_created_at(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        event = _event("pnl_snapshot", created_at="2026-05-01T00:10:00Z")
        event["metrics"] = {"pnl": 5.0, "drawdown_pct": 0.02}
        event["pnl_as_of"] = "not-a-timestamp"
        event["drawdown_as_of"] = "2026-05-01T00:09:00"  # no timezone

        summary = store.project_event(event)

        self.assertEqual(summary["pnl_at"], "2026-05-01T00:10:00Z")
        self.assertEqual(summary["drawdown_at"], "2026-05-01T00:10:00Z")

    def test_threshold_derived_echo_does_not_refresh_explicit_metric_as_of(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        genuine = _event("drawdown_snapshot", created_at="2026-05-01T00:05:00Z")
        genuine["metrics"] = {"pnl": -10.0, "drawdown_pct": 0.10}
        genuine["pnl_as_of"] = "2026-05-01T00:03:00Z"
        genuine["drawdown_as_of"] = "2026-05-01T00:04:00Z"
        store.project_event(genuine)

        derived = _event("drawdown_snapshot", created_at="2026-05-01T00:20:00Z")
        derived["event_id"] = "evt-derived-threshold-echo"
        derived["metrics"] = {"pnl": -999.0, "drawdown_pct": 0.99}
        derived["pnl_as_of"] = "2026-05-01T00:18:00Z"
        derived["drawdown_as_of"] = "2026-05-01T00:19:00Z"
        derived["metadata"]["derived_from_threshold_evaluation"] = True

        summary = store.project_event(derived)

        self.assertEqual(summary["pnl"], -10.0)
        self.assertEqual(summary["pnl_at"], "2026-05-01T00:03:00Z")
        self.assertEqual(summary["drawdown"], 0.10)
        self.assertEqual(summary["drawdown_at"], "2026-05-01T00:04:00Z")

    def test_older_metric_observations_do_not_regress_independent_values(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        initial = _event("pnl_snapshot", created_at="2026-05-01T00:20:00Z")
        initial["metrics"] = {"pnl": 100.0, "drawdown_pct": 0.10}
        initial["pnl_as_of"] = "2026-05-01T00:10:00Z"
        initial["drawdown_as_of"] = "2026-05-01T00:10:00Z"
        store.project_event(initial)

        older = _event("drawdown_snapshot", created_at="2026-05-01T00:30:00Z")
        older["event_id"] = "evt-unique-older-observations"
        older["metrics"] = {"pnl": -50.0, "drawdown_pct": 0.40}
        older["pnl_as_of"] = "2026-05-01T00:09:00Z"
        older["drawdown_as_of"] = "2026-05-01T00:09:00Z"
        summary = store.project_event(older)

        self.assertEqual(summary["pnl"], 100.0)
        self.assertEqual(summary["pnl_at"], "2026-05-01T00:10:00Z")
        self.assertEqual(summary["drawdown"], 0.10)
        self.assertEqual(summary["drawdown_at"], "2026-05-01T00:10:00Z")

        mixed = _event("pnl_snapshot", created_at="2026-05-01T00:40:00Z")
        mixed["event_id"] = "evt-independent-metric-observations"
        mixed["metrics"] = {"pnl": 125.0, "drawdown_pct": 0.50}
        mixed["pnl_as_of"] = "2026-05-01T00:11:00Z"
        mixed["drawdown_as_of"] = "2026-05-01T00:08:00Z"
        summary = store.project_event(mixed)

        self.assertEqual(summary["pnl"], 125.0)
        self.assertEqual(summary["pnl_at"], "2026-05-01T00:11:00Z")
        self.assertEqual(summary["drawdown"], 0.10)
        self.assertEqual(summary["drawdown_at"], "2026-05-01T00:10:00Z")

    def test_later_created_at_alone_cannot_roll_over_a_legacy_binding(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        old = _event("pnl_snapshot", created_at="2026-05-01T00:05:00Z")
        old["metrics"] = {"pnl": 50.0, "drawdown_pct": 0.02}
        store.project_event(old)

        new = _event("heartbeat", created_at="2026-05-01T00:10:00Z")
        new.update(
            {
                "event_id": "evt-binding-002-heartbeat",
                "binding_id": "rtb-paper-002",
                "artifact_id": "artifact-paper-002",
                "artifact_version": "2.0.0",
                "plan_id": "plan-paper-002",
            }
        )
        summary = store.project_event(new)

        self.assertEqual(summary["binding_id"], "rtb-paper-001")
        self.assertEqual(summary["artifact_id"], "artifact-paper-001")
        self.assertEqual(summary["last_event_id"], old["event_id"])
        self.assertEqual(summary["pnl"], 50.0)
        self.assertEqual(summary["drawdown"], 0.02)
        self.assertEqual(
            summary["projection_diagnostics"]["last_binding_rollover_rejection"][
                "reason"
            ],
            "binding_effective_boundary_unavailable",
        )

    def test_retired_binding_late_event_cannot_reclaim_after_rollover(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "runtime_summaries.json"
            store = RuntimeSummaryProjectionStore(path, heartbeat_stale_after_seconds=60)
            old = _event(created_at="2026-05-01T00:05:00Z")
            old["metadata"]["runtime_binding_effective_at"] = "2026-05-01T00:00:00Z"
            store.project_event(old)

            new = _event("heartbeat", created_at="2026-05-01T00:10:00Z")
            new.update(
                {
                    "event_id": "evt-binding-002-heartbeat",
                    "binding_id": "rtb-paper-002",
                    "artifact_id": "artifact-paper-002",
                    "artifact_version": "2.0.0",
                    "plan_id": "plan-paper-002",
                }
            )
            new["metadata"]["runtime_binding_effective_at"] = "2026-05-01T00:10:00Z"
            store.project_event(new)

            # Reload to prove that the generation boundary and retired-binding
            # tombstone survive the JSON read-model restart.
            reloaded = RuntimeSummaryProjectionStore(path, heartbeat_stale_after_seconds=60)
            late_old = _event("pnl_snapshot", created_at="2026-05-01T00:20:00Z")
            late_old["event_id"] = "evt-late-retired-binding-001"
            late_old["metrics"] = {"pnl": 999.0, "drawdown_pct": 0.99}
            summary = reloaded.project_event(late_old)

            self.assertEqual(summary["binding_id"], "rtb-paper-002")
            self.assertEqual(summary["artifact_id"], "artifact-paper-002")
            self.assertEqual(summary["last_event_id"], "evt-binding-002-heartbeat")
            self.assertNotIn("pnl", summary)
            diagnostic = summary["projection_diagnostics"][
                "last_binding_rollover_rejection"
            ]
            self.assertEqual(diagnostic["reason"], "retired_binding_reclaim")
            self.assertEqual(diagnostic["candidate_binding_id"], "rtb-paper-001")
            self.assertEqual(diagnostic["current_binding_id"], "rtb-paper-002")

    def test_projection_first_binding_rejects_unseen_late_binding(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        current = _event("heartbeat", created_at="2026-05-01T00:11:00Z")
        current.update(
            {
                "event_id": "evt-binding-002-first-projected",
                "binding_id": "rtb-paper-002",
                "artifact_id": "artifact-paper-002",
                "artifact_version": "2.0.0",
                "plan_id": "plan-paper-002",
            }
        )
        current["metadata"]["runtime_binding_effective_at"] = "2026-05-01T00:10:00Z"
        store.project_event(current)

        # B1 was never observed by this projection, so it is not a tombstone.
        # Its later event time still cannot stand in for binding generation.
        unseen_old = _event("pnl_snapshot", created_at="2026-05-01T00:20:00Z")
        unseen_old["event_id"] = "evt-unseen-binding-001-late"
        unseen_old["metrics"] = {"pnl": 999.0, "drawdown_pct": 0.99}
        summary = store.project_event(unseen_old)

        self.assertEqual(summary["binding_id"], "rtb-paper-002")
        self.assertEqual(summary["last_event_id"], "evt-binding-002-first-projected")
        self.assertNotIn("pnl", summary)
        self.assertEqual(
            summary["projection_diagnostics"]["last_binding_rollover_rejection"][
                "reason"
            ],
            "candidate_binding_effective_at_missing",
        )

    def test_binding_effective_metadata_allows_true_newer_rollover(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        old = _event(created_at="2026-05-01T00:05:00Z")
        old["metadata"]["runtime_binding_effective_at"] = "2026-05-01T00:00:00Z"
        store.project_event(old)

        new = _event("heartbeat", created_at="2026-05-01T00:11:00Z")
        new.update(
            {
                "event_id": "evt-effective-binding-002",
                "binding_id": "rtb-paper-002",
                "artifact_id": "artifact-paper-002",
                "artifact_version": "2.0.0",
                "plan_id": "plan-paper-002",
            }
        )
        new["metadata"]["runtime_binding_effective_at"] = "2026-05-01T00:10:00Z"

        summary = store.project_event(new)

        self.assertEqual(summary["binding_id"], "rtb-paper-002")
        self.assertEqual(summary["_binding_effective_at"], "2026-05-01T00:10:00Z")
        self.assertEqual(
            summary["_binding_boundary_source"],
            "metadata.runtime_binding_effective_at",
        )

    def test_candidate_effective_at_can_upgrade_legacy_binding_boundary(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        store.project_event(_event(created_at="2026-05-01T00:05:00Z"))

        upgraded = _event("heartbeat", created_at="2026-05-01T00:11:00Z")
        upgraded.update(
            {
                "event_id": "evt-effective-upgrade-binding-002",
                "binding_id": "rtb-paper-002",
                "artifact_id": "artifact-paper-002",
                "artifact_version": "2.0.0",
                "plan_id": "plan-paper-002",
            }
        )
        upgraded["metadata"]["binding_effective_at"] = "2026-05-01T00:10:00Z"
        summary = store.project_event(upgraded)

        self.assertEqual(summary["binding_id"], "rtb-paper-002")
        self.assertEqual(summary["artifact_id"], "artifact-paper-002")
        self.assertEqual(summary["_binding_effective_at"], "2026-05-01T00:10:00Z")
        self.assertEqual(summary["_retired_binding_ids"], ["rtb-paper-001"])

    def test_multiple_stages_coexist_without_collision(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        fresh = datetime(2026, 5, 1, 0, 0, 30, tzinfo=timezone.utc)

        store.project_event(_event(stage="paper"))
        store.project_event(_event(stage="canary"))
        store.project_event(_event(stage="live"))

        summaries = store.list(now=fresh)
        self.assertEqual(len(summaries), 3)
        stages = {s["deployment_stage"] for s in summaries}
        self.assertEqual(stages, {"paper", "canary", "live"})

        paper = store.get("rt-paper-001", now=fresh)
        self.assertEqual(paper["health_summary"]["paper_runtime"], "ok")

        canary = store.get("rt-canary-001", now=fresh)
        self.assertEqual(canary["health_summary"]["canary_runtime"], "ok")

        live = store.get("rt-live-001", now=fresh)
        self.assertEqual(live["health_summary"]["live_runtime"], "ok")

    def test_canary_stale_heartbeat_degrades_canary_runtime_key(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        store.project_event(_event(created_at="2026-05-01T00:00:00Z", stage="canary"))

        summary = store.get(
            "rt-canary-001",
            now=datetime(2026, 5, 1, 0, 2, 1, tzinfo=timezone.utc),
        )

        self.assertEqual(summary["state"], "degraded")
        self.assertEqual(summary["health_summary"]["telemetry"], "degraded")
        self.assertEqual(summary["health_summary"]["canary_runtime"], "degraded")

    def test_native_direct_paper_heartbeat_derives_bridge_not_applicable(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        hb = _event(created_at="2026-05-01T00:00:05Z", stage="paper")
        hb["metadata"] = {
            "runtime_package": "paper_execution_runtime",
            "runtime_heartbeat": {
                "connectivity_status": "connected",
                "broker_status": "not_applicable",
                "queue_lag_ms": 1873,
                "event_delivery_lag_ms": 1112,
            },
            "connectivity_status": "connected",
            "broker_status": "not_applicable",
        }
        summary = store.project_event(hb)

        self.assertIsNotNone(summary)
        self.assertEqual(summary["runtime_package"], "paper_execution_runtime")
        self.assertEqual(summary["health_summary"]["bridge"], "not_applicable")
        self.assertEqual(summary["health_summary"]["paper_runtime"], "ok")
        self.assertEqual(summary["health_summary"]["telemetry"], "ok")
        self.assertEqual(summary["health_summary"]["broker"], "not_applicable")
        self.assertNotIn("engine_bridge_repo", summary)
        self.assertNotIn("engine_bridge_commit", summary)

    def test_unknown_and_bridge_requiring_profiles_missing_identity_remain_degraded(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)

        hb_unknown = _event(created_at="2026-05-01T00:00:05Z", stage="paper")
        hb_unknown["metadata"] = {"runtime_package": "execution_sidecar"}
        summary_unknown = store.project_event(hb_unknown)
        self.assertEqual(summary_unknown["health_summary"]["bridge"], "degraded")

        store_no_profile = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        hb_no_profile = _event(created_at="2026-05-01T00:00:06Z", stage="paper")
        hb_no_profile["event_id"] = "evt-paper-no-profile"
        hb_no_profile["metadata"] = {}
        summary_no_profile = store_no_profile.project_event(hb_no_profile)
        self.assertEqual(summary_no_profile["health_summary"]["bridge"], "degraded")

        store_canary = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        hb_canary = _event(created_at="2026-05-01T00:00:07Z", stage="canary")
        hb_canary["metadata"] = {"runtime_package": "paper_execution_runtime"}
        summary_canary = store_canary.project_event(hb_canary)
        self.assertEqual(summary_canary["health_summary"]["bridge"], "degraded")

        store_unknown_env = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        hb_unknown_env = _event(created_at="2026-05-01T00:00:08Z", stage="paper")
        hb_unknown_env["event_id"] = "evt-paper-unknown-env"
        hb_unknown_env["environment"] = "unknown"
        hb_unknown_env["metadata"] = {"runtime_package": "paper_execution_runtime"}
        summary_unknown_env = store_unknown_env.project_event(hb_unknown_env)
        self.assertEqual(summary_unknown_env["health_summary"]["bridge"], "degraded")

        store_missing_env = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        hb_missing_env = _event(created_at="2026-05-01T00:00:09Z", stage="paper")
        hb_missing_env["event_id"] = "evt-paper-missing-env"
        hb_missing_env["environment"] = ""
        hb_missing_env["metadata"] = {"runtime_package": "paper_execution_runtime"}
        summary_missing_env = store_missing_env.project_event(hb_missing_env)
        self.assertEqual(summary_missing_env["health_summary"]["bridge"], "degraded")

        store_top_level = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        hb_top_level = _event(created_at="2026-05-01T00:00:10Z", stage="paper")
        hb_top_level["event_id"] = "evt-paper-top-level-alias"
        hb_top_level["runtime_package"] = "paper_execution_runtime"
        hb_top_level["metadata"] = {}
        summary_top_level = store_top_level.project_event(hb_top_level)
        self.assertNotIn("runtime_package", summary_top_level)
        self.assertEqual(summary_top_level["health_summary"]["bridge"], "degraded")

        store_self_reported = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        hb_self_reported = _event(created_at="2026-05-01T00:00:11Z", stage="paper")
        hb_self_reported["event_id"] = "evt-paper-self-reported"
        hb_self_reported["metadata"] = {
            "reported_health_summary": {"bridge": "ok"},
            "runtime_heartbeat": {"health_summary": {"bridge": "ok"}},
        }
        summary_self_reported = store_self_reported.project_event(hb_self_reported)
        self.assertEqual(summary_self_reported["health_summary"]["bridge"], "degraded")

    def test_binding_rollover_clears_profile_and_prevents_inheritance(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)

        initial = _event(created_at="2026-05-01T00:00:05Z", stage="paper")
        initial["metadata"] = {
            "runtime_package": "paper_execution_runtime",
            "runtime_binding_effective_at": "2026-05-01T00:00:00Z",
        }
        summary = store.project_event(initial)
        self.assertEqual(summary["health_summary"]["bridge"], "not_applicable")
        self.assertEqual(summary["runtime_package"], "paper_execution_runtime")

        newer = _event("heartbeat", created_at="2026-05-01T00:10:00Z", stage="paper")
        newer.update(
            {
                "event_id": "evt-rollover-new-heartbeat",
                "binding_id": "rtb-paper-002",
                "artifact_id": "artifact-paper-002",
            }
        )
        newer["metadata"] = {
            "runtime_binding_effective_at": "2026-05-01T00:10:00Z",
        }
        summary_new = store.project_event(newer)
        self.assertEqual(summary_new["binding_id"], "rtb-paper-002")
        self.assertNotIn("runtime_package", summary_new)
        self.assertEqual(summary_new["health_summary"]["bridge"], "degraded")

        late_old = _event("heartbeat", created_at="2026-05-01T00:20:00Z", stage="paper")
        late_old["event_id"] = "evt-late-old-reclaim"
        late_old["binding_id"] = "rtb-paper-001"
        late_old["metadata"] = {"runtime_package": "paper_execution_runtime"}
        summary_reclaim = store.project_event(late_old)
        self.assertEqual(summary_reclaim["binding_id"], "rtb-paper-002")
        self.assertNotIn("runtime_package", summary_reclaim)
        self.assertEqual(summary_reclaim["health_summary"]["bridge"], "degraded")

    def test_failed_or_stale_native_runtime_remains_degraded(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        hb = _event(created_at="2026-05-01T00:00:00Z", stage="paper")
        hb["metadata"] = {
            "runtime_package": "paper_execution_runtime",
            "runtime_heartbeat": {"connectivity_status": "disconnected"},
            "connectivity_status": "disconnected",
        }
        summary = store.project_event(hb)
        self.assertEqual(summary["health_summary"]["paper_runtime"], "degraded")
        self.assertEqual(summary["health_summary"]["telemetry"], "degraded")

        fresh_hb = _event(created_at="2026-05-01T00:00:00Z", stage="paper")
        fresh_hb["event_id"] = "evt-stale-check"
        fresh_hb["metadata"] = {
            "runtime_package": "paper_execution_runtime",
            "runtime_heartbeat": {"connectivity_status": "connected"},
            "connectivity_status": "connected",
        }
        store.project_event(fresh_hb)
        stale_summary = store.get(
            "rt-paper-001",
            now=datetime(2026, 5, 1, 0, 2, 1, tzinfo=timezone.utc),
        )
        self.assertEqual(stale_summary["state"], "degraded")
        self.assertEqual(stale_summary["health_summary"]["paper_runtime"], "degraded")
        self.assertEqual(stale_summary["health_summary"]["telemetry"], "degraded")
        self.assertEqual(stale_summary["health_summary"]["bridge"], "not_applicable")

    def _retired_event(self, created_at="2026-05-01T00:30:00Z"):
        event = _event("runtime_retired", created_at=created_at)
        event["event_id"] = "evt-paper-retired"
        event["metadata"]["retired_at"] = created_at
        return event

    def test_retirement_marks_summary_retired_and_excludes_by_default(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        store.project_event(_event())
        summary = store.project_event(self._retired_event())

        self.assertTrue(summary["retired"])
        self.assertEqual(summary["state"], "retired")
        self.assertEqual(summary["retired_at"], "2026-05-01T00:30:00Z")
        self.assertEqual(store.list(), [])
        listed = store.list(include_retired=True)
        self.assertEqual([item["runtime_id"] for item in listed], ["rt-paper-001"])
        self.assertEqual(listed[0]["state"], "retired")

    def test_failed_terminal_retirement_event_excludes_by_default(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        store.project_event(_event())
        event = self._retired_event()
        event["metadata"]["terminal_status"] = "failed"
        summary = store.project_event(event)

        self.assertTrue(summary["retired"])
        self.assertEqual(store.list(), [])
        self.assertEqual(
            [item["runtime_id"] for item in store.list(include_retired=True)],
            ["rt-paper-001"],
        )

    def test_retirement_stays_retired_whichever_side_of_last_heartbeat(self):
        for order in ("before", "after"):
            with self.subTest(order=order):
                store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
                beat = _event(created_at="2026-05-01T00:40:00Z")
                if order == "before":
                    store.project_event(self._retired_event())
                    store.project_event(beat)
                else:
                    store.project_event(beat)
                    store.project_event(self._retired_event("2026-05-01T00:50:00Z"))
                self.assertEqual(store.list(), [])
                summary = store.get("rt-paper-001")
                self.assertTrue(summary["retired"])
                self.assertEqual(summary["state"], "retired")

    def test_retirement_replay_is_idempotent(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        first = store.project_event(self._retired_event())
        second = store.project_event(self._retired_event())
        self.assertEqual(first["retired_at"], second["retired_at"])
        self.assertEqual(len(store.list(include_retired=True)), 1)

    def test_newer_binding_on_same_runtime_is_not_retired(self):
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
        old = _event(created_at="2026-05-01T00:05:00Z")
        old["metadata"]["runtime_binding_effective_at"] = "2026-05-01T00:00:00Z"
        store.project_event(old)
        store.project_event(self._retired_event("2026-05-01T00:10:00Z"))

        new = _event("heartbeat", created_at="2026-05-01T00:11:00Z")
        new.update({"event_id": "evt-new", "binding_id": "rtb-paper-002"})
        new["metadata"]["runtime_binding_effective_at"] = "2026-05-01T00:10:00Z"
        summary = store.project_event(new)

        self.assertEqual(summary["binding_id"], "rtb-paper-002")
        self.assertFalse(summary.get("retired", False))
        self.assertEqual(len(store.list()), 1)


if __name__ == "__main__":
    unittest.main()


def _fill_event(*, symbol="AAPL.US", qty=7.0, price=100.0, created_at="2026-05-01T00:01:00Z", stage="paper"):
    ev = _event(event_type="paper_fill_simulated", created_at=created_at, stage=stage)
    ev["event_id"] = f"evt-fill-{created_at}"
    ev["metrics"] = {
        "fill_quantity": qty,
        "fill_price": price,
        "action": "market_order",
        "submitted_to_broker": False,
    }
    ev["metadata"]["symbol"] = symbol
    ev["metadata"]["sim_fill_flag"] = True
    return ev


def _lb_row(symbol="AAPL.US", quantity=7.0, average=100.0, *, kind="cash_share", multiplier=1.0, **extra):
    """A real runtime ledger row (the shape ledger_book_from_state publishes)."""
    return {
        "instrument_id": extra.pop("instrument_id", f"eq:{symbol}"), "symbol": symbol,
        "normalised_underlying": symbol.split(".")[0], "kind": kind, "contract": None, "contract_month": None,
        "multiplier": multiplier, "quantity": quantity, "average_entry_price": average, "costs": 0.0,
        "realized_pnl": 0.0, "status": "open" if quantity else "closed",
        "opened_session": "2026-05-01", "last_fill_session": "2026-05-01", **extra,
    }


def _lb_facts(rows=(), *, revision=1, cash=1_000_000.0, fill_count=0, realized_pnl=0.0, total_costs=0.0,
                lineage=("rtb-paper-001",), turnover=None):
    return {
        "initial_cash": 1_000_000.0, "cash": cash, "fill_count": fill_count, "ledger_revision": revision,
        "realized_pnl": realized_pnl, "total_costs": total_costs, "positions": [dict(r) for r in rows],
        "binding_lineage": list(lineage), "turnover_by_session": turnover if turnover is not None else {},
        "unavailable_reason": None,
    }


def _lb_event(facts, *, n=1, created_at="2026-05-01T00:05:00Z", stage="paper", event_type="runtime_state_snapshot"):
    """A runtime_state_snapshot publishing the ledger book in account_facts (same identity as _event)."""
    ev = _event(event_type=event_type, created_at=created_at, stage=stage)
    ev["event_id"] = f"evt-book-{n}"
    ev["metrics"] = {"state_snapshot": 1}
    ev["metadata"]["account_facts"] = facts
    return ev


class TestFillProjection(unittest.TestCase):
    def _store(self):
        tmp = tempfile.mkdtemp()
        return RuntimeSummaryProjectionStore(path=str(Path(tmp) / "summaries.json"))

    def test_paper_fill_projects_trade_count_last_fill_and_serves_positions_only_from_the_book(self):
        store = self._store()
        summary = store.project_event(_fill_event())
        self.assertEqual(summary["executed_trade_count"], 1)
        self.assertEqual(summary["total_trades"], 1)
        self.assertEqual(summary["last_fill"]["symbol"], "AAPL.US")
        self.assertEqual(summary["last_fill"]["quantity"], 7.0)
        self.assertEqual(summary["last_fill"]["fill_price"], 100.0)
        # The fill alone never builds a position: nothing is served until the runtime publishes its book.
        self.assertEqual(summary["positions_source"], "ledger_book_unavailable")
        self.assertEqual(summary["positions_status"], "unavailable")
        self.assertEqual(summary["positions"], [])
        self.assertIsNone(summary["position_count"])
        self.assertEqual(summary["positions_unavailable_reason"], "ledger_book_missing")
        summary = store.project_event(_lb_event(
            _lb_facts([_lb_row(quantity=7.0, average=100.0)], fill_count=1, cash=999_300.0)))
        self.assertEqual(summary["positions_source"], "ledger_book")
        self.assertEqual(summary["position_count"], 1)
        row = summary["positions"][0]
        self.assertEqual((row["symbol"], row["quantity"], row["average_price"]), ("AAPL.US", 7.0, 100.0))
        self.assertEqual(summary["executed_trade_count"], 1)  # the fill is not counted twice

    def test_bracket_log_does_not_count_as_an_executed_fill(self):
        store = self._store()
        event = _event(
            event_type="bracket_order_logged",
            created_at="2026-05-01T00:01:00Z",
        )
        event["event_id"] = "evt-bracket-log-only"
        event["metrics"] = {
            "fill_quantity": 7.0,
            "fill_price": 100.0,
            "action": "bracket_logged_only",
            "submitted_to_broker": False,
        }
        event["metadata"]["symbol"] = "AAPL.US"

        summary = store.project_event(event)

        self.assertNotIn("executed_trade_count", summary)
        self.assertNotIn("last_fill", summary)
        # A logged-only bracket never opens a position; the paper summary has no book yet, so it serves none.
        self.assertEqual(summary["positions"], [])
        self.assertIsNone(summary["position_count"])
        self.assertEqual(summary["positions_status"], "unavailable")

    def test_multiple_fills_accumulate_count_and_the_book_serves_the_positions(self):
        store = self._store()
        store.project_event(_fill_event(qty=7.0, created_at="2026-05-01T00:01:00Z"))
        store.project_event(_fill_event(qty=3.0, created_at="2026-05-01T00:02:00Z"))
        summary = store.project_event(_fill_event(symbol="MSFT.US", qty=5.0, created_at="2026-05-01T00:03:00Z"))
        self.assertEqual(summary["executed_trade_count"], 3)
        self.assertEqual(summary["total_trades"], 3)
        self.assertEqual(summary["last_fill"]["symbol"], "MSFT.US")
        self.assertEqual(summary["positions"], [])  # three fills, still no book: nothing is folded
        summary = store.project_event(_lb_event(_lb_facts(
            [_lb_row("AAPL.US", 10.0, 100.0), _lb_row("MSFT.US", 5.0, 100.0)], fill_count=3)))
        positions = {p["symbol"]: p["quantity"] for p in summary["positions"]}
        self.assertEqual(positions, {"AAPL.US": 10.0, "MSFT.US": 5.0})
        self.assertEqual((summary["executed_trade_count"], summary["total_trades"]), (3, 3))

    def test_total_trades_metric_does_not_regress_below_executed_count(self):
        store = self._store()
        store.project_event(_fill_event())
        store.project_event(_fill_event(created_at="2026-05-01T00:02:00Z"))
        # a later heartbeat carrying a stale/zero total_trades metric must not lower it
        hb = _event(event_type="heartbeat", created_at="2026-05-01T00:03:00Z")
        hb["metrics"] = {"heartbeat": 1, "total_trades": 0}
        summary = store.project_event(hb)
        # a stale total_trades=0 metric must NOT wipe the executed fill count
        self.assertEqual(summary["executed_trade_count"], 2)
        self.assertEqual(summary["total_trades"], 2)


class TestRuntimeSummaryViewerAccess(unittest.TestCase):
    """
    Validates that:
    1. Evaluator / viewer role admits GET /api/telemetry/runtime-summaries and
       GET /api/telemetry/runtime-summaries/<runtime_id> under strict tenant guard.
    2. Cross-tenant reads are rejected with 403 TENANT_FORBIDDEN.
    3. Other routes (stats, events, ingest) deny viewer role with 403 AUTH_FORBIDDEN.
    """

    @classmethod
    def setUpClass(cls):
        import os
        import time
        from services.runtime_auth_inbound import encode_jwt_hs256
        import services.telemetry.main as telemetry_main

        cls.jwt_secret = "telemetry-test-secret-at-least-32-chars-long!"
        cls._saved_env = {
            "PANTHEON_TELEMETRY_AUTH_MODE": os.environ.get("PANTHEON_TELEMETRY_AUTH_MODE"),
            "PANTHEON_TELEMETRY_JWT_SECRET": os.environ.get("PANTHEON_TELEMETRY_JWT_SECRET"),
            "PANTHEON_TELEMETRY_ALLOWED_TENANTS": os.environ.get("PANTHEON_TELEMETRY_ALLOWED_TENANTS"),
        }
        os.environ["PANTHEON_TELEMETRY_AUTH_MODE"] = "strict"
        os.environ["PANTHEON_TELEMETRY_JWT_SECRET"] = cls.jwt_secret
        os.environ["PANTHEON_TELEMETRY_ALLOWED_TENANTS"] = "tenant-alpha,tenant-dev"

        store = RuntimeSummaryProjectionStore()
        store.project_event({
            "event_id": "evt-seed-dev-1",
            "event_type": "heartbeat",
            "created_at": "2026-05-01T00:00:00Z",
            "deployment_stage": "paper",
            "environment": "paper",
            "binding_id": "rtb-seed-1",
            "runtime_id": "rt-seed-1",
            "capital_pool_id": "pool-seed-1",
            "artifact_id": "artifact-seed-1",
            "artifact_version": "1.0.0",
            "plan_id": "plan-seed-1",
            "persona_capital_binding_id": "pcb-seed-1",
            "tenant_id": "tenant-dev",
            "metrics": {"heartbeat": 1},
            "metadata": {"tenant_id": "tenant-dev"},
        })
        store.project_event({
            "event_id": "evt-seed-retired-1",
            "event_type": "runtime_retired",
            "created_at": "2026-05-01T00:00:00Z",
            "deployment_stage": "paper",
            "environment": "paper",
            "binding_id": "rtb-seed-retired",
            "runtime_id": "rt-seed-retired",
            "capital_pool_id": "pool-seed-2",
            "artifact_id": "artifact-seed-1",
            "artifact_version": "1.0.0",
            "plan_id": "plan-seed-1",
            "persona_capital_binding_id": "pcb-seed-1",
            "tenant_id": "tenant-dev",
            "metrics": {"action": "runtime_retired"},
            "metadata": {"tenant_id": "tenant-dev"},
        })

        if telemetry_main._svc is None:
            class _DummyTelemetrySvc:
                def __init__(self, s):
                    self._runtime_summary_store = s
                def list_runtime_summaries(self, tenant_id=None, include_retired=False):
                    return self._runtime_summary_store.list(
                        tenant_id=tenant_id, include_retired=include_retired
                    )
                def get_runtime_summary(self, runtime_id, tenant_id=None):
                    return self._runtime_summary_store.get(runtime_id, tenant_id=tenant_id)
                def stats(self):
                    return {"status": "ok"}
            telemetry_main._svc = _DummyTelemetrySvc(store)
            cls._did_set_svc = True
        else:
            cls._old_summary_store = getattr(telemetry_main._svc, "_runtime_summary_store", None)
            telemetry_main._svc._runtime_summary_store = store
            cls._did_set_svc = False

        cls.telemetry_main = telemetry_main
        cls.client = telemetry_main.app.test_client()

    @classmethod
    def tearDownClass(cls):
        import os
        for k, v in cls._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if getattr(cls, "_did_set_svc", False):
            cls.telemetry_main._svc = None
        elif hasattr(cls, "_old_summary_store") and cls._old_summary_store is not None:
            cls.telemetry_main._svc._runtime_summary_store = cls._old_summary_store

    def _token(self, roles=None, tenant_id="tenant-dev", allowed_tenants=None, **claims):
        import time
        from services.runtime_auth_inbound import encode_jwt_hs256

        payload = {
            "sub": "telemetry-viewer",
            "roles": roles or ["viewer"],
            "exp": int(time.time()) + 3600,
        }
        if tenant_id is not None:
            payload["tenant_id"] = tenant_id
        if allowed_tenants is not None:
            payload["allowed_tenants"] = allowed_tenants
        payload.update(claims)
        return encode_jwt_hs256(payload, secret=self.jwt_secret)

    def test_viewer_token_reads_runtime_summaries_succeeds(self):
        token = self._token(roles=["viewer"], tenant_id="tenant-dev", allowed_tenants=["tenant-dev"])
        headers = {"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-dev"}

        res_list = self.client.get("/api/telemetry/runtime-summaries", headers=headers)
        self.assertEqual(res_list.status_code, 200, res_list.get_data(as_text=True))
        data = res_list.get_json()
        self.assertGreaterEqual(data["count"], 1)

        res_item = self.client.get("/api/telemetry/runtime-summaries/rt-seed-1", headers=headers)
        self.assertEqual(res_item.status_code, 200)
        self.assertEqual(res_item.get_json()["runtime_id"], "rt-seed-1")

    def test_runtime_summaries_route_excludes_retired_unless_requested(self):
        token = self._token(roles=["viewer"], tenant_id="tenant-dev", allowed_tenants=["tenant-dev"])
        headers = {"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-dev"}

        default = self.client.get("/api/telemetry/runtime-summaries", headers=headers)
        ids = {item["runtime_id"] for item in default.get_json()["summaries"]}
        self.assertIn("rt-seed-1", ids)
        self.assertNotIn("rt-seed-retired", ids)

        explicit = self.client.get(
            "/api/telemetry/runtime-summaries?include_retired=true", headers=headers
        )
        ids = {item["runtime_id"] for item in explicit.get_json()["summaries"]}
        self.assertIn("rt-seed-retired", ids)

    def test_evaluator_viewer_token_reads_runtime_summaries_succeeds(self):
        token = self._token(
            roles=["viewer"],
            tenant_id="tenant-dev",
            allowed_tenants=["tenant-dev"],
            sub="pantheon-dev-persona-evaluator-bff-reader",
            service="pantheon-dev-persona-evaluator-bff-reader",
            scope="pantheon:dev-owner-read",
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Pantheon-Service": "control-plane-bff",
            "X-Tenant-Id": "tenant-dev",
        }
        res_list = self.client.get("/api/telemetry/runtime-summaries", headers=headers)
        self.assertEqual(res_list.status_code, 200)

    def test_viewer_token_cross_tenant_read_rejected(self):
        token = self._token(roles=["viewer"], tenant_id="tenant-dev", allowed_tenants=["tenant-dev"])
        headers = {"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-other"}
        res_cross = self.client.get("/api/telemetry/runtime-summaries", headers=headers)
        self.assertEqual(res_cross.status_code, 403)
        self.assertEqual(res_cross.get_json()["error"]["code"], "TENANT_FORBIDDEN")

    def test_viewer_token_cannot_access_non_summary_routes(self):
        token = self._token(roles=["viewer"], tenant_id="tenant-dev", allowed_tenants=["tenant-dev"])
        headers = {"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-dev"}

        res_stats = self.client.get("/api/telemetry/stats", headers=headers)
        self.assertEqual(res_stats.status_code, 403)
        self.assertEqual(res_stats.get_json()["error"]["code"], "AUTH_FORBIDDEN")

        res_event = self.client.get("/api/telemetry/events/evt-seed-dev-1", headers=headers)
        self.assertEqual(res_event.status_code, 403)
        self.assertEqual(res_event.get_json()["error"]["code"], "AUTH_FORBIDDEN")

    def test_viewer_token_cannot_ingest_telemetry(self):
        token = self._token(roles=["viewer"], tenant_id="tenant-dev", allowed_tenants=["tenant-dev"])
        headers = {"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-dev"}
        res_ingest = self.client.post("/api/telemetry/ingest", headers=headers, json={"event_id": "test"})
        self.assertEqual(res_ingest.status_code, 403)
        self.assertEqual(res_ingest.get_json()["error"]["code"], "AUTH_FORBIDDEN")



class TestRetirementEventDeliveryThroughRealAuth(unittest.TestCase):
    """runtime-manager emitter -> telemetry ingest route (real auth path)."""

    TOKEN = "telemetry-service-secret"

    def setUp(self):
        import os
        from unittest.mock import patch

        import services.telemetry.main as telemetry_main

        self.store = RuntimeSummaryProjectionStore()
        outer = self

        from services.telemetry.ingest_svc import TelemetryIngestService

        schema_path = Path(telemetry_main.__file__).parent / "telemetry_event.schema.json"
        _Svc = TelemetryIngestService(
            schema_path=str(schema_path),
            buffer_backend="memory",
            runtime_summary_store=self.store,
        )

        self._saved_svc = telemetry_main._svc
        telemetry_main._svc = _Svc
        self.addCleanup(setattr, telemetry_main, "_svc", self._saved_svc)
        run_async = patch.object(
            telemetry_main, "_run_async", lambda coro: __import__("asyncio").run(coro)
        )
        run_async.start()
        self.addCleanup(run_async.stop)
        env = patch.dict(
            os.environ,
            {
                "PANTHEON_TELEMETRY_SERVICE_TOKEN": self.TOKEN,
                "PANTHEON_TELEMETRY_SERVICE_TENANTS": "tenant-dev",
                "PANTHEON_TELEMETRY_AUTH_MODE": "strict",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.client = telemetry_main.app.test_client()

    def _sender(self, tenant_id, fail_times=0):
        from services.runtime_manager.retirement_telemetry import HttpTelemetrySender

        outer = self
        state = {"calls": 0, "statuses": []}

        class _Sender(HttpTelemetrySender):
            def __call__(self, event):
                state["calls"] += 1
                if state["calls"] <= fail_times:
                    return False  # simulated lost delivery (service restarting)
                resp = outer.client.post(
                    "/api/telemetry/ingest",
                    json=event,
                    headers={
                        "Authorization": f"Bearer {self._token}",
                        "X-Tenant-Id": self._tenant_id,
                    },
                )
                state["statuses"].append(resp.status_code)
                return resp.status_code in {200, 202}

        sender = _Sender("http://telemetry", token=self.TOKEN, tenant_id=tenant_id)
        return sender, state

    def _service(self, sender, tmp):
        from services.runtime_manager.service import RuntimeManagerService

        return RuntimeManagerService(
            store_path=Path(tmp) / "bindings.json",
            retirement_telemetry_sender=sender,
        )

    def _binding(self, binding_id="rtb-aaa000000001", runtime_id="rt-lean-001", **kw):
        from services.runtime_manager.test_runtime_binding import _base

        return _base(binding_id=binding_id, runtime_id=runtime_id, **kw)

    def _retired_ids(self, tenant="tenant-dev"):
        return {
            s["runtime_id"]
            for s in self.store.list(tenant_id=tenant, include_retired=True)
            if s.get("status") == "retired" or s.get("retired")
        }

    def test_retirement_lands_in_binding_tenant_and_is_acked(self):
        sender, state = self._sender("tenant-dev")
        with tempfile.TemporaryDirectory() as tmp:
            svc = self._service(sender, tmp)
            svc.store.create(self._binding())
            svc.retire("rtb-aaa000000001", retired_at="2026-05-16T01:00:00Z")
            meta = svc.store.get("rtb-aaa000000001").metadata
        self.assertEqual(state["statuses"], [202])
        self.assertTrue(meta["retirement_telemetry_acked_at"])
        ids = {s["runtime_id"] for s in self.store.list(tenant_id="tenant-dev")}
        self.assertNotIn("rt-lean-001", ids)
        explicit = {
            s["runtime_id"]
            for s in self.store.list(tenant_id="tenant-dev", include_retired=True)
        }
        self.assertIn("rt-lean-001", explicit)

    def test_wrong_tenant_is_rejected_and_not_acked(self):
        sender, state = self._sender("tenant-other")
        with tempfile.TemporaryDirectory() as tmp:
            svc = self._service(sender, tmp)
            svc.store.create(self._binding())
            svc.retire("rtb-aaa000000001", retired_at="2026-05-16T01:00:00Z")
            meta = svc.store.get("rtb-aaa000000001").metadata
        self.assertEqual(state["statuses"], [403])
        self.assertNotIn("retirement_telemetry_acked_at", meta)
        self.assertEqual(self.store.list(tenant_id="tenant-other", include_retired=True), [])

    def test_lost_delivery_is_recovered_by_sweep(self):
        sender, state = self._sender("tenant-dev", fail_times=1)
        with tempfile.TemporaryDirectory() as tmp:
            svc = self._service(sender, tmp)
            svc.store.create(self._binding())
            svc.retire("rtb-aaa000000001", retired_at="2026-05-16T01:00:00Z")
            self.assertNotIn(
                "retirement_telemetry_acked_at",
                svc.store.get("rtb-aaa000000001").metadata,
            )
            self.assertEqual(svc.store.list_all()[0].status, "retired")
            self.assertEqual(svc._retirement_emitter.sweep(), 1)
            self.assertEqual(svc._retirement_emitter.sweep(), 0)  # acked: no resend
        self.assertEqual(state["calls"], 2)
        self.assertEqual(state["statuses"], [202])

    def test_startup_backfill_of_already_retired_binding(self):
        sender, state = self._sender("tenant-dev")
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "bindings.json"
            from services.runtime_manager.runtime_binding import RuntimeBindingStore

            legacy = RuntimeBindingStore(path=store_path)  # no observer: pre-emitter era
            legacy.create(self._binding())
            legacy.retire("rtb-aaa000000001", retired_at="2026-05-16T01:00:00Z")
            self.assertEqual(state["calls"], 0)

            svc = self._service(sender, tmp)  # restart with persisted retired binding
            self.assertEqual(len(svc._retirement_emitter.pending()), 1)
            self.assertEqual(svc._retirement_emitter.sweep(), 1)
            self.assertEqual(svc._retirement_emitter.pending(), [])
        self.assertEqual(state["statuses"], [202])
        self.assertEqual(self._retired_ids(), {"rt-lean-001"})

    def test_sweep_is_bounded(self):
        sender, state = self._sender("tenant-dev")
        with tempfile.TemporaryDirectory() as tmp:
            svc = self._service(None, tmp)
            for i in range(3):
                svc.store.create(
                    self._binding(f"rtb-aaa00000000{i + 1}", f"rt-lean-00{i + 1}")
                )
                svc.retire(f"rtb-aaa00000000{i + 1}", retired_at="2026-05-16T01:00:00Z")
            from services.runtime_manager.retirement_telemetry import RetirementTelemetryEmitter

            emitter = RetirementTelemetryEmitter(sender, store=svc.store)
            self.assertEqual(emitter.sweep(limit=2), 2)
            self.assertEqual(emitter.sweep(limit=2), 1)


def _valuation_event(
    marks,
    *,
    event_type="pnl_snapshot",
    created_at="2026-10-21T02:36:09Z",
    binding_id="rtb-paper-001",
    event_id=None,
):
    ev = _event(event_type=event_type, created_at=created_at)
    ev["event_id"] = event_id or f"evt-val-{event_type}-{created_at}-{binding_id}"
    ev["binding_id"] = binding_id
    ev["metrics"] = {"portfolio_value": 1.0, "pnl": 0.5, "drawdown_pct": 0.0}
    ev["metadata"].update(
        {
            "valuation_method": "fill_cash_ledger_mark_to_market",
            "valuation_as_of": "2026-10-20T00:00:00Z",
            "mark_refs": marks,
        }
    )
    return ev


_RECORDED_2330_CALENDAR_EVIDENCE = {
    "authority": "Taiwan Stock Exchange 115 年10月23日休市公告 (2026-10-22)",
    "checksum": "48e8d89449b436d936cb4a25c9860141b11a838d4f873deb2717af9fd896df99",
    "coverage_end": "2026-10-28",
    "coverage_start": "2026-10-22",
    "fetched_at": "2026-10-23T07:00:39Z",
    "holidays": {
        "2026-10-23": {
            "name": "颱風全日休市 (TWSE 臨時休市公告)",
        },
        "2026-10-25": {
            "name": "臺灣光復暨金門古寧頭大捷紀念日",
        },
        "2026-10-26": {
            "name": "臺灣光復暨金門古寧頭大捷紀念日",
        },
    },
    "market": "TW",
    "source_url": "https://www.twse.com.tw/staticFiles/news/news/tsecnews/8a8216d6a0fa351b01a1638507940202.pdf",
    "timezone": "Asia/Taipei",
    "trading_days": [
        "2026-10-22",
        "2026-10-27",
        "2026-10-28",
    ],
    "venue": "TWSE",
    "version": "twse-2026-emergency-closure-20261023-v2",
}

_RECORDED_2330_LINEAGE = {
    "source_ids": [
        "tw-official:tw_price_daily:TWSE:2330:9691b8ad1b066a80",
    ],
    "connector_ids": [
        "tw-twse-tpex-official-market",
    ],
    "content_refs": [
        "tw-official://tw_price_daily/TWSE/2330/2026-10-22/9691b8ad1b066a80",
    ],
    "ingest_run_ids": [
        "ingest-e53a86463995",
    ],
}


def _default_tw_observed_at(as_of: str) -> str:
    if isinstance(as_of, str) and len(as_of) >= 10 and as_of.endswith("T00:00:00Z"):
        return f"{as_of[:10]}T06:00:00Z"
    return str(as_of)


def _mark(symbol="2330.TW", price=2405.0, as_of="2026-10-20T00:00:00Z", **extra):
    base_symbol = str(symbol or "").split(".", 1)[0]
    ref = {
        "symbol": symbol,
        "price": price,
        "as_of": as_of,
        "source_ref": "source-ingest://snapshots/mss-44f01ca7b8891e2be3fb721f",
    }
    if str(symbol or "").upper().endswith((".TW", ".TWO")):
        ref["observed_at"] = _default_tw_observed_at(as_of)
        ref["lineage"] = {
            "source_ids": [f"tw-official:tw_price_daily:TWSE:{base_symbol}:test"],
            "connector_ids": ["tw-twse-tpex-official-market"],
        }
    ref.update(extra)
    return ref


def _book_row(symbol="2330.TW", quantity=-1.0, average=2400.0, **extra):
    """A ledger book row in the shape the runtime publishes (ledger_book_from_state)."""
    row = {
        "instrument_id": f"eq:{symbol.split('.', 1)[0]}", "symbol": symbol,
        "normalised_underlying": symbol.split(".", 1)[0], "kind": "cash_share", "contract": None,
        "contract_month": None, "multiplier": 1.0, "quantity": quantity, "average_entry_price": average,
        "costs": 0.0, "realized_pnl": 0.0, "status": "open",
        "opened_session": "2026-10-20", "last_fill_session": "2026-10-20",
    }
    row.update(extra)
    return row


def _book_facts(rows, *, revision=1, fill_count=1, cash=1_000_000.0, lineage=("rtb-paper-001",), **extra):
    facts = {
        "initial_cash": 1_000_000.0, "cash": cash, "fill_count": fill_count, "ledger_revision": revision,
        "realized_pnl": 0.0, "total_costs": 0.0, "positions": [dict(r) for r in rows],
        "binding_lineage": list(lineage) if lineage else None, "turnover_by_session": {},
        "unavailable_reason": None,
    }
    facts.update(extra)
    return facts


def _book_event(rows, *, revision=1, fill_count=1, created_at="2026-10-20T01:00:00Z", event_id=None,
                event_type="runtime_state_snapshot", binding_id="rtb-paper-001", runtime_id=None,
                tenant_id=None, capital_pool_id=None, lineage=None, **facts_extra):
    """An event that publishes the runtime ledger book: the only source of positions, cost and cash."""
    ev = _event(event_type=event_type, created_at=created_at)
    ev["event_id"] = event_id or f"evt-book-{runtime_id or ''}-{binding_id}-{revision}-{created_at}"
    ev["binding_id"] = binding_id
    for key, value in (("runtime_id", runtime_id), ("tenant_id", tenant_id), ("capital_pool_id", capital_pool_id)):
        if value is not None:
            ev[key] = value
    ev["metrics"] = {"state_snapshot": 1} if event_type == "runtime_state_snapshot" else ev["metrics"]
    ev["metadata"]["account_facts"] = _book_facts(
        rows, revision=revision, fill_count=fill_count, lineage=lineage or (binding_id,), **facts_extra)
    return ev


# What the summary serves for the unmarked short of _book_row("2330.TW", -1.0, 2400.0): book fields only.
_SHORT_2330_SERVED = {
    "symbol": "2330.TW", "quantity": -1.0, "instrument_id": "eq:2330", "kind": "cash_share", "multiplier": 1.0,
    "average_price": 2400.0, "gross_realized_pnl": 0.0, "costs": 0.0, "realized_pnl": 0.0,
}


class TestValuationMarkProjection(unittest.TestCase):
    def _store(self):
        tmp = tempfile.mkdtemp()
        return RuntimeSummaryProjectionStore(path=str(Path(tmp) / "summaries.json"))

    def _short_fill(self, store):
        # The short is published by the runtime ledger book (telemetry no longer folds fills into positions).
        return store.project_event(_book_event([_book_row("2330.TW", -1.0, 2400.0)]))

    def test_fill_only_position_has_no_mark(self):
        summary = self._short_fill(self._store())
        self.assertEqual(summary["positions_source"], "ledger_book")
        self.assertEqual(summary["positions"], [_SHORT_2330_SERVED])

    def test_snapshot_marks_signed_position_with_quote_asof_not_event_time(self):
        store = self._store()
        self._short_fill(store)
        summary = store.project_event(_valuation_event([_mark()]))
        self.assertEqual(
            summary["positions"],
            [
                {
                    **_SHORT_2330_SERVED,
                    "mark_price": 2405.0,
                    "mark_as_of": "2026-10-20T00:00:00Z",
                    "mark_source_ref": "source-ingest://snapshots/mss-44f01ca7b8891e2be3fb721f",
                    "market_value": -2405.0,
                    "unrealized_pnl": -5.0,
                    "mark_observed_at": "2026-10-20T06:00:00Z",
                    "mark_lineage": {
                        "source_ids": ["tw-official:tw_price_daily:TWSE:2330:test"],
                        "connector_ids": ["tw-twse-tpex-official-market"],
                    },
                }
            ],
        )
        self.assertNotIn("currency", summary["positions"][0])

    def test_quote_currency_only_when_supplied(self):
        store = self._store()
        self._short_fill(store)
        summary = store.project_event(_valuation_event([_mark(quote_currency="TWD")]))
        self.assertEqual(summary["positions"][0]["currency"], "TWD")

    def test_heartbeat_does_not_refresh_mark_asof(self):
        store = self._store()
        self._short_fill(store)
        store.project_event(_valuation_event([_mark()]))
        hb = _event("heartbeat", created_at="2026-10-21T05:00:00Z")
        summary = store.project_event(hb)
        self.assertEqual(summary["positions"][0]["mark_as_of"], "2026-10-20T00:00:00Z")

    def test_mark_before_fill_still_joins_later_fill(self):
        store = self._store()
        store.project_event(_valuation_event([_mark()]))
        summary = self._short_fill(store)
        self.assertEqual(summary["positions"][0]["market_value"], -2405.0)

    def test_older_or_duplicate_mark_does_not_regress_accepted_mark(self):
        store = self._store()
        self._short_fill(store)
        store.project_event(_valuation_event([_mark(price=2405.0, as_of="2026-10-20T00:00:00Z")], event_id="a"))
        store.project_event(_valuation_event([_mark(price=2300.0, as_of="2026-10-19T00:00:00Z")], event_id="b"))
        summary = store.project_event(
            _valuation_event([_mark(price=1.0, as_of="2026-10-20T00:00:00Z")], event_type="drawdown_snapshot", event_id="c")
        )
        self.assertEqual(summary["positions"][0]["mark_price"], 2405.0)
        summary = store.project_event(
            _valuation_event(
                [_mark(price=2410.0, as_of="2026-10-21T00:00:00Z")],
                created_at="2026-10-21T06:30:00Z",
                event_id="d",
            )
        )
        self.assertEqual(summary["positions"][0]["mark_price"], 2410.0)
        self.assertEqual(summary["positions"][0]["mark_as_of"], "2026-10-21T00:00:00Z")

    def test_cross_symbol_mark_does_not_contaminate_position(self):
        store = self._store()
        self._short_fill(store)
        summary = store.project_event(_valuation_event([_mark(symbol="2317.TW", price=99.0)]))
        self.assertEqual(summary["positions"], [_SHORT_2330_SERVED])

    def test_invalid_or_missing_marks_stay_unavailable(self):
        store = self._store()
        self._short_fill(store)
        bad = [
            _mark(price=0),
            _mark(price=-5.0),
            _mark(price=True),
            _mark(price=float("nan")),
            _mark(as_of="2026-10-20T00:00:00"),
            {"symbol": "2330.TW", "price": 1.0, "as_of": "2026-10-20T00:00:00Z"},
        ]
        summary = store.project_event(_valuation_event(bad))
        self.assertEqual(summary["positions"], [_SHORT_2330_SERVED])
        summary = store.project_event(_valuation_event([], event_id="empty"))
        self.assertEqual(summary["positions"], [_SHORT_2330_SERVED])

    def test_binding_rollover_drops_old_binding_marks(self):
        store = self._store()
        self._short_fill(store)
        store.project_event(_valuation_event([_mark()]))
        new = _event("heartbeat", created_at="2026-10-21T10:00:00Z")
        new.update({"event_id": "evt-new", "binding_id": "rtb-paper-002"})
        new["metadata"]["runtime_binding_effective_at"] = "2026-10-21T09:59:00Z"
        summary = store.project_event(new)
        self.assertEqual(summary["binding_id"], "rtb-paper-002")
        self.assertEqual(summary.get("positions", []), [])
        self.assertNotIn("_marks_by_symbol", summary)

    def test_derived_metric_echo_does_not_carry_marks(self):
        store = self._store()
        self._short_fill(store)
        ev = _valuation_event([_mark()])
        ev["metadata"]["derived_from_threshold_evaluation"] = True
        summary = store.project_event(ev)
        self.assertEqual(summary["positions"], [_SHORT_2330_SERVED])


class TestValuationFailureProjection(unittest.TestCase):
    def _store(self):
        tmp = tempfile.mkdtemp()
        store = RuntimeSummaryProjectionStore(path=str(Path(tmp) / "summaries.json"))
        store.project_event(_book_event([_book_row("2330.TW", -1.0, 2400.0)]))
        store.project_event(_valuation_event([_mark()]))
        return store

    def _perf_heartbeat(self, at, status="marks_unavailable", **extra):
        hb = _event("heartbeat", created_at=at)
        hb["event_id"] = f"evt-hb-{at}-{status}"
        hb["metadata"]["performance_telemetry"] = {
            "status": status,
            "code": "stale_or_future_market_marks",
            "attempted_at": at,
            **extra,
        }
        return hb

    def test_failed_valuation_heartbeat_withdraws_mark_but_keeps_last_known(self):
        store = self._store()
        summary = store.project_event(self._perf_heartbeat("2026-10-21T04:00:00Z"))
        (row,) = summary["positions"]
        self.assertNotIn("mark_price", row)
        self.assertNotIn("market_value", row)
        self.assertEqual(row["mark_unavailable_reason"], "stale_or_future_market_marks")
        self.assertEqual(row["last_known_mark_price"], 2405.0)
        self.assertEqual(row["last_known_mark_as_of"], "2026-10-20T00:00:00Z")

    def test_older_failure_heartbeat_after_recovery_is_ignored(self):
        store = self._store()
        store.project_event(self._perf_heartbeat("2026-10-21T04:00:00Z"))
        store.project_event(self._perf_heartbeat("2026-10-21T05:00:00Z", status="valued"))
        summary = store.project_event(self._perf_heartbeat("2026-10-21T04:30:00Z"))
        self.assertEqual(summary["positions"][0]["mark_price"], 2405.0)

    def test_later_snapshot_clears_failure_but_older_event_does_not(self):
        store = self._store()
        store.project_event(self._perf_heartbeat("2026-10-21T09:00:00Z"))
        summary = store.project_event(
            _valuation_event(
                [_mark(price=2410.0, as_of="2026-10-21T08:00:00Z")],
                created_at="2026-10-21T08:30:00Z",
                event_id="old-event",
            )
        )
        self.assertNotIn("mark_price", summary["positions"][0])
        summary = store.project_event(
            _valuation_event(
                [_mark(price=2420.0, as_of="2026-10-21T09:59:00Z")],
                created_at="2026-10-21T10:00:00Z",
                event_id="new-event",
            )
        )
        self.assertEqual(summary["positions"][0]["mark_price"], 2420.0)

    def test_failure_scoped_to_missing_symbols(self):
        store = self._store()
        # The runtime publishes the next book revision with both positions.
        store.project_event(_book_event(
            [_book_row("2330.TW", -1.0, 2400.0), _book_row("2317.TW", 1.0, 100.0)],
            revision=2, fill_count=2, created_at="2026-10-20T01:02:00Z"))
        store.project_event(_valuation_event([_mark(symbol="2317.TW", price=101.0)], event_id="o"))
        summary = store.project_event(
            self._perf_heartbeat("2026-10-21T04:00:00Z", missing_symbols=["2330.TW"])
        )
        by_symbol = {row["symbol"]: row for row in summary["positions"]}
        self.assertNotIn("mark_price", by_symbol["2330.TW"])
        self.assertEqual(by_symbol["2317.TW"]["mark_price"], 101.0)

    def test_plain_heartbeat_after_mark_expiration_marks_position_stale(self):
        tmp = tempfile.mkdtemp()
        store = RuntimeSummaryProjectionStore(path=str(Path(tmp) / "summaries.json"))
        store.project_event(_book_event([_book_row("2330.TW", -1.0, 2400.0)], created_at="2026-10-15T01:00:00Z"))
        store.project_event(
            _valuation_event(
                [_mark(price=2405.0, as_of="2026-10-15T00:00:00Z")],
                created_at="2026-10-15T06:05:00Z",
            )
        )
        # The runtime heartbeat carries its ledger book on every beat (an unchanged revision here).
        hb = _event("heartbeat", created_at="2026-10-21T06:00:00Z")
        hb["event_id"] = "evt-hb-6d-later"
        hb["metadata"]["account_facts"] = _book_facts([_book_row("2330.TW", -1.0, 2400.0)])
        summary = store.project_event(hb)
        (row,) = summary["positions"]
        self.assertNotIn("mark_price", row)
        self.assertNotIn("market_value", row)
        self.assertTrue(row["mark_stale"])
        self.assertEqual(row["last_known_mark_price"], 2405.0)
        self.assertEqual(row["last_known_mark_as_of"], "2026-10-15T00:00:00Z")
        self.assertEqual(
            row["last_known_mark_source_ref"],
            "source-ingest://snapshots/mss-44f01ca7b8891e2be3fb721f",
        )

    def test_out_of_order_failure_heartbeat_before_newer_snapshot_is_ignored(self):
        store = self._store()
        store.project_event(
            _valuation_event(
                [_mark(price=2420.0, as_of="2026-10-21T09:59:00Z")],
                created_at="2026-10-21T10:00:00Z",
                event_id="snap-10",
            )
        )
        summary = store.project_event(self._perf_heartbeat("2026-10-21T09:30:00Z"))
        self.assertEqual(summary["positions"][0]["mark_price"], 2420.0)

    def test_h12_76062_owner_dto_governed_calendar_enrichment_and_negatives(self):
        tmp = tempfile.mkdtemp()
        store = RuntimeSummaryProjectionStore(path=str(Path(tmp) / "summaries.json"))
        binding_id = "rb-eea1cd16cf3745479f42e8b4440b3c27"
        runtime_id = "rt-eb295fe2"
        source_ref = "source-ingest://snapshots/mss-ff49b0e9e567bba38063946a"

        def _h12_event(event_type, created_at, *, event_id, metrics=None, metadata=None, b_id=binding_id, r_id=runtime_id):
            ev = _event(event_type=event_type, created_at=created_at)
            ev["event_id"] = event_id
            ev["runtime_id"] = r_id
            ev["binding_id"] = b_id
            ev["metrics"] = dict(metrics or {})
            ev["metadata"].update(metadata or {})
            return ev

        # The runtime heartbeat carries its ledger book on every beat.
        _h12_facts = _book_facts([_book_row("2330.TW", -2.0, 2400.0)], lineage=(binding_id,))

        # 1. Reproduce pre-fix 76062 state: book of -2.0 on 2330.TW, mark_refs without provenance,
        # and later heartbeat on 2026-10-25T21:41:42Z results in mark_stale=True.
        store.project_event(
            _h12_event(
                "runtime_state_snapshot",
                "2026-10-20T02:27:49Z",
                event_id="evt-h12-book-1",
                metrics={"state_snapshot": 1},
                metadata={"account_facts": _h12_facts},
            )
        )
        store.project_event(
            _h12_event(
                "pnl_snapshot",
                "2026-10-22T06:00:00Z",
                event_id="evt-h12-pnl-legacy",
                metrics={"pnl": 30.0, "portfolio_value": 100030.0},
                metadata={
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "valuation_as_of": "2026-10-22T00:00:00Z",
                    "mark_refs": [
                        {
                            "symbol": "2330.TW",
                            "price": 2385.0,
                            "as_of": "2026-10-22T00:00:00Z",
                            "source_ref": source_ref,
                        }
                    ],
                },
            )
        )
        legacy_summary = store.project_event(
            _h12_event(
                "heartbeat",
                "2026-10-25T21:41:42Z",
                event_id="evt-h12-hb-oct25",
                metrics={"heartbeat": 1},
                metadata={"account_facts": _h12_facts},
            )
        )
        self.assertEqual(
            legacy_summary["positions"],
            [
                {
                    **_SHORT_2330_SERVED,
                    "quantity": -2.0,
                    "mark_stale": True,
                    "last_known_mark_price": 2385.0,
                    "last_known_mark_as_of": "2026-10-22T00:00:00Z",
                    "last_known_mark_source_ref": source_ref,
                }
            ],
        )

        # 2. Reject invalid same-as_of enrichment attempts (different price, different source_ref,
        # untrusted pin, non-official lineage, malformed calendar).
        for bad_case, bad_ref in (
            (
                "different_price",
                {
                    "symbol": "2330.TW",
                    "price": 9999.0,
                    "as_of": "2026-10-22T00:00:00Z",
                    "source_ref": source_ref,
                    "observed_at": "2026-10-23T12:29:54Z",
                    "lineage": _RECORDED_2330_LINEAGE,
                    "calendar_evidence": _RECORDED_2330_CALENDAR_EVIDENCE,
                },
            ),
            (
                "different_source",
                {
                    "symbol": "2330.TW",
                    "price": 2385.0,
                    "as_of": "2026-10-22T00:00:00Z",
                    "source_ref": "source-ingest://snapshots/other",
                    "observed_at": "2026-10-23T12:29:54Z",
                    "lineage": _RECORDED_2330_LINEAGE,
                    "calendar_evidence": _RECORDED_2330_CALENDAR_EVIDENCE,
                },
            ),
            (
                "untrusted_pin",
                {
                    "symbol": "2330.TW",
                    "price": 2385.0,
                    "as_of": "2026-10-22T00:00:00Z",
                    "source_ref": source_ref,
                    "observed_at": "2026-10-23T12:29:54Z",
                    "lineage": _RECORDED_2330_LINEAGE,
                    "calendar_evidence": {
                        **_RECORDED_2330_CALENDAR_EVIDENCE,
                        "version": "twse-2026-untrusted-v99",
                    },
                },
            ),
            (
                "non_official_lineage",
                {
                    "symbol": "2330.TW",
                    "price": 2385.0,
                    "as_of": "2026-10-22T00:00:00Z",
                    "source_ref": source_ref,
                    "observed_at": "2026-10-23T12:29:54Z",
                    "lineage": {"source_ids": ["yahoo:2330"], "connector_ids": ["yahoo"]},
                    "calendar_evidence": _RECORDED_2330_CALENDAR_EVIDENCE,
                },
            ),
            (
                "malformed_calendar",
                {
                    "symbol": "2330.TW",
                    "price": 2385.0,
                    "as_of": "2026-10-22T00:00:00Z",
                    "source_ref": source_ref,
                    "observed_at": "2026-10-23T12:29:54Z",
                    "lineage": _RECORDED_2330_LINEAGE,
                    "calendar_evidence": "not-a-dict",
                },
            ),
        ):
            with self.subTest(bad_case=bad_case):
                rejected_summary = store.project_event(
                    _h12_event(
                        "pnl_snapshot",
                        "2026-10-25T21:42:00Z",
                        event_id=f"evt-h12-bad-{bad_case}",
                        metrics={"pnl": 30.0, "portfolio_value": 100030.0},
                        metadata={"mark_refs": [bad_ref]},
                    )
                )
                self.assertTrue(rejected_summary["positions"][0].get("mark_stale"))
                self.assertNotIn("mark_price", rejected_summary["positions"][0])

        # 3. Same-as_of unchanged-sample snapshot carrying genuine governed calendar evidence
        # enriches _marks_by_symbol and projects active mark_price/market_value without changing as_of.
        valid_gov_ref = {
            "symbol": "2330.TW",
            "price": 2385.0,
            "as_of": "2026-10-22T00:00:00Z",
            "source_ref": source_ref,
            "observed_at": "2026-10-23T12:29:54Z",
            "lineage": _RECORDED_2330_LINEAGE,
            "calendar_evidence": _RECORDED_2330_CALENDAR_EVIDENCE,
        }
        enriched_summary = store.project_event(
            _h12_event(
                "pnl_snapshot",
                "2026-10-25T21:43:00Z",
                event_id="evt-h12-pnl-gov",
                metrics={"pnl": 30.0, "portfolio_value": 100030.0},
                metadata={
                    "valuation_method": "fill_cash_ledger_mark_to_market",
                    "valuation_as_of": "2026-10-22T00:00:00Z",
                    "mark_refs": [valid_gov_ref],
                },
            )
        )
        (pos,) = enriched_summary["positions"]
        self.assertNotIn("mark_stale", pos)
        self.assertEqual(pos["symbol"], "2330.TW")
        self.assertEqual(pos["quantity"], -2.0)
        self.assertEqual(pos["mark_price"], 2385.0)
        self.assertEqual(pos["market_value"], -4770.0)
        self.assertEqual(pos["mark_as_of"], "2026-10-22T00:00:00Z")
        self.assertEqual(pos["mark_source_ref"], source_ref)
        self.assertEqual(pos["mark_observed_at"], "2026-10-23T12:29:54Z")
        self.assertEqual(pos["mark_lineage"], _RECORDED_2330_LINEAGE)
        self.assertEqual(pos["mark_calendar_evidence"], _RECORDED_2330_CALENDAR_EVIDENCE)

        # 4. Subsequent drawdown_snapshot with identical evidence is idempotent;
        # regression attempts (older observed_at or dropped calendar_evidence) do not regress it.
        dup_summary = store.project_event(
            _h12_event(
                "drawdown_snapshot",
                "2026-10-25T21:43:00Z",
                event_id="evt-h12-dd-gov",
                metrics={"drawdown_pct": 0.0, "portfolio_value": 100030.0},
                metadata={"mark_refs": [valid_gov_ref]},
            )
        )
        self.assertEqual(dup_summary["positions"], enriched_summary["positions"])

        regress_no_cal = dict(valid_gov_ref)
        regress_no_cal.pop("calendar_evidence")
        after_regress = store.project_event(
            _h12_event(
                "pnl_snapshot",
                "2026-10-25T21:44:00Z",
                event_id="evt-h12-regress-no-cal",
                metrics={"pnl": 30.0},
                metadata={"mark_refs": [regress_no_cal]},
            )
        )
        self.assertEqual(after_regress["positions"][0]["mark_price"], 2385.0)
        self.assertEqual(
            after_regress["positions"][0]["mark_calendar_evidence"]["version"],
            "twse-2026-emergency-closure-20261023-v2",
        )

        # 5. Missed trading session after Tuesday 2026-10-27 13:30 Asia/Taipei close (05:30Z)
        # marks the Oct 22 quote stale even with governed holiday calendar.
        after_tuesday_close = store.project_event(
            _h12_event(
                "heartbeat",
                "2026-10-27T05:31:00Z",
                event_id="evt-h12-hb-oct27-after-close",
                metrics={"heartbeat": 1},
                metadata={"account_facts": _h12_facts},
            )
        )
        (stale_pos,) = after_tuesday_close["positions"]
        self.assertTrue(stale_pos["mark_stale"])
        self.assertNotIn("mark_price", stale_pos)
        self.assertNotIn("market_value", stale_pos)
        self.assertEqual(stale_pos["last_known_mark_as_of"], "2026-10-22T00:00:00Z")
        self.assertEqual(stale_pos["last_known_mark_observed_at"], "2026-10-23T12:29:54Z")


class TestCommittedCloseFinancialConsistency(unittest.TestCase):
    """Runtime ledger fill_count must govern whether fill-derived positions are current."""

    def _store(self):
        return RuntimeSummaryProjectionStore(
            path=str(Path(tempfile.mkdtemp()) / "summaries.json")
        )

    @staticmethod
    def _snapshot(event_type, *, created_at, fill_count, pnl=-15.0, drawdown=0.00015):
        event = _event(event_type, created_at=created_at)
        event["event_id"] = f"evt-{event_type}-{created_at}"
        event["metrics"] = {
            "pnl": pnl,
            "drawdown_pct": drawdown,
            "portfolio_value": 100000.0 + pnl,
            "initial_cash": 100000.0,
            "cash": 99985.0,
            "fill_count": fill_count,
        }
        return event

    def _open_short(self, store):
        store.project_event(
            _fill_event(symbol="2330.TW", qty=-1.0, price=2385.0, created_at="2026-10-27T01:43:10Z")
        )

    def _flat_book_event(self, *, created_at="2026-10-27T13:03:00Z", fill_count=2, n=1):
        # The real hosted ledger after the close: fill_count=2, holdings={}, cash=99985 (a closed segment row).
        closed = _lb_row("2330.TW", 0.0, 2385.0, realized_pnl=-15.0)
        return _lb_event(
            _lb_facts([closed], revision=fill_count, cash=99985.0, fill_count=fill_count, realized_pnl=-15.0),
            n=n, created_at=created_at)

    def test_missing_close_fill_event_is_resolved_by_the_published_flat_book(self):
        store = self._store()
        self._open_short(store)
        # Before the book arrives the lone fill folds into nothing: the summary refuses to show a position.
        summary = store.project_event(
            self._snapshot("pnl_snapshot", created_at="2026-10-27T13:03:00Z", fill_count=2)
        )
        self.assertEqual(summary["positions"], [])
        self.assertIsNone(summary["position_count"])
        self.assertEqual(summary["positions_status"], "unavailable")
        self.assertEqual(summary["positions_unavailable_reason"], "ledger_book_missing")
        summary = store.project_event(
            self._snapshot("drawdown_snapshot", created_at="2026-10-27T13:03:00Z", fill_count=2)
        )
        self.assertEqual(summary["ledger_fill_count"], 2)
        self.assertEqual(summary["positions"], [])
        self.assertIsNone(summary["position_count"])
        # The close fill event was never delivered; the runtime's book (fill_count 2) says the account is flat.
        summary = store.project_event(self._flat_book_event())
        self.assertEqual(summary["positions_source"], "ledger_book")
        self.assertEqual(summary["positions"], [])
        self.assertEqual(summary["position_count"], 0)
        self.assertNotIn("positions_status", summary)
        self.assertNotIn("positions_unavailable_reason", summary)
        self.assertEqual(summary["executed_trade_count"], 2)  # max(1 counted fill event, book fill_count 2)
        self.assertEqual(summary["ledger_fill_count"], 2)
        # Authoritative ledger financials are still presented.
        self.assertEqual(summary["pnl"], -15.0)
        self.assertEqual(summary["drawdown"], 0.00015)

    def test_close_fill_event_arriving_after_the_flat_book_is_counted_once(self):
        store = self._store()
        self._open_short(store)
        store.project_event(
            self._snapshot("pnl_snapshot", created_at="2026-10-27T13:03:00Z", fill_count=2)
        )
        store.project_event(self._flat_book_event())
        summary = store.project_event(
            _fill_event(symbol="2330.TW", qty=1.0, price=2400.0, created_at="2026-10-27T13:01:35Z")
        )
        self.assertEqual(summary["executed_trade_count"], 2)
        self.assertEqual(summary["positions"], [])
        self.assertEqual(summary["position_count"], 0)
        self.assertNotIn("positions_status", summary)
        self.assertEqual(summary["pnl"], -15.0)

    def test_unchanged_heartbeat_fill_count_never_builds_positions_without_a_book(self):
        # Historical shape: stored summary has fill1/short1 and the runtime
        # ledger is flat and unchanged, so no new pnl/drawdown snapshot exists.
        store = self._store()
        self._open_short(store)
        heartbeat = _event("heartbeat", created_at="2026-10-27T13:05:00Z")
        heartbeat["event_id"] = "evt-hb-unchanged"
        heartbeat["metadata"] = {
            **(heartbeat.get("metadata") or {}),
            "performance_telemetry": {
                "status": "unchanged",
                "code": "performance_sample_unchanged",
                "fill_count": 2,
            },
        }
        summary = store.project_event(heartbeat)
        self.assertEqual(summary["ledger_fill_count"], 2)
        self.assertEqual(summary["positions"], [])
        self.assertIsNone(summary["position_count"])
        self.assertEqual(summary["positions_status"], "unavailable")
        self.assertEqual(summary["positions_unavailable_reason"], "ledger_book_missing")
        # No fabricated fill or financials.
        self.assertEqual(summary["executed_trade_count"], 1)
        self.assertNotIn("pnl", summary)
        # The book the runtime publishes next upgrades the stored summary to the flat account.
        summary = store.project_event(self._flat_book_event(created_at="2026-10-27T13:06:00Z"))
        self.assertEqual((summary["positions"], summary["position_count"]), ([], 0))
        self.assertNotIn("positions_status", summary)

    def test_consistent_fill_count_does_not_flag_positions(self):
        store = self._store()
        self._open_short(store)
        summary = store.project_event(
            self._snapshot("pnl_snapshot", created_at="2026-10-27T01:44:00Z", fill_count=1, pnl=0.0, drawdown=0.0)
        )
        summary = store.project_event(_lb_event(
            _lb_facts([_lb_row("2330.TW", -1.0, 2385.0)], fill_count=1, cash=102385.0),
            created_at="2026-10-27T01:44:00Z"))
        self.assertNotIn("positions_status", summary)
        self.assertEqual(summary["position_count"], 1)
        self.assertEqual(summary["positions"][0]["quantity"], -1.0)

    def test_missing_financial_inputs_stay_unavailable_not_zero(self):
        store = self._store()
        summary = store.project_event(_event("heartbeat", created_at="2026-10-27T13:03:00Z"))
        for key in ("pnl", "drawdown", "sharpe_ratio"):
            self.assertNotIn(key, summary)
        self.assertNotIn("ledger_fill_count", summary)


# Frozen real inputs (read-only owner GETs, tenant-dev paper, 2026-10-27).
#   summary  <- financial-inputs-after-d551-release-20261028.json
#               sha256 d113f567ea3d3f39596c90bb3649005b3440832d943fbf0aa92b917d3bc0d3a5
#               (financial_owner_read.summaries[0], runtime rt-81e2f12f, d551 projector)
#   heartbeat <- financial-original-heartbeat-owner-proof-20261028.json
#               sha256 2bb54a980565569eaf7abeb1eadf0ee065b3e2e6e41f39c798e9d15ad337898f
#               (event cb71a62f-d073-496c-82b4-336cf1b50b6b)
# Persisted ledger (sha256 a8929fb5...a0a32): fill_count=2, holdings={}, cash=99985.
_REAL_D551_SUMMARY = json.loads(r"""
{
    "_binding_boundary_at": "2026-10-27T01:42:12Z",
    "_binding_boundary_source": "metadata.runtime_binding_effective_at",
    "_binding_effective_at": "2026-10-27T01:42:12Z",
    "_binding_effective_source": "metadata.runtime_binding_effective_at",
    "_binding_first_event_at": "2026-10-27T01:42:26Z",
    "_binding_latest_event_at": "2026-10-27T19:54:11Z",
    "_marks_by_symbol": {
        "2330.TW": {
            "as_of": "2026-10-27T00:00:00Z",
            "binding_id": "rb-ebd0dfbd7e10438ebf25d9cc4f6f3292",
            "calendar_evidence": {
                "authority": "Taiwan Stock Exchange 115 年10月23日休市公告 (2026-10-22)",
                "checksum": "48e8d89449b436d936cb4a25c9860141b11a838d4f873deb2717af9fd896df99",
                "coverage_end": "2026-10-28",
                "coverage_start": "2026-10-22",
                "fetched_at": "2026-10-23T07:00:39Z",
                "holidays": {
                    "2026-10-23": {
                        "name": "颱風全日休市 (TWSE 臨時休市公告)"
                    },
                    "2026-10-25": {
                        "name": "臺灣光復暨金門古寧頭大捷紀念日"
                    },
                    "2026-10-26": {
                        "name": "臺灣光復暨金門古寧頭大捷紀念日"
                    }
                },
                "market": "TW",
                "source_url": "https://www.twse.com.tw/staticFiles/news/news/tsecnews/8a8216d6a0fa351b01a1638507940202.pdf",
                "timezone": "Asia/Taipei",
                "trading_days": [
                    "2026-10-22",
                    "2026-10-27",
                    "2026-10-28"
                ],
                "venue": "TWSE",
                "version": "twse-2026-emergency-closure-20261023-v2"
            },
            "lineage": {
                "connector_ids": [
                    "tw-twse-tpex-official-market"
                ],
                "content_refs": [
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-12/b7cccaadeb0de836",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-13/fa96f9c7d494cd4b",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-14/3fdfa78a63cc6d7d",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-17/be1c4fec958d482d",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-18/6f629e3bdaa4d52b",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-19/5257e4b094f61680",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-20/4d265a41afde9033",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-21/c15db3967fe11de8",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-24/3521c8e4c5014967",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-25/ae55e73ad36f33d5",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-26/34cb2f6fafcb1fb9",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-27/58e5badefcb24b26",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-28/8908237b6ac95ed9",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-31/9ce71bc7f3123ad9",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-01/6450635b77534ef3",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-02/7e3e16125d62c8e2",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-03/11d3e2b9da811052",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-04/c8babce8ba646574",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-07/469fa93787137ead",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-08/820530d545bb5c38",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-09/ea38784557eda681",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-10/a63257be0d676e8a",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-11/1d6dab1e84b80fdb",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-14/f68a82442a25756c",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-15/0b4d1f4c49e30fd9",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-16/0a8ac12f9dd41fe4",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-17/37806df652ed08ad",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-18/bf5f15a59e19ad0a",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-21/fc286d5a7640de26",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-22/e759774fff2be04d",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-23/238532f02e22165f",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-24/05bca2967dc31336",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-29/523257279b4c61f2",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-30/47104356c7fb192a",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-01/53fc49a2eabe1a60",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-02/53197c0eb80d9a79",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-05/94715490491f5d22",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-06/e961087e0abb112e",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-07/baa9a905ee4c2e18",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-08/d431e8abd8d642af",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-12/87f48a6834d99cb2",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-13/a2eb8eb547ae72d5",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-14/ec38df8985de48ce",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-15/e4b598d99f084c19",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-16/d3fcadde497d307e",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-19/377207ae9cea98d3",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-20/25371c27f3a02a70",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-21/dd391cb2bc59b2c6",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-22/9691b8ad1b066a80",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-27/87dff0f47fd344e7"
                ],
                "ingest_run_ids": [
                    "ingest-06e31af273c7",
                    "ingest-0bd36c20aa94",
                    "ingest-165e0a945a5e",
                    "ingest-207617dd7ceb",
                    "ingest-38c8baa26a52",
                    "ingest-67efeabf184f",
                    "ingest-72b7157bf39f",
                    "ingest-84555a4c38a4",
                    "ingest-be034098f497",
                    "ingest-c416f857e4fa",
                    "ingest-e53a86463995"
                ],
                "source_ids": [
                    "tw-official:tw_price_daily:TWSE:2330:05bca2967dc31336",
                    "tw-official:tw_price_daily:TWSE:2330:0a8ac12f9dd41fe4",
                    "tw-official:tw_price_daily:TWSE:2330:0b4d1f4c49e30fd9",
                    "tw-official:tw_price_daily:TWSE:2330:11d3e2b9da811052",
                    "tw-official:tw_price_daily:TWSE:2330:1d6dab1e84b80fdb",
                    "tw-official:tw_price_daily:TWSE:2330:238532f02e22165f",
                    "tw-official:tw_price_daily:TWSE:2330:25371c27f3a02a70",
                    "tw-official:tw_price_daily:TWSE:2330:34cb2f6fafcb1fb9",
                    "tw-official:tw_price_daily:TWSE:2330:3521c8e4c5014967",
                    "tw-official:tw_price_daily:TWSE:2330:377207ae9cea98d3",
                    "tw-official:tw_price_daily:TWSE:2330:37806df652ed08ad",
                    "tw-official:tw_price_daily:TWSE:2330:3fdfa78a63cc6d7d",
                    "tw-official:tw_price_daily:TWSE:2330:469fa93787137ead",
                    "tw-official:tw_price_daily:TWSE:2330:47104356c7fb192a",
                    "tw-official:tw_price_daily:TWSE:2330:4d265a41afde9033",
                    "tw-official:tw_price_daily:TWSE:2330:523257279b4c61f2",
                    "tw-official:tw_price_daily:TWSE:2330:5257e4b094f61680",
                    "tw-official:tw_price_daily:TWSE:2330:53197c0eb80d9a79",
                    "tw-official:tw_price_daily:TWSE:2330:53fc49a2eabe1a60",
                    "tw-official:tw_price_daily:TWSE:2330:58e5badefcb24b26",
                    "tw-official:tw_price_daily:TWSE:2330:6450635b77534ef3",
                    "tw-official:tw_price_daily:TWSE:2330:6f629e3bdaa4d52b",
                    "tw-official:tw_price_daily:TWSE:2330:7e3e16125d62c8e2",
                    "tw-official:tw_price_daily:TWSE:2330:820530d545bb5c38",
                    "tw-official:tw_price_daily:TWSE:2330:87dff0f47fd344e7",
                    "tw-official:tw_price_daily:TWSE:2330:87f48a6834d99cb2",
                    "tw-official:tw_price_daily:TWSE:2330:8908237b6ac95ed9",
                    "tw-official:tw_price_daily:TWSE:2330:94715490491f5d22",
                    "tw-official:tw_price_daily:TWSE:2330:9691b8ad1b066a80",
                    "tw-official:tw_price_daily:TWSE:2330:9ce71bc7f3123ad9",
                    "tw-official:tw_price_daily:TWSE:2330:a2eb8eb547ae72d5",
                    "tw-official:tw_price_daily:TWSE:2330:a63257be0d676e8a",
                    "tw-official:tw_price_daily:TWSE:2330:ae55e73ad36f33d5",
                    "tw-official:tw_price_daily:TWSE:2330:b7cccaadeb0de836",
                    "tw-official:tw_price_daily:TWSE:2330:baa9a905ee4c2e18",
                    "tw-official:tw_price_daily:TWSE:2330:be1c4fec958d482d",
                    "tw-official:tw_price_daily:TWSE:2330:bf5f15a59e19ad0a",
                    "tw-official:tw_price_daily:TWSE:2330:c15db3967fe11de8",
                    "tw-official:tw_price_daily:TWSE:2330:c8babce8ba646574",
                    "tw-official:tw_price_daily:TWSE:2330:d3fcadde497d307e",
                    "tw-official:tw_price_daily:TWSE:2330:d431e8abd8d642af",
                    "tw-official:tw_price_daily:TWSE:2330:dd391cb2bc59b2c6",
                    "tw-official:tw_price_daily:TWSE:2330:e4b598d99f084c19",
                    "tw-official:tw_price_daily:TWSE:2330:e759774fff2be04d",
                    "tw-official:tw_price_daily:TWSE:2330:e961087e0abb112e",
                    "tw-official:tw_price_daily:TWSE:2330:ea38784557eda681",
                    "tw-official:tw_price_daily:TWSE:2330:ec38df8985de48ce",
                    "tw-official:tw_price_daily:TWSE:2330:f68a82442a25756c",
                    "tw-official:tw_price_daily:TWSE:2330:fa96f9c7d494cd4b",
                    "tw-official:tw_price_daily:TWSE:2330:fc286d5a7640de26"
                ]
            },
            "observed_at": "2026-10-27T13:00:38Z",
            "price": 2400.0,
            "source_ref": "source-ingest://snapshots/mss-6c6e5f3d50b58e4304aff864"
        }
    },
    "_positions_by_symbol": {
        "2330.TW": -1.0
    },
    "_valuation_attempt_at": "2026-10-27T19:54:11Z",
    "aggregate_id": "tj_f1ec4785-e662-5af2-9e84-fb7d28d0440b",
    "aggregate_type": "trade_journey",
    "artifact_id": "artifact-persona-paper-d63a91e1b498113c5ddb",
    "artifact_version": "1.0.0",
    "authority_refs": {
        "authority_source": "runtime_binding",
        "persona_id": "persona-34c856860d59d103760c",
        "runtime_mode": "paper",
        "runtime_role": "pantheon-lean-paper-runtime",
        "write_owner": "runtime-manager"
    },
    "avg_slippage_bps": 0.0,
    "avg_slippage_bps_at": "2026-10-27T13:01:55Z",
    "avg_slippage_bps_binding_id": "rb-ebd0dfbd7e10438ebf25d9cc4f6f3292",
    "binding_id": "rb-ebd0dfbd7e10438ebf25d9cc4f6f3292",
    "broker_status": "not_applicable",
    "capital_pool_id": "pool-persona-paper-d63a91e1b498113c5ddb",
    "causal_parent_id": "76f4a001-22f0-5452-b56b-5dd7d4da3f31",
    "collected_at": "2026-10-27T19:54:11Z",
    "connectivity_status": "connected",
    "correlation_envelope": {
        "causation_event_id": "76f4a001-22f0-5452-b56b-5dd7d4da3f31",
        "correlation_id": "0a9107ea-7bde-57ab-ad24-a63bf4fce802",
        "environment": "paper",
        "event_id": "a07ea9b8-2c97-4506-b4c4-086d26184485",
        "event_time": "2026-10-27T13:02:38Z",
        "journey_id": "tj_f1ec4785-e662-5af2-9e84-fb7d28d0440b",
        "producer": "execution.paper_runtime",
        "producer_revision": 1,
        "received_at": "2026-10-27T13:02:38Z",
        "schema_version": "trade-journey-envelope/1",
        "tenant_id": "tenant-dev",
        "trace_id": "ad4de3d0-cbbe-588e-a6ce-d7eee583e095"
    },
    "deployment_plan_id": "plan-persona-paper-d63a91e1b498113c5ddb",
    "deployment_stage": "paper",
    "drawdown": 0.00015,
    "drawdown_at": "2026-10-27T13:01:35Z",
    "drawdown_binding_id": "rb-ebd0dfbd7e10438ebf25d9cc4f6f3292",
    "environment": "paper",
    "event_delivery_lag_ms": 57.151,
    "executed_trade_count": 1,
    "execution_mode": "paper",
    "fill_rate": 0.0,
    "fill_rate_at": "2026-10-27T13:02:38Z",
    "fill_rate_binding_id": "rb-ebd0dfbd7e10438ebf25d9cc4f6f3292",
    "health_summary": {
        "bridge": "not_applicable",
        "broker": "not_applicable",
        "paper_runtime": "ok",
        "telemetry": "ok"
    },
    "id": "rt-81e2f12f",
    "journey_id": "tj_f1ec4785-e662-5af2-9e84-fb7d28d0440b",
    "last_event_at": "2026-10-27T19:54:11Z",
    "last_event_id": "cb71a62f-d073-496c-82b4-336cf1b50b6b",
    "last_event_type": "heartbeat",
    "last_fill": {
        "action": "SELL",
        "at": "2026-10-27T01:43:10Z",
        "fill_price": 2385.0,
        "quantity": -1.0,
        "submitted_to_broker": true,
        "symbol": "2330.TW"
    },
    "last_heartbeat_at": "2026-10-27T19:54:11Z",
    "last_heartbeat_event_id": "cb71a62f-d073-496c-82b4-336cf1b50b6b",
    "last_lifecycle_identity": {
        "aggregate_id": "tj_f1ec4785-e662-5af2-9e84-fb7d28d0440b",
        "aggregate_type": "trade_journey",
        "artifact_id": "artifact-persona-paper-d63a91e1b498113c5ddb",
        "artifact_version": "1.0.0",
        "authority_refs": {
            "authority_source": "runtime_binding",
            "persona_id": "persona-34c856860d59d103760c",
            "runtime_mode": "paper",
            "runtime_role": "pantheon-lean-paper-runtime",
            "write_owner": "runtime-manager"
        },
        "binding_id": "rb-ebd0dfbd7e10438ebf25d9cc4f6f3292",
        "capital_pool_id": "pool-persona-paper-d63a91e1b498113c5ddb",
        "causal_parent_id": "76f4a001-22f0-5452-b56b-5dd7d4da3f31",
        "correlation_envelope": {
            "causation_event_id": "76f4a001-22f0-5452-b56b-5dd7d4da3f31",
            "correlation_id": "0a9107ea-7bde-57ab-ad24-a63bf4fce802",
            "environment": "paper",
            "event_id": "a07ea9b8-2c97-4506-b4c4-086d26184485",
            "event_time": "2026-10-27T13:02:38Z",
            "journey_id": "tj_f1ec4785-e662-5af2-9e84-fb7d28d0440b",
            "producer": "execution.paper_runtime",
            "producer_revision": 1,
            "received_at": "2026-10-27T13:02:38Z",
            "schema_version": "trade-journey-envelope/1",
            "tenant_id": "tenant-dev",
            "trace_id": "ad4de3d0-cbbe-588e-a6ce-d7eee583e095"
        },
        "created_at": "2026-10-27T13:02:38Z",
        "deployment_stage": "paper",
        "environment": "paper",
        "event_id": "a07ea9b8-2c97-4506-b4c4-086d26184485",
        "event_type": "paper_order_simulated",
        "execution_mode": "paper",
        "journey_id": "tj_f1ec4785-e662-5af2-9e84-fb7d28d0440b",
        "loop_run_id": "lr-run-rb-ebd0dfbd7e10438ebf25d9cc4f6f3292-6686495046b6c023b19ae417",
        "metadata": {
            "binding_id": "rb-ebd0dfbd7e10438ebf25d9cc4f6f3292",
            "broker_submission_status": "not_submitted_signal_filtered",
            "capital_scale_pct": 0,
            "causal_parent_id": "76f4a001-22f0-5452-b56b-5dd7d4da3f31",
            "computed_quantity": 0.0,
            "correlation_envelope": {
                "causation_event_id": "d8f11f2f-bd3f-4621-bc29-8f8135ff7b6c",
                "correlation_id": "0a9107ea-7bde-57ab-ad24-a63bf4fce802",
                "environment": "paper",
                "event_id": "76f4a001-22f0-5452-b56b-5dd7d4da3f31",
                "event_time": "2026-10-27T13:01:32Z",
                "journey_id": "tj_f1ec4785-e662-5af2-9e84-fb7d28d0440b",
                "producer": "execution.paper_runtime",
                "producer_revision": 1,
                "received_at": "2026-10-27T13:01:32Z",
                "schema_version": "trade-journey-envelope/1",
                "tenant_id": "tenant-dev",
                "trace_id": "ad4de3d0-cbbe-588e-a6ce-d7eee583e095"
            },
            "decision_status": "no_order",
            "environment": "paper",
            "execution_fence_status": "in_progress",
            "filter_reason": "execution_in_progress_elsewhere",
            "is_real_capital": false,
            "is_real_order": false,
            "journey_id": "tj_f1ec4785-e662-5af2-9e84-fb7d28d0440b",
            "loop_run_id": "lr-run-rb-ebd0dfbd7e10438ebf25d9cc4f6f3292-6686495046b6c023b19ae417",
            "market_price": 2400.0,
            "market_price_as_of": "2026-10-27T00:00:00Z",
            "market_price_source": "source-ingest://snapshots/mss-6c6e5f3d50b58e4304aff864",
            "noop_reason": "execution_in_progress_elsewhere",
            "order_status": "not_submitted",
            "order_type": "MARKET",
            "persona_id": "persona-34c856860d59d103760c",
            "price": 2400.0,
            "quantity_type": "SHARES",
            "requested_quantity": 1.0,
            "run_id": "run-rb-ebd0dfbd7e10438ebf25d9cc4f6f3292-6686495046b6c023b19ae417",
            "runtime_binding_effective_at": "2026-10-27T01:42:12Z",
            "runtime_package": "paper_execution_runtime",
            "runtime_role": "pantheon-lean-paper-runtime",
            "sequence_no": 6,
            "signal_id": "sig-6686495046b6c023b19ae417e55399f8",
            "sim_fill_flag": false,
            "source_mode": "live",
            "source_worker": "paper-signal-producer",
            "strategy_id": "strategy-persona-d63a91e1b498113c5ddb",
            "submitted_to_broker": false,
            "symbol": "2330.TW",
            "tenant_id": "tenant-dev"
        },
        "persona_capital_binding_id": "pcb-persona-paper-d63a91e1b498113c5ddb",
        "plan_id": "plan-persona-paper-d63a91e1b498113c5ddb",
        "run_id": "run-rb-ebd0dfbd7e10438ebf25d9cc4f6f3292-6686495046b6c023b19ae417",
        "runtime_id": "rt-81e2f12f",
        "sequence_no": 6,
        "signal_id": "sig-6686495046b6c023b19ae417e55399f8",
        "source_mode": "live",
        "target": {
            "artifact_type": "execution_bundle",
            "artifact_version": "1.0.0",
            "promotion_state": "paper",
            "registry_id": "artifact-persona-paper-d63a91e1b498113c5ddb",
            "strategy_id": "strategy-persona-d63a91e1b498113c5ddb"
        },
        "tenant_id": "tenant-dev",
        "trace_id": "ad4de3d0-cbbe-588e-a6ce-d7eee583e095"
    },
    "loop_run_id": "lr-run-rb-ebd0dfbd7e10438ebf25d9cc4f6f3292-6686495046b6c023b19ae417",
    "persona_capital_binding_id": "pcb-persona-paper-d63a91e1b498113c5ddb",
    "plan_id": "plan-persona-paper-d63a91e1b498113c5ddb",
    "pnl": -15.0,
    "pnl_at": "2026-10-27T13:01:35Z",
    "pnl_binding_id": "rb-ebd0dfbd7e10438ebf25d9cc4f6f3292",
    "position_count": 1,
    "positions": [
        {
            "mark_as_of": "2026-10-27T00:00:00Z",
            "mark_calendar_evidence": {
                "authority": "Taiwan Stock Exchange 115 年10月23日休市公告 (2026-10-22)",
                "checksum": "48e8d89449b436d936cb4a25c9860141b11a838d4f873deb2717af9fd896df99",
                "coverage_end": "2026-10-28",
                "coverage_start": "2026-10-22",
                "fetched_at": "2026-10-23T07:00:39Z",
                "holidays": {
                    "2026-10-23": {
                        "name": "颱風全日休市 (TWSE 臨時休市公告)"
                    },
                    "2026-10-25": {
                        "name": "臺灣光復暨金門古寧頭大捷紀念日"
                    },
                    "2026-10-26": {
                        "name": "臺灣光復暨金門古寧頭大捷紀念日"
                    }
                },
                "market": "TW",
                "source_url": "https://www.twse.com.tw/staticFiles/news/news/tsecnews/8a8216d6a0fa351b01a1638507940202.pdf",
                "timezone": "Asia/Taipei",
                "trading_days": [
                    "2026-10-22",
                    "2026-10-27",
                    "2026-10-28"
                ],
                "venue": "TWSE",
                "version": "twse-2026-emergency-closure-20261023-v2"
            },
            "mark_lineage": {
                "connector_ids": [
                    "tw-twse-tpex-official-market"
                ],
                "content_refs": [
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-12/b7cccaadeb0de836",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-13/fa96f9c7d494cd4b",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-14/3fdfa78a63cc6d7d",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-17/be1c4fec958d482d",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-18/6f629e3bdaa4d52b",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-19/5257e4b094f61680",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-20/4d265a41afde9033",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-21/c15db3967fe11de8",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-24/3521c8e4c5014967",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-25/ae55e73ad36f33d5",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-26/34cb2f6fafcb1fb9",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-27/58e5badefcb24b26",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-28/8908237b6ac95ed9",
                    "tw-official://tw_price_daily/TWSE/2330/2026-08-31/9ce71bc7f3123ad9",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-01/6450635b77534ef3",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-02/7e3e16125d62c8e2",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-03/11d3e2b9da811052",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-04/c8babce8ba646574",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-07/469fa93787137ead",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-08/820530d545bb5c38",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-09/ea38784557eda681",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-10/a63257be0d676e8a",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-11/1d6dab1e84b80fdb",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-14/f68a82442a25756c",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-15/0b4d1f4c49e30fd9",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-16/0a8ac12f9dd41fe4",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-17/37806df652ed08ad",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-18/bf5f15a59e19ad0a",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-21/fc286d5a7640de26",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-22/e759774fff2be04d",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-23/238532f02e22165f",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-24/05bca2967dc31336",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-29/523257279b4c61f2",
                    "tw-official://tw_price_daily/TWSE/2330/2026-09-30/47104356c7fb192a",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-01/53fc49a2eabe1a60",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-02/53197c0eb80d9a79",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-05/94715490491f5d22",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-06/e961087e0abb112e",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-07/baa9a905ee4c2e18",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-08/d431e8abd8d642af",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-12/87f48a6834d99cb2",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-13/a2eb8eb547ae72d5",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-14/ec38df8985de48ce",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-15/e4b598d99f084c19",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-16/d3fcadde497d307e",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-19/377207ae9cea98d3",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-20/25371c27f3a02a70",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-21/dd391cb2bc59b2c6",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-22/9691b8ad1b066a80",
                    "tw-official://tw_price_daily/TWSE/2330/2026-10-27/87dff0f47fd344e7"
                ],
                "ingest_run_ids": [
                    "ingest-06e31af273c7",
                    "ingest-0bd36c20aa94",
                    "ingest-165e0a945a5e",
                    "ingest-207617dd7ceb",
                    "ingest-38c8baa26a52",
                    "ingest-67efeabf184f",
                    "ingest-72b7157bf39f",
                    "ingest-84555a4c38a4",
                    "ingest-be034098f497",
                    "ingest-c416f857e4fa",
                    "ingest-e53a86463995"
                ],
                "source_ids": [
                    "tw-official:tw_price_daily:TWSE:2330:05bca2967dc31336",
                    "tw-official:tw_price_daily:TWSE:2330:0a8ac12f9dd41fe4",
                    "tw-official:tw_price_daily:TWSE:2330:0b4d1f4c49e30fd9",
                    "tw-official:tw_price_daily:TWSE:2330:11d3e2b9da811052",
                    "tw-official:tw_price_daily:TWSE:2330:1d6dab1e84b80fdb",
                    "tw-official:tw_price_daily:TWSE:2330:238532f02e22165f",
                    "tw-official:tw_price_daily:TWSE:2330:25371c27f3a02a70",
                    "tw-official:tw_price_daily:TWSE:2330:34cb2f6fafcb1fb9",
                    "tw-official:tw_price_daily:TWSE:2330:3521c8e4c5014967",
                    "tw-official:tw_price_daily:TWSE:2330:377207ae9cea98d3",
                    "tw-official:tw_price_daily:TWSE:2330:37806df652ed08ad",
                    "tw-official:tw_price_daily:TWSE:2330:3fdfa78a63cc6d7d",
                    "tw-official:tw_price_daily:TWSE:2330:469fa93787137ead",
                    "tw-official:tw_price_daily:TWSE:2330:47104356c7fb192a",
                    "tw-official:tw_price_daily:TWSE:2330:4d265a41afde9033",
                    "tw-official:tw_price_daily:TWSE:2330:523257279b4c61f2",
                    "tw-official:tw_price_daily:TWSE:2330:5257e4b094f61680",
                    "tw-official:tw_price_daily:TWSE:2330:53197c0eb80d9a79",
                    "tw-official:tw_price_daily:TWSE:2330:53fc49a2eabe1a60",
                    "tw-official:tw_price_daily:TWSE:2330:58e5badefcb24b26",
                    "tw-official:tw_price_daily:TWSE:2330:6450635b77534ef3",
                    "tw-official:tw_price_daily:TWSE:2330:6f629e3bdaa4d52b",
                    "tw-official:tw_price_daily:TWSE:2330:7e3e16125d62c8e2",
                    "tw-official:tw_price_daily:TWSE:2330:820530d545bb5c38",
                    "tw-official:tw_price_daily:TWSE:2330:87dff0f47fd344e7",
                    "tw-official:tw_price_daily:TWSE:2330:87f48a6834d99cb2",
                    "tw-official:tw_price_daily:TWSE:2330:8908237b6ac95ed9",
                    "tw-official:tw_price_daily:TWSE:2330:94715490491f5d22",
                    "tw-official:tw_price_daily:TWSE:2330:9691b8ad1b066a80",
                    "tw-official:tw_price_daily:TWSE:2330:9ce71bc7f3123ad9",
                    "tw-official:tw_price_daily:TWSE:2330:a2eb8eb547ae72d5",
                    "tw-official:tw_price_daily:TWSE:2330:a63257be0d676e8a",
                    "tw-official:tw_price_daily:TWSE:2330:ae55e73ad36f33d5",
                    "tw-official:tw_price_daily:TWSE:2330:b7cccaadeb0de836",
                    "tw-official:tw_price_daily:TWSE:2330:baa9a905ee4c2e18",
                    "tw-official:tw_price_daily:TWSE:2330:be1c4fec958d482d",
                    "tw-official:tw_price_daily:TWSE:2330:bf5f15a59e19ad0a",
                    "tw-official:tw_price_daily:TWSE:2330:c15db3967fe11de8",
                    "tw-official:tw_price_daily:TWSE:2330:c8babce8ba646574",
                    "tw-official:tw_price_daily:TWSE:2330:d3fcadde497d307e",
                    "tw-official:tw_price_daily:TWSE:2330:d431e8abd8d642af",
                    "tw-official:tw_price_daily:TWSE:2330:dd391cb2bc59b2c6",
                    "tw-official:tw_price_daily:TWSE:2330:e4b598d99f084c19",
                    "tw-official:tw_price_daily:TWSE:2330:e759774fff2be04d",
                    "tw-official:tw_price_daily:TWSE:2330:e961087e0abb112e",
                    "tw-official:tw_price_daily:TWSE:2330:ea38784557eda681",
                    "tw-official:tw_price_daily:TWSE:2330:ec38df8985de48ce",
                    "tw-official:tw_price_daily:TWSE:2330:f68a82442a25756c",
                    "tw-official:tw_price_daily:TWSE:2330:fa96f9c7d494cd4b",
                    "tw-official:tw_price_daily:TWSE:2330:fc286d5a7640de26"
                ]
            },
            "mark_observed_at": "2026-10-27T13:00:38Z",
            "mark_price": 2400.0,
            "mark_source_ref": "source-ingest://snapshots/mss-6c6e5f3d50b58e4304aff864",
            "market_value": -2400.0,
            "quantity": -1.0,
            "symbol": "2330.TW"
        }
    ],
    "projection_source": "telemetry_ingest",
    "projection_updated_at": "2026-10-27T19:54:11Z",
    "queue_lag_ms": 0.0,
    "recent_lifecycle_event_ids": [
        "4666c4c2-0bbc-463b-b73f-f94cac7c197e",
        "0bf024af-d51c-56c3-95f0-ecb67cde9748",
        "66ac5547-cbd3-54fe-a41c-af98aa6f046d",
        "ccd4db00-0440-568e-9ea0-09949d19ad26",
        "e5ab25f4-ff48-525f-95b9-4c347f8b4024",
        "e57ab8d8-bd2a-419c-aebb-db0c3ddd9f61",
        "8da58fb2-929b-5582-87fc-53b37dda588b",
        "31b7d021-33cf-54bd-94a3-681009bed0a7",
        "6cd4dd86-4435-45de-88df-460c713718f6",
        "05d58469-0438-5010-8604-a3ea42dbefa4",
        "3b035c9f-43f2-5f6e-beb7-e99f178489ed",
        "d8f11f2f-bd3f-4621-bc29-8f8135ff7b6c",
        "76f4a001-22f0-5452-b56b-5dd7d4da3f31",
        "a07ea9b8-2c97-4506-b4c4-086d26184485"
    ],
    "run_id": "run-rb-ebd0dfbd7e10438ebf25d9cc4f6f3292-6686495046b6c023b19ae417",
    "runtime_binding_id": "rb-ebd0dfbd7e10438ebf25d9cc4f6f3292",
    "runtime_id": "rt-81e2f12f",
    "runtime_package": "paper_execution_runtime",
    "sequence_no": 6,
    "signal_id": "sig-6686495046b6c023b19ae417e55399f8",
    "source_mode": "live",
    "state": "active",
    "tenant_id": "tenant-dev",
    "total_trades": 1,
    "trace_id": "ad4de3d0-cbbe-588e-a6ce-d7eee583e095",
    "window": "latest"
}
""")

_REAL_D551_HEARTBEAT = json.loads(r"""
{
    "artifact_id": "artifact-persona-paper-d63a91e1b498113c5ddb",
    "artifact_version": "1.0.0",
    "authority_refs": {
        "authority_source": "runtime_binding",
        "persona_id": "persona-34c856860d59d103760c",
        "runtime_mode": "paper",
        "runtime_role": "pantheon-lean-paper-runtime",
        "write_owner": "runtime-manager"
    },
    "binding_id": "rb-ebd0dfbd7e10438ebf25d9cc4f6f3292",
    "capital_pool_id": "pool-persona-paper-d63a91e1b498113c5ddb",
    "created_at": "2026-10-27T19:54:11Z",
    "deployment_stage": "paper",
    "environment": "paper",
    "event_id": "cb71a62f-d073-496c-82b4-336cf1b50b6b",
    "event_type": "heartbeat",
    "execution_mode": "paper",
    "metadata": {
        "capital_scale_pct": 0,
        "delivery_lag_ms": 57.151,
        "event_delivery_lag_ms": 57.151,
        "is_real_capital": false,
        "is_real_order": false,
        "performance_telemetry": {
            "as_of": "2026-10-27T13:01:35Z",
            "attempted_at": "2026-10-27T19:54:11Z",
            "code": "performance_sample_unchanged",
            "fill_count": 2,
            "mark_count": 0,
            "mark_source": {
                "enabled": true,
                "indexed_mark_count": 0,
                "last_error": null,
                "last_refresh_at": null,
                "max_mark_age_seconds": 172800.0,
                "requested_symbols": [],
                "source": "source_ingest",
                "url": "http://source-ingest:8097"
            },
            "position_count": 0,
            "status": "unchanged",
            "valuation_method": "fill_cash_ledger_mark_to_market"
        },
        "persona_id": "persona-34c856860d59d103760c",
        "queue_depth": 0,
        "queue_lag_ms": 0.0,
        "runtime_binding_effective_at": "2026-10-27T01:42:12Z",
        "runtime_heartbeat": {
            "broker_status": "not_applicable",
            "connectivity_status": "connected",
            "delivery_lag_ms": 57.151,
            "event_delivery_lag_ms": 57.151,
            "queue_lag_ms": 0.0
        },
        "runtime_package": "paper_execution_runtime",
        "runtime_role": "pantheon-lean-paper-runtime",
        "sim_fill_flag": false
    },
    "metrics": {
        "delivery_lag_ms": 57.151,
        "event_delivery_lag_ms": 57.151,
        "heartbeat": 1,
        "queue_lag_ms": 0.0
    },
    "persona_capital_binding_id": "pcb-persona-paper-d63a91e1b498113c5ddb",
    "plan_id": "plan-persona-paper-d63a91e1b498113c5ddb",
    "runtime_id": "rt-81e2f12f",
    "target": {
        "artifact_type": "execution_bundle",
        "artifact_version": "1.0.0",
        "promotion_state": "paper",
        "registry_id": "artifact-persona-paper-d63a91e1b498113c5ddb",
        "strategy_id": "strategy-persona-d63a91e1b498113c5ddb"
    },
    "tenant_id": "tenant-dev"
}
""")


class TestRealStateColdStartUnchangedHeartbeat(unittest.TestCase):
    """Silent d551 defect: no exception; stale short 1 survives a flat committed ledger.

    The interrupting trigger at 13:01 is NOT established by this replay; it only
    covers the observable projection failure on the original saved inputs.
    """

    def _store_from_saved_summary(self):
        path = Path(tempfile.mkdtemp()) / "summaries.json"
        record = json.loads(json.dumps(_REAL_D551_SUMMARY))
        path.write_text(json.dumps({record["id"]: record}), encoding="utf-8")
        return RuntimeSummaryProjectionStore(path=str(path))

    def test_saved_summary_is_the_stale_short_state(self):
        self.assertEqual(_REAL_D551_SUMMARY["position_count"], 1)
        self.assertEqual(_REAL_D551_SUMMARY["positions"][0]["quantity"], -1.0)
        self.assertEqual(_REAL_D551_SUMMARY["positions"][0]["market_value"], -2400.0)
        self.assertEqual(_REAL_D551_SUMMARY["executed_trade_count"], 1)

    def test_original_unchanged_heartbeat_withholds_stale_short(self):
        store = self._store_from_saved_summary()
        telemetry = _REAL_D551_HEARTBEAT["metadata"]["performance_telemetry"]
        self.assertEqual(telemetry["status"], "unchanged")
        self.assertEqual(telemetry["fill_count"], 2)
        self.assertEqual(telemetry["position_count"], 0)
        summary = store.project_event(json.loads(json.dumps(_REAL_D551_HEARTBEAT)))
        self.assertEqual(summary["binding_id"], "rb-ebd0dfbd7e10438ebf25d9cc4f6f3292")
        self.assertEqual(summary["ledger_fill_count"], 2)
        self.assertEqual(summary["executed_trade_count"], 1)
        self.assertEqual(summary["positions"], [])
        self.assertIsNone(summary["position_count"])
        self.assertEqual(summary["positions_status"], "unavailable")
        # The saved summary has no runtime ledger book: telemetry cannot tell, so it shows nothing.
        self.assertEqual(summary["positions_source"], "ledger_book_unavailable")
        self.assertEqual(summary["positions_unavailable_reason"], "ledger_book_missing")
        # Real financials and their original as-of are preserved, not refreshed.
        self.assertEqual(summary["pnl"], -15.0)
        self.assertEqual(summary["drawdown"], 0.00015)
        self.assertEqual(summary["pnl_at"], "2026-10-27T13:01:35Z")
        self.assertEqual(summary["drawdown_at"], "2026-10-27T13:01:35Z")
        # No fabricated fill event.
        self.assertEqual(summary["last_fill"]["action"], "SELL")

    def test_unchanged_heartbeat_carrying_the_flat_runtime_book_serves_flat_not_the_stale_short(self):
        store = self._store_from_saved_summary()
        heartbeat = json.loads(json.dumps(_REAL_D551_HEARTBEAT))
        # The runtime's committed ledger after the closing fill: two fills, nothing open.
        heartbeat["metadata"]["account_facts"] = _book_facts(
            [], revision=2, fill_count=2, lineage=(heartbeat["binding_id"],))
        summary = store.project_event(heartbeat)
        self.assertEqual(summary["positions_source"], "ledger_book")
        self.assertEqual(summary["positions"], [])
        self.assertEqual(summary["position_count"], 0)
        self.assertNotIn("positions_unavailable_reason", summary)
        self.assertEqual(summary["ledger_fill_count"], 2)
        self.assertEqual(summary["pnl"], -15.0)
        self.assertEqual(summary["pnl_at"], "2026-10-27T13:01:35Z")

    def test_paper_emitter_metric_event_ids_preserve_causal_event_across_echo_out_of_order_and_rollover(self):
        from services.execution.lean_runtime.paper_runtime import (
            RuntimeIdentity,
            RuntimeTelemetryEmitter,
        )

        class _Resolver:
            def __init__(self, binding_id: str, effective_at: str) -> None:
                self.binding_id = binding_id
                self.effective_at = effective_at

            def resolve(self):
                return {
                    "binding_id": self.binding_id,
                    "runtime_id": "rt-causal-metric-001",
                    "capital_pool_id": "pool-causal-001",
                    "artifact_id": "artifact-causal-001",
                    "artifact_version": "1.0.0",
                    "plan_id": "plan-causal-001",
                    "persona_capital_binding_id": "pcb-causal-001",
                    "deployment_stage": "paper",
                    "deployment_mode": "paper",
                    "effective_at": self.effective_at,
                }

        identity = RuntimeIdentity.from_env(
            {
                "PANTHEON_RUNTIME_ROLE": "paper",
                "PANTHEON_RUNTIME_MODE": "paper",
                "PANTHEON_RUNTIME_ID": "rt-causal-metric-001",
                "PANTHEON_WORKSPACE_REF": "workspace-causal",
                "PANTHEON_AUTH_PROFILE_REF": "auth-causal",
                "PANTHEON_PERSONA_ID": "persona-causal",
                "PANTHEON_SESSION_ID": "session-causal",
                "PANTHEON_TRACE_ID": "trace-causal-001",
                "PANTHEON_REQUEST_ID": "request-causal-001",
            }
        )
        resolver = _Resolver("rb-causal-001", "2026-11-02T00:00:00Z")
        emitter = RuntimeTelemetryEmitter(identity, resolver)
        store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)

        hb1 = emitter.build_event(
            "heartbeat",
            {"queue_lag_ms": 2.0, "delivery_lag_ms": 4.0},
            created_at="2026-11-02T00:00:01Z",
        )
        summary = store.project_event(hb1)
        self.assertNotIn("drawdown_event_id", summary)
        self.assertNotIn("pnl_event_id", summary)

        pnl_ev = emitter.build_event(
            "pnl_snapshot",
            {"pnl": -55.0, "pnl_as_of": "2026-11-02T00:00:10Z"},
            created_at="2026-11-02T00:00:10Z",
        )
        dd_ev = emitter.build_event(
            "drawdown_snapshot",
            {"drawdown": 0.04, "drawdown_as_of": "2026-11-02T00:00:12Z"},
            created_at="2026-11-02T00:00:12Z",
        )
        store.project_event(pnl_ev)
        summary = store.project_event(dd_ev)
        self.assertEqual(summary["pnl_event_id"], pnl_ev["event_id"])
        self.assertEqual(summary["drawdown_event_id"], dd_ev["event_id"])

        # Out-of-order event with older as-of never moves drawdown_event_id or pnl_event_id
        older_dd = emitter.build_event(
            "drawdown_snapshot",
            {"drawdown": 0.08, "drawdown_as_of": "2026-11-02T00:00:05Z"},
            created_at="2026-11-02T00:00:20Z",
        )
        older_pnl = emitter.build_event(
            "pnl_snapshot",
            {"pnl": -120.0, "pnl_as_of": "2026-11-02T00:00:05Z"},
            created_at="2026-11-02T00:00:21Z",
        )
        store.project_event(older_dd)
        summary = store.project_event(older_pnl)
        self.assertEqual(summary["drawdown_event_id"], dd_ev["event_id"])
        self.assertEqual(summary["pnl_event_id"], pnl_ev["event_id"])

        # Threshold-derived echo event never moves drawdown_event_id or pnl_event_id
        echo_dd = emitter.build_event(
            "drawdown_snapshot",
            {"drawdown": 0.09, "drawdown_as_of": "2026-11-02T00:00:25Z"},
            metadata={"derived_from_threshold_evaluation": True},
            created_at="2026-11-02T00:00:25Z",
        )
        echo_pnl = emitter.build_event(
            "pnl_snapshot",
            {"pnl": -500.0, "pnl_as_of": "2026-11-02T00:00:26Z"},
            metadata={"derived_from_threshold_evaluation": True},
            created_at="2026-11-02T00:00:26Z",
        )
        store.project_event(echo_dd)
        summary = store.project_event(echo_pnl)
        self.assertEqual(summary["drawdown_event_id"], dd_ev["event_id"])
        self.assertEqual(summary["pnl_event_id"], pnl_ev["event_id"])

        # Event that updates a metric but carries no event_id drops the stale {metric}_event_id
        # instead of keeping the old one, so the value and its event never disagree.
        no_id_dd = dict(
            emitter.build_event(
                "drawdown_snapshot",
                {"drawdown": 0.042, "drawdown_as_of": "2026-11-02T00:00:30Z"},
                created_at="2026-11-02T00:00:30Z",
            )
        )
        no_id_dd.pop("event_id", None)
        no_id_pnl = dict(
            emitter.build_event(
                "pnl_snapshot",
                {"pnl": -60.0, "pnl_as_of": "2026-11-02T00:00:31Z"},
                created_at="2026-11-02T00:00:31Z",
            )
        )
        no_id_pnl["event_id"] = "   "
        store.project_event(no_id_dd)
        summary = store.project_event(no_id_pnl)
        self.assertEqual(summary["drawdown"], 0.042)
        self.assertEqual(summary["pnl"], -60.0)
        self.assertNotIn("drawdown_event_id", summary)
        self.assertNotIn("pnl_event_id", summary)

        # Re-establish event_ids before testing binding rollover
        dd_ev_2 = emitter.build_event(
            "drawdown_snapshot",
            {"drawdown": 0.043, "drawdown_as_of": "2026-11-02T00:00:35Z"},
            created_at="2026-11-02T00:00:35Z",
        )
        pnl_ev_2 = emitter.build_event(
            "pnl_snapshot",
            {"pnl": -62.0, "pnl_as_of": "2026-11-02T00:00:36Z"},
            created_at="2026-11-02T00:00:36Z",
        )
        store.project_event(dd_ev_2)
        summary = store.project_event(pnl_ev_2)
        self.assertEqual(summary["drawdown_event_id"], dd_ev_2["event_id"])
        self.assertEqual(summary["pnl_event_id"], pnl_ev_2["event_id"])

        # Newer binding rollover clears drawdown_event_id and pnl_event_id
        resolver.binding_id = "rb-causal-002"
        resolver.effective_at = "2026-11-02T00:01:00Z"
        hb2 = emitter.build_event(
            "heartbeat",
            {"queue_lag_ms": 1.0, "delivery_lag_ms": 2.0},
            created_at="2026-11-02T00:01:01Z",
        )
        summary = store.project_event(hb2)
        self.assertEqual(summary["binding_id"], "rb-causal-002")
        self.assertNotIn("drawdown_event_id", summary)
        self.assertNotIn("pnl_event_id", summary)


class TestPositionCostCurrencyBrokerProjection(unittest.TestCase):
    """Tests for TELEMETRY-POSITION-COST-CURRENCY-20261106 (AC 1 - AC 7)."""

    @staticmethod
    def _ledger_fill(
        *,
        runtime_id: str = "rt-cost-001",
        binding_id: str = "rb-cost-001",
        tenant_id: str = "tenant-dev",
        symbol: str = "2330.TWSE",
        quantity: float = -1.0,
        price: Any = 2370.0,
        ledger_fill_count: Any = 1,
        currency: Optional[str] = "TWD",
        broker: Optional[str] = "tw-paper-sim",
        created_at: str = "2026-11-05T01:00:00Z",
        event_id: Optional[str] = None,
        extra_metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {"symbol": symbol}
        if ledger_fill_count is not None:
            meta["ledger_fill_count"] = ledger_fill_count
        if currency is not None:
            meta["currency"] = currency
        if broker is not None:
            meta["broker"] = broker
        if extra_metadata:
            meta.update(extra_metadata)
        return {
            "event_id": event_id or f"evt-fill-{runtime_id}-{binding_id}-{ledger_fill_count}",
            "event_type": "paper_fill_simulated",
            "created_at": created_at,
            "tenant_id": tenant_id,
            "environment": "paper",
            "deployment_stage": "paper",
            "runtime_id": runtime_id,
            "binding_id": binding_id,
            "capital_pool_id": "pool-tw-001",
            "artifact_id": "artifact-tw-001",
            "artifact_version": "1.0.0",
            "plan_id": "plan-tw-001",
            "persona_capital_binding_id": "pcb-tw-001",
            "metrics": {
                "fill_quantity": quantity,
                "fill_price": price,
                "action": "BUY" if quantity > 0 else "SELL",
                "submitted_to_broker": True,
            },
            "metadata": meta,
        }

    @staticmethod
    def _mark_snapshot(
        *,
        runtime_id: str = "rt-cost-001",
        binding_id: str = "rb-cost-001",
        tenant_id: str = "tenant-dev",
        symbol: str = "2330.TWSE",
        price: float = 2240.0,
        as_of: str = "2026-11-04T00:00:00Z",
        created_at: str = "2026-11-05T02:00:00Z",
        pnl: float = 0.0,
        fill_count: Optional[int] = None,
        quote_currency: Optional[str] = None,
        source_ref: str = "source-ingest://snapshots/mss-cost-001",
    ) -> dict[str, Any]:
        base_symbol = str(symbol or "").split(".", 1)[0]
        mark_ref: dict[str, Any] = {
            "symbol": symbol,
            "price": price,
            "as_of": as_of,
            "source_ref": source_ref,
        }
        if str(symbol or "").upper().endswith((".TW", ".TWO", ".TWSE", ".TPEX")):
            mark_ref["observed_at"] = _default_tw_observed_at(as_of)
            mark_ref["lineage"] = {
                "source_ids": [f"tw-official:tw_price_daily:TWSE:{base_symbol}:test"],
                "connector_ids": ["tw-twse-tpex-official-market"],
            }
        if quote_currency is not None:
            mark_ref["quote_currency"] = quote_currency
        metrics: dict[str, Any] = {"pnl": pnl}
        if fill_count is not None:
            metrics["fill_count"] = fill_count
        return {
            "event_id": f"evt-pnl-{runtime_id}-{created_at}",
            "event_type": "pnl_snapshot",
            "created_at": created_at,
            "pnl_as_of": as_of,
            "tenant_id": tenant_id,
            "environment": "paper",
            "deployment_stage": "paper",
            "runtime_id": runtime_id,
            "binding_id": binding_id,
            "capital_pool_id": "pool-tw-001",
            "artifact_id": "artifact-tw-001",
            "artifact_version": "1.0.0",
            "plan_id": "plan-tw-001",
            "persona_capital_binding_id": "pcb-tw-001",
            "metrics": metrics,
            "metadata": {"mark_refs": [mark_ref]},
        }

    @staticmethod
    def _book(
        rows: list[dict[str, Any]],
        *,
        revision: int,
        runtime_id: str = "rt-cost-001",
        binding_id: str = "rb-cost-001",
        created_at: str = "2026-11-05T01:00:00Z",
        fill_count: Optional[int] = None,
        lineage: Optional[tuple[str, ...]] = None,
        **facts_extra: Any,
    ) -> dict[str, Any]:
        """The runtime heartbeat that publishes ledger book ``revision`` (the only source of cost and positions)."""
        return _book_event(
            rows, revision=revision, fill_count=revision if fill_count is None else fill_count,
            created_at=created_at, event_type="heartbeat", binding_id=binding_id, runtime_id=runtime_id,
            tenant_id="tenant-dev", capital_pool_id="pool-tw-001", lineage=lineage, **facts_extra,
        )

    def test_book_rows_serve_cost_through_open_reduce_flat_flip_then_stale_and_failed_valuation(self) -> None:
        # Converted from the moving-average fold test: the runtime's ledger computes the average and the
        # realized pnl; telemetry serves the published row as is (the fold itself is deleted).
        import math

        def aapl(quantity: float, average: float, realized: float) -> dict[str, Any]:
            return _book_row("AAPL.US", quantity, average, instrument_id="eq:AAPL", realized_pnl=realized)

        store = RuntimeSummaryProjectionStore()
        labels = self._ledger_fill(
            symbol="AAPL.US", quantity=2.0, price=100.0, ledger_fill_count=1, currency="USD", broker="us-paper-sim"
        )
        store.project_event(labels)
        # 1. long 4 @ 105.0 (2 @ 100 then 2 @ 110), nothing realized yet
        summary = store.project_event(self._book([aapl(4.0, 105.0, 0.0)], revision=2, created_at="2026-11-05T01:00:02Z"))
        row = summary["positions"][0]
        self.assertEqual(row["quantity"], 4.0)
        self.assertEqual(row["average_price"], 105.0)
        self.assertEqual(row["realized_pnl"], 0.0)
        self.assertEqual(math.copysign(1.0, row["realized_pnl"]), 1.0)
        self.assertNotIn("unrealized_pnl", row)

        # 2. partial reduce: the book keeps average 105.0 and realizes +10.0
        summary = store.project_event(self._book([aapl(3.0, 105.0, 10.0)], revision=3, created_at="2026-11-05T01:00:03Z"))
        row = summary["positions"][0]
        self.assertEqual((row["quantity"], row["average_price"], row["realized_pnl"]), (3.0, 105.0, 10.0))

        # 3. flat: the book lists no open row, so the summary serves a real flat book (not unavailable)
        summary = store.project_event(self._book([], revision=4, created_at="2026-11-05T01:00:04Z"))
        self.assertEqual(summary["positions"], [])
        self.assertEqual(summary["position_count"], 0)
        self.assertEqual(summary["positions_source"], "ledger_book")
        self.assertNotIn("positions_unavailable_reason", summary)

        # 4. reopen short -2 @ 120 keeping the realized -2.0 of the closed round trip
        summary = store.project_event(self._book([aapl(-2.0, 120.0, -2.0)], revision=5, created_at="2026-11-05T01:00:05Z"))
        row = summary["positions"][0]
        self.assertEqual((row["quantity"], row["average_price"], row["realized_pnl"]), (-2.0, 120.0, -2.0))

        # 5. flip to long 3 @ 114.0 realizing +12.0 on top
        summary = store.project_event(self._book([aapl(3.0, 114.0, 10.0)], revision=6, created_at="2026-11-05T01:00:06Z"))
        row = summary["positions"][0]
        self.assertEqual((row["quantity"], row["average_price"], row["realized_pnl"]), (3.0, 114.0, 10.0))

        # 6. Accepted non-stale mark at 114.0 -> unrealized_pnl is +0.0 (never -0.0)
        summary = store.project_event(self._mark_snapshot(symbol="AAPL.US", price=114.0, fill_count=6))
        row = summary["positions"][0]
        self.assertEqual(row["unrealized_pnl"], 0.0)
        self.assertEqual(math.copysign(1.0, row["unrealized_pnl"]), 1.0)

        # 7. Stale mark keeps average_price and realized_pnl and drops unrealized_pnl
        stale_view = store.get(
            "rt-cost-001",
            tenant_id="tenant-dev",
            now=datetime(2026, 11, 10, 0, 0, tzinfo=timezone.utc),
        )
        stale_row = stale_view["positions"][0]
        self.assertTrue(stale_row["mark_stale"])
        self.assertEqual(stale_row["average_price"], 114.0)
        self.assertEqual(stale_row["realized_pnl"], 10.0)
        self.assertEqual(stale_row["currency"], "USD")
        self.assertEqual(stale_row["broker_id"], "us-paper-sim")
        self.assertNotIn("unrealized_pnl", stale_row)

        # 8. Failed valuation attempt keeps average_price and realized_pnl and drops unrealized_pnl
        failed_summary = store.project_event(
            {
                "event_id": "evt-hb-fail-001",
                "event_type": "heartbeat",
                "created_at": "2026-11-05T05:32:00Z",
                "tenant_id": "tenant-dev",
                "environment": "paper",
                "deployment_stage": "paper",
                "runtime_id": "rt-cost-001",
                "binding_id": "rb-cost-001",
                "capital_pool_id": "pool-tw-001",
                "metrics": {"heartbeat": 1},
                "metadata": {
                    "performance_telemetry": {
                        "status": "marks_unavailable",
                        "code": "stale_or_future_market_marks",
                        "attempted_at": "2026-11-05T05:32:00Z",
                        "missing_symbols": ["AAPL.US"],
                    }
                },
            }
        )
        failed_row = failed_summary["positions"][0]
        self.assertEqual(failed_row["mark_unavailable_reason"], "stale_or_future_market_marks")
        self.assertEqual(failed_row["average_price"], 114.0)
        self.assertEqual(failed_row["realized_pnl"], 10.0)
        self.assertEqual(failed_row["currency"], "USD")
        self.assertEqual(failed_row["broker_id"], "us-paper-sim")
        self.assertNotIn("unrealized_pnl", failed_row)

    def test_four_real_hosted_fill_sequences_match_hosted_pnl(self) -> None:
        import math

        cases = [
            {
                "runtime_id": "rt-535a82a3",
                "binding_id": "rb-a1c3ada3d5894d57bc2e012f337753be",
                "symbol": "2330.TWSE",
                "fills": [
                    (1, -1.0, 2370.0),
                    (2, -1.0, 2330.0),
                    (3, -1.0, 2295.0),
                    (4, -1.0, 2260.0),
                    (5, -1.0, 2240.0),
                ],
                "mark": 2240.0,
                "hosted_pnl": 295.0,
                "expected_qty": -5.0,
                "expected_avg": 2299.0,
                "expected_unrealized": 295.0,
                "expected_realized": 0.0,
            },
            {
                "runtime_id": "rt-8b0d8649",
                "binding_id": "rb-fd733d7c192f45898bbe0e90c8555878",
                "symbol": "0050.TWSE",
                "fills": [
                    (1, -1.0, 104.95),
                    (2, -1.0, 104.1),
                    (3, -1.0, 100.6),
                    (4, -1.0, 99.85),
                    (5, -1.0, 97.15),
                ],
                "mark": 97.15,
                "hosted_pnl": 20.90000000000873,
                "expected_qty": -5.0,
                "expected_avg": 101.33,
                "expected_unrealized": 20.9,
                "expected_realized": 0.0,
            },
            {
                "runtime_id": "rt-c98e4223",
                "binding_id": "rb-eda9b9a3379d4fb5a09f0e8432c84f20",
                "symbol": "2317.TWSE",
                "fills": [
                    (1, -1.0, 245.5),
                    (2, 1.0, 251.0),
                    (3, -1.0, 245.5),
                    (4, -1.0, 240.0),
                    (5, -1.0, 235.0),
                ],
                "mark": 235.0,
                "hosted_pnl": 10.0,
                "expected_qty": -3.0,
                "expected_avg": 240.166667,
                "expected_unrealized": 15.5,
                "expected_realized": -5.5,
            },
            {
                "runtime_id": "rt-342d76ff",
                "binding_id": "rb-73cafebb37064f039751a7a64d0cf04c",
                "symbol": "2330.TW",
                "fills": [
                    (1, -1.0, 2240.0),
                ],
                "mark": 2240.0,
                "hosted_pnl": 0.0,
                "expected_qty": -1.0,
                "expected_avg": 2240.0,
                "expected_unrealized": 0.0,
                "expected_realized": 0.0,
            },
        ]

        store = RuntimeSummaryProjectionStore()
        for case in cases:
            with self.subTest(runtime_id=case["runtime_id"]):
                # The fills still label the row; the position, average and realized pnl are the published book.
                for lfc, qty, price in case["fills"]:
                    store.project_event(
                        self._ledger_fill(
                            runtime_id=case["runtime_id"],
                            binding_id=case["binding_id"],
                            symbol=case["symbol"],
                            quantity=qty,
                            price=price,
                            ledger_fill_count=lfc,
                            currency="TWD",
                            broker="tw-paper-sim",
                            created_at=f"2026-11-05T01:00:0{lfc}Z",
                        )
                    )
                # The runtime's own average is not rounded: the 6 decimal expected average is its rounding.
                full_average = {"2317.TWSE": 720.5 / 3}.get(case["symbol"], case["expected_avg"])
                store.project_event(
                    self._book(
                        [_book_row(
                            case["symbol"], case["expected_qty"], full_average,
                            instrument_id=f"eq:{case['symbol'].split('.', 1)[0]}",
                            realized_pnl=case["expected_realized"],
                        )],
                        revision=len(case["fills"]),
                        runtime_id=case["runtime_id"],
                        binding_id=case["binding_id"],
                        created_at="2026-11-05T01:00:09Z",
                    )
                )
                summary = store.project_event(
                    self._mark_snapshot(
                        runtime_id=case["runtime_id"],
                        binding_id=case["binding_id"],
                        symbol=case["symbol"],
                        price=case["mark"],
                        pnl=case["hosted_pnl"],
                        fill_count=len(case["fills"]),
                    )
                )
                self.assertEqual(len(summary["positions"]), 1)
                row = summary["positions"][0]
                self.assertEqual(row["symbol"], case["symbol"])
                self.assertEqual(row["quantity"], case["expected_qty"])
                self.assertEqual(row["average_price"], case["expected_avg"])
                self.assertEqual(row["unrealized_pnl"], case["expected_unrealized"])
                self.assertEqual(row["realized_pnl"], case["expected_realized"])
                self.assertEqual(row["currency"], "TWD")
                self.assertEqual(row["broker_id"], "tw-paper-sim")
                if row["unrealized_pnl"] == 0.0:
                    self.assertEqual(math.copysign(1.0, row["unrealized_pnl"]), 1.0)
                if row["realized_pnl"] == 0.0:
                    self.assertEqual(math.copysign(1.0, row["realized_pnl"]), 1.0)
                self.assertLessEqual(
                    abs((row["unrealized_pnl"] + row["realized_pnl"]) - case["hosted_pnl"]),
                    1e-6,
                )

    def test_book_delivery_order_duplicate_out_of_order_reload_and_fills_alone_show_nothing(self) -> None:
        # Converted: the fill gap/withholding rules are deleted with the cost fold. What survives is that the
        # served row depends only on the highest book revision, whatever the delivery order, and that a fill
        # alone never creates a position.
        def tsmc(quantity: float, average: float, realized: float) -> dict[str, Any]:
            return _book_row("2317.TWSE", quantity, average, instrument_id="eq:2317", realized_pnl=realized)

        def book(revision: int) -> dict[str, Any]:
            rows = {
                1: [tsmc(-1.0, 245.5, 0.0)],
                2: [],
                3: [tsmc(-1.0, 240.0, -5.5)],
            }[revision]
            return self._book(
                rows, runtime_id="rt-order-001", binding_id="rb-order-001", revision=revision,
                created_at=f"2026-11-05T01:00:0{revision}Z",
            )

        mark_ev = self._mark_snapshot(
            runtime_id="rt-order-001", binding_id="rb-order-001", symbol="2317.TWSE", price=235.0, fill_count=3,
        )

        # In-order 1 -> 2 -> 3, with a replay of revision 1 (same event id) in between
        store_in_order = RuntimeSummaryProjectionStore()
        for revision in (1, 1, 2, 3):
            store_in_order.project_event(book(revision))
        expected_summary = store_in_order.project_event(mark_ev)
        (expected_row,) = expected_summary["positions"]
        self.assertEqual(
            (expected_row["quantity"], expected_row["average_price"], expected_row["realized_pnl"]),
            (-1.0, 240.0, -5.5),
        )
        self.assertEqual(expected_row["unrealized_pnl"], 5.0)

        # Out-of-order 1 -> 3 -> (reload) -> 2: the older revision 2 never replaces revision 3
        with tempfile.TemporaryDirectory() as tmp_dir:
            store_path = Path(tmp_dir) / "runtime_summaries.json"
            store_ooo = RuntimeSummaryProjectionStore(path=store_path)
            store_ooo.project_event(book(1))
            store_ooo.project_event(book(3))
            store_ooo.project_event(mark_ev)
            store_ooo.close()
            reloaded_store = RuntimeSummaryProjectionStore(path=store_path)
            reloaded = reloaded_store.get("rt-order-001", tenant_id="tenant-dev")
            self.assertEqual(reloaded["positions"], expected_summary["positions"])
            reloaded_store.project_event(book(2))
            final_ooo = reloaded_store.project_event(
                self._mark_snapshot(
                    runtime_id="rt-order-001", binding_id="rb-order-001", symbol="2317.TWSE", price=235.0,
                    fill_count=3, created_at="2026-11-05T02:30:00Z",
                )
            )
            self.assertEqual(final_ooo["positions"], expected_summary["positions"])
            self.assertEqual(final_ooo["ledger_book"]["revision"], 3)

        # Fills alone, valid or not, never produce a position, cost or cash: no book means unavailable.
        invalid_cases = [
            ("valid_lfc", self._ledger_fill(runtime_id="rt-bad-0", binding_id="rb-bad-0")),
            ("missing_lfc", self._ledger_fill(runtime_id="rt-bad-1", binding_id="rb-bad-1", ledger_fill_count=None)),
            ("bool_lfc", self._ledger_fill(runtime_id="rt-bad-2", binding_id="rb-bad-2", ledger_fill_count=True)),
            ("zero_lfc", self._ledger_fill(runtime_id="rt-bad-3", binding_id="rb-bad-3", ledger_fill_count=0)),
            ("zero_price", self._ledger_fill(runtime_id="rt-bad-4", binding_id="rb-bad-4", price=0.0)),
            ("neg_price", self._ledger_fill(runtime_id="rt-bad-5", binding_id="rb-bad-5", price=-10.0)),
            ("nan_price", self._ledger_fill(runtime_id="rt-bad-6", binding_id="rb-bad-6", price=float("nan"))),
            ("inf_price", self._ledger_fill(runtime_id="rt-bad-7", binding_id="rb-bad-7", price=float("inf"))),
            ("gap_at_1", self._ledger_fill(runtime_id="rt-bad-8", binding_id="rb-bad-8", ledger_fill_count=2)),
        ]
        for label, fill in invalid_cases:
            with self.subTest(case=label):
                fill_store = RuntimeSummaryProjectionStore()
                fill_store.project_event(fill)
                marked = fill_store.project_event(
                    self._mark_snapshot(
                        runtime_id=fill["runtime_id"],
                        binding_id=fill["binding_id"],
                        symbol=fill["metadata"]["symbol"],
                        price=2240.0,
                    )
                )
                self.assertEqual(marked["positions"], [])
                self.assertIsNone(marked["position_count"])
                self.assertEqual(marked["positions_status"], "unavailable")
                self.assertEqual(marked["positions_unavailable_reason"], "ledger_book_missing")
                self.assertNotIn("ledger_cash", marked)

    def test_currency_precedence_and_broker_id_across_all_row_branches(self) -> None:
        store = RuntimeSummaryProjectionStore()
        # The book publishes the position; the fill only labels it with currency and broker.
        store.project_event(self._book(
            [_book_row("2330.TWSE", -1.0, 2300.0, instrument_id="eq:2330")], revision=1,
            runtime_id="rt-curr-1", binding_id="rb-curr-1"))
        # Unmarked row carries fill metadata.currency and metadata.broker
        s1 = store.project_event(
            self._ledger_fill(
                runtime_id="rt-curr-1",
                binding_id="rb-curr-1",
                symbol="2330.TWSE",
                quantity=-1.0,
                price=2300.0,
                ledger_fill_count=1,
                currency="TWD",
                broker="tw-paper-sim",
            )
        )
        r1 = s1["positions"][0]
        self.assertEqual(r1["currency"], "TWD")
        self.assertEqual(r1["broker_id"], "tw-paper-sim")

        # Mark with quote_currency overrides fill metadata.currency
        s2 = store.project_event(
            self._mark_snapshot(
                runtime_id="rt-curr-1",
                binding_id="rb-curr-1",
                symbol="2330.TWSE",
                price=2250.0,
                quote_currency="USD",
            )
        )
        r2 = s2["positions"][0]
        self.assertEqual(r2["currency"], "USD")
        self.assertEqual(r2["broker_id"], "tw-paper-sim")

        # Mark without quote_currency preserves fill metadata.currency across fresh, stale, and failed mark branches
        store2 = RuntimeSummaryProjectionStore()
        store2.project_event(self._book(
            [_book_row("0050.TWSE", -2.0, 100.0, instrument_id="eq:0050")], revision=1,
            runtime_id="rt-curr-2", binding_id="rb-curr-2"))
        store2.project_event(
            self._ledger_fill(
                runtime_id="rt-curr-2",
                binding_id="rb-curr-2",
                symbol="0050.TWSE",
                quantity=-2.0,
                price=100.0,
                ledger_fill_count=1,
                currency="TWD",
                broker="tw-paper-sim",
            )
        )
        fresh = store2.project_event(
            self._mark_snapshot(
                runtime_id="rt-curr-2",
                binding_id="rb-curr-2",
                symbol="0050.TWSE",
                price=98.0,
                quote_currency=None,
            )
        )
        self.assertEqual(fresh["positions"][0]["currency"], "TWD")
        self.assertEqual(fresh["positions"][0]["broker_id"], "tw-paper-sim")

        stale = store2.get(
            "rt-curr-2",
            tenant_id="tenant-dev",
            now=datetime(2026, 11, 10, 0, 0, tzinfo=timezone.utc),
        )
        self.assertTrue(stale["positions"][0]["mark_stale"])
        self.assertEqual(stale["positions"][0]["currency"], "TWD")
        self.assertEqual(stale["positions"][0]["broker_id"], "tw-paper-sim")

        # Fill without currency or broker leaves keys absent (nothing inferred from symbol/market/pool)
        store3 = RuntimeSummaryProjectionStore()
        store3.project_event(self._book(
            [_book_row("2330.TWSE", -1.0, 2300.0, instrument_id="eq:2330")], revision=1,
            runtime_id="rt-curr-3", binding_id="rb-curr-3"))
        no_meta = store3.project_event(
            self._ledger_fill(
                runtime_id="rt-curr-3",
                binding_id="rb-curr-3",
                symbol="2330.TWSE",
                quantity=-1.0,
                price=2300.0,
                ledger_fill_count=1,
                currency=None,
                broker=None,
            )
        )
        self.assertNotIn("currency", no_meta["positions"][0])
        self.assertNotIn("broker_id", no_meta["positions"][0])

    def test_binding_rollover_clears_labels_and_withholds_old_book_until_the_new_binding_book(self) -> None:
        store = RuntimeSummaryProjectionStore()
        store.project_event(self._book(
            [_book_row("2330.TWSE", -2.0, 2300.0, instrument_id="eq:2330")], revision=1,
            runtime_id="rt-roll-001", binding_id="rb-gen-1", created_at="2026-11-05T01:00:00Z"))
        store.project_event(
            self._ledger_fill(
                runtime_id="rt-roll-001",
                binding_id="rb-gen-1",
                symbol="2330.TWSE",
                quantity=-2.0,
                price=2300.0,
                ledger_fill_count=1,
                currency="TWD",
                broker="tw-paper-sim",
                created_at="2026-11-05T01:00:30Z",
            )
        )
        gen1 = store.project_event(
            self._mark_snapshot(
                runtime_id="rt-roll-001",
                binding_id="rb-gen-1",
                symbol="2330.TWSE",
                price=2250.0,
                created_at="2026-11-05T01:01:00Z",
            )
        )
        self.assertEqual(gen1["positions"][0]["average_price"], 2300.0)
        self.assertEqual(gen1["positions"][0]["currency"], "TWD")
        self.assertEqual(gen1["positions"][0]["broker_id"], "tw-paper-sim")

        # Rollover to rb-gen-2 via heartbeat clears labels and marks, and shows nothing of the old book
        rolled = store.project_event(
            {
                "event_id": "evt-roll-hb",
                "event_type": "heartbeat",
                "created_at": "2026-11-05T02:00:00Z",
                "tenant_id": "tenant-dev",
                "environment": "paper",
                "deployment_stage": "paper",
                "runtime_id": "rt-roll-001",
                "binding_id": "rb-gen-2",
                "capital_pool_id": "pool-tw-001",
                "metrics": {"heartbeat": 1},
                "metadata": {"binding_effective_at": "2026-11-05T02:00:00Z"},
            }
        )
        for cleared_key in ("_currency_by_symbol", "_broker_by_symbol", "_marks_by_symbol"):
            self.assertNotIn(cleared_key, rolled)
        self.assertEqual(rolled["positions"], [])
        self.assertIsNone(rolled["position_count"])
        self.assertEqual(rolled["positions_status"], "unavailable")
        self.assertEqual(rolled["positions_unavailable_reason"], "ledger_book_awaiting_after_binding_switch")

        # The new generation's book does not name the previous binding in its lineage (not the same account):
        # it is a fresh account, so its row starts without the old fill labels.
        gen2 = store.project_event(self._book(
            [_book_row("2330.TWSE", 1.0, 2100.0, instrument_id="eq:2330")], revision=2,
            runtime_id="rt-roll-001", binding_id="rb-gen-2", lineage=("rb-gen-2",),
            created_at="2026-11-05T02:01:00Z"))
        row2 = gen2["positions"][0]
        self.assertEqual(row2["quantity"], 1.0)
        self.assertEqual(row2["average_price"], 2100.0)
        self.assertEqual(row2["realized_pnl"], 0.0)
        self.assertNotIn("currency", row2)
        self.assertNotIn("broker_id", row2)
        self.assertEqual(gen2["paper_account_lineage_binding_ids"], ["rb-gen-2"])


class TestInstrumentAwarePositionProjection(unittest.TestCase):
    """INSTRUMENT-AWARE-TELEMETRY-BFF-DRIFT-20261107 (AC 1).

    Fill shapes mirror ``paper_runtime._publish`` for ``paper_fill_simulated``:
    the event symbol is the underlying, the instrument identity rides in
    metadata, and a cash share fill predating the futures ledger carries none.
    """

    _FUTURE_ID = "ssf:QFF:202611"

    @classmethod
    def _fill(
        cls,
        *,
        lfc: int,
        quantity: float,
        price: float,
        symbol: str = "2330.TWSE",
        future: bool = False,
        margin_after: float = 0.0,
        carry_cash_instrument_fields: bool = False,
    ) -> dict[str, Any]:
        meta: dict[str, Any] = TestPositionCostCurrencyBrokerProjection._ledger_fill(
            symbol=symbol,
            quantity=quantity,
            price=price,
            ledger_fill_count=lfc,
            broker="shioaji_paper",
        )["metadata"]
        meta["sec_type"] = "future" if future else "equity"
        if future:
            meta.update(
                {
                    "instrument_id": cls._FUTURE_ID,
                    "kind": "stock_future",
                    "multiplier": 100.0,
                    "contract_month": "202611",
                    "fee": 40.0,
                    "tax": 10.0,
                    "initial_margin_reserved": margin_after,
                }
            )
        elif carry_cash_instrument_fields:
            meta.update(
                {
                    "instrument_id": "eq:2330",
                    "kind": "cash_share",
                    "multiplier": 1.0,
                }
            )
        event = TestPositionCostCurrencyBrokerProjection._ledger_fill(
            symbol=symbol,
            quantity=quantity,
            price=price,
            ledger_fill_count=lfc,
            broker="shioaji_paper",
            created_at=f"2026-11-05T01:0{lfc}:00Z",
            extra_metadata={k: v for k, v in meta.items() if k not in ("symbol",)},
        )
        return event

    def _store(self) -> RuntimeSummaryProjectionStore:
        return RuntimeSummaryProjectionStore()

    @staticmethod
    def _book(rows, *, fill_count: int, created_at: str = "2026-11-05T03:00:00Z", **facts_extra) -> dict[str, Any]:
        """The runtime's published ledger book (the only source of positions/cost) in the fill identity."""
        event = TestPositionCostCurrencyBrokerProjection._mark_snapshot(created_at=created_at)
        event["event_id"] = f"evt-book-{fill_count}-{created_at}"
        event["event_type"] = "runtime_state_snapshot"
        event["metrics"] = {"state_snapshot": 1}
        event["metadata"] = {"account_facts": _lb_facts(
            rows, revision=fill_count, fill_count=fill_count, lineage=("rb-cost-001",), **facts_extra)}
        return event

    @classmethod
    def _cash_row(cls, quantity: float = -5.0, average: float = 2299.0, **extra: Any) -> dict[str, Any]:
        return _lb_row("2330.TWSE", quantity, average, instrument_id="eq:2330", **extra)

    @classmethod
    def _future_row(cls, quantity: float, average: float, *, costs: float, realized_pnl: float = 0.0) -> dict[str, Any]:
        return _lb_row(
            "2330.TWSE", quantity, average, instrument_id=cls._FUTURE_ID, kind="stock_future", multiplier=100.0,
            contract="QFF", contract_month="202611", costs=costs, realized_pnl=realized_pnl,
        )

    def test_cash_share_book_row_reproduces_hosted_1106_hand_numbers(self) -> None:
        store = self._store()
        store.project_event(self._fill(lfc=1, quantity=-5.0, price=2299.0))
        store.project_event(self._book([self._cash_row()], fill_count=1))
        summary = store.project_event(
            TestPositionCostCurrencyBrokerProjection._mark_snapshot(
                symbol="2330.TWSE", price=2240.0, fill_count=1
            )
        )
        row = summary["positions"][0]
        self.assertEqual(row["quantity"], -5.0)
        self.assertEqual(row["average_price"], 2299.0)
        self.assertEqual(row["market_value"], -11200.0)
        self.assertEqual(row["unrealized_pnl"], 295.0)
        self.assertEqual(row["currency"], "TWD")  # the fill's currency label joins the book row
        # The book row always names its instrument; a cash share has no margin.
        self.assertEqual((row["instrument_id"], row["kind"], row["multiplier"]), ("eq:2330", "cash_share", 1.0))
        self.assertNotIn("margin_reserved", row)

    def test_stock_future_book_row_carries_multiplier_cost_and_realized(self) -> None:
        store = self._store()
        store.project_event(self._fill(lfc=1, quantity=-5.0, price=2299.0))
        # Buy 2 contracts @ 2300, then sell 1 @ 2350 closing half (margin rides on the fill events).
        store.project_event(
            self._fill(lfc=2, quantity=2.0, price=2300.0, future=True, margin_after=92000.0)
        )
        store.project_event(
            self._fill(lfc=3, quantity=-1.0, price=2350.0, future=True, margin_after=46000.0)
        )
        # The runtime's ledger: gross realized = 1 contract * 100 * (2350 - 2300) and the two fills'
        # recognized (40 + 10) each; the row reports gross, telemetry derives the net.
        summary = store.project_event(self._book(
            [self._cash_row(), self._future_row(1.0, 2300.0, costs=100.0, realized_pnl=5000.0)], fill_count=3))
        rows = {r["instrument_id"]: r for r in summary["positions"]}
        # The future never nets into the underlying cash share row.
        self.assertEqual(rows["eq:2330"]["quantity"], -5.0)
        future = rows[self._FUTURE_ID]
        self.assertEqual(future["symbol"], "2330.TWSE")
        self.assertEqual(future["kind"], "stock_future")
        self.assertEqual(future["quantity"], 1.0)
        self.assertEqual(future["multiplier"], 100.0)
        self.assertEqual(future["contract_month"], "202611")
        self.assertEqual(future["margin_reserved"], 46000.0)
        self.assertEqual(future["currency"], "TWD")
        self.assertEqual(future["average_price"], 2300.0)
        self.assertEqual(future["gross_realized_pnl"], 5000.0)
        self.assertEqual(future["costs"], 100.0)
        self.assertEqual(future["realized_pnl"], 4900.0)

        # The futures mark is keyed by instrument_id but carries the same
        # Taiwan market-calendar provenance as its underlying's mark.
        mark_event = TestPositionCostCurrencyBrokerProjection._mark_snapshot(
            symbol="2330.TWSE", price=2360.0, fill_count=3
        )
        mark_event["metadata"]["mark_refs"][0]["symbol"] = self._FUTURE_ID
        marked = store.project_event(mark_event)
        future = next(
            r for r in marked["positions"] if r.get("instrument_id") == self._FUTURE_ID
        )
        # market value = 1 * 100 * 2360 ; unrealized = 1 * 100 * (2360 - 2300)
        self.assertEqual(future["market_value"], 236000.0)
        self.assertEqual(future["unrealized_pnl"], 6000.0)
        cash = next(r for r in marked["positions"] if r["instrument_id"] == "eq:2330")
        self.assertEqual(cash["quantity"], -5.0)
        self.assertNotIn("market_value", cash)

        group = marked["positions_by_underlying"]["2330.TWSE"]
        self.assertEqual(group["net_delta_units"], -5.0 + 100.0)
        self.assertEqual(
            sorted(i["instrument_id"] for i in group["instruments"]),
            ["eq:2330", self._FUTURE_ID],
        )

    def _futures_mark_projection(self, *, as_of: str, created_at: str) -> dict[str, Any]:
        store = self._store()
        store.project_event(
            self._fill(lfc=1, quantity=2.0, price=2300.0, future=True, margin_after=92000.0)
        )
        store.project_event(self._book([self._future_row(2.0, 2300.0, costs=50.0)], fill_count=1))
        mark_event = TestPositionCostCurrencyBrokerProjection._mark_snapshot(
            symbol=self._FUTURE_ID,
            price=2360.0,
            as_of=as_of,
            created_at=created_at,
            fill_count=1,
            source_ref="dataset:normalized/taifex_ssf_contracts/price_date=2026-11-13#ssf:QFF:202611",
        )
        mark_event["metadata"]["mark_refs"][0]["lineage"] = {
            "mark_kind": "futures_daily_settlement"
        }
        summary = store.project_event(mark_event)
        return next(r for r in summary["positions"] if r.get("instrument_id") == self._FUTURE_ID)

    def test_futures_daily_settlement_mark_is_fresh_across_a_weekend(self) -> None:
        # Friday's session settlement valued Monday morning is the latest
        # completed session, so it is projected as an active mark.
        row = self._futures_mark_projection(
            as_of="2026-11-13T05:30:00Z", created_at="2026-11-16T01:00:00Z"
        )
        self.assertEqual(row["mark_price"], 2360.0)
        self.assertEqual(row["mark_as_of"], "2026-11-13T05:30:00Z")
        self.assertIn("price_date=2026-11-13", row["mark_source_ref"])
        self.assertNotIn("mark_stale", row)

    def test_futures_daily_settlement_mark_is_fresh_at_one_session_lag(self) -> None:
        # FUTURES_MARK_MAX_SESSION_LAG = 1: Thursday's settlement valued Monday
        # morning (Friday is the latest completed session) is still active.
        row = self._futures_mark_projection(
            as_of="2026-11-12T05:30:00Z", created_at="2026-11-16T01:00:00Z"
        )
        from services.execution.lean_runtime import performance_telemetry

        # Lag-1 freshness only holds once the session-lag rule (PR #7120) has
        # landed; on a base without it the one-session-old mark is stale.
        if getattr(performance_telemetry, "FUTURES_MARK_MAX_SESSION_LAG", 0) >= 1:
            self.assertEqual(row["mark_price"], 2360.0)
            self.assertNotIn("mark_stale", row)
        else:
            self.assertTrue(row["mark_stale"])

    def test_futures_daily_settlement_mark_is_stale_beyond_session_lag(self) -> None:
        row = self._futures_mark_projection(
            as_of="2026-11-11T05:30:00Z", created_at="2026-11-16T01:00:00Z"
        )
        self.assertNotIn("mark_price", row)
        self.assertTrue(row["mark_stale"])
        self.assertEqual(row["last_known_mark_price"], 2360.0)

    def test_cash_fill_carrying_instrument_fields_keeps_symbol_key(self) -> None:
        store = self._store()
        summary = store.project_event(
            self._fill(
                lfc=1,
                quantity=-5.0,
                price=2299.0,
                carry_cash_instrument_fields=True,
            )
        )
        self.assertEqual(summary["positions"], [])  # the fill alone never builds a row
        summary = store.project_event(self._book([self._cash_row()], fill_count=1))
        row = summary["positions"][0]
        self.assertEqual(row["instrument_id"], "eq:2330")
        self.assertEqual(row["kind"], "cash_share")
        self.assertEqual(row["multiplier"], 1.0)
        self.assertNotIn("margin_reserved", row)
        self.assertEqual(row["average_price"], 2299.0)
        self.assertEqual(row["symbol"], "2330.TWSE")
        self.assertEqual(summary["_instrument_by_key"]["2330.TWSE"]["instrument_id"], "eq:2330")

    def test_future_flip_book_row_reports_closed_contracts_times_multiplier(self) -> None:
        store = self._store()
        store.project_event(
            self._fill(lfc=1, quantity=1.0, price=2300.0, future=True, margin_after=46000.0)
        )
        store.project_event(
            self._fill(lfc=2, quantity=-3.0, price=2290.0, future=True, margin_after=92000.0)
        )
        # Closes 1 long contract: 1 * 100 * (2290 - 2300) = -1000 gross; the flip reopens 2 short at 2290.
        summary = store.project_event(self._book(
            [self._future_row(-2.0, 2290.0, costs=100.0, realized_pnl=-1000.0)], fill_count=2))
        row = summary["positions"][0]
        self.assertEqual(row["quantity"], -2.0)
        self.assertEqual(row["average_price"], 2290.0)
        self.assertEqual(row["gross_realized_pnl"], -1000.0)
        self.assertEqual(row["costs"], 100.0)
        self.assertEqual(row["realized_pnl"], -1100.0)
        self.assertEqual(row["margin_reserved"], 92000.0)

    def _real_runtime(self):
        """The real paper runtime plus a summary store fed with exactly what it publishes."""
        from services.execution.lean_runtime import test_paper_runtime as tpr
        from services.execution.lean_runtime.instrument_candidates import governed_twse_holidays
        from services.execution.lean_runtime.paper_runtime import PaperExecutionAlgorithm, paper_account_identity

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        bindings = tpr.PaperAccountCarryTest.native_bindings()
        identity = paper_account_identity(bindings[-1])
        events: list[Any] = []
        algo = PaperExecutionAlgorithm(
            initial_cash=1_000_000.0, state_path=Path(tmp.name) / "book.json", event_sink=events.append,
            in_process_broker=True, holidays=governed_twse_holidays("2026-11-18"),
            risk_policy=tpr.TEST_POOL_RECORD["risk_policy"])
        algo._ensure_starting_cash()
        algo._ledger_started_at = "2026-11-01T00:00:00Z"
        algo._paper_account, algo._binding_lineage = dict(identity), ["new"]
        algo._performance_binding_id = algo._default_persona_binding_id = "new"
        algo._current_signal_metadata = {}
        base = {k: v for k, v in identity.items() if k != "deployment_mode"}
        store = RuntimeSummaryProjectionStore()
        sent: list[Any] = []

        deferred: list[Any] = []

        def record_for(ev: Any) -> dict[str, Any]:
            record = {
                "event_id": ev.event_id, "event_type": ev.event_type, **base,
                "created_at": f"2026-12-09T23:{len(sent) % 60:02d}:00Z", "binding_id": "new",
                "runtime_binding_id": "new", "deployment_stage": "paper", "environment": "paper",
                "metrics": ({"fill_quantity": ev.quantity, "fill_price": ev.fill_price}
                            if ev.event_type == "paper_fill_simulated" else dict(getattr(ev, "metrics", None) or {})),
                "metadata": {"symbol": ev.symbol, **dict(ev.metadata)}}
            sent.append(record)
            return record

        def feed(*, publish_book: bool = True, defer: tuple[str, ...] = ()) -> dict[str, Any]:
            """Project the runtime's events in order (those of types in ``defer`` are held back); then,
            optionally, its state snapshot carrying the published book."""
            for ev in events:
                record = record_for(ev)
                if ev.event_type in defer:
                    deferred.append(record)
                else:
                    store.project_event(record)
            events.clear()
            if publish_book:
                publish()
            return next(iter(store._summaries.values()))

        def book_record() -> dict[str, Any]:
            record = {
                "event_id": f"state-{len(sent)}", "event_type": "runtime_state_snapshot", **base,
                "created_at": f"2026-12-09T23:{len(sent) % 60:02d}:30Z", "binding_id": "new",
                "runtime_binding_id": "new", "deployment_stage": "paper", "environment": "paper",
                "metrics": {"state_snapshot": 1},
                "metadata": {"account_facts": algo.published_ledger_book()}}
            sent.append(record)
            return record

        def publish() -> dict[str, Any]:
            return store.project_event(book_record())

        def release() -> dict[str, Any]:
            for record in deferred:
                store.project_event(record)
            deferred.clear()
            return next(iter(store._summaries.values()))

        feed.publish, feed.release, feed.base, feed.book_record = publish, release, base, book_record
        feed.sent = sent
        return algo, store, feed

    def test_futures_open_pending_and_expiry_settlement_reach_the_summary_only_through_the_book(self) -> None:
        algo, store, feed = self._real_runtime()

        def future(side: str, price: float) -> None:
            algo.SetCurrentSignalContext({
                "instrument_id": self._FUTURE_ID, "kind": "stock_future", "contract": "QFF",
                "contract_month": "202611", "multiplier": 100.0, "persona_binding_id": "new",
                "price_basis": "futures_daily_settlement_prev_session", "futures_settlement_price": price,
                "price_date": "2026-11-11", "trade_date": "2026-11-12"})
            algo.SubmitTaiwanBrokerOrder("2330.TW", signal_id=f"s-{side}", side=side, quantity=2.0,
                                         quantity_type="CONTRACTS", action=side.upper())

        future("buy", 2300.0)
        summary = feed()
        self.assertEqual(summary["positions_source"], "ledger_book")
        self.assertEqual([(r["instrument_id"], r["kind"], r["quantity"], r["multiplier"])
                          for r in summary["positions"]], [(self._FUTURE_ID, "stock_future", 2.0, 100.0)])
        open_row = dict(summary["positions"][0])
        # Settlement pending: the contract is still held and still served from the book row.
        algo.SettleExpiringFutures("2026-11-18", final_settlement_source=None)
        book = algo.published_ledger_book()
        self.assertEqual(book["positions"][0]["status"], "settlement_pending")
        summary = feed()
        self.assertEqual([r["instrument_id"] for r in summary["positions"]], [self._FUTURE_ID])
        self.assertEqual(summary["positions"][0]["quantity"], open_row["quantity"])
        # Final settlement: the runtime books realized pnl and closes the contract in its book.
        algo.SettleExpiringFutures("2026-11-18", final_settlement_source=[{
            "Date": "20261118", "ContractCode": "QFF", "SettlementMonth": "202611", "SettlementPrice": "2310"}])
        # The paper_futures_settled event alone changes nothing; only the book that follows does.
        pending_summary = feed(publish_book=False)
        self.assertIn("paper_futures_settled", [r["event_type"] for r in feed.sent])
        self.assertEqual([r["instrument_id"] for r in pending_summary["positions"]], [self._FUTURE_ID])
        after_event_only = (pending_summary["positions"], pending_summary["position_count"],
                            pending_summary.get("executed_trade_count"))
        summary = feed()
        self.assertEqual(summary["positions"], [])
        self.assertEqual(summary["position_count"], 0)
        self.assertNotIn("positions_status", summary)
        book = algo.published_ledger_book()
        self.assertEqual(book["positions"], [])
        self.assertEqual(summary["ledger_book"]["account_facts"]["realized_pnl"], book["realized_pnl"])
        self.assertGreater(book["realized_pnl"], 0.0)  # (2310 - 2300) * 2 contracts * 100 booked by the runtime
        self.assertEqual(summary["ledger_book"]["account_facts"]["cash"], book["cash"])
        self.assertIsNotNone(after_event_only)
        # Replaying the settlement event is idempotent for the summary: nothing is booked twice.
        again = feed()
        self.assertEqual((again["positions"], again["position_count"]), ([], 0))
        self.assertEqual(again["ledger_book"]["account_facts"]["realized_pnl"], book["realized_pnl"])


class TestInstrumentCounterfactualRows(unittest.TestCase):
    """INSTRUMENT-DECISION-LEARNING-COUNTERFACTUAL-20261107 (AC 3)."""

    @staticmethod
    def _row_event(row: dict[str, Any], *, event_id: str) -> dict[str, Any]:
        event = TestPositionCostCurrencyBrokerProjection._ledger_fill(
            symbol="0050.TWSE",
            quantity=0.0,
            price=1.0,
            ledger_fill_count=None,
            created_at="2026-11-09T05:30:00Z",
            event_id=event_id,
            extra_metadata=dict(row),
        )
        event["event_type"] = "persona_instrument_counterfactual"
        event["metrics"] = {}
        return event

    def test_rows_fold_keyed_by_decision_and_instrument_and_leave_cash_summary_alone(self) -> None:
        from services.execution.lean_runtime import expression_replay as er
        from services.execution.lean_runtime.test_expression_replay import _cash, _fut, _record

        record = _record(
            "d-0050", "0050", "SHORT", 1.0,
            [_cash("0050", 104.95, 952), _fut("ssf:SRF:202611", "0050", 1000, 104.95, 8700.0, 2)],
            300000.0, {"eq:0050": [92.5], "ssf:SRF:202611": [92.5]},
        )
        result = er.replay([record], None)["decisions"][0]
        rows = er.counterfactual_rows(record, result)

        store = RuntimeSummaryProjectionStore()
        base = store.project_event(TestInstrumentAwarePositionProjection._fill(lfc=1, quantity=-5.0, price=2299.0))
        before = {k: v for k, v in base.items() if k not in ("health_summary",)}
        for index, row in enumerate(rows):
            summary = store.project_event(self._row_event(row, event_id=f"evt-cf-{index}"))
        # Redelivery of the same (decision, instrument) overwrites, never duplicates.
        summary = store.project_event(self._row_event(rows[0], event_id="evt-cf-redelivered"))

        stored = summary["instrument_counterfactuals"]
        self.assertEqual([(r["decision_id"], r["instrument_id"]) for r in stored],
                         [("d-0050", "eq:0050"), ("d-0050", "ssf:SRF:202611")])
        chosen = next(r for r in stored if r["chosen"])
        self.assertEqual((chosen["instrument_id"], chosen["pnl_cf"], chosen["units"]), ("ssf:SRF:202611", 24900.0, 2))
        self.assertEqual(stored[0]["event_id"], "evt-cf-redelivered")
        # Fills, positions, trade counts and cost basis are untouched.
        after = {k: v for k, v in summary.items() if k not in ("health_summary", "instrument_counterfactuals")}
        for key in ("positions", "position_count", "executed_trade_count", "ledger_fill_count", "_cost_by_symbol"):
            self.assertEqual(after.get(key), before.get(key), key)
        self.assertNotIn("instrument_counterfactuals", base)

    def test_row_without_decision_or_instrument_key_is_ignored(self) -> None:
        store = RuntimeSummaryProjectionStore()
        summary = store.project_event(self._row_event({"decision_id": "d-1"}, event_id="evt-bad"))
        self.assertNotIn("instrument_counterfactuals", summary)


class TestLedgerCashProjection(unittest.TestCase):
    """``ledger_cash`` rides on fill events and is published on the summary.

    The expression-layer inputs read it so the cash they size against is the
    paper ledger's, not a second store.
    """

    @staticmethod
    def _fill(lfc: int, cash: Any, **kwargs: Any) -> dict[str, Any]:
        event = TestInstrumentAwarePositionProjection._fill(
            lfc=lfc, quantity=kwargs.get("quantity", 10.0), price=kwargs.get("price", 2235.0)
        )
        if cash is not None:
            event["metadata"]["ledger_cash"] = cash
        return event

    @staticmethod
    def _book(revision: int, cash: Any) -> dict[str, Any]:
        return TestInstrumentAwarePositionProjection._book(
            [_lb_row("2330.TWSE", 10.0, 2235.0, instrument_id="eq:2330")], fill_count=revision,
            created_at=f"2026-11-05T03:0{revision}:00Z", cash=cash)

    def test_no_fill_means_no_ledger_cash(self) -> None:
        store = RuntimeSummaryProjectionStore()
        summary = store.project_event(_event())
        self.assertNotIn("ledger_cash", summary)

    def test_fill_events_never_publish_ledger_cash_only_the_book_does(self) -> None:
        store = RuntimeSummaryProjectionStore()
        # A fill that still carries a (legacy) ledger_cash field moves nothing and never becomes cash 0.
        first = store.project_event(self._fill(1, 77650.0))
        for key in ("ledger_cash", "ledger_cash_fill_count", "ledger_cash_as_of"):
            self.assertNotIn(key, first)
        self.assertEqual(first["positions_source"], "ledger_book_unavailable")

    def test_book_publishes_ledger_cash_and_the_latest_revision_wins(self) -> None:
        store = RuntimeSummaryProjectionStore()
        store.project_event(self._fill(1, 77650.0))
        first = store.project_event(self._book(1, 77650.0))
        self.assertEqual(first["ledger_cash"], 77650.0)
        self.assertEqual(first["ledger_cash_fill_count"], 1)
        store.project_event(self._fill(2, 55300.0))
        second = store.project_event(self._book(2, 55300.0))
        self.assertEqual(second["ledger_cash"], 55300.0)
        self.assertEqual(second["ledger_cash_fill_count"], 2)
        self.assertEqual(second["ledger_cash_as_of"], "2026-11-05T03:02:00Z")  # when this cash was first seen

    def test_a_replayed_older_book_or_fill_cannot_move_cash_backwards(self) -> None:
        store = RuntimeSummaryProjectionStore()
        store.project_event(self._fill(1, 77650.0))
        store.project_event(self._book(1, 77650.0))
        store.project_event(self._fill(2, 55300.0))
        store.project_event(self._book(2, 55300.0))
        replay = store.project_event(self._fill(1, 77650.0))
        self.assertEqual(replay["ledger_cash"], 55300.0)
        replay = store.project_event(self._book(1, 77650.0))
        self.assertEqual((replay["ledger_cash"], replay["ledger_cash_fill_count"]), (55300.0, 2))

    def test_a_non_finite_or_boolean_book_cash_is_never_served(self) -> None:
        store = RuntimeSummaryProjectionStore()
        store.project_event(self._book(1, 77650.0))
        for revision, bad in enumerate((float("nan"), float("inf"), True, "55300"), 2):
            summary = store.project_event(self._book(revision, bad))
            # Unusable cash is neither a number nor zero: the key is withheld, never a stale or fabricated value.
            for key in ("ledger_cash", "ledger_cash_fill_count", "ledger_cash_as_of"):
                self.assertNotIn(key, summary, (bad, key))


class TestPositionDecisionIdentityProjection(unittest.TestCase):
    """Open positions carry the decision that opened or last changed them.

    Event shapes are the real 2026-11-10 paper decisions: trade_decision
    carries metadata.decision_id and metadata.expression_decision, the fill
    carries the instrument fields and no reason of its own.
    """

    _CASH_DECISION = "dec-rb-3823397e125e4579ba5f4174067087ed-b5fa95075d12d756f69c821b"
    _FUTURE_DECISION = "dec-rb-3516fc86e6f84649a499fc89f3c562b3-b16d6712794d6cec3472fe30"

    @staticmethod
    def _decision(
        *, decision_id: str, instrument_id: str, reason_code: str, units: int, n: int
    ) -> dict[str, Any]:
        event = TestPositionCostCurrencyBrokerProjection._ledger_fill(
            symbol="2330",
            ledger_fill_count=None,
            created_at=f"2026-11-10T07:01:3{n}Z",
            event_id=f"evt-decision-{n}",
            extra_metadata={
                "decision_id": decision_id,
                "view_direction": "long",
                "expression_decision": {
                    "instrument_id": instrument_id,
                    "reason_code": reason_code,
                    "units": units,
                    "side": "buy",
                },
            },
        )
        event["event_type"] = "trade_decision"
        event.pop("metrics")
        return event

    @staticmethod
    def _fill(*, lfc: int, qty: float, price: float, meta: dict[str, Any]) -> dict[str, Any]:
        return TestPositionCostCurrencyBrokerProjection._ledger_fill(
            symbol="2330",
            quantity=qty,
            price=price,
            ledger_fill_count=lfc,
            created_at=f"2026-11-10T07:01:4{lfc}Z",
            extra_metadata=meta,
        )

    def test_cash_share_and_stock_future_rows_carry_decision_identity(self) -> None:
        store = RuntimeSummaryProjectionStore()
        store.project_event(
            self._decision(
                decision_id=self._CASH_DECISION,
                instrument_id="eq:2330",
                reason_code="long_cash",
                units=43,
                n=1,
            )
        )
        store.project_event(
            self._fill(
                lfc=1,
                qty=43.0,
                price=2285.0,
                meta={"instrument_id": "eq:2330", "kind": "cash_share", "multiplier": 1.0},
            )
        )
        store.project_event(
            self._decision(
                decision_id=self._FUTURE_DECISION,
                instrument_id="ssf:SRF:202611",
                reason_code="long_lever",
                units=2,
                n=2,
            )
        )
        summary = store.project_event(
            self._fill(
                lfc=2,
                qty=2.0,
                price=97.1,
                meta={
                    "instrument_id": "ssf:SRF:202611",
                    "kind": "stock_future",
                    "multiplier": 100.0,
                    "contract_month": "202611",
                    "initial_margin_reserved": 8700.0,
                },
            )
        )
        # The runtime's book lists both positions; the fills and decisions only label them.
        summary = store.project_event(
            TestPositionCostCurrencyBrokerProjection._book(
                [
                    _book_row("2330", 43.0, 2285.0, instrument_id="eq:2330"),
                    _book_row("2330", 2.0, 97.1, instrument_id="ssf:SRF:202611", kind="stock_future",
                              contract="SRF", contract_month="202611", multiplier=100.0),
                ],
                revision=2,
                created_at="2026-11-10T07:01:50Z",
            )
        )
        rows = {r.get("instrument_id"): r for r in summary["positions"]}
        cash = rows["eq:2330"]
        self.assertEqual(cash["decision_id"], self._CASH_DECISION)
        self.assertEqual(cash["reason_code"], "long_cash")
        future = rows["ssf:SRF:202611"]
        self.assertEqual(future["decision_id"], self._FUTURE_DECISION)
        self.assertEqual(future["reason_code"], "long_lever")

    def test_later_fill_overwrites_and_missing_decision_leaves_row_without_keys(self) -> None:
        store = RuntimeSummaryProjectionStore()
        store.project_event(self._fill(lfc=1, qty=5.0, price=2299.0, meta={}))
        summary = store.project_event(
            TestPositionCostCurrencyBrokerProjection._book(
                [_book_row("2330", 5.0, 2299.0, instrument_id="eq:2330")], revision=1,
                created_at="2026-11-10T07:01:45Z",
            )
        )
        row = summary["positions"][0]
        self.assertNotIn("decision_id", row)
        self.assertNotIn("reason_code", row)
        store.project_event(
            self._decision(
                decision_id=self._CASH_DECISION,
                instrument_id="eq:2330",
                reason_code="long_cash",
                units=3,
                n=1,
            )
        )
        summary = store.project_event(
            self._fill(
                lfc=2,
                qty=3.0,
                price=2300.0,
                meta={"instrument_id": "eq:2330", "kind": "cash_share", "multiplier": 1.0},
            )
        )
        summary = store.project_event(
            TestPositionCostCurrencyBrokerProjection._book(
                [_book_row("2330", 8.0, 2299.375, instrument_id="eq:2330")], revision=2,
                created_at="2026-11-10T07:01:55Z",
            )
        )
        row = summary["positions"][0]
        self.assertEqual(row["decision_id"], self._CASH_DECISION)
        self.assertEqual(row["reason_code"], "long_cash")


class TestPositionNetPnlRecognizedCosts(unittest.TestCase):
    """TELEMETRY-POSITION-NET-PNL-COSTS-20261111: net realized carries costs."""

    _SRF = "ssf:SRF:202611"
    _SRF_MARK_AS_OF = "2026-11-10T00:00:00Z"

    @classmethod
    def _fut_fill(cls, *, lfc: int, qty: float, price: float, **extra: Any) -> dict[str, Any]:
        meta = {
            "instrument_id": cls._SRF,
            "kind": "stock_future",
            "multiplier": 1000.0,
            "contract_month": "202611",
            "initial_margin_reserved": 17400.0,
            "fee": 16.0,
            "tax": 3.884,
        }
        meta.update(extra)
        return TestPositionCostCurrencyBrokerProjection._ledger_fill(
            symbol="0050.TWSE",
            quantity=qty,
            price=price,
            ledger_fill_count=lfc,
            created_at=f"2026-11-10T07:01:4{lfc}Z",
            extra_metadata=meta,
        )

    @classmethod
    def _mark(cls, price: float, fill_count: int) -> dict[str, Any]:
        event = TestPositionCostCurrencyBrokerProjection._mark_snapshot(
            symbol="0050.TWSE",
            price=price,
            fill_count=fill_count,
            as_of=cls._SRF_MARK_AS_OF,
            created_at="2026-11-10T08:00:00Z",
        )
        event["metadata"]["mark_refs"][0]["symbol"] = cls._SRF
        return event

    @classmethod
    def _srf_row(cls, quantity: float, average: float, *, costs: float, realized: float = 0.0) -> dict[str, Any]:
        return _book_row(
            "0050.TWSE", quantity, average, instrument_id=cls._SRF, kind="stock_future", contract="SRF",
            contract_month="202611", multiplier=1000.0, costs=costs, realized_pnl=realized,
        )

    @staticmethod
    def _book(rows: list[dict[str, Any]], *, revision: int, **facts: Any) -> dict[str, Any]:
        return TestPositionCostCurrencyBrokerProjection._book(
            rows, revision=revision, created_at=f"2026-11-10T07:01:4{revision}Z", **facts)

    def test_hosted_real_shape_net_components_sum_to_net_total(self) -> None:
        # Real sanitized rb-3516 shape: 2 contracts @ 97.1, x1000, fee 16 + tax 3.884, ledger cash
        # 99980.116 from 100000, margin 17400. The runtime book carries the costs; the fill labels the margin.
        store = RuntimeSummaryProjectionStore()
        store.project_event(self._fut_fill(lfc=1, qty=2.0, price=97.1))
        store.project_event(self._book([self._srf_row(2.0, 97.1, costs=19.884)], revision=1,
                                       cash=99980.116, initial_cash=100000.0))
        summary = store.project_event(self._mark(97.1, 1))
        row = summary["positions"][0]
        self.assertEqual(row["instrument_id"], self._SRF)
        self.assertEqual(row["gross_realized_pnl"], 0.0)
        self.assertEqual(row["costs"], 19.884)
        self.assertEqual(row["realized_pnl"], -19.884)
        self.assertEqual(row["unrealized_pnl"], 0.0)
        self.assertEqual(row["margin_reserved"], 17400.0)
        # The served cash is the book's, and the net pnl the rows add up to is the book's net pnl.
        net_total = summary["ledger_cash"] - 100000.0  # no price move: cash change is the costs
        self.assertAlmostEqual(row["realized_pnl"] + row["unrealized_pnl"], net_total, delta=0.01)

    def test_duplicate_and_replayed_book_serves_cost_once(self) -> None:
        # Converted from "a replayed fill applies its cost once": the book carries the cost already.
        store = RuntimeSummaryProjectionStore()
        book = self._book([self._srf_row(2.0, 97.1, costs=19.884)], revision=1)
        store.project_event(book)
        store.project_event(dict(book))
        store.project_event(dict(book, event_id="evt-book-republished"))  # same revision, new event id
        summary = store.project_event(self._mark(97.1, 1))
        self.assertEqual(summary["positions"][0]["costs"], 19.884)
        # Reload/restart: a fresh store replaying the same book matches.
        fresh = RuntimeSummaryProjectionStore()
        fresh.project_event(book)
        again = fresh.project_event(self._mark(97.1, 1))
        self.assertEqual(again["positions"][0]["realized_pnl"], -19.884)
        self.assertEqual(again["positions"][0]["costs"], 19.884)

    def test_partial_close_and_reversal_keep_gross_and_costs_separate(self) -> None:
        # Short 2 @100, cover 1 @98 (+2000), buy 3 @99 closes 1 short (+1000) and reverses to long 2 @99,
        # costs 20 + 10 + 30. The runtime book publishes gross 3000 and costs 60; telemetry nets them.
        store = RuntimeSummaryProjectionStore()
        summary = store.project_event(self._book(
            [self._srf_row(2.0, 99.0, costs=60.0, realized=3000.0)], revision=3))
        row = summary["positions"][0]
        self.assertEqual(row["quantity"], 2.0)
        self.assertEqual(row["average_price"], 99.0)
        self.assertEqual(row["gross_realized_pnl"], 3000.0)
        self.assertEqual(row["costs"], 60.0)
        self.assertEqual(row["realized_pnl"], 2940.0)

    def test_multi_instrument_costs_are_allocated_per_instrument(self) -> None:
        store = RuntimeSummaryProjectionStore()
        summary = store.project_event(self._book(
            [
                self._srf_row(2.0, 97.1, costs=19.884),
                # Zero-cost cash fill: recorded zero, not copied from the runtime total.
                _book_row("2330.TWSE", 43.0, 2285.0, instrument_id="eq:2330", costs=0.0),
            ],
            revision=2, total_costs=19.884,
        ))
        rows = {r["instrument_id"]: r for r in summary["positions"]}
        self.assertEqual(rows[self._SRF]["costs"], 19.884)
        self.assertEqual(rows["eq:2330"]["costs"], 0.0)
        self.assertEqual(rows["eq:2330"]["realized_pnl"], 0.0)

    def test_stale_mark_keeps_costs_and_leaves_unrealized_unknown(self) -> None:
        store = RuntimeSummaryProjectionStore()
        store.project_event(self._book([self._srf_row(2.0, 97.1, costs=19.884)], revision=1))
        summary = store.project_event(
            TestPositionCostCurrencyBrokerProjection._mark_snapshot(
                symbol="0050.TWSE", price=97.1, fill_count=1,
                as_of="2026-11-01T00:00:00Z", created_at="2026-11-10T08:00:00Z",
            )
        )
        row = summary["positions"][0]
        self.assertEqual(row["realized_pnl"], -19.884)
        self.assertNotIn("unrealized_pnl", row)

    def test_settlement_event_has_no_effect_the_book_carries_the_settlement_cost(self) -> None:
        # Converted from "the settlement cost applies once": paper_futures_settled no longer changes the
        # summary, so replaying it cannot double count; the settled cost and pnl are the book's.
        store = RuntimeSummaryProjectionStore()
        before = store.project_event(self._book(
            [self._srf_row(2.0, 97.1, costs=19.884)], revision=1))
        settled = TestPositionCostCurrencyBrokerProjection._ledger_fill(
            symbol="0050.TWSE", quantity=0.0, price=98.0, ledger_fill_count=None,
            created_at="2026-11-18T05:30:00Z", event_id="evt-settle-net",
            extra_metadata={
                "instrument_id": self._SRF, "kind": "stock_future", "multiplier": 1000.0,
                "realized_pnl": 1800.0, "settlement_fee": 5.0, "fee": 10.0, "tax": 4.0,
            },
        )
        settled["event_type"] = "paper_futures_settled"
        settled["metrics"] = {}
        positions_before = before["positions"]
        store.project_event(settled)
        again = store.project_event(dict(settled))
        self.assertEqual(again["positions"], positions_before)
        self.assertEqual(again["positions"][0]["costs"], 19.884)
        # The runtime's next book carries the settlement: realized 1800 gross, costs 19.884 + 14.
        after = store.project_event(self._book(
            [self._srf_row(2.0, 98.0, costs=33.884, realized=1800.0)], revision=2))
        self.assertEqual(after["positions"][0]["costs"], 33.884)
        self.assertEqual(after["positions"][0]["gross_realized_pnl"], 1800.0)
        self.assertAlmostEqual(after["positions"][0]["realized_pnl"], 1800.0 - 33.884, places=9)


def test_pnl_capital_and_period_are_one_observation_and_clear_on_legacy_update(tmp_path):
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "summary.json"))
    def pnl_event(at, **metrics):
        event = _event("pnl_snapshot", created_at=at)
        event["event_id"] = "pnl-" + at
        event["metrics"] = {"pnl": 207.0, **metrics}
        return event
    source = pnl_event("2026-11-12T04:10:00Z", initial_cash=100000.0,
                       pnl_period_start_at="2026-10-01T00:00:00Z")
    summary = store.project_event(source)
    assert summary["initial_cash"] == 100000.0
    assert summary["pnl_period_start_at"] == "2026-10-01T00:00:00Z"
    summary = store.project_event(pnl_event("2026-11-12T04:00:00Z", initial_cash=5.0))
    assert summary["initial_cash"] == 100000.0
    summary = store.project_event(_event("heartbeat", created_at="2026-11-12T04:11:00Z"))
    assert summary["initial_cash"] == 100000.0 and summary["pnl_at"] == "2026-11-12T04:10:00Z"
    summary = store.project_event(pnl_event("2026-11-12T04:12:00Z"))
    assert "initial_cash" not in summary and "pnl_period_start_at" not in summary


def _order_fact_event(kind, order_id, at, quantity=None, *, filled=None, runtime_id="return-runtime-0", binding_id="test-binding", fill_id=None):
    event = _event(kind, created_at=at)
    event.update(runtime_id=runtime_id, binding_id=binding_id, event_id=f"{kind}-{order_id}-{fill_id or at}")
    event["metrics"] = {}
    if quantity is not None:
        event["metrics"]["order_quantity"] = quantity
    if filled is not None:
        event["metrics"]["fill_quantity"] = filled
    event["metadata"].update(order_id=order_id)
    if fill_id:
        event["metadata"]["fill_id"] = fill_id
    return event


def test_period_fill_rate_quantity_weighting_replay_and_window(tmp_path):
    from services.telemetry.runtime_summary import period_fill_rate
    path = str(tmp_path / "orders.json")
    events = [
        _order_fact_event("order_submitted", "large", "2026-10-01T00:00:00Z", 100),
        _order_fact_event("paper_fill_simulated", "large", "2026-10-02T00:00:00Z", filled=-25, fill_id="part-1"),
        _order_fact_event("paper_fill_simulated", "large", "2026-10-03T00:00:00Z", filled=25, fill_id="part-2"),
        _order_fact_event("order_rejection", "reject", "2026-11-01T00:00:00Z", 10),
        _order_fact_event("order_rejection", "previous", "2026-09-30T23:59:59Z", 1000),
        _order_fact_event("order_rejection", "next", "2027-01-01T00:00:00Z", 1000),
        _order_fact_event("paper_order_simulated", "noop", "2026-11-02T00:00:00Z"),
    ]
    # Out-of-order deliveries, retries with fresh event IDs, and restarts.
    for event in [*reversed(events), *events, {**events[1], "event_id": "fresh-retry-id"}]:
        RuntimeSummaryProjectionStore(path=path).project_event(event)
    summary = RuntimeSummaryProjectionStore(path=path).get("return-runtime-0")
    window = {"start_at": "2026-10-01T08:00:00+08:00", "end_exclusive_at": "2027-01-01T00:00:00Z", "timezone": "UTC"}
    result = period_fill_rate(["return-runtime-0"], [summary, summary], window)
    assert result["fill_rate"] == 50 / 110
    assert result["fill_rate_details"]["numerator"] == 50
    assert result["fill_rate_details"]["denominator"] == 110
    assert len(result["fill_rate_details"]["sources"]) == 2


def test_fill_rate_reject_only_and_no_submissions_are_distinct(tmp_path):
    path = str(tmp_path / "orders.json")
    store = RuntimeSummaryProjectionStore(path=path)
    noop = _order_fact_event("paper_order_simulated", "noop", "2026-11-02T00:00:00Z")
    noop["metrics"]["fill_rate"] = 0.0
    assert store.project_event(noop)["fill_rate"] is None
    rejection = _order_fact_event("order_rejection", "reject", "2026-11-03T00:00:00Z", 10)
    assert store.project_event(rejection)["fill_rate"] == 0.0
    heartbeat = _order_fact_event("heartbeat", "hb", "2026-11-04T00:00:00Z")
    heartbeat["metrics"]["fill_rate"] = 1.0
    assert store.project_event(heartbeat)["fill_rate"] == 0.0


def test_fill_rate_missing_or_conflicting_requests_fail_closed(tmp_path):
    from services.telemetry.runtime_summary import period_fill_rate
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "orders.json"))
    fill = _order_fact_event("paper_fill_simulated", "order", "2026-11-02T00:00:00Z", filled=4)
    summary = store.project_event(fill)
    assert summary["fill_rate"] is None
    assert summary["fill_rate_details"]["reason"] == "missing_submitted_quantity"
    submitted = _order_fact_event("order_submitted", "order", "2026-11-01T00:00:00Z", 10)
    summary = store.project_event(submitted)
    assert summary["fill_rate"] == 0.4
    assert period_fill_rate(["return-runtime-0", "missing"], [summary])["fill_rate"] is None
    for invalid in [None, 0, True, float("inf"), 3, 11]:
        bad = {**submitted, "metrics": {"order_quantity": invalid}, "event_id": "conflicting"}
        isolated = RuntimeSummaryProjectionStore(path=str(tmp_path / f"invalid-{invalid}.json"))
        isolated.project_event(fill)
        summary = isolated.project_event(bad)
        # 11 is valid by itself, but conflicts with the original denominator.
        if invalid == 11:
            summary = isolated.project_event(submitted)
        assert summary["fill_rate"] is None


def test_fill_rate_isolated_by_tenant_and_binding_rollover(tmp_path):
    path = str(tmp_path / "orders.json")
    store = RuntimeSummaryProjectionStore(path=path)
    event = _order_fact_event("order_rejection", "order", "2026-11-01T00:00:00Z", 10)
    for tenant, qty in [("a", 10), ("b", 20)]:
        store.project_event({**event, "tenant_id": tenant, "metrics": {"order_quantity": qty}})
    for tenant, qty in [("a", 10), ("b", 20)]:
        summary = RuntimeSummaryProjectionStore(path=path).get("return-runtime-0", tenant_id=tenant)
        assert summary["fill_rate_details"]["denominator"] == qty
    newer = _order_fact_event("order_rejection", "new", "2026-12-01T00:00:00Z", 3, binding_id="new-binding")
    newer["tenant_id"] = "a"
    newer["metadata"]["runtime_binding_effective_at"] = newer["created_at"]
    summary = store.project_event(newer)
    assert summary["fill_rate_details"]["denominator"] == 3
    assert {fact["binding_id"] for fact in summary["order_execution_observations"]} == {"new-binding"}


def test_fill_rate_malformed_sources_stay_unknown(tmp_path):
    from copy import deepcopy
    from services.telemetry.runtime_summary import period_fill_rate
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "malformed.json"))
    summary = store.project_event(_order_fact_event("order_rejection", "order", "2026-11-01T00:00:00Z", 10))
    assert summary["fill_rate_at"] == "2026-11-01T00:00:00Z"
    for key, invalid in [("quantity", True), ("quantity", float("nan")), ("binding_id", []),
                         ("runtime_id", "other"), ("order_id", {}), ("event_id", None),
                         ("as_of", "2026-11-01T00:00:00")]:
        record = deepcopy(summary)
        record["order_execution_observations"][0][key] = invalid
        assert period_fill_rate(["return-runtime-0"], [record])["fill_rate"] is None
    for invalid in [None, 1, {}, "bad"]:
        assert period_fill_rate(["return-runtime-0"], [{**summary, "order_execution_observations": invalid}])["fill_rate"] is None


def test_fill_rate_submission_cohort_excludes_cross_quarter_fills(tmp_path):
    from services.telemetry.runtime_summary import period_fill_rate
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "cross-quarter.json"))
    for event in [
        _order_fact_event("order_submitted", "old", "2026-09-30T23:59:59Z", 100),
        _order_fact_event("paper_fill_simulated", "old", "2026-10-02T00:00:00Z", filled=100),
        _order_fact_event("order_submitted", "new", "2026-12-31T23:59:59Z", 10),
        _order_fact_event("paper_fill_simulated", "new", "2027-01-01T00:00:00Z", filled=10),
    ]:
        summary = store.project_event(event)
    window = {"start_at": "2026-10-01T00:00:00Z", "end_exclusive_at": "2027-01-01T00:00:00Z"}
    result = period_fill_rate(["return-runtime-0"], [summary], window)
    assert result["fill_rate"] == 0.0
    assert result["fill_rate_details"]["denominator"] == 10
    assert all("paper_fill_simulated" not in event_id for event_id in result["fill_rate_details"]["sources"][0]["event_ids"])


class TestMemberBookSummary(unittest.TestCase):
    runtime = "rt-3b65a843"
    old = "rb-2a0ee9b30df6470685761d85511e188f"
    current = "rb-f9387b87d88d452d8a390e6ed976995c"
    member = "artifact-persona-paper-a81b4fd15944698341aa"
    capital = "pcb-persona-paper-a81b4fd15944698341aa"
    tenant = "tenant-default"
    persona = "persona-a81b4fd15944698341aa"

    def setUp(self):
        from datetime import timedelta
        from services.execution.lean_runtime.member_virtual_book import MemberVirtualBooks

        # Reproduce the reported snapshot shape with the runtime formatter.
        # Fixture prices give the two reported rounded net returns. They are
        # synthetic, as are the source refs. Only envelope prefixes were supplied.
        runtime = MemberVirtualBooks()
        end = datetime(2026, 12, 29, 5, 30, tzinfo=timezone.utc)
        days = [end - timedelta(days=i) for i in range(60)]
        sessions = [d for d in days if d.weekday() < 5 and d.day != 25][:36][::-1]
        for binding, envelope, exposure, change in (
            (self.old, "39414750fa5e", -0.38, 0.020031245),
            (self.current, "307fc5109e5d", 1.0, -0.003914768),
        ):
            rows = []
            for i, day in enumerate(sessions):
                price = 100 * (1 + change) ** max(0, i - 1)
                rows.append({"event_time": day.isoformat(), "price": price, "open": price,
                             "source_ref": f"fixture:0050:{day.date()}", "exposure": exposure,
                             "direction": 1 if exposure > 0 else -1,
                             "carried": binding == self.old and day.date().isoformat() >= "2026-12-15"})
            runtime.books[json.dumps([binding, envelope, self.member, "0050.TWSE"])] = {
                "binding_id": binding, "envelope_checksum": envelope, "member_id": self.member,
                "artifact_id": self.member, "version": "1.0.0", "virtual_only": False,
                "checksum": "sha256:ac953240e1e4350c97be1ca712b350c4cb1a307efb857c2dbe75e347ced9e7f1",
                "symbol": "0050.TWSE", "underlying_count": 1, "observations": rows,
                "official_open": {"latest_official_bar": "2026-12-29"},
            }
        self.before, self.after = runtime.snapshot()

    def snapshot(self, books, *, lineage=None, binding=None, revision=1):
        event = _book_event([], runtime_id=self.runtime, binding_id=binding or self.current,
                            tenant_id=self.tenant, capital_pool_id="pool-persona-paper-a81b4fd15944698341aa",
                            created_at="2026-12-30T23:02:15Z", lineage=lineage, revision=revision)
        event["persona_capital_binding_id"] = self.capital
        event["metadata"]["member_virtual_books"] = books
        if event["binding_id"] == self.current:
            event["metadata"]["runtime_binding_effective_at"] = "2026-12-15T10:04:48Z"
        return event

    def test_december_snapshot_reaches_both_readers_once_in_either_order(self):
        from unittest.mock import patch
        from services.evolution.auto_consumer_runtime import PoolOwner
        from services.knowledge import case_file

        for book, net, exposure in ((self.before, -0.2295, -0.38), (self.after, -0.1261, 1.0)):
            self.assertEqual(book["observation_count"], 35)
            self.assertEqual(book["as_of"][:10], "2026-12-29")
            self.assertAlmostEqual(book["net_of_costs"]["total_return"], net, places=4)
            self.assertEqual(book["fills"][-1]["exposure_after"], exposure)
        for books in ([self.before, self.after], [self.after, self.before]):
            store = RuntimeSummaryProjectionStore()
            result = store.project_event(self.snapshot(books))
            self.assertEqual(result["member_virtual_books"], [self.after])
            payload = {"summaries": store.list(tenant_id=self.tenant)}
            pool = {"persona_id": self.persona, "members": [{"artifact_ref": self.member, "stage": "active"}]}
            bindings = [{"persona_id": self.persona, "tenant_id": self.tenant,
                         "binding_id": self.capital, "status": "active"}]
            owner = PoolOwner({"EVOLUTION_DEFAULT_TENANT_ID": self.tenant})
            with patch.object(owner, "call", side_effect=[payload, bindings]):
                selected = owner.books(pool)
            self.assertEqual(list(selected), [self.member])
            self.assertAlmostEqual(selected[self.member]["total_return"], -0.1261, places=4)

            def read(endpoint, path, **kwargs):
                if path == "/api/telemetry/runtime-summaries":
                    return payload
                if path.endswith("/strategy-pool"):
                    return pool
                raise case_file.OwnerUnavailable("owner_unconfigured")

            subject = case_file.Subject("consult", self.persona, self.tenant, "momentum",
                                        member_artifact_refs=(self.member,), persona_capital_binding_id=self.capital)
            caller = case_file.Caller(self.persona, ("persona",), "session", self.persona)
            with patch.object(case_file, "http_json", side_effect=read):
                case = case_file.compose_case_file(subject, caller, case_file.Owners())
            items = [i for i in case["groups"]["facts"]["items"] if i["kind"] == "member_virtual_book"]
            self.assertEqual([i["source_id"] for i in items], [self.member])
            self.assertIn(self.current, items[0]["excerpt"])

    def test_switch_gap_prefers_last_predecessor_even_with_equal_marks_and_replays(self):
        ancestor = dict(self.before, binding_id="rb-ancestor", envelope_checksum="earlier")
        lineage = ["rb-ancestor", self.old, self.current]
        events = [
            self.snapshot([self.before], binding=self.old),
            self.snapshot([self.before, ancestor], lineage=lineage, revision=2),
            self.snapshot([self.after, self.before], lineage=lineage, revision=3),
        ]
        original = json.dumps(events)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runtime_summaries.json"
            store = RuntimeSummaryProjectionStore(path)
            for index, event in enumerate(events):
                expected = self.after if index == 2 else self.before
                projected = store.project_event(event)
                self.assertEqual(projected["binding_id"], event["binding_id"])
                self.assertEqual(projected["member_virtual_books"], [expected])
                store.close()
                store = RuntimeSummaryProjectionStore(path)
                self.assertEqual(store.get(self.runtime)["member_virtual_books"], [expected])
                replay = RuntimeSummaryProjectionStore()
                for prior in json.loads(original)[:index + 1]:
                    replay.project_event(prior)
                self.assertEqual(replay.list()[0]["member_virtual_books"], [expected])
            late = store.project_event(events[0])
            self.assertEqual(late["member_virtual_books"], [self.after])
            self.assertEqual(late["projection_diagnostics"]["binding_rollover_rejection_count"], 1)
            store.close()
        self.assertEqual(json.dumps(events), original)

    def test_newest_recorded_window_and_ambiguous_envelopes(self):
        # Envelope hashes cannot order two publications. A strictly newer
        # window wins, while a shared carried mark gives no tie breaker.
        for binding in (self.old, self.current):
            latest = dict(self.after, binding_id=binding)
            for other_binding in (binding, "rb-ancestor"):
                if binding == self.current and other_binding != binding:
                    continue
                earlier = dict(self.before, binding_id=other_binding, as_of="2026-12-29T13:00:00+08:00")
                for books in ([latest, earlier], [earlier, latest]):
                    result = RuntimeSummaryProjectionStore().project_event(self.snapshot(books))
                    self.assertEqual(result["member_virtual_books"], [latest])
                for change in ({"as_of": latest["as_of"]}, {"as_of": None}, {"as_of": "unknown"},
                               {"checksum": "changed"}, {"artifact_id": "other-artifact"}):
                    result = RuntimeSummaryProjectionStore().project_event(
                        self.snapshot([latest, {**earlier, **change}]))
                    self.assertEqual(result["member_virtual_books"], [])
                    self.assertEqual(result["projection_diagnostics"]["ambiguous_member_virtual_books"],
                                     [self.member])

    def test_unique_and_removed_member_rows_are_byte_preserved_until_omitted(self):
        removed = dict(self.before, member_id="removed-member", artifact_id="removed-member")
        store = RuntimeSummaryProjectionStore()
        books = [removed, self.after]
        result = store.project_event(self.snapshot(books))
        self.assertEqual(json.dumps(result["member_virtual_books"]), json.dumps(books))
        self.assertEqual(json.dumps(result), json.dumps(next(iter(store._summaries.values()))))
        mixed = store.project_event(self.snapshot([removed, self.after, self.before], revision=2))
        self.assertEqual(mixed["member_virtual_books"], books)
        self.assertEqual(store.project_event(self.snapshot([], revision=3))["member_virtual_books"], [])


# --- runtime_state_snapshot (PAPER-RUNTIME-STATE-SNAPSHOT-ON-CHANGE-20261117) ---

_STATE_SEQUENCE = [
    ("2026-11-02T00:00:00Z", {"status": "marks_unavailable", "attempted_at": "2026-11-02T00:00:00Z", "fill_count": 1},
     [{"member_id": "m1", "cash": 100.0}]),
    ("2026-11-03T00:00:00Z", {"status": "valued", "attempted_at": "2026-11-03T00:00:00Z", "fill_count": 2},
     [{"member_id": "m1", "cash": 90.0}]),
    ("2026-11-04T00:00:00Z", {"status": "invalid_ledger", "attempted_at": "2026-11-04T00:00:00Z", "fill_count": 2},
     [{"member_id": "m1", "cash": 90.0}, {"member_id": "m2", "cash": 5.0}]),
]


def _state_event(event_type, idx, created_at, perf, books):
    event = _event(event_type, created_at=created_at)
    event["event_id"] = f"evt-state-{idx}"
    event["metadata"]["performance_telemetry"] = dict(perf)
    event["metadata"]["member_virtual_books"] = [dict(b) for b in books]
    return event


def _fold(tmp_path, name, events):
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / name))
    summary = None
    for event in events:
        summary = store.project_event(event)
    return summary


_COMPARED_KEYS = ("quarter_equity_observations", "member_virtual_books", "ledger_fill_count")


def _state_events(event_type):
    return [_state_event(event_type, i, *row) for i, row in enumerate(_STATE_SEQUENCE)]


def test_snapshot_and_legacy_heartbeat_shapes_produce_identical_summary(tmp_path):
    old = _fold(tmp_path, "old.json", _state_events("heartbeat"))
    new = _fold(tmp_path, "new.json", _state_events("runtime_state_snapshot"))
    assert old["member_virtual_books"] == new["member_virtual_books"] and new["member_virtual_books"]
    for key in _COMPARED_KEYS:
        assert old.get(key) == new.get(key), key
    assert [o["reason"] for o in new["quarter_equity_observations"]] == ["marks_unavailable", "invalid_ledger"]


def test_summary_keeps_last_state_without_new_snapshot_and_survives_heartbeat_retention(tmp_path):
    snapshots = _state_events("runtime_state_snapshot")
    liveness = []
    for i in range(5):
        hb = _event("heartbeat", created_at=f"2026-11-0{i + 2}T12:00:00Z")
        hb["event_id"] = f"evt-live-{i}"
        liveness.append(hb)
    full = sorted(snapshots + liveness, key=lambda e: e["created_at"])
    # Retention removed every heartbeat; liveness-only heartbeats carry no state.
    retained = [e for e in full if e["event_type"] != "heartbeat"]
    with_hb = _fold(tmp_path, "full.json", full)
    without_hb = _fold(tmp_path, "retained.json", retained)
    for key in _COMPARED_KEYS:
        assert with_hb.get(key) == without_hb.get(key), key
    assert without_hb["member_virtual_books"][-1]["member_id"] == "m2"
    # A later liveness-only heartbeat does not erase state.
    assert with_hb["member_virtual_books"] == without_hb["member_virtual_books"]


# --- PAPER-RUNTIME-STATE-SNAPSHOT-CHANGE-DETECTION-20261118 ---


def _valued_snapshots(count):
    # a long run of change-detected snapshots followed by a final state
    events = []
    for i in range(count):
        events.append(
            _state_event(
                "runtime_state_snapshot", i, f"2026-11-{2 + i:02d}T00:00:00Z",
                {"status": "valued", "attempted_at": f"2026-11-{2 + i:02d}T00:00:00Z", "fill_count": i + 1},
                [{"member_id": "m1", "cash": 100.0 - i}],
            )
        )
    return events


def test_summary_unchanged_when_retention_keeps_oldest_newest_and_unknown_status_snapshots(tmp_path):
    events = _valued_snapshots(6)
    events[2]["metadata"]["performance_telemetry"]["status"] = "marks_unavailable"
    # retention rule: keep oldest, newest and quarter-equity "unknown" history per runtime
    kept = [e for i, e in enumerate(events) if i in (0, 2, 5)]
    full = _fold(tmp_path, "full.json", events)
    retained = _fold(tmp_path, "kept.json", kept)
    for key in _COMPARED_KEYS:
        assert full.get(key) == retained.get(key), key


def test_rollback_release_summarises_reduced_snapshot_stream(tmp_path):
    # The projection is unchanged by this task, so the previously accepted
    # release reads the reduced stream (only real changes) like a full one.
    full = _valued_snapshots(6)
    # a no-change duplicate carrying only a new attempted_at, which this change stops emitting
    duplicate = _state_event(
        "runtime_state_snapshot", 99, "2026-11-08T00:00:00Z",
        {"status": "valued", "attempted_at": "2026-11-08T00:00:00Z", "fill_count": 6},
        [{"member_id": "m1", "cash": 95.0}],
    )
    with_dup = _fold(tmp_path, "dup.json", full + [duplicate])
    reduced = _fold(tmp_path, "reduced.json", full)
    for key in ("member_virtual_books", "ledger_fill_count"):
        assert with_dup.get(key) == reduced.get(key), key


def test_runtime_state_snapshot_account_and_policy_facts_are_bounded_and_replay_idempotent(tmp_path):
    store = RuntimeSummaryProjectionStore(path=str(tmp_path / "idle_facts.json"))
    snap1 = _state_event(
        "runtime_state_snapshot",
        1,
        "2026-11-25T01:00:00Z",
        {"status": "no_fills", "attempted_at": "2026-11-25T01:00:00Z"},
        [],
    )
    # The runtime's real flat book (a revision, no rows); a bare {cash, fill_count} dict is not a book.
    snap1["metadata"]["account_facts"] = _lb_facts(
        [], revision=1, cash=100000.0, fill_count=0, lineage=("rtb-paper-001",))
    snap1["metadata"]["account_facts"]["initial_cash"] = 100000.0
    snap1["metadata"]["risk_policy_facts"] = {
        "risk_policy_id": "rp-low",
        "risk_policy_version": "2.0",
        "risk_policy_digest": "a" * 64,
        "gross_limit": 0.10,
        "max_leverage": 1.0,
        "drawdown_risk_off": 0.10,
        "drawdown_warn": 0.05,
    }
    first = store.project_event(snap1)
    assert first["ledger_fill_count"] == 0
    assert first["positions"] == [] and first["position_count"] == 0
    assert first["_pool_risk_account_facts"] == {
        "initial_cash": 100000.0,
        "cash": 100000.0,
        "fill_count": 0,
        "as_of": "2026-11-25",
    }
    assert first["_pool_risk_policy_facts"]["gross_limit"] == 0.10
    assert first["_pool_risk_policy_facts"]["_basis"] == "runtime_state_snapshot"

    # Replay is idempotent.
    replayed = store.project_event(dict(snap1))
    assert replayed["_pool_risk_account_facts"] == first["_pool_risk_account_facts"]
    assert replayed["_pool_risk_policy_facts"] == first["_pool_risk_policy_facts"]

    # Newer snapshot replaces both dicts in place without growing.
    snap2 = _state_event(
        "runtime_state_snapshot",
        2,
        "2026-11-25T06:00:00Z",
        {"status": "no_fills", "attempted_at": "2026-11-25T06:00:00Z"},
        [],
    )
    snap2["metadata"]["account_facts"] = dict(snap1["metadata"]["account_facts"], ledger_revision=2)
    snap2["metadata"]["risk_policy_facts"] = {"unavailable_reason": "RiskPolicyError"}
    second = store.project_event(snap2)
    # PAPER-POOL-RISK-SNAPSHOT-KEEP-RESOLVED-POLICY-20261210: the unavailable read no longer washes out the
    # last resolved facts; it is recorded beside them.
    assert second["_pool_risk_policy_facts"] == {
        **first["_pool_risk_policy_facts"],
        "_unavailable": {"reason": "RiskPolicyError", "observed_at": "2026-11-25T06:00:00Z"},
    }
    served = store.get("rt-paper-001")
    row = served["pool_risk_snapshots"][0]
    assert row["equity"] == 100000.0
    assert row["policy_ref"]["risk_policy_id"] == "rp-low" and row["drawdown_limit"] == 0.10
    assert row["policy_unavailable"]["reason"] == "RiskPolicyError"


class TestValuationFailureReasonWithoutQuote(unittest.TestCase):
    """TELEMETRY-MARK-REASON-NO-QUOTE-20261201: keep failure reason without a quote."""

    _FORBIDDEN_QUOTE_KEYS = (
        "mark_price",
        "mark_as_of",
        "mark_source_ref",
        "mark_observed_at",
        "mark_lineage",
        "mark_calendar_evidence",
        "market_value",
        "unrealized_pnl",
        "mark_stale",
        "last_known_mark_price",
        "last_known_mark_as_of",
        "last_known_mark_source_ref",
        "last_known_mark_observed_at",
        "last_known_mark_lineage",
        "last_known_mark_calendar_evidence",
    )

    # Recorded 2026-12-01 hosted paper summaries (hosted_telemetry_summaries_20261201T0535Z.json)
    # with _marks_by_symbol dropped to construct the no-quote state.
    _RECORDED_HOSTED_CASES = (
        {
            "runtime_id": "rt-3252fa75",
            "binding_id": "rb-a2cb762c5aeb42ebbcf8f2e6894a1bc4",
            "symbol": "2317.TWSE",
            "instrument_id": "eq:2317",
            "quantity": 45.0,
            "average_price": 217.5,
            "costs": 13.947188,
            "gross_realized_pnl": 0.0,
            "realized_pnl": -13.947188,
            "decision_id": "dec-rb-a2cb762c5aeb42ebbcf8f2e6894a1bc4-0279d62d7b1d7abc9ec9dc15",
            "failure_at": "2026-12-01T05:30:03Z",
            "last_event_at": "2026-12-01T05:30:19Z",
        },
        {
            "runtime_id": "rt-ad81501b",
            "binding_id": "rb-eb74118dd3ca4b169496b1c239087512",
            "symbol": "2330.TWSE",
            "instrument_id": "eq:2330",
            "quantity": 6.0,
            "average_price": 2225.0,
            "costs": 30.914625,
            "gross_realized_pnl": -175.0,
            "realized_pnl": -205.914625,
            "decision_id": "dec-rb-eb74118dd3ca4b169496b1c239087512-81dde1272972327a5f9ad0ba",
            "failure_at": "2026-12-01T05:30:01Z",
            "last_event_at": "2026-12-01T05:30:17Z",
        },
        {
            "runtime_id": "rt-3b65a843",
            "binding_id": "rb-2b0df30559154a93902c209b0318d95c",
            "symbol": "0050.TWSE",
            "instrument_id": "eq:0050",
            "quantity": 215.0,
            "average_price": 92.8,
            "costs": 28.770291,
            "gross_realized_pnl": -9.65,
            "realized_pnl": -38.420291,
            "decision_id": "dec-rb-2b0df30559154a93902c209b0318d95c-9d17dba79fd300fa0a35ac89",
            "failure_at": "2026-12-01T05:30:03Z",
            "last_event_at": "2026-12-01T05:30:20Z",
        },
    )

    def _assert_no_quote_fields(self, row: dict[str, Any]) -> None:
        for key in self._FORBIDDEN_QUOTE_KEYS:
            self.assertNotIn(key, row, f"unexpected quote/mark key {key!r} on no-quote row")

    @classmethod
    def _recorded_cash_summary_without_quote(
        cls,
        case: dict[str, Any],
        *,
        failure: dict[str, Any] | None = None,
        marks_by_symbol: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        symbol = case["symbol"]
        summary: dict[str, Any] = {
            "runtime_id": case["runtime_id"],
            "binding_id": case["binding_id"],
            "state": "active",
            "connectivity_status": "connected",
            "last_event_at": case["last_event_at"],
            "last_heartbeat_at": case["last_event_at"],
            "_valuation_attempt_at": case["failure_at"],
            "executed_trade_count": 1,
            "ledger_fill_count": 1,
            "_currency_by_symbol": {symbol: "TWD"},
            "_broker_by_symbol": {symbol: "shioaji_paper"},
            "_decision_by_key": {
                symbol: {
                    "decision_id": case["decision_id"],
                    "reason_code": "long_cash",
                }
            },
        }
        # The position, its average and costs come from the stored runtime ledger book.
        row = _book_row(
            symbol, case["quantity"], case["average_price"], instrument_id=case["instrument_id"],
            costs=case["costs"], realized_pnl=case["gross_realized_pnl"],
        )
        _store_ledger_book(
            summary, _book_facts([row], lineage=(case["binding_id"],)), event_time=case["last_event_at"],
            binding_id=case["binding_id"], paper_account=None,
        )
        if failure is not None:
            summary["_valuation_failure"] = failure
        if marks_by_symbol is not None:
            summary["_marks_by_symbol"] = marks_by_symbol
        return summary

    def test_recorded_hosted_cash_shares_without_quote_keep_failure_reason(self) -> None:
        from services.telemetry.runtime_summary import _rebuild_positions

        for case in self._RECORDED_HOSTED_CASES:
            with self.subTest(runtime_id=case["runtime_id"]):
                summary = self._recorded_cash_summary_without_quote(
                    case,
                    failure={
                        "at": case["failure_at"],
                        "code": "missing_market_marks",
                        "status": "marks_unavailable",
                        "symbols": [case["symbol"]],
                    },
                )
                _rebuild_positions(summary)
                (row,) = summary["positions"]
                self.assertEqual(row["symbol"], case["symbol"])
                self.assertEqual(row["instrument_id"], case["instrument_id"])
                self.assertEqual(row["quantity"], case["quantity"])
                self.assertEqual(row["average_price"], case["average_price"])
                self.assertEqual(row["realized_pnl"], case["realized_pnl"])
                self.assertEqual(row["mark_unavailable_reason"], "missing_market_marks")
                self._assert_no_quote_fields(row)

    def test_recorded_cash_share_event_stream_without_quote_keeps_reason_and_clears_on_recovery(self) -> None:
        case = self._RECORDED_HOSTED_CASES[0]
        store = RuntimeSummaryProjectionStore()
        book = _book_event(
            [_book_row(
                case["symbol"], case["quantity"], case["average_price"], instrument_id=case["instrument_id"],
                costs=case["costs"],
            )],
            created_at="2026-12-01T01:05:00Z", binding_id=case["binding_id"],
        )
        book.update(tenant_id="tenant-dev", runtime_id=case["runtime_id"])
        store.project_event(book)
        failed = store.project_event(
            {
                "event_id": "evt-hb-no-quote-20261201",
                "event_type": "heartbeat",
                "created_at": case["last_event_at"],
                "tenant_id": "tenant-dev",
                "environment": "paper",
                "deployment_stage": "paper",
                "runtime_id": case["runtime_id"],
                "binding_id": case["binding_id"],
                "metrics": {"heartbeat": 1},
                "metadata": {
                    "performance_telemetry": {
                        "status": "marks_unavailable",
                        "code": "missing_market_marks",
                        "attempted_at": case["failure_at"],
                        "missing_symbols": [case["symbol"]],
                    }
                },
            }
        )
        (row,) = failed["positions"]
        self.assertEqual(row["symbol"], "2317.TWSE")
        self.assertEqual(row["mark_unavailable_reason"], "missing_market_marks")
        self._assert_no_quote_fields(row)

        recovered = store.project_event(
            {
                "event_id": "evt-hb-recovered-20261201",
                "event_type": "heartbeat",
                "created_at": "2026-12-01T06:00:00Z",
                "tenant_id": "tenant-dev",
                "environment": "paper",
                "deployment_stage": "paper",
                "runtime_id": case["runtime_id"],
                "binding_id": case["binding_id"],
                "metrics": {"heartbeat": 1},
                "metadata": {
                    "performance_telemetry": {
                        "status": "valued",
                        "attempted_at": "2026-12-01T06:00:00Z",
                    }
                },
            }
        )
        (recovered_row,) = recovered["positions"]
        self.assertNotIn("mark_unavailable_reason", recovered_row)
        self._assert_no_quote_fields(recovered_row)

    def test_stock_future_keyed_by_ssf_id_without_quote_keeps_failure_reason(self) -> None:
        # Stock future keyed by its ssf instrument id on the 0050.TWSE binding
        # with failure code missing_market_marks at 2026-12-01T05:30:03Z.
        ssf_id = "ssf:SRF:202611"
        for label, missing_symbols in (
            ("listed_by_ssf_position_key", [ssf_id]),
            ("listed_by_underlying_symbol", ["0050.TWSE"]),
            ("empty_symbols_applies_to_all", []),
        ):
            with self.subTest(case=label):
                store = RuntimeSummaryProjectionStore()
                book = _book_event(
                    [_book_row(
                        "0050.TWSE", 2.0, 97.1, instrument_id=ssf_id, kind="stock_future", contract="SRF",
                        contract_month="202611", multiplier=1000.0, costs=19.884,
                    )],
                    created_at="2026-12-01T01:05:00Z", binding_id="rb-2b0df30559154a93902c209b0318d95c",
                )
                book.update(tenant_id="tenant-dev", runtime_id="rt-3b65a843", capital_pool_id="pool-tw-001")
                store.project_event(book)
                # The fill still carries the instrument labels (margin at the last fill) of the same account.
                store.project_event(
                    TestPositionCostCurrencyBrokerProjection._ledger_fill(
                        runtime_id="rt-3b65a843",
                        binding_id="rb-2b0df30559154a93902c209b0318d95c",
                        symbol="0050.TWSE",
                        quantity=2.0,
                        price=97.1,
                        ledger_fill_count=1,
                        created_at="2026-12-01T01:05:00Z",
                        extra_metadata={
                            "instrument_id": ssf_id,
                            "kind": "stock_future",
                            "multiplier": 1000.0,
                            "contract_month": "202611",
                            "initial_margin_reserved": 17400.0,
                            "currency": "TWD",
                            "broker_id": "shioaji_paper",
                            "fee": 16.0,
                            "tax": 3.884,
                            "paper_account": {
                                "tenant_id": "tenant-dev", "runtime_id": "rt-3b65a843",
                                "capital_pool_id": "pool-tw-001", "deployment_mode": "paper",
                            },
                        },
                    )
                )
                summary = store.project_event(
                    {
                        "event_id": f"evt-hb-ssf-{label}",
                        "event_type": "heartbeat",
                        "created_at": "2026-12-01T05:30:20Z",
                        "tenant_id": "tenant-dev",
                        "environment": "paper",
                        "deployment_stage": "paper",
                        "runtime_id": "rt-3b65a843",
                        "binding_id": "rb-2b0df30559154a93902c209b0318d95c",
                        "metrics": {"heartbeat": 1},
                        "metadata": {
                            "performance_telemetry": {
                                "status": "marks_unavailable",
                                "code": "missing_market_marks",
                                "attempted_at": "2026-12-01T05:30:03Z",
                                "missing_symbols": missing_symbols,
                            }
                        },
                    }
                )
                (row,) = summary["positions"]
                self.assertEqual(row["symbol"], "0050.TWSE")
                self.assertEqual(row["instrument_id"], ssf_id)
                self.assertEqual(row["kind"], "stock_future")
                self.assertEqual(row["margin_reserved"], 17400.0)
                self.assertEqual(row["mark_unavailable_reason"], "missing_market_marks")
                self._assert_no_quote_fields(row)

    def test_symbols_excluding_row_or_no_failure_leaves_reason_absent(self) -> None:
        from services.telemetry.runtime_summary import _rebuild_positions

        case = self._RECORDED_HOSTED_CASES[0]
        excluded_cash = self._recorded_cash_summary_without_quote(
            case,
            failure={
                "at": "2026-12-01T05:30:03Z",
                "code": "missing_market_marks",
                "status": "marks_unavailable",
                "symbols": ["2330.TWSE"],
            },
        )
        _rebuild_positions(excluded_cash)
        (cash_row,) = excluded_cash["positions"]
        self.assertNotIn("mark_unavailable_reason", cash_row)
        self._assert_no_quote_fields(cash_row)

        no_failure_cash = self._recorded_cash_summary_without_quote(case, failure=None)
        _rebuild_positions(no_failure_cash)
        (plain_row,) = no_failure_cash["positions"]
        self.assertNotIn("mark_unavailable_reason", plain_row)
        self._assert_no_quote_fields(plain_row)

        excluded_ssf: dict[str, Any] = {
            "runtime_id": "rt-3b65a843",
            "binding_id": "rb-2b0df30559154a93902c209b0318d95c",
            "last_event_at": "2026-12-01T05:30:20Z",
            "_instrument_by_key": {"ssf:SRF:202611": {"margin_reserved": 17400.0}},
            "_valuation_failure": {
                "at": "2026-12-01T05:30:03Z",
                "code": "missing_market_marks",
                "status": "marks_unavailable",
                "symbols": ["2317.TWSE", "ssf:QFF:202611"],
            },
        }
        _store_ledger_book(
            excluded_ssf,
            _book_facts([_book_row(
                "0050.TWSE", 2.0, 97.1, instrument_id="ssf:SRF:202611", kind="stock_future", contract="SRF",
                contract_month="202611", multiplier=1000.0)], lineage=("rb-2b0df30559154a93902c209b0318d95c",)),
            event_time="2026-12-01T05:30:20Z", binding_id="rb-2b0df30559154a93902c209b0318d95c",
            paper_account=None,
        )
        _rebuild_positions(excluded_ssf)
        (ssf_row,) = excluded_ssf["positions"]
        self.assertNotIn("mark_unavailable_reason", ssf_row)
        self._assert_no_quote_fields(ssf_row)

    def test_empty_code_falls_back_to_status_and_other_binding_quote_is_not_reused(self) -> None:
        from services.telemetry.runtime_summary import _rebuild_positions

        case = self._RECORDED_HOSTED_CASES[0]
        for status in ("marks_unavailable", "invalid_ledger", "invalid_drawdown_series"):
            with self.subTest(status=status):
                summary = self._recorded_cash_summary_without_quote(
                    case,
                    failure={
                        "at": "2026-12-01T05:30:03Z",
                        "code": "",
                        "status": status,
                        "symbols": [],
                    },
                    marks_by_symbol={
                        case["symbol"]: {
                            "binding_id": "rb-previous-binding-other",
                            "price": 227.5,
                            "as_of": "2026-11-30T00:00:00Z",
                            "source_ref": "source-ingest://snapshots/mss-1c7a7e3c08623fbb5d43ff46",
                        }
                    },
                )
                _rebuild_positions(summary)
                (row,) = summary["positions"]
                self.assertEqual(row["mark_unavailable_reason"], status)
                self._assert_no_quote_fields(row)


class CorporateActionRuntimeSummaryProjectionTest(unittest.TestCase):
    """AC6 & AC8: telemetry shows the runtime's ledger book across corporate actions and never adjusts a
    quantity, cost, cash or price itself. Every scenario here is produced by the real paper runtime."""

    ACTION_ID = "TWSE:0050:split:2026-12-10"
    SPLIT = {
        "action_id": ACTION_ID, "venue": "TWSE", "symbol": "0050", "action_type": "split",
        "effective_date": "2026-12-10", "quantity_factor": 4.0, "quantity_factor_numerator": 4,
        "quantity_factor_denominator": 1, "price_factor": 0.25, "reference_price": 47.16,
        "adjustment_eligible": True,
    }
    OLD_PRICE, NEW_PRICE, QUOTE_AS_OF = 188.65, 47.16, "2026-12-09T05:30:00Z"

    def setUp(self):
        from unittest.mock import patch
        from services.telemetry import runtime_summary as rs
        # The historical Taiwan market calendar is not the subject here: the quote counts as fresh.
        fresh = patch.object(rs, "is_portfolio_mark_fresh", return_value=True)
        fresh.start()
        self.addCleanup(fresh.stop)

    def _buy(self, algo, quantity, price, *, symbol="0050.TW", session="2026-12-09"):
        from services.execution.lean_runtime import test_paper_fill_trade_session as tfs
        pending = tfs._pending(quantity, price=price, symbol=symbol)
        pending["market_price_as_of"] = pending["base_metadata"]["market_price_as_of"] = f"{session}T01:00:00Z"
        algo._uncertain_broker_submissions["sig-late"] = pending
        algo.reconcile_uncertain_broker_order("sig-late", outcome="filled", fill_price=price)

    def _quote(self, feed, store, price, n, *, symbol="0050.TW", as_of=None, ids=None):
        ref = {"symbol": symbol, "price": price, "as_of": as_of or self.QUOTE_AS_OF,
               "source_ref": f"source-ingest://quote/{as_of or self.QUOTE_AS_OF}"}
        if ids is not None:
            ref["adjusted_action_ids"] = ids
        return store.project_event({
            **feed.base, "event_id": f"quote-{n}", "event_type": "pnl_snapshot",
            "created_at": f"2026-12-09T23:5{n}:00Z", "binding_id": "new", "runtime_binding_id": "new",
            "deployment_stage": "paper", "environment": "paper",
            "metrics": {"pnl": 0.0, "fill_count": 1, "initial_cash": 1_000_000.0},
            "metadata": {"valuation_as_of": as_of or self.QUOTE_AS_OF, "mark_refs": [ref]}})

    def _row(self, summary, symbol="0050.TW"):
        return next(r for r in summary["positions"] if r["symbol"] == symbol)

    def _never_old_price_times_new_quantity(self, summary):
        wrong = self.OLD_PRICE * 4000.0
        for row in summary["positions"]:
            self.assertNotEqual(row.get("market_value"), wrong, row)
            self.assertNotEqual(row.get("unrealized_pnl"), wrong - 4000.0 * row.get("average_price", 0.0), row)

    def test_one_to_four_split_shows_the_book_and_holds_the_old_quote_until_the_adjusted_one_in_either_order(self) -> None:
        for order in ("book_then_action_event", "action_event_then_book"):
            with self.subTest(order=order):
                algo, store, feed = TestInstrumentAwarePositionProjection._real_runtime(self)
                self._buy(algo, 1000.0, self.OLD_PRICE)
                summary = feed()
                self.assertEqual(self._row(summary)["quantity"], 1000.0)
                summary = self._quote(feed, store, self.OLD_PRICE, 1)
                row = self._row(summary)
                self.assertEqual((row["mark_price"], row["market_value"]), (188.65, 188_650.0))
                cash_before = summary["ledger_cash"]

                algo.ApplyCorporateAction(self.SPLIT, as_of_session="2026-12-10")
                if order == "book_then_action_event":
                    summary = feed(defer=("paper_corporate_action_adjusted",))
                else:
                    summary = feed(publish_book=False)
                    # The action event alone moves no quantity: the old book stays what is served.
                    self.assertEqual(self._row(summary)["quantity"], 1000.0)
                    summary = feed.publish()
                if order == "book_then_action_event":
                    self.assertNotIn(self.ACTION_ID, summary.get("_corporate_actions_seen", {}))
                    # The book alone (quantity moved without a fill, the action event not here yet): the old
                    # quote is already unavailable and never multiplied by the new quantity.
                    row = self._row(summary)
                    self.assertEqual(row["quantity"], 4000.0)
                    self.assertEqual(row["mark_unavailable_reason"], "corporate_action_quote_pending")
                    self.assertNotIn("mark_price", row)
                    self.assertNotIn("market_value", row)
                    self._never_old_price_times_new_quantity(summary)
                    summary = feed.release()
                self.assertIn(self.ACTION_ID, summary["_corporate_actions_seen"])
                # The runtime's book now holds 4000 units at 47.1625 (its own arithmetic, never telemetry's).
                row = self._row(summary)
                self.assertEqual(row["quantity"], 4000.0)
                self.assertAlmostEqual(row["average_price"], 47.1625, places=6)
                self.assertEqual(summary["positions_by_underlying"]["0050.TW"]["net_delta_units"], 4000.0)
                self.assertEqual(summary["ledger_fill_count"], 1)
                self.assertEqual(summary["ledger_cash"], cash_before)  # a split moves no cash
                # The stored quote is in pre-split units: it is shown unavailable, never times the new quantity.
                self.assertEqual(row["mark_unavailable_reason"], "corporate_action_quote_pending")
                self.assertNotIn("mark_price", row)
                self.assertNotIn("market_value", row)
                self.assertEqual(row["last_known_mark_price"], 188.65)
                self._never_old_price_times_new_quantity(summary)

                # The runtime's adjusted quote: the same as_of, a new adjusted_action_ids, the post-split price.
                summary = self._quote(feed, store, self.NEW_PRICE, 2, ids=[self.ACTION_ID])
                row = self._row(summary)
                self.assertEqual((row["mark_price"], row["market_value"]), (47.16, 188_640.0))
                self.assertNotIn("mark_unavailable_reason", row)
                self.assertAlmostEqual(row["unrealized_pnl"], 4000.0 * (47.16 - 47.1625), places=6)
                self.assertEqual(summary["_marks_by_symbol"]["0050.TW"]["_adjusted_action_ids"], [self.ACTION_ID])
                self._never_old_price_times_new_quantity(summary)

                # Redeliveries change nothing: the action event, the old-unit quote and the same book.
                action_record = next(r for r in feed.sent if r["event_type"] == "paper_corporate_action_adjusted")
                again = store.project_event(dict(action_record))
                self.assertEqual((self._row(again)["quantity"], self._row(again)["market_value"]), (4000.0, 188_640.0))
                again = self._quote(feed, store, self.OLD_PRICE, 3)
                self.assertEqual((self._row(again)["mark_price"], self._row(again)["market_value"]), (47.16, 188_640.0))
                self._never_old_price_times_new_quantity(again)
                self.assertEqual(again["ledger_fill_count"], 1)

    def test_reverse_split_cash_in_lieu_and_a_truncated_factor_come_from_the_runtime_book(self) -> None:
        algo, store, feed = TestInstrumentAwarePositionProjection._real_runtime(self)
        # 1003 shares, 4-to-1 reverse split: 250 shares and the 3 odd shares paid out in cash.
        self._buy(algo, 1003.0, 10.0, symbol="00632R.TW")
        before = feed()
        cash_before = before["ledger_cash"]
        algo.ApplyCorporateAction({
            "action_id": "TWSE:00632R:reverse_split:2026-12-10", "venue": "TWSE", "symbol": "00632R",
            "action_type": "reverse_split", "effective_date": "2026-12-10", "quantity_factor": 0.25,
            "quantity_factor_numerator": 1, "quantity_factor_denominator": 4, "price_factor": 4.0,
            "reference_price": 48.0, "adjustment_eligible": True}, as_of_session="2026-12-10")
        summary = feed()
        row = self._row(summary, "00632R.TW")
        self.assertEqual(row["quantity"], 250.0)
        self.assertAlmostEqual(row["average_price"], 40.0, places=4)
        book_cash = summary["ledger_book"]["account_facts"]["cash"]
        self.assertGreater(book_cash, cash_before)  # the cash in lieu of the odd shares
        self.assertEqual(summary["ledger_cash"], book_cash)  # telemetry serves the book's cash, nothing of its own
        self.assertEqual(summary["ledger_fill_count"], 1)

        # The truncated published factor 0.14285714 (1 for 7): the runtime derives exactly 1000, never 999.
        algo2, store2, feed2 = TestInstrumentAwarePositionProjection._real_runtime(self)
        self._buy(algo2, 7000.0, 3.28, symbol="00632R.TW")
        feed2()
        algo2.ApplyCorporateAction({
            "action_id": "TWSE:00632R:reverse_split:2026-12-10", "venue": "TWSE", "symbol": "00632R",
            "action_type": "reverse_split", "effective_date": "2026-12-10", "ratio_as_published": "0.14285714",
            "quantity_factor": 0.14285714, "previous_close": 3.28, "price_factor": 22.96 / 3.28,
            "reference_price": 22.96, "adjustment_eligible": True}, as_of_session="2026-12-10")
        summary = feed2()
        row = self._row(summary, "00632R.TW")
        self.assertEqual(row["quantity"], 1000.0)
        self.assertAlmostEqual(row["average_price"], 22.96, places=2)

    def test_corporate_action_and_fill_events_in_any_delivery_order_cannot_move_the_served_book(self) -> None:
        orders = {
            "ordered": ("buy", "action", "sell"),
            "delayed_action": ("buy", "sell", "action"),
            "early_action": ("action", "buy", "sell"),
            "reversed": ("sell", "action", "buy"),
        }
        for label, sequence in orders.items():
            with self.subTest(order=label):
                algo, store, feed = TestInstrumentAwarePositionProjection._real_runtime(self)
                self._buy(algo, 1000.0, self.OLD_PRICE)
                algo.ApplyCorporateAction(self.SPLIT, as_of_session="2026-12-10")
                self._buy(algo, -4000.0, 47.57, session="2026-12-10")
                feed(publish_book=False)
                fills = [r for r in feed.sent if r["event_type"] == "paper_fill_simulated"]
                by_kind = {
                    "buy": [fills[0]], "sell": [fills[1]],
                    "action": [r for r in feed.sent if r["event_type"] == "paper_corporate_action_adjusted"],
                }
                # Replay exactly the recorded events in the chosen order into a clean store, with the
                # runtime's final (flat) book arriving last.
                store = RuntimeSummaryProjectionStore()
                for kind in sequence:
                    for record in by_kind[kind]:
                        summary = store.project_event(dict(record))
                summary = store.project_event(feed.book_record())
                self.assertEqual(summary["positions"], [])
                self.assertEqual(summary["position_count"], 0)
                self.assertNotIn("positions_status", summary)
                book = algo.published_ledger_book()
                self.assertEqual(summary["ledger_cash"], book["cash"])
                self.assertEqual(summary["executed_trade_count"], 2)
                self.assertEqual(summary["ledger_fill_count"], 2)
                self.assertEqual(list(summary["_corporate_actions_seen"]), [self.ACTION_ID])
                self.assertAlmostEqual(book["cash"], 1_000_000.0 - 188_650.0 + 4000.0 * 47.57
                                       - book["total_costs"], places=4)

    def test_futures_settlement_moves_quantity_and_cash_only_through_the_book_and_never_holds_a_quote(self) -> None:
        algo, store, feed = TestInstrumentAwarePositionProjection._real_runtime(self)
        future_id = TestInstrumentAwarePositionProjection._FUTURE_ID
        self._buy(algo, 10.0, 2300.0, symbol="2330.TW")
        algo.SetCurrentSignalContext({
            "instrument_id": future_id, "kind": "stock_future", "contract": "QFF", "contract_month": "202611",
            "multiplier": 100.0, "persona_binding_id": "new", "price_basis": "futures_daily_settlement_prev_session",
            "futures_settlement_price": 2300.0, "price_date": "2026-11-11", "trade_date": "2026-11-12"})
        algo.SubmitTaiwanBrokerOrder("2330.TW", signal_id="s-buy", side="buy", quantity=2.0,
                                     quantity_type="CONTRACTS", action="BUY")
        summary = feed()
        self.assertEqual({r["instrument_id"] for r in summary["positions"]}, {"eq:2330", future_id})
        self._quote(feed, store, 2300.0, 1, symbol="2330.TW")
        future_quote = self._quote(feed, store, 2360.0, 2, symbol=future_id)
        future_ref = future_quote["_marks_by_symbol"][future_id]
        self.assertEqual(future_ref["price"], 2360.0)
        summary = next(iter(store._summaries.values()))
        cash_before = summary["ledger_cash"]

        algo.SettleExpiringFutures("2026-11-18", final_settlement_source=[{
            "Date": "20261118", "ContractCode": "QFF", "SettlementMonth": "202611", "SettlementPrice": "2310"}])
        # The settlement event alone changes neither rows nor cash.
        summary = feed(publish_book=False)
        self.assertIn("paper_futures_settled", [r["event_type"] for r in feed.sent])
        self.assertEqual({r["instrument_id"] for r in summary["positions"]}, {"eq:2330", future_id})
        self.assertEqual(summary["ledger_cash"], cash_before)
        # The book that follows closes the contract (quantity moved with no fill) and moves the cash.
        summary = feed.publish()
        self.assertEqual([r["instrument_id"] for r in summary["positions"]], ["eq:2330"])
        self.assertNotEqual(summary["ledger_cash"], cash_before)
        self.assertEqual(summary["ledger_cash"], algo.published_ledger_book()["cash"])
        self.assertEqual(summary["ledger_fill_count"], 2)
        # No corporate action, no quote hold: the share keeps its valued quote; futures never wait for one.
        row = summary["positions"][0]
        self.assertNotIn("mark_unavailable_reason", row)
        self.assertEqual(row["mark_price"], 2300.0)
        self.assertEqual(row["market_value"], 23_000.0)
