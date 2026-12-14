"""Test suite for signal_consumer fixes (P3-001)"""
import unittest
from unittest.mock import MagicMock, patch
from datetime import datetime, timedelta, timezone
import logging

logging.basicConfig(level=logging.ERROR)

from services.execution.lean_runtime.signal_consumer import SignalConsumer


class TestSignalProcessingOrder(unittest.TestCase):
    """Test that signals are only marked processed after successful execution"""

    def setUp(self):
        self.store = MagicMock()
        self.store.is_processed.return_value = False
        self.consumer = SignalConsumer(store_client=self.store)
        self.mock_algo = MagicMock()

    def test_signal_not_processed_on_execution_error(self):
        """Signal should NOT be marked processed if execution fails"""
        signal = {
            "signal_id": "test-sig-1",
            "version": "1.0",
            "strategy_id": "test",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "symbol": "AAPL.US",
            "action": "BUY",
            "direction": "LONG",
            "quantity": 0.5,
            "quantity_type": "PERCENT_PORTFOLIO",
        }
        
        # Simulate execution error
        with patch('services.execution.lean_runtime.signal_consumer.execute') as mock_execute:
            mock_execute.side_effect = Exception("Broker error")
            self.consumer._execute_one(signal, self.mock_algo)
        
        # Signal should NOT be in processed set after error
        self.assertNotIn("test-sig-1", self.consumer._processed_signal_ids)

    def test_signal_processed_on_success(self):
        """Signal should be marked processed after successful execution"""
        signal = {
            "signal_id": "test-sig-2",
            "version": "1.0",
            "strategy_id": "test",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "symbol": "AAPL.US",
            "action": "BUY",
            "direction": "LONG",
            "quantity": 0.5,
            "quantity_type": "PERCENT_PORTFOLIO",
        }
        
        # Successful execution
        with patch('services.execution.lean_runtime.signal_consumer.execute') as mock_execute:
            self.consumer._execute_one(signal, self.mock_algo)
        
        # Signal should be in processed set after success
        self.assertIn("test-sig-2", self.consumer._processed_signal_ids)

    def test_dry_run_signal_processed(self):
        """Dry-run signals (algo=None) should still be marked processed"""
        signal = {
            "signal_id": "test-dry-1",
            "version": "1.0",
            "strategy_id": "test",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "symbol": "AAPL.US",
            "action": "BUY",
            "direction": "LONG",
            "quantity": 0.5,
            "quantity_type": "PERCENT_PORTFOLIO",
        }
        
        self.consumer._execute_one(signal, algo=None)
        
        # Dry-run signal should still be marked processed
        self.assertIn("test-dry-1", self.consumer._processed_signal_ids)

    def test_nonfinite_signal_is_rejected_before_recording_or_execution(self):
        signal = {
            "signal_id": "test-nonfinite-1",
            "version": "1.0",
            "strategy_id": "test",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "symbol": "AAPL.US",
            "action": "BUY",
            "direction": "LONG",
            "quantity": float("nan"),
            "quantity_type": "SHARES",
        }
        self.store.get_pending.return_value = [signal]

        with patch("services.execution.lean_runtime.signal_consumer.execute") as mock_execute:
            self.consumer.drain(algo=self.mock_algo)

        mock_execute.assert_not_called()
        self.mock_algo.RecordSignalProcessed.assert_not_called()
        self.store.mark_processed.assert_not_called()
        self.assertNotIn("test-nonfinite-1", self.consumer._processed_signal_ids)

    def test_nested_nonfinite_metadata_is_rejected_as_non_json(self):
        signal = {
            "signal_id": "test-nonfinite-metadata",
            "version": "1.0",
            "strategy_id": "test",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "symbol": "AAPL.US",
            "action": "BUY",
            "direction": "LONG",
            "quantity": 1.0,
            "quantity_type": "SHARES",
            "metadata": {"market_data": {"close": float("inf")}},
        }
        self.store.get_pending.return_value = [signal]

        with patch("services.execution.lean_runtime.signal_consumer.execute") as mock_execute:
            self.consumer.drain(algo=self.mock_algo)

        mock_execute.assert_not_called()
        self.mock_algo.RecordSignalProcessed.assert_not_called()


class TestStalenessCheck(unittest.TestCase):
    """Test that staleness check handles timezone correctly"""

    def setUp(self):
        self.store = MagicMock()
        self.consumer = SignalConsumer(store_client=self.store)

    def test_stale_check_with_naive_algo_time(self):
        """Stale check should work with naive algo.Time (LEAN exchange time)"""
        now_naive = datetime(2026, 4, 6, 12, 0, 0)  # naive
        mock_algo = MagicMock()
        mock_algo.Time = now_naive
        
        # Signal from 12 hours ago (not stale)
        ts_12h_ago = (now_naive - timedelta(hours=12)).isoformat()
        signal = {
            "signal_id": "test-fresh",
            "version": "1.0",
            "strategy_id": "test",
            "timestamp": ts_12h_ago,
            "symbol": "AAPL.US",
            "action": "BUY",
            "direction": "LONG",
            "quantity": 0.5,
            "quantity_type": "PERCENT_PORTFOLIO",
        }
        
        is_stale = self.consumer._is_stale(signal, mock_algo)
        self.assertFalse(is_stale, "Fresh signal should not be stale")

    def test_stale_check_with_old_signal(self):
        """Stale check should reject signals >24h old"""
        now = datetime.now(timezone.utc)
        mock_algo = MagicMock()
        mock_algo.Time = now.replace(tzinfo=None)  # naive
        
        # Signal from 30 hours ago (definitely stale)
        ts_stale = (now - timedelta(hours=30)).isoformat()
        signal = {
            "signal_id": "test-stale",
            "version": "1.0",
            "strategy_id": "test",
            "timestamp": ts_stale,
            "symbol": "AAPL.US",
            "action": "BUY",
            "direction": "LONG",
            "quantity": 0.5,
            "quantity_type": "PERCENT_PORTFOLIO",
        }
        
        is_stale = self.consumer._is_stale(signal, mock_algo)
        self.assertTrue(is_stale, "Signal >24h old should be stale")

    def test_drain_records_stale_signal_noop_feedback(self):
        """Draining a stale signal should emit no-order feedback and mark it processed."""
        now = datetime.now(timezone.utc)
        stale_signal = {
            "signal_id": "test-stale-feedback",
            "version": "1.0",
            "strategy_id": "test",
            "timestamp": (now - timedelta(hours=30)).isoformat(),
            "symbol": "AAPL.US",
            "action": "BUY",
            "direction": "LONG",
            "quantity": 0.5,
            "quantity_type": "PERCENT_PORTFOLIO",
            "metadata": {
                "alpha_source": "unit_stale_filter",
                "market_data": {"close": 150.0},
            },
        }
        self.store.get_pending.return_value = [stale_signal]
        algo = _NoopRecordingAlgo(now.replace(tzinfo=None))

        self.consumer.drain(algo=algo)

        self.assertIn("test-stale-feedback", self.consumer._processed_signal_ids)
        self.assertEqual(len(algo.signal_noops), 1)
        noop = algo.signal_noops[0]
        self.assertEqual(noop["symbol"], "AAPL.US")
        self.assertEqual(noop["noop_reason"], "stale_signal")
        self.assertEqual(noop["requested_quantity"], 0.5)
        self.assertEqual(noop["computed_quantity"], 0.0)
        self.assertEqual(noop["price"], 150.0)
        self.assertEqual(noop["broker_submission_status"], "not_submitted_signal_filtered")
        self.assertFalse(noop["submitted_to_broker"])
        self.assertEqual(noop["metadata"]["filter_reason"], "stale_signal")
        self.assertEqual(noop["metadata"]["alpha_source"], "unit_stale_filter")

    def test_stale_check_with_future_signal_anomaly(self):
        """Stale check should reject signals >1h in future (anomaly)"""
        now = datetime(2026, 4, 6, 12, 0, 0)
        mock_algo = MagicMock()
        mock_algo.Time = now
        
        # Signal from 2 hours in future (anomaly)
        ts_future = (now + timedelta(hours=2)).isoformat()
        signal = {
            "signal_id": "test-future",
            "version": "1.0",
            "strategy_id": "test",
            "timestamp": ts_future,
            "symbol": "AAPL.US",
            "action": "BUY",
            "direction": "LONG",
            "quantity": 0.5,
            "quantity_type": "PERCENT_PORTFOLIO",
        }
        
        is_stale = self.consumer._is_stale(signal, mock_algo)
        self.assertTrue(is_stale, "Signal >1h in future should be rejected as anomaly")

    def test_stale_check_with_unparseable_timestamp_is_not_filtered(self):
        """Unparseable timestamps should not be misclassified as stale."""
        signal = {
            "signal_id": "test-bad-ts",
            "version": "1.0",
            "strategy_id": "test",
            "timestamp": "not-a-timestamp",
            "symbol": "AAPL.US",
            "action": "BUY",
            "direction": "LONG",
            "quantity": 0.5,
            "quantity_type": "PERCENT_PORTFOLIO",
        }

        is_stale = self.consumer._is_stale(signal, algo=None)

        self.assertFalse(is_stale, "Unparseable timestamp should not be stale-filtered")

    def test_stale_check_without_algo(self):
        """Stale check should work with current UTC time if algo not provided"""
        now = datetime.now(timezone.utc)
        
        # Signal from 12 hours ago (not stale)
        ts_12h_ago = (now - timedelta(hours=12)).isoformat()
        signal = {
            "signal_id": "test-no-algo",
            "version": "1.0",
            "strategy_id": "test",
            "timestamp": ts_12h_ago,
            "symbol": "AAPL.US",
            "action": "BUY",
            "direction": "LONG",
            "quantity": 0.5,
            "quantity_type": "PERCENT_PORTFOLIO",
        }
        
        is_stale = self.consumer._is_stale(signal, algo=None)
        self.assertFalse(is_stale, "Fresh signal should not be stale")


class TestImportPaths(unittest.TestCase):
    """Test that import paths work correctly with lean_runtime directory"""

    def test_imports_work(self):
        """All critical imports should work from lean_runtime package"""
        from services.execution.lean_runtime.signal_consumer import SignalConsumer
        from services.execution.lean_runtime.executor import execute
        from services.execution.lean_runtime.symbol_parser import SymbolParseError

        self.assertIsNotNone(SignalConsumer)
        self.assertIsNotNone(execute)
        self.assertIsNotNone(SymbolParseError)


class _NoopRecordingAlgo:
    def __init__(self, now: datetime) -> None:
        self.Time = now
        self.signal_noops: list[dict] = []
        self.taiwan_orders: list[dict] = []

    def RecordSignalNoop(  # noqa: N802
        self,
        symbol,
        *,
        signal_id,
        noop_reason,
        requested_quantity,
        computed_quantity,
        quantity_type,
        order_type,
        broker_submission_status,
        submitted_to_broker,
        price=None,
        metadata=None,
    ):
        payload = {
            "symbol": symbol,
            "signal_id": signal_id,
            "noop_reason": noop_reason,
            "requested_quantity": requested_quantity,
            "computed_quantity": computed_quantity,
            "quantity_type": quantity_type,
            "order_type": order_type,
            "broker_submission_status": broker_submission_status,
            "submitted_to_broker": submitted_to_broker,
            "metadata": dict(metadata or {}),
        }
        if price is not None:
            payload["price"] = price
        self.signal_noops.append(payload)

    def SubmitTaiwanBrokerOrder(  # noqa: N802
        self, symbol, *, signal_id, side, quantity, quantity_type, action,
        order_type="MARKET", limit_price=None,
    ):
        self.taiwan_orders.append({
            "symbol": symbol, "signal_id": signal_id, "side": side,
            "quantity": quantity, "quantity_type": quantity_type,
            "action": action, "order_type": order_type, "limit_price": limit_price,
        })


def _make_signal(signal_id: str, binding_id: str | None = None) -> dict:
    sig = {
        "signal_id": signal_id,
        "version": "1.0",
        "strategy_id": "test",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "symbol": "AAPL.US",
        "action": "BUY",
        "direction": "LONG",
        "quantity": 0.5,
        "quantity_type": "PERCENT_PORTFOLIO",
    }
    if binding_id is not None:
        sig["binding_id"] = binding_id
    return sig


class TestBindingIsolation(unittest.TestCase):
    """Defense-in-depth: SignalConsumer with binding_id discards misrouted signals."""

    def _consumer(self, binding_id=None):
        store = MagicMock()
        store.is_processed.return_value = False
        return SignalConsumer(store_client=store, binding_id=binding_id)

    # --- _is_wrong_binding unit tests ---

    def test_no_consumer_binding_passes_all(self):
        """Consumer without binding_id never discards on binding field."""
        c = self._consumer(binding_id=None)
        self.assertFalse(c._is_wrong_binding(_make_signal("s1", binding_id="b-other")))

    def test_matching_binding_passes(self):
        c = self._consumer(binding_id="b-001")
        self.assertFalse(c._is_wrong_binding(_make_signal("s1", binding_id="b-001")))

    def test_mismatched_binding_discards(self):
        c = self._consumer(binding_id="b-001")
        self.assertTrue(c._is_wrong_binding(_make_signal("s1", binding_id="b-002")))

    def test_signal_without_binding_field_fails_closed(self):
        """Signals without a binding_id field are rejected in governed paper mode."""
        c = self._consumer(binding_id="b-001")
        self.assertTrue(c._is_wrong_binding(_make_signal("s1", binding_id=None)))

    def test_empty_string_binding_field_fails_closed(self):
        c = self._consumer(binding_id="b-001")
        sig = _make_signal("s1")
        sig["binding_id"] = ""
        self.assertTrue(c._is_wrong_binding(sig))

    def _mock_algo(self):
        algo = MagicMock()
        # Give algo a real datetime so _is_stale() doesn't blow up on type comparison.
        algo.Time = datetime.now(timezone.utc).replace(tzinfo=None)
        return algo

    # --- drain integration: binding filter applied end-to-end ---

    def test_drain_records_symbol_parse_error_noop_feedback(self):
        """Execution errors should not leave signals invisible or unprocessed."""
        now = datetime.now(timezone.utc).replace(microsecond=0)
        bad_symbol_signal = _make_signal("s-symbol-parse-error", binding_id="b-default")
        bad_symbol_signal["symbol"] = "BADSYM.XYZ"
        bad_symbol_signal["metadata"] = {
            "alpha_source": "unit_symbol_parse_error",
            "market_data": {"close": 930.0},
        }
        store = MagicMock()
        store.get_pending.return_value = [bad_symbol_signal]
        c = SignalConsumer(store_client=store)
        algo = _NoopRecordingAlgo(now.replace(tzinfo=None))

        c.drain(algo=algo)

        self.assertEqual(c._processed_signal_ids, {"s-symbol-parse-error"})
        self.assertEqual(len(algo.signal_noops), 1)
        noop = algo.signal_noops[0]
        self.assertEqual(noop["symbol"], "BADSYM.XYZ")
        self.assertEqual(noop["noop_reason"], "symbol_parse_error")
        self.assertEqual(noop["requested_quantity"], 0.5)
        self.assertEqual(noop["computed_quantity"], 0.0)
        self.assertEqual(noop["price"], 930.0)
        self.assertEqual(noop["broker_submission_status"], "not_submitted_signal_filtered")
        self.assertFalse(noop["submitted_to_broker"])
        self.assertEqual(noop["metadata"]["filter_reason"], "symbol_parse_error")
        self.assertEqual(noop["metadata"]["execution_error_type"], "ExecutionError")
        self.assertEqual(noop["metadata"]["execution_error_stage"], "execute_signal")
        self.assertEqual(noop["metadata"]["execution_error_symbol"], "BADSYM.XYZ")
        self.assertIn("Unknown market code 'XYZ'", noop["metadata"]["execution_error_message"])
        self.assertEqual(noop["metadata"]["alpha_source"], "unit_symbol_parse_error")

    def test_drain_routes_taiwan_to_broker(self):
        """Taiwan-venue signals route to the Shioaji broker boundary, not LEAN."""
        now = datetime.now(timezone.utc).replace(microsecond=0)
        tw_signal = _make_signal("s-tw-route", binding_id="b-default")
        tw_signal["symbol"] = "2330.TW"
        tw_signal["action"] = "SELL"
        tw_signal["direction"] = "SHORT"
        tw_signal["metadata"] = {"alpha_source": "unit_tw_route"}
        store = MagicMock()
        store.get_pending.return_value = [tw_signal]
        c = SignalConsumer(store_client=store)
        algo = _NoopRecordingAlgo(now.replace(tzinfo=None))

        c.drain(algo=algo)

        self.assertEqual(c._processed_signal_ids, {"s-tw-route"})
        self.assertEqual(len(algo.taiwan_orders), 1)
        self.assertEqual(len(algo.signal_noops), 0)
        order = algo.taiwan_orders[0]
        self.assertEqual(order["symbol"], "2330.TW")
        self.assertEqual(order["side"], "sell")
        self.assertEqual(order["signal_id"], "s-tw-route")
        self.assertEqual(order["action"], "SELL")

    def test_drain_records_unsupported_action_direction_noop_feedback(self):
        """Unsupported action/direction combinations should be classified for recovery."""
        now = datetime.now(timezone.utc).replace(microsecond=0)
        bad_combo_signal = _make_signal("s-unsupported-combo", binding_id="b-default")
        bad_combo_signal["action"] = "BUY"
        bad_combo_signal["direction"] = "SHORT"
        bad_combo_signal["metadata"] = {
            "alpha_source": "unit_invalid_combo",
            "market_data": {"close": 101.0},
        }
        store = MagicMock()
        store.get_pending.return_value = [bad_combo_signal]
        c = SignalConsumer(store_client=store)
        algo = _NoopRecordingAlgo(now.replace(tzinfo=None))

        c.drain(algo=algo)

        self.assertEqual(c._processed_signal_ids, {"s-unsupported-combo"})
        self.assertEqual(len(algo.signal_noops), 1)
        noop = algo.signal_noops[0]
        self.assertEqual(noop["symbol"], "AAPL.US")
        self.assertEqual(noop["noop_reason"], "unsupported_action_direction")
        self.assertEqual(noop["requested_quantity"], 0.5)
        self.assertEqual(noop["computed_quantity"], 0.0)
        self.assertEqual(noop["price"], 101.0)
        self.assertEqual(noop["broker_submission_status"], "not_submitted_signal_filtered")
        self.assertFalse(noop["submitted_to_broker"])
        self.assertEqual(noop["metadata"]["filter_reason"], "unsupported_action_direction")
        self.assertEqual(noop["metadata"]["execution_error_type"], "ExecutionError")
        self.assertEqual(noop["metadata"]["execution_error_stage"], "execute_signal")
        self.assertEqual(noop["metadata"]["execution_error_symbol"], "AAPL.US")
        self.assertIn("action=BUY direction=SHORT", noop["metadata"]["execution_error_message"])
        self.assertEqual(noop["metadata"]["signal_action"], "BUY")
        self.assertEqual(noop["metadata"]["signal_direction"], "SHORT")
        self.assertEqual(noop["metadata"]["alpha_source"], "unit_invalid_combo")

    def test_drain_records_conflict_loser_noop_feedback(self):
        """Same-symbol conflict losers are terminal no-order outcomes."""
        now = datetime.now(timezone.utc).replace(microsecond=0)
        loser = _make_signal("s-conflict-loser", binding_id="b-default")
        loser["timestamp"] = (now - timedelta(minutes=2)).isoformat()
        loser["metadata"] = {"alpha_source": "unit_conflict_loser", "market_data": {"close": 153.0}}
        winner = _make_signal("s-conflict-winner", binding_id="b-default")
        winner["timestamp"] = now.isoformat()
        winner["metadata"] = {"alpha_source": "unit_conflict_winner", "market_data": {"close": 153.0}}
        store = MagicMock()
        store.get_pending.return_value = [loser, winner]
        c = SignalConsumer(store_client=store)
        algo = _NoopRecordingAlgo(now.replace(tzinfo=None))
        with patch("services.execution.lean_runtime.signal_consumer.execute") as mock_exec:
            c.drain(algo=algo)
        mock_exec.assert_called_once_with(winner, algo)
        self.assertEqual(c._processed_signal_ids, {"s-conflict-loser", "s-conflict-winner"})
        self.assertEqual(len(algo.signal_noops), 1)
        noop = algo.signal_noops[0]
        self.assertEqual(noop["symbol"], "AAPL.US")
        self.assertEqual(noop["noop_reason"], "signal_conflict_loser")
        self.assertEqual(noop["requested_quantity"], 0.5)
        self.assertEqual(noop["computed_quantity"], 0.0)
        self.assertEqual(noop["price"], 153.0)
        self.assertEqual(noop["broker_submission_status"], "not_submitted_signal_filtered")
        self.assertFalse(noop["submitted_to_broker"])
        self.assertEqual(noop["metadata"]["filter_reason"], "signal_conflict_loser")
        self.assertEqual(noop["metadata"]["conflict_loser_signal_id"], "s-conflict-loser")
        self.assertEqual(noop["metadata"]["conflict_winner_signal_id"], "s-conflict-winner")
        self.assertEqual(noop["metadata"]["conflict_symbol"], "AAPL.US")
        self.assertEqual(
            noop["metadata"]["conflict_resolution_rule"],
            "last_write_wins_timestamp_then_confidence",
        )

    def test_drain_records_duplicate_signal_noop_feedback(self):
        """Duplicate signal IDs are idempotent and still emit terminal no-order feedback."""
        duplicate_signal = _make_signal("s-duplicate", binding_id="b-default")
        duplicate_signal["metadata"] = {"alpha_source": "unit_duplicate_filter", "market_data": {"close": 152.0}}
        store = MagicMock()
        store.get_pending.return_value = [duplicate_signal]
        c = SignalConsumer(store_client=store)
        c._processed_signal_ids.add("s-duplicate")
        algo = _NoopRecordingAlgo(datetime.now(timezone.utc).replace(tzinfo=None))
        with patch("services.execution.lean_runtime.signal_consumer.execute") as mock_exec:
            c.drain(algo=algo)
        mock_exec.assert_not_called()
        self.assertEqual(c._processed_signal_ids, {"s-duplicate"})
        self.assertEqual(len(algo.signal_noops), 1)
        noop = algo.signal_noops[0]
        self.assertEqual(noop["symbol"], "AAPL.US")
        self.assertEqual(noop["noop_reason"], "duplicate_signal_id")
        self.assertEqual(noop["requested_quantity"], 0.5)
        self.assertEqual(noop["computed_quantity"], 0.0)
        self.assertEqual(noop["price"], 152.0)
        self.assertEqual(noop["broker_submission_status"], "not_submitted_signal_filtered")
        self.assertFalse(noop["submitted_to_broker"])
        self.assertEqual(noop["metadata"]["filter_reason"], "duplicate_signal_id")
        self.assertEqual(noop["metadata"]["duplicate_signal_id"], "s-duplicate")
        self.assertTrue(noop["metadata"]["idempotent_replay"])
        self.assertEqual(noop["metadata"]["alpha_source"], "unit_duplicate_filter")

    def test_drain_records_wrong_binding_noop_feedback(self):
        """Signals for a different binding emit terminal no-order feedback."""
        wrong_binding_signal = _make_signal("s-wrong", binding_id="b-other")
        wrong_binding_signal["metadata"] = {"alpha_source": "unit_binding_filter", "market_data": {"close": 151.0}}
        store = MagicMock()
        store.get_pending.return_value = [wrong_binding_signal]
        c = SignalConsumer(store_client=store, binding_id="b-mine")
        algo = _NoopRecordingAlgo(datetime.now(timezone.utc).replace(tzinfo=None))
        with patch("services.execution.lean_runtime.signal_consumer.execute") as mock_exec:
            c.drain(algo=algo)
        mock_exec.assert_not_called()
        self.assertEqual(len(algo.signal_noops), 1)
        noop = algo.signal_noops[0]
        self.assertEqual(noop["symbol"], "AAPL.US")
        self.assertEqual(noop["noop_reason"], "binding_mismatch")
        self.assertEqual(noop["requested_quantity"], 0.5)
        self.assertEqual(noop["computed_quantity"], 0.0)
        self.assertEqual(noop["price"], 151.0)
        self.assertEqual(noop["broker_submission_status"], "not_submitted_signal_filtered")
        self.assertFalse(noop["submitted_to_broker"])
        self.assertEqual(noop["metadata"]["filter_reason"], "binding_mismatch")
        self.assertEqual(noop["metadata"]["expected_binding_id"], "b-mine")
        self.assertEqual(noop["metadata"]["signal_binding_id"], "b-other")
        self.assertEqual(noop["metadata"]["alpha_source"], "unit_binding_filter")

    def test_drain_executes_matching_binding_signal(self):
        """Signals for the consumer's binding are executed normally."""
        right_signal = _make_signal("s-right", binding_id="b-mine")
        store = MagicMock()
        store.get_pending.return_value = [right_signal]
        c = SignalConsumer(store_client=store, binding_id="b-mine")
        with patch("services.execution.lean_runtime.signal_consumer.execute") as mock_exec:
            c.drain(algo=self._mock_algo())
        mock_exec.assert_called_once()
        self.assertIn("s-right", c._processed_signal_ids)

    def test_drain_discards_unrouted_signal_regardless_of_consumer_binding(self):
        """Signals without binding_id are rejected in governed paper mode."""
        unrouted = _make_signal("s-legacy")  # no binding_id field
        store = MagicMock()
        store.get_pending.return_value = [unrouted]
        c = SignalConsumer(store_client=store, binding_id="b-mine")
        with patch("services.execution.lean_runtime.signal_consumer.execute") as mock_exec:
            c.drain(algo=self._mock_algo())
        mock_exec.assert_not_called()


class TestPendingSignalStoreQueueKey(unittest.TestCase):
    """binding_queue_key() and build_pending_signal_store() auto-derive behaviour."""

    def test_binding_queue_key_format(self):
        from services.execution.lean_runtime.pending_signal_store import binding_queue_key
        self.assertEqual(binding_queue_key("b-001"), "pantheon:signals:pending:b-001")

    def test_binding_queue_key_prefix_constant(self):
        from services.execution.lean_runtime.pending_signal_store import BINDING_QUEUE_KEY_PREFIX
        self.assertEqual(BINDING_QUEUE_KEY_PREFIX, "pantheon:signals:pending")

    def test_build_returns_memory_store_for_empty_url(self):
        """Empty URL → InMemoryPendingSignalStore regardless of queue_key."""
        import os
        from unittest.mock import patch
        from services.execution.lean_runtime.pending_signal_store import (
            build_pending_signal_store, InMemoryPendingSignalStore,
        )
        with patch.dict(os.environ, {}, clear=False):
            store = build_pending_signal_store("")
        self.assertIsInstance(store, InMemoryPendingSignalStore)

    def _make_redis_store(self, url, **kwargs):
        """Build a RedisPendingSignalStore with a mocked redis module."""
        import os
        import sys
        from unittest.mock import patch
        from services.execution.lean_runtime.pending_signal_store import build_pending_signal_store

        mock_redis_module = MagicMock()
        mock_redis_module.Redis.from_url.return_value = MagicMock()
        with patch.dict(sys.modules, {"redis": mock_redis_module}):
            return build_pending_signal_store(url, **kwargs)

    def test_execution_proof_reads_only_the_destination_fence(self):
        from services.execution.lean_runtime.pending_signal_store import binding_queue_key

        dest, old = [self._make_redis_store("redis://localhost", queue_key=binding_queue_key(bid))
                     for bid in ("new", "old")]
        sid = "retired-release"
        key = dest._execution_key(sid)
        records = {key: b"completed:worker:42"}
        for store in (dest, old):
            store._client.get.side_effect = records.get
        self.assertIs(dest.is_execution_completed(sid), True)
        self.assertIs(old.is_execution_completed(sid), False)
        self.assertIs(dest.is_execution_completed("other"), False)
        for value in (None, "started:worker:42", "completed:", "completed", "failed:42", "1"):
            records[key] = value
            self.assertIs(dest.is_execution_completed(sid), False)
        for store in (dest, old):
            self.assertEqual({call[0] for call in store._client.mock_calls}, {"get"})

    def test_completed_execution_survives_processed_cache_expiry(self):
        from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore

        store = InMemoryPendingSignalStore([_make_signal("released")])
        [signal] = store.get_pending()
        store.mark_processed("filtered")
        self.assertFalse(store.is_execution_completed("filtered"))
        fence = store.begin_execution(signal)
        self.assertFalse(store.is_execution_completed("released"))
        self.assertTrue(store.complete_execution("released", fence.token))
        store._processed.clear()
        self.assertFalse(store.is_processed("released"))
        self.assertIs(store.is_execution_completed("released"), True)

    def test_build_auto_derives_from_binding_env(self):
        """When PANTHEON_RUNTIME_BINDING_ID is set and queue_key is default, derive scoped key."""
        import os
        from unittest.mock import patch
        from services.execution.lean_runtime.pending_signal_store import RedisPendingSignalStore
        with patch.dict(os.environ, {
            "PANTHEON_RUNTIME_BINDING_ID": "b-env-001",
            "PANTHEON_SIGNAL_QUEUE_KEY": "",
        }):
            store = self._make_redis_store("redis://localhost:6379")
        self.assertIsInstance(store, RedisPendingSignalStore)
        self.assertEqual(store._queue_key, "pantheon:signals:pending:b-env-001")

    def test_build_explicit_queue_key_overrides_env(self):
        """Explicit queue_key parameter takes priority over env-derived key."""
        import os
        from unittest.mock import patch
        from services.execution.lean_runtime.pending_signal_store import RedisPendingSignalStore
        with patch.dict(os.environ, {"PANTHEON_RUNTIME_BINDING_ID": "b-should-not-use"}):
            store = self._make_redis_store(
                "redis://localhost:6379",
                queue_key="pantheon:signals:pending:b-explicit",
            )
        self.assertIsInstance(store, RedisPendingSignalStore)
        self.assertEqual(store._queue_key, "pantheon:signals:pending:b-explicit")

    def test_build_prefers_signal_queue_key_env_over_binding_env(self):
        """PANTHEON_SIGNAL_QUEUE_KEY takes priority over PANTHEON_RUNTIME_BINDING_ID."""
        import os
        from unittest.mock import patch
        from services.execution.lean_runtime.pending_signal_store import RedisPendingSignalStore
        with patch.dict(os.environ, {
            "PANTHEON_SIGNAL_QUEUE_KEY": "pantheon:signals:pending:b-from-reconciler",
            "PANTHEON_RUNTIME_BINDING_ID": "b-should-not-use",
        }):
            store = self._make_redis_store("redis://localhost:6379")
        self.assertIsInstance(store, RedisPendingSignalStore)
        self.assertEqual(store._queue_key, "pantheon:signals:pending:b-from-reconciler")


if __name__ == "__main__":
    unittest.main()


class TestPersistentDedup(unittest.TestCase):
    """E2E-R16: signal dedup survives a worker restart via the store's
    persistent processed-id window (fixes the in-memory-only limitation
    flagged in E2E-R6)."""

    def test_inmemory_store_records_processed(self):
        from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
        store = InMemoryPendingSignalStore()
        self.assertFalse(store.is_processed("sig-x"))
        store.mark_processed("sig-x")
        self.assertTrue(store.is_processed("sig-x"))

    def test_duplicate_caught_after_restart_via_persistent_store(self):
        from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
        store = InMemoryPendingSignalStore()
        sig = _make_signal("sig-restart-1")

        # Worker #1 processes the signal, recording it persistently.
        c1 = SignalConsumer(store_client=store)
        c1._remember_processed(sig["signal_id"])
        self.assertTrue(store.is_processed("sig-restart-1"))

        # Worker #2 (fresh process — empty in-memory set) must still dedup it.
        c2 = SignalConsumer(store_client=store)
        self.assertNotIn("sig-restart-1", c2._processed_signal_ids)
        self.assertTrue(c2._is_duplicate(sig))
        # and it is now cached in-memory too
        self.assertIn("sig-restart-1", c2._processed_signal_ids)

    def test_unknown_signal_not_duplicate(self):
        from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
        c = SignalConsumer(store_client=InMemoryPendingSignalStore())
        self.assertFalse(c._is_duplicate(_make_signal("sig-fresh")))


class TestDeclaredBatchSizeFlush(unittest.TestCase):
    """A producer-declared batch executes in the drain that completes it (no 3-tick wait)."""

    @staticmethod
    def _sig(signal_id, size, run_id, symbol="2330.TW"):
        sig = _make_signal(signal_id)
        sig["run_id"] = run_id
        sig["symbol"] = symbol
        sig["timestamp"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        if size is not None:
            sig.setdefault("metadata", {})["rebalance_batch_size"] = size
        return sig

    def _run(self, drains):
        from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore

        store = InMemoryPendingSignalStore()
        consumer = SignalConsumer(store_client=store)
        algo = _NoopRecordingAlgo(datetime.now(timezone.utc).replace(tzinfo=None))
        executed: list[list[str]] = []
        with patch("services.execution.lean_runtime.signal_consumer.execute") as mock_exec:
            for batch in drains:
                for sig in batch:
                    store.enqueue(sig)
                consumer.drain(algo=algo)
                executed.append([c[0][0]["signal_id"] for c in mock_exec.call_args_list])
        return executed

    def test_single_decision_batch_executes_in_the_same_drain(self):
        self.assertEqual(self._run([[self._sig("s-1", 1, "run-a")]]), [["s-1"]])

    def test_legacy_signal_without_declared_size_still_waits_for_the_timeout(self):
        executed = self._run([[self._sig("s-legacy", None, "run-b")]])
        self.assertEqual(executed, [[]])

    def test_multi_leg_batch_keeps_atomic_grouping(self):
        legs = [self._sig("leg-1", 2, "run-c", "2330.TW"), self._sig("leg-2", 2, "run-c", "2317.TW")]
        # Leg 1 alone is incomplete: nothing executes until the second leg is buffered.
        executed = self._run([[legs[0]], [legs[1]]])
        self.assertEqual(executed[0], [])
        self.assertEqual(sorted(executed[1]), ["leg-1", "leg-2"])

    def test_complete_multi_leg_batch_in_one_drain_executes_together(self):
        legs = [self._sig("leg-1", 2, "run-d", "2330.TW"), self._sig("leg-2", 2, "run-d", "2317.TW")]
        self.assertEqual(sorted(self._run([legs])[0]), ["leg-1", "leg-2"])


class TestSameIdRedeliveryBatch(unittest.TestCase):
    """Same signal_id copies in one rebalance run are one decision, not conflict losers."""

    @staticmethod
    def _store(signals):
        from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore

        class _AckRecordingStore(InMemoryPendingSignalStore):
            def __init__(self, pending):
                super().__init__(pending)
                self.acks: list[str] = []

            def ack(self, signal_or_id):
                sid = signal_or_id if isinstance(signal_or_id, str) else signal_or_id["signal_id"]
                self.acks.append(sid)
                super().ack(signal_or_id)

        return _AckRecordingStore(signals)

    @staticmethod
    def _rebalance_signal(signal_id, ts, run_id="run-1"):
        sig = _make_signal(signal_id)
        sig["run_id"] = run_id
        sig["timestamp"] = ts.isoformat()
        return sig

    def _consumer(self, store):
        return SignalConsumer(store_client=store)

    def test_three_same_id_copies_execute_once_and_ack_all_then_replay_is_noop(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        store = self._store([])
        c = self._consumer(store)
        algo = _NoopRecordingAlgo(now.replace(tzinfo=None))
        with patch("services.execution.lean_runtime.signal_consumer.execute") as mock_exec:
            for _ in range(2):
                store.enqueue(self._rebalance_signal("s-daily", now))
                c.drain(algo=algo)
                self.assertEqual(mock_exec.call_count, 0)
                self.assertEqual(store.acks, [])
                self.assertNotIn("s-daily", c._processed_signal_ids)
            store.enqueue(self._rebalance_signal("s-daily", now))
            c.drain(algo=algo)
            self.assertEqual(mock_exec.call_count, 1)
            self.assertEqual(store.acks, ["s-daily"] * 3)
            self.assertEqual(
                [n for n in algo.signal_noops if n["noop_reason"] == "signal_conflict_loser"], []
            )
            store.enqueue(self._rebalance_signal("s-daily", now))
            c.drain(algo=algo)
            self.assertEqual(mock_exec.call_count, 1)

    def test_failed_execution_does_not_ack_redelivered_copies(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        store = self._store([self._rebalance_signal("s-fail", now) for _ in range(3)])
        c = SignalConsumer(store_client=store, rebalance_timeout_bars=1)
        algo = _NoopRecordingAlgo(now.replace(tzinfo=None))
        with patch(
            "services.execution.lean_runtime.signal_consumer.execute",
            side_effect=RuntimeError("boom"),
        ) as mock_exec:
            c.drain(algo=algo)
        self.assertEqual(mock_exec.call_count, 1)
        self.assertEqual(store.acks, [])
        self.assertNotIn("s-fail", c._processed_signal_ids)

    def test_distinct_ids_still_resolve_as_conflict(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        older = self._rebalance_signal("s-old", now - timedelta(minutes=2))
        newer = self._rebalance_signal("s-new", now)
        store = self._store([older, newer, dict(newer)])
        c = SignalConsumer(store_client=store, rebalance_timeout_bars=1)
        algo = _NoopRecordingAlgo(now.replace(tzinfo=None))
        with patch("services.execution.lean_runtime.signal_consumer.execute") as mock_exec:
            c.drain(algo=algo)
        self.assertEqual(mock_exec.call_count, 1)
        self.assertEqual(mock_exec.call_args[0][0]["signal_id"], "s-new")
        losers = [n for n in algo.signal_noops if n["noop_reason"] == "signal_conflict_loser"]
        self.assertEqual([n["signal_id"] for n in losers], ["s-old"])
        self.assertEqual(sorted(store.acks), ["s-new", "s-new", "s-old"])
