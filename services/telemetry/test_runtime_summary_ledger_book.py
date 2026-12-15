"""The telemetry summary stores the runtime's published ledger book; only positions and lineage read it."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from services.execution.lean_runtime import test_paper_fill_trade_session as _tfs
from services.execution.lean_runtime.paper_runtime import (
    CORPORATE_ACTION_ADJUSTED_EVENT_TYPE,
    PaperExecutionAlgorithm,
    paper_account_identity,
)
from services.telemetry import runtime_summary as rs
from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

IDENTITY = {"tenant_id": "default", "runtime_id": "rt", "capital_pool_id": "pool",
            "persona_id": "p", "deployment_mode": "paper"}
ROW_2330 = {  # hosted Agora row shape: 2330.TW x10 average 2140.0 costs 30.495
    "instrument_id": "eq:2330", "symbol": "2330.TW", "normalised_underlying": "2330", "kind": "cash_share",
    "contract": None, "contract_month": None, "multiplier": 1.0, "quantity": 10.0,
    "average_entry_price": 2140.0, "costs": 30.495, "realized_pnl": 0.0, "status": "open",
    "opened_session": "2026-12-03", "last_fill_session": "2026-12-03"}


def facts(revision=5, *, cash=978_000.0, binding_lineage=("rb",), reason=None, rows=(ROW_2330,), turnover=None):
    return {
        "initial_cash": 1_000_000.0, "cash": cash, "fill_count": 1, "ledger_revision": revision,
        "realized_pnl": 0.0, "total_costs": 30.495, "positions": [dict(r) for r in rows] if rows is not None else None,
        "binding_lineage": list(binding_lineage) if binding_lineage else None,
        "turnover_by_session": turnover if turnover is not None else {"2026-12-03": 21400.0},
        "unavailable_reason": reason,
    }


REFUSED = {"initial_cash": None, "cash": None, "fill_count": None, "ledger_revision": None, "realized_pnl": None,
           "total_costs": None, "positions": None, "binding_lineage": None, "turnover_by_session": None,
           "unavailable_reason": "paper_ledger_persist_error"}


def heartbeat(account_facts, *, n=1, at="2026-12-04T01:00:00Z", binding="rb", extra=None):
    return {
        "event_id": f"hb-{n}", "event_type": "runtime_state_snapshot", "created_at": at,
        "tenant_id": "default", "runtime_id": "rt", "capital_pool_id": "pool", "binding_id": binding,
        "deployment_stage": "paper", "environment": "paper", "metrics": {"state_snapshot": 1},
        "metadata": {"account_facts": account_facts, **(extra or {})},
    }


def key_of(store):
    return next(iter(store._summaries))


class StoreRules(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "summaries.json"
        self.store = RuntimeSummaryProjectionStore(str(self.path))

    def book(self):
        return self.store._summaries[key_of(self.store)].get("ledger_book")

    def test_stores_latest_book_with_revision_time_and_binding(self):
        self.store.project_event(heartbeat(facts(5)))
        book = self.book()
        self.assertEqual((book["revision"], book["event_time"], book["binding_id"], book["refusal"]),
                         (5, "2026-12-04T01:00:00Z", "rb", None))
        self.assertEqual(book["account_facts"]["positions"], [ROW_2330])
        self.store.project_event(heartbeat(facts(6, cash=1.0), n=2, at="2026-12-04T01:00:15Z"))
        self.assertEqual((self.book()["revision"], self.book()["account_facts"]["cash"]), (6, 1.0))

    def test_lower_revision_never_replaces_higher_for_the_same_account(self):
        self.store.project_event(heartbeat(facts(6)))
        self.store.project_event(heartbeat(facts(5, cash=1.0), n=2, at="2026-12-04T01:00:15Z"))
        self.assertEqual((self.book()["revision"], self.book()["account_facts"]["cash"]), (6, 978_000.0))
        # the same account after a binding replacement: lineage ends with the new id
        self.store.project_event(heartbeat(facts(4, binding_lineage=("rb", "rb2")), n=3, binding="rb2",
                                           at="2026-12-04T01:00:30Z"))
        self.assertEqual(self.book()["revision"], 6)

    def test_other_account_or_unproven_binding_neither_replaces_nor_supersedes(self):
        self.store.project_event(heartbeat(facts(99)))
        original = copy.deepcopy(self.book())
        account = paper_account_identity(IDENTITY)
        for rev, lineage, pool in ((3, ("other",), "pool"), (100, ("other",), "pool"),
                                   (100, None, "pool"), (100, ("rb", "other"), "wrong")):
            with self.subTest(rev=rev, lineage=lineage, pool=pool):
                incoming = {}
                for target in (incoming, self.store._summaries[key_of(self.store)]):
                    rs._store_ledger_book(target, facts(rev, binding_lineage=lineage),
                                          event_time="2026-12-04T01:01:00Z", binding_id="other",
                                          paper_account={**account, "capital_pool_id": pool})
                self.assertEqual(self.book(), original)
                self.assertFalse(rs._book_supersedes(incoming["ledger_book"], original))
                # An independently started account still stores its own revision.
                self.assertEqual(incoming["ledger_book"]["revision"], rev)

    def test_revision_refusal_and_replay_survive_delta_and_full_reload(self):
        def send(payload, second, revision, book_second, refused=False):
            event = heartbeat(payload, n=second, at=f"2026-12-04T01:00:{second:02d}Z")
            summary = self.store.project_event(event)
            book = self.book()
            self.assertEqual((book["revision"], book["event_time"]),
                             (revision, f"2026-12-04T01:00:{book_second:02d}Z"))
            self.assertEqual(book["refusal"], {"code": REFUSED["unavailable_reason"],
                                               "at": "2026-12-04T01:00:20Z"} if refused else None)
            self.assertEqual(summary.get("positions_unavailable_reason"),
                             REFUSED["unavailable_reason"] if refused else None)
            self.assertEqual(summary["position_count"], None if refused else 1)
            if self.store._delta_persist_count:
                # Simulate a restart before compaction, then a graceful close.
                self.assertTrue(self.store._delta_path.exists())
                self.store._close_delta_fd()
                self.store = RuntimeSummaryProjectionStore(self.path)
                self.assertEqual(self.store.get("rt"), summary)
            self.store.close()
            self.store = RuntimeSummaryProjectionStore(self.path)
            self.assertEqual(self.store.get("rt"), summary)

        send(facts(10), 10, 10, 10)
        send(REFUSED, 20, 10, 10, True)
        send(facts(10), 10, 10, 10, True)
        send(facts(9), 30, 10, 10, True)
        send(facts(11), 15, 11, 15, True)
        send(facts(11), 15, 11, 15, True)
        send(facts(11), 25, 11, 25)
        send(facts(11), 15, 11, 25)
        send(facts(11), 25, 11, 25)

    def test_later_same_or_higher_revision_clears_refusal_after_replay(self):
        for rev in (10, 11):
            store = RuntimeSummaryProjectionStore(None)
            first = heartbeat(facts(10))
            store.project_event(first)
            store.project_event(heartbeat(REFUSED, n=2, at="2026-12-04T01:00:15Z"))
            self.assertEqual(store.project_event(first)["positions_status"], "unavailable")
            fresh = heartbeat(facts(rev), n=3, at="2026-12-04T01:00:30Z")
            out = store.project_event(fresh)
            self.assertEqual((out["position_count"], out["ledger_book"]["refusal"]), (1, None))
            self.assertEqual(store.project_event(fresh)["ledger_book"], out["ledger_book"])

    def test_row_limit_publication_has_a_revision_and_never_reads_as_flat(self):
        from services.execution.lean_runtime.paper_runtime import ledger_book_from_state
        rows = [dict(ROW_2330, instrument_id=f"eq:{i}", symbol=f"{i}.TW", normalised_underlying=str(i))
                for i in range(2100, 2301)]
        limited = dict(ledger_book_from_state({**facts(), "instrument_positions": rows}), ledger_revision=11)
        self.store.project_event(heartbeat(facts(10)))
        for n, payload in enumerate((limited, facts(10, rows=())), 2):
            out = self.store.project_event(heartbeat(payload, n=n, at=f"2026-12-04T01:00:0{n}Z"))
            self.assertEqual((self.book()["revision"], self.book()["refusal"]), (11, None))
            self.assertEqual((out["positions_status"], out["position_count"], out["positions_unavailable_reason"]),
                             ("unavailable", None, "paper_account_position_row_limit"))

    def test_refusal_is_recorded_next_to_the_book_and_cleared_by_a_later_book(self):
        self.store.project_event(heartbeat(facts(5)))
        self.store.project_event(heartbeat(REFUSED, n=2, at="2026-12-04T01:00:15Z"))
        book = self.book()
        self.assertEqual(book["revision"], 5)
        self.assertEqual(book["refusal"], {"code": "paper_ledger_persist_error", "at": "2026-12-04T01:00:15Z"})
        self.assertEqual(book["account_facts"]["positions"], [ROW_2330])
        self.store.project_event(heartbeat(facts(5), n=3, at="2026-12-04T01:00:30Z"))  # same revision clears it
        self.assertIsNone(self.book()["refusal"])
        self.store.project_event(heartbeat(REFUSED, n=4, at="2026-12-04T01:00:45Z"))
        self.store.project_event(heartbeat(facts(7), n=5, at="2026-12-04T01:01:00Z"))
        self.assertEqual((self.book()["revision"], self.book()["refusal"]), (7, None))

    def test_an_older_refusal_does_not_overwrite_and_a_refusal_alone_stores_nothing(self):
        other = RuntimeSummaryProjectionStore(str(Path(self._tmp.name) / "other.json"))
        other.project_event(heartbeat(REFUSED))
        self.assertNotIn("ledger_book", other._summaries[key_of(other)])
        self.store.project_event(heartbeat(facts(5), at="2026-12-04T01:00:30Z"))
        self.store.project_event(heartbeat(REFUSED, n=2, at="2026-12-04T01:00:00Z"))
        self.assertIsNone(self.book()["refusal"])

    def test_old_runtime_facts_without_a_revision_key_store_nothing(self):
        self.store.project_event(heartbeat({"initial_cash": 1.0, "cash": 1.0, "fill_count": 0}))
        self.assertNotIn("ledger_book", self.store._summaries[key_of(self.store)])

    def test_book_is_stored_while_the_paper_account_recovery_error_is_set_and_survives_restart(self):
        self.store.project_event(heartbeat(facts(5)))
        summary = self.store._summaries[key_of(self.store)]
        summary["_paper_account_recovery_error"] = "paper_account_history_page_timeout"
        self.store.project_event(heartbeat(facts(6, cash=2.0), n=2, at="2026-12-04T01:00:15Z"))
        self.assertEqual(self.book()["account_facts"]["cash"], 2.0)
        # Step 2: a current book keeps positions available while the recompute is in error.
        self.assertNotIn("positions_status", summary)
        self.assertEqual(summary["positions"][0]["quantity"], 10.0)
        self.store.project_event(heartbeat(REFUSED, n=3, at="2026-12-04T01:00:30Z"))
        self.assertEqual(self.book()["revision"], 6)
        reopened = RuntimeSummaryProjectionStore(str(self.path))
        self.assertEqual(reopened._summaries[key_of(reopened)]["ledger_book"], self.book())

    def _rollover(self, *, first_account_error, lineage):
        store = RuntimeSummaryProjectionStore(None)
        store.project_event(heartbeat(facts(5, binding_lineage=("rb",))))
        summary = store._summaries[key_of(store)]
        summary["ledger_book"]["paper_account"] = None if first_account_error else IDENTITY
        if first_account_error:
            summary["_paper_account_recovery_error"] = "paper_account_history_page_timeout"
        event = heartbeat(REFUSED, n=2, at="2026-12-04T02:00:00Z", binding="rb2")
        event["rollback_parent"] = "rb"  # explicit replacement lineage so the rollover is accepted
        if lineage is not None:
            event["metadata"]["account_facts"] = facts(6, binding_lineage=lineage)
        store.project_event(event)
        return store._summaries[key_of(store)].get("ledger_book")

    def test_rollover_to_another_account_never_carries_the_book_even_without_a_recovered_book(self):
        # Account B's first snapshot does not show Account A's binding in its lineage.
        for stored_without_account in (False, True):
            book = self._rollover(first_account_error=stored_without_account, lineage=("rb2",))
            self.assertEqual(book["revision"], 6)  # B's own book only
            self.assertEqual(book["account_facts"]["binding_lineage"], ["rb2"])
            self.assertIsNone(self._rollover(first_account_error=stored_without_account, lineage=None))

    def test_rollover_in_the_same_account_keeps_and_advances_the_book(self):
        for stored_without_account in (False, True):
            book = self._rollover(first_account_error=stored_without_account, lineage=("rb", "rb2"))
            self.assertEqual((book["revision"], book["binding_id"]), (6, "rb2"))

    def test_store_keeps_the_same_account_across_binding_replacement(self):
        current = {"ledger_book": {"revision": 5, "binding_id": "rb", "paper_account": IDENTITY,
                                   "account_facts": facts(5)}}
        rs._store_ledger_book(current, facts(6, binding_lineage=("rb", "rb2")), event_time="2026-12-04T02:00:00Z",
                              binding_id="rb2", paper_account=IDENTITY)
        self.assertEqual((current["ledger_book"]["revision"], current["ledger_book"]["binding_id"]), (6, "rb2"))


class OnlyBookSourcedKeysDependOnTheBook(unittest.TestCase):
    @staticmethod
    def _fill(n, qty, price, at):
        return {
            "event_id": f"fill-{n}", "event_type": "paper_fill_simulated", "created_at": at,
            "tenant_id": "default", "runtime_id": "rt", "capital_pool_id": "pool", "binding_id": "rb",
            "deployment_stage": "paper", "environment": "paper",
            "metrics": {"fill_quantity": qty, "fill_price": price},
            "metadata": {"symbol": "2330.TW", "sim_fill_flag": True}}

    def _run(self, make_facts, *, recovery_error=False):
        store = RuntimeSummaryProjectionStore(None)
        store.project_event(self._fill(1, 10.0, 2140.0, "2026-12-03T01:00:00Z"))
        if recovery_error:
            store._summaries[key_of(store)]["_paper_account_recovery_error"] = "paper_account_history_page_timeout"
        for n, at in enumerate(("01:00:00", "01:00:15", "01:00:30", "01:00:45"), start=1):
            store.project_event(heartbeat(make_facts(n), n=n, at=f"2026-12-04T{at}Z"))
        store.project_event(self._fill(2, -4.0, 2150.0, "2026-12-04T01:01:00Z"))
        summary = copy.deepcopy(store._summaries[key_of(store)])
        return summary, summary.pop("ledger_book", None)

    def test_every_other_summary_key_is_identical_with_and_without_the_new_fields(self):
        def legacy(n):
            return {"initial_cash": 1_000_000.0, "cash": 978_000.0, "fill_count": 1}

        def published(n):
            return facts(5 + n) if n != 3 else dict(REFUSED)

        for recovery_error in (False, True):
            base, no_book = self._run(legacy, recovery_error=recovery_error)
            with_book, book = self._run(published, recovery_error=recovery_error)
            self.assertIsNone(no_book)
            self.assertEqual(book["revision"], 9)
            # Step 2 (changed assertion): positions and lineage now come from the book; every other key is equal.
            sourced = ("positions", "position_count", "positions_by_underlying", "positions_status",
                       "positions_unavailable_reason", "positions_unavailable_error_class",
                       "paper_account_lineage_binding_ids", "positions_source",
                       # Step 3b-1 (changed assertion): with a used book the cash is the book's.
                       "ledger_cash", "ledger_cash_fill_count", "ledger_cash_as_of")
            if recovery_error:
                # Step 3b-1 (changed assertion): a used published book still accepts fill facts during a
                # history recovery error while withholding recompute (_positions_by_symbol, _cost_by_symbol,
                # _book_fill_log); a summary without a book still gates fills.
                sourced = (*sourced, "executed_trade_count", "total_trades", "last_fill",
                           "_counted_fill_ids", "_book_fill_log_complete")
                self.assertEqual((base["executed_trade_count"], with_book["executed_trade_count"]), (1, 2))
                self.assertEqual((base["total_trades"], with_book["total_trades"]), (1, 2))
                self.assertEqual((base["_counted_fill_ids"], with_book["_counted_fill_ids"]),
                                 (["fill-1"], ["fill-1", "fill-2"]))
                self.assertEqual((base["last_fill"]["quantity"], with_book["last_fill"]["quantity"]), (10.0, -4.0))
                self.assertEqual((base["_book_fill_log_complete"], with_book["_book_fill_log_complete"]),
                                 (True, False))
                self.assertEqual(base["_positions_by_symbol"], with_book["_positions_by_symbol"])
            self.assertEqual((base["positions_source"], with_book["positions_source"]), ("recompute", "ledger_book"))
            self.assertEqual({k: v for k, v in base.items() if k not in sourced},
                             {k: v for k, v in with_book.items() if k not in sourced})
            self.assertEqual([r["quantity"] for r in with_book["positions"]], [10.0])
            self.assertNotIn("positions_status", with_book)


class PublishedRowsEqualTheTelemetryRecompute(unittest.TestCase):
    """After every event the runtime's published rows and telemetry's recompute give the same book.

    Compared: quantity, average price, costs (1e-6). Known differences, not fixed here (see evidence):
      * row realized_pnl: telemetry reports gross minus costs, the ledger row reports gross (costs is a
        separate column; the account total is gross). Neither is wrong; they are different definitions.
      * a fill priced before an applied ex-date: the ledger books it in post-action units, telemetry
        sums the raw fill quantity. The ledger side is right (PAPER-FILL-TRADE-SESSION-EX-DATE).
    """

    def setUp(self):
        from services.execution.lean_runtime import test_paper_runtime as tpr
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.bindings = tpr.PaperAccountCarryTest.native_bindings()
        self.identity = paper_account_identity(self.bindings[-1])
        self.base = {k: v for k, v in self.identity.items() if k != "deployment_mode"}
        self.store = RuntimeSummaryProjectionStore(None)
        self.recorded = []
        self.events = []
        self.policy = tpr.TEST_POOL_RECORD["risk_policy"]

    def algo(self, name="book.json", **kw):
        from services.execution.lean_runtime.instrument_candidates import governed_twse_holidays
        algo = PaperExecutionAlgorithm(
            initial_cash=1_000_000.0, state_path=Path(self._tmp.name) / name, event_sink=self.events.append,
            in_process_broker=True, holidays=governed_twse_holidays("2026-11-18"), risk_policy=self.policy, **kw)
        algo._ensure_starting_cash()
        algo._ledger_started_at = "2026-11-01T00:00:00Z"
        algo._paper_account, algo._binding_lineage = dict(self.identity), ["new"]
        algo._performance_binding_id = algo._default_persona_binding_id = "new"
        return algo

    def feed(self, binding="new"):
        for ev in self.events:
            record = {
                "event_id": ev.event_id, "event_type": ev.event_type, **self.base,
                "created_at": f"2026-12-09T23:{len(self.recorded) % 60:02d}:00Z",
                "binding_id": binding, "runtime_binding_id": binding, "deployment_stage": "paper",
                "metrics": ({"fill_quantity": ev.quantity, "fill_price": ev.fill_price}
                            if ev.event_type == "paper_fill_simulated" else {}),
                "metadata": {"symbol": ev.symbol, **dict(ev.metadata)}}
            self.recorded.append(record)
            self.store.project_event(record)
        self.events.clear()
        return next(iter(self.store._summaries.values()), {})

    def compare(self, algo, label, *, expect_difference=None):
        summary = self.feed()
        book = algo.published_ledger_book()
        rows = {r["instrument_id"]: r for r in book["positions"]}
        theirs = summary.get("positions") or []
        self.assertEqual(len(theirs), len(rows), (label, theirs, list(rows)))
        for other in theirs:
            row = rows.get(other.get("instrument_id")) or next(
                r for r in rows.values() if r["symbol"] == other["symbol"])
            same = (abs(row["quantity"] - other["quantity"]) < 1e-6
                    and abs(row["average_entry_price"] - other["average_price"]) < 1e-6
                    and abs(row["costs"] - other["costs"]) < 1e-6)
            if expect_difference == "late_fill_units":
                self.assertFalse(same, label)
                self.assertGreater(row["quantity"], 0)
            else:
                self.assertTrue(same, (label, row, other))
                if abs(row["realized_pnl"] - row["costs"] - 0.0) > 1e-9 or other.get("realized_pnl") is not None:
                    self.assertAlmostEqual(other["realized_pnl"], row["realized_pnl"] - row["costs"], places=5, msg=label)
        return summary

    def reconcile(self, algo, delta, price, session="2026-12-09"):
        pending = _tfs._pending(delta, price=price)
        pending["market_price_as_of"] = pending["base_metadata"]["market_price_as_of"] = f"{session}T01:00:00Z"
        algo._uncertain_broker_submissions["sig-late"] = pending
        algo.reconcile_uncertain_broker_order("sig-late", outcome="filled", fill_price=price)

    def test_cash_buys_partial_sells_full_close_and_reversal(self):
        algo = self.algo()
        for label, delta, price in (("buy", 10, 110.0), ("buy more", 5, 120.0), ("partial sell", -4, 130.0),
                                    ("full close", -11, 125.0), ("rebuy", 3, 100.0), ("reversal", -8, 100.0)):
            self.reconcile(algo, delta, price)
            self.compare(algo, label)

    def test_corporate_action_on_a_held_share_and_a_late_fill_before_the_ex_date(self):
        algo = self.algo()
        self.reconcile(algo, 100, 100.0)
        self.compare(algo, "held")
        algo.ApplyCorporateAction(_tfs._action(), as_of_session=_tfs.EX)
        self.compare(algo, "action applied")
        self.reconcile(algo, -30, 70.0, session="2026-12-10")
        self.compare(algo, "sell after ex-date")
        self.reconcile(algo, -10, 70.0, session="2026-12-09")  # priced the session before the ex-date
        summary = self.compare(algo, "late fill", expect_difference="late_fill_units")
        self.assertEqual(summary["positions"][0]["quantity"], 110.0)  # telemetry: raw fill quantity
        self.assertEqual(algo.published_ledger_book()["positions"][0]["quantity"], 105.0)  # ledger: 10 pre-ex = 15

    def test_stock_future_opened_marked_settlement_pending_then_settled(self):
        algo = self.algo()
        algo._current_signal_metadata = {}

        def fut(side, price):
            algo.SetCurrentSignalContext({
                "instrument_id": "ssf:QFF:202611", "kind": "stock_future", "contract": "QFF",
                "contract_month": "202611", "multiplier": 100.0, "persona_binding_id": "new",
                "price_basis": "futures_daily_settlement_prev_session", "futures_settlement_price": price,
                "price_date": "2026-11-11", "trade_date": "2026-11-12"})
            algo.SubmitTaiwanBrokerOrder("2330.TW", signal_id=f"s-{side}", side=side, quantity=1.0,
                                         quantity_type="CONTRACTS", action=side.upper())
        fut("sell", 2247.0)
        self.compare(algo, "open")
        algo.MarkFuturesSession("2026-11-16", {"ssf:QFF:202611": 2230.0})
        self.compare(algo, "marked")
        algo.SettleExpiringFutures("2026-11-18", final_settlement_source=None)
        self.assertEqual(algo.published_ledger_book()["positions"][0]["status"], "settlement_pending")
        self.compare(algo, "settlement pending")
        algo.SettleExpiringFutures("2026-11-18", final_settlement_source=[{
            "Date": "20261118", "ContractCode": "QFF", "SettlementMonth": "202611", "SettlementPrice": "2215.40"}])
        self.compare(algo, "settled")
        self.assertEqual(algo.published_ledger_book()["positions"], [])

    def test_stock_future_forced_liquidation_is_not_turnover_and_keeps_both_sides_equal(self):
        algo = self.algo()
        algo._initial_cash = algo._cash = 40_000.0
        algo.SetCurrentSignalContext({
            "instrument_id": "ssf:QFF:202611", "kind": "stock_future", "contract": "QFF", "contract_month": "202611",
            "multiplier": 100.0, "persona_binding_id": "new", "price_basis": "futures_daily_settlement_prev_session",
            "futures_settlement_price": 2247.0, "price_date": "2026-11-11", "trade_date": "2026-11-12"})
        algo.SubmitTaiwanBrokerOrder("2330.TW", signal_id="s-open", side="sell", quantity=1.0,
                                     quantity_type="CONTRACTS", action="SELL")
        self.compare(algo, "open")
        turnover = dict(algo.published_ledger_book()["turnover_by_session"])
        algo.MarkFuturesSession("2026-11-16", {"ssf:QFF:202611": 2500.0})  # margin call
        self.compare(algo, "margin call")
        algo.MarkFuturesSession("2026-11-17", {"ssf:QFF:202611": 2500.0})  # next session: forced liquidation
        # Known difference, recorded in evidence and not fixed here: telemetry's recompute has no rule for the
        # forced liquidation event, so it still shows the contract open. The ledger side is right.
        summary = self.feed()
        self.assertEqual([(r["instrument_id"], r["quantity"]) for r in summary["positions"]],
                         [("ssf:QFF:202611", -1.0)])
        book = algo.published_ledger_book()
        self.assertEqual(book["positions"], [])
        self.assertEqual(book["turnover_by_session"], turnover)

    def test_rebuild_from_fill_history_equals_the_live_book(self):
        live = self.algo()
        for delta, price in ((10, 110.0), (5, 120.0), (-4, 130.0)):
            self.reconcile(live, delta, price)
        self.compare(live, "live")
        fills = [r for r in self.recorded if r["event_type"] == "paper_fill_simulated"]
        rebuilt = PaperExecutionAlgorithm(state_path=Path(self._tmp.name) / "rebuilt.json")
        self.assertTrue(rebuilt.BindPerformanceAccount(
            self.bindings[-1], self.bindings, history={"complete": True, "initial_cash": 1_000_000.0, "events": fills}),
            rebuilt.performance_ledger()["state_binding_error"])
        a, b = live.published_ledger_book(), rebuilt.published_ledger_book()
        self.assertEqual(a["positions"], b["positions"])
        self.assertEqual(a["turnover_by_session"], b["turnover_by_session"])
        self.assertAlmostEqual(a["cash"], b["cash"], places=6)
        self.assertEqual(b["binding_lineage"], ["old", "new"])

    def test_binding_replacement_while_holding_keeps_the_rows(self):
        from unittest.mock import Mock
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader
        first = self.algo("held.json")
        first._binding_lineage, first._performance_binding_id = ["old"], "old"
        first._default_persona_binding_id = "old"
        self.reconcile(first, 10, 110.0)
        self.feed(binding="old")
        before = first.published_ledger_book()
        fills = [r for r in self.recorded if r["event_type"] == "paper_fill_simulated"]
        owner, source = Mock(), Mock()
        owner.get_binding.side_effect = lambda bid: next(b for b in self.bindings if b["binding_id"] == bid)
        owner.list_by_pool.side_effect = lambda _pool: self.bindings
        source.paper_account_snapshot.side_effect = lambda *_: {"complete": True, "events": fills}
        self.store.set_paper_account_history_source(owner, CanonicalFillHistoryReader(None, source))
        successor = PaperExecutionAlgorithm(state_path=Path(self._tmp.name) / "held.json")
        self.assertTrue(successor.BindPerformanceAccount(
            self.bindings[-1], self.bindings, history={"complete": True, "initial_cash": 1_000_000.0, "events": fills}),
            successor.performance_ledger()["state_binding_error"])
        after = successor.published_ledger_book()
        self.assertEqual(after["binding_lineage"], ["old", "new"])
        self.assertEqual(after["positions"], before["positions"])
        self.assertGreater(after["ledger_revision"], before["ledger_revision"])
        self.assertEqual(after["turnover_by_session"], before["turnover_by_session"])
        self.store.project_event({**heartbeat(after, binding="new", at="2026-12-12T01:00:00Z"), **self.base})
        summary = next(iter(self.store._summaries.values()))
        self.assertEqual(summary["ledger_book"]["binding_id"], "new")
        self.assertEqual(summary["ledger_book"]["account_facts"]["positions"], after["positions"])


if __name__ == "__main__":
    unittest.main()
