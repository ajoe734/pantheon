"""Summary positions and paper_account_lineage_binding_ids read the stored runtime ledger book (RC4 WP4.4 step 2)."""

from __future__ import annotations

import copy
import unittest
from unittest.mock import patch

from services.telemetry import runtime_summary as rs
from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
from services.telemetry.test_runtime_summary_ledger_book import (
    REFUSED, ROW_2330, facts, heartbeat,
)

ROW_KEYS = ["symbol", "quantity", "instrument_id", "kind", "multiplier", "decision_id", "reason_code",
            "currency", "broker_id", "average_price", "gross_realized_pnl", "costs", "realized_pnl"]
MARK = {"price": 2150.0, "as_of": "2026-12-04T00:59:00Z", "source_ref": "quote:1", "binding_id": "rb"}
SOURCED = ("positions", "position_count", "positions_by_underlying", "positions_status",
           "positions_unavailable_reason", "positions_unavailable_error_class",
           "paper_account_lineage_binding_ids")


def at(n):
    return f"2026-12-04T01:{n // 60:02d}:{n % 60:02d}Z"


class Base(unittest.TestCase):
    def setUp(self):
        # Taiwan market-calendar evidence is not the subject here: the mark counts as fresh.
        fresh = patch.object(rs, "is_portfolio_mark_fresh", lambda **_: True)
        fresh.start()
        self.addCleanup(fresh.stop)
        self.store = RuntimeSummaryProjectionStore(None)
        self.n = 0

    def send(self, account_facts, *, runtime="rt", binding="rb", extra=None):
        self.n += 1
        event = heartbeat(account_facts, n=self.n, at=at(self.n), binding=binding, extra=extra)
        event["runtime_id"] = runtime
        self.store.project_event(event)
        return self.summary(runtime)

    def summary(self, runtime="rt"):
        return next(v for v in self.store._summaries.values() if v["runtime_id"] == runtime)

    def recompute_state(self, runtime="rt"):
        """Recompute keys of the 2330.TW position as the fill events leave them (quantity 6 after a sale)."""
        s = self.summary(runtime)
        s["_positions_by_symbol"] = {"2330.TW": 6.0}
        s["executed_trade_count"] = s["_cost_applied_fill_count"] = 1
        s["_cost_by_symbol"] = {"2330.TW": {"average_price": 2000.0, "realized_pnl": 5.0, "costs": 1.0}}
        s["_currency_by_symbol"] = {"2330.TW": "TWD"}
        s["_broker_by_symbol"] = {"2330.TW": "paper"}
        s["_decision_by_key"] = {"2330.TW": {"decision_id": "d-1", "reason_code": "entry"}}
        s["_instrument_by_key"] = {"2330.TW": {"symbol": "2330.TW", "instrument_id": "eq:2330", "kind": "cash_share"}}
        s["_marks_by_symbol"] = {"2330.TW": dict(MARK)}


class RowsComeFromTheBook(Base):
    def test_row_values_from_the_book_and_joins_from_the_recompute_keys_in_todays_order(self):
        self.send(facts(5))
        self.recompute_state()
        row = self.send(facts(6))["positions"][0]
        self.assertEqual([k for k in row if k in ROW_KEYS], ROW_KEYS)
        self.assertEqual((row["symbol"], row["instrument_id"], row["kind"], row["multiplier"]),
                         ("2330.TW", "eq:2330", "cash_share", 1.0))
        self.assertEqual((row["quantity"], row["average_price"], row["costs"]), (10.0, 2140.0, 30.495))
        self.assertEqual((row["gross_realized_pnl"], row["realized_pnl"]), (0.0, -30.495))
        self.assertEqual((row["decision_id"], row["reason_code"], row["currency"], row["broker_id"]),
                         ("d-1", "entry", "TWD", "paper"))
        self.assertEqual(row["mark_price"], 2150.0)
        self.assertEqual(row["market_value"], 21500.0)
        self.assertEqual(row["unrealized_pnl"], 100.0)  # book average, not the recompute average
        self.assertEqual(self.summary()["position_count"], 1)

    def test_stock_future_row_keeps_multiplier_contract_month_and_recompute_margin(self):
        fut = {**ROW_2330, "instrument_id": "ssf:QFF:202611", "kind": "stock_future", "contract": "QFF",
               "contract_month": "202611", "multiplier": 100.0, "quantity": -1.0, "average_entry_price": 2247.0,
               "costs": 12.0, "realized_pnl": 3.0}
        self.send(facts(5, rows=(fut,)))
        s = self.summary()
        s["_instrument_by_key"] = {"ssf:QFF:202611": {"margin_reserved": 41000.0}}
        s["_positions_by_symbol"] = {"ssf:QFF:202611": -1.0}
        row = self.send(facts(6, rows=(fut,)))["positions"][0]
        self.assertEqual((row["instrument_id"], row["kind"], row["multiplier"], row["contract_month"],
                          row["margin_reserved"]), ("ssf:QFF:202611", "stock_future", 100.0, "202611", 41000.0))
        self.assertEqual((row["gross_realized_pnl"], row["realized_pnl"], row["costs"]), (3.0, -9.0, 12.0))

    def test_closed_segment_account_shows_the_ledger_row_pnl_and_not_the_recompute(self):
        row = {**ROW_2330, "instrument_id": "eq:2317", "symbol": "2317.TW", "costs": 10.0, "realized_pnl": 112.5}
        self.send(facts(5, rows=(row,)))
        s = self.summary()
        s["_positions_by_symbol"] = {"2317.TW": 10.0}
        s["_cost_by_symbol"] = {"2317.TW": {"average_price": 2140.0, "realized_pnl": -531.0, "costs": 10.0}}
        s["_instrument_by_key"] = {"2317.TW": {"symbol": "2317.TW", "instrument_id": "eq:2317", "kind": "cash_share"}}
        out = self.send(facts(6, rows=(row,)))["positions"][0]
        self.assertEqual((out["gross_realized_pnl"], out["realized_pnl"]), (112.5, 102.5))
        self.assertEqual(self.summary()["_cost_by_symbol"]["2317.TW"]["realized_pnl"], -531.0)  # recompute stays


class ClosedSegmentReplay(unittest.TestCase):
    def test_recovered_closed_segment_account_row_pnl_is_the_ledger_row_and_not_the_recompute(self):
        from unittest.mock import Mock
        from services.execution.lean_runtime.test_paper_runtime import PaperAccountCarryTest
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader

        case = PaperAccountCarryTest.hosted_closed_segment_fixtures()["rt-ad81501b"]
        bindings = case["bindings"]
        rows = list(case["fills"]) + [case["snapshot"]]
        owner = Mock()
        owner.get_binding.side_effect = lambda bid: next(x for x in bindings if x["binding_id"] == bid)
        owner.list_by_pool.side_effect = lambda _pool: bindings
        source = Mock()
        source.paper_account_snapshot.side_effect = lambda *_: {"complete": True, "events": rows}
        store = RuntimeSummaryProjectionStore()
        store.set_paper_account_history_source(owner, CanonicalFillHistoryReader(None, source))
        active = bindings[-1]
        base = {"tenant_id": "tenant-dev", "runtime_id": "rt-ad81501b", "binding_id": active["binding_id"],
                "capital_pool_id": active["capital_pool_id"], "deployment_stage": "paper"}
        recovered = store.project_event({**base, "event_id": "hb-recover", "event_type": "heartbeat",
                                         "created_at": "2026-12-03T08:00:00Z", "metrics": {"heartbeat": 1},
                                         "metadata": {}})
        recompute = recovered["_cost_by_symbol"]
        self.assertTrue(recompute)  # the real recompute ran on the verified closed segment
        ledger_rows, expected = [], {}
        for pos in recovered["positions"]:
            symbol = pos["symbol"]
            ledger_pnl = round(float(recompute[symbol]["realized_pnl"]) + 777.0, 6)  # the ledger differs
            ledger_rows.append({**ROW_2330, "symbol": symbol, "instrument_id": pos.get("instrument_id") or f"eq:{symbol[:4]}",
                                "quantity": pos["quantity"], "costs": 5.0, "realized_pnl": ledger_pnl})
            expected[symbol] = (ledger_pnl, round(ledger_pnl - 5.0, 6))
        self.assertTrue(ledger_rows)
        book_facts = facts(7, rows=tuple(ledger_rows), binding_lineage=tuple(b["binding_id"] for b in bindings))
        out = store.project_event({**base, "event_id": "hb-book", "event_type": "runtime_state_snapshot",
                                   "created_at": "2026-12-03T08:01:00Z", "metrics": {"state_snapshot": 1},
                                   "metadata": {"account_facts": book_facts}})
        for row in out["positions"]:
            self.assertEqual((row["gross_realized_pnl"], row["realized_pnl"]), expected[row["symbol"]])
            self.assertNotAlmostEqual(row["gross_realized_pnl"], recompute[row["symbol"]]["realized_pnl"], places=3)
        self.assertEqual(out["_cost_by_symbol"], recompute)  # the recompute itself is unchanged


class RecomputeStatesNoLongerWithholdACurrentBook(Base):
    def case(self, mutate, *, book=True):
        self.send(facts(5) if book else {"initial_cash": 1.0, "cash": 1.0, "fill_count": 1})
        self.recompute_state()
        mutate(self.summary())
        return self.send(facts(6) if book else {"initial_cash": 1.0, "cash": 1.0, "fill_count": 1})

    def test_history_failure_corporate_action_order_error_and_fill_event_gap_each_leave_the_book(self):
        mutations = {
            "history": lambda s: s.update(_paper_account_recovery_error="paper_account_history_page_timeout",
                                          _paper_account_recovery_error_class="TimeoutError"),
            "other_history_code": lambda s: s.update(_paper_account_recovery_error="paper_account_history_deadline"),
            "corporate_action": lambda s: s.update(_corporate_action_order_error="corporate_action_causal_order_mismatch"),
            "fill_gap": lambda s: s.update(ledger_fill_count=3, executed_trade_count=1),
        }
        for name, mutate in mutations.items():
            with self.subTest(name):
                out = self.case(mutate)
                self.assertEqual([r["quantity"] for r in out["positions"]], [10.0])
                self.assertEqual(out["position_count"], 1)
                for key in ("positions_status", "positions_unavailable_reason", "positions_unavailable_error_class"):
                    self.assertNotIn(key, out)

    def test_the_same_sequence_without_a_book_is_still_withheld(self):
        for mutate in (lambda s: s.update(_paper_account_recovery_error="paper_account_history_page_timeout"),
                       lambda s: s.update(_corporate_action_order_error="corporate_action_causal_order_mismatch")):
            self.store = RuntimeSummaryProjectionStore(None)
            out = self.case(mutate, book=False)
            self.assertEqual(out["positions_status"], "unavailable")
            self.assertEqual(out["positions"], [])

    def test_recompute_keys_are_untouched(self):
        self.send(facts(5))
        self.recompute_state()
        keys = ("_positions_by_symbol", "_cost_by_symbol", "_currency_by_symbol", "_broker_by_symbol",
                "_decision_by_key", "_instrument_by_key", "_marks_by_symbol", "executed_trade_count")
        before = copy.deepcopy({k: self.summary()[k] for k in keys})
        self.send(facts(6))
        self.assertEqual({k: self.summary()[k] for k in keys}, before)


class Unavailable(Base):
    def test_only_a_newer_refusal_or_null_positions_withhold_and_age_never_does(self):
        out = self.send(facts(5))
        self.assertEqual(out["position_count"], 1)
        out = self.send(REFUSED)
        self.assertEqual((out["positions"], out["position_count"], out["positions_status"],
                          out["positions_unavailable_reason"]), ([], None, "unavailable", "paper_ledger_persist_error"))
        out = self.send(facts(5))  # a later book with the same revision
        self.assertEqual((out["position_count"], out.get("positions_status")), (1, None))
        out = self.send(facts(7, rows=None, reason="paper_ledger_rows_unreadable"))
        self.assertEqual((out["positions"], out["position_count"], out["positions_status"],
                          out["positions_unavailable_reason"]), ([], None, "unavailable", "paper_ledger_rows_unreadable"))
        out = self.send(facts(8))
        self.assertEqual(out["position_count"], 1)
        # a book hours old, with a later non-book event, still shows its positions
        self.n += 1
        later = heartbeat(None, n=self.n, at="2026-12-05T20:00:00Z")
        later["metadata"] = {}
        self.store.project_event(later)
        self.assertEqual(self.summary()["position_count"], 1)
        served = self.store._apply_staleness(self.summary(), now=rs._parse_rfc3339("2026-12-06T01:00:00Z"))
        self.assertEqual(served["position_count"], 1)

    def test_unavailable_book_keeps_its_lineage_and_a_failed_history_read_does_not_drop_it(self):
        lineage = ("a", "b", "rb")
        self.send(facts(5, binding_lineage=lineage))
        self.summary()["_paper_account_recovery_error"] = "paper_account_history_page_timeout"
        out = self.send(facts(6, rows=None, reason="paper_ledger_rows_unreadable", binding_lineage=lineage))
        self.assertEqual(out["positions_status"], "unavailable")
        self.assertEqual(out["paper_account_lineage_binding_ids"], list(lineage))
        # a refusal newer than the book: the stored book facts still carry the lineage
        self.send(facts(7, binding_lineage=lineage))
        self.n += 1
        event = heartbeat(REFUSED, n=self.n, at=at(self.n))
        self.store.project_event(event)
        out = self.summary()
        if out["positions_status"] == "unavailable" and out["positions_unavailable_reason"] == "paper_ledger_persist_error":
            self.assertEqual(out["paper_account_lineage_binding_ids"], list(lineage))


class Ownership(Base):
    def test_republication_without_lineage_stops_superseding_only_after_last_proof_is_gone(self):
        self.send(facts(10))
        for binding in ("next", "last"):
            self.send(facts(11, binding_lineage=("rb", binding)), runtime=f"rt-{binding}", binding=binding)
        for binding, source in (("next", "recompute"), ("last", "ledger_book")):
            self.send(facts(11, binding_lineage=None), runtime=f"rt-{binding}", binding=binding)
            for now in (None, rs._parse_rfc3339(at(50))):
                summary = self.store.get("rt", now=now)
                self.assertEqual(summary["positions_source"], source)
                if source == "ledger_book":
                    self.assertEqual(summary["paper_account_lineage_binding_ids"], ["rb"])
                    self.assertEqual(summary["position_count"], 1)

    def test_forward_lineage_uses_revision_before_publication_time_in_both_arrival_orders(self):
        for revision, second, superseded in ((9, 30, False), (10, 5, False), (10, 30, True), (11, 5, True)):
            for reverse in (False, True):
                with self.subTest(revision=revision, second=second, reverse=reverse):
                    store = RuntimeSummaryProjectionStore(None)
                    old = heartbeat(facts(10), n=10, at=at(10))
                    new = heartbeat(facts(revision, binding_lineage=("rb", "rb2")), binding="rb2",
                                    n=second, at=at(second))
                    new["runtime_id"] = "rt-new"
                    for event in ((new, old) if reverse else (old, new)):
                        store.project_event(event)
                    self.assertEqual(store.get("rt")["positions_source"], "recompute" if superseded else "ledger_book")
                    self.assertEqual(store.get("rt-new")["positions_source"], "ledger_book")

    def test_book_kept_across_a_replacement_stays_in_use_without_a_new_book(self):
        current = {"binding_id": "rb2", "ledger_book": {
            "revision": 5, "event_time": at(1), "binding_id": "rb", "paper_account": None,
            "account_facts": facts(5, binding_lineage=("rb",)), "refusal": None}}
        rs._rebuild_positions(current)
        self.assertEqual((current["position_count"], current.get("positions_status")), (1, None))
        self.assertEqual(current["paper_account_lineage_binding_ids"], ["rb"])

    def test_replacement_with_a_lineage_proof_moves_to_the_new_book_without_a_gap(self):
        self.send(facts(5))
        event = heartbeat(facts(6, binding_lineage=("rb", "rb2")), n=50, at=at(50), binding="rb2")
        event["rollback_parent"] = "rb"
        self.store.project_event(event)
        out = self.summary()
        self.assertEqual((out["binding_id"], out["position_count"], out.get("positions_status")), ("rb2", 1, None))
        self.assertEqual(out["paper_account_lineage_binding_ids"], ["rb", "rb2"])

    def test_old_summary_with_a_superseded_book_keeps_todays_recompute_positions_and_lineage(self):
        for order in ("old_first", "new_first"):
            self.store = RuntimeSummaryProjectionStore(None)
            self.n = 0
            new_rows = ({**ROW_2330, "quantity": 7.0},)
            if order == "old_first":
                self.send(facts(5), runtime="rt-old")
                self.recompute_state("rt-old")
                self.summary("rt-old")["_paper_account_lineage"] = ["rb"]
                self.summary("rt-old")["_paper_account"] = {"x": 1}
            self.send(facts(6, rows=new_rows, binding_lineage=("rb", "rb2")), runtime="rt-new", binding="rb2")
            if order == "new_first":
                self.send(facts(5), runtime="rt-old")
            old, new = self.summary("rt-old"), self.summary("rt-new")
            self.assertEqual([r["quantity"] for r in new["positions"]], [7.0], order)
            self.assertEqual(new["paper_account_lineage_binding_ids"], ["rb", "rb2"])
            if order == "old_first":  # rebuilt when the newer book is stored: today's recompute row
                self.assertEqual([r["quantity"] for r in old["positions"]], [6.0])
                self.assertNotIn("positions_status", old)
            else:  # today's behaviour for a summary without a book: the fill_event_gap withhold
                self.assertEqual(old["positions"], [])
                self.assertTrue(old["positions_unavailable_reason"].startswith("fill_event_gap"))
            self.assertNotEqual(old.get("paper_account_lineage_binding_ids"), ["rb", "rb2"])
            if order == "old_first":
                self.assertEqual(old["paper_account_lineage_binding_ids"], ["rb"])  # the recompute's own

    def test_other_tenant_and_other_account_do_not_supersede(self):
        self.send(facts(5), runtime="rt-old")
        other = heartbeat(facts(9, binding_lineage=("rb", "rb2")), n=99, at=at(59), binding="rb2")
        other["runtime_id"], other["tenant_id"] = "rt-new", "other-tenant"
        self.store.project_event(other)
        self.assertEqual(self.summary("rt-old")["position_count"], 1)
        self.send(facts(9, binding_lineage=("zz",)), runtime="rt-z", binding="zz")
        self.assertEqual(self.summary("rt-old")["position_count"], 1)

    def test_supersede_check_cost_at_169_summaries(self):
        """Structural cost: one pass over the summaries per check, one book comparison per other summary."""
        self.send(facts(5), runtime="rt-old")
        for i in range(168):
            self.store._summaries[f"k{i}"] = {"runtime_id": f"old-{i}", "tenant_id": "default",
                                              "positions": [{"symbol": "1101.TW", "quantity": 1.0}]}
        current = self.summary("rt-old")
        self.assertEqual(len(self.store._summaries), 169)
        compared = []
        real = rs._book_supersedes
        with patch.object(rs, "_book_supersedes", side_effect=lambda n, o: compared.append(1) or real(n, o)):
            self.assertFalse(self.store._book_superseded(current))
        self.assertEqual(len(compared), 168)  # exactly one comparison per other summary, no nested scan
        self.assertEqual(self.summary("rt-old")["position_count"], 1)


class PositionsSource(Base):
    """One short key names where the positions came from, so readers never repeat the rule."""

    LEGACY = {"initial_cash": 1.0, "cash": 1.0, "fill_count": 1}

    def test_used_book_is_ledger_book_and_a_resent_book_keeps_it(self):
        self.assertEqual(self.send(facts(5))["positions_source"], "ledger_book")
        for _ in range(3):
            self.assertEqual(self.send(facts(5))["positions_source"], "ledger_book")

    def test_refused_and_null_positions_books_are_unavailable(self):
        self.send(facts(5))
        self.assertEqual(self.send(REFUSED)["positions_source"], "ledger_book_unavailable")
        self.assertEqual(self.send(facts(6))["positions_source"], "ledger_book")
        out = self.send(facts(7, rows=None, reason="paper_ledger_rows_unreadable"))
        self.assertEqual(out["positions_source"], "ledger_book_unavailable")

    def test_no_book_is_recompute_even_when_the_recompute_withholds(self):
        self.send(self.LEGACY)
        self.recompute_state()
        self.assertEqual(self.send(self.LEGACY)["positions_source"], "recompute")
        self.summary()["_paper_account_recovery_error"] = "paper_account_history_page_timeout"
        out = self.send(self.LEGACY)
        self.assertEqual((out["positions_status"], out["positions_source"]), ("unavailable", "recompute"))

    def test_superseded_book_is_recompute(self):
        self.send(facts(5), runtime="rt-old")
        self.send(facts(6, binding_lineage=("rb", "rb2")), runtime="rt-new", binding="rb2")
        self.assertEqual(self.summary("rt-old")["positions_source"], "recompute")
        self.assertEqual(self.summary("rt-new")["positions_source"], "ledger_book")
        served = self.store._apply_staleness(self.summary("rt-old"), now=rs._parse_rfc3339("2026-12-04T02:00:00Z"))
        self.assertEqual(served["positions_source"], "recompute")

    def test_flat_summary_stored_before_this_key_gets_it_from_the_next_resent_book(self):
        self.send(facts(5, rows=()))
        self.summary().pop("positions_source")
        self.assertEqual(self.send(facts(5, rows=()))["positions_source"], "ledger_book")

    def test_replacement_that_drops_the_book_does_not_keep_its_source(self):
        self.send(facts(5))
        event = heartbeat(None, n=50, at=at(50), binding="rb2")
        event["rollback_parent"], event["metadata"] = "rb", {}
        self.store.project_event(event)
        out = self.summary()
        self.assertNotIn("ledger_book", out)
        self.assertNotEqual(out.get("positions_source"), "ledger_book")

    def test_no_summary_level_realized_pnl_key_is_written(self):
        self.assertNotIn("realized_pnl", self.send(facts(5)))


class Lineage(Base):
    def test_lineage_comes_from_the_book_and_a_failed_history_read_does_not_remove_it(self):
        self.send(facts(5, binding_lineage=("a", "b", "rb")))
        self.assertEqual(self.summary()["paper_account_lineage_binding_ids"], ["a", "b", "rb"])
        self.summary()["_paper_account_recovery_error"] = "paper_account_history_page_timeout"
        out = self.send(facts(6, binding_lineage=("a", "b", "rb")))
        self.assertEqual(out["paper_account_lineage_binding_ids"], ["a", "b", "rb"])
        out = self.send(facts(7, binding_lineage=None))
        self.assertNotIn("paper_account_lineage_binding_ids", out)
        self.assertEqual(self.send(facts(8))["paper_account_lineage_binding_ids"], ["rb"])
        one = RuntimeSummaryProjectionStore(None)
        one.project_event(heartbeat(facts(5, binding_lineage=("rb",))))
        self.assertEqual(next(iter(one._summaries.values()))["paper_account_lineage_binding_ids"], ["rb"])


class NoBook(Base):
    def test_summary_without_a_book_is_exactly_as_today(self):
        legacy = {"initial_cash": 1.0, "cash": 1.0, "fill_count": 1}
        self.send(legacy)
        self.recompute_state()
        out = self.send(legacy)
        self.assertEqual([(r["quantity"], r["average_price"]) for r in out["positions"]], [(6.0, 2000.0)])
        self.assertNotIn("ledger_book", out)
        self.assertNotIn("paper_account_lineage_binding_ids", out)


class ResendsAndReaders(Base):
    def test_sixty_resends_of_the_same_revision_change_nothing_but_the_heartbeat_keys(self):
        first = self.send(facts(5, binding_lineage=("a", "rb")))
        self.recompute_state()
        first = self.send(facts(5, binding_lineage=("a", "rb")))
        snap = copy.deepcopy({k: v for k, v in first.items() if k in SOURCED})
        positions_object = first["positions"]
        keys_before = {k: copy.deepcopy(v) for k, v in first.items()}
        for _ in range(60):
            out = self.send(facts(5, binding_lineage=("a", "rb")))
        self.assertEqual({k: v for k, v in out.items() if k in SOURCED}, snap)
        self.assertIs(out["positions"], positions_object)
        changed = {k for k in out if out[k] != keys_before.get(k)}
        self.assertLessEqual(changed, {"projection_updated_at", "last_event_at", "ledger_book", "last_heartbeat_at",
                                       "last_heartbeat_event_id", "last_lifecycle_identity",
                                       "recent_lifecycle_event_ids", "health_summary", "trace_id",
                                       "correlation_envelope", "state_snapshot", "state"} | {
            k for k in out if k.endswith("_at") or k.endswith("_event_id")})
        self.assertEqual(out["ledger_book"]["revision"], 5)

    def test_expression_inputs_read_the_book_quantities_after_a_history_read_failure(self):
        from services.execution.lean_runtime.expression_inputs import _book_from_summary
        self.send(facts(5))
        self.recompute_state()
        self.summary()["_paper_account_recovery_error"] = "paper_account_history_page_timeout"
        out = self.send(facts(6))
        book = _book_from_summary(out)
        self.assertEqual([(p["underlying"], p["units"]) for p in book["positions"]], [("2330", 10)])
        # _book_from_summary exposes units only; the book average price is read from the same summary row.
        self.assertEqual([r["average_price"] for r in out["positions"]], [2140.0])


if __name__ == "__main__":
    unittest.main()
