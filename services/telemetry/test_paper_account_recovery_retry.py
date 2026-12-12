"""A transient paper-account recovery failure is read again, with backoff."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from services.execution.lean_runtime.paper_runtime import paper_account_identity
from services.execution.lean_runtime import test_paper_runtime as paper_runtime_tests
from services.telemetry.ingest_svc import CanonicalFillHistoryReader
from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

TIMEOUT = {"complete": False, "reason": "paper_account_history_page_timeout"}
TRANSIENT = (
    "paper_account_durable_history_read_failed",
    "paper_account_durable_history_unavailable",
    "paper_account_history_deadline",
    "paper_account_history_page_timeout",
    "paper_account_history_owner_unavailable",
)
UNAVAILABLE_KEYS = ("positions_status", "positions_unavailable_reason",
                    "positions_unavailable_error_class", "_paper_account_recovery_error",
                    "_paper_account_recovery_error_class")
BOOK_FIELDS = ("positions", "position_count", "executed_trade_count", "total_trades",
               "ledger_fill_count", "ledger_cash", "ledger_cash_fill_count", "ledger_cash_as_of",
               "initial_cash", "last_fill", "_positions_by_symbol", "_cost_by_symbol",
               "_cost_applied_fill_count", "_paper_account_fill_watermark",
               "paper_account_lineage_binding_ids")


def carry_fixture():
    # Reached through the module so its test cases are not collected twice.
    return paper_runtime_tests.PaperAccountCarryTest


class PaperAccountRecoveryRetryTest(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        clock = patch("services.telemetry.runtime_summary.time.monotonic", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.bindings = carry_fixture().bindings()
        self.rows = [carry_fixture().fill("buy", "old", 1, 6, 100, 1)]
        self.rows[0]["metadata"].update(ledger_initial_cash=100000, fee=1, tax=0)
        self.owner = Mock()
        self.owner.get_binding.side_effect = self.get_binding
        self.owner.list_by_pool.side_effect = lambda _pool: self.bindings
        self.failure = None  # None means the durable read succeeds
        self.reads = []
        self.source = Mock()
        self.source.paper_account_snapshot.side_effect = self.snapshot
        self.reader = CanonicalFillHistoryReader(None, self.source)
        self.beats = 0

    def get_binding(self, bid):
        return next(b for b in self.bindings if b["binding_id"] == bid)

    def snapshot(self, *_):
        self.reads.append(self.now)
        if self.failure is not None:
            return dict(self.failure)
        return {"complete": True, "events": list(self.rows)}

    def store(self, path=None, reader=None):
        store = RuntimeSummaryProjectionStore(path)
        store.set_paper_account_history_source(self.owner, reader or self.reader)
        return store

    def heartbeat(self, binding="new", **metadata):
        self.beats += 1
        event = dict(self.rows[0], event_id=f"heartbeat-{self.beats}", event_type="heartbeat",
                     binding_id=binding, created_at="2026-12-02T10:10:00Z", metrics={"heartbeat": 1})
        event["metadata"] = {"paper_account": paper_account_identity(self.bindings[-1]), **metadata}
        return event

    def sell(self):
        fill = carry_fixture().fill("sell", "new", 2, -2, 110, 2)
        fill["metadata"].update(paper_account=paper_account_identity(self.bindings[-1]),
                                ledger_cash=99617, fee=2, tax=0)
        return fill

    def mark(self):
        event = self.heartbeat(
            valuation_method="fill_cash_ledger_mark_to_market",
            valuation_as_of="2026-12-02T10:05:00Z",
            mark_refs=[{
                "symbol": "2330.TW", "price": 120.0, "as_of": "2026-12-02T00:00:00Z",
                "observed_at": "2026-12-02T06:00:00Z",
                "source_ref": "source-ingest://snapshots/mss-test",
                "lineage": {"source_ids": ["tw-official:tw_price_daily:TWSE:2330:test"],
                            "connector_ids": ["tw-twse-tpex-official-market"]},
            }],
        )
        event.update(event_id="mark", event_type="pnl_snapshot", created_at="2026-12-02T10:11:00Z",
                     metrics={"portfolio_value": 100097.0, "pnl": 97.0, "drawdown_pct": 0.0,
                              "initial_cash": 100000.0})
        return event

    def assert_unavailable(self, summary, reason="paper_account_history_page_timeout"):
        self.assertEqual(summary["positions_status"], "unavailable")
        self.assertEqual(summary["positions_unavailable_reason"], reason)
        self.assertEqual(summary["positions"], [])
        self.assertIsNone(summary["position_count"])

    def never_failed_book(self, *, restarted):
        self.rows = self.rows[:1]
        self.failure = None
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.json"
            store = self.store(path)
            store.project_event(self.heartbeat())
            if restarted:
                store.close()
                store = self.store(path)
                store.project_event(self.heartbeat())
            sell = self.sell()
            self.rows.append(sell)
            store.project_event(sell)
            store.project_event(self.mark())
            summary = store.project_event(self.heartbeat())
            store.close()
        self.rows = self.rows[:1]
        return summary

    def run_outage(self, failed_retries, *, restarted):
        """Read times out; a fill and a mark arrive; a later retry succeeds."""
        expected = self.never_failed_book(restarted=restarted)
        self.assertEqual(expected["executed_trade_count"], 2)
        self.assertEqual(expected["positions"][0]["quantity"], 4)
        self.assertEqual(expected["positions"][0]["mark_price"], 120.0)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.json"
            if restarted:  # a healthy book is already on disk
                healthy = self.store(path)
                healthy.project_event(self.heartbeat())
                healthy.close()
            self.failure = TIMEOUT
            store = self.store(path)
            self.assert_unavailable(store.project_event(self.heartbeat()))
            sell = self.sell()
            self.rows.append(sell)
            self.assert_unavailable(store.project_event(sell))
            self.assert_unavailable(store.project_event(self.mark()))
            delay = 60
            for _ in range(failed_retries):
                self.now += delay
                self.assert_unavailable(store.project_event(self.heartbeat()))
                delay *= 2
            self.failure = None
            self.now += delay
            summary = store.project_event(self.heartbeat())
            for key in UNAVAILABLE_KEYS:
                self.assertNotIn(key, summary)
            for key in BOOK_FIELDS:
                self.assertEqual(summary.get(key), expected.get(key), key)
            # Redelivery of the fill that arrived during the outage adds nothing.
            for event in (sell, dict(sell, event_id="sell-redelivered")):
                again = store.project_event(event)
                for key in BOOK_FIELDS:
                    self.assertEqual(again.get(key), expected.get(key), key)
            store.close()

    def test_fill_during_outage_is_counted_once_after_retry(self):
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                self.run_outage(0, restarted=restarted)

    def test_fill_is_counted_once_when_first_retry_also_fails(self):
        for restarted in (False, True):
            with self.subTest(restarted=restarted):
                self.run_outage(2, restarted=restarted)

    def test_retry_triggered_by_a_fill_not_yet_in_history_counts_it_once(self):
        self.failure = TIMEOUT
        store = self.store()
        store.project_event(self.heartbeat())
        self.failure = None
        self.now += 60
        summary = store.project_event(self.sell())
        self.assertEqual(summary["executed_trade_count"], 2)
        self.assertEqual(summary["positions"][0]["quantity"], 4)
        self.assertNotIn("positions_status", summary)

    def test_failing_database_is_not_read_on_every_heartbeat(self):
        self.failure = TIMEOUT
        store = self.store()
        start = self.now
        while self.now < start + 3600:
            self.assert_unavailable(store.project_event(self.heartbeat()))
            self.now += 5
        self.assertEqual([at - start for at in self.reads], [0, 60, 180, 420, 900, 1800, 2700])

    def test_delay_is_measured_from_the_end_of_the_failed_read(self):
        def slow_failure(*_):
            self.reads.append(self.now)
            self.now += 30
            return dict(TIMEOUT)

        self.source.paper_account_snapshot.side_effect = slow_failure
        store = self.store()
        store.project_event(self.heartbeat())
        self.now += 59
        store.project_event(self.heartbeat())
        self.assertEqual(len(self.reads), 1)
        self.now += 1
        store.project_event(self.heartbeat())
        self.assertEqual(len(self.reads), 2)

    def test_each_transient_reason_is_read_again_after_a_minute(self):
        for reason in TRANSIENT:
            with self.subTest(reason=reason):
                reader = Mock(spec=["complete_paper_account_history"])
                reader.complete_paper_account_history.return_value = {"complete": False, "reason": reason}
                store = self.store(reader=reader)
                self.assert_unavailable(store.project_event(self.heartbeat()), reason)
                self.now += 59.9
                store.project_event(self.heartbeat())
                self.assertEqual(reader.complete_paper_account_history.call_count, 1)
                self.now += 0.1
                summary = store.project_event(self.heartbeat())
                self.assertEqual(reader.complete_paper_account_history.call_count, 2)
                self.assertEqual(summary["paper_account_lineage_binding_ids"], ["old", "new"])

    def test_other_reasons_keep_one_attempt_and_publish_no_lineage(self):
        for reason in ("paper_account_history_page_limit", "paper_account_history_byte_limit",
                       "paper_account_history_unreadable", "paper_account_history_identity_mismatch",
                       "paper_account_committed_fill_history_gap", None):
            with self.subTest(reason=reason):
                reader = Mock(spec=["complete_paper_account_history"])
                reader.complete_paper_account_history.return_value = {"complete": False, "reason": reason}
                store = self.store(reader=reader)
                for _ in range(3):
                    summary = store.project_event(self.heartbeat())
                    self.now += 3600
                self.assertEqual(reader.complete_paper_account_history.call_count, 1)
                self.assertEqual(summary["positions_status"], "unavailable")
                self.assertNotIn("paper_account_lineage_binding_ids", summary)

    def test_raising_reader_publishes_verified_lineage_and_retries(self):
        reader = Mock(spec=["complete_paper_account_history"])
        reader.complete_paper_account_history.side_effect = OSError("reset")
        store = self.store(reader=reader)
        summary = store.project_event(self.heartbeat())
        self.assert_unavailable(summary, "paper_account_history_owner_unavailable")
        self.assertEqual(summary["paper_account_lineage_binding_ids"], ["old", "new"])
        self.now += 60
        store.project_event(self.heartbeat())
        self.assertEqual(reader.complete_paper_account_history.call_count, 2)

    def test_binding_store_exception_is_retried_without_publishing_lineage(self):
        for method in ("get_binding", "list_by_pool"):
            for candidate in (True, False):
                with self.subTest(method=method, candidate=candidate):
                    call = getattr(self.owner, method)
                    working = call.side_effect
                    # Even an account-shaped message from the store is transient.
                    call.side_effect = ValueError("paper_account_binding_catalog_unreadable")
                    store = self.store()
                    metadata = {} if candidate else {"paper_account": None}
                    summary = store.project_event(self.heartbeat(**metadata))
                    self.assertNotIn("paper_account_lineage_binding_ids", summary)
                    self.assertEqual(summary.get("positions_status"),
                                     "unavailable" if candidate else None)
                    call.side_effect = working
                    self.now += 60
                    summary = store.project_event(self.heartbeat(**metadata))
                    self.assertNotIn("positions_status", summary)
                    self.assertEqual(summary["executed_trade_count"], 1)

    def test_success_clears_the_delay(self):
        self.failure = TIMEOUT
        store = self.store()
        for delay in (60, 120):
            store.project_event(self.heartbeat())
            self.now += delay
        self.failure = None
        store.project_event(self.heartbeat())
        self.assertEqual(store._paper_account_retries, {})
        for _ in range(3):
            self.now += 3600
            store.project_event(self.heartbeat())
        self.assertEqual(len(self.reads), 3)

    def test_new_binding_is_read_at_once_and_starts_its_own_delay(self):
        third = dict(self.bindings[-1], binding_id="third", metadata=dict(
            self.bindings[-1]["metadata"], replacement_parent_binding_id="new"))
        self.failure = TIMEOUT
        store = self.store()
        store.project_event(self.heartbeat())
        self.now += 60
        store.project_event(self.heartbeat())  # "new" now waits 120 s
        self.bindings[-1].update(status="retired", replacement_binding_id="third")
        self.bindings.append(third)
        event = self.heartbeat("third", runtime_binding_effective_at="2026-12-02T10:20:00Z")
        event["created_at"] = "2026-12-02T10:20:00Z"
        summary = store.project_event(event)
        self.assertEqual(len(self.reads), 3)
        self.assertEqual(summary["paper_account_lineage_binding_ids"], ["old", "new", "third"])
        self.now += 60
        self.failure = None
        summary = store.project_event(dict(self.heartbeat("third"), created_at="2026-12-02T10:21:00Z"))
        self.assertEqual(len(self.reads), 4)
        self.assertNotIn("positions_status", summary)

    def test_late_predecessor_events_do_not_reset_the_delay(self):
        self.failure = TIMEOUT
        store = self.store()
        store.project_event(self.heartbeat())
        for _ in range(5):
            self.now += 5
            store.project_event(self.heartbeat("old"))
            store.project_event(self.heartbeat("new"))
        self.assertEqual(len(self.reads), 1)

    def test_retry_that_contradicts_the_account_withdraws_the_lineage(self):
        def broken_catalog():
            self.bindings[-1]["metadata"] = {"tenant_id": "tenant-a", "replacement_kind": "forward"}

        def contradicting_history():
            self.failure = None
            self.rows = self.rows + self.rows  # duplicate event ids

        def foreign_identity():
            self.bindings[-1]["capital_pool_id"] = "foreign"

        for change in (broken_catalog, contradicting_history, foreign_identity):
            for candidate in (True, False):
                with self.subTest(change=change.__name__, candidate=candidate):
                    self.bindings = carry_fixture().bindings()
                    self.rows = self.rows[:1]
                    self.failure = TIMEOUT
                    store = self.store()
                    summary = store.project_event(self.heartbeat())
                    self.assertEqual(summary["paper_account_lineage_binding_ids"], ["old", "new"])
                    event = self.heartbeat()
                    if not candidate:
                        event["metadata"] = {}
                    change()
                    self.now += 60
                    summary = store.project_event(event)
                    self.assertNotIn("paper_account_lineage_binding_ids", summary)
                    self.assertEqual(summary["positions_status"], "unavailable")
                    reads = len(self.reads)
                    self.now += 3600
                    store.project_event(self.heartbeat())
                    self.assertEqual(len(self.reads), reads)

    def test_restart_timeout_keeps_lineage_and_account_series(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.json"
            store = self.store(path)
            store.project_event(self.heartbeat())
            before = store.project_event(self.heartbeat(performance_telemetry={
                "status": "marks_unavailable", "attempted_at": "2026-12-02T10:10:00Z"}))
            self.assertTrue(before["quarter_equity_observations"])
            store.close()
            self.failure = TIMEOUT
            restarted = self.store(path)
            summary = restarted.project_event(self.heartbeat())
            self.assert_unavailable(summary)
            self.assertEqual(summary["paper_account_lineage_binding_ids"], ["old", "new"])
            self.assertEqual(summary["quarter_equity_observations"],
                             before["quarter_equity_observations"])
            self.assertNotIn("_paper_account_verified_lineage", summary)
            restarted.close()


if __name__ == "__main__":
    unittest.main()
