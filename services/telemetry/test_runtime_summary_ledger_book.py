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
                self.assertEqual(self.store.get("rt"), rs._pool_risk_snapshot.served_view(summary))
            self.store.close()
            self.store = RuntimeSummaryProjectionStore(self.path)
            self.assertEqual(self.store.get("rt"), rs._pool_risk_snapshot.served_view(summary))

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

    def test_a_refusal_alone_is_kept_and_served_as_the_reason_until_a_book_arrives(self):
        other = RuntimeSummaryProjectionStore(str(Path(self._tmp.name) / "other.json"))
        out = other.project_event(heartbeat(REFUSED))
        placeholder = other._summaries[key_of(other)]["ledger_book"]
        self.assertEqual((placeholder["revision"], placeholder["event_time"], placeholder["account_facts"]),
                         (None, None, {}))
        self.assertEqual(placeholder["refusal"], {"code": "paper_ledger_persist_error", "at": "2026-12-04T01:00:00Z"})
        # served: the runtime's own reason, no position, never flat, never "ledger_book_missing"
        self.assertEqual((out["positions_source"], out["positions_status"], out["positions"], out["position_count"],
                          out["positions_unavailable_reason"]),
                         ("ledger_book_unavailable", "unavailable", [], None, "paper_ledger_persist_error"))
        for key in ("ledger_cash", "ledger_cash_fill_count"):
            self.assertNotIn(key, out)
        # it survives a restart and an older refusal does not replace it
        other.close()
        reopened = RuntimeSummaryProjectionStore(str(Path(self._tmp.name) / "other.json"))
        self.assertEqual(reopened.get("rt")["positions_unavailable_reason"], "paper_ledger_persist_error")
        # the first book replaces the placeholder and serves its rows
        out = reopened.project_event(heartbeat(facts(5), n=2, at="2026-12-04T01:00:15Z"))
        self.assertEqual((out["ledger_book"]["revision"], out["ledger_book"]["refusal"], out["position_count"],
                          out["positions_source"]), (5, None, 1, "ledger_book"))

    def test_an_older_refusal_does_not_replace_a_newer_refusal_kept_without_a_book(self):
        other = RuntimeSummaryProjectionStore(None)
        newer = {**REFUSED, "unavailable_reason": "paper_ledger_load_error"}
        other.project_event(heartbeat(newer, at="2026-12-04T01:00:30Z"))
        other.project_event(heartbeat(REFUSED, n=2, at="2026-12-04T01:00:00Z"))
        self.assertEqual(other.get("rt")["positions_unavailable_reason"], "paper_ledger_load_error")

    def test_an_older_refusal_does_not_overwrite_a_newer_book(self):
        self.store.project_event(heartbeat(facts(5), at="2026-12-04T01:00:30Z"))
        self.store.project_event(heartbeat(REFUSED, n=2, at="2026-12-04T01:00:00Z"))
        self.assertIsNone(self.book()["refusal"])

    def test_old_runtime_facts_without_a_revision_key_store_nothing(self):
        self.store.project_event(heartbeat({"initial_cash": 1.0, "cash": 1.0, "fill_count": 0}))
        self.assertNotIn("ledger_book", self.store._summaries[key_of(self.store)])

    def test_book_is_stored_and_survives_restart(self):
        self.store.project_event(heartbeat(facts(5)))
        summary = self.store._summaries[key_of(self.store)]
        self.store.project_event(heartbeat(facts(6, cash=2.0), n=2, at="2026-12-04T01:00:15Z"))
        self.assertEqual(self.book()["account_facts"]["cash"], 2.0)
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
        event = heartbeat(REFUSED, n=2, at="2026-12-04T02:00:00Z", binding="rb2")
        event["rollback_parent"] = "rb"  # explicit replacement lineage so the rollover is accepted
        if lineage is not None:
            event["metadata"]["account_facts"] = facts(6, binding_lineage=lineage)
        store.project_event(event)
        return store._summaries[key_of(store)].get("ledger_book")

    def test_rollover_to_another_account_never_carries_the_book_even_without_a_stored_account(self):
        # Account B's first snapshot does not show Account A's binding in its lineage.
        for stored_without_account in (False, True):
            book = self._rollover(first_account_error=stored_without_account, lineage=("rb2",))
            self.assertEqual(book["revision"], 6)  # B's own book only
            self.assertEqual(book["account_facts"]["binding_lineage"], ["rb2"])
            # no book of B yet, only its refusal: nothing of A's book (revision, rows, cash) is carried
            carried = self._rollover(first_account_error=stored_without_account, lineage=None)
            self.assertEqual((carried["revision"], carried["account_facts"], carried["binding_id"]),
                             (None, {}, "rb2"))
            self.assertEqual(carried["refusal"]["code"], "paper_ledger_persist_error")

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

    def _run(self, make_facts):
        store = RuntimeSummaryProjectionStore(None)
        store.project_event(self._fill(1, 10.0, 2140.0, "2026-12-03T01:00:00Z"))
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

        base, no_book = self._run(legacy)
        with_book, book = self._run(published)
        self.assertIsNone(no_book)
        self.assertEqual(book["revision"], 9)
        # Only the book decides positions, lineage and cash; the fills still count the same way either way.
        sourced = ("positions", "position_count", "positions_by_underlying", "positions_status",
                   "positions_unavailable_reason", "positions_unavailable_error_class",
                   "paper_account_lineage_binding_ids", "positions_source",
                   "ledger_cash", "ledger_cash_fill_count", "ledger_cash_as_of",
                   "_pool_risk_account_order", "_pool_risk_account_revision_floor",
                   "_pool_risk_account_journal")  # publisher's ledger revision
        self.assertEqual((base["positions_source"], with_book["positions_source"]),
                         ("ledger_book_unavailable", "ledger_book"))
        self.assertEqual((base["positions_unavailable_reason"], base["positions"]), ("ledger_book_missing", []))
        self.assertEqual((base["executed_trade_count"], with_book["executed_trade_count"]), (2, 2))
        self.assertEqual((base["total_trades"], with_book["total_trades"]), (2, 2))
        self.assertEqual((base["_counted_fill_ids"], with_book["_counted_fill_ids"]), (["fill-1", "fill-2"],) * 2)
        self.assertEqual((base["last_fill"]["quantity"], with_book["last_fill"]["quantity"]), (-4.0, -4.0))
        for read in with_book["_pool_risk_preclose_reads"].values():
            self.assertIsInstance(read.pop("ledger_revision"), int)  # likewise the publisher's revision
        self.assertEqual({k: v for k, v in base.items() if k not in sourced},
                         {k: v for k, v in with_book.items() if k not in sourced})
        self.assertEqual([r["quantity"] for r in with_book["positions"]], [10.0])
        self.assertNotIn("positions_status", with_book)
        self.assertNotIn("ledger_cash", base)  # no book: no cash at all, never 0


class ServedRowsEqualThePublishedBook(unittest.TestCase):
    """After every event the runtime's real ledger publishes its book and telemetry serves exactly that book.

    The fills the runtime emits are projected too (they only feed counters, labels and the last fill). Compared:
    quantity, average price, costs (1e-6) and realized pnl (the served row is gross minus costs, the ledger row
    is gross: costs are a separate column).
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
        self.published = 0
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

    def compare(self, algo, label):
        summary = self.feed()
        book = algo.published_ledger_book()
        self.published += 1
        summary = self.store.project_event({**heartbeat(book, n=self.published, binding="new",
                                                        at=f"2026-12-12T01:{self.published % 60:02d}:00Z"),
                                            **self.base})
        rows = {r["instrument_id"]: r for r in book["positions"]}
        theirs = summary.get("positions") or []
        self.assertEqual(summary["positions_source"], "ledger_book", label)
        self.assertEqual(len(theirs), len(rows), (label, theirs, list(rows)))
        self.assertEqual(summary["position_count"], len(rows), label)
        for other in theirs:
            row = rows[other["instrument_id"]]
            self.assertAlmostEqual(row["quantity"], other["quantity"], places=6, msg=label)
            self.assertAlmostEqual(row["average_entry_price"], other["average_price"], places=6, msg=label)
            self.assertAlmostEqual(row["costs"], other["costs"], places=6, msg=label)
            self.assertAlmostEqual(row["realized_pnl"], other["gross_realized_pnl"], places=6, msg=label)
            self.assertAlmostEqual(other["realized_pnl"], row["realized_pnl"] - row["costs"], places=5, msg=label)
        self.assertAlmostEqual(summary["ledger_cash"], book["cash"], places=6, msg=label)
        self.assertEqual(summary["ledger_cash_fill_count"], book["fill_count"], label)
        # the counters can never read below the book's own count of fills
        self.assertGreaterEqual(summary.get("executed_trade_count", 0), book["fill_count"], label)
        self.assertGreaterEqual(summary.get("total_trades", 0), book["fill_count"], label)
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
        summary = self.compare(algo, "late fill")
        # the ledger books the late fill in post-action units (10 pre-ex shares = 15); telemetry serves that
        # quantity and never adds the raw fill quantity (110) itself
        self.assertEqual(summary["positions"][0]["quantity"], 105.0)
        self.assertEqual(algo.published_ledger_book()["positions"][0]["quantity"], 105.0)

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
        # the forced liquidation has no fill event: only the book carries it, and the served rows follow it
        summary = self.compare(algo, "forced liquidation")
        self.assertEqual(summary["positions"], [])
        self.assertEqual(summary["position_count"], 0)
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
        first = self.algo("held.json")
        first._binding_lineage, first._performance_binding_id = ["old"], "old"
        first._default_persona_binding_id = "old"
        self.reconcile(first, 10, 110.0)
        self.feed(binding="old")
        before = first.published_ledger_book()
        held = self.store.project_event({**heartbeat(before, n=1, binding="old", at="2026-12-12T00:59:00Z"),
                                         **self.base})
        self.assertEqual((held["binding_id"], held["position_count"]), ("old", 1))
        fills = [r for r in self.recorded if r["event_type"] == "paper_fill_simulated"]
        successor = PaperExecutionAlgorithm(state_path=Path(self._tmp.name) / "held.json")
        self.assertTrue(successor.BindPerformanceAccount(
            self.bindings[-1], self.bindings, history={"complete": True, "initial_cash": 1_000_000.0, "events": fills}),
            successor.performance_ledger()["state_binding_error"])
        after = successor.published_ledger_book()
        self.assertEqual(after["binding_lineage"], ["old", "new"])
        self.assertEqual(after["positions"], before["positions"])
        self.assertGreater(after["ledger_revision"], before["ledger_revision"])
        self.assertEqual(after["turnover_by_session"], before["turnover_by_session"])
        self.store.project_event({**heartbeat(after, n=2, binding="new", at="2026-12-12T01:00:00Z"), **self.base})
        summary = next(iter(self.store._summaries.values()))
        self.assertEqual(summary["binding_id"], "new")
        self.assertEqual(summary["ledger_book"]["binding_id"], "new")
        self.assertEqual(summary["ledger_book"]["account_facts"]["positions"], after["positions"])
        # served: the same row through the replacement, the fill counted once, the cash the book's
        self.assertEqual([(r["instrument_id"], r["quantity"], r["average_price"], r["costs"])
                          for r in summary["positions"]],
                         [(r["instrument_id"], r["quantity"], r["average_entry_price"], round(r["costs"], 6))
                          for r in before["positions"]])
        self.assertEqual((summary["executed_trade_count"], summary["ledger_cash"]), (1, after["cash"]))

    def test_ladder_evidence_persists_across_delta_and_rollover_and_is_stripped(self):
        from services.telemetry import pool_risk_snapshot as prs

        store_path = Path(self._tmp.name) / "ladder-summaries.json"
        store = RuntimeSummaryProjectionStore(str(store_path))
        pool_id = self.base["capital_pool_id"]
        policy = {
            "risk_policy_id": "rp-1",
            "risk_policy_version": "3.0",
            "risk_policy_digest": "3" * 64,
            "gross_limit": 0.10,
            "drawdown_risk_off": 0.05,
            "drawdown_warn": 0.025,
        }
        first_ev = {
            **heartbeat(
                facts(1, binding_lineage=("old",)),
                n=1,
                binding="old",
                at="2026-12-08T04:00:00Z",
                extra={"risk_policy_facts": policy},
            ),
            **self.base,
        }
        raw_first = store.project_event(first_ev)
        self.assertEqual(raw_first[prs.POLICY_RESOLVED_DAY_KEY], "2026-12-08")
        self.assertEqual(raw_first[prs.POLICY_OBSERVED_AT_KEY], "2026-12-08T04:00:00Z")
        self.assertEqual(raw_first[prs.LADDER_EVIDENCE_KEY][pool_id]["first_ladder_day"], "2026-12-08")
        served_first = store.get(self.base["runtime_id"], tenant_id=self.base["tenant_id"])
        self.assertNotIn(prs.LADDER_EVIDENCE_KEY, served_first)
        self.assertNotIn(prs.POLICY_RESOLVED_DAY_KEY, served_first)
        self.assertNotIn(prs.POLICY_OBSERVED_AT_KEY, served_first)

        # Second event writes a delta record; verify delta replay before full compaction.
        second_ev = {
            **heartbeat(
                facts(2, binding_lineage=("old",)),
                n=2,
                binding="old",
                at="2026-12-08T06:00:00Z",
                extra={"risk_policy_facts": {**policy, "drawdown_risk_off": None, "drawdown_warn": None}},
            ),
            **self.base,
        }
        store.project_event(second_ev)
        self.assertGreater(store._delta_persist_count, 0)
        store._close_delta_fd()
        delta_reloaded = RuntimeSummaryProjectionStore(str(store_path))
        raw_delta = delta_reloaded._summaries[key_of(delta_reloaded)]
        self.assertEqual(raw_delta[prs.LADDER_EVIDENCE_KEY][pool_id]["first_ladder_day"], "2026-12-08")
        self.assertEqual(raw_delta[prs.POLICY_RESOLVED_DAY_KEY], "2026-12-08")
        self.assertEqual(raw_delta[prs.POLICY_OBSERVED_AT_KEY], "2026-12-08T06:00:00Z")

        store.close()
        reloaded = RuntimeSummaryProjectionStore(str(store_path))

        # Forward rollover clears POLICY_KEY, POLICY_RESOLVED_DAY_KEY, and POLICY_OBSERVED_AT_KEY
        # while preserving LADDER_EVIDENCE_KEY.
        roll_ev = {
            **heartbeat(
                facts(3, binding_lineage=("old", "new")),
                n=3,
                binding="new",
                at="2026-12-16T01:00:00Z",
            ),
            **self.base,
        }
        raw_after = reloaded.project_event(roll_ev)
        self.assertNotIn(prs.POLICY_KEY, raw_after)
        self.assertNotIn(prs.POLICY_RESOLVED_DAY_KEY, raw_after)
        self.assertNotIn(prs.POLICY_OBSERVED_AT_KEY, raw_after)
        self.assertEqual(raw_after[prs.LADDER_EVIDENCE_KEY][pool_id]["first_ladder_day"], "2026-12-08")
        self.assertEqual(raw_after[prs.LADDER_EVIDENCE_KEY][pool_id]["tracked_bindings"], ["new", "old"])
        self.assertTrue(prs.needs_ladder_history_backfill(
            {**raw_after, "paper_account_lineage_binding_ids": ["untracked-predecessor", "old", "new"]}
        ))

    def test_backfill_discards_stale_snapshot_when_same_binding_updates_during_read(self):
        """Codex R2 Finding 5: re-entrant same-binding project_event during read must not be overwritten."""
        from datetime import date
        from services.telemetry import pool_risk_snapshot as prs
        from services.telemetry import test_pool_risk_snapshot as tprs

        pool_id = "pool-reent"
        tenant_id = "tenant-dev"
        rt_id = "rt-reent"
        bid = "rtb-reent"
        ev_06z = tprs._ladder_event(
            "idle", rt_id, 0, date(2026, 12, 8), binding=bid, pool=pool_id, tenant=tenant_id,
            created="2026-12-08T06:00:00Z", event_id="reent-06z",
            version="3.0", digest="3" * 64, risk_off=0.05, warn=0.025,
        )
        ev_07z = tprs._ladder_event(
            "idle", rt_id, 1, date(2026, 12, 8), binding=bid, pool=pool_id, tenant=tenant_id,
            created="2026-12-08T07:00:00Z", event_id="reent-07z",
            version="3.0", digest="3" * 64, risk_off=None, warn=None,
        )
        store_path = Path(self._tmp.name) / "reent-b9495a9d.json"
        tprs._write_real_b9495a9d_summary(store_path, [ev_06z])

        store = RuntimeSummaryProjectionStore(str(store_path))
        binding_item = {
            "binding_id": bid,
            "tenant_id": tenant_id,
            "runtime_id": rt_id,
            "capital_pool_id": pool_id,
            "persona_id": "persona-reent",
            "deployment_mode": "paper",
            "deployment_stage": "paper",
            "status": "active",
            "metadata": {"tenant_id": tenant_id, "persona_id": "persona-reent"},
        }

        class _Store:
            def get_binding(self, binding_id: str):
                return binding_item if binding_id == bid else None

            def list_by_pool(self, requested_pool: str):
                return [binding_item] if requested_pool == pool_id else []

        class _ReentrantReader:
            def pool_risk_ladder_events(self, binding_ids, req_tenant, *, runtime_id, capital_pool_id, expected_event_bindings=None, **_order):
                store.project_event(dict(ev_07z))
                return {"complete": True, "events": [ev_06z]}

        stats = store.backfill_pool_risk_ladder_history(
            _ReentrantReader(),
            binding_store=_Store(),
            expected_event_inventory=lambda **_k: {"reent-06z": bid},
        )
        self.assertEqual(stats["verified"], 0)
        self.assertEqual(stats["updated"], 0)
        self.assertEqual(stats["incomplete"], 1)

        raw = next(iter(store._summaries.values()))
        self.assertEqual(raw[prs.POLICY_OBSERVED_AT_KEY], "2026-12-08T07:00:00Z")
        served = store.get(rt_id, tenant_id=tenant_id)
        rows = {r["as_of"]: r for r in served["pool_risk_snapshots"]}
        self.assertIsNone(rows["2026-12-08"]["drawdown_limit"])
        self.assertFalse(served["pool_drawdown_ladder_history"]["history_complete"])
        self.assertEqual(served["pool_drawdown_ladder_history"]["first_ladder_day"], "2026-12-08")

    def test_backfill_missing_reader_and_over_cap_fail_closed_and_rollover_clears_truncation_key(self):
        """Codex R4 Finding 2 & 5B: missing reader/over-cap fail closed; truncation key tracked and cleared."""
        from datetime import date
        from services.telemetry import pool_risk_snapshot as prs
        from services.telemetry import test_pool_risk_snapshot as tprs

        days = tprs._trading_days_from(date(2026, 12, 8), 20)
        pool_id = "pool-r4-lb"
        tenant_id = "tenant-dev"
        rt_id = "rt-3252fa75"
        bid = "rtb-paper-001"
        ev_d19 = tprs._ladder_event(
            "idle", rt_id, 19, days[19], effective_at="2026-12-08T01:00:00Z",
            created=f"{days[19].isoformat()}T06:00:00Z", event_id="r4lb-d19",
            pool=pool_id, tenant=tenant_id, binding=bid, version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=0,
        )

        # Missing reader (None) still fails closed on unverified pre-upgrade b9495a9d rows.
        p1 = Path(self._tmp.name) / "r4lb-noreader.json"
        tprs._write_real_b9495a9d_summary(p1, [ev_d19])
        s1 = RuntimeSummaryProjectionStore(str(p1))
        stats1 = s1.backfill_pool_risk_ladder_history(None)
        self.assertEqual(stats1["incomplete"], 1)
        self.assertEqual(stats1["updated"], 1)
        served1 = s1.get(rt_id, tenant_id=tenant_id)
        self.assertFalse(served1["pool_drawdown_ladder_history"]["history_complete"])
        self.assertTrue(all(r["drawdown_limit"] is None for r in served1["pool_risk_snapshots"]))

        # Over-cap (65 retired bindings) skips inventory/reader and still fails closed.
        p2 = Path(self._tmp.name) / "r4lb-overcap.json"
        tprs._write_real_b9495a9d_summary(p2, [ev_d19])
        raw2 = json.loads(p2.read_text(encoding="utf-8"))
        for item in raw2.values():
            item["_retired_binding_ids"] = [f"ret-{i}" for i in range(65)]
        p2.write_text(json.dumps(raw2), encoding="utf-8")
        s2 = RuntimeSummaryProjectionStore(str(p2))
        called = []

        class _BoomReader:
            def pool_risk_ladder_events(self, *a, **k):
                called.append("reader")
                return {"complete": True, "events": []}

        stats2 = s2.backfill_pool_risk_ladder_history(
            _BoomReader(),
            expected_event_inventory=lambda **_k: called.append("inventory") or {},
        )
        self.assertEqual(called, [])
        self.assertEqual(stats2["incomplete"], 1)
        self.assertEqual(stats2["updated"], 1)
        served2 = s2.get(rt_id, tenant_id=tenant_id)
        self.assertFalse(served2["pool_drawdown_ladder_history"]["history_complete"])
        self.assertTrue(all(r["drawdown_limit"] is None for r in served2["pool_risk_snapshots"]))

        # POLICY_HISTORY_TRUNCATED_KEY is tracked in _pool_risk_backfill_state and cleared on rollover.
        p3 = Path(self._tmp.name) / "r4lb-trunc.json"
        s3 = RuntimeSummaryProjectionStore(str(p3))
        ev_d0 = tprs._ladder_event(
            "idle", rt_id, 0, days[0], effective_at="2026-12-08T01:00:00Z",
            created=f"{days[0].isoformat()}T06:00:00Z", event_id="r4lb-d0",
            pool=pool_id, tenant=tenant_id, binding=bid, version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=0,
        )
        s3.project_event(ev_d0)
        skey = next(iter(s3._summaries))
        s3._summaries[skey][prs.POLICY_HISTORY_TRUNCATED_KEY] = days[0].isoformat()
        state = s3._pool_risk_backfill_state(s3._summaries[skey])
        self.assertEqual(state[prs.POLICY_HISTORY_TRUNCATED_KEY], days[0].isoformat())
        roll_hb = {
            "event_id": "r4lb-roll",
            "event_type": "heartbeat",
            "created_at": f"{days[1].isoformat()}T01:00:00Z",
            "tenant_id": tenant_id,
            "runtime_id": rt_id,
            "binding_id": "rtb-paper-002",
            "capital_pool_id": pool_id,
            "deployment_stage": "paper",
            "execution_mode": "paper",
            "metrics": {},
            "metadata": {
                "runtime_binding_id": "rtb-paper-002",
                "runtime_binding_effective_at": f"{days[1].isoformat()}T01:00:00Z",
            },
        }
        rolled = s3.project_event(roll_hb)
        self.assertNotIn(prs.POLICY_HISTORY_TRUNCATED_KEY, rolled)

    def test_account_observed_at_key_persisted_tracked_and_cleared_on_rollover(self):
        """Codex R11 Finding 1: ACCOUNT_OBSERVED_AT_KEY matches ACCOUNT_KEY lifecycle; row _measurement_observed_at is stripped."""
        from datetime import date
        from services.telemetry import pool_risk_snapshot as prs
        from services.telemetry import test_pool_risk_snapshot as tprs

        days = [date(2026, 12, 8), date(2026, 12, 9)]
        pool_id = "pool-r11-accobs"
        tenant_id = "tenant-dev"
        rt_id = "rt-r11-accobs"
        bid = "rtb-paper-001"
        store_path = Path(self._tmp.name) / "r11-accobs.json"
        store = RuntimeSummaryProjectionStore(str(store_path))
        ev_07 = tprs._ladder_event(
            "idle", rt_id, 0, days[0], effective_at="2026-12-08T01:00:00Z",
            created=f"{days[0].isoformat()}T07:00:00Z", event_id="r11-acc-07",
            pool=pool_id, tenant=tenant_id, binding=bid, version="3.0", digest="3" * 64,
            risk_off=0.05, warn=0.025, fill_count=1,
        )
        ev_07["metadata"]["account_facts"]["cash"] = 98500.0
        ev_07["metadata"]["account_facts"]["realized_pnl"] = -1500.0
        raw = store.project_event(ev_07)
        self.assertEqual(raw[prs.ACCOUNT_OBSERVED_AT_KEY], f"{days[0].isoformat()}T07:00:00Z")
        self.assertEqual(set(raw[prs.ACCOUNT_KEY].keys()), {"initial_cash", "cash", "fill_count", "as_of"})
        skey = next(iter(store._summaries))
        state = store._pool_risk_backfill_state(store._summaries[skey])
        self.assertEqual(state[prs.ACCOUNT_OBSERVED_AT_KEY], f"{days[0].isoformat()}T07:00:00Z")
        served = store.get(rt_id, tenant_id=tenant_id)
        self.assertNotIn(prs.ACCOUNT_OBSERVED_AT_KEY, served)
        self.assertTrue(all("_measurement_observed_at" not in r for r in served["pool_risk_snapshots"]))

        roll_hb = {
            "event_id": "r11-acc-roll",
            "event_type": "heartbeat",
            "created_at": f"{days[1].isoformat()}T01:00:00Z",
            "tenant_id": tenant_id,
            "runtime_id": rt_id,
            "binding_id": "rtb-paper-002",
            "capital_pool_id": pool_id,
            "deployment_stage": "paper",
            "execution_mode": "paper",
            "metrics": {},
            "metadata": {
                "runtime_binding_id": "rtb-paper-002",
                "runtime_binding_effective_at": f"{days[1].isoformat()}T01:00:00Z",
            },
        }
        rolled = store.project_event(roll_hb)
        self.assertNotIn(prs.ACCOUNT_OBSERVED_AT_KEY, rolled)
        self.assertNotIn(prs.ACCOUNT_KEY, rolled)
        store.close()


if __name__ == "__main__":
    unittest.main()
