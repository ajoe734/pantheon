import json
import os
from pathlib import Path
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock, patch

from services.execution.lean_runtime.paper_runtime import (
    _Handler,
    LifecycleTelemetryOutbox,
    LifecycleTelemetryOutboxError,
    OrderEvent,
    _LifecycleBatch,
    PaperExecutionAlgorithm as _RealPaperExecutionAlgorithm,
    PaperRuntimeService as _RealPaperRuntimeService,
    RuntimeBindingResolver,
    RuntimeTelemetryEmitter,
    _extract_verified_bridge,
)
from services.execution.lean_runtime.test_instrument_candidates import write_daily_bars_store
from services.execution.lean_runtime.runtime_context import (
    PantheonRuntimeContext,
    RuntimeContextSource,
)
from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
from services.execution.lean_runtime.performance_telemetry import MarketMark
from services.execution.lean_runtime.runtime_identity import RuntimeIdentity


# Fixture defaults. Production has no default starting cash and no policy-free mode, so
# tests that are not about those behaviours must say so explicitly; this is the one place.
TEST_POOL_BUDGET = 100_000.0
TEST_POOL_RECORD = {
    "pool_id": "pool-test",
    "budget": TEST_POOL_BUDGET,
    "risk_policy": {"risk_policy_id": "rp-test", "status": "active", "gross_limit": 10.0,
                    "net_limit": 10.0, "max_leverage": 10.0},
}


PaperExecutionAlgorithm = _RealPaperExecutionAlgorithm
_real_algo_init = _RealPaperExecutionAlgorithm.__init__


def _fixture_algo_init(self, *args, **kwargs):
    unfunded = kwargs.pop("unfunded", False)
    unbound = kwargs.pop("unbound", False)
    if not args:
        if "initial_cash" not in kwargs and not kwargs.get("state_path") and not unfunded:
            kwargs["initial_cash"] = TEST_POOL_BUDGET
        if not unbound and not any(
            k in kwargs for k in ("risk_policy", "risk_policy_ref", "capital_pool_reader", "capital_pool_id")
        ):
            kwargs["risk_policy"] = TEST_POOL_RECORD["risk_policy"]
    _real_algo_init(self, *args, **kwargs)


def setUpModule():
    _RealPaperExecutionAlgorithm.__init__ = _fixture_algo_init


def tearDownModule():
    _RealPaperExecutionAlgorithm.__init__ = _real_algo_init


class PaperRuntimeService(_RealPaperRuntimeService):
    def __init__(self, *args, **kwargs):
        unbound = kwargs.pop("unbound", False)
        if "capital_pool_reader" not in kwargs and not unbound:
            kwargs["capital_pool_reader"] = lambda _pool_id: dict(TEST_POOL_RECORD)
        super().__init__(*args, **kwargs)
        if not unbound and not self._algo._capital_pool_id:
            self._algo._capital_pool_id = "pool-test"
from services.trade_journey.correlation_envelope import propagate_envelope


class _FakeRuntimeManagerClient:
    def __init__(self, bindings):
        self._bindings = bindings

    def list_all(self):
        return list(self._bindings)


class _FakeBindingResolver:
    def __init__(self, binding):
        self._binding = binding

    def resolve(self):
        return dict(self._binding)


class _FakeTelemetryEmitter:
    def __init__(self):
        self.enabled = True
        self.events = []

    def build_event(
        self,
        event_type,
        metrics,
        metadata=None,
        *,
        event_id=None,
        created_at=None,
    ):
        event_metrics = dict(metrics)
        stamp_key = "pnl_as_of" if event_type == "pnl_snapshot" else "drawdown_as_of"
        stamp = event_metrics.pop(stamp_key, None)
        payload = {
            "event_id": event_id,
            "event_type": event_type,
            "created_at": created_at,
            "binding_id": (metadata or {}).get("runtime_binding_id"),
            stamp_key: stamp,
            "metrics": event_metrics,
            "metadata": dict(metadata or {}),
        }
        event_metadata = payload["metadata"]
        incoming_envelope = event_metadata.get("correlation_envelope")
        sequence_no = event_metadata.get("sequence_no")
        causal_parent_id = event_metadata.get("causal_parent_id")
        if (
            isinstance(incoming_envelope, dict)
            and isinstance(sequence_no, int)
            and event_id
            and created_at
            and causal_parent_id
        ):
            outgoing_envelope = propagate_envelope(
                incoming_envelope,
                producer="execution.paper_runtime",
                event_id=event_id,
                event_time=created_at,
            )
            payload.update(
                {
                    "aggregate_type": "trade_journey",
                    "aggregate_id": outgoing_envelope["journey_id"],
                    "sequence_no": sequence_no,
                    "causal_parent_id": causal_parent_id,
                    "correlation_envelope": outgoing_envelope,
                }
            )
        return payload

    def emit_payload(self, payload):
        self.events.append(json.loads(json.dumps(dict(payload))))
        return True

    def emit(self, event_type, metrics, metadata=None):
        self.events.append(
            {
                "event_type": event_type,
                "metrics": metrics,
                "metadata": metadata or {},
            }
        )
        return True

    def emit_deploy_started(self):
        return self.emit("deploy_started", {"action": "deploy_started"})

    def emit_deploy_completed(self):
        return self.emit("deploy_completed", {"action": "deploy_completed"})

    def emit_heartbeat(self, metadata=None):
        return self.emit("heartbeat", {"heartbeat": 1}, metadata=metadata)

    def emit_pnl_snapshot(self, pnl, metadata=None, extra_metrics=None):
        metrics = {"pnl": float(pnl)}
        metrics.update(extra_metrics or {})
        return self.emit("pnl_snapshot", metrics, metadata=metadata)

    def emit_drawdown_snapshot(self, drawdown_pct, metadata=None, extra_metrics=None):
        metrics = {"drawdown_pct": float(drawdown_pct)}
        metrics.update(extra_metrics or {})
        return self.emit("drawdown_snapshot", metrics, metadata=metadata)

    def snapshot(self):
        return {
            "enabled": True,
            "url": "memory://telemetry",
            "sent": len(self.events),
            "failed": 0,
            "last_error": None,
        }


class _DurablePairTelemetry:
    def __init__(self, binding, *, fail_once=()):
        self.enabled = True
        self.binding = dict(binding)
        self.fail_once = set(fail_once)
        self.attempts = []

    def build_event(
        self,
        event_type,
        metrics,
        metadata=None,
        *,
        event_id=None,
        created_at=None,
    ):
        event_metrics = dict(metrics)
        stamp_key = "pnl_as_of" if event_type == "pnl_snapshot" else "drawdown_as_of"
        stamp = event_metrics.pop(stamp_key)
        return {
            "event_id": event_id,
            "event_type": event_type,
            "created_at": created_at,
            "binding_id": self.binding["binding_id"],
            stamp_key: stamp,
            "metrics": event_metrics,
            "metadata": dict(metadata or {}),
        }

    def emit_payload(self, payload):
        captured = json.loads(json.dumps(dict(payload)))
        self.attempts.append(captured)
        event_type = captured["event_type"]
        if event_type in self.fail_once:
            self.fail_once.remove(event_type)
            return False
        return True

    def emit(self, event_type, metrics, metadata=None):
        return True

    def emit_heartbeat(self, metadata=None):
        return True

    def snapshot(self):
        return {
            "enabled": True,
            "url": "memory://durable-pair",
            "sent": len(self.attempts),
            "failed": 0,
            "last_error": None,
        }


class _FakeMarkProvider:
    def __init__(self, *, price=105.0, as_of=None):
        self.price = float(price)
        self.as_of = as_of

    def resolve(self, symbols):
        if self.as_of is None:
            self.as_of = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
                "+00:00", "Z"
            )
        marks = {
            symbol: MarketMark(
                symbol=symbol,
                price=self.price,
                as_of=self.as_of,
                source_ref=f"source-ingest://{symbol}",
            )
            for symbol in symbols
        }
        return marks, {
            "source": "source_ingest",
            "enabled": True,
            "requested_symbols": list(symbols),
            "resolved_symbols": sorted(marks),
            "missing_symbols": [],
        }

    def snapshot(self, *, requested_symbols=None):
        return {
            "source": "source_ingest",
            "enabled": True,
            "requested_symbols": list(requested_symbols or []),
        }


class _FakeHealthService:
    def __init__(self, status="ok"):
        self._status = status

    def snapshot(self):
        return {
            "status": self._status,
            "runtime_package": "paper_execution_runtime",
            "paper_execution_ready": self._status == "ok",
        }


class PaperRuntimeServiceTest(unittest.TestCase):
    def setUp(self):
        self._lifecycle_outbox_dir = tempfile.TemporaryDirectory()
        self._lifecycle_outbox_env = patch.dict(
            os.environ,
            {
                "PANTHEON_LIFECYCLE_OUTBOX_PATH": str(
                    Path(self._lifecycle_outbox_dir.name) / "lifecycle-outbox.json"
                )
            },
        )
        self._lifecycle_outbox_env.start()

    def tearDown(self):
        self._lifecycle_outbox_env.stop()
        self._lifecycle_outbox_dir.cleanup()

    def _identity(self) -> RuntimeIdentity:
        return RuntimeIdentity.from_env(
            {
                "PANTHEON_RUNTIME_ROLE": "pantheon-paper-execution-runtime",
                "PANTHEON_RUNTIME_MODE": "paper",
                "PANTHEON_RUNTIME_ID": "paper-runtime-001",
                "PANTHEON_RUNTIME_MANAGER_URL": "http://runtime-manager:8081",
                "PANTHEON_RUNTIME_MANAGER_TOKEN": "runtime-control-internal",
                "PANTHEON_WORKSPACE_REF": "workspace-paper",
                "PANTHEON_AUTH_PROFILE_REF": "auth-profile-paper",
                "PANTHEON_PERSONA_ID": "persona-paper-ops",
                "PANTHEON_SESSION_ID": "session-paper-runtime",
                "PANTHEON_TRACE_ID": str(uuid.uuid4()),
                "PANTHEON_REQUEST_ID": "request-paper-runtime",
            }
        )

    def _binding(self):
        return {
            "binding_id": str(uuid.uuid4()),
            "runtime_id": "paper-runtime-001",
            "capital_pool_id": "pool-paper",
            "artifact_id": "artifact-paper",
            "artifact_version": "1.2.3",
            "deployment_mode": "paper",
            "plan_id": "plan-paper",
            "persona_capital_binding_id": "pcb-paper",
            "status": "active",
        }

    def _signal(self):
        return {
            "signal_id": "signal-001",
            "version": "1.0",
            "strategy_id": "strategy-paper",
            "runtime_id": "paper-runtime-001",
            "timestamp": datetime.now(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
            "symbol": "AAPL.US",
            "action": "BUY",
            "direction": "LONG",
            "quantity": 10,
            "quantity_type": "SHARES",
        }

    def _canonical_signal(self, binding, suffix):
        from services.execution.lean_runtime.signal_producer import build_decision_signals

        [signal] = build_decision_signals(
            {
                "decision_id": f"decision-{suffix}",
                "signal_id": f"signal-{suffix}",
                "strategy_id": "strategy-paper",
                "timestamp": self._signal()["timestamp"],
                "tenant_id": "tenant-paper",
                "environment": "paper",
                "symbol": "AAPL.US",
                "action": "BUY",
                "direction": "LONG",
                "quantity": 1,
                "quantity_type": "SHARES",
                "run_id": f"run-{suffix}",
            },
            binding_id=binding["binding_id"],
            runtime_id=binding["runtime_id"],
        )
        return signal

    def _expression_signal(self, binding, suffix, *, action, direction, metadata):
        from services.execution.lean_runtime.signal_producer import build_decision_signals

        [signal] = build_decision_signals(
            {
                "decision_id": f"decision-{suffix}",
                "signal_id": f"signal-{suffix}",
                "strategy_id": "strategy-paper",
                "timestamp": self._signal()["timestamp"],
                "tenant_id": "tenant-paper",
                "environment": "paper",
                "symbol": "0050.TW",
                "action": action,
                "direction": direction,
                "quantity": 1,
                "quantity_type": "SHARES",
                "run_id": f"run-{suffix}",
                "metadata": metadata,
            },
            binding_id=binding["binding_id"],
            runtime_id=binding["runtime_id"],
        )
        return signal

    def _run_expression_signal(self, signal, binding):
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([signal]),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([binding]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )
        service.drain_once()
        service._consumer.flush_rebalance(signal["run_id"], service._algo)
        return {event["event_type"]: event for event in telemetry.events}

    def test_empty_pool_envelope_tick_holds_no_position_and_does_not_raise(self):
        # A pool with no live member publishes a flat envelope: no member views, no virtual book write,
        # no order, and the runtime keeps running (POOL-EMPTY-POOL-OPERATION-20261116).
        binding = self._binding()
        signal = self._expression_signal(
            binding, "empty-pool", action="HOLD", direction="FLAT",
            metadata={"strength": 0.0, "view_direction": "FLAT", "portfolio_member_views": {}},
        )
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([signal]), identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([binding]), telemetry_emitter=telemetry,
            poll_interval_seconds=3600, max_batch_size=10,
        )
        service.drain_once()
        service._consumer.flush_rebalance(signal["run_id"], service._algo)
        events = {event["event_type"]: event for event in telemetry.events}
        generation = events["signal_generation"]["metadata"]
        self.assertEqual(generation["view_direction"], "FLAT")
        self.assertNotIn("member_virtual_books", generation)
        self.assertFalse(service._member_virtual_books.books)
        self.assertEqual(service._algo.instrument_positions, {})

    def test_no_trade_expression_is_a_noop_with_view_and_record_metadata(self):
        binding = self._binding()
        record = {
            "decision_id": "decision-nt",
            "reason_code": "no_feasible_instrument",
            "detail": "gross_limit",
            "candidates_considered": ["eq:0050"],
        }
        signal = self._expression_signal(
            binding,
            "nt",
            action="HOLD",
            direction="SHORT",
            metadata={
                "strength": 0.6,
                "momentum": -0.006,
                "view_direction": "SHORT",
                "expression_decision": record,
                "reason_code": "no_feasible_instrument",
            },
        )
        events = self._run_expression_signal(signal, binding)
        generation = events["signal_generation"]["metadata"]
        self.assertEqual(
            (generation["strength"], generation["momentum"], generation["view_direction"]),
            (0.6, -0.006, "SHORT"),
        )
        self.assertNotIn("expression_decision", generation)
        self.assertEqual(events["trade_decision"]["metadata"]["expression_decision"], record)
        noop = events["paper_order_simulated"]
        self.assertEqual(noop["metrics"]["noop_count"], 1)
        self.assertEqual(noop["metadata"]["expression_decision"], record)
        self.assertNotIn("paper_fill_simulated", events)

    def test_chosen_stock_future_is_rejected_without_a_fill(self):
        binding = self._binding()
        record = {
            "decision_id": "decision-sf",
            "instrument_id": "ssf:SRF:202611",
            "side": "sell",
            "units": 1,
            "reason_code": "short_via_future",
        }
        signal = self._expression_signal(
            binding,
            "sf",
            action="SELL",
            direction="SHORT",
            metadata={
                "instrument_id": "ssf:SRF:202611",
                "kind": "stock_future",
                "units": 1,
                "multiplier": 1000,
                "reason_code": "short_via_future",
                "expression_decision": record,
            },
        )
        events = self._run_expression_signal(signal, binding)
        self.assertEqual(events["trade_decision"]["metadata"]["expression_decision"], record)
        rejection = events["order_rejection"]["metadata"]
        self.assertEqual(rejection["reject_reason"], "price_stale")
        self.assertEqual(rejection["reason"], "price_stale")
        self.assertEqual(rejection["instrument_id"], "ssf:SRF:202611")
        self.assertEqual(rejection["multiplier"], 1000)
        self.assertNotIn("paper_fill_simulated", events)
        self.assertNotIn("position_snapshot", events)

        unsupported_record = {
            "decision_id": "decision-opt",
            "instrument_id": "opt:CDO:202611",
            "side": "sell",
            "units": 1,
            "reason_code": "short_via_option",
        }
        unsupported_signal = self._expression_signal(
            binding,
            "opt",
            action="SELL",
            direction="SHORT",
            metadata={
                "instrument_id": "opt:CDO:202611",
                "kind": "stock_option",
                "units": 1,
                "multiplier": 2000,
                "reason_code": "short_via_option",
                "expression_decision": unsupported_record,
            },
        )
        unsupported_events = self._run_expression_signal(unsupported_signal, binding)
        unsupported_rejection = unsupported_events["order_rejection"]["metadata"]
        self.assertEqual(
            unsupported_rejection["reject_reason"], "instrument_not_supported_by_ledger"
        )
        self.assertEqual(unsupported_rejection["instrument_id"], "opt:CDO:202611")
        self.assertEqual(unsupported_rejection["multiplier"], 2000)
        self.assertNotIn("paper_fill_simulated", unsupported_events)
        self.assertNotIn("position_snapshot", unsupported_events)

    def test_binding_resolver_prefers_exact_worker_binding_for_shared_runtime(self):
        runtime_id = "paper-runtime-shared"
        other = self._binding()
        other.update(
            {
                "binding_id": "rb-other",
                "runtime_id": runtime_id,
                "capital_pool_id": "pool-other",
            }
        )
        target = self._binding()
        target.update(
            {
                "binding_id": "rb-target",
                "runtime_id": runtime_id,
                "capital_pool_id": "pool-target",
            }
        )
        resolver = RuntimeBindingResolver(
            _FakeRuntimeManagerClient([other, target]),
            runtime_id,
            runtime_binding_id="rb-target",
        )

        resolved = resolver.resolve()

        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["binding_id"], "rb-target")
        self.assertEqual(resolver.snapshot()["binding_id"], "rb-target")

    def test_binding_resolver_fails_closed_when_exact_worker_binding_missing(self):
        runtime_id = "paper-runtime-shared"
        other = self._binding()
        other.update(
            {
                "binding_id": "rb-other",
                "runtime_id": runtime_id,
                "capital_pool_id": "pool-other",
            }
        )
        resolver = RuntimeBindingResolver(
            _FakeRuntimeManagerClient([other]),
            runtime_id,
            runtime_binding_id="rb-target",
        )

        self.assertIsNone(resolver.resolve())
        snapshot = resolver.snapshot()
        self.assertFalse(snapshot["resolved"])
        self.assertIn("no exact binding_id", snapshot["last_error"])

    def test_http_handler_exposes_standard_health_probes(self):
        with patch(
            "services.execution.lean_runtime.paper_runtime.get_service",
            return_value=_FakeHealthService(),
        ):
            server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{server.server_port}"
                for path in ("/healthz", "/livez", "/readyz", "/health", "/__health__"):
                    with urllib.request.urlopen(f"{base_url}{path}", timeout=2) as response:
                        payload = json.loads(response.read().decode("utf-8"))
                    self.assertEqual(response.status, 200)
                    self.assertTrue(payload["live"])
                    self.assertTrue(payload["ready"])
                    self.assertEqual(payload["health_contract"]["readyz"], "/readyz")
                    self.assertIn("/__health__", payload["health_contract"]["legacy"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_http_handler_readiness_fails_when_runtime_snapshot_is_not_ok(self):
        with patch(
            "services.execution.lean_runtime.paper_runtime.get_service",
            return_value=_FakeHealthService(status="error"),
        ):
            server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{server.server_port}"
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    urllib.request.urlopen(f"{base_url}/readyz", timeout=2)

                self.assertEqual(raised.exception.code, 503)
                payload = json.loads(raised.exception.read().decode("utf-8"))
                self.assertFalse(payload["ready"])

                with urllib.request.urlopen(f"{base_url}/livez", timeout=2) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                self.assertEqual(response.status, 200)
                self.assertTrue(payload["live"])
                self.assertFalse(payload["ready"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_drain_once_executes_signal_and_updates_runtime_state(self):
        store = InMemoryPendingSignalStore([self._signal()])
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=store,
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        snapshot = service.drain_once()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["runtime_package"], "paper_execution_runtime")
        self.assertFalse(snapshot["stub_mode"])
        self.assertTrue(snapshot["binding_lookup"]["resolved"])
        self.assertEqual(snapshot["signal_store"]["queue_depth"], 0)
        self.assertEqual(snapshot["paper_state"]["processed_signal_count"], 1)
        self.assertEqual(snapshot["paper_state"]["execution_event_count"], 1)
        self.assertEqual(snapshot["paper_state"]["positions"][0]["symbol"], "AAPL")
        self.assertEqual(
            [e["event_type"] for e in telemetry.events],
            ["paper_fill_simulated", "heartbeat", "runtime_state_snapshot"],
        )
        self.assertNotIn("performance_telemetry", telemetry.events[1]["metadata"])
        self.assertNotIn("member_virtual_books", telemetry.events[1]["metadata"])
        self.assertEqual(
            snapshot["paper_state"]["performance_telemetry"]["code"],
            "missing_market_marks",
        )

    def test_corrupt_ledger_blocks_execution_but_emits_structured_heartbeat(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            state_path = Path(temporary_dir) / "paper-ledger.json"
            state_path.write_text("[]", encoding="utf-8")
            store = InMemoryPendingSignalStore([self._signal()])
            telemetry = _FakeTelemetryEmitter()
            with patch.dict(
                os.environ,
                {"PANTHEON_PERFORMANCE_STATE_PATH": str(state_path)},
            ):
                service = PaperRuntimeService(
                    store=store,
                    identity=self._identity(),
                    runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
                    telemetry_emitter=telemetry,
                    poll_interval_seconds=3600,
                )

            snapshot = service.drain_once()

            diagnostic = snapshot["paper_state"]["performance_telemetry"]
            self.assertEqual(snapshot["status"], "degraded")
            self.assertEqual(store.queue_depth(), 1)
            self.assertEqual(diagnostic["status"], "invalid_ledger")
            self.assertEqual(diagnostic["code"], "performance_ledger_load_failed")
            self.assertIn("must be an object", diagnostic["detail"])
            self.assertEqual(
                [event["event_type"] for event in telemetry.events],
                ["heartbeat", "runtime_state_snapshot"],
            )
            self.assertEqual(
                telemetry.events[1]["metadata"]["performance_telemetry"]["code"],
                "performance_ledger_load_failed",
            )

    def test_fill_persist_failure_rolls_back_and_does_not_mark_signal_processed(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            state_path = Path(temporary_dir) / "paper-ledger.json"
            signal = self._signal()
            store = InMemoryPendingSignalStore([signal])
            telemetry = _FakeTelemetryEmitter()
            with patch.dict(
                os.environ,
                {"PANTHEON_PERFORMANCE_STATE_PATH": str(state_path)},
            ):
                service = PaperRuntimeService(
                    store=store,
                    identity=self._identity(),
                    runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
                    telemetry_emitter=telemetry,
                    poll_interval_seconds=3600,
                )

            original_persist = service._algo._persist_state

            def fail_fill_persist():
                if service._algo._fill_count > 0:
                    service._algo._state_error = "OSError: disk full"
                    return False
                return original_persist()

            with patch.object(
                service._algo,
                "_persist_state",
                side_effect=fail_fill_persist,
            ):
                snapshot = service.drain_once()

            ledger = service._algo.performance_ledger()
            self.assertFalse(store.is_processed(signal["signal_id"]))
            self.assertEqual(snapshot["paper_state"]["processed_signal_count"], 0)
            self.assertEqual(ledger["fill_count"], 0)
            self.assertEqual(ledger["cash"], 100_000.0)
            self.assertEqual(ledger["positions"], [])
            self.assertNotIn(
                "paper_fill_simulated",
                [event["event_type"] for event in telemetry.events],
            )

    def test_drain_once_emits_separate_pnl_and_drawdown_snapshots_with_real_mark(self):
        telemetry = _FakeTelemetryEmitter()
        mark_provider = _FakeMarkProvider(price=105.0)
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([self._signal()]),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=telemetry,
            mark_provider=mark_provider,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        snapshot = service.drain_once()

        pnl_events = [event for event in telemetry.events if event["event_type"] == "pnl_snapshot"]
        drawdown_events = [
            event for event in telemetry.events if event["event_type"] == "drawdown_snapshot"
        ]
        self.assertEqual(len(pnl_events), 1)
        self.assertEqual(len(drawdown_events), 1)
        self.assertAlmostEqual(pnl_events[0]["metrics"]["pnl"], 50.0)
        self.assertGreater(pnl_events[0]["metrics"]["initial_cash"], 0)
        self.assertTrue(pnl_events[0]["metrics"]["pnl_period_start_at"])
        self.assertEqual(pnl_events[0]["pnl_as_of"], mark_provider.as_of)
        self.assertNotIn("pnl_as_of", pnl_events[0]["metrics"])
        self.assertNotIn("drawdown_pct", pnl_events[0]["metrics"])
        self.assertEqual(drawdown_events[0]["metrics"]["drawdown_pct"], 0.0)
        self.assertEqual(drawdown_events[0]["drawdown_as_of"], mark_provider.as_of)
        self.assertNotIn("drawdown_as_of", drawdown_events[0]["metrics"])
        self.assertNotIn("pnl", drawdown_events[0]["metrics"])
        self.assertEqual(
            snapshot["paper_state"]["performance_telemetry"]["code"],
            "performance_snapshots_emitted",
        )

        mark_provider.resolve = lambda symbols: (
            {},
            {
                "source": "source_ingest",
                "enabled": True,
                "requested_symbols": list(symbols),
                "resolved_symbols": [],
                "missing_symbols": list(symbols),
            },
        )
        second_snapshot = service.drain_once()

        self.assertEqual(
            len([event for event in telemetry.events if event["event_type"] == "pnl_snapshot"]),
            1,
        )
        self.assertEqual(
            second_snapshot["paper_state"]["performance_telemetry"]["code"],
            "missing_market_marks",
        )

    def test_partial_performance_pair_restarts_with_exact_payload_and_stable_event_id(self):
        binding = self._binding()
        with tempfile.TemporaryDirectory() as temporary_dir:
            state_path = Path(temporary_dir) / "paper-ledger.json"
            first_telemetry = _DurablePairTelemetry(
                binding,
                fail_once={"drawdown_snapshot"},
            )
            with patch.dict(
                os.environ,
                {"PANTHEON_PERFORMANCE_STATE_PATH": str(state_path)},
            ):
                first = PaperRuntimeService(
                    store=InMemoryPendingSignalStore([self._signal()]),
                    identity=self._identity(),
                    runtime_manager_client=_FakeRuntimeManagerClient([binding]),
                    telemetry_emitter=first_telemetry,
                    mark_provider=_FakeMarkProvider(price=105.0),
                    poll_interval_seconds=3600,
                )
                first_snapshot = first.drain_once()

            pending = first._algo.pending_performance_pair()
            self.assertIsNotNone(pending)
            self.assertTrue(pending["events"]["pnl_snapshot"]["acked"])
            self.assertFalse(pending["events"]["drawdown_snapshot"]["acked"])
            self.assertEqual(
                first_snapshot["paper_state"]["performance_telemetry"]["failed_leg"],
                "drawdown_snapshot",
            )
            first_drawdown_attempt = first_telemetry.attempts[-1]

            corrupt_payload = json.loads(state_path.read_text(encoding="utf-8"))
            corrupt_payload["pending_performance_pair"]["events"][
                "drawdown_snapshot"
            ]["payload"]["binding_id"] = "another-binding"
            corrupt_path = Path(temporary_dir) / "corrupt-pending-pair.json"
            corrupt_path.write_text(json.dumps(corrupt_payload), encoding="utf-8")
            corrupt = PaperExecutionAlgorithm(state_path=str(corrupt_path))
            self.assertFalse(corrupt.BindPerformanceBinding(binding["binding_id"]))
            self.assertIn(
                "pending drawdown_snapshot payload binding mismatch",
                corrupt.performance_ledger()["state_load_error"],
            )

            class _ForbiddenMarkProvider:
                def resolve(self, _symbols):
                    raise AssertionError("pending pair must flush before mark resolution")

                def snapshot(self, *, requested_symbols=None):
                    raise AssertionError("pending pair must flush before mark snapshot")

            second_telemetry = _DurablePairTelemetry(binding)
            with patch.dict(
                os.environ,
                {"PANTHEON_PERFORMANCE_STATE_PATH": str(state_path)},
            ):
                restarted = PaperRuntimeService(
                    store=InMemoryPendingSignalStore(),
                    identity=self._identity(),
                    runtime_manager_client=_FakeRuntimeManagerClient([binding]),
                    telemetry_emitter=second_telemetry,
                    mark_provider=_ForbiddenMarkProvider(),
                    poll_interval_seconds=3600,
                )
                restarted_snapshot = restarted.drain_once()

            self.assertEqual(len(second_telemetry.attempts), 1)
            retried_drawdown = second_telemetry.attempts[0]
            self.assertEqual(retried_drawdown, first_drawdown_attempt)
            self.assertEqual(
                retried_drawdown["event_id"],
                first_drawdown_attempt["event_id"],
            )
            self.assertIsNone(restarted._algo.pending_performance_pair())
            persisted = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIsNone(persisted["pending_performance_pair"])
            self.assertEqual(
                persisted["performance_window"]["schema_version"],
                "rolling_drawdown.v1",
            )
            self.assertEqual(
                restarted_snapshot["paper_state"]["performance_telemetry"]["code"],
                "performance_snapshots_emitted",
            )

    def test_unchanged_sample_emits_newly_available_governed_mark_provenance_once_and_persists(self):
        binding = self._binding()
        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        as_of = (now_dt - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        observed_at = (now_dt - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        source_ref = "source-ingest://snapshots/mss-ff49b0e9e567bba38063946a"
        lineage = {
            "source_ids": ["tw-official:tw_price_daily:TWSE:2330:9691b8ad1b066a80"],
            "connector_ids": ["tw-twse-tpex-official-market"],
        }
        calendar_evidence = {
            "authority": "Taiwan Stock Exchange 115 年10月23日休市公告 (2026-10-22)",
            "checksum": "48e8d89449b436d936cb4a25c9860141b11a838d4f873deb2717af9fd896df99",
            "coverage_end": "2026-10-28",
            "coverage_start": "2026-10-22",
            "fetched_at": "2026-10-23T07:00:39Z",
            "holidays": {
                "2026-10-23": {"name": "颱風全日休市 (TWSE 臨時休市公告)"},
                "2026-10-25": {"name": "臺灣光復暨金門古寧頭大捷紀念日"},
                "2026-10-26": {"name": "臺灣光復暨金門古寧頭大捷紀念日"},
            },
            "market": "TW",
            "source_url": "https://www.twse.com.tw/staticFiles/news/news/tsecnews/8a8216d6a0fa351b01a1638507940202.pdf",
            "timezone": "Asia/Taipei",
            "trading_days": ["2026-10-22", "2026-10-27", "2026-10-28"],
            "venue": "TWSE",
            "version": "twse-2026-emergency-closure-20261023-v2",
        }

        class _ProvenanceMarkProvider:
            def __init__(self, mark: MarketMark):
                self.mark = mark

            def resolve(self, symbols):
                return (
                    {s: self.mark for s in symbols},
                    {
                        "source": "source_ingest",
                        "enabled": True,
                        "requested_symbols": list(symbols),
                        "resolved_symbols": list(symbols),
                        "missing_symbols": [],
                    },
                )

            def snapshot(self, *, requested_symbols=None):
                return {
                    "source": "source_ingest",
                    "enabled": True,
                    "requested_symbols": list(requested_symbols or []),
                }

        with tempfile.TemporaryDirectory() as temporary_dir:
            state_path = Path(temporary_dir) / "paper-ledger.json"
            telemetry = _DurablePairTelemetry(binding)
            initial_signal = {
                **self._signal(),
                "symbol": "AAPL.US",
            }
            mark_without_prov = MarketMark(
                symbol="AAPL.US",
                price=105.0,
                as_of=as_of,
                source_ref=source_ref,
            )
            with patch.dict(
                os.environ,
                {"PANTHEON_PERFORMANCE_STATE_PATH": str(state_path)},
            ):
                first_service = PaperRuntimeService(
                    store=InMemoryPendingSignalStore([initial_signal]),
                    identity=self._identity(),
                    runtime_manager_client=_FakeRuntimeManagerClient([binding]),
                    telemetry_emitter=telemetry,
                    mark_provider=_ProvenanceMarkProvider(mark_without_prov),
                    poll_interval_seconds=3600,
                )
                first_snap = first_service.drain_once()
                self.assertEqual(
                    first_snap["paper_state"]["performance_telemetry"]["code"],
                    "performance_snapshots_emitted",
                )
                self.assertEqual(len(telemetry.attempts), 2)
                self.assertNotIn(
                    "observed_at",
                    telemetry.attempts[0]["metadata"]["mark_refs"][0],
                )

                # Now the same mark carries newly available governed provenance without any new fill or price change.
                mark_with_prov = MarketMark(
                    symbol="AAPL.US",
                    price=105.0,
                    as_of=as_of,
                    source_ref=source_ref,
                    observed_at=observed_at,
                    lineage=lineage,
                    calendar_evidence=calendar_evidence,
                )
                first_service._mark_provider = _ProvenanceMarkProvider(mark_with_prov)
                second_snap = first_service.drain_once()
                self.assertEqual(
                    second_snap["paper_state"]["performance_telemetry"]["code"],
                    "performance_snapshots_emitted",
                )
                self.assertEqual(len(telemetry.attempts), 4)
                enriched_pnl = telemetry.attempts[2]
                enriched_dd = telemetry.attempts[3]
                self.assertEqual(
                    enriched_pnl["pnl_as_of"],
                    telemetry.attempts[0]["pnl_as_of"],
                )
                self.assertEqual(
                    enriched_dd["drawdown_as_of"],
                    telemetry.attempts[1]["drawdown_as_of"],
                )
                self.assertAlmostEqual(enriched_pnl["metrics"]["pnl"], 50.0)
                self.assertAlmostEqual(enriched_dd["metrics"]["drawdown_pct"], 0.0)
                self.assertEqual(
                    enriched_pnl["metadata"]["mark_refs"],
                    [
                        {
                            "symbol": "AAPL.US",
                            "price": 105.0,
                            "as_of": as_of,
                            "source_ref": source_ref,
                            "observed_at": observed_at,
                            "lineage": lineage,
                            "calendar_evidence": calendar_evidence,
                        }
                    ],
                )

                # Subsequent poll and restart with identical provenance remain unchanged.
                third_snap = first_service.drain_once()
                self.assertEqual(
                    third_snap["paper_state"]["performance_telemetry"]["code"],
                    "performance_sample_unchanged",
                )
                self.assertEqual(len(telemetry.attempts), 4)

                restarted_service = PaperRuntimeService(
                    store=InMemoryPendingSignalStore(),
                    identity=self._identity(),
                    runtime_manager_client=_FakeRuntimeManagerClient([binding]),
                    telemetry_emitter=telemetry,
                    mark_provider=_ProvenanceMarkProvider(mark_with_prov),
                    poll_interval_seconds=3600,
                )
                fourth_snap = restarted_service.drain_once()
                self.assertEqual(
                    fourth_snap["paper_state"]["performance_telemetry"]["code"],
                    "performance_sample_unchanged",
                )
                self.assertEqual(len(telemetry.attempts), 4)

    def test_drain_once_does_not_execute_when_binding_halted(self):
        """Safety gate: a paused/halted binding must not fill orders.

        Regression for the E2E-R4 finding that a paused binding kept executing
        signals (kill-switch / operator pause not enforced at the paper loop).
        """
        for halt_status in ("paused", "pending_pause", "failed", "retired"):
            store = InMemoryPendingSignalStore([self._signal()])
            telemetry = _FakeTelemetryEmitter()
            binding = self._binding()
            binding["status"] = halt_status
            service = PaperRuntimeService(
                store=store,
                identity=self._identity(),
                runtime_manager_client=_FakeRuntimeManagerClient([binding]),
                telemetry_emitter=telemetry,
                poll_interval_seconds=3600,
                max_batch_size=10,
            )

            snapshot = service.drain_once()

            self.assertEqual(
                snapshot["paper_state"]["processed_signal_count"], 0,
                f"{halt_status}: must not execute",
            )
            self.assertEqual(snapshot["paper_state"]["execution_event_count"], 0)
            self.assertEqual(snapshot["paper_state"]["last_skipped_status"], halt_status)
            # signal is held on the queue so it replays once the binding resumes
            self.assertEqual(snapshot["signal_store"]["queue_depth"], 1)

    def test_drain_once_resumes_execution_when_binding_active(self):
        """Sanity: once the halt clears, an active binding executes normally."""
        store = InMemoryPendingSignalStore([self._signal()])
        service = PaperRuntimeService(
            store=store,
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=_FakeTelemetryEmitter(),
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        snapshot = service.drain_once()

        self.assertEqual(snapshot["paper_state"]["processed_signal_count"], 1)
        self.assertIsNone(snapshot["paper_state"]["last_skipped_status"])

    def test_drain_once_dedups_duplicate_signal_id_across_polls(self):
        """E2E-R6: the same signal_id must not double-fill across two poll cycles."""
        sig = self._signal()
        store = InMemoryPendingSignalStore([dict(sig)])
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=store,
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        first = service.drain_once()
        self.assertEqual(first["paper_state"]["processed_signal_count"], 1)

        # second poll: same signal_id re-enqueued must be discarded as duplicate
        store.enqueue(dict(sig))
        second = service.drain_once()
        self.assertEqual(
            second["paper_state"]["processed_signal_count"], 1,
            "duplicate signal_id must not execute a second time",
        )

    def test_cash_value_llm_alpha_for_new_symbol_executes_with_fill_provenance(self):
        signal = self._signal()
        signal.update(
            {
                "signal_id": "llm-alpha-nvda-cash-001",
                "strategy_id": "strategy-llm-alpha",
                "symbol": "NVDA.US",
                "quantity": 500,
                "quantity_type": "CASH_VALUE",
                "source_worker": "mock-llm-alpha-normalizer",
                "metadata": {
                    "alpha_source": "llm_research_agent",
                    "confidence_score": 0.82,
                    "model_id": "gpt-research-paper",
                },
            }
        )
        store = InMemoryPendingSignalStore([signal])
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=store,
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        snapshot = service.drain_once()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["paper_state"]["processed_signal_count"], 1)
        self.assertEqual(snapshot["paper_state"]["execution_event_count"], 1)
        self.assertEqual(snapshot["paper_state"]["positions"][0]["symbol"], "NVDA")
        self.assertEqual(snapshot["paper_state"]["positions"][0]["quantity"], 5.0)
        fill_event = snapshot["paper_state"]["recent_order_events"][0]
        self.assertEqual(fill_event["fill_price"], 100.0)
        self.assertEqual(fill_event["metadata"]["signal_id"], "llm-alpha-nvda-cash-001")
        self.assertEqual(fill_event["metadata"]["strategy_id"], "strategy-llm-alpha")
        self.assertEqual(fill_event["metadata"]["source_worker"], "mock-llm-alpha-normalizer")
        self.assertEqual(fill_event["metadata"]["alpha_source"], "llm_research_agent")
        self.assertEqual(fill_event["metadata"]["confidence_score"], 0.82)
        self.assertEqual(telemetry.events[0]["event_type"], "paper_fill_simulated")
        self.assertFalse(telemetry.events[0]["metadata"]["is_real_order"])
        self.assertEqual(telemetry.events[0]["metadata"]["alpha_source"], "llm_research_agent")

    def test_us_signal_with_market_data_fills_at_close_not_default_price(self):
        signal = self._signal()
        signal["metadata"] = {
            "market_data": {
                "close": 187.5,
                "event_time": "2026-06-12T20:00:00Z",
                "source_ref": "source-ingest://snapshots/test-aapl",
            }
        }
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([signal]),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=_FakeTelemetryEmitter(),
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        snapshot = service.drain_once()

        fill_event = snapshot["paper_state"]["recent_order_events"][0]
        self.assertEqual(fill_event["fill_price"], 187.5)
        self.assertNotEqual(fill_event["fill_price"], 100.0)

    def test_hold_llm_signal_records_paper_order_noop_without_fill(self):
        signal = self._signal()
        signal.update(
            {
                "signal_id": "llm-hold-msft-riskoff-001",
                "strategy_id": "strategy-llm-riskoff",
                "symbol": "MSFT.US",
                "action": "HOLD",
                "direction": "LONG",
                "quantity": 0,
                "quantity_type": "SHARES",
                "source_worker": "mock-llm-risk-normalizer",
                "metadata": {
                    "alpha_source": "llm_riskoff_agent",
                    "confidence_score": 0.91,
                    "model_id": "gpt-risk-paper",
                    "market_data": {"close": 420.0},
                },
            }
        )
        store = InMemoryPendingSignalStore([signal])
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=store,
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        snapshot = service.drain_once()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["paper_state"]["processed_signal_count"], 1)
        self.assertEqual(snapshot["paper_state"]["execution_event_count"], 1)
        self.assertEqual(snapshot["paper_state"]["positions"], [])
        event = snapshot["paper_state"]["recent_order_events"][0]
        self.assertEqual(event["event_type"], "paper_order_simulated")
        self.assertEqual(event["action"], "hold_signal_noop")
        self.assertEqual(event["quantity"], 0.0)
        self.assertEqual(event["metadata"]["signal_id"], "llm-hold-msft-riskoff-001")
        self.assertEqual(event["metadata"]["noop_reason"], "hold_signal")
        self.assertEqual(event["metadata"]["decision_status"], "no_order")
        self.assertEqual(event["metadata"]["order_status"], "not_submitted")
        self.assertEqual(event["metadata"]["price"], 420.0)
        self.assertFalse(event["submitted_to_broker"])

        noop_events = [event for event in telemetry.events if event["event_type"] == "paper_order_simulated"]
        fill_events = [event for event in telemetry.events if event["event_type"] == "paper_fill_simulated"]
        pnl_events = [event for event in telemetry.events if event["event_type"] == "pnl_snapshot"]
        self.assertEqual(len(noop_events), 1)
        self.assertEqual(fill_events, [])
        self.assertEqual(noop_events[0]["metrics"]["noop_count"], 1)
        self.assertNotIn("fill_rate", noop_events[0]["metrics"])
        self.assertEqual(noop_events[0]["metadata"]["alpha_source"], "llm_riskoff_agent")
        self.assertEqual(pnl_events, [])
        self.assertEqual(snapshot["paper_state"]["performance_telemetry"]["code"], "performance_no_fills")

    def test_exit_without_position_records_paper_order_noop_without_fill(self):
        signal = self._signal()
        signal.update(
            {
                "signal_id": "quant-exit-adbe-empty-001",
                "strategy_id": "strategy-quant-exit-empty",
                "symbol": "ADBE.US",
                "action": "EXIT",
                "direction": "LONG",
                "quantity": 0,
                "quantity_type": "SHARES",
                "source_worker": "mock-quant-exit-normalizer",
                "metadata": {
                    "alpha_source": "quant_drawdown_exit",
                    "confidence_score": 0.88,
                    "market_data": {"close": 600.0},
                },
            }
        )
        store = InMemoryPendingSignalStore([signal])
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=store,
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        snapshot = service.drain_once()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["paper_state"]["processed_signal_count"], 1)
        self.assertEqual(snapshot["paper_state"]["execution_event_count"], 1)
        self.assertEqual(snapshot["paper_state"]["positions"], [])
        event = snapshot["paper_state"]["recent_order_events"][0]
        self.assertEqual(event["event_type"], "paper_order_simulated")
        self.assertEqual(event["metadata"]["noop_reason"], "exit_long_without_position")
        self.assertEqual(event["metadata"]["computed_quantity"], 0.0)
        self.assertEqual(event["metadata"]["position_quantity"], 0.0)
        self.assertEqual(event["metadata"]["exit_direction"], "LONG")
        self.assertEqual(event["metadata"]["price"], 600.0)

        noop_events = [event for event in telemetry.events if event["event_type"] == "paper_order_simulated"]
        fill_events = [event for event in telemetry.events if event["event_type"] == "paper_fill_simulated"]
        pnl_events = [event for event in telemetry.events if event["event_type"] == "pnl_snapshot"]
        self.assertEqual(len(noop_events), 1)
        self.assertEqual(fill_events, [])
        self.assertEqual(noop_events[0]["metrics"]["computed_quantity"], 0.0)
        self.assertEqual(noop_events[0]["metadata"]["alpha_source"], "quant_drawdown_exit")
        self.assertEqual(pnl_events, [])
        self.assertEqual(snapshot["paper_state"]["performance_telemetry"]["code"], "performance_no_fills")

    def test_sell_long_without_position_liquidate_records_noop_without_fill(self):
        signal = self._signal()
        signal.update(
            {
                "signal_id": "quant-sell-long-empty-001",
                "strategy_id": "strategy-quant-sell-empty",
                "symbol": "CRM.US",
                "action": "SELL",
                "direction": "LONG",
                "quantity": 0,
                "quantity_type": "SHARES",
                "source_worker": "mock-quant-close-normalizer",
                "metadata": {
                    "alpha_source": "quant_stop_exit",
                    "confidence_score": 0.86,
                    "market_data": {"close": 240.0},
                },
            }
        )
        store = InMemoryPendingSignalStore([signal])
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=store,
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        snapshot = service.drain_once()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["paper_state"]["processed_signal_count"], 1)
        self.assertEqual(snapshot["paper_state"]["execution_event_count"], 1)
        self.assertEqual(snapshot["paper_state"]["positions"], [])
        event = snapshot["paper_state"]["recent_order_events"][0]
        self.assertEqual(event["event_type"], "paper_order_simulated")
        self.assertEqual(event["action"], "liquidate_without_position_noop")
        self.assertEqual(event["metadata"]["noop_reason"], "liquidate_without_position")
        self.assertEqual(event["metadata"]["requested_quantity"], 0.0)
        self.assertEqual(event["metadata"]["computed_quantity"], 0.0)
        self.assertEqual(event["metadata"]["position_quantity"], 0.0)
        self.assertEqual(event["metadata"]["quantity_type"], "SHARES")
        self.assertEqual(event["metadata"]["price"], 240.0)

        noop_events = [event for event in telemetry.events if event["event_type"] == "paper_order_simulated"]
        fill_events = [event for event in telemetry.events if event["event_type"] == "paper_fill_simulated"]
        pnl_events = [event for event in telemetry.events if event["event_type"] == "pnl_snapshot"]
        self.assertEqual(len(noop_events), 1)
        self.assertEqual(fill_events, [])
        self.assertEqual(noop_events[0]["metrics"]["requested_quantity"], 0.0)
        self.assertEqual(noop_events[0]["metrics"]["computed_quantity"], 0.0)
        self.assertEqual(pnl_events, [])
        self.assertEqual(snapshot["paper_state"]["performance_telemetry"]["code"], "performance_no_fills")

    def test_set_holdings_no_delta_records_noop_without_fill(self):
        signal = self._signal()
        signal.update(
            {
                "signal_id": "quant-percent-close-empty-001",
                "strategy_id": "strategy-quant-percent-empty",
                "symbol": "NFLX.US",
                "action": "SELL",
                "direction": "LONG",
                "quantity": 0.50,
                "quantity_type": "PERCENT_PORTFOLIO",
                "source_worker": "mock-quant-percent-close-normalizer",
                "metadata": {
                    "alpha_source": "quant_percent_close",
                    "confidence_score": 0.92,
                    "market_data": {"close": 500.0},
                },
            }
        )
        store = InMemoryPendingSignalStore([signal])
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=store,
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        snapshot = service.drain_once()

        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["paper_state"]["processed_signal_count"], 1)
        self.assertEqual(snapshot["paper_state"]["execution_event_count"], 1)
        self.assertEqual(snapshot["paper_state"]["positions"], [])
        event = snapshot["paper_state"]["recent_order_events"][0]
        self.assertEqual(event["event_type"], "paper_order_simulated")
        self.assertEqual(event["action"], "set_holdings_no_delta_noop")
        self.assertEqual(event["metadata"]["noop_reason"], "set_holdings_no_delta")
        self.assertEqual(event["metadata"]["requested_quantity"], 0.5)
        self.assertEqual(event["metadata"]["computed_quantity"], 0.0)
        self.assertEqual(event["metadata"]["position_quantity"], 0.0)
        self.assertEqual(event["metadata"]["target_quantity"], 0.0)
        self.assertEqual(event["metadata"]["target_percent"], 0.0)
        self.assertEqual(event["metadata"]["quantity_type"], "PERCENT_PORTFOLIO")
        self.assertEqual(event["metadata"]["price"], 500.0)

        noop_events = [event for event in telemetry.events if event["event_type"] == "paper_order_simulated"]
        fill_events = [event for event in telemetry.events if event["event_type"] == "paper_fill_simulated"]
        pnl_events = [event for event in telemetry.events if event["event_type"] == "pnl_snapshot"]
        self.assertEqual(len(noop_events), 1)
        self.assertEqual(fill_events, [])
        self.assertEqual(noop_events[0]["metrics"]["requested_quantity"], 0.5)
        self.assertEqual(noop_events[0]["metrics"]["computed_quantity"], 0.0)
        self.assertEqual(pnl_events, [])
        self.assertEqual(snapshot["paper_state"]["performance_telemetry"]["code"], "performance_no_fills")

    def test_snapshot_without_drain_reports_truthful_ready_state(self):
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore(),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([]),
            telemetry_emitter=_FakeTelemetryEmitter(),
            poll_interval_seconds=3600,
        )

        snapshot = service.snapshot()

        self.assertTrue(snapshot["paper_execution_ready"])
        self.assertTrue(snapshot["signal_consumer_ready"])
        self.assertEqual(snapshot["binding_lookup"]["resolved"], False)
        self.assertEqual(snapshot["paper_state"]["processed_signal_count"], 0)
        self.assertEqual(snapshot["paper_state"]["execution_event_count"], 0)

    def test_drain_once_requires_runtime_binding_before_execution(self):
        store = InMemoryPendingSignalStore([self._signal()])
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=store,
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
        )

        snapshot = service.drain_once()

        self.assertEqual(snapshot["status"], "degraded")
        self.assertIn("RuntimeBinding is required", snapshot["paper_state"]["last_error"])
        self.assertEqual(snapshot["paper_state"]["processed_signal_count"], 0)
        self.assertEqual(snapshot["paper_state"]["execution_event_count"], 0)
        self.assertEqual(snapshot["paper_state"]["positions"], [])
        self.assertEqual(telemetry.events, [])

    def test_runtime_state_pool_scope_mismatch_is_rejected(self):
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore(),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=_FakeTelemetryEmitter(),
            poll_interval_seconds=3600,
        )

        violation = service.pool_access_violation("pool-other")

        self.assertIsNotNone(violation)
        assert violation is not None
        self.assertEqual(violation["status"], "blocked")
        self.assertEqual(violation["error"], "capital_pool_scope_mismatch")
        self.assertEqual(violation["runtime_capital_pool_id"], "pool-paper")
        self.assertIsNone(service.pool_access_violation("pool-paper"))

    def test_http_runtime_state_pool_scope_mismatch_returns_403(self):
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore(),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=_FakeTelemetryEmitter(),
            poll_interval_seconds=3600,
        )
        with patch(
            "services.execution.lean_runtime.paper_runtime.get_service",
            return_value=service,
        ):
            server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{server.server_port}"
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    urllib.request.urlopen(
                        f"{base_url}/api/runtime/state?capital_pool_id=pool-other",
                        timeout=2,
                    )

                self.assertEqual(raised.exception.code, 403)
                payload = json.loads(raised.exception.read().decode("utf-8"))
                self.assertEqual(payload["error"], "capital_pool_scope_mismatch")
                self.assertEqual(payload["runtime_capital_pool_id"], "pool-paper")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_http_runtime_adapter_does_not_expose_kill_switch_dispatch(self):
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore(),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=_FakeTelemetryEmitter(),
            poll_interval_seconds=3600,
        )
        with patch(
            "services.execution.lean_runtime.paper_runtime.get_service",
            return_value=service,
        ):
            server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{server.server_port}"
                request = urllib.request.Request(
                    f"{base_url}/api/kill-switch/dispatch",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    urllib.request.urlopen(request, timeout=2)

                self.assertEqual(raised.exception.code, 404)
                payload = json.loads(raised.exception.read().decode("utf-8"))
                self.assertEqual(payload["status"], "not_found")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_guarded_paper_bracket_order_event_is_submitted_to_paper_broker(self):
        signal = self._signal()
        signal["metadata"] = {
            "risk_parameters": {
                "stop_loss_pct": 0.02,
                "take_profit_pct": 0.05,
            }
        }
        store = InMemoryPendingSignalStore([signal])
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=store,
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        snapshot = service.drain_once()

        events = snapshot["paper_state"]["recent_order_events"]
        bracket_events = [event for event in events if event["event_type"] == "bracket_order_logged"]
        self.assertEqual(len(bracket_events), 1)
        self.assertEqual(bracket_events[0]["broker_submission_status"], "submitted_to_broker")
        self.assertTrue(bracket_events[0]["submitted_to_broker"])
        self.assertEqual(bracket_events[0]["metadata"]["signal_id"], "signal-001")
        self.assertEqual(bracket_events[0]["metadata"]["guard_stage"], "paper")
        self.assertTrue(snapshot["paper_state"]["bracket_order_execution_enabled"])
        self.assertEqual(snapshot["paper_state"]["bracket_order_execution_stage"], "paper")
        self.assertEqual(len(snapshot["paper_state"]["open_bracket_orders"]), 2)

        telemetry_bracket_events = [
            event for event in telemetry.events if event["event_type"] == "bracket_order_logged"
        ]
        self.assertEqual(len(telemetry_bracket_events), 1)
        self.assertEqual(
            telemetry_bracket_events[0]["metadata"]["broker_submission_status"],
            "submitted_to_broker",
        )
        self.assertEqual(
            telemetry_bracket_events[0]["metrics"]["action"],
            "bracket_submitted_to_broker",
        )
        self.assertTrue(telemetry_bracket_events[0]["metadata"]["submitted_to_broker"])
        self.assertTrue(telemetry_bracket_events[0]["metrics"]["submitted_to_broker"])

    def test_bracket_order_guard_disabled_remains_logged_only(self):
        signal = self._signal()
        signal["metadata"] = {
            "risk_parameters": {
                "stop_loss_pct": 0.02,
                "take_profit_pct": 0.05,
            }
        }
        store = InMemoryPendingSignalStore([signal])
        telemetry = _FakeTelemetryEmitter()
        with patch.dict(os.environ, {"PANTHEON_BRACKET_ORDER_EXECUTION_ENABLED": "false"}):
            service = PaperRuntimeService(
                store=store,
                identity=self._identity(),
                runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
                telemetry_emitter=telemetry,
                poll_interval_seconds=3600,
                max_batch_size=10,
            )

        snapshot = service.drain_once()

        events = snapshot["paper_state"]["recent_order_events"]
        bracket_events = [event for event in events if event["event_type"] == "bracket_order_logged"]
        self.assertEqual(len(bracket_events), 1)
        self.assertEqual(bracket_events[0]["broker_submission_status"], "logged_only")
        self.assertFalse(bracket_events[0]["submitted_to_broker"])
        self.assertFalse(snapshot["paper_state"]["bracket_order_execution_enabled"])
        self.assertEqual(snapshot["paper_state"]["open_bracket_orders"], [])

        telemetry_bracket_events = [
            event for event in telemetry.events if event["event_type"] == "bracket_order_logged"
        ]
        self.assertEqual(len(telemetry_bracket_events), 1)
        self.assertEqual(telemetry_bracket_events[0]["metrics"]["action"], "bracket_logged_only")
        self.assertFalse(telemetry_bracket_events[0]["metadata"]["submitted_to_broker"])

    def test_runtime_telemetry_emitter_builds_canonical_paper_heartbeat(self):
        binding = self._binding()
        binding.update(
            {
                "engine_bridge_repo": "ajoe734/pantheon-lean.git",
                "engine_bridge_path": "pantheon/lean",
                "engine_bridge_commit": "abc1234",
                "runtime_adapter_version": "0.1.0",
                "context_source": "launch_manifest",
            }
        )
        emitter = RuntimeTelemetryEmitter(self._identity(), _FakeBindingResolver(binding))

        event = emitter.build_event(
            "heartbeat",
            {"heartbeat": 1},
            metadata={"runtime_package": "paper_execution_runtime"},
            event_id=str(uuid.uuid4()),
            created_at="2026-05-01T00:00:00Z",
        )

        self.assertIsNotNone(event)
        self.assertEqual(event["event_type"], "heartbeat")
        self.assertEqual(event["execution_mode"], "paper")
        self.assertEqual(event["deployment_stage"], "paper")
        self.assertEqual(event["binding_id"], binding["binding_id"])
        self.assertEqual(event["plan_id"], "plan-paper")
        self.assertEqual(event["target"]["artifact_type"], "execution_bundle")
        self.assertNotIn("engine_bridge_repo", event["metadata"])
        self.assertNotIn("engine_bridge_commit", event["metadata"])

    def test_reproduces_zero_authoritative_sessions_when_binding_never_resolves(self):
        """LOOP-L08-L09-RUNTIME-PAPER-OWNERS-001 reproduction of root-cause
        mechanism #2 recorded in docs/deployment/evidence/
        LOOP-L08-PERSONA-PROVISIONING-RECONCILE-001/evidence.json:
        list_authoritative_paper_runtime_monitoring_sessions() returned 0
        sessions because no worker had an active RuntimeBinding to publish a
        heartbeat against. When RuntimeBindingResolver.resolve() cannot
        resolve any binding (no active RuntimeBinding exists for this
        runtime), emit_heartbeat must return False and must never fabricate
        a heartbeat payload or a default binding identifier -- so no
        monitoring session is ever created downstream from a worker that has
        nothing to report."""

        class _UnresolvedBindingResolver:
            def resolve(self):
                return None

        identity = replace(self._identity(), telemetry_url="http://telemetry.test")
        emitter = RuntimeTelemetryEmitter(identity, _UnresolvedBindingResolver())
        self.assertTrue(emitter.enabled)

        with patch("urllib.request.urlopen") as urlopen:
            emitted = emitter.emit_heartbeat()

        self.assertFalse(emitted)
        urlopen.assert_not_called()

        event = emitter.build_event("heartbeat", {"heartbeat": 1})
        self.assertIsNone(event)

    def test_runtime_telemetry_emitter_authenticates_ingest_tenant(self):
        identity = replace(
            self._identity(),
            telemetry_url="http://telemetry.test",
        )
        response = MagicMock()
        response.__enter__.return_value.status = 202
        with patch.dict(
            os.environ,
            {
                "PANTHEON_TELEMETRY_SERVICE_TOKEN": "telemetry-service-secret",
                "PANTHEON_TENANT_ID": "tenant-paper",
            },
        ):
            emitter = RuntimeTelemetryEmitter(
                identity,
                _FakeBindingResolver(self._binding()),
            )
        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            emitted = emitter.emit_heartbeat()

        self.assertTrue(emitted)
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.get_header("Authorization"),
            "Bearer telemetry-service-secret",
        )
        self.assertEqual(request.get_header("X-tenant-id"), "tenant-paper")

    def test_runtime_telemetry_emitter_carries_binding_effective_boundary(self):
        binding = self._binding()
        binding["effective_at"] = "2026-07-14T10:00:00Z"
        emitter = RuntimeTelemetryEmitter(
            self._identity(),
            _FakeBindingResolver(binding),
        )

        event = emitter.build_event("heartbeat", {"heartbeat": 1})

        self.assertEqual(
            event["metadata"]["runtime_binding_effective_at"],
            "2026-07-14T10:00:00Z",
        )

    def test_runtime_telemetry_emitter_carries_persona_from_binding_metadata(self):
        binding = self._binding()
        binding["metadata"] = {
            "persona_id": "persona-binding-authority",
            "sponsor_persona_id": "persona-binding-authority",
        }
        identity = replace(self._identity(), persona_id=None)
        emitter = RuntimeTelemetryEmitter(identity, _FakeBindingResolver(binding))

        event = emitter.build_event(
            "heartbeat",
            {"heartbeat": 1},
            metadata={"persona_id": "persona-signal-heuristic"},
        )

        self.assertIsNotNone(event)
        self.assertEqual(
            event["authority_refs"]["persona_id"],
            "persona-binding-authority",
        )
        self.assertEqual(event["metadata"]["persona_id"], "persona-binding-authority")

    def test_runtime_telemetry_emitter_build_event_propagates_correlation_envelope(self):
        from services.trade_journey.correlation_envelope import mint_trade_envelope

        incoming = mint_trade_envelope(
            {"tenant_id": "tenant-1", "environment": "paper"},
            producer="control_plane.signal",
        )
        emitter = RuntimeTelemetryEmitter(self._identity(), _FakeBindingResolver(self._binding()))

        event = emitter.build_event(
            "heartbeat",
            {"heartbeat": 1},
            metadata={"correlation_envelope": incoming},
        )

        self.assertIsNotNone(event)
        outgoing = event["correlation_envelope"]
        self.assertEqual(outgoing["journey_id"], incoming["journey_id"])
        self.assertEqual(outgoing["causation_event_id"], incoming["event_id"])
        self.assertEqual(outgoing["producer"], "execution.paper_runtime")

    def test_runtime_telemetry_emitter_rejects_non_paper_stage(self):
        binding = self._binding()
        binding["deployment_mode"] = "live"
        emitter = RuntimeTelemetryEmitter(self._identity(), _FakeBindingResolver(binding))

        event = emitter.build_event("heartbeat", {"heartbeat": 1})

        self.assertIsNone(event)
        self.assertEqual(emitter.snapshot()["failed"], 1)
        self.assertIn("deployment_stage='paper'", emitter.snapshot()["last_error"])

    def test_bracket_order_event_carries_verifiable_entry_price_and_leg_prices(self):
        """bracket_order_logged metadata must carry entry_price and deterministic leg prices for audit."""
        signal = self._signal()
        signal["metadata"] = {
            "risk_parameters": {
                "stop_loss_pct": 0.02,
                "take_profit_pct": 0.05,
            }
        }
        store = InMemoryPendingSignalStore([signal])
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=store,
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        snapshot = service.drain_once()

        events = snapshot["paper_state"]["recent_order_events"]
        bracket_events = [e for e in events if e["event_type"] == "bracket_order_logged"]
        self.assertEqual(len(bracket_events), 1)
        meta = bracket_events[0]["metadata"]

        self.assertIn("entry_price", meta)
        self.assertGreater(meta["entry_price"], 0)

        self.assertIn("legs", meta)
        self.assertEqual(len(meta["legs"]), 2)
        leg_types = {leg["leg_type"] for leg in meta["legs"]}
        self.assertEqual(leg_types, {"stop_loss", "take_profit"})

        # PaperExecutionAlgorithm default_price=100; stop 2% → 98.0, tp 5% → 105.0
        stop_leg = next(l for l in meta["legs"] if l["leg_type"] == "stop_loss")
        tp_leg = next(l for l in meta["legs"] if l["leg_type"] == "take_profit")
        self.assertAlmostEqual(stop_leg["stop_price"], 98.0, places=4)
        self.assertAlmostEqual(tp_leg["limit_price"], 105.0, places=4)

    def test_legacy_direct_journey_publisher_is_disabled_by_default(self):
        signal = self._signal()
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([signal]),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=_FakeTelemetryEmitter(),
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        with patch("urllib.request.urlopen") as urlopen:
            service.drain_once()

        urlopen.assert_not_called()

    @patch.dict(
        "os.environ",
        {"PANTHEON_LEGACY_JOURNEY_BFF_PUBLISH_ENABLED": "true"},
    )
    def test_legacy_direct_journey_publisher_fails_closed_and_cannot_revive(self):
        signal = self._signal()
        signal["signal_id"] = "sig-12345"
        store = InMemoryPendingSignalStore([signal])
        telemetry = _FakeTelemetryEmitter()
        with self.assertRaises(RuntimeError) as ctx:
            PaperRuntimeService(
                store=store,
                identity=self._identity(),
                runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
                telemetry_emitter=telemetry,
                poll_interval_seconds=3600,
                max_batch_size=10,
            )
        self.assertIn("PANTHEON_LEGACY_JOURNEY_BFF_PUBLISH_ENABLED is retired", str(ctx.exception))
        self.assertIn("/bff/management/trade-journeys/events", str(ctx.exception))

    def test_canonical_lifecycle_telemetry_preserves_identity_and_committed_position(self):
        from unittest.mock import MagicMock

        from services.execution.lean_runtime.signal_producer import build_decision_signals

        binding = self._binding()
        binding["tenant_id"] = "tenant-paper"
        binding["metadata"] = {"persona_id": "persona-paper-ops"}
        now = self._signal()["timestamp"]
        [signal] = build_decision_signals(
            {
                "decision_id": "decision-canonical-001",
                "signal_id": "signal-canonical-001",
                "strategy_id": "strategy-paper",
                "timestamp": now,
                "tenant_id": "tenant-paper",
                "environment": "paper",
                "symbol": "AAPL.US",
                "action": "BUY",
                "direction": "LONG",
                "quantity": 10,
                "quantity_type": "SHARES",
                "run_id": "run-canonical-001",
            },
            binding_id=binding["binding_id"],
            runtime_id=binding["runtime_id"],
        )
        captured = []

        def fake_urlopen(request, timeout=None):
            captured.append((request.full_url, json.loads(request.data.decode("utf-8"))))
            response = MagicMock()
            response.status = 202
            response.__enter__.return_value = response
            return response

        with patch.dict(os.environ, {"PANTHEON_TELEMETRY_URL": "http://telemetry:8080"}):
            identity = self._identity()
            telemetry = RuntimeTelemetryEmitter(
                identity,
                _FakeBindingResolver(binding),
            )
            service = PaperRuntimeService(
                store=InMemoryPendingSignalStore([signal]),
                identity=identity,
                runtime_manager_client=_FakeRuntimeManagerClient([binding]),
                telemetry_emitter=telemetry,
                poll_interval_seconds=3600,
                max_batch_size=10,
            )
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                service.drain_once()
                service._consumer.flush_rebalance(signal["run_id"], service._algo)

        self.assertFalse(
            any("/bff/management/trade-journeys/events" in url for url, _ in captured)
        )
        lifecycle = [
            payload
            for _, payload in captured
            if payload["event_type"]
            in {
                "signal_generation",
                "trade_decision",
                "risk_evaluation",
                "order_submitted",
                "order_accepted",
                "paper_fill_simulated",
                "position_snapshot",
            }
        ]
        self.assertEqual(
            [event["event_type"] for event in lifecycle],
            [
                "signal_generation",
                "trade_decision",
                "risk_evaluation",
                "order_submitted",
                "order_accepted",
                "paper_fill_simulated",
                "position_snapshot",
            ],
        )
        from jsonschema import Draft7Validator, FormatChecker

        telemetry_schema = json.loads(
            (
                Path(__file__).resolve().parents[2]
                / "telemetry"
                / "telemetry_event.schema.json"
            ).read_text(encoding="utf-8")
        )
        validator = Draft7Validator(
            telemetry_schema,
            format_checker=FormatChecker(),
        )
        for event in lifecycle:
            self.assertEqual(list(validator.iter_errors(event)), [])
        self.assertEqual(
            [event["sequence_no"] for event in lifecycle],
            [1, 2, 3, 4, 5, 6, 7],
        )
        self.assertEqual(
            lifecycle[0]["causal_parent_id"],
            signal["correlation_envelope"]["event_id"],
        )
        self.assertEqual(
            [event["causal_parent_id"] for event in lifecycle[1:]],
            [event["event_id"] for event in lifecycle[:-1]],
        )
        self.assertEqual(len({event["event_id"] for event in lifecycle}), 7)
        for event in lifecycle:
            self.assertEqual(str(uuid.UUID(event["event_id"])), event["event_id"])
            self.assertEqual(event["authority_refs"]["persona_id"], "persona-paper-ops")
            self.assertEqual(event["metadata"]["persona_id"], "persona-paper-ops")
        self.assertEqual(
            {event["journey_id"] for event in lifecycle},
            {signal["journey_id"]},
        )
        self.assertEqual(
            {event["run_id"] for event in lifecycle},
            {"run-canonical-001"},
        )
        self.assertEqual(
            {event["loop_run_id"] for event in lifecycle},
            {"lr-run-canonical-001"},
        )
        self.assertEqual(lifecycle[3]["order_id"], lifecycle[5]["order_id"])
        self.assertTrue(lifecycle[6]["metadata"]["ledger_committed"])
        self.assertEqual(lifecycle[6]["position_qty"], 10.0)

    def test_multiple_committed_fills_get_unique_occurrence_ids_and_sequences(self):
        from services.execution.lean_runtime.signal_producer import build_decision_signals

        binding = self._binding()
        now = self._signal()["timestamp"]
        [signal] = build_decision_signals(
            {
                "decision_id": "decision-multi-fill",
                "signal_id": "signal-multi-fill",
                "strategy_id": "strategy-paper",
                "timestamp": now,
                "tenant_id": "tenant-paper",
                "environment": "paper",
                "symbol": "AAPL.US",
                "action": "BUY",
                "direction": "LONG",
                "quantity": 1,
                "quantity_type": "SHARES",
                "run_id": "run-multi-fill",
            },
            binding_id=binding["binding_id"],
            runtime_id=binding["runtime_id"],
        )
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore(),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([binding]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        service._algo.RecordSignalProcessed(signal)
        service._algo.SetCurrentSignalContext(
            {
                "signal_id": signal["signal_id"],
                "strategy_id": signal["strategy_id"],
                "run_id": signal["run_id"],
                "binding_id": signal["binding_id"],
                "correlation_envelope": signal["correlation_envelope"],
            }
        )
        service._algo.MarketOrder("AAPL", 1)
        service._algo.MarketOrder("AAPL", 2)

        lifecycle = [
            event
            for event in telemetry.events
            if event["event_type"]
            in {
                "signal_generation",
                "trade_decision",
                "risk_evaluation",
                "order_submitted",
                "order_accepted",
                "paper_fill_simulated",
                "position_snapshot",
            }
        ]
        self.assertEqual(
            [event["event_type"] for event in lifecycle],
            [
                "signal_generation",
                "trade_decision",
                "risk_evaluation",
                "order_submitted",
                "order_accepted",
                "paper_fill_simulated",
                "position_snapshot",
                "risk_evaluation",
                "order_submitted",
                "order_accepted",
                "paper_fill_simulated",
                "position_snapshot",
            ],
        )
        self.assertEqual(
            [event["metadata"]["sequence_no"] for event in lifecycle],
            [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12],
        )
        ids = [event["event_id"] for event in lifecycle]
        self.assertEqual(len(set(ids)), 12)
        self.assertEqual(
            {
                event["metadata"]["risk_decision_id"]
                for event in lifecycle
                if event["event_type"] == "risk_evaluation"
            },
            {f"paper-risk-{signal['signal_id']}"},
        )
        self.assertEqual(
            [event["metadata"]["causal_parent_id"] for event in lifecycle[1:]],
            ids[:-1],
        )

    def test_unacknowledged_order_retains_fill_and_position_in_durable_chain(self):
        from services.execution.lean_runtime.signal_producer import build_decision_signals

        class RejectOrderTelemetry(_FakeTelemetryEmitter):
            def emit_payload(self, payload):
                captured = json.loads(json.dumps(dict(payload)))
                self.events.append(captured)
                return captured["event_type"] != "order_submitted"

        binding = self._binding()
        now = self._signal()["timestamp"]
        [signal] = build_decision_signals(
            {
                "decision_id": "decision-reject-order-ack",
                "signal_id": "signal-reject-order-ack",
                "strategy_id": "strategy-paper",
                "timestamp": now,
                "tenant_id": "tenant-paper",
                "environment": "paper",
                "symbol": "AAPL.US",
                "action": "BUY",
                "direction": "LONG",
                "quantity": 1,
                "quantity_type": "SHARES",
                "run_id": "run-reject-order-ack",
            },
            binding_id=binding["binding_id"],
            runtime_id=binding["runtime_id"],
        )
        telemetry = RejectOrderTelemetry()
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([signal]),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([binding]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        service.drain_once()
        service._consumer.flush_rebalance(signal["run_id"], service._algo)

        attempted_chain = [
            event
            for event in telemetry.events
            if event["event_type"]
            in {
                "signal_generation",
                "trade_decision",
                "risk_evaluation",
                "order_submitted",
                "order_accepted",
                "paper_fill_simulated",
                "position_snapshot",
            }
        ]
        self.assertEqual(
            [event["event_type"] for event in attempted_chain],
            [
                "signal_generation",
                "trade_decision",
                "risk_evaluation",
                "order_submitted",
            ],
        )
        self.assertNotIn(
            "paper_fill_simulated",
            [event["event_type"] for event in telemetry.events],
        )
        self.assertNotIn(
            "position_snapshot",
            [event["event_type"] for event in telemetry.events],
        )
        durable_state = json.loads(
            Path(os.environ["PANTHEON_LIFECYCLE_OUTBOX_PATH"]).read_text(
                encoding="utf-8"
            )
        )
        pending = durable_state["pending"]
        self.assertEqual(
            [record["payload"]["event_type"] for record in pending],
            [
                "order_submitted",
                "order_accepted",
                "paper_fill_simulated",
                "position_snapshot",
            ],
        )
        self.assertEqual(
            [record["sequence_no"] for record in pending],
            [4, 5, 6, 7],
        )
        self.assertNotIn(signal["journey_id"], service._blocked_lifecycle_chains)
        self.assertEqual(service.snapshot()["lifecycle_outbox"]["pending_count"], 4)

    def test_lifecycle_outbox_admits_entire_chain_before_failed_network_send(self):
        class FailBeforeSendTelemetry(_FakeTelemetryEmitter):
            def __init__(self):
                super().__init__()
                self.attempts = []

            def emit_payload(self, payload):
                self.attempts.append(json.loads(json.dumps(dict(payload))))
                return False

        binding = self._binding()
        signal = self._canonical_signal(binding, "failure-before-send")
        telemetry = FailBeforeSendTelemetry()
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([signal]),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([binding]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        service.drain_once()
        service._consumer.flush_rebalance(signal["run_id"], service._algo)

        state = json.loads(
            Path(os.environ["PANTHEON_LIFECYCLE_OUTBOX_PATH"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            [record["payload"]["event_type"] for record in state["pending"]],
            [
                "signal_generation",
                "trade_decision",
                "risk_evaluation",
                "order_submitted",
                "order_accepted",
                "paper_fill_simulated",
                "position_snapshot",
            ],
        )
        self.assertEqual(
            [record["sequence_no"] for record in state["pending"]],
            [1, 2, 3, 4, 5, 6, 7],
        )
        self.assertEqual(len(telemetry.attempts), 1)
        self.assertEqual(telemetry.attempts[0], state["pending"][0]["payload"])
        self.assertEqual(service.snapshot()["status"], "ok")
        self.assertIsNotNone(
            service.snapshot()["lifecycle_outbox"]["delivery_error"]
        )

    def test_start_does_not_synchronously_replay_lifecycle_backlog(self):
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore(),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=_FakeTelemetryEmitter(),
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        with (
            patch.object(service, "_run_loop", return_value=None),
            patch.object(
                service,
                "_flush_lifecycle_outbox",
                side_effect=AssertionError("startup must not replay synchronously"),
            ),
        ):
            service.start()
            service.stop()

    def test_start_emits_heartbeat_before_background_lifecycle_replay(self):
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore(),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=_FakeTelemetryEmitter(),
            poll_interval_seconds=3600,
            max_batch_size=10,
        )
        calls = []

        with (
            patch.object(
                service,
                "_maybe_emit_heartbeat",
                side_effect=lambda: calls.append("heartbeat"),
            ),
            patch.object(
                service,
                "_run_loop",
                side_effect=lambda: calls.append("replay") or True,
            ),
        ):
            service.start()
            service.stop()

        self.assertEqual(calls[:2], ["heartbeat", "replay"])

    def test_lifecycle_replay_does_not_block_runtime_snapshot(self):
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore(),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=_FakeTelemetryEmitter(),
            poll_interval_seconds=3600,
            max_batch_size=10,
        )
        replay_started = threading.Event()
        release_replay = threading.Event()

        def slow_replay():
            replay_started.set()
            release_replay.wait(timeout=10)
            return True

        snapshot_box: dict = {}
        snapshot_done = threading.Event()

        def take_snapshot():
            snapshot_box["value"] = service.snapshot()
            snapshot_done.set()

        with patch.object(service, "_flush_lifecycle_outbox", side_effect=slow_replay):
            worker = threading.Thread(target=service.drain_once)
            worker.start()
            self.assertTrue(replay_started.wait(timeout=5))
            # Event proof: the snapshot completes while the replay is still held. A snapshot
            # that waited on the replay could only finish after release_replay, so
            # snapshot_done would stay unset here (the wait is a hang guard, not a bound).
            reader = threading.Thread(target=take_snapshot)
            reader.start()
            snapshot_done.wait(timeout=3)
            finished_while_replay_held = snapshot_done.is_set() and not release_replay.is_set()
            release_replay.set()
            worker.join(timeout=10)
            reader.join(timeout=10)

        self.assertFalse(worker.is_alive())
        self.assertTrue(finished_while_replay_held)
        self.assertEqual(snapshot_box["value"]["runtime_package"], "paper_execution_runtime")

    def test_dedicated_heartbeat_continues_while_replay_is_blocked(self):
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore(),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )
        replay_started = threading.Event()
        release_replay = threading.Event()
        heartbeat_seen = threading.Condition()
        blocked_heartbeats = []
        original_emit_heartbeat = telemetry.emit_heartbeat
        # Bounded waits only: generous so CI load cannot flake the test, and
        # each one ends the test early once its condition holds.
        wait_timeout = 30

        def slow_replay():
            replay_started.set()
            release_replay.wait(timeout=wait_timeout * 2)
            return True

        def counting_emit_heartbeat(*args, **kwargs):
            emitted = original_emit_heartbeat(*args, **kwargs)
            with heartbeat_seen:
                # Only heartbeats emitted after the drain thread entered the
                # blocked replay and before it was released count here, so
                # they can only come from the dedicated heartbeat thread.
                if replay_started.is_set() and not release_replay.is_set():
                    blocked_heartbeats.append(emitted)
                heartbeat_seen.notify_all()
            return emitted

        telemetry.emit_heartbeat = counting_emit_heartbeat

        with (
            patch.dict(
                os.environ,
                {"PANTHEON_RUNTIME_HEARTBEAT_INTERVAL_SECONDS": "1"},
            ),
            patch.object(service, "_flush_lifecycle_outbox", side_effect=slow_replay),
        ):
            try:
                service.start()
                self.assertTrue(replay_started.wait(timeout=wait_timeout))
                with heartbeat_seen:
                    saw_two = heartbeat_seen.wait_for(
                        lambda: len(blocked_heartbeats) >= 2,
                        timeout=wait_timeout,
                    )
                self.assertTrue(
                    saw_two,
                    f"expected 2 heartbeats while replay was blocked, saw {len(blocked_heartbeats)}",
                )
            finally:
                release_replay.set()
                service.stop()

    def _cadence_service(self, telemetry):
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore(),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=1,
            max_batch_size=10,
        )
        clock = {"t": 1000.0}
        service._heartbeat_clock = lambda: clock["t"]
        return service, clock

    def test_heartbeat_cadence_follows_interval_not_poll(self):
        telemetry = _FakeTelemetryEmitter()
        service, clock = self._cadence_service(telemetry)
        stamps = []
        with patch.dict(os.environ, {"PANTHEON_RUNTIME_HEARTBEAT_INTERVAL_SECONDS": "15"}):
            for _ in range(301):  # five idle minutes, 1 s poll, first call at t=0
                before = len(telemetry.events)
                service._maybe_emit_heartbeat()
                if len(telemetry.events) > before:
                    stamps.append(clock["t"])
                clock["t"] += 1.0
        self.assertIn(len(stamps), (20, 21))
        self.assertEqual(stamps[0], 1000.0)
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        self.assertLessEqual(max(gaps), 15.0 + 1.0)
        # many callers in the same instant still emit once
        n = len(telemetry.events)
        service._maybe_emit_heartbeat()
        service._maybe_emit_heartbeat()
        self.assertEqual(len(telemetry.events), n)

    def test_failed_heartbeat_emit_does_not_advance_interval(self):
        telemetry = _FakeTelemetryEmitter()
        service, clock = self._cadence_service(telemetry)
        results = [False, True]
        calls = []

        def emit_heartbeat(metadata=None, extra_metrics=None):
            calls.append(clock["t"])
            return results.pop(0)

        telemetry.emit_heartbeat = emit_heartbeat
        service._maybe_emit_heartbeat()
        clock["t"] += 1.0
        service._maybe_emit_heartbeat()
        clock["t"] += 1.0
        service._maybe_emit_heartbeat()
        self.assertEqual(len(calls), 2)

    def _types(self, telemetry):
        return [e["event_type"] for e in telemetry.events]

    def test_heartbeat_is_liveness_only_and_state_snapshot_sent_on_change(self):
        telemetry = _FakeTelemetryEmitter()
        service, clock = self._cadence_service(telemetry)
        service._maybe_emit_heartbeat()
        self.assertEqual(self._types(telemetry), ["heartbeat", "runtime_state_snapshot"])
        hb = telemetry.events[0]["metadata"]
        self.assertNotIn("performance_telemetry", hb)
        self.assertNotIn("member_virtual_books", hb)
        self.assertIn("runtime_heartbeat", hb)
        # Unchanged state: heartbeat only.
        clock["t"] += 15.0
        service._maybe_emit_heartbeat()
        self.assertEqual(
            self._types(telemetry),
            ["heartbeat", "runtime_state_snapshot", "heartbeat"],
        )
        # Changed state: one new snapshot carrying it.
        service._performance_telemetry = {"status": "changed", "code": "x"}
        clock["t"] += 15.0
        service._maybe_emit_heartbeat()
        self.assertEqual(self._types(telemetry)[-2:], ["heartbeat", "runtime_state_snapshot"])
        self.assertEqual(
            telemetry.events[-1]["metadata"]["performance_telemetry"]["status"], "changed"
        )

    def test_failed_state_snapshot_is_retried_next_tick(self):
        telemetry = _FakeTelemetryEmitter()
        service, clock = self._cadence_service(telemetry)
        results = [False, True]
        sent = []

        def emit_snapshot(metadata=None):
            sent.append(metadata["state_digest"])
            return results.pop(0)

        telemetry.emit_runtime_state_snapshot = emit_snapshot
        service._maybe_emit_heartbeat()
        clock["t"] += 15.0
        service._maybe_emit_heartbeat()
        clock["t"] += 15.0
        service._maybe_emit_heartbeat()
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1])

    # --- PAPER-RUNTIME-STATE-SNAPSHOT-CHANGE-DETECTION-20261118 ---

    def _count(self, telemetry, event_type):
        return self._types(telemetry).count(event_type)

    def _hosted_perf(self, tick, **over):
        # hosted-shaped: attempted_at / pair_id differ on every tick
        base = {
            "status": "emitted",
            "code": "performance_snapshots_emitted",
            "attempted_at": f"2026-11-18T09:{tick // 240:02d}:{(tick % 240) // 4:02d}Z",
            "pair_id": f"pair-{tick}",
            "as_of": "2026-11-17T21:00:00Z",
            "pnl": 0.0,
            "drawdown_pct": 0.0,
            "fill_count": 0,
            "pnl_snapshot_sent": True,
            "drawdown_snapshot_sent": True,
        }
        base.update(over)
        return base

    def test_attempted_at_only_difference_emits_no_snapshot(self):
        telemetry = _FakeTelemetryEmitter()
        service, clock = self._cadence_service(telemetry)
        service._performance_telemetry = self._hosted_perf(0)
        service._maybe_emit_heartbeat()
        self.assertEqual(self._count(telemetry, "runtime_state_snapshot"), 1)
        clock["t"] += 15.0
        service._performance_telemetry = self._hosted_perf(1)
        service._maybe_emit_heartbeat()
        self.assertEqual(self._count(telemetry, "runtime_state_snapshot"), 1)
        self.assertEqual(self._count(telemetry, "heartbeat"), 2)

    def test_pre_open_hour_replay_one_snapshot_and_heartbeats_within_240(self):
        telemetry = _FakeTelemetryEmitter()
        service, clock = self._cadence_service(telemetry)
        with patch.dict(os.environ, {"PANTHEON_RUNTIME_HEARTBEAT_INTERVAL_SECONDS": "15"}):
            for tick in range(3600):  # one full hour, 1 s poll
                service._performance_telemetry = self._hosted_perf(tick)
                service._maybe_emit_heartbeat()
                clock["t"] += 1.0
        self.assertEqual(self._count(telemetry, "runtime_state_snapshot"), 1)
        self.assertLessEqual(self._count(telemetry, "heartbeat"), 240)
        self.assertGreaterEqual(self._count(telemetry, "heartbeat"), 239)

    def test_real_changes_are_sent_at_next_tick(self):
        telemetry = _FakeTelemetryEmitter()
        service, clock = self._cadence_service(telemetry)
        service._performance_telemetry = self._hosted_perf(0)
        service._maybe_emit_heartbeat()
        n = self._count(telemetry, "runtime_state_snapshot")
        # fill
        clock["t"] += 15.0
        service._performance_telemetry = self._hosted_perf(1, fill_count=1)
        service._maybe_emit_heartbeat()
        self.assertEqual(self._count(telemetry, "runtime_state_snapshot"), n + 1)
        # position change
        clock["t"] += 15.0
        service._performance_telemetry = self._hosted_perf(2, fill_count=1, positions={"AAPL.US": 5})
        service._maybe_emit_heartbeat()
        self.assertEqual(self._count(telemetry, "runtime_state_snapshot"), n + 2)
        # member book change (new fill in a member book)
        clock["t"] += 15.0
        book = {"member_id": "m1", "binding_id": "b", "fills": [{"price": 1.0}], "fill_gaps": [], "underlyings": []}
        with patch.object(service, "_member_book_snapshot", return_value=[book]):
            service._maybe_emit_heartbeat()
        self.assertEqual(self._count(telemetry, "runtime_state_snapshot"), n + 3)
        self.assertEqual(telemetry.events[-1]["metadata"]["member_virtual_books"][0]["member_id"], "m1")

    def test_mark_to_market_only_changes_are_rate_limited_per_hour(self):
        telemetry = _FakeTelemetryEmitter()
        service, clock = self._cadence_service(telemetry)
        with patch.dict(os.environ, {"PANTHEON_RUNTIME_HEARTBEAT_INTERVAL_SECONDS": "15"}):
            for tick in range(3600):
                service._performance_telemetry = self._hosted_perf(tick, pnl=float(tick), drawdown_pct=tick / 1e4)
                service._maybe_emit_heartbeat()
                clock["t"] += 1.0
        # start snapshot plus at most STATE_SNAPSHOT_MTM_MAX_PER_HOUR_DEFAULT per hour
        self.assertLessEqual(self._count(telemetry, "runtime_state_snapshot"), 4)
        self.assertGreaterEqual(self._count(telemetry, "runtime_state_snapshot"), 2)

    def test_concurrent_heartbeat_callers_emit_once_per_interval(self):
        telemetry = _FakeTelemetryEmitter()
        service, clock = self._cadence_service(telemetry)
        real_emit = telemetry.emit_heartbeat

        def slow_emit(metadata=None, extra_metrics=None):
            time.sleep(0.15)  # a slow ingest POST: the window in which a second caller used to pass the gate
            return real_emit(metadata=metadata)

        telemetry.emit_heartbeat = slow_emit
        threads = [threading.Thread(target=service._maybe_emit_heartbeat) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self._count(telemetry, "heartbeat"), 1)

    def test_runtime_state_snapshot_carries_account_and_policy_facts_under_change_digest(self):
        telemetry = _FakeTelemetryEmitter()
        service, clock = self._cadence_service(telemetry)
        service._algo = PaperExecutionAlgorithm(
            initial_cash=100_000.0,
            event_sink=service._on_order_event,
            deployment_stage="paper",
            capital_pool_id="pool-paper-001",
            binding_resolver=service._binding_resolver,
            risk_policy={
                "risk_policy_id": "rp-low-v2",
                "version": "2.0",
                "status": "active",
                "gross_limit": 0.10,
                "net_limit": 0.10,
                "max_leverage": 1.0,
                "max_single_name_weight": 0.10,
                "min_cash_reserve_pct": 0.25,
                "drawdown_actions": {"warn": 0.05, "risk_off": 0.10},
            },
        )
        service._maybe_emit_heartbeat()
        self.assertEqual(self._types(telemetry), ["heartbeat", "runtime_state_snapshot"])
        first_meta = telemetry.events[-1]["metadata"]
        self.assertEqual(
            first_meta["account_facts"],
            {
                "initial_cash": 100_000.0, "cash": 100_000.0, "fill_count": 0,
                "ledger_revision": first_meta["account_facts"]["ledger_revision"],
                "realized_pnl": 0.0, "total_costs": 0.0, "positions": [],
                "binding_lineage": None, "turnover_by_session": {}, "unavailable_reason": None,
            },
        )
        self.assertIsInstance(first_meta["account_facts"]["ledger_revision"], int)
        self.assertEqual(first_meta["risk_policy_facts"]["risk_policy_id"], "rp-low-v2")
        self.assertEqual(first_meta["risk_policy_facts"]["risk_policy_version"], "2.0")
        self.assertEqual(first_meta["risk_policy_facts"]["gross_limit"], 0.10)
        self.assertEqual(first_meta["risk_policy_facts"]["drawdown_risk_off"], 0.10)
        self.assertTrue(first_meta["risk_policy_facts"]["risk_policy_digest"])
        first_digest = first_meta["state_digest"]

        # Unchanged account and policy: digest does not change and no second snapshot is emitted.
        clock["t"] += 15.0
        service._maybe_emit_heartbeat()
        self.assertEqual(self._count(telemetry, "runtime_state_snapshot"), 1)

        # Unresolvable policy is reported with its exception type, never defaulted, and triggers a new snapshot.
        service._algo.SetRiskPolicy(None)
        clock["t"] += 15.0
        service._maybe_emit_heartbeat()
        self.assertEqual(self._count(telemetry, "runtime_state_snapshot"), 2)
        second_meta = telemetry.events[-1]["metadata"]
        self.assertEqual(
            second_meta["risk_policy_facts"],
            {"unavailable_reason": "RiskPolicyError"},
        )
        self.assertNotEqual(second_meta["state_digest"], first_digest)

    def test_lifecycle_replay_batches_remote_acks_into_one_durable_write(self):
        class PendingTelemetry(_FakeTelemetryEmitter):
            def emit_payload(self, payload):
                return False

        binding = self._binding()
        signal = self._canonical_signal(binding, "bounded-replay")
        first = PaperRuntimeService(
            store=InMemoryPendingSignalStore([signal]),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([binding]),
            telemetry_emitter=PendingTelemetry(),
            poll_interval_seconds=3600,
            max_batch_size=10,
        )
        first.drain_once()
        first._consumer.flush_rebalance(signal["run_id"], first._algo)
        self.assertEqual(first.snapshot()["lifecycle_outbox"]["pending_count"], 7)

        replay = _FakeTelemetryEmitter()
        with patch.dict(
            os.environ,
            {"PANTHEON_LIFECYCLE_REPLAY_BATCH_SIZE": "3"},
        ):
            restarted = PaperRuntimeService(
                store=InMemoryPendingSignalStore(),
                identity=self._identity(),
                runtime_manager_client=_FakeRuntimeManagerClient([binding]),
                telemetry_emitter=replay,
                poll_interval_seconds=3600,
                max_batch_size=10,
            )
        restarted._ensure_lifecycle_outbox_ready()
        with patch.object(
            restarted._lifecycle_outbox,
            "_write_state",
            wraps=restarted._lifecycle_outbox._write_state,
        ) as write_state:
            restarted.drain_once()

        lifecycle_events = [
            event
            for event in replay.events
            if event.get("event_type")
            in {"signal_generation", "trade_decision", "risk_evaluation"}
        ]
        self.assertEqual(len(lifecycle_events), 3)
        self.assertEqual(
            restarted.snapshot()["lifecycle_outbox"]["pending_count"],
            4,
        )
        self.assertEqual(write_state.call_count, 1)

    def test_lifecycle_outbox_prunes_only_idle_chains_without_pending(self):
        from datetime import datetime, timedelta, timezone

        from services.execution.lean_runtime.paper_runtime import (
            LifecycleTelemetryOutbox,
        )

        def chain(age_days, journey):
            when = (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat()
            event_id = str(uuid.uuid4())
            return {
                "sequence_no": 3,
                "event_id": event_id,
                "correlation_envelope": {"journey_id": journey, "event_id": event_id, "event_time": when},
            }

        state = {
            "schema_version": "paper_lifecycle_telemetry_outbox.v1",
            "next_admission_no": 1,
            "chains": {"old": chain(60, "old"), "recent": chain(1, "recent"),
                       "old-pending": chain(60, "old-pending")},
            "pending": [{"journey_id": "old-pending"}],
        }
        self.assertEqual(LifecycleTelemetryOutbox._prune_expired_chains(state), 1)
        self.assertEqual(sorted(state["chains"]), ["old-pending", "recent"])

    def test_lifecycle_outbox_growth_bound_on_hosted_shape(self):
        # Hosted shape: 156 outbox files, 538 MB total -> ~3.4 MB mean, 41 MB max.
        # One chain checkpoint is ~0.6 KB; with a 35 day window the file is
        # bounded by journeys-in-window x bytes, not by binding age.
        from datetime import datetime, timedelta, timezone

        from services.execution.lean_runtime.paper_runtime import (
            LifecycleTelemetryOutbox,
        )

        now = datetime.now(timezone.utc)
        chains = {}
        for i in range(20000):
            event_id = str(uuid.uuid4())
            age = 100 if i < 15000 else 2
            chains[f"j{i}"] = {
                "sequence_no": 7,
                "event_id": event_id,
                "correlation_envelope": {
                    "journey_id": f"j{i}", "event_id": event_id,
                    "event_time": (now - timedelta(days=age)).isoformat(),
                },
            }
        state = {"chains": chains, "pending": []}
        self.assertEqual(LifecycleTelemetryOutbox._prune_expired_chains(state), 15000)
        self.assertEqual(len(state["chains"]), 5000)

    def test_state_writers_leave_no_temp_and_startup_sweeps_own_orphans(self):
        from services.execution.lean_runtime.paper_runtime import (
            LifecycleTelemetryOutbox,
        )

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            path = root / "b.json.lifecycle-outbox.json"
            orphan = root / f"b.json.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            sibling = root / f"c.json.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            orphan.write_text("x" * 1024)
            sibling.write_text("y")
            outbox = LifecycleTelemetryOutbox(path)
            self.assertFalse(orphan.exists())
            self.assertTrue(sibling.exists())
            outbox.verify_writable()
            self.assertEqual(
                sorted(p.name for p in root.iterdir() if p.name.endswith(".tmp")),
                [sibling.name],
            )

    def _build_valid_outbox_payload_pair(self):
        from services.trade_journey.correlation_envelope import mint_trade_envelope

        def _admit_env(ob, note, now_iso):
            env = mint_trade_envelope(
                {"tenant_id": "default", "environment": "paper"},
                producer="paper_runtime",
                now=now_iso,
            )
            ob.admit(
                payload={
                    "event_id": env["event_id"],
                    "aggregate_type": "trade_journey",
                    "aggregate_id": env["journey_id"],
                    "sequence_no": 1,
                    "causal_parent_id": env["causation_event_id"],
                    "correlation_envelope": env,
                    "note": note,
                },
                journey_id=env["journey_id"],
                checkpoint={
                    "sequence_no": 1,
                    "event_id": env["event_id"],
                    "correlation_envelope": env,
                },
            )
            return env

        with tempfile.TemporaryDirectory() as sd:
            seed = Path(sd) / "seed.json"
            ob = LifecycleTelemetryOutbox(seed)
            _admit_env(ob, "event-a", "2026-12-30T00:00:00Z")
            bytes_a = seed.read_bytes()
            LifecycleTelemetryOutbox._validate_state(json.loads(bytes_a))
            _admit_env(ob, "event-b-extra", "2026-12-30T00:01:00Z")
            bytes_b = seed.read_bytes()
            LifecycleTelemetryOutbox._validate_state(json.loads(bytes_b))
        return bytes_a, bytes_b, _admit_env

    def test_lifecycle_outbox_startup_preserves_differing_valid_temps(self):
        from services.foundation.reliable_delivery import atomic_temp_path

        bytes_a, bytes_b, _ = self._build_valid_outbox_payload_pair()
        # Fixed synthetic past epoch (2023-11-14T22:13:20Z) avoids wall-clock reads while
        # keeping both temp mtimes in the past for sweep_stale_temp_siblings(..., 0).
        base_ns = 1_700_000_000 * 10**9
        target_mtime_ns = base_ns - 3600 * 10**9
        age_cases = (
            ("newer_30s", base_ns - 30 * 10**9),
            ("older_48h", base_ns - 48 * 3600 * 10**9),
        )
        unrelated_kept = 0
        for target_state in ("present_A", "absent"):
            for name_kind in ("fixed", "legacy_33333333"):
                for age_label, temp_mtime_ns in age_cases:
                    with self.subTest(
                        target_state=target_state,
                        name_kind=name_kind,
                        age_label=age_label,
                    ):
                        with tempfile.TemporaryDirectory() as d:
                            root = Path(d)
                            target = root / "rb-a.json.lifecycle-outbox.json"
                            if target_state == "present_A":
                                target.write_bytes(bytes_a)
                                os.utime(target, ns=(target_mtime_ns, target_mtime_ns))
                            temp = (
                                atomic_temp_path(target)
                                if name_kind == "fixed"
                                else target.with_name(f"{target.name}.33333333.tmp")
                            )
                            temp.write_bytes(bytes_b)
                            os.utime(temp, ns=(temp_mtime_ns, temp_mtime_ns))
                            unrelated = None
                            if age_label == "newer_30s":
                                unrelated = root / "other-store.json.tmp"
                                unrelated.write_text("keep-me", encoding="utf-8")

                            with self.assertLogs(
                                "services.foundation.reliable_delivery",
                                level="WARNING",
                            ) as cm:
                                outbox = LifecycleTelemetryOutbox(target)

                            self.assertTrue(temp.exists())
                            self.assertEqual(temp.read_bytes(), bytes_b)
                            self.assertEqual(temp.stat().st_mtime_ns, temp_mtime_ns)
                            if target_state == "present_A":
                                self.assertEqual(target.read_bytes(), bytes_a)
                                self.assertEqual(len(outbox.pending()), 1)
                            else:
                                self.assertFalse(target.exists())
                                self.assertEqual(outbox.pending(), [])
                                self.assertEqual(outbox.chains(), {})
                            if unrelated is not None:
                                self.assertTrue(unrelated.exists())
                                self.assertEqual(
                                    unrelated.read_text(encoding="utf-8"),
                                    "keep-me",
                                )
                                unrelated_kept += 1
                            snap = outbox.snapshot()
                            self.assertEqual(snap["status"], "ok")
                            self.assertIsNone(snap["last_error"])
                            self.assertNotIn("preserved_temp_count", snap)
                            self.assertNotIn("preserved_temp_paths", snap)
                            self.assertEqual(
                                [p.name for p in root.iterdir() if p.name.endswith(".lock")],
                                [],
                            )
                            self.assertTrue(
                                any(str(temp) in msg for msg in cm.output)
                            )
        self.assertEqual(unrelated_kept, 4)

    def test_lifecycle_outbox_fixed_differing_temp_blocks_writes_and_service_drain(self):
        from services.foundation.reliable_delivery import atomic_temp_path

        bytes_a, bytes_b, admit_env = self._build_valid_outbox_payload_pair()
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "rb-block.json.lifecycle-outbox.json"
            target.write_bytes(bytes_a)
            fixed_temp = atomic_temp_path(target)
            fixed_temp.write_bytes(bytes_b)
            before_temp = fixed_temp.read_bytes()
            before_target = target.read_bytes()

            outbox = LifecycleTelemetryOutbox(target)
            before_pending = outbox.pending()
            before_chains = outbox.chains()
            first_event_id = before_pending[0]["event_id"]

            with self.assertRaises(LifecycleTelemetryOutboxError):
                outbox.verify_writable()
            with self.assertRaises(LifecycleTelemetryOutboxError):
                admit_env(outbox, "blocked-admit", "2026-12-30T00:02:00Z")
            with self.assertRaises(LifecycleTelemetryOutboxError):
                outbox.admit_many([], batch_id="")
            with tempfile.TemporaryDirectory() as sd2:
                seed2 = Path(sd2) / "seed2.json"
                ob2 = LifecycleTelemetryOutbox(seed2)
                env2 = admit_env(ob2, "batch-item", "2026-12-30T00:03:00Z")
                item2 = json.loads(seed2.read_text(encoding="utf-8"))["pending"][0]
                with self.assertRaises(LifecycleTelemetryOutboxError):
                    outbox.admit_many(
                        [
                            {
                                "payload": item2["payload"],
                                "journey_id": item2["journey_id"],
                                "checkpoint": {
                                    "sequence_no": item2["sequence_no"],
                                    "event_id": env2["event_id"],
                                    "correlation_envelope": env2,
                                },
                            }
                        ],
                        batch_id="batch-blocked",
                    )
            with self.assertRaises(LifecycleTelemetryOutboxError):
                outbox.acknowledge_many([first_event_id])

            self.assertEqual(fixed_temp.read_bytes(), before_temp)
            self.assertEqual(target.read_bytes(), before_target)
            self.assertEqual(outbox.pending(), before_pending)
            self.assertEqual(outbox.chains(), before_chains)
            snap = outbox.snapshot()
            self.assertEqual(snap["status"], "degraded")
            self.assertNotIn("preserved_temp_count", snap)
            self.assertNotIn("preserved_temp_paths", snap)
            self.assertIn("FileExistsError", snap["last_error"])

            # PaperRuntimeService.drain_once() must fail closed, degrade, and emit nothing.
            binding = self._binding()
            signal = self._canonical_signal(binding, "blocked-by-temp")
            store = InMemoryPendingSignalStore([signal])
            telemetry = _FakeTelemetryEmitter()
            with patch.dict(
                os.environ,
                {"PANTHEON_LIFECYCLE_OUTBOX_PATH": str(target)},
            ):
                service = PaperRuntimeService(
                    store=store,
                    identity=self._identity(),
                    runtime_manager_client=_FakeRuntimeManagerClient([binding]),
                    telemetry_emitter=telemetry,
                    poll_interval_seconds=3600,
                    max_batch_size=10,
                )
            svc_snap = service.drain_once()
            self.assertEqual(svc_snap["status"], "degraded")
            self.assertNotIn("preserved_temp_count", svc_snap["lifecycle_outbox"])
            self.assertNotIn("preserved_temp_paths", svc_snap["lifecycle_outbox"])
            self.assertIn(
                "FileExistsError",
                svc_snap["lifecycle_outbox"]["persistence_error"],
            )
            self.assertEqual(store.queue_depth(), 1)
            self.assertEqual(telemetry.events, [])
            self.assertEqual(fixed_temp.read_bytes(), before_temp)
            self.assertEqual(target.read_bytes(), before_target)

            # After operator disposes the preserved temp, writes recover cleanly.
            fixed_temp.unlink()
            outbox.verify_writable()
            self.assertFalse(fixed_temp.exists())
            recovered_snap = outbox.snapshot()
            self.assertEqual(recovered_snap["status"], "ok")
            self.assertIsNone(recovered_snap["last_error"])
            self.assertNotIn("preserved_temp_count", recovered_snap)
            self.assertNotIn("preserved_temp_paths", recovered_snap)

        # Removing a preserved legacy .33333333.tmp leaves no stale snapshot fields after verify_writable.
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "legacy-clear.lifecycle-outbox.json"
            target.write_bytes(bytes_a)
            legacy_temp = target.with_name(f"{target.name}.33333333.tmp")
            legacy_temp.write_bytes(bytes_b)
            outbox = LifecycleTelemetryOutbox(target)
            self.assertTrue(legacy_temp.exists())
            legacy_temp.unlink()
            outbox.verify_writable()
            self.assertEqual(
                [p.name for p in Path(d).iterdir() if p.name.endswith(".tmp")],
                [],
            )
            snap = outbox.snapshot()
            self.assertEqual(snap["status"], "ok")
            self.assertIsNone(snap["last_error"])
            self.assertNotIn("preserved_temp_count", snap)
            self.assertNotIn("preserved_temp_paths", snap)

        # Regular file at parent directory path degrades cleanly without reporting parent as a temp.
        with tempfile.TemporaryDirectory() as d:
            file_as_parent = Path(d) / "not-a-dir"
            file_as_parent.write_text("regular-file", encoding="utf-8")
            outbox = LifecycleTelemetryOutbox(file_as_parent / "outbox.json")
            with self.assertRaises(LifecycleTelemetryOutboxError):
                outbox.verify_writable()
            snap = outbox.snapshot()
            self.assertEqual(snap["status"], "degraded")
            self.assertTrue(snap["last_error"])
            self.assertNotIn("preserved_temp_count", snap)
            self.assertNotIn("preserved_temp_paths", snap)

    def test_lifecycle_outbox_preserves_post_init_symlink_unreadable_and_unknown_schema_temps(self):
        from contextlib import contextmanager
        from services.foundation.reliable_delivery import atomic_temp_path

        bytes_a, bytes_b, _ = self._build_valid_outbox_payload_pair()

        # Post-init fixed-name differing temp
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "post-init.lifecycle-outbox.json"
            target.write_bytes(bytes_a)
            outbox = LifecycleTelemetryOutbox(target)
            self.assertEqual(outbox.snapshot()["status"], "ok")
            fixed_temp = atomic_temp_path(target)
            fixed_temp.write_bytes(bytes_b)
            with self.assertRaises(LifecycleTelemetryOutboxError):
                outbox.verify_writable()
            self.assertTrue(fixed_temp.exists())
            self.assertEqual(fixed_temp.read_bytes(), bytes_b)
            self.assertEqual(target.read_bytes(), bytes_a)
            snap = outbox.snapshot()
            self.assertEqual(snap["status"], "degraded")
            self.assertIn("FileExistsError", snap["last_error"])

        # Dangling symlink and symlink to existing regular file
        for dangling in (True, False):
            with self.subTest(symlink_dangling=dangling):
                with tempfile.TemporaryDirectory() as d:
                    root = Path(d)
                    target = root / "sym.lifecycle-outbox.json"
                    target.write_bytes(bytes_a)
                    fixed_temp = atomic_temp_path(target)
                    victim = root / "victim.json"
                    if not dangling:
                        victim.write_text("do-not-touch", encoding="utf-8")
                    os.symlink(victim, fixed_temp)
                    outbox = LifecycleTelemetryOutbox(target)
                    self.assertTrue(fixed_temp.is_symlink())
                    with self.assertRaises(LifecycleTelemetryOutboxError):
                        outbox.verify_writable()
                    self.assertTrue(fixed_temp.is_symlink())
                    self.assertEqual(target.read_bytes(), bytes_a)
                    snap = outbox.snapshot()
                    self.assertEqual(snap["status"], "degraded")
                    self.assertIn("FileExistsError", snap["last_error"])
                    if not dangling:
                        self.assertEqual(
                            victim.read_text(encoding="utf-8"),
                            "do-not-touch",
                        )

        # Unreadable temp file (simulated deterministically so root CI matches)
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "unreadable.lifecycle-outbox.json"
            target.write_bytes(bytes_a)
            fixed_temp = atomic_temp_path(target)
            fixed_temp.write_bytes(bytes_b)
            with patch(
                "services.foundation.reliable_delivery.classify_json_object_file",
                return_value="unreadable",
            ), patch(
                "services.execution.lean_runtime.paper_runtime.classify_json_object_file",
                return_value="unreadable",
            ):
                outbox = LifecycleTelemetryOutbox(target)
                self.assertTrue(fixed_temp.exists())
                with self.assertRaises(LifecycleTelemetryOutboxError):
                    outbox.verify_writable()
            self.assertTrue(fixed_temp.exists())
            self.assertEqual(fixed_temp.read_bytes(), bytes_b)
            snap = outbox.snapshot()
            self.assertEqual(snap["status"], "degraded")
            self.assertIn("FileExistsError", snap["last_error"])

        # Valid JSON with unknown schema at fixed temp
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "unknown-schema.lifecycle-outbox.json"
            target.write_bytes(bytes_a)
            fixed_temp = atomic_temp_path(target)
            unknown_bytes = json.dumps({"schema_version": "unknown.v99", "items": [1]}).encode("utf-8")
            fixed_temp.write_bytes(unknown_bytes)
            outbox = LifecycleTelemetryOutbox(target)
            self.assertTrue(fixed_temp.exists())
            with self.assertRaises(LifecycleTelemetryOutboxError):
                outbox.verify_writable()
            self.assertEqual(fixed_temp.read_bytes(), unknown_bytes)
            self.assertEqual(target.read_bytes(), bytes_a)
            snap = outbox.snapshot()
            self.assertEqual(snap["status"], "degraded")
            self.assertIn("FileExistsError", snap["last_error"])

        # Missing parent directory at startup must not create directory or lock files.
        with tempfile.TemporaryDirectory() as d:
            missing_dir = Path(d) / "missing-dir"
            outbox = LifecycleTelemetryOutbox(missing_dir / "outbox.json")
            self.assertFalse(missing_dir.exists())
            self.assertEqual(outbox.snapshot()["status"], "ok")
            self.assertEqual(
                [p.name for p in Path(d).iterdir() if p.name.endswith(".lock")],
                [],
            )

        # Guard unavailable (yields False or raises OSError) skips startup sweep safely.
        @contextmanager
        def _guard_false(_target, *, blocking=False):
            yield False

        for mode in ("yield_false", "raise_oserror"):
            with self.subTest(guard_mode=mode):
                with tempfile.TemporaryDirectory() as d:
                    root = Path(d)
                    target = root / "guard.lifecycle-outbox.json"
                    corrupt = atomic_temp_path(target)
                    corrupt.write_bytes(b"{corrupt")
                    guard_patch = (
                        patch(
                            "services.execution.lean_runtime.paper_runtime.atomic_write_guard",
                            _guard_false,
                        )
                        if mode == "yield_false"
                        else patch(
                            "services.execution.lean_runtime.paper_runtime.atomic_write_guard",
                            side_effect=OSError("flock unsupported"),
                        )
                    )
                    with guard_patch, self.assertLogs(
                        "services.execution.lean_runtime.paper_runtime",
                        level="WARNING",
                    ) as cm:
                        outbox = LifecycleTelemetryOutbox(target)
                    self.assertTrue(corrupt.exists())
                    self.assertEqual(corrupt.read_bytes(), b"{corrupt")
                    self.assertEqual(outbox.snapshot()["status"], "ok")
                    self.assertEqual(
                        [p.name for p in root.iterdir() if p.name.endswith(".lock")],
                        [],
                    )
                    self.assertTrue(
                        any("skipped lifecycle outbox startup temp sweep" in msg for msg in cm.output)
                    )

    def test_lifecycle_outbox_sweeps_corrupt_and_identical_temps_safely(self):
        from services.foundation.reliable_delivery import atomic_temp_path, atomic_write_text as rd_atomic_write_text

        bytes_a, _, admit_env = self._build_valid_outbox_payload_pair()
        now_ns = time.time_ns()
        for age_label, mtime_ns in (
            ("recent_30s", now_ns - 30 * 10**9),
            ("aged_48h", now_ns - 48 * 3600 * 10**9),
        ):
            for kind, content in (
                ("corrupt", b"{truncated"),
                ("empty", b""),
                ("non_object", b"[1,2,3]"),
                ("identical", bytes_a),
            ):
                for name_kind in ("fixed", "legacy"):
                    with self.subTest(
                        age=age_label,
                        kind=kind,
                        name_kind=name_kind,
                    ):
                        with tempfile.TemporaryDirectory() as d:
                            root = Path(d)
                            target = root / "safe.lifecycle-outbox.json"
                            target.write_bytes(bytes_a)
                            temp = (
                                atomic_temp_path(target)
                                if name_kind == "fixed"
                                else target.with_name(f"{target.name}.deadbeef.tmp")
                            )
                            temp.write_bytes(content)
                            os.utime(temp, ns=(mtime_ns, mtime_ns))
                            outbox = LifecycleTelemetryOutbox(target)
                            self.assertFalse(temp.exists())
                            self.assertEqual(outbox.snapshot()["status"], "ok")
                            self.assertEqual(
                                [p.name for p in root.iterdir() if p.name.endswith(".lock")],
                                [],
                            )
                            outbox.verify_writable()
                            admit_env(outbox, "after-sweep", "2026-12-30T00:04:00Z")
                            self.assertEqual(
                                [p.name for p in root.iterdir() if p.name.endswith(".tmp")],
                                [],
                            )
                            self.assertEqual(len(outbox.pending()), 2)

        # Post-init corrupt or byte-identical fixed temps are safely replaced on write.
        for kind, content in (("corrupt", b"{bad"), ("identical", bytes_a)):
            with self.subTest(post_init_replace=kind):
                with tempfile.TemporaryDirectory() as d:
                    root = Path(d)
                    target = root / "post-safe.lifecycle-outbox.json"
                    target.write_bytes(bytes_a)
                    outbox = LifecycleTelemetryOutbox(target)
                    fixed_temp = atomic_temp_path(target)
                    fixed_temp.write_bytes(content)
                    outbox.verify_writable()
                    self.assertFalse(fixed_temp.exists())
                    admit_env(outbox, f"post-{kind}", "2026-12-30T00:04:30Z")
                    self.assertEqual(
                        [p.name for p in root.iterdir() if p.name.endswith(".tmp")],
                        [],
                    )
                    self.assertEqual(len(outbox.pending()), 2)

        # Default atomic_write_text without preserve_existing_temp keeps prior overwrite behavior.
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "default-write.json"
            fixed_temp = atomic_temp_path(target)
            fixed_temp.write_text('{"other":true}', encoding="utf-8")
            rd_atomic_write_text(target, '{"ok":true}')
            self.assertFalse(fixed_temp.exists())
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok":true}')

        # Failed os.replace still cleans up the temp created by this write.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "fail-replace.lifecycle-outbox.json"
            target.write_bytes(bytes_a)
            outbox = LifecycleTelemetryOutbox(target)
            with patch(
                "services.foundation.reliable_delivery.os.replace",
                side_effect=OSError("disk full"),
            ):
                with self.assertRaises(LifecycleTelemetryOutboxError):
                    admit_env(outbox, "replace-fail", "2026-12-30T00:05:00Z")
            self.assertFalse(atomic_temp_path(target).exists())
            self.assertEqual(target.read_bytes(), bytes_a)
            self.assertEqual(len(outbox.pending()), 1)

    def test_lifecycle_outbox_startup_sweep_excludes_inflight_atomic_write(self):
        import inspect
        import sys
        from services.foundation import reliable_delivery as rd_mod
        from services.foundation.reliable_delivery import atomic_temp_path

        bytes_a, _, admit_env = self._build_valid_outbox_payload_pair()
        rd_file = os.path.abspath(rd_mod.__file__)
        lines, start = inspect.getsourcelines(rd_mod.atomic_write_text)
        l_replace = next(
            start + offset
            for offset, text in enumerate(lines)
            if "os.replace(temporary, target)" in text
        )

        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "concurrent.lifecycle-outbox.json"
            target.write_bytes(bytes_a)
            writer_ob = LifecycleTelemetryOutbox(target)
            temp = atomic_temp_path(target)
            w_paused = threading.Event()
            w_resume = threading.Event()
            s_started = threading.Event()
            s_done = threading.Event()
            hit = {"replace": False}
            errors: list[BaseException] = []
            reloaded_box: dict[str, LifecycleTelemetryOutbox] = {}

            def _trace(frame, event, _arg):
                if (
                    event == "line"
                    and not hit["replace"]
                    and os.path.abspath(frame.f_code.co_filename) == rd_file
                    and frame.f_lineno == l_replace
                ):
                    hit["replace"] = True
                    w_paused.set()
                    w_resume.wait(timeout=10.0)
                return _trace

            def _writer():
                sys.settrace(_trace)
                try:
                    admit_env(writer_ob, "inflight", "2026-12-30T00:06:00Z")
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)
                finally:
                    sys.settrace(None)

            def _startup():
                s_started.set()
                try:
                    reloaded_box["ob"] = LifecycleTelemetryOutbox(target)
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)
                finally:
                    s_done.set()

            wt = threading.Thread(target=_writer)
            st = threading.Thread(target=_startup)
            wt.start()
            try:
                self.assertTrue(w_paused.wait(timeout=10.0))
                self.assertTrue(temp.exists())
                st.start()
                self.assertTrue(s_started.wait(timeout=5.0))
                # Startup sweep must block on atomic_write_guard while writer holds it.
                self.assertFalse(s_done.wait(timeout=0.15))
                self.assertTrue(temp.exists())
                w_resume.set()
                wt.join(timeout=10.0)
                st.join(timeout=10.0)
            finally:
                w_resume.set()
                if wt.is_alive():
                    wt.join(timeout=10.0)
                if st.is_alive():
                    st.join(timeout=10.0)

            self.assertEqual(errors, [])
            self.assertTrue(hit["replace"])
            self.assertFalse(temp.exists())
            reloaded = reloaded_box["ob"]
            self.assertEqual(reloaded.snapshot()["status"], "ok")
            self.assertEqual(len(reloaded.pending()), 2)

    def test_lifecycle_outbox_exact_pending_readmission_is_idempotent(self):
        class PendingTelemetry(_FakeTelemetryEmitter):
            def emit_payload(self, payload):
                return False

        binding = self._binding()
        signal = self._canonical_signal(binding, "exact-readmission")
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([signal]),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([binding]),
            telemetry_emitter=PendingTelemetry(),
            poll_interval_seconds=3600,
            max_batch_size=10,
        )
        service.drain_once()
        service._consumer.flush_rebalance(signal["run_id"], service._algo)
        outbox_path = Path(os.environ["PANTHEON_LIFECYCLE_OUTBOX_PATH"])
        before_bytes = outbox_path.read_bytes()
        before = json.loads(before_bytes)
        original = before["pending"][0]

        admitted = service._lifecycle_outbox.admit(
            payload=original["payload"],
            journey_id=original["journey_id"],
            checkpoint={
                "sequence_no": original["sequence_no"],
                "event_id": original["event_id"],
                "correlation_envelope": original["payload"][
                    "correlation_envelope"
                ],
            },
        )

        self.assertEqual(admitted, original["payload"])
        self.assertEqual(outbox_path.read_bytes(), before_bytes)
        after = json.loads(outbox_path.read_text(encoding="utf-8"))
        self.assertEqual(len(after["pending"]), len(before["pending"]))
        self.assertEqual(after["next_admission_no"], before["next_admission_no"])

        conflicting_payload = json.loads(json.dumps(original["payload"]))
        conflicting_payload["metrics"]["action"] = "conflicting-retry"
        with self.assertRaisesRegex(
            LifecycleTelemetryOutboxError,
            "event_id payload conflict",
        ):
            service._lifecycle_outbox.admit(
                payload=conflicting_payload,
                journey_id=original["journey_id"],
                checkpoint={
                    "sequence_no": original["sequence_no"],
                    "event_id": original["event_id"],
                    "correlation_envelope": original["payload"][
                        "correlation_envelope"
                    ],
                },
            )
        self.assertEqual(outbox_path.read_bytes(), before_bytes)

    def test_lifecycle_outbox_rejects_corrupted_payload_chain_before_replay(self):
        class PendingTelemetry(_FakeTelemetryEmitter):
            def emit_payload(self, payload):
                return False

        binding = self._binding()
        signal = self._canonical_signal(binding, "corrupt-state")
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([signal]),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([binding]),
            telemetry_emitter=PendingTelemetry(),
            poll_interval_seconds=3600,
            max_batch_size=10,
        )
        service.drain_once()
        service._consumer.flush_rebalance(signal["run_id"], service._algo)
        valid_state = json.loads(
            Path(os.environ["PANTHEON_LIFECYCLE_OUTBOX_PATH"]).read_text(
                encoding="utf-8"
            )
        )
        journey_id = signal["journey_id"]

        def corrupt(candidate, case):
            record = candidate["pending"][0]
            if case == "aggregate_id":
                record["payload"]["aggregate_id"] = f"tj_{uuid.uuid4()}"
            elif case == "sequence_no":
                record["payload"]["sequence_no"] += 100
            elif case == "envelope_event":
                record["payload"]["correlation_envelope"]["event_id"] = str(
                    uuid.uuid4()
                )
            elif case == "envelope_journey":
                record["payload"]["correlation_envelope"][
                    "journey_id"
                ] = f"tj_{uuid.uuid4()}"
            elif case == "envelope_causation":
                record["payload"]["correlation_envelope"][
                    "causation_event_id"
                ] = str(uuid.uuid4())
            elif case == "checkpoint":
                candidate["chains"][journey_id]["sequence_no"] += 1

        for case in (
            "aggregate_id",
            "sequence_no",
            "envelope_event",
            "envelope_journey",
            "envelope_causation",
            "checkpoint",
        ):
            with self.subTest(case=case):
                candidate = json.loads(json.dumps(valid_state))
                corrupt(candidate, case)
                corrupt_path = Path(self._lifecycle_outbox_dir.name) / f"{case}.json"
                corrupt_path.write_text(json.dumps(candidate), encoding="utf-8")
                outbox = LifecycleTelemetryOutbox(corrupt_path)
                self.assertEqual(outbox.snapshot()["status"], "degraded")
                with self.assertRaises(LifecycleTelemetryOutboxError):
                    outbox.pending()

    def test_lifecycle_outbox_ambiguous_send_replays_exact_payloads_and_chain(self):
        class AmbiguousTelemetry(_FakeTelemetryEmitter):
            def __init__(self):
                super().__init__()
                self.attempts = []

            def emit_payload(self, payload):
                captured = json.loads(json.dumps(dict(payload)))
                self.attempts.append(captured)
                return False

        binding = self._binding()
        signal = self._canonical_signal(binding, "ambiguous-restart")
        first_telemetry = AmbiguousTelemetry()
        first = PaperRuntimeService(
            store=InMemoryPendingSignalStore([signal]),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([binding]),
            telemetry_emitter=first_telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )
        first.drain_once()
        first._consumer.flush_rebalance(signal["run_id"], first._algo)
        durable_before_restart = json.loads(
            Path(os.environ["PANTHEON_LIFECYCLE_OUTBOX_PATH"]).read_text(
                encoding="utf-8"
            )
        )
        exact_pending = [record["payload"] for record in durable_before_restart["pending"]]
        self.assertEqual(first_telemetry.attempts[0], exact_pending[0])

        replay_telemetry = _FakeTelemetryEmitter()
        restarted = PaperRuntimeService(
            store=InMemoryPendingSignalStore(),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([binding]),
            telemetry_emitter=replay_telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )
        restarted.drain_once()

        replayed = [
            event
            for event in replay_telemetry.events
            if event.get("event_type") in {
                "signal_generation",
                "trade_decision",
                "risk_evaluation",
                "order_submitted",
                "order_accepted",
                "paper_fill_simulated",
                "position_snapshot",
            }
        ]
        self.assertEqual(replayed, exact_pending)
        self.assertEqual(
            [event["event_id"] for event in replayed],
            [event["event_id"] for event in exact_pending],
        )
        self.assertEqual(
            [event["metadata"]["sequence_no"] for event in replayed],
            [1, 2, 3, 4, 5, 6, 7],
        )
        self.assertEqual(restarted.snapshot()["lifecycle_outbox"]["pending_count"], 0)

        next_event_id = str(uuid.uuid4())
        next_payload = restarted._emit_lifecycle_telemetry(
            "paper_order_simulated",
            {"action": "restart_chain_continued", "noop_count": 1},
            signal,
            event_id=next_event_id,
            created_at=self._signal()["timestamp"],
        )
        self.assertIsNotNone(next_payload)
        self.assertEqual(next_payload["metadata"]["sequence_no"], 8)
        self.assertEqual(
            next_payload["metadata"]["causal_parent_id"],
            exact_pending[-1]["event_id"],
        )

    def test_lifecycle_outbox_local_persistence_failure_fails_closed(self):
        binding = self._binding()
        signal = self._canonical_signal(binding, "local-disk-failure")
        store = InMemoryPendingSignalStore([signal])
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=store,
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([binding]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )
        service._ensure_lifecycle_outbox_ready()

        with patch(
            "services.execution.lean_runtime.paper_runtime.os.replace",
            side_effect=OSError("disk full"),
        ):
            snapshot = service.drain_once()

        self.assertEqual(snapshot["status"], "degraded")
        self.assertEqual(store.queue_depth(), 1)
        self.assertEqual(telemetry.events, [])
        self.assertEqual(snapshot["lifecycle_outbox"]["pending_count"], 0)
        self.assertEqual(snapshot["lifecycle_outbox"]["chain_count"], 0)
        self.assertIn("disk full", snapshot["lifecycle_outbox"]["persistence_error"])

    def test_canonical_noop_does_not_fabricate_order_or_fill_occurrences(self):
        from services.execution.lean_runtime.signal_producer import build_decision_signals

        binding = self._binding()
        now = self._signal()["timestamp"]
        [signal] = build_decision_signals(
            {
                "decision_id": "decision-canonical-noop",
                "signal_id": "signal-canonical-noop",
                "strategy_id": "strategy-paper",
                "timestamp": now,
                "tenant_id": "tenant-paper",
                "environment": "paper",
                "symbol": "AAPL.US",
                "action": "HOLD",
                "direction": "LONG",
                "quantity": 0,
                "quantity_type": "SHARES",
                "run_id": "run-canonical-noop",
            },
            binding_id=binding["binding_id"],
            runtime_id=binding["runtime_id"],
        )
        telemetry = _FakeTelemetryEmitter()
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([signal]),
            identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([binding]),
            telemetry_emitter=telemetry,
            poll_interval_seconds=3600,
            max_batch_size=10,
        )

        service.drain_once()
        service._consumer.flush_rebalance(signal["run_id"], service._algo)

        lifecycle = [
            event
            for event in telemetry.events
            if event.get("event_id")
            and event["event_type"]
            in {
                "signal_generation",
                "trade_decision",
                "risk_evaluation",
                "paper_order_simulated",
                "order_submitted",
                "order_accepted",
                "paper_fill_simulated",
                "position_snapshot",
            }
        ]
        self.assertEqual(
            [event["event_type"] for event in lifecycle],
            ["signal_generation", "trade_decision", "paper_order_simulated"],
        )
        self.assertEqual(
            [event["metadata"]["sequence_no"] for event in lifecycle],
            [1, 2, 3],
        )
        self.assertEqual(lifecycle[2]["metadata"].get("risk_status"), "skipped")
        self.assertEqual(lifecycle[2]["metadata"].get("decision_status"), "no_order")
        self.assertEqual(lifecycle[2]["metadata"].get("order_status"), "not_submitted")


class PaperExecutionInputHardeningTest(unittest.TestCase):
    def test_invalid_normal_paper_fills_leave_ledger_unchanged(self):
        cases = (
            ("market_quantity", lambda algo: algo.MarketOrder("AAPL", float("nan"))),
            ("limit_price", lambda algo: algo.LimitOrder("AAPL", 1.0, float("inf"))),
            ("target_percent", lambda algo: algo.SetHoldings("AAPL", float("-inf"))),
        )
        for name, invoke in cases:
            with self.subTest(case=name):
                events = []
                algo = PaperExecutionAlgorithm(event_sink=events.append)
                before = algo.performance_ledger()

                invoke(algo)

                after = algo.performance_ledger()
                self.assertEqual(after["fill_count"], 0)
                self.assertEqual(after["cash"], before["cash"])
                self.assertEqual(after["positions"], [])
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].event_type, "order_rejection")

    def test_security_price_rejects_nonfinite_values_without_mutation(self):
        algo = PaperExecutionAlgorithm(default_price=100.0)

        with self.assertRaisesRegex(ValueError, "security price must be finite"):
            algo.SetSecurityPrice("AAPL", float("nan"))

        self.assertEqual(algo.EnsureSecurity("AAPL").Price, 100.0)

    def test_persist_failure_rolls_back_fill_and_suppresses_fill_event(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            state_path = Path(temporary_dir) / "paper-ledger.json"
            events = []
            algo = PaperExecutionAlgorithm(
                initial_cash=1_000.0,
                state_path=str(state_path),
                event_sink=events.append,
            )
            self.assertTrue(algo.BindPerformanceBinding("binding-a"))
            persisted_before = state_path.read_text(encoding="utf-8")

            with patch("services.execution.lean_runtime.paper_runtime.atomic_write_text", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(RuntimeError, "persistence failed"):
                    algo.MarketOrder("AAPL", 2.0)

            ledger = algo.performance_ledger()
            self.assertEqual(ledger["fill_count"], 0)
            self.assertEqual(ledger["cash"], 1_000.0)
            self.assertEqual(ledger["positions"], [])
            self.assertEqual(events, [])
            self.assertIn("disk full", ledger["state_error"])
            self.assertEqual(state_path.read_text(encoding="utf-8"), persisted_before)

    def test_state_persistence_fsyncs_file_and_parent_directory(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            state_path = Path(temporary_dir) / "paper-ledger.json"
            algo = PaperExecutionAlgorithm(
                initial_cash=1_000.0,
                state_path=str(state_path),
            )

            with patch(
                "services.execution.lean_runtime.paper_runtime.os.fsync",
                wraps=os.fsync,
            ) as fsync:
                self.assertTrue(algo.BindPerformanceBinding("binding-a"))

            self.assertGreaterEqual(fsync.call_count, 2)
            self.assertEqual(
                json.loads(state_path.read_text(encoding="utf-8"))["binding_id"],
                "binding-a",
            )


class PaperAccountCarryTest(unittest.TestCase):
    @staticmethod
    def native_bindings():
        """Use the real atomic writer and disk loader, without adapter backlinks."""
        from services.runtime_manager.runtime_binding import RuntimeBinding, RuntimeBindingStore
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'bindings.json'
            store = RuntimeBindingStore(path)
            fields = dict(runtime_id='runtime-a', capital_pool_id='pool-a',
                          artifact_id='artifact-a', artifact_version='1.0.0',
                          deployment_mode='paper', status='active', plan_id='plan-a',
                          persona_capital_binding_id='persona-capital-a')
            store.create(RuntimeBinding(**fields, binding_id='old',
                effective_at='2026-12-01T09:00:00Z',
                metadata={'tenant_id': 'tenant-a', 'persona_id': 'persona-a'}))
            store.cutover('old', RuntimeBinding(**fields, binding_id='new',
                effective_at='2026-12-02T09:00:00Z', metadata={
                    'tenant_id': 'tenant-a', 'persona_id': 'persona-a',
                    'replacement_kind': 'forward', 'replacement_parent_binding_id': 'old'}),
                retired_at='2026-12-02T09:00:00Z')
            catalog = [row.to_dict() for row in RuntimeBindingStore(path).list_all()]
        assert all('replacement_binding_id' not in row for row in catalog)
        return sorted(catalog, key=lambda row: row['effective_at'])

    def test_native_cutover_recovery_and_subsequent_adoption_keep_book(self):
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader
        bindings = self.native_bindings()
        fills = [self.fill('old:1', 'old', 1, 6, 100, 1),
                 self.fill('new:1', 'new', 1, -6, 110, 2)]
        fills[1]['created_at'] = '2026-12-02T10:02:00Z'
        fills[0]['metadata']['ledger_initial_cash'] = 100000
        reads = []

        def source(*args, **kwargs):
            raise AssertionError('partial history reader must not run')

        def snapshot(ids, tenant):
            reads.append((ids, tenant))
            return {'complete': True, 'events': list(reversed(fills))}

        source.paper_account_snapshot = snapshot
        history = CanonicalFillHistoryReader(None, source).complete_paper_account_history(
            bindings[-1], bindings)
        self.assertTrue(history['complete'], history)
        self.assertEqual(reads, [(['old', 'new'], 'tenant-a')])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'book.json'
            algo = PaperExecutionAlgorithm(state_path=path)
            self.assertTrue(algo.BindPerformanceAccount(bindings[-1], bindings, history=history),
                            algo.performance_ledger())
            # The ladder state of the account is carried with the book across the replacement.
            algo._drawdown_ladder = {'state': 'reduce_only', 'peak': 120000.0, 'trigger_peak': 120000.0,
                                     'policy_key': 'rp@1', 'as_of': None, 'last_event_day': None}
            self.assertTrue(algo._persist_state())
            before = algo.performance_ledger()
            self.assertEqual(before['cash'], 100060)
            self.assertEqual(before['positions'], [])
            self.assertEqual(before['realized_pnl'], 60)
            self.assertEqual(before['fill_count'], 2)
            # A further genuine cutover must extend, rather than replace, the book.
            from dataclasses import replace
            from services.runtime_manager.runtime_binding import RuntimeBinding, RuntimeBindingStore
            store_path = Path(directory) / 'bindings.json'
            store = RuntimeBindingStore(store_path)
            for row in bindings:
                store.create(RuntimeBinding(**row))
            child = replace(store.require('new'), binding_id='third',
                effective_at='2026-12-03T09:00:00Z', metadata={
                    'tenant_id': 'tenant-a', 'persona_id': 'persona-a',
                    'replacement_kind': 'forward', 'replacement_parent_binding_id': 'new'})
            store.cutover('new', child, retired_at=child.effective_at)
            catalog = [row.to_dict() for row in RuntimeBindingStore(store_path).list_all()]
            successor = PaperExecutionAlgorithm(state_path=path)
            self.assertTrue(successor.BindPerformanceAccount(child.to_dict(), catalog, history=history),
                            successor.performance_ledger())
            after = successor.performance_ledger()
            for key in ('cash', 'positions', 'realized_pnl', 'total_costs', 'fill_count'):
                self.assertEqual(after[key], before[key])
            self.assertEqual(after['binding_lineage'], ['old', 'new', 'third'])
            self.assertEqual(successor.drawdown_ladder_state()['state'], 'reduce_only')
            self.assertEqual(successor.drawdown_ladder_state()['peak'], 120000.0)
            self.assertEqual(json.loads(path.read_text())['drawdown_ladder']['state'], 'reduce_only')

    def test_native_lineage_invalid_edges_refuse_without_replacing_book(self):
        import copy
        bindings = self.native_bindings()
        fill = self.fill('old:1', 'old', 1, 6, 100, 1)
        cases = {}
        for field, value in (('runtime_id', 'other'), ('capital_pool_id', 'other'),
                             ('tenant_id', 'other'), ('persona_id', 'other'),
                             ('deployment_mode', 'live')):
            bad = copy.deepcopy(bindings)
            # RuntimeBinding persists tenant/persona inside metadata.
            target = bad[0]['metadata'] if field in {'tenant_id', 'persona_id'} else bad[0]
            target[field] = value
            cases[field] = bad
        for key, value in (('replacement_kind', 'rollback'), ('replacement_kind', None),
                           ('replacement_parent_binding_id', 'missing')):
            bad = copy.deepcopy(bindings)
            bad[1]['metadata'][key] = value
            cases[key + str(value)] = bad
        for field in ('rollback_parent', 'rollback_action_type'):
            for index in (0, 1):
                bad = copy.deepcopy(bindings)
                bad[index][field] = 'old' if field == 'rollback_parent' else 'replace'
                cases[field + str(index)] = bad
        bad = copy.deepcopy(bindings)
        bad[0]['status'] = 'active'
        cases['parent_not_retired'] = bad
        bad = copy.deepcopy(bindings)
        bad[0]['replacement_binding_id'] = 'other'
        cases['conflicting_inverse'] = bad
        bad = copy.deepcopy(bindings)
        bad[0]['metadata'].update(replacement_kind='forward', replacement_parent_binding_id='new')
        bad[1]['status'] = 'retired'
        cases['cycle'] = bad
        cases['missing_parent'] = bindings[1:]
        cases['duplicate'] = bindings + [bindings[0]]
        cases['disconnected'] = bindings + [dict(bindings[0], binding_id='unrelated')]
        for foreign in (False, True):
            other = copy.deepcopy(bindings[1])
            other.update(binding_id='competitor', status='retired')
            if foreign:
                other.update(runtime_id='other-runtime', capital_pool_id='other-pool')
            cases['ambiguous' + str(foreign)] = bindings + [other]
        history = {'complete': True, 'initial_cash': 100000, 'events': [fill]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'book.json'
            original = PaperExecutionAlgorithm(state_path=path)
            self.assertTrue(original.BindPerformanceAccount(bindings[0], bindings[:1], history=history))
            before = path.read_bytes()
            for name, catalog in cases.items():
                with self.subTest(case=name):
                    algo = PaperExecutionAlgorithm(state_path=path)
                    self.assertFalse(algo.BindPerformanceAccount(bindings[1], catalog, history=history))
                    self.assertTrue(algo.performance_ledger()['state_binding_error'])
                    self.assertEqual(path.read_bytes(), before)
                    self.assertEqual(algo.performance_ledger()['positions'], original.performance_ledger()['positions'])

    def test_legacy_single_binding_and_consistent_adapter_inverse_remain_valid(self):
        from services.execution.lean_runtime.paper_runtime import verified_paper_account_lineage
        bindings = self.bindings()
        self.assertEqual(verified_paper_account_lineage(bindings[0], bindings[:1]), bindings[:1])
        bindings[0]['replacement_binding_id'] = 'new'
        self.assertEqual(verified_paper_account_lineage(bindings[1], bindings), bindings)

    def test_account_byte_cap_refuses_before_replacing_existing_book(self):
        bindings = self.bindings()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'book.json'
            algo = PaperExecutionAlgorithm(state_path=path)
            self.assertTrue(algo.BindPerformanceAccount(bindings[-1], bindings, history={
                'complete': True, 'initial_cash': 100000,
                'events': [self.fill('original', 'old', 1, 6, 100, 1)]}))
            before = path.read_bytes()
            algo._performance_window_state = {'oversize': 'x' * (8 * 1024 * 1024)}
            self.assertFalse(algo._persist_state())
            self.assertIn('paper_account_ledger_byte_limit', algo._state_error)
            self.assertEqual(path.read_bytes(), before)

    def test_production_boot_reads_once_and_failure_preserves_account_bytes(self):
        from io import BytesIO
        from types import SimpleNamespace
        from services.execution.lean_runtime.paper_runtime import paper_account_state_filename, paper_account_identity
        bindings = self.native_bindings()
        binding = bindings[-1]
        history = {'complete': True, 'events': [self.fill('old:1', 'old', 1, 6, 100, 1)],
                   'initial_cash': 100000, 'paper_account': paper_account_identity(binding),
                   'binding_lineage': ['old', 'new']}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'PANTHEON_TENANT_ID': 'tenant-a'}):
            path = Path(directory) / paper_account_state_filename(binding)
            service = PaperRuntimeService.__new__(PaperRuntimeService)
            service._algo = PaperExecutionAlgorithm(state_path=path)
            service._identity = SimpleNamespace(runtime_id='runtime-a', capital_pool_id='pool-a', telemetry_url='http://telemetry')
            service._runtime_manager_client = SimpleNamespace(list_by_pool=lambda pid: bindings)
            service._account_ledger_enabled = True
            service._account_adoption_attempt = None
            with patch('urllib.request.urlopen', side_effect=lambda *a, **kw: BytesIO(json.dumps(history).encode())) as source:
                self.assertTrue(service._bind_performance_ledger(binding), service._algo.performance_ledger())
                self.assertTrue(service._bind_performance_ledger(binding))
                self.assertEqual(source.call_count, 1)
            before = path.read_bytes()
            service._algo = PaperExecutionAlgorithm(state_path=path)
            service._account_adoption_attempt = None
            with patch('urllib.request.urlopen', side_effect=lambda *a, **kw: BytesIO(json.dumps({
                'complete': False, 'reason': 'paper_account_history_page_limit'}).encode())) as source:
                self.assertFalse(service._bind_performance_ledger(binding))
                self.assertFalse(service._bind_performance_ledger(binding))
                self.assertEqual(source.call_count, 1)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(service._algo._state_binding_error, 'paper_account_history_page_limit')

    def test_transient_account_reads_retry_after_backoff_without_restart(self):
        from io import BytesIO
        from types import SimpleNamespace
        from urllib.error import HTTPError, URLError
        from services.execution.lean_runtime.paper_runtime import paper_account_state_filename, paper_account_identity
        bindings = self.native_bindings()
        binding = bindings[-1]
        history = {'complete': True, 'events': [self.fill('old:1', 'old', 1, 6, 100, 1)],
                   'initial_cash': 100000, 'paper_account': paper_account_identity(binding),
                   'binding_lineage': ['old', 'new']}
        for failure in ('timeout', 'connection', '503', 'page_timeout', 'deadline', 'read_failed'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory, \
                    patch.dict(os.environ, {'PANTHEON_TENANT_ID': 'tenant-a'}):
                path = Path(directory) / paper_account_state_filename(binding)
                service = PaperRuntimeService.__new__(PaperRuntimeService)
                service._algo = PaperExecutionAlgorithm(state_path=path)
                service._identity = SimpleNamespace(runtime_id='runtime-a', capital_pool_id='pool-a', telemetry_url='http://telemetry')
                service._runtime_manager_client = SimpleNamespace(list_by_pool=lambda pid: bindings)
                service._account_ledger_enabled = True
                service._account_adoption_attempt = None
                before = path.read_bytes() if path.exists() else None
                reason = {'page_timeout': 'paper_account_history_page_timeout',
                          'deadline': 'paper_account_history_deadline',
                          'read_failed': 'paper_account_durable_history_read_failed'}.get(failure)
                first = (TimeoutError('slow source') if failure == 'timeout' else
                         URLError('connection refused') if failure == 'connection' else
                         HTTPError('http://telemetry', 503, 'Unavailable', {}, BytesIO(b'busy')) if failure == '503' else
                         BytesIO(json.dumps({'complete': False, 'reason': reason}).encode()))
                with patch('urllib.request.urlopen', side_effect=[first, BytesIO(json.dumps(history).encode())]) as source, \
                        patch('services.execution.lean_runtime.paper_runtime.time.monotonic', return_value=100) as clock, \
                        self.assertLogs('services.execution.lean_runtime.paper_runtime', level='WARNING') as logs:
                    self.assertFalse(service._bind_performance_ledger(binding))
                    self.assertEqual(service._account_adoption_retry[1:], (1, 105))
                    self.assertIn('retry_in_seconds=5', logs.output[0])
                    self.assertEqual(path.read_bytes() if path.exists() else None, before)
                    clock.return_value = 104.9
                    self.assertFalse(service._bind_performance_ledger(binding))
                    self.assertEqual(source.call_count, 1)
                    clock.return_value = 105
                    self.assertTrue(service._bind_performance_ledger(binding), service._algo.performance_ledger())
                    self.assertTrue(service._bind_performance_ledger(binding))
                    self.assertEqual(source.call_count, 2)
                    self.assertIsNone(service._account_adoption_retry)
                    self.assertEqual(service._algo.performance_ledger()['fill_count'], 1)

    def test_loopback_short_http_bodies_retry_without_replacing_book(self):
        from http.server import BaseHTTPRequestHandler
        from types import SimpleNamespace
        from services.execution.lean_runtime.paper_runtime import paper_account_state_filename, paper_account_identity
        bindings = self.native_bindings()
        binding = bindings[-1]
        history = {'complete': True, 'events': [self.fill('old:1', 'old', 1, 6, 100, 1)],
                   'initial_cash': 100000, 'paper_account': paper_account_identity(binding),
                   'binding_lineage': ['old', 'new']}
        payload = json.dumps(history).encode()
        # Exercise urllib/http.client framing, including a short body which is
        # already valid JSON. A complete malformed JSON response stays final.
        for failure in ('chunked', 'fixed_length', 'fixed_length_valid_json', 'typed_503',
                        'malformed_json', 'byte_limit'):
            for existing_book in (False, True):
                with self.subTest(failure=failure, existing_book=existing_book), \
                        tempfile.TemporaryDirectory() as directory, \
                        patch.dict(os.environ, {'PANTHEON_TENANT_ID': 'tenant-a'}):
                    reads = []

                    class HistoryHandler(BaseHTTPRequestHandler):
                        protocol_version = 'HTTP/1.1'

                        def do_GET(self):
                            reads.append((self.path, self.headers.get('X-Tenant-Id')))
                            first = len(reads) == 1
                            body = payload
                            if first and failure == 'typed_503':
                                body = b'{"complete":false,"reason":"paper_account_history_page_timeout"}'
                            elif first and failure == 'malformed_json':
                                body = b'{invalid json}'
                            elif first and failure == 'byte_limit':
                                body = b' ' * (32 * 1024 * 1024 + 1)
                            self.send_response(503 if first and failure == 'typed_503' else 200)
                            self.send_header('Connection', 'close')
                            if first and failure == 'chunked':
                                self.send_header('Transfer-Encoding', 'chunked')
                            else:
                                advertised = len(body) + (10 if first and failure in
                                                         ('fixed_length_valid_json', 'byte_limit') else 0)
                                self.send_header('Content-Length', str(advertised))
                            self.end_headers()
                            if first and failure == 'chunked':
                                # Close mid-chunk, without a terminal zero chunk.
                                body = b'%x\r\n' % len(body) + body[:len(body) // 2]
                            elif first and failure == 'fixed_length':
                                body = body[:len(body) // 2]
                            self.wfile.write(body)
                            self.wfile.flush()
                            self.close_connection = True

                        def log_message(self, *args):
                            pass

                    server = ThreadingHTTPServer(('127.0.0.1', 0), HistoryHandler)
                    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
                    thread.start()
                    try:
                        path = Path(directory) / paper_account_state_filename(binding)
                        if existing_book:
                            original = PaperExecutionAlgorithm(state_path=path)
                            self.assertTrue(original.BindPerformanceAccount(bindings[0], bindings[:1], history=history))
                        before = path.read_bytes() if path.exists() else None
                        service = PaperRuntimeService.__new__(PaperRuntimeService)
                        service._algo = PaperExecutionAlgorithm(state_path=path)
                        service._identity = SimpleNamespace(runtime_id='runtime-a', capital_pool_id='pool-a',
                            telemetry_url=f'http://127.0.0.1:{server.server_port}')
                        service._runtime_manager_client = SimpleNamespace(list_by_pool=lambda pid: bindings)
                        service._account_ledger_enabled = True
                        service._account_adoption_attempt = None
                        with patch('services.execution.lean_runtime.paper_runtime.time.monotonic', return_value=100) as clock:
                            self.assertFalse(service._bind_performance_ledger(binding))
                            self.assertEqual(path.read_bytes() if path.exists() else None, before)
                            retryable = failure not in ('malformed_json', 'byte_limit')
                            expected_reason = ('paper_account_history_byte_limit' if failure == 'byte_limit' else
                                               'paper_account_history_page_timeout' if failure == 'typed_503' else
                                               'paper_account_history_owner_unavailable')
                            self.assertEqual(service._algo._state_binding_error, expected_reason)
                            if retryable:
                                self.assertEqual(service._account_adoption_retry[1:], (1, 105))
                            else:
                                self.assertIsNone(service._account_adoption_retry)
                            clock.return_value = 104.9
                            self.assertFalse(service._bind_performance_ledger(binding))
                            self.assertEqual(len(reads), 1)
                            # Same process and binding; no sleep/restart or mocked HTTP read.
                            clock.return_value = 406
                            self.assertEqual(service._bind_performance_ledger(binding), retryable)
                            self.assertEqual(service._bind_performance_ledger(binding), retryable)
                            self.assertEqual(len(reads), 2 if retryable else 1)
                            self.assertIsNone(service._account_adoption_retry)
                            if retryable:
                                ledger = service._algo.performance_ledger()
                                self.assertEqual(ledger['cash'], 99400)
                                self.assertEqual(ledger['fill_count'], 1)
                                self.assertEqual(ledger['positions'][0]['quantity'], 6)
                                self.assertEqual(ledger['binding_lineage'], ['old', 'new'])
                            else:
                                self.assertEqual(path.read_bytes() if path.exists() else None, before)
                        self.assertEqual(reads, [('/api/telemetry/paper-accounts/runtime-a/history?binding_id=new', 'tenant-a')]
                                         * (2 if retryable else 1))
                    finally:
                        server.shutdown()
                        server.server_close()
                        thread.join(timeout=3)
                    self.assertFalse(thread.is_alive())

    def test_retry_backoff_is_capped_and_semantic_refusals_remain_final(self):
        from io import BytesIO
        from types import SimpleNamespace
        from urllib.error import HTTPError
        from services.execution.lean_runtime.paper_runtime import paper_account_state_filename
        bindings = self.native_bindings()
        binding = bindings[-1]
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'PANTHEON_TENANT_ID': 'tenant-a'}):
            service = PaperRuntimeService.__new__(PaperRuntimeService)
            service._algo = PaperExecutionAlgorithm(state_path=Path(directory) / paper_account_state_filename(binding))
            service._identity = SimpleNamespace(runtime_id='runtime-a', capital_pool_id='pool-a', telemetry_url='http://telemetry')
            service._runtime_manager_client = SimpleNamespace(list_by_pool=lambda pid: bindings)
            service._account_ledger_enabled = True
            service._account_adoption_attempt = None
            with patch('urllib.request.urlopen', side_effect=TimeoutError('slow')) as source, \
                    patch('services.execution.lean_runtime.paper_runtime.time.monotonic', return_value=0) as clock:
                for delay in (5, 10, 20, 40, 80, 160, 300, 300):
                    self.assertFalse(service._bind_performance_ledger(binding))
                    self.assertEqual(service._account_adoption_retry[2] - clock.return_value, delay)
                    clock.return_value = service._account_adoption_retry[2]
                self.assertEqual(source.call_count, 8)
            # Even an HTTP 503 must not turn a typed semantic refusal into a retry.
            for reason in ('paper_account_history_identity_mismatch', 'paper_account_forward_lineage_unverified',
                           'paper_account_committed_fill_history_gap', 'paper_account_history_event_id_conflict',
                           'paper_account_history_lineage_mismatch', 'paper_account_history_page_limit',
                           'paper_account_history_byte_limit'):
                service._account_adoption_attempt = None
                service._account_adoption_retry = None
                response = HTTPError('http://telemetry', 503, 'Refused', {},
                                     BytesIO(json.dumps({'complete': False, 'reason': reason}).encode()))
                with patch('urllib.request.urlopen', side_effect=response) as source, \
                        patch('services.execution.lean_runtime.paper_runtime.time.monotonic', return_value=10000):
                    self.assertFalse(service._bind_performance_ledger(binding))
                    self.assertIsNone(service._account_adoption_retry)
                    self.assertFalse(service._bind_performance_ledger(binding))
                    self.assertEqual(source.call_count, 1)
                    self.assertEqual(service._algo._state_binding_error, reason)

    def test_settled_predecessor_sell_consumed_by_successor_closes_long(self):
        from services.execution.lean_runtime.test_paper_signal_producer import retirement_r2_case
        from services.execution.lean_runtime.signal_consumer import SignalConsumer
        producer, stores, old, new, pending = retirement_r2_case(with_replacement_decision=False)
        # The recorded parked decision is released by the real producer into
        # the successor queue. Make it a close of the predecessor's six shares.
        pending[0]['decision_out'].update(action='SELL', direction='SHORT', quantity=6)
        pending[0]['decision_out']['metadata']['target_notional'] = 0
        stores[old['binding_id']]._decision_records[pending[0]['decision_id'] + '#intraday-pending'] = pending[0]
        self.assertEqual(producer.tick([new, old], '2026-12-02T09:00:00Z')[old['binding_id']], 1)
        queued = stores[new['binding_id']].get_pending()
        self.assertEqual(queued[0]['binding_id'], new['binding_id'])
        for signal in queued:
            stores[new['binding_id']].enqueue(signal)
        identity = {key: old[key] for key in ('runtime_id', 'capital_pool_id', 'deployment_mode')}
        identity['tenant_id'] = old.get('tenant_id') or 'default'
        old.update(identity)
        new.update(identity)
        symbol = queued[0]['symbol']
        fill = self.fill('original-long', old['binding_id'], 1, 6, 100, 1)
        fill.update({key: identity[key] for key in ('tenant_id', 'runtime_id', 'capital_pool_id')})
        fill['metadata']['symbol'] = symbol
        with tempfile.TemporaryDirectory() as directory:
            observed = []
            algo = PaperExecutionAlgorithm(state_path=Path(directory) / 'book.json', event_sink=observed.append,
                                           in_process_broker=True)
            self.assertTrue(algo.BindPerformanceAccount(new, [old, new], history={
                'complete': True, 'events': [fill], 'initial_cash': 100000}), algo.performance_ledger())
            consumer = SignalConsumer(store_client=stores[new['binding_id']], binding_id=new['binding_id'],
                                      runtime_id=new['runtime_id'], capital_pool_id=new['capital_pool_id'])
            algo.Time = datetime(2026, 12, 2, 9, 1, tzinfo=timezone.utc)
            algo.BindRuntimeBinding(new)
            consumer.drain(algo=algo)
            consumer.flush_rebalance(queued[0]['run_id'], algo)
            self.assertEqual(algo._fill_count, 2, [(e.event_type, e.metadata.get('noop_reason'),
                e.metadata.get('execution_error_message')) for e in observed])
            self.assertFalse(any(abs(row['quantity']) > 1e-12 for row in algo.performance_ledger()['positions']))

    @staticmethod
    def bindings():
        identity = {"tenant_id": "tenant-a", "runtime_id": "runtime-a",
                    "capital_pool_id": "pool-a", "deployment_mode": "paper"}
        return [
            dict(identity, binding_id="old", status="retired"),
            dict(identity, binding_id="new", status="active", metadata={
                "replacement_kind": "forward", "replacement_parent_binding_id": "old"}),
        ]

    @classmethod
    def fill(cls, eid, bid, number, quantity, price, minute):
        identity = cls.bindings()[0]
        return {
            "event_id": eid, "event_type": "paper_fill_simulated", "binding_id": bid,
            "tenant_id": identity["tenant_id"], "runtime_id": identity["runtime_id"],
            "capital_pool_id": identity["capital_pool_id"], "deployment_stage": "paper",
            "created_at": f"2026-12-01T10:{minute:02d}:00Z",
            "metadata": {"symbol": "2330.TW", "ledger_committed": True,
                         "ledger_fill_count": number, "fee": 0, "tax": 0},
            "metrics": {"fill_quantity": quantity, "fill_price": price},
        }

    def test_forward_replacement_carries_book_and_sell_closes_long(self):
        bindings = self.bindings()
        first = self.fill("first", "old", 1, 6, 100, 1)
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "account.json")
            old = PaperExecutionAlgorithm(initial_cash=100000, state_path=path)
            self.assertTrue(old.BindPerformanceAccount(bindings[0], [bindings[0]], history={
                "complete": True, "events": [first], "initial_cash": 100000}))
            before = old.performance_ledger()
            successor = PaperExecutionAlgorithm(state_path=path)
            self.assertTrue(successor.BindPerformanceAccount(bindings[1], bindings, history={
                "complete": True, "events": [first], "initial_cash": 100000}),
                successor.performance_ledger()["state_binding_error"])
            after = successor.performance_ledger()
            for key in ("cash", "positions", "realized_pnl", "total_costs", "fill_count"):
                self.assertEqual(after[key], before[key])
            self.assertEqual(after["binding_lineage"], ["old", "new"])
            successor._commit_fill("2330.TW", next_quantity=0, next_cash=100060,
                                   execution_price=110)
            ledger = successor.performance_ledger()
            self.assertEqual(ledger["positions"], [])
            self.assertEqual(ledger["fill_count"], 2)
            self.assertEqual(ledger["realized_pnl"], 60)
            self.assertFalse(successor.instrument_positions)
            self.assertEqual(len(successor._instrument_positions), 1)
            reloaded = PaperExecutionAlgorithm(state_path=path)
            self.assertIsNone(reloaded.performance_ledger()["state_load_error"])
            self.assertEqual(reloaded.performance_ledger()["binding_lineage"], ["old", "new"])

    def test_missing_and_short_ledger_replay_all_bindings_including_new_fill(self):
        from services.execution.lean_runtime.paper_runtime import paper_account_identity
        bindings = self.bindings()
        events = [self.fill("first", "old", 1, 6, 100, 1),
                  self.fill("close", "new", 2, -6, 110, 2),
                  self.fill("reopen", "new", 3, 6, 105, 3)]
        account = paper_account_identity(bindings[-1])
        for event in events[1:]:
            event["metadata"]["paper_account"] = account
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "account.json")
            algo = PaperExecutionAlgorithm(initial_cash=100000, state_path=path)
            self.assertTrue(algo.BindPerformanceAccount(bindings[-1], bindings, history={
                "complete": True, "events": list(reversed(events[:2])), "initial_cash": 100000}))
            self.assertEqual(algo.performance_ledger()["cash"], 100060)
            short = PaperExecutionAlgorithm(state_path=path)
            self.assertTrue(short.BindPerformanceAccount(bindings[-1], bindings, history={
                "complete": True, "events": list(reversed(events)), "initial_cash": 100000}),
                short.performance_ledger()["state_binding_error"])
            ledger = short.performance_ledger()
            self.assertEqual(ledger["cash"], 99430)
            self.assertEqual({item["symbol"]: item["quantity"] for item in ledger["positions"]},
                             {"2330.TW": 6})
            self.assertEqual(ledger["realized_pnl"], 60)
            self.assertEqual(ledger["fill_count"], 3)
            self.assertEqual(ledger["fill_replay"], {
                "event_count": 3, "first_event_id": "first", "last_event_id": "reopen"})

    def test_gap_unreadable_and_unverified_identity_leave_original_bytes(self):
        bindings = self.bindings()
        fill = self.fill("first", "old", 1, 6, 100, 1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "account.json"
            algo = PaperExecutionAlgorithm(initial_cash=100000, state_path=str(path))
            self.assertTrue(algo.BindPerformanceAccount(bindings[0], [bindings[0]], history={
                "complete": True, "events": [fill], "initial_cash": 100000}))
            original = path.read_bytes()
            cases = []
            for field, value in (("runtime_id", "other"), ("capital_pool_id", "other"),
                                 ("tenant_id", "other"), ("deployment_mode", "live")):
                cases.append(([bindings[0], dict(bindings[1], **{field: value})], [fill]))
            cases.append(([bindings[0], dict(bindings[1], metadata={})], [fill]))
            cases.append((bindings, [dict(fill, metrics=[])]))
            cases.append((bindings, [dict(fill, metadata=dict(fill["metadata"], ledger_fill_count=2))]))
            for catalog, events in cases:
                with self.subTest(catalog=catalog, events=events):
                    candidate = PaperExecutionAlgorithm(state_path=str(path))
                    self.assertFalse(candidate.BindPerformanceAccount(catalog[-1], catalog, history={
                        "complete": True, "events": events, "initial_cash": 100000}))
                    self.assertTrue(candidate.performance_ledger()["state_binding_error"])
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(candidate.performance_ledger()["positions"],
                                     [{"symbol": "2330.TW", "quantity": 6, "price": 100}])

    def test_probe_reads_account_bytes_and_detects_a_reset(self):
        import io
        import runpy
        import sys
        from contextlib import redirect_stdout
        from services.execution.lean_runtime.paper_runtime import paper_account_state_filename
        probe = runpy.run_path(str(Path(__file__).resolve().parents[3]
                                   / "acceptance/probes/paper-ledger-carry-across-bindings"))
        with patch.object(sys, "argv", ["paper-ledger-carry-across-bindings"]), \
                patch.dict(os.environ, {}, clear=True), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(probe["main"](), 77)
            self.assertEqual(json.loads(output.getvalue())["status"], "unverifiable")
        bindings = self.bindings()
        events = [self.fill("first", "old", 1, 6, 100, 1)]
        history = {"complete": True, "initial_cash": 100000, "events": events}
        snapshot = {"bindings": bindings, "histories": {"runtime-a": history}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / paper_account_state_filename(bindings[-1])
            algo = PaperExecutionAlgorithm(initial_cash=100000, state_path=str(path))
            self.assertTrue(algo.BindPerformanceAccount(bindings[-1], bindings, history=history))
            before = {item.name: item.read_bytes() for item in Path(directory).iterdir()}
            result = probe["audit"](snapshot, directory, ["runtime-a"])
            self.assertEqual(result[0]["status"], "passed")
            self.assertEqual(before, {item.name: item.read_bytes() for item in Path(directory).iterdir()})
            payload = json.loads(path.read_text())
            payload.update(fill_count=0, holdings={}, cash=100000)
            path.write_text(json.dumps(payload))
            with self.assertRaisesRegex(ValueError, "paper_account_probe_cash_mismatch"):
                probe["audit"](snapshot, directory, ["runtime-a"])

    @staticmethod
    def hosted_lineage(runtime_id, pool_id, persona_id, binding_ids):
        """Three-binding native forward lineage matching hosted catalog shape."""
        rows = []
        for idx, bid in enumerate(binding_ids):
            meta = {"tenant_id": "tenant-dev", "persona_id": persona_id}
            if idx > 0:
                meta.update(
                    replacement_kind="forward",
                    replacement_parent_binding_id=binding_ids[idx - 1],
                )
            rows.append({
                "binding_id": bid,
                "runtime_id": runtime_id,
                "capital_pool_id": pool_id,
                "deployment_mode": "paper",
                "status": "active" if idx == len(binding_ids) - 1 else "retired",
                "effective_at": f"2026-11-{10 + idx * 10:02d}T01:00:00Z",
                "metadata": meta,
            })
        return rows

    @classmethod
    def hosted_closed_segment_fixtures(cls):
        """Deterministic fixtures matching the three real hosted trading accounts."""
        def _base_event(eid, event_type, bid, rid, pid, at, metadata, metrics):
            return {
                "event_id": eid,
                "event_type": event_type,
                "binding_id": bid,
                "tenant_id": "tenant-dev",
                "runtime_id": rid,
                "capital_pool_id": pid,
                "deployment_stage": "paper",
                "created_at": at,
                "metadata": metadata,
                "metrics": metrics,
            }

        # 1. 青禾 rt-ad81501b: legacy no-cost cash-share ancestor (2330.TWSE +43 -43 +1 -1)
        qinghe_bindings = cls.hosted_lineage(
            "rt-ad81501b", "pool-qinghe", "persona-qinghe",
            ["rb-3823397e", "rb-eb74118d", "rb-4da67abc"],
        )
        qinghe_fills = [
            _base_event(
                "qh-1", "paper_fill_simulated", "rb-3823397e", "rt-ad81501b", "pool-qinghe",
                "2026-11-10T02:00:00Z",
                {"symbol": "2330.TWSE", "ledger_committed": True, "ledger_fill_count": 1, "ledger_cash": 54850.0},
                {"fill_quantity": 43.0, "fill_price": 1050.0},
            ),
            _base_event(
                "qh-2", "paper_fill_simulated", "rb-3823397e", "rt-ad81501b", "pool-qinghe",
                "2026-11-12T02:00:00Z",
                {"symbol": "2330.TWSE", "ledger_committed": True, "ledger_fill_count": 2, "ledger_cash": 102150.0},
                {"fill_quantity": -43.0, "fill_price": 1100.0},
            ),
            _base_event(
                "qh-3", "paper_fill_simulated", "rb-3823397e", "rt-ad81501b", "pool-qinghe",
                "2026-11-14T02:00:00Z",
                {"symbol": "2330.TWSE", "ledger_committed": True, "ledger_fill_count": 3, "ledger_cash": 101050.0},
                {"fill_quantity": 1.0, "fill_price": 1100.0},
            ),
            _base_event(
                "qh-4", "paper_fill_simulated", "rb-3823397e", "rt-ad81501b", "pool-qinghe",
                "2026-11-16T02:00:00Z",
                {"symbol": "2330.TWSE", "ledger_committed": True, "ledger_fill_count": 4, "ledger_cash": 102230.0},
                {"fill_quantity": -1.0, "fill_price": 1180.0},
            ),
            _base_event(
                "qh-5", "paper_fill_simulated", "rb-eb74118d", "rt-ad81501b", "pool-qinghe",
                "2026-11-21T02:00:00Z",
                {"symbol": "2330.TWSE", "kind": "cash_share", "ledger_committed": True, "ledger_fill_count": 1,
                 "ledger_cash": 92215.75, "fee": 14.25, "tax": 0.0, "ledger_initial_cash": 100000.0},
                {"fill_quantity": 10.0, "fill_price": 1000.0},
            ),
            _base_event(
                "qh-6", "paper_fill_simulated", "rb-eb74118d", "rt-ad81501b", "pool-qinghe",
                "2026-11-25T02:00:00Z",
                {"symbol": "2330.TWSE", "kind": "cash_share", "ledger_committed": True, "ledger_fill_count": 2,
                 "ledger_cash": 101673.71, "fee": 13.54, "tax": 28.50, "ledger_initial_cash": 100000.0},
                {"fill_quantity": -10.0, "fill_price": 950.0},
            ),
            _base_event(
                "qh-7", "paper_fill_simulated", "rb-4da67abc", "rt-ad81501b", "pool-qinghe",
                "2026-12-01T02:00:00Z",
                {"symbol": "2330.TWSE", "kind": "cash_share", "ledger_committed": True, "ledger_fill_count": 1,
                 "ledger_cash": 88674.09, "fee": 21.62, "tax": 0.0, "ledger_initial_cash": 100000.0},
                {"fill_quantity": 6.0, "fill_price": 2163.0},
            ),
        ]
        qinghe_snap = _base_event(
            "qh-snap-1", "pnl_snapshot", "rb-3823397e", "rt-ad81501b", "pool-qinghe",
            "2026-11-16T06:52:00Z",
            {"runtime_binding_id": "rb-3823397e"},
            {"initial_cash": 100000.0, "cash": 102230.0, "fill_count": 4, "open_position_count": 0, "pnl": 2230.0},
        )

        # 2. 澄川 rt-3252fa75: legacy no-cost cash-share ancestor (2317.TWSE +414 -414 +1 -1)
        chengchuan_bindings = cls.hosted_lineage(
            "rt-3252fa75", "pool-chengchuan", "persona-chengchuan",
            ["rb-7f3c1be5", "rb-a2cb762c", "rb-8d0d3156"],
        )
        chengchuan_fills = [
            _base_event(
                "cc-1", "paper_fill_simulated", "rb-7f3c1be5", "rt-3252fa75", "pool-chengchuan",
                "2026-11-10T02:00:00Z",
                {"symbol": "2317.TWSE", "ledger_committed": True, "ledger_fill_count": 1, "ledger_cash": 10990.0},
                {"fill_quantity": 414.0, "fill_price": 215.0},
            ),
            _base_event(
                "cc-2", "paper_fill_simulated", "rb-7f3c1be5", "rt-3252fa75", "pool-chengchuan",
                "2026-11-12T02:00:00Z",
                {"symbol": "2317.TWSE", "ledger_committed": True, "ledger_fill_count": 2, "ledger_cash": 99379.0},
                {"fill_quantity": -414.0, "fill_price": 213.5},
            ),
            _base_event(
                "cc-3", "paper_fill_simulated", "rb-7f3c1be5", "rt-3252fa75", "pool-chengchuan",
                "2026-11-14T02:00:00Z",
                {"symbol": "2317.TWSE", "ledger_committed": True, "ledger_fill_count": 3, "ledger_cash": 99164.0},
                {"fill_quantity": 1.0, "fill_price": 215.0},
            ),
            _base_event(
                "cc-4", "paper_fill_simulated", "rb-7f3c1be5", "rt-3252fa75", "pool-chengchuan",
                "2026-11-16T02:00:00Z",
                {"symbol": "2317.TWSE", "ledger_committed": True, "ledger_fill_count": 4, "ledger_cash": 99356.5},
                {"fill_quantity": -1.0, "fill_price": 192.5},
            ),
            _base_event(
                "cc-5", "paper_fill_simulated", "rb-a2cb762c", "rt-3252fa75", "pool-chengchuan",
                "2026-12-01T02:00:00Z",
                {"symbol": "2317.TWSE", "kind": "cash_share", "ledger_committed": True, "ledger_fill_count": 1,
                 "ledger_cash": 89555.05, "fee": 13.95, "tax": 0.0, "ledger_initial_cash": 100000.0},
                {"fill_quantity": 45.0, "fill_price": 217.5},
            ),
        ]
        chengchuan_snap = _base_event(
            "cc-snap-1", "pnl_snapshot", "rb-7f3c1be5", "rt-3252fa75", "pool-chengchuan",
            "2026-11-16T06:52:00Z",
            {"runtime_binding_id": "rb-7f3c1be5"},
            {"initial_cash": 100000.0, "cash": 99356.5, "fill_count": 4, "open_position_count": 0, "pnl": -643.5},
        )

        # 3. 衡岳 rt-3b65a843: closed stock-future ancestor (ssf:SRF:202611 +2 -2 +2 -2, multiplier 1000)
        hengyue_bindings = cls.hosted_lineage(
            "rt-3b65a843", "pool-hengyue", "persona-hengyue",
            ["rb-3516fc86", "rb-2b0df305", "rb-d2ad01c5"],
        )
        hengyue_fills = [
            _base_event(
                "hy-1", "paper_fill_simulated", "rb-3516fc86", "rt-3b65a843", "pool-hengyue",
                "2026-11-10T02:00:00Z",
                {"symbol": "0050.TWSE", "instrument_id": "ssf:SRF:202611", "kind": "stock_future",
                 "multiplier": 1000.0, "fee": 40.0, "tax": 2.40,
                 "ledger_committed": True, "ledger_fill_count": 1, "ledger_cash": 99957.60},
                {"fill_quantity": 2.0, "fill_price": 60.0},
            ),
            _base_event(
                "hy-2", "paper_fill_simulated", "rb-3516fc86", "rt-3b65a843", "pool-hengyue",
                "2026-11-12T02:00:00Z",
                {"symbol": "0050.TWSE", "instrument_id": "ssf:SRF:202611", "kind": "stock_future",
                 "multiplier": 1000.0, "fee": 40.0, "tax": 2.56,
                 "ledger_committed": True, "ledger_fill_count": 2, "ledger_cash": 107915.04},
                {"fill_quantity": -2.0, "fill_price": 64.0},
            ),
            _base_event(
                "hy-3", "paper_fill_simulated", "rb-3516fc86", "rt-3b65a843", "pool-hengyue",
                "2026-11-14T02:00:00Z",
                {"symbol": "0050.TWSE", "instrument_id": "ssf:SRF:202611", "kind": "stock_future",
                 "multiplier": 1000.0, "fee": 40.0, "tax": 2.52,
                 "ledger_committed": True, "ledger_fill_count": 3, "ledger_cash": 107872.52},
                {"fill_quantity": 2.0, "fill_price": 63.0},
            ),
            _base_event(
                "hy-4", "paper_fill_simulated", "rb-3516fc86", "rt-3b65a843", "pool-hengyue",
                "2026-11-16T02:00:00Z",
                {"symbol": "0050.TWSE", "instrument_id": "ssf:SRF:202611", "kind": "stock_future",
                 "multiplier": 1000.0, "fee": 40.0, "tax": 2.69,
                 "ledger_committed": True, "ledger_fill_count": 4, "ledger_cash": 115619.83},
                {"fill_quantity": -2.0, "fill_price": 66.895},
            ),
            _base_event(
                "hy-5", "paper_fill_simulated", "rb-2b0df305", "rt-3b65a843", "pool-hengyue",
                "2026-11-21T02:00:00Z",
                {"symbol": "0050.TWSE", "kind": "cash_share", "ledger_committed": True, "ledger_fill_count": 1,
                 "ledger_cash": 103602.73, "fee": 17.10, "tax": 0.0, "ledger_initial_cash": 100000.0},
                {"fill_quantity": 200.0, "fill_price": 60.0},
            ),
            _base_event(
                "hy-6", "paper_fill_simulated", "rb-2b0df305", "rt-3b65a843", "pool-hengyue",
                "2026-11-25T02:00:00Z",
                {"symbol": "0050.TWSE", "kind": "cash_share", "ledger_committed": True, "ledger_fill_count": 2,
                 "ledger_cash": 108764.78, "fee": 7.39, "tax": 15.56, "ledger_initial_cash": 100000.0},
                {"fill_quantity": -85.0, "fill_price": 61.0},
            ),
            _base_event(
                "hy-7", "paper_fill_simulated", "rb-d2ad01c5", "rt-3b65a843", "pool-hengyue",
                "2026-12-01T02:00:00Z",
                {"symbol": "0050.TWSE", "kind": "cash_share", "ledger_committed": True, "ledger_fill_count": 1,
                 "ledger_cash": 102555.94, "fee": 8.84, "tax": 0.0, "ledger_initial_cash": 100000.0},
                {"fill_quantity": 100.0, "fill_price": 62.0},
            ),
        ]
        hengyue_snap = _base_event(
            "hy-snap-1", "pnl_snapshot", "rb-3516fc86", "rt-3b65a843", "pool-hengyue",
            "2026-11-16T06:52:00Z",
            {"runtime_binding_id": "rb-3516fc86"},
            {"initial_cash": 100000.0, "cash": 115619.83, "fill_count": 4, "open_position_count": 0, "pnl": 15619.83},
        )
        return {
            "rt-ad81501b": {
                "bindings": qinghe_bindings, "fills": qinghe_fills, "snapshot": qinghe_snap,
                "expected_cash": 88674.09, "expected_holdings": {"2330.TWSE": 6.0},
                "expected_fill_count": 7, "expected_closed": ["rb-3823397e"],
                "expected_total_costs": 77.91, "expected_realized_pnl": 1730.0,
                "expected_net_realized": 1652.09,
            },
            "rt-3252fa75": {
                "bindings": chengchuan_bindings, "fills": chengchuan_fills, "snapshot": chengchuan_snap,
                "expected_cash": 89555.05, "expected_holdings": {"2317.TWSE": 45.0},
                "expected_fill_count": 5, "expected_closed": ["rb-7f3c1be5"],
                "expected_total_costs": 13.95, "expected_realized_pnl": -643.5,
                "expected_net_realized": -657.45,
            },
            "rt-3b65a843": {
                "bindings": hengyue_bindings, "fills": hengyue_fills, "snapshot": hengyue_snap,
                "expected_cash": 102555.94, "expected_holdings": {"0050.TWSE": 215.0},
                "expected_fill_count": 7, "expected_closed": ["rb-3516fc86"],
                "expected_total_costs": 219.06, "expected_realized_pnl": 15875.0,
                "expected_net_realized": 15655.94,
            },
        }

    def test_verified_closed_ancestor_segments_rebuild_all_three_hosted_shapes_and_pass_probe(self):
        import runpy
        from services.execution.lean_runtime.paper_runtime import paper_account_state_filename
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader

        fixtures = self.hosted_closed_segment_fixtures()
        probe = runpy.run_path(str(Path(__file__).resolve().parents[3]
                                   / "acceptance/probes/paper-ledger-carry-across-bindings"))
        all_bindings = []
        histories = {}
        with tempfile.TemporaryDirectory() as directory:
            for runtime_id, case in fixtures.items():
                all_bindings.extend(case["bindings"])
                rows = list(case["fills"]) + [case["snapshot"]]

                def _make_source(snapshot_rows):
                    def _src(*_a, **_kw):
                        raise AssertionError("partial reader must not be used")
                    _src.paper_account_snapshot = lambda _ids, _tenant: {"complete": True, "events": list(snapshot_rows)}
                    return _src

                history = CanonicalFillHistoryReader(None, _make_source(rows)).complete_paper_account_history(
                    case["bindings"][-1], case["bindings"],
                )
                self.assertTrue(history["complete"], (runtime_id, history))
                self.assertEqual(len(history["events"]), case["expected_fill_count"])
                self.assertIn(case["bindings"][0]["binding_id"], history["pnl_snapshots"])
                histories[runtime_id] = history

                path = Path(directory) / paper_account_state_filename(case["bindings"][-1])
                algo = PaperExecutionAlgorithm(state_path=str(path))
                self.assertTrue(
                    algo.BindPerformanceAccount(case["bindings"][-1], case["bindings"], history=history),
                    (runtime_id, algo.performance_ledger()),
                )
                ledger = algo.performance_ledger()
                self.assertAlmostEqual(ledger["cash"], case["expected_cash"], places=6)
                self.assertAlmostEqual(ledger["total_costs"], case["expected_total_costs"], places=6)
                self.assertAlmostEqual(ledger["realized_pnl"], case["expected_realized_pnl"], places=6)
                self.assertAlmostEqual(
                    ledger["realized_pnl"] - ledger["total_costs"],
                    case["expected_net_realized"],
                    places=6,
                )
                self.assertEqual(ledger["fill_count"], case["expected_fill_count"])
                self.assertEqual(
                    {item["symbol"]: item["quantity"] for item in ledger["positions"]},
                    case["expected_holdings"],
                )
                self.assertEqual(ledger["fill_replay"]["verified_closed_segments"], case["expected_closed"])
                # Reconciliation invariant: equity - initial_cash == realized + unrealized - costs
                algo.assert_ledger_reconciliation()
                # Reload from disk cleanly without load errors.
                reloaded = PaperExecutionAlgorithm(state_path=str(path))
                self.assertIsNone(reloaded.performance_ledger()["state_load_error"])
                self.assertEqual(reloaded.performance_ledger()["fill_count"], case["expected_fill_count"])
                self.assertAlmostEqual(reloaded.performance_ledger()["total_costs"], case["expected_total_costs"], places=6)
                self.assertAlmostEqual(reloaded.performance_ledger()["realized_pnl"], case["expected_realized_pnl"], places=6)

            # Run the read-only probe across all three accounts using the exact same rule.
            before = {item.name: item.read_bytes() for item in Path(directory).iterdir()}
            audit_rows = probe["audit"](
                {"bindings": all_bindings, "histories": histories},
                directory,
                list(fixtures.keys()),
            )
            self.assertEqual([r["status"] for r in audit_rows], ["passed", "passed", "passed"])
            self.assertEqual([r["fill_count"] for r in audit_rows], [7, 5, 7])
            self.assertEqual(before, {item.name: item.read_bytes() for item in Path(directory).iterdir()})

    def test_closed_ancestor_segment_retains_known_costs_and_matches_all_cost_control(self):
        import copy
        import runpy
        from services.execution.lean_runtime.paper_runtime import paper_account_state_filename
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader

        qh = self.hosted_closed_segment_fixtures()["rt-ad81501b"]
        probe = runpy.run_path(str(Path(__file__).resolve().parents[3]
                                   / "acceptance/probes/paper-ledger-carry-across-bindings"))

        def _build_mixed_case(*, omit_zero_on_idx=None, split_fee_tax=False, extra_unrecorded_cash_drop=0.0):
            bindings = copy.deepcopy(qh["bindings"])
            fills = copy.deepcopy(qh["fills"])
            snap = copy.deepcopy(qh["snapshot"])
            for idx in range(4):
                fills[idx]["metadata"]["fee"] = 0.0
                fills[idx]["metadata"]["tax"] = 0.0
            if split_fee_tax:
                fills[0]["metadata"]["fee"] = 4.5
                del fills[0]["metadata"]["tax"]
                del fills[1]["metadata"]["fee"]
                fills[1]["metadata"]["tax"] = 2.5
                del fills[2]["metadata"]["fee"]
                del fills[2]["metadata"]["tax"]
            else:
                fills[0]["metadata"]["fee"] = 7.0
                if omit_zero_on_idx is not None:
                    del fills[omit_zero_on_idx]["metadata"]["fee"]
                    del fills[omit_zero_on_idx]["metadata"]["tax"]
            for idx in range(4):
                fills[idx]["metadata"]["ledger_cash"] -= 7.0
            if extra_unrecorded_cash_drop:
                for idx in range(1, 4):
                    fills[idx]["metadata"]["ledger_cash"] -= extra_unrecorded_cash_drop
            snap["metrics"]["cash"] -= 7.0 + extra_unrecorded_cash_drop
            snap["metrics"]["pnl"] -= 7.0 + extra_unrecorded_cash_drop
            rows = list(fills) + [snap]
            def _src(*_a, **_kw):
                raise AssertionError("partial reader must not be used")
            _src.paper_account_snapshot = lambda _ids, _tenant: {"complete": True, "events": rows}
            history = CanonicalFillHistoryReader(None, _src).complete_paper_account_history(
                bindings[-1], bindings,
            )
            self.assertTrue(history["complete"], history)
            return bindings, history

        def _adopt_and_audit(bindings, history, directory):
            path = Path(directory) / paper_account_state_filename(bindings[-1])
            algo = PaperExecutionAlgorithm(state_path=str(path))
            self.assertTrue(
                algo.BindPerformanceAccount(bindings[-1], bindings, history=history),
                algo.performance_ledger(),
            )
            algo.assert_ledger_reconciliation()
            ledger = algo.performance_ledger()
            audit_rows = probe["audit"](
                {"bindings": bindings, "histories": {"rt-ad81501b": history}},
                directory,
                ["rt-ad81501b"],
            )
            self.assertEqual([r["status"] for r in audit_rows], ["passed"])
            return path, ledger

        # 1. Exact control (all cost fields present -> strict replay) vs fallback
        #    (a different closed-segment fill omits zero fee/tax -> verified closed segment).
        control_bindings, control_history = _build_mixed_case(omit_zero_on_idx=None)
        fallback_bindings, fallback_history = _build_mixed_case(omit_zero_on_idx=1)
        with tempfile.TemporaryDirectory() as d_ctrl, tempfile.TemporaryDirectory() as d_fb:
            _, ctrl = _adopt_and_audit(control_bindings, control_history, d_ctrl)
            fb_path, fb = _adopt_and_audit(fallback_bindings, fallback_history, d_fb)
            self.assertNotIn("verified_closed_segments", ctrl["fill_replay"])
            self.assertEqual(fb["fill_replay"]["verified_closed_segments"], ["rb-3823397e"])
            # Independent numeric truth (not derived from _replay_account_fills):
            # recorded costs = 7.0 + 14.25 + 13.54 + 28.50 + 21.62 = 84.91
            # gross realized = (2150 + 80) - 500 = 1730.00; net realized = 1645.09; cash = 88667.09
            for label, ledger in (("control", ctrl), ("fallback", fb)):
                with self.subTest(case=label):
                    self.assertAlmostEqual(ledger["cash"], 88667.09, places=6)
                    self.assertEqual({p["symbol"]: p["quantity"] for p in ledger["positions"]}, {"2330.TWSE": 6.0})
                    self.assertEqual(ledger["fill_count"], 7)
                    self.assertAlmostEqual(ledger["total_costs"], 84.91, places=6)
                    self.assertAlmostEqual(ledger["realized_pnl"], 1730.0, places=6)
                    self.assertAlmostEqual(ledger["realized_pnl"] - ledger["total_costs"], 1645.09, places=6)
            for field in ("cash", "total_costs", "realized_pnl", "fill_count"):
                self.assertAlmostEqual(fb[field], ctrl[field], places=9)

            # Independent probe check: tampering the ledger to the dropped-cost state
            # (77.91 / 1723.00) must fail closed, AND even if _replay_account_fills were
            # regressed to emit the same dropped-cost state (77.91 / 1723.00), the probe
            # must still fail closed on recorded fee/tax sum mismatch.
            tampered = json.loads(fb_path.read_text(encoding="utf-8"))
            tampered["total_costs"] = 77.91
            tampered["realized_pnl"] = 1723.0
            fb_path.write_text(json.dumps(tampered, sort_keys=True), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "paper_account_probe_realized_pnl_mismatch"):
                probe["audit"](
                    {"bindings": fallback_bindings, "histories": {"rt-ad81501b": fallback_history}},
                    d_fb,
                    ["rt-ad81501b"],
                )
            fake_replay = PaperExecutionAlgorithm(initial_cash=100000.0)
            fake_replay._cash = tampered["cash"]
            fake_replay._total_costs = 77.91
            fake_replay._realized_pnl = 1723.0
            fake_replay._fill_count = 7
            fake_replay._holding("2330.TWSE").Quantity = 6.0
            with patch.object(PaperExecutionAlgorithm, "_replay_account_fills", return_value=fake_replay):
                with self.assertRaisesRegex(ValueError, "paper_account_probe_total_costs_mismatch"):
                    probe["audit"](
                        {"bindings": fallback_bindings, "histories": {"rt-ad81501b": fallback_history}},
                        d_fb,
                        ["rt-ad81501b"],
                    )

        # 2. Partial fee-only / tax-only components on separate closed-segment fills are retained.
        split_bindings, split_history = _build_mixed_case(split_fee_tax=True)
        with tempfile.TemporaryDirectory() as d_split:
            _, split_ledger = _adopt_and_audit(split_bindings, split_history, d_split)
            self.assertEqual(split_ledger["fill_replay"]["verified_closed_segments"], ["rb-3823397e"])
            self.assertAlmostEqual(split_ledger["cash"], 88667.09, places=6)
            self.assertAlmostEqual(split_ledger["total_costs"], 84.91, places=6)
            self.assertAlmostEqual(split_ledger["realized_pnl"], 1730.0, places=6)
            self.assertAlmostEqual(split_ledger["realized_pnl"] - split_ledger["total_costs"], 1645.09, places=6)

        # 3. Missing unrecorded historical cost is NOT invented: only proven fee=7.0 is retained,
        #    while the unrecorded 5.0 cash drop remains in cash and net PnL without inflating total_costs.
        unrec_bindings, unrec_history = _build_mixed_case(omit_zero_on_idx=1, extra_unrecorded_cash_drop=5.0)
        with tempfile.TemporaryDirectory() as d_unrec:
            _, unrec_ledger = _adopt_and_audit(unrec_bindings, unrec_history, d_unrec)
            self.assertEqual(unrec_ledger["fill_replay"]["verified_closed_segments"], ["rb-3823397e"])
            self.assertAlmostEqual(unrec_ledger["cash"], 88662.09, places=6)
            self.assertAlmostEqual(unrec_ledger["total_costs"], 84.91, places=6)
            self.assertAlmostEqual(unrec_ledger["realized_pnl"], 1725.0, places=6)
            self.assertAlmostEqual(unrec_ledger["realized_pnl"] - unrec_ledger["total_costs"], 1640.09, places=6)

        # 4. Invalid explicitly recorded cost in a closed segment still refuses fail-closed.
        for bad_field, bad_val, expected_reason in (
            ("fee", -1.0, "paper_account_negative_fill_cost"),
            ("tax", None, "paper_account_fill_tax_invalid"),
            ("fee", True, "paper_account_fill_fee_invalid"),
        ):
            bad_fills = copy.deepcopy(qh["fills"])
            bad_fills[0]["metadata"][bad_field] = bad_val
            def _src(*_a, **_kw):
                raise AssertionError("partial reader must not be used")
            _src.paper_account_snapshot = lambda _ids, _tenant, r=list(bad_fills) + [copy.deepcopy(qh["snapshot"])]: {
                "complete": True, "events": r,
            }
            bad_hist = CanonicalFillHistoryReader(None, _src).complete_paper_account_history(
                qh["bindings"][-1], qh["bindings"],
            )
            self.assertEqual(bad_hist, {"complete": False, "reason": expected_reason})

    def test_closed_ancestor_segment_refusals_stay_fail_closed_and_preserve_bytes(self):
        import copy
        from services.execution.lean_runtime.paper_runtime import paper_account_identity
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader

        fixtures = self.hosted_closed_segment_fixtures()
        qh = fixtures["rt-ad81501b"]
        hy = fixtures["rt-3b65a843"]

        def _check_refused(bindings, fills, snap, expected_reason):
            rows = list(fills) + ([snap] if snap is not None else [])
            def _src(*_a, **_kw):
                raise AssertionError("partial reader must not be used")
            _src.paper_account_snapshot = lambda _ids, _tenant: {"complete": True, "events": rows}
            hist = CanonicalFillHistoryReader(None, _src).complete_paper_account_history(bindings[-1], bindings)
            self.assertFalse(hist["complete"], hist)
            self.assertEqual(hist["reason"], expected_reason)

            # Direct runtime adoption must also refuse with the exact same reason and preserve disk bytes.
            pnl_snaps = {snap["binding_id"]: snap} if snap is not None else None
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "account.json"
                algo = PaperExecutionAlgorithm(initial_cash=100000.0, state_path=str(path))
                seed_fill = self.fill("seed", bindings[0]["binding_id"], 1, 1, 100.0, 1)
                seed_fill.update(
                    tenant_id="tenant-dev",
                    runtime_id=bindings[0]["runtime_id"],
                    capital_pool_id=bindings[0]["capital_pool_id"],
                )
                self.assertTrue(algo.BindPerformanceAccount(
                    bindings[0], [bindings[0]],
                    history={"complete": True, "initial_cash": 100000.0, "events": [seed_fill]},
                ))
                original = path.read_bytes()
                candidate = PaperExecutionAlgorithm(state_path=str(path))
                self.assertFalse(candidate.BindPerformanceAccount(
                    bindings[-1], bindings,
                    history={"complete": True, "initial_cash": 100000.0, "events": fills, "pnl_snapshots": pnl_snaps},
                ))
                self.assertEqual(candidate.performance_ledger()["state_binding_error"], expected_reason)
                self.assertEqual(path.read_bytes(), original)

        # 1. Open at retirement: legacy cash-share segment does not net to zero.
        open_legacy = copy.deepcopy(qh["fills"])
        open_legacy[3]["metrics"]["fill_quantity"] = -0.5  # leaves +0.5 open
        _check_refused(qh["bindings"], open_legacy, copy.deepcopy(qh["snapshot"]), "paper_account_closed_segment_open_position")

        # 2. Open at retirement: stock-future segment leaves open contract.
        open_fut = copy.deepcopy(hy["fills"])
        open_fut[3]["metrics"]["fill_quantity"] = -1.0  # leaves +1 ssf:SRF:202611 open
        _check_refused(hy["bindings"], open_fut, copy.deepcopy(hy["snapshot"]), "paper_account_closed_segment_open_position")

        # 3. Open at retirement: distinct futures contract months cannot net against each other.
        split_month = copy.deepcopy(hy["fills"])
        split_month[3]["metadata"]["instrument_id"] = "ssf:SRF:202612"
        _check_refused(hy["bindings"], split_month, copy.deepcopy(hy["snapshot"]), "paper_account_closed_segment_open_position")

        # 4. Snapshot reports open_position_count > 0 even when fills sum to zero.
        snap_open = copy.deepcopy(qh["snapshot"])
        snap_open["metrics"]["open_position_count"] = 1
        _check_refused(qh["bindings"], copy.deepcopy(qh["fills"]), snap_open, "paper_account_closed_segment_open_position")

        # 5. ledger_cash mismatch between snapshot cash and last fill's ledger_cash.
        snap_cash_bad = copy.deepcopy(qh["snapshot"])
        snap_cash_bad["metrics"]["cash"] = 102200.0
        _check_refused(qh["bindings"], copy.deepcopy(qh["fills"]), snap_cash_bad, "paper_account_closed_segment_ledger_cash_mismatch")

        # 6. Missing ledger_cash on a closed-segment fill.
        missing_cash_fill = copy.deepcopy(qh["fills"])
        del missing_cash_fill[1]["metadata"]["ledger_cash"]
        _check_refused(qh["bindings"], missing_cash_fill, copy.deepcopy(qh["snapshot"]), "paper_account_closed_segment_ledger_cash_missing")

        # 7. Snapshot fill_count mismatch (both low and high).
        for bad_count in (3, 5):
            snap_count_bad = copy.deepcopy(qh["snapshot"])
            snap_count_bad["metrics"]["fill_count"] = bad_count
            _check_refused(qh["bindings"], copy.deepcopy(qh["fills"]), snap_count_bad, "paper_account_closed_segment_snapshot_fill_count_mismatch")

        # 8. Missing pnl_snapshot for the ancestor segment.
        _check_refused(qh["bindings"], copy.deepcopy(qh["fills"]), None, "paper_account_closed_segment_snapshot_missing")
        _check_refused(hy["bindings"], copy.deepcopy(hy["fills"]), None, "paper_account_closed_segment_snapshot_missing")

        # 9. Active/tail binding (not followed by a verified forward child) still refuses strictly.
        tail_legacy = copy.deepcopy(qh["bindings"][:1])
        tail_legacy[0]["status"] = "active"
        _check_refused(tail_legacy, copy.deepcopy(qh["fills"][:4]), copy.deepcopy(qh["snapshot"]), "paper_account_fill_costs_missing")
        tail_fut = copy.deepcopy(hy["bindings"][:1])
        tail_fut[0]["status"] = "active"
        _check_refused(tail_fut, copy.deepcopy(hy["fills"][:4]), copy.deepcopy(hy["snapshot"]), "paper_account_futures_recovery_requires_settlement_history")

        # 10. initial_cash mismatch, fill_count gap, non-initial segment, predated snapshot, and probe mismatch.
        bad_init_snap = copy.deepcopy(qh["snapshot"])
        bad_init_snap["metrics"]["initial_cash"] = 200000.0
        identity = paper_account_identity(qh["bindings"][-1])
        ids = [b["binding_id"] for b in qh["bindings"]]
        with self.assertRaisesRegex(ValueError, "paper_account_closed_segment_initial_cash_mismatch"):
            PaperExecutionAlgorithm._replay_account_fills(
                identity, ids, qh["fills"], 100000.0,
                pnl_snapshots={bad_init_snap["binding_id"]: bad_init_snap},
            )
        gap_fills = copy.deepcopy(qh["fills"])
        gap_fills[2]["metadata"]["ledger_fill_count"] = 4
        _check_refused(qh["bindings"], gap_fills, copy.deepcopy(qh["snapshot"]), "paper_account_committed_fill_sequence_gap")
        predated_snap = copy.deepcopy(qh["snapshot"])
        predated_snap["created_at"] = "2026-11-15T00:00:00Z"
        _check_refused(qh["bindings"], copy.deepcopy(qh["fills"]), predated_snap, "paper_account_closed_segment_snapshot_predates_fill")
        interleaved = copy.deepcopy(qh["fills"])
        interleaved[4]["created_at"] = "2026-11-11T00:00:00Z"
        _check_refused(qh["bindings"], interleaved, copy.deepcopy(qh["snapshot"]), "paper_account_closed_segment_not_initial")

    def test_agora_single_binding_no_fills_adopts_through_unfunded_path(self):
        from io import BytesIO
        from types import SimpleNamespace
        from services.execution.lean_runtime.paper_runtime import paper_account_state_filename
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader

        agora_binding = {
            "binding_id": "rb-95ca4efd",
            "runtime_id": "rt-agora-01",
            "capital_pool_id": "pool-agora",
            "deployment_mode": "paper",
            "status": "active",
            "effective_at": "2026-12-01T01:00:00Z",
            "metadata": {"tenant_id": "tenant-dev", "persona_id": "persona-agora"},
        }
        def _src(*_a, **_kw):
            raise AssertionError("partial reader must not be used")
        _src.paper_account_snapshot = lambda ids, tenant: {"complete": True, "events": []}
        history = CanonicalFillHistoryReader(None, _src).complete_paper_account_history(
            agora_binding, [agora_binding],
        )
        self.assertTrue(history["complete"], history)
        self.assertTrue(history.get("unfunded"))
        self.assertIsNone(history["initial_cash"])
        self.assertEqual(history["events"], [])

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"PANTHEON_TENANT_ID": "tenant-dev"}):
            path = Path(directory) / paper_account_state_filename(agora_binding)
            pool_reader = SimpleNamespace(
                get_pool=lambda pid: {"pool_id": pid, "allocated_budget": 100000.0}
            )
            service = PaperRuntimeService.__new__(PaperRuntimeService)
            service._algo = PaperExecutionAlgorithm(
                unfunded=True,
                state_path=str(path),
                capital_pool_id="pool-agora",
                capital_pool_reader=pool_reader,
            )
            service._identity = SimpleNamespace(
                runtime_id="rt-agora-01", capital_pool_id="pool-agora", telemetry_url="http://telemetry",
            )
            service._runtime_manager_client = SimpleNamespace(list_by_pool=lambda _pid: [agora_binding])
            service._account_ledger_enabled = True
            service._account_adoption_attempt = None
            with patch("urllib.request.urlopen", side_effect=lambda *a, **kw: BytesIO(json.dumps(history).encode())):
                self.assertTrue(service._bind_performance_ledger(agora_binding), service._algo.performance_ledger())
            ledger = service._algo.performance_ledger()
            self.assertEqual(ledger["initial_cash"], 100000.0)
            self.assertEqual(ledger["cash"], 100000.0)
            self.assertEqual(ledger["fill_count"], 0)
            self.assertEqual(ledger["positions"], [])
            self.assertEqual(ledger["binding_lineage"], ["rb-95ca4efd"])

    def test_post_rebuild_pnl_snapshot_carries_paper_account_for_next_complete_read(self):
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader

        qh = self.hosted_closed_segment_fixtures()["rt-ad81501b"]
        rows = list(qh["fills"]) + [qh["snapshot"]]
        def _src(*_a, **_kw):
            raise AssertionError("partial reader must not be used")
        _src.paper_account_snapshot = lambda _ids, _tenant: {"complete": True, "events": rows}
        history = CanonicalFillHistoryReader(None, _src).complete_paper_account_history(
            qh["bindings"][-1], qh["bindings"],
        )
        self.assertTrue(history["complete"], history)
        with tempfile.TemporaryDirectory() as directory:
            algo = PaperExecutionAlgorithm(state_path=str(Path(directory) / "book.json"))
            self.assertTrue(algo.BindPerformanceAccount(qh["bindings"][-1], qh["bindings"], history=history))
            ledger = algo.performance_ledger()
            # Simulate the next pnl_snapshot emitted by rb-4da67abc carrying global fill_count=7
            # with paper_account metadata (matching _maybe_emit_performance_snapshots).
            new_snap = {
                "event_id": "qh-snap-post-rebuild",
                "event_type": "pnl_snapshot",
                "binding_id": "rb-4da67abc",
                "tenant_id": "tenant-dev",
                "runtime_id": "rt-ad81501b",
                "capital_pool_id": "pool-qinghe",
                "deployment_stage": "paper",
                "created_at": "2026-12-03T10:00:00Z",
                "metadata": {
                    "runtime_binding_id": "rb-4da67abc",
                    "paper_account": dict(ledger["paper_account"]),
                },
                "metrics": {
                    "initial_cash": ledger["initial_cash"],
                    "cash": ledger["cash"],
                    "fill_count": ledger["fill_count"],
                    "open_position_count": len(ledger["positions"]),
                    "pnl": ledger["realized_pnl"] - ledger["total_costs"],
                },
            }
            _src.paper_account_snapshot = lambda _ids, _tenant: {"complete": True, "events": rows + [new_snap]}
            again = CanonicalFillHistoryReader(None, _src).complete_paper_account_history(
                qh["bindings"][-1], qh["bindings"],
            )
            self.assertTrue(again["complete"], again)
            self.assertEqual(len(again["events"]), 7)
            # Verify _maybe_emit_performance_snapshots attaches paper_account metadata
            # and that the emitted pnl_snapshot passes a subsequent complete_paper_account_history read.
            telemetry = _FakeTelemetryEmitter()
            service = PaperRuntimeService(
                store=InMemoryPendingSignalStore([]),
                identity=RuntimeIdentity.from_env({
                    "PANTHEON_RUNTIME_ROLE": "pantheon-paper-execution-runtime",
                    "PANTHEON_RUNTIME_MODE": "paper",
                    "PANTHEON_RUNTIME_ID": "rt-ad81501b",
                    "PANTHEON_CAPITAL_POOL_ID": "pool-qinghe",
                    "PANTHEON_RUNTIME_BINDING_ID": "rb-4da67abc",
                    "PANTHEON_RUNTIME_MANAGER_URL": "http://runtime-manager:8081",
                    "PANTHEON_RUNTIME_MANAGER_TOKEN": "runtime-control-internal",
                    "PANTHEON_WORKSPACE_REF": "workspace-paper",
                    "PANTHEON_AUTH_PROFILE_REF": "auth-profile-paper",
                    "PANTHEON_PERSONA_ID": "persona-qinghe",
                    "PANTHEON_SESSION_ID": "session-paper-runtime",
                    "PANTHEON_TRACE_ID": str(uuid.uuid4()),
                    "PANTHEON_REQUEST_ID": "request-paper-runtime",
                }),
                runtime_manager_client=_FakeRuntimeManagerClient([qh["bindings"][-1]]),
                telemetry_emitter=telemetry,
                poll_interval_seconds=3600,
                max_batch_size=10,
            )
            service._algo = algo
            service._algo.BindRuntimeBinding(qh["bindings"][-1])
            # Close the 6-share long on rb-4da67abc so the ledger is flat at fill_count=8,
            # then emit the real pnl_snapshot pair and round-trip it through Telemetry.
            close_at = "2026-12-03T07:00:00Z"
            service._algo._commit_fill(
                "2330.TWSE", next_quantity=0.0,
                next_cash=ledger["cash"] + 6.0 * 2200.0 - 20.0,
                cost_delta=20.0, execution_price=2200.0, price_as_of=close_at,
            )
            service._algo._last_fill_at = close_at
            service._maybe_emit_performance_snapshots()
            pnl_events = [e for e in telemetry.events if e.get("event_type") == "pnl_snapshot"]
            self.assertEqual(len(pnl_events), 1, service._performance_telemetry)
            emitted_snap = dict(pnl_events[0])
            self.assertEqual(emitted_snap["metadata"]["paper_account"], ledger["paper_account"])
            self.assertEqual(emitted_snap["metrics"]["fill_count"], 8)
            emitted_snap.update(
                tenant_id="tenant-dev",
                runtime_id="rt-ad81501b",
                capital_pool_id="pool-qinghe",
                binding_id="rb-4da67abc",
                deployment_stage="paper",
            )
            close_fill = {
                "event_id": "qh-8",
                "event_type": "paper_fill_simulated",
                "binding_id": "rb-4da67abc",
                "tenant_id": "tenant-dev",
                "runtime_id": "rt-ad81501b",
                "capital_pool_id": "pool-qinghe",
                "deployment_stage": "paper",
                "created_at": close_at,
                "metadata": {
                    "symbol": "2330.TWSE",
                    "kind": "cash_share",
                    "ledger_committed": True,
                    "ledger_fill_count": 8,
                    "ledger_cash": service._algo.performance_ledger()["cash"],
                    "fee": 20.0,
                    "tax": 0.0,
                    "paper_account": dict(ledger["paper_account"]),
                    "ledger_initial_cash": 100000.0,
                },
                "metrics": {"fill_quantity": -6.0, "fill_price": 2200.0},
            }
            _src.paper_account_snapshot = lambda _ids, _tenant: {
                "complete": True, "events": rows + [close_fill, emitted_snap],
            }
            roundtrip = CanonicalFillHistoryReader(None, _src).complete_paper_account_history(
                qh["bindings"][-1], qh["bindings"],
            )
            self.assertTrue(roundtrip["complete"], roundtrip)
            self.assertEqual(len(roundtrip["events"]), 8)


class PaperLedgerLoadHardeningTest(unittest.TestCase):
    @staticmethod
    def _valid_payload() -> dict:
        return {
            "schema_version": "paper_performance_ledger.v1",
            "binding_id": "binding-a",
            "initial_cash": 1_000.0,
            "cash": 1_000.0,
            "fill_count": 0,
            "ledger_started_at": "2026-07-14T10:00:00Z",
            "first_fill_at": None,
            "last_fill_at": None,
            "performance_window": {},
            "holdings": {},
            "execution_prices": {},
        }

    def test_corrupt_ledger_shapes_fail_binding_and_preserve_original_bytes(self):
        def with_fill(payload):
            payload.update(
                {
                    "cash": 900.0,
                    "fill_count": 1,
                    "first_fill_at": "2026-07-14T10:01:00Z",
                    "last_fill_at": "2026-07-14T10:02:00Z",
                    "holdings": {"AAPL": 1.0},
                    "execution_prices": {"AAPL": 100.0},
                }
            )
            return payload

        reversed_timestamps = with_fill(self._valid_payload())
        reversed_timestamps["first_fill_at"] = "2026-07-14T10:03:00Z"
        cases = (
            ("non_object", [], "must be an object"),
            (
                "negative_fill_count",
                {**self._valid_payload(), "fill_count": -1},
                "fill_count must be non-negative",
            ),
            (
                "fractional_fill_count",
                {**self._valid_payload(), "fill_count": 1.5},
                "fill_count must be an integer",
            ),
            (
                "missing_fill_timestamp",
                {**with_fill(self._valid_payload()), "first_fill_at": None},
                "first_fill_at is missing",
            ),
            (
                "invalid_fill_timestamp",
                {**with_fill(self._valid_payload()), "last_fill_at": "not-a-time"},
                "last_fill_at is not a valid timestamp",
            ),
            (
                "reversed_fill_timestamps",
                reversed_timestamps,
                "first_fill_at is after last_fill_at",
            ),
            (
                "holdings_without_fills",
                {**self._valid_payload(), "holdings": {"AAPL": 1.0}},
                "without fills cannot contain holdings",
            ),
            (
                "cash_changed_without_fills",
                {**self._valid_payload(), "cash": 999.0},
                "without fills must retain initial cash",
            ),
            (
                "empty_holding_symbol",
                {**with_fill(self._valid_payload()), "holdings": {"": 1.0}},
                "empty symbol",
            ),
            (
                "holding_without_execution_price",
                {**with_fill(self._valid_payload()), "execution_prices": {}},
                "holdings lack execution prices",
            ),
            (
                "more_open_symbols_than_fills",
                {
                    **with_fill(self._valid_payload()),
                    "holdings": {"AAPL": 1.0, "MSFT": 1.0},
                    "execution_prices": {"AAPL": 100.0, "MSFT": 200.0},
                },
                "more open symbols than recorded fills",
            ),
        )
        for name, payload, diagnostic in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as temporary_dir:
                state_path = Path(temporary_dir) / "paper-ledger.json"
                original = json.dumps(payload)
                state_path.write_text(original, encoding="utf-8")

                algo = PaperExecutionAlgorithm(state_path=str(state_path))

                self.assertFalse(algo.BindPerformanceBinding("binding-a"))
                self.assertIn(diagnostic, algo.performance_ledger()["state_load_error"])
                self.assertEqual(state_path.read_text(encoding="utf-8"), original)

    def test_nonfinite_performance_window_is_not_written_as_json_extension(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            state_path = Path(temporary_dir) / "paper-ledger.json"
            algo = PaperExecutionAlgorithm(state_path=str(state_path), initial_cash=100_000.0)
            self.assertTrue(algo.BindPerformanceBinding("binding-a"))
            original = state_path.read_text(encoding="utf-8")

            self.assertFalse(algo.save_performance_window({"peak": float("nan")}))

            self.assertEqual(state_path.read_text(encoding="utf-8"), original)
            self.assertIn("Out of range float values", algo.performance_ledger()["state_error"])


class TestExecutionComposePerformanceWiring(unittest.TestCase):
    def test_vm2_runtime_has_authoritative_marks_and_durable_state(self):
        import yaml

        repo_root = Path(__file__).resolve().parents[3]
        services = yaml.safe_load(
            (repo_root / "docker-compose.exec.yml").read_text(encoding="utf-8")
        )["services"]
        runtime = services["pantheon-paper-runtime"]
        environment = runtime["environment"]

        self.assertEqual(
            environment["PANTHEON_SOURCE_INGEST_URL"],
            "${PANTHEON_SOURCE_INGEST_URL:?PANTHEON_SOURCE_INGEST_URL is required}",
        )
        self.assertEqual(
            environment["PANTHEON_PERFORMANCE_MARK_MAX_AGE_SECONDS"],
            "${PANTHEON_PERFORMANCE_MARK_MAX_AGE_SECONDS:-172800}",
        )
        self.assertEqual(
            environment["PANTHEON_PERFORMANCE_STATE_PATH"],
            "/data/runtime/paper-performance/static-paper-runtime.json",
        )
        self.assertEqual(
            environment["PANTHEON_PAPER_SYNTHETIC_MARKET_DATA"],
            "${PANTHEON_PAPER_SYNTHETIC_MARKET_DATA:-false}",
        )
        self.assertIn("runtime-data:/data/runtime", runtime["volumes"])

        example = (repo_root / "env/prod-exec.env.example").read_text(encoding="utf-8")
        self.assertIn("PANTHEON_SOURCE_INGEST_URL=http://10.140.0.4:38097", example)
        self.assertIn("PANTHEON_PAPER_SYNTHETIC_MARKET_DATA=false", example)


class TestSubmitTaiwanBrokerOrder(unittest.TestCase):
    def _algo(self):
        events = []
        algo = PaperExecutionAlgorithm(event_sink=events.append)
        return algo, events

    def test_taiwan_paper_fill_published_with_shioaji_trade_id(self):
        algo, events = self._algo()
        algo._holding("2330.TW").Quantity = 2
        algo.SetCurrentSignalContext(
            {
                "market_price": 2340.0,
                "market_price_as_of": "2026-06-12T05:30:00Z",
                "market_price_source": "source-ingest://snapshots/test-2330",
            }
        )
        fake_order = {"order_id": "ord-tw-1", "fill_price": 2340.0, "fill_qty": 1, "side": "sell"}
        with patch.object(PaperExecutionAlgorithm, "_post_broker_paper_order",
                          staticmethod(lambda url, payload: fake_order)):
            algo.SubmitTaiwanBrokerOrder(
                "2330.TW", signal_id="s1", side="sell", quantity=1,
                quantity_type="SHARES", action="SELL", order_type="MARKET",
            )
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev.event_type, "paper_fill_simulated")
        self.assertEqual(ev.symbol, "2330.TW")
        self.assertEqual(ev.fill_price, 2340.0)
        self.assertTrue(ev.submitted_to_broker)
        self.assertEqual(ev.broker_submission_status, "filled")
        self.assertEqual(ev.metadata["shioaji_trade_id"], "ord-tw-1")
        self.assertEqual(ev.metadata["broker_order_id"], "ord-tw-1")
        self.assertEqual(ev.metadata["adapter"], "shioaji")
        self.assertEqual(ev.metadata["currency"], "TWD")
        self.assertEqual(ev.metadata["exchange"], "TSE")
        self.assertEqual(algo._holding("2330.TW").Quantity, 1)

    def test_taiwan_submit_posts_signal_client_id_and_correlation_envelope(self):
        from services.trade_journey.correlation_envelope import mint_trade_envelope

        algo, _ = self._algo()
        incoming = mint_trade_envelope(
            {"tenant_id": "tenant-1", "environment": "paper"},
            producer="strategy.signal",
        )
        algo.SetCurrentSignalContext(
            {
                "correlation_envelope": incoming,
                "market_price": 2340.0,
                "market_price_as_of": "2026-06-12T05:30:00Z",
                "market_price_source": "source-ingest://snapshots/test-2330",
            }
        )
        captured = {}

        def capture(url, payload):
            captured.update(payload)
            return {"order_id": "ord-tw-envelope", "fill_price": 100.0, "fill_qty": 1}

        with patch.object(
            PaperExecutionAlgorithm,
            "_post_broker_paper_order",
            staticmethod(capture),
        ):
            algo.SubmitTaiwanBrokerOrder(
                "2330.TW", signal_id="signal-envelope-1", side="buy", quantity=1,
                quantity_type="SHARES", action="BUY",
            )

        self.assertEqual(captured["client_order_id"], "signal-envelope-1")
        self.assertEqual(captured["correlation_envelope"], incoming)

    def test_taiwan_broker_error_records_rejection(self):
        algo, events = self._algo()
        algo._holding("2330.TW").Quantity = 1
        algo.SetCurrentSignalContext(
            {
                "market_price": 2340.0,
                "market_price_as_of": "2026-06-12T05:30:00Z",
                "market_price_source": "source-ingest://snapshots/test-2330",
            }
        )
        def boom(url, payload):
            raise RuntimeError("broker HTTP 403: disabled")
        with patch.object(PaperExecutionAlgorithm, "_post_broker_paper_order",
                          staticmethod(boom)):
            algo.SubmitTaiwanBrokerOrder(
                "2330.TW", signal_id="s2", side="sell", quantity=1,
                quantity_type="SHARES", action="SELL",
            )
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev.event_type, "order_rejection")
        self.assertEqual(ev.broker_submission_status, "taiwan_broker_error")
        self.assertIn("broker HTTP 403", ev.metadata["execution_error_message"])

    def test_taiwan_rejects_non_shares_quantity_type(self):
        algo, events = self._algo()
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW", signal_id="s3", side="buy", quantity=0.1,
            quantity_type="PERCENT_PORTFOLIO", action="BUY",
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "order_rejection")
        self.assertEqual(events[0].broker_submission_status, "tw_unsupported_quantity_type")

    def test_taiwan_invalid_broker_fill_is_rejected_without_ledger_mutation(self):
        invalid_fills = (
            {"fill_price": 0.0, "fill_qty": 1.0},
            {"fill_price": float("nan"), "fill_qty": 1.0},
            {"fill_price": float("inf"), "fill_qty": 1.0},
            {"fill_price": 100.0, "fill_qty": 0.0},
            {"fill_price": 100.0, "fill_qty": float("nan")},
            {"fill_price": 100.0, "fill_qty": float("inf")},
            {"fill_price": 100.0},
        )
        for fill in invalid_fills:
            with self.subTest(fill=repr(fill)):
                algo, events = self._algo()
                algo.SetCurrentSignalContext(
                    {
                        "market_price": 2340.0,
                        "market_price_as_of": "2026-06-12T05:30:00Z",
                        "market_price_source": "source-ingest://snapshots/test-2330",
                    }
                )
                response = {"order_id": "ord-invalid", **fill}
                with patch.object(
                    PaperExecutionAlgorithm,
                    "_post_broker_paper_order",
                    staticmethod(lambda url, payload, response=response: response),
                ):
                    algo.SubmitTaiwanBrokerOrder(
                        "2330.TW",
                        signal_id="s-invalid",
                        side="buy",
                        quantity=1,
                        quantity_type="SHARES",
                        action="BUY",
                    )

                ledger = algo.performance_ledger()
                self.assertEqual(ledger["fill_count"], 0)
                self.assertEqual(ledger["cash"], 100_000.0)
                self.assertEqual(ledger["positions"], [])
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].event_type, "order_rejection")
                self.assertEqual(
                    events[0].broker_submission_status,
                    "tw_invalid_broker_fill",
                )
                self.assertEqual(
                    events[0].metadata["reject_reason"],
                    "invalid_taiwan_broker_fill",
                )

    _TW_MARKET_DATA = {
        "close": 955.0,
        "event_time": "2026-06-12T05:30:00Z",
        "source_ref": "source-ingest://snapshots/mss-official-twse-2330",
    }

    def _tw_signal(self, **overrides):
        signal = {
            "signal_id": "sig-tw-exec-1",
            "symbol": "2330.TW",
            "action": "BUY",
            "direction": "LONG",
            "quantity": 1,
            "quantity_type": "SHARES",
            "order_type": "MARKET",
            "timestamp": "2026-06-12T05:31:00Z",
            "metadata": {"market_data": dict(self._TW_MARKET_DATA)},
        }
        signal.update(overrides)
        return signal

    def _execute_tw(self, signal):
        from services.execution.lean_runtime.executor import execute

        algo, events = self._algo()
        payloads = []

        def capture(url, payload):
            payloads.append(payload)
            return {
                "order_id": "ord-tw",
                "fill_price": payload.get("market_price") or payload["limit_price"],
                "fill_qty": 1,
            }

        with patch.object(
            PaperExecutionAlgorithm, "_post_broker_paper_order", staticmethod(capture)
        ):
            execute(signal, algo)
        return algo, events, payloads

    def test_taiwan_market_fill_uses_admitted_snapshot_price(self):
        algo, events, payloads = self._execute_tw(self._tw_signal())

        self.assertEqual(payloads[0]["market_price"], 955.0)
        security = algo.Securities["2330.TW"]
        self.assertEqual(security.MarkAsOf, "2026-06-12T05:30:00Z")
        self.assertEqual(security.MarkSource, self._TW_MARKET_DATA["source_ref"])
        fills = [e for e in events if e.event_type == "paper_fill_simulated"]
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].fill_price, 955.0)

    def test_taiwan_market_order_without_admitted_price_is_rejected(self):
        algo, events, payloads = self._execute_tw(self._tw_signal(metadata={}))

        self.assertEqual(payloads, [])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "order_rejection")
        self.assertEqual(events[0].broker_submission_status, "tw_invalid_order_input")
        self.assertFalse(events[0].submitted_to_broker)
        self.assertIn("admitted market", events[0].metadata["diagnostic"])
        self.assertEqual(algo.performance_ledger()["fill_count"], 0)

    def test_taiwan_limit_order_posts_limit_price_without_market_price(self):
        algo, events, payloads = self._execute_tw(
            self._tw_signal(order_type="LIMIT", limit_price=950.0, metadata={})
        )

        self.assertEqual(payloads[0]["limit_price"], 950.0)
        self.assertNotIn("market_price", payloads[0])
        self.assertEqual([e.event_type for e in events], ["paper_fill_simulated"])
        self.assertEqual(algo.Securities["2330.TW"].MarkSource, "paper_limit_fill")


class TestPaperRuntimeLifecycleCursor(unittest.TestCase):
    def test_lifecycle_cursor_compaction(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            outbox_path = Path(tmpdir) / "lifecycle-outbox.json"
            outbox = LifecycleTelemetryOutbox(outbox_path)
            self.assertEqual(outbox.snapshot()["pending_count"], 0)
            self.assertEqual(outbox.snapshot()["chain_count"], 0)

    def test_paper_runtime_rejects_retired_legacy_journey_bff_publish(self):
        identity = RuntimeIdentity.from_env(
            {
                "PANTHEON_RUNTIME_ROLE": "pantheon-paper-execution-runtime",
                "PANTHEON_RUNTIME_MODE": "paper",
                "PANTHEON_RUNTIME_ID": "rt-test",
                "PANTHEON_RUNTIME_BINDING_ID": "bind-test",
                "PANTHEON_DEPLOYMENT_STAGE": "paper",
                "PANTHEON_RUNTIME_MANAGER_URL": "http://127.0.0.1:18000",
                "PANTHEON_RUNTIME_MANAGER_TOKEN": "token",
            }
        )
        for truthy_val in ["1", "true", "True", "yes", "YES"]:
            with patch.dict(os.environ, {"PANTHEON_LEGACY_JOURNEY_BFF_PUBLISH_ENABLED": truthy_val}):
                with self.assertRaises(RuntimeError) as ctx:
                    PaperRuntimeService(
                        store=InMemoryPendingSignalStore([]),
                        identity=identity,
                        runtime_manager_client=_FakeRuntimeManagerClient([]),
                        telemetry_emitter=RuntimeTelemetryEmitter(identity, _FakeBindingResolver({})),
                    )
                self.assertIn("PANTHEON_LEGACY_JOURNEY_BFF_PUBLISH_ENABLED is retired", str(ctx.exception))
                self.assertIn("/bff/management/trade-journeys/events", str(ctx.exception))


class TestPaperRuntimeObservabilityEnvelope(unittest.TestCase):
    def _identity(self):
        return RuntimeIdentity.from_env(
            {
                "PANTHEON_RUNTIME_ROLE": "pantheon-paper-execution-runtime",
                "PANTHEON_RUNTIME_MODE": "paper",
                "PANTHEON_RUNTIME_ID": "rt-test",
                "PANTHEON_RUNTIME_BINDING_ID": "bind-test",
                "PANTHEON_DEPLOYMENT_STAGE": "paper",
                "PANTHEON_RUNTIME_MANAGER_URL": "http://127.0.0.1:18000",
                "PANTHEON_RUNTIME_MANAGER_TOKEN": "token",
            }
        )

    def _binding(self):
        return {
            "binding_id": "bind-test",
            "runtime_id": "rt-test",
            "capital_pool_id": "pool-paper",
            "artifact_id": "artifact-paper",
            "artifact_version": "1.2.3",
            "deployment_mode": "paper",
            "plan_id": "plan-paper",
            "persona_capital_binding_id": "pcb-paper",
            "status": "active",
        }

    def test_queue_lag_observed_and_exposed_in_snapshot(self):
        identity = self._identity()
        emitter = RuntimeTelemetryEmitter(identity, _FakeBindingResolver(self._binding()))
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([]),
            identity=identity,
            runtime_manager_client=_FakeRuntimeManagerClient([]),
            telemetry_emitter=emitter,
        )
        snap0 = service.snapshot()
        self.assertEqual(snap0["queue_lag_ms"], 0.0)
        self.assertEqual(snap0["paper_state"]["queue_lag_ms"], 0.0)

        past_iso = datetime.now(timezone.utc).isoformat()
        time.sleep(0.005)
        event = OrderEvent(
            event_id=str(uuid.uuid4()),
            event_type="signal_generation",
            symbol="2330.TW",
            quantity=100,
            fill_price=0.0,
            action="BUY",
            metadata={"enqueued_at": past_iso},
        )
        service._handle_order_event(event)

        # Idle after the slow signal: the snapshot reports 0, not the last handled lag.
        snap1 = service.snapshot()
        self.assertEqual(snap1["queue_lag_ms"], 0.0)
        self.assertEqual(snap1["paper_state"]["queue_lag_ms"], 0.0)

    def test_queue_lag_reports_oldest_pending_wait_not_last_handled(self):
        identity = self._identity()
        store = InMemoryPendingSignalStore([])
        service = PaperRuntimeService(
            store=store,
            identity=identity,
            runtime_manager_client=_FakeRuntimeManagerClient([]),
            telemetry_emitter=RuntimeTelemetryEmitter(identity, _FakeBindingResolver(self._binding())),
        )
        now = datetime.now(timezone.utc)
        service._started_at_dt = now - timedelta(seconds=60)
        store._pending = [
            {"signal_id": "a", "enqueued_at": (now - timedelta(seconds=30)).isoformat()},
            {"signal_id": "b", "enqueued_at": (now - timedelta(seconds=5)).isoformat()},
        ]
        lag = service.snapshot()["queue_lag_ms"]
        self.assertGreater(lag, 29900)
        self.assertLess(lag, 40000)
        # Enqueued before runtime start: measured from the runtime start.
        service._started_at_dt = now - timedelta(seconds=2)
        lag = service.snapshot()["queue_lag_ms"]
        self.assertGreater(lag, 1900)
        self.assertLess(lag, 10000)
        # Unreadable enqueue time stays None.
        store._pending = [{"signal_id": "c"}]
        self.assertIsNone(service.snapshot()["queue_lag_ms"])
        store._pending = [{"signal_id": "c", "enqueued_at": "garbage"}]
        self.assertIsNone(service.snapshot()["queue_lag_ms"])
        # Depth unreadable stays None.
        store.queue_depth = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
        self.assertIsNone(service.snapshot()["queue_lag_ms"])

    def test_stores_expose_oldest_pending_enqueued_at(self):
        from services.execution.lean_runtime.pending_signal_store import RedisPendingSignalStore

        mem = InMemoryPendingSignalStore([])
        self.assertIsNone(mem.oldest_pending_enqueued_at())
        mem._pending = [{"signal_id": "a", "enqueued_at": "2026-01-01T00:00:00+00:00"}, {"signal_id": "b", "enqueued_at": "2026-01-02T00:00:00+00:00"}]
        self.assertEqual(mem.oldest_pending_enqueued_at(), "2026-01-01T00:00:00+00:00")
        mem._pending = [{"signal_id": "a"}]
        self.assertIsNone(mem.oldest_pending_enqueued_at())

        class _Client:
            def __init__(self, head):
                self.head = head

            def lindex(self, key, index):
                assert index == 0
                return self.head

        redis_store = RedisPendingSignalStore.__new__(RedisPendingSignalStore)
        redis_store._queue_key = "q"
        redis_store._client = _Client(None)
        self.assertIsNone(redis_store.oldest_pending_enqueued_at())
        redis_store._client = _Client(b'{"signal_id": "a", "enqueued_at": "2026-01-01T00:00:00+00:00"}')
        self.assertEqual(redis_store.oldest_pending_enqueued_at(), "2026-01-01T00:00:00+00:00")
        redis_store._client = _Client(b"not-json")
        self.assertIsNone(redis_store.oldest_pending_enqueued_at())
        redis_store._client = _Client(b'{"signal_id": "a"}')
        self.assertIsNone(redis_store.oldest_pending_enqueued_at())

    def test_queue_lag_measured_from_runtime_start_when_enqueued_before_start(self):
        identity = self._identity()
        emitter = RuntimeTelemetryEmitter(identity, _FakeBindingResolver(self._binding()))
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([]),
            identity=identity,
            runtime_manager_client=_FakeRuntimeManagerClient([]),
            telemetry_emitter=emitter,
        )
        store = service._store
        now = datetime.now(timezone.utc)

        # Pending signal enqueued 19s before the runtime started: the wait for the worker is excluded.
        service._started_at_dt = now
        store._pending = [{"signal_id": "a", "enqueued_at": (now - timedelta(seconds=19)).isoformat()}]
        lag = service.snapshot()["queue_lag_ms"]
        self.assertIsNotNone(lag)
        self.assertLess(lag, 5000)

        # Pending signal enqueued 19s after the runtime started keeps its full wait.
        service._started_at_dt = now - timedelta(seconds=38)
        lag = service.snapshot()["queue_lag_ms"]
        self.assertGreater(lag, 18900)
        self.assertLess(lag, 25000)

    def test_queue_lag_degraded_when_missing_or_invalid_timestamp(self):
        identity = self._identity()
        emitter = RuntimeTelemetryEmitter(identity, _FakeBindingResolver(self._binding()))
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([]),
            identity=identity,
            runtime_manager_client=_FakeRuntimeManagerClient([]),
            telemetry_emitter=emitter,
        )
        event = OrderEvent(
            event_id=str(uuid.uuid4()),
            event_type="signal_generation",
            symbol="2330.TW",
            quantity=100,
            fill_price=0.0,
            action="BUY",
            metadata={"enqueued_at": "invalid-timestamp"},
        )
        service._handle_order_event(event)
        snap = service.snapshot()
        self.assertEqual(snap["queue_lag_ms"], 0.0)
        self.assertEqual(snap["paper_state"]["queue_lag_ms"], 0.0)

        # Future timestamp anomaly: queue lag remains None / degraded
        future_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        ev_future = OrderEvent(
            event_id=str(uuid.uuid4()),
            event_type="signal_generation",
            symbol="2330.TW",
            quantity=100,
            fill_price=0.0,
            action="BUY",
            metadata={"enqueued_at": future_iso},
        )
        service._handle_order_event(ev_future)
        snap_future = service.snapshot()
        self.assertEqual(snap_future["queue_lag_ms"], 0.0)
        self.assertEqual(snap_future["paper_state"]["queue_lag_ms"], 0.0)

    def test_telemetry_emitter_records_delivery_lag(self):
        identity = replace(self._identity(), telemetry_url="http://telemetry.test")
        emitter = RuntimeTelemetryEmitter(identity, _FakeBindingResolver(self._binding()))
        self.assertIsNone(emitter.last_delivery_lag_ms)
        self.assertIsNone(emitter.snapshot()["delivery_lag_ms"])
        self.assertIsNone(emitter.snapshot()["event_delivery_lag_ms"])

        response = MagicMock()
        response.__enter__.return_value.status = 200
        with patch("urllib.request.urlopen", return_value=response):
            emitted = emitter.emit_heartbeat()
        self.assertTrue(emitted)
        self.assertIsNotNone(emitter.last_delivery_lag_ms)
        self.assertGreaterEqual(emitter.last_delivery_lag_ms, 0)
        snap = emitter.snapshot()
        self.assertEqual(snap["delivery_lag_ms"], emitter.last_delivery_lag_ms)
        self.assertEqual(snap["event_delivery_lag_ms"], emitter.last_delivery_lag_ms)

    def test_emitter_base_metadata_extracts_bridge_from_binding_metadata(self):
        identity = self._identity()
        binding = self._binding()
        binding["metadata"] = {
            "engine_bridge_repo": "https://github.com/QuantConnect/Lean.git",
            "engine_bridge_path": "integrations/lean/pantheon_algo",
            "engine_bridge_commit": "1234567",
            "runtime_adapter_version": "0.1.5",
            "context_source": "binding_metadata",
        }
        emitter = RuntimeTelemetryEmitter(identity, _FakeBindingResolver(binding))
        event = emitter.build_event("heartbeat", {"heartbeat": 1})
        self.assertIsNotNone(event)
        meta = event["metadata"]
        self.assertNotIn("engine_bridge_repo", meta)
        self.assertNotIn("engine_bridge_path", meta)
        self.assertNotIn("engine_bridge_commit", meta)
        self.assertNotIn("runtime_adapter_version", meta)
        self.assertNotIn("context_source", meta)

    def test_queue_lag_stays_none_when_metadata_empty_or_non_causal(self):
        identity = self._identity()
        emitter = RuntimeTelemetryEmitter(identity, _FakeBindingResolver(self._binding()))
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([]),
            identity=identity,
            runtime_manager_client=_FakeRuntimeManagerClient([]),
            telemetry_emitter=emitter,
        )
        # Empty metadata: no enqueued_at or causal receipt
        ev_empty = OrderEvent(
            event_id=str(uuid.uuid4()),
            event_type="signal_generation",
            symbol="2330.TW",
            quantity=100,
            fill_price=0.0,
            action="BUY",
            metadata={},
        )
        service._handle_order_event(ev_empty)
        self.assertEqual(service.snapshot()["queue_lag_ms"], 0.0)

        # Generic non-causal timestamp or received_at only
        past_iso = datetime.now(timezone.utc).isoformat()
        ev_generic = OrderEvent(
            event_id=str(uuid.uuid4()),
            event_type="signal_generation",
            symbol="2330.TW",
            quantity=100,
            fill_price=0.0,
            action="BUY",
            metadata={"timestamp": past_iso, "correlation_envelope": {"received_at": past_iso}},
        )
        service._handle_order_event(ev_generic)
        self.assertEqual(service.snapshot()["queue_lag_ms"], 0.0)

    def test_queue_lag_observed_with_causal_queue_receipt(self):
        identity = self._identity()
        emitter = RuntimeTelemetryEmitter(identity, _FakeBindingResolver(self._binding()))
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([]),
            identity=identity,
            runtime_manager_client=_FakeRuntimeManagerClient([]),
            telemetry_emitter=emitter,
        )
        past_iso = datetime.now(timezone.utc).isoformat()
        time.sleep(0.005)
        ev_receipt = OrderEvent(
            event_id=str(uuid.uuid4()),
            event_type="signal_generation",
            symbol="2330.TW",
            quantity=100,
            fill_price=0.0,
            action="BUY",
            metadata={"causal_queue_receipt": {"enqueued_at": past_iso}},
        )
        service._handle_order_event(ev_receipt)
        self.assertEqual(service.snapshot()["queue_lag_ms"], 0.0)

    def test_real_store_to_signal_consumer_to_paper_runtime_measured_heartbeat_and_snapshot(self):
        sig = {
            "signal_id": f"signal-real-{uuid.uuid4().hex[:8]}",
            "version": "1.0",
            "strategy_id": "strategy-paper",
            "binding_id": "bind-test",
            "runtime_id": "rt-test",
            "timestamp": datetime.now(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
            "symbol": "AAPL.US",
            "action": "BUY",
            "direction": "LONG",
            "quantity": 10,
            "quantity_type": "SHARES",
            "metadata": {"source": "unit_test"},
        }
        # Verify initial signal has no manual enqueue metadata
        self.assertNotIn("enqueued_at", sig)
        self.assertNotIn("causal_queue_receipt", sig)

        store = InMemoryPendingSignalStore([sig])
        telemetry = _FakeTelemetryEmitter()
        with tempfile.TemporaryDirectory() as tmp_dir:
            outbox_path = str(Path(tmp_dir) / "lifecycle-outbox.json")
            with patch.dict(os.environ, {"PANTHEON_LIFECYCLE_OUTBOX_PATH": outbox_path}):
                service = PaperRuntimeService(
                    store=store,
                    identity=self._identity(),
                    runtime_manager_client=_FakeRuntimeManagerClient([self._binding()]),
                    telemetry_emitter=telemetry,
                    poll_interval_seconds=3600,
                    max_batch_size=10,
                )

                # Before drain: the pending signal's wait is reported live
                time.sleep(0.005)
                snap0 = service.snapshot()
                self.assertGreater(snap0["queue_lag_ms"], 0)
                self.assertEqual(snap0["paper_state"]["queue_lag_ms"], snap0["queue_lag_ms"])

                time.sleep(0.005)
                snap1 = service.drain_once()

                self.assertEqual(snap1["queue_lag_ms"], 0.0)
                self.assertEqual(snap1["paper_state"]["queue_lag_ms"], 0.0)

                # Heartbeat telemetry reports the current (idle) queue lag
                heartbeat_events = [ev for ev in telemetry.events if ev["event_type"] == "heartbeat"]
                self.assertTrue(len(heartbeat_events) >= 1)
                heartbeat_meta = heartbeat_events[-1].get("metadata") or {}
                self.assertEqual(heartbeat_meta.get("queue_lag_ms"), 0.0)

    def test_emitter_base_metadata_omits_unverified_or_conflicting_bridge(self):
        identity = self._identity()

        # Conflicting top-level and metadata bridge repo
        binding_conflict = self._binding()
        binding_conflict["engine_bridge_repo"] = "https://github.com/QuantConnect/Lean.git"
        binding_conflict["metadata"] = {
            "engine_bridge_repo": "ajoe734/pantheon-lean.git",
            "engine_bridge_path": "integrations/lean/pantheon_algo",
            "engine_bridge_commit": "1234567",
        }
        emitter = RuntimeTelemetryEmitter(identity, _FakeBindingResolver(binding_conflict))
        event = emitter.build_event("heartbeat", {"heartbeat": 1})
        self.assertIsNotNone(event)
        self.assertNotIn("engine_bridge_repo", event["metadata"])

        # Unverified repo
        binding_unverified = self._binding()
        binding_unverified["metadata"] = {
            "engine_bridge_repo": "https://github.com/unknown/repo.git",
            "engine_bridge_path": "integrations/lean/pantheon_algo",
            "engine_bridge_commit": "1234567",
        }
        emitter2 = RuntimeTelemetryEmitter(identity, _FakeBindingResolver(binding_unverified))
        event2 = emitter2.build_event("heartbeat", {"heartbeat": 1})
        self.assertNotIn("engine_bridge_repo", event2["metadata"])

        # Nonexistent installed path
        binding_nonexistent = self._binding()
        binding_nonexistent["metadata"] = {
            "engine_bridge_repo": "https://github.com/QuantConnect/Lean.git",
            "engine_bridge_path": "/not-installed-monitor-only-A",
            "engine_bridge_commit": "1234567",
        }
        emitter3 = RuntimeTelemetryEmitter(identity, _FakeBindingResolver(binding_nonexistent))
        event3 = emitter3.build_event("heartbeat", {"heartbeat": 1})
        self.assertNotIn("engine_bridge_repo", event3["metadata"])
        self.assertNotIn("engine_bridge_path", event3["metadata"])

    def test_emitter_base_metadata_omits_catalog_allowed_when_path_not_installed(self):
        identity = self._identity()
        binding = self._binding()
        binding["metadata"] = {
            "engine_bridge_repo": "https://github.com/QuantConnect/Lean.git",
            "engine_bridge_path": "Algorithm.Python",
            "engine_bridge_commit": "a401234",
        }
        emitter = RuntimeTelemetryEmitter(identity, _FakeBindingResolver(binding))
        event = emitter.build_event("heartbeat", {"heartbeat": 1})
        self.assertIsNotNone(event)
        self.assertNotIn("engine_bridge_repo", event["metadata"])
        self.assertNotIn("engine_bridge_path", event["metadata"])
        self.assertNotIn("engine_bridge_commit", event["metadata"])
        self.assertNotIn("runtime_adapter_version", event["metadata"])
        self.assertNotIn("context_source", event["metadata"])

    def test_reconciler_conflict_retains_failclosed_without_inherited_env_fallback(self):
        from services.paper_fleet_reconciler.paper_fleet_reconciler import PaperFleetReconciler
        reconciler = PaperFleetReconciler.__new__(PaperFleetReconciler)
        reconciler._extra_env = {}
        reconciler._reconciler_id = "rec-test"
        reconciler._fence_token = 1
        reconciler._url = None
        reconciler._token = None
        reconciler._source_ingest_url = None
        reconciler._performance_mark_max_age_seconds = 60
        reconciler._performance_state_root = Path("/tmp")

        binding = {
            "binding_id": "b-test",
            "runtime_id": "rt-test",
            "deployment_mode": "paper",
            "plan_id": "p-test",
            "artifact_id": "art-test",
            "artifact_version": "1.0",
            "capital_pool_id": "pool-test",
            "engine_bridge_repo": "https://github.com/QuantConnect/Lean.git",
            "metadata": {
                "engine_bridge_repo": "ajoe734/pantheon-lean.git",
                "engine_bridge_path": "integrations/lean/pantheon_algo",
                "engine_bridge_commit": "abc1234",
            },
        }
        with unittest.mock.patch.dict(os.environ, {"PANTHEON_ENGINE_BRIDGE_REMOTE": "ajoe734/pantheon-lean.git", "PANTHEON_ENGINE_BRIDGE_COMMIT": "abc1234"}):
            env = reconciler._build_worker_env(binding)
            self.assertNotIn("PANTHEON_ENGINE_BRIDGE_REMOTE", env)
            self.assertNotIn("PANTHEON_ENGINE_BRIDGE_REPO", env)
            self.assertNotIn("PANTHEON_ENGINE_BRIDGE_SOURCE_PATH", env)
            self.assertNotIn("PANTHEON_ENGINE_BRIDGE_PATH", env)
            self.assertNotIn("PANTHEON_ENGINE_BRIDGE_COMMIT", env)

    def test_extract_verified_bridge_rejects_existing_directory_with_arbitrary_unexecuted_commit(self):
        # AC1 & AC5: existing directory integrations/lean with arbitrary unexecuted commit must fail closed
        binding_existing = {
            "engine_bridge_repo": "ajoe734/pantheon-lean.git",
            "engine_bridge_path": "integrations/lean",
            "engine_bridge_commit": "a" * 40,
        }
        self.assertIsNone(_extract_verified_bridge(binding_existing))

        # Real empty directory (e.g. Algorithm.Python) with arbitrary revision rejects, with clean teardown
        with tempfile.TemporaryDirectory() as tmp_dir:
            empty_algo = Path(tmp_dir) / "Algorithm.Python"
            empty_algo.mkdir()
            binding_empty = {
                "engine_bridge_repo": "https://github.com/QuantConnect/Lean.git",
                "engine_bridge_path": str(empty_algo),
                "engine_bridge_commit": "f" * 40,
            }
            self.assertIsNone(_extract_verified_bridge(binding_empty))

        # Ordinary allowed directory without executed bridge rejects with arbitrary non-a40 revision
        binding_ord = {
            "engine_bridge_repo": "ajoe734/pantheon-lean.git",
            "engine_bridge_path": "integrations/lean",
            "engine_bridge_commit": "c" * 40,
        }
        self.assertIsNone(_extract_verified_bridge(binding_ord))

        # Installed bridge path with arbitrary unexecuted commit must reject
        binding_unexecuted = {
            "engine_bridge_repo": "https://github.com/QuantConnect/Lean.git",
            "engine_bridge_path": "integrations/lean/pantheon_algo",
            "engine_bridge_commit": "a401234",
        }
        self.assertIsNone(_extract_verified_bridge(binding_unexecuted))

    def test_emitter_base_metadata_omits_unverified_bridge_even_with_loaded_runtime_context(self):
        # AC5: loaded runtime_context cannot publish guessed executed bridge from env manifest strings alone
        identity = self._identity()
        raw_ctx = {
            "runtime_binding_id": "rtb-test",
            "runtime_id": "rt-test",
            "deployment_plan_id": "dp-test",
            "deployment_stage": "paper",
            "metadata": {
                "artifact_id": "art-test",
                "artifact_version": "1.0",
                "artifact_checksum": "sha256:test",
                "strategy_id": "strat-test",
                "capital_pool_id": "pool-test",
                "engine_bridge_repo": "ajoe734/pantheon-lean.git",
                "engine_bridge_path": "integrations/lean",
                "engine_bridge_commit": "d" * 40,
            },
        }
        ctx = PantheonRuntimeContext.from_mapping(
            raw_ctx,
            source=RuntimeContextSource.LAUNCH_MANIFEST,
            expected_stage="paper",
        )
        emitter = RuntimeTelemetryEmitter(identity, _FakeBindingResolver(self._binding()), runtime_context=ctx)
        event = emitter.build_event("heartbeat", {"heartbeat": 1})
        self.assertIsNotNone(event)
        self.assertNotIn("engine_bridge_repo", event["metadata"])
        self.assertNotIn("engine_bridge_path", event["metadata"])
        self.assertNotIn("engine_bridge_commit", event["metadata"])
        self.assertNotIn("runtime_adapter_version", event["metadata"])
        self.assertNotIn("context_source", event["metadata"])


class PaperTradeEpisodeCorrelationTest(unittest.TestCase):
    def test_paper_ledger_assigns_and_retains_trade_episode_id_lifecycle(self):
        events = []
        algo = PaperExecutionAlgorithm(
            initial_cash=100_000.0,
            default_price=100.0,
            event_sink=events.append,
        )

        # 1. Entry fill assigns new trade_episode_id
        algo.MarketOrder("SPY", 10.0)
        self.assertTrue(len(events) > 0)
        fill1 = events[-1]
        self.assertEqual(fill1.event_type, "paper_fill_simulated")
        ep_id = fill1.metadata.get("trade_episode_id")
        self.assertIsNotNone(ep_id)
        self.assertEqual(algo.open_episodes.get("SPY"), ep_id)

        # 2. Scale-in retains same trade_episode_id
        algo.MarketOrder("SPY", 5.0)
        fill2 = events[-1]
        self.assertEqual(fill2.metadata.get("trade_episode_id"), ep_id)
        self.assertEqual(algo.open_episodes.get("SPY"), ep_id)

        # 3. Partial scale-out retains same trade_episode_id
        algo.MarketOrder("SPY", -5.0)
        fill3 = events[-1]
        self.assertEqual(fill3.metadata.get("trade_episode_id"), ep_id)
        self.assertEqual(algo.open_episodes.get("SPY"), ep_id)

        # 4. Exact flat liquidate carries trade_episode_id and clears open episode
        algo.Liquidate("SPY")
        fill4 = events[-1]
        self.assertEqual(fill4.metadata.get("trade_episode_id"), ep_id)
        self.assertNotIn("SPY", algo.open_episodes)

        # 5. Subsequent new entry assigns fresh distinct trade_episode_id
        algo.MarketOrder("SPY", 20.0)
        fill5 = events[-1]
        new_ep_id = fill5.metadata.get("trade_episode_id")
        self.assertIsNotNone(new_ep_id)
        self.assertNotEqual(new_ep_id, ep_id)
        self.assertEqual(algo.open_episodes.get("SPY"), new_ep_id)

    def test_paper_ledger_persistence_and_restart_restores_open_episodes(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "paper_ledger.json"
            algo = PaperExecutionAlgorithm(
                initial_cash=100_000.0,
                default_price=100.0,
                state_path=str(state_path),
            )
            algo.MarketOrder("SPY", 10.0)
            algo.MarketOrder("QQQ", 5.0)

            spy_ep = algo.open_episodes["SPY"]
            qqq_ep = algo.open_episodes["QQQ"]

            # Verify persisted file on disk has open_episodes
            payload = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn("open_episodes", payload)
            self.assertEqual(payload["open_episodes"]["SPY"], spy_ep)
            self.assertEqual(payload["open_episodes"]["QQQ"], qqq_ep)

            # Restart from persisted state
            algo2 = PaperExecutionAlgorithm(
                initial_cash=100_000.0,
                default_price=100.0,
                state_path=str(state_path),
            )
            self.assertEqual(algo2.open_episodes.get("SPY"), spy_ep)
            self.assertEqual(algo2.open_episodes.get("QQQ"), qqq_ep)
            self.assertEqual(len(algo2.open_episodes), 2)

    def test_legacy_ledger_without_provenance_loads_cleanly(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            legacy_path = Path(tmpdir) / "legacy_ledger.json"
            legacy_payload = {
                "schema_version": "paper_performance_ledger.v1",
                "binding_id": "binding-legacy",
                "initial_cash": 100_000.0,
                "cash": 99_000.0,
                "fill_count": 1,
                "ledger_started_at": "2026-07-14T10:00:00Z",
                "first_fill_at": "2026-07-14T10:01:00Z",
                "last_fill_at": "2026-07-14T10:01:00Z",
                "performance_window": {},
                "holdings": {"SPY": 10.0},
                "execution_prices": {"SPY": 100.0},
            }
            legacy_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

            events = []
            algo = PaperExecutionAlgorithm(
                initial_cash=100_000.0,
                default_price=100.0,
                state_path=str(legacy_path),
                event_sink=events.append,
            )
            # Legacy ledger without provenance must load without error
            self.assertIsNone(algo._state_error)
            self.assertEqual(algo.Portfolio["SPY"].Quantity, 10.0)
            # Must cleanly default to empty without inventing fake open episodes
            self.assertEqual(algo.open_episodes, {})

            # Reduce fill on unprovenanced legacy position emits no trade_episode_id
            algo.MarketOrder("SPY", -5.0)
            self.assertEqual(algo.Portfolio["SPY"].Quantity, 5.0)
            self.assertEqual(algo.open_episodes, {})
            reduce_fill = [e for e in events if e.event_type == "paper_fill_simulated"][-1]
            self.assertNotIn("trade_episode_id", reduce_fill.metadata)

            # Flattening fill on unprovenanced legacy position emits no trade_episode_id
            algo.MarketOrder("SPY", -5.0)
            self.assertEqual(algo.Portfolio["SPY"].Quantity, 0.0)
            self.assertEqual(algo.open_episodes, {})
            flat_fill = [e for e in events if e.event_type == "paper_fill_simulated"][-1]
            self.assertNotIn("trade_episode_id", flat_fill.metadata)

    def test_paper_ledger_position_reversal_allocates_close_and_open_episodes(self):
        events = []
        algo = PaperExecutionAlgorithm(
            initial_cash=100_000.0,
            default_price=100.0,
            event_sink=events.append,
        )

        # 1. Entry long +10
        algo.MarketOrder("SPY", 10.0)
        fills = [e for e in events if e.event_type == "paper_fill_simulated"]
        self.assertEqual(len(fills), 1)
        old_ep = fills[0].metadata.get("trade_episode_id")
        self.assertIsNotNone(old_ep)
        self.assertEqual(algo.open_episodes.get("SPY"), old_ep)
        self.assertEqual(fills[0].quantity, 10.0)
        self.assertEqual(fills[0].metadata["position_quantity"], 10.0)

        # 2. Reversal order -20 (reverses position from +10 to -10)
        algo.MarketOrder("SPY", -20.0)
        fills_after = [e for e in events if e.event_type == "paper_fill_simulated"]
        # Exactly one raw fill event per committed fill (no duplicate raw events / no raw split)
        self.assertEqual(len(fills_after), 2)

        rev_fill = fills_after[1]
        self.assertEqual(rev_fill.quantity, -20.0)
        self.assertEqual(rev_fill.metadata["position_quantity"], -10.0)
        new_ep = rev_fill.metadata.get("trade_episode_id")
        self.assertIsNotNone(new_ep)
        self.assertEqual(rev_fill.metadata["reversal"]["closed_episode_id"], old_ep)
        self.assertEqual(rev_fill.metadata["reversal"]["close_quantity"], -10.0)
        self.assertEqual(rev_fill.metadata["reversal"]["open_quantity"], -10.0)

        # Ledger state reflects new active episode and short holding
        self.assertEqual(algo.open_episodes.get("SPY"), new_ep)
        self.assertEqual(algo.Portfolio["SPY"].Quantity, -10.0)

        # Projection reflects closed old episode and open new episode from single reversal event
        from services.telemetry.trade_episode_projection import TradeEpisodeProjectionStore
        store = TradeEpisodeProjectionStore()
        store.project_event({
            "event_id": str(uuid.uuid4()),
            "event_type": fills[0].event_type,
            "trade_episode_id": old_ep,
            "metrics": {"fill_quantity": fills[0].quantity, "fill_price": fills[0].fill_price},
            "metadata": fills[0].metadata,
        })
        self.assertEqual(store.get(old_ep)["status"], "open")

        store.project_event({
            "event_id": str(uuid.uuid4()),
            "event_type": rev_fill.event_type,
            "trade_episode_id": new_ep,
            "metrics": {"fill_quantity": rev_fill.quantity, "fill_price": rev_fill.fill_price},
            "metadata": rev_fill.metadata,
        })
        self.assertEqual(store.get(old_ep)["status"], "closed")
        self.assertEqual(store.get(new_ep)["status"], "open")
        self.assertEqual(store.get(new_ep)["side"], "short")
        self.assertEqual(store.get(new_ep)["filled_quantity"], 10.0)

    def test_paper_full_reduce_reverse_flat_lifecycle_and_projection(self):
        import asyncio
        import types
        from services.execution.lean_runtime.signal_producer import build_decision_signals
        from services.telemetry.ingest_svc import TelemetryIngestService
        from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
        from services.telemetry.trade_episode_projection import TradeEpisodeProjectionStore

        async def scenario():
            schema_path = str(Path(__file__).resolve().parents[2] / "telemetry" / "telemetry_event.schema.json")
            known_binding_id = str(uuid.uuid4())

            def _known_binding():
                return types.SimpleNamespace(
                    binding_id=known_binding_id, runtime_id="rt-paper-test", capital_pool_id="pool-paper-test",
                    artifact_id="art-test", artifact_version="1.0.0", plan_id="plan-test",
                    persona_capital_binding_id="pcb-test", deployment_mode="paper", execution_mode="paper",
                    effective_at="2026-01-01T00:00:00Z", retired_at=None,
                )

            class _StubBindingStore:
                def get_binding(self, binding_id: str):
                    if binding_id == known_binding_id: return _known_binding()
                    return None

            class _FakeBindingResolver:
                def resolve(self):
                    b = _known_binding()
                    return {
                        "binding_id": b.binding_id, "runtime_id": b.runtime_id, "capital_pool_id": b.capital_pool_id,
                        "artifact_id": b.artifact_id, "artifact_version": b.artifact_version, "plan_id": b.plan_id,
                        "persona_capital_binding_id": b.persona_capital_binding_id, "deployment_mode": b.deployment_mode,
                        "execution_mode": b.execution_mode, "engine_bridge_repo": "ajoe734/pantheon-lean.git",
                        "engine_bridge_path": "pantheon/lean", "engine_bridge_commit": "abc1234",
                        "runtime_adapter_version": "0.1.0", "context_source": "launch_manifest",
                    }

            class _FakeRuntimeManagerClient:
                def __init__(self, bindings): self._bindings = bindings
                def list_bindings(self): return list(self._bindings)
                def heartbeat(self, *a, **k): return None

            captured = []
            class CapturingEmitter(RuntimeTelemetryEmitter):
                def emit_payload(self, payload):
                    captured.append(payload)
                    return True

            identity = RuntimeIdentity.from_env({
                "PANTHEON_RUNTIME_ROLE": "paper", "PANTHEON_RUNTIME_MODE": "paper",
                "PANTHEON_RUNTIME_ID": "rt-paper-test", "PANTHEON_WORKSPACE_REF": "ws-test",
                "PANTHEON_AUTH_PROFILE_REF": "prof-test", "PANTHEON_PERSONA_ID": "persona-test",
                "PANTHEON_SESSION_ID": "session-test", "PANTHEON_TRACE_ID": str(uuid.uuid4()),
                "PANTHEON_REQUEST_ID": "req-test",
            })

            summary_store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
            ingest_svc = TelemetryIngestService(
                schema_path=schema_path,
                binding_store=_StubBindingStore(),
                runtime_summary_store=summary_store,
                batch_size=50,
                batch_interval=0.01,
            )
            await ingest_svc.start()
            episode_store = TradeEpisodeProjectionStore()

            with tempfile.TemporaryDirectory() as tmpdir:
                outbox_path = str(Path(tmpdir) / "outbox.json")
                with patch.dict(os.environ, {"PANTHEON_LIFECYCLE_OUTBOX_PATH": outbox_path}):
                    emitter = CapturingEmitter(identity, _FakeBindingResolver())
                    service = PaperRuntimeService(
                        store=InMemoryPendingSignalStore(),
                        identity=identity,
                        runtime_manager_client=_FakeRuntimeManagerClient([{"binding_id": known_binding_id, "runtime_id": "rt-paper-test", "capital_pool_id": "pool-paper-test", "status": "active"}]),
                        telemetry_emitter=emitter,
                        poll_interval_seconds=3600,
                    )

                    steps = [
                        ("step1", 10.0, "BUY", "LONG"),
                        ("step2", -5.0, "SELL", "LONG"),
                        ("step3", -15.0, "SELL", "SHORT"),
                        ("step4", 10.0, "BUY", "SHORT"),
                    ]

                    episodes_seen = []
                    for suffix, qty, action, direction in steps:
                        [sig] = build_decision_signals({
                            "decision_id": f"dec-{suffix}", "signal_id": f"sig-{suffix}",
                            "strategy_id": "strategy-paper", "timestamp": "2026-05-01T00:00:00Z",
                            "tenant_id": "tenant-paper", "environment": "paper",
                            "symbol": "SPY", "action": action, "direction": direction,
                            "quantity": abs(qty), "quantity_type": "SHARES",
                            "run_id": f"run-{suffix}",
                        }, binding_id=known_binding_id, runtime_id="rt-paper-test")

                        service._algo.RecordSignalProcessed(sig)
                        service._algo.SetCurrentSignalContext({
                            "signal_id": sig["signal_id"], "strategy_id": sig["strategy_id"],
                            "run_id": sig["run_id"], "binding_id": sig["binding_id"],
                            "correlation_envelope": sig["correlation_envelope"],
                        })
                        before = len(captured)
                        service._algo.MarketOrder("SPY", qty)
                        step_events = captured[before:]

                        for ev in step_events:
                            ok = await ingest_svc.ingest(ev)
                            self.assertTrue(ok, f"Schema validation failed for {ev.get('event_type')}")
                            ep_id = ev.get("metadata", {}).get("trade_episode_id")
                            if ep_id and ep_id not in episodes_seen:
                                episodes_seen.append(ep_id)
                            episode_store.project_event(ev)

                        if suffix == "step1":
                            p1 = episode_store.get(episodes_seen[0])
                            self.assertEqual(p1["status"], "open")
                            self.assertEqual(p1["side"], "long")
                            self.assertEqual(p1["filled_quantity"], 10.0)
                            self.assertEqual(p1["remaining_quantity"], 10.0)
                            self.assertEqual(len(p1["position_snapshot_refs"]), 1)
                        elif suffix == "step2":
                            p1 = episode_store.get(episodes_seen[0])
                            self.assertEqual(p1["status"], "reducing")
                            self.assertEqual(p1["side"], "long")
                            self.assertEqual(p1["filled_quantity"], 10.0)
                            self.assertEqual(p1["remaining_quantity"], 5.0)
                            self.assertEqual(len(p1["position_snapshot_refs"]), 2)
                        elif suffix == "step3":
                            p1 = episode_store.get(episodes_seen[0])
                            p2 = episode_store.get(episodes_seen[1])
                            self.assertEqual(p1["status"], "closed")
                            self.assertEqual(p1["remaining_quantity"], 0.0)
                            self.assertEqual(len(p1["position_snapshot_refs"]), 2)
                            self.assertEqual(p2["status"], "open")
                            self.assertEqual(p2["side"], "short")
                            self.assertEqual(p2["filled_quantity"], 10.0)
                            self.assertEqual(p2["remaining_quantity"], 10.0)
                            self.assertEqual(len(p2["position_snapshot_refs"]), 1)
                        elif suffix == "step4":
                            p1 = episode_store.get(episodes_seen[0])
                            p2 = episode_store.get(episodes_seen[1])
                            self.assertEqual(p1["status"], "closed")
                            self.assertEqual(p1["remaining_quantity"], 0.0)
                            self.assertEqual(len(p1["position_snapshot_refs"]), 2)
                            self.assertEqual(p2["status"], "closed")
                            self.assertEqual(p2["side"], "short")
                            self.assertEqual(p2["filled_quantity"], 10.0)
                            self.assertEqual(p2["remaining_quantity"], 0.0)
                            self.assertEqual(len(p2["position_snapshot_refs"]), 2)

            await asyncio.sleep(0.05)
            await ingest_svc.stop(graceful=True)

        asyncio.run(scenario())


class TestCommittedCloseLifecycleRecovery(unittest.TestCase):
    """A committed paper close must reach the canonical lifecycle exactly once."""

    BROKER_ORDER_ID = "1ceebb77a70447a58f888be774b35590"

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.binding_id = str(uuid.uuid4())
        self.ledger_path = str(Path(self._dir.name) / "ledger.json")
        self.outbox_path = str(Path(self._dir.name) / "outbox.json")
        self.captured = []
        self.broker_calls = []
        # One pinned clock for every fixture timestamp: the lifecycle chain
        # retention window (35 days by default) is measured against the real
        # clock, so a hard-coded fixture date ages out and the chain is pruned.
        self.clock = datetime.now(timezone.utc).replace(microsecond=0)
        self.event_time = self.clock.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.created_at = (self.clock + timedelta(seconds=5)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

    def _service(self, *, fail_build_for=()):
        import types

        binding_id = self.binding_id
        captured = self.captured
        self.fail_build = fail_build_for = set(fail_build_for)

        class Resolver:
            def resolve(self):
                return {
                    "binding_id": binding_id, "runtime_id": "rt-p",
                    "capital_pool_id": "pool", "artifact_id": "a",
                    "artifact_version": "1", "plan_id": "p",
                    "persona_capital_binding_id": "pcb",
                    "deployment_mode": "paper", "execution_mode": "paper",
                }

        class Emitter(RuntimeTelemetryEmitter):
            def build_event(self, event_type, *args, **kwargs):
                if event_type in fail_build_for:
                    return None
                return super().build_event(event_type, *args, **kwargs)

            def emit_payload(self, payload):
                captured.append(payload)
                return True

        identity = RuntimeIdentity.from_env({
            "PANTHEON_RUNTIME_ROLE": "paper", "PANTHEON_RUNTIME_MODE": "paper",
            "PANTHEON_RUNTIME_ID": "rt-p", "PANTHEON_WORKSPACE_REF": "w",
            "PANTHEON_AUTH_PROFILE_REF": "p", "PANTHEON_PERSONA_ID": "x",
            "PANTHEON_SESSION_ID": "s", "PANTHEON_TRACE_ID": str(uuid.uuid4()),
            "PANTHEON_REQUEST_ID": "r",
        })
        env = patch.dict(os.environ, {
            "PANTHEON_LIFECYCLE_OUTBOX_PATH": self.outbox_path,
            "PANTHEON_PERFORMANCE_STATE_PATH": self.ledger_path,
        })
        env.start()
        self.addCleanup(env.stop)
        return PaperRuntimeService(
            store=self.store,
            identity=identity,
            runtime_manager_client=_FakeRuntimeManagerClient([
                {"binding_id": binding_id, "runtime_id": "rt-p",
                 "capital_pool_id": "pool", "status": "active"}
            ]),
            telemetry_emitter=Emitter(identity, Resolver()),
            poll_interval_seconds=3600,
        )

    def _signal(self, suffix, action, direction, price):
        from services.execution.lean_runtime.signal_producer import build_decision_signals

        [signal] = build_decision_signals({
            "decision_id": f"d{suffix}", "signal_id": f"s{suffix}",
            "strategy_id": "st",
            "timestamp": self.event_time,
            "tenant_id": "t", "environment": "paper", "symbol": "2330.TW",
            "action": action, "direction": direction, "quantity": 1,
            "quantity_type": "SHARES", "run_id": f"r{suffix}",
            "order_type": "MARKET",
            "metadata": {"market_data": {
                "close": price, "event_time": self.event_time,
                "source_ref": "source-ingest://snapshots/x",
            }},
        }, binding_id=self.binding_id, runtime_id="rt-p")
        return signal

    def _run(self, service, suffix, action, direction, price, order_id):
        self.store.enqueue(self._signal(suffix, action, direction, price))

        def broker(url, payload):
            self.broker_calls.append(payload["client_order_id"])
            return {"order_id": order_id, "fill_price": price, "fill_qty": 1,
                    "side": action.lower()}

        with patch.object(
            PaperExecutionAlgorithm, "_post_broker_paper_order", staticmethod(broker)
        ):
            snapshot = service.drain_once()
            service._consumer.flush_rebalance(f"r{suffix}", service._algo)
        return snapshot

    def _types(self, signal_id):
        return [
            e["event_type"] for e in self.captured
            if e.get("signal_id") == signal_id
        ]

    def test_close_build_failure_defers_chain_without_stranding_or_retrading(self):
        self.store = InMemoryPendingSignalStore()
        service = self._service()
        self._run(service, "a", "BUY", "LONG", 2400.0, "o1")
        self.assertEqual(service._algo._fill_count, 1)

        # order_submitted cannot be built for the close: the original defect
        # stopped the accepted chain right after risk_evaluation.
        service = self._service(fail_build_for={"order_submitted"})
        self._run(service, "b", "SELL", "SHORT", 2385.0, self.BROKER_ORDER_ID)
        ledger = service._algo.performance_ledger()
        self.assertEqual(ledger["fill_count"], 2)
        # 2400 buy and 2385 sell, less commission on both sides and 0.3% tax on the sell.
        self.assertAlmostEqual(ledger["cash"], 99985.0 - (2400 * .001425 + 2385 * (.001425 + .003)))
        self.assertEqual(ledger["positions"], [])
        # Nothing partial reached the outbox and the signal was not DLQ'd.
        self.assertEqual(self._types("sb"), ["signal_generation", "trade_decision"])
        self.assertEqual(self.store.dlq_depth(), 0)
        snapshot = service.snapshot()
        self.assertEqual(snapshot["pending_fill_publication_count"], 1)
        self.assertIn("order_submitted", snapshot["fill_publication_error"])

        # Retry on the next drain once the build works: chain completes once.
        self.fail_build.clear()
        service.drain_once()
        self.assertEqual(service.snapshot()["pending_fill_publication_count"], 0)
        self.assertEqual(
            self._types("sb"),
            ["signal_generation", "trade_decision", "risk_evaluation",
             "order_submitted", "order_accepted", "paper_fill_simulated",
             "position_snapshot"],
        )
        fill = next(e for e in self.captured
                    if e.get("signal_id") == "sb" and e["event_type"] == "paper_fill_simulated")
        self.assertEqual(fill["metadata"]["broker_order_id"], self.BROKER_ORDER_ID)
        self.assertEqual(fill["metadata"]["ledger_fill_count"], 2)
        position = next(e for e in self.captured
                        if e.get("signal_id") == "sb" and e["event_type"] == "position_snapshot")
        self.assertEqual(position["position_qty"], 0.0)
        sequences = [
            e["sequence_no"] for e in self.captured if e.get("signal_id") == "sb"
        ]
        self.assertEqual(sequences, list(range(1, 8)))
        # No further trade and no second ledger mutation from the retry.
        self.assertEqual(self.broker_calls, ["sa", "sb"])
        self.assertEqual(service._algo._fill_count, 2)

    def test_restart_replays_interrupted_close_chain_exactly_once(self):
        self.store = InMemoryPendingSignalStore()
        service = self._service()
        self._run(service, "a", "BUY", "LONG", 2400.0, "o1")
        service = self._service(fail_build_for={"position_snapshot"})
        self._run(service, "b", "SELL", "SHORT", 2385.0, self.BROKER_ORDER_ID)
        self.assertEqual(service.snapshot()["pending_fill_publication_count"], 1)
        self.assertNotIn("paper_fill_simulated", self._types("sb"))

        # Process restart: new service over the same ledger and outbox.
        restarted = self._service()
        self.assertEqual(restarted._algo._fill_count, 2)
        self.assertEqual(len(restarted._algo.pending_fill_publications()), 1)
        restarted.drain_once()
        restarted.drain_once()
        self.assertEqual(
            self._types("sb").count("paper_fill_simulated"), 1
        )
        self.assertEqual(self._types("sb").count("position_snapshot"), 1)
        self.assertEqual(restarted.snapshot()["pending_fill_publication_count"], 0)
        self.assertEqual(self.broker_calls, ["sa", "sb"])

    def test_replay_after_admission_before_ack_is_idempotent(self):
        self.store = InMemoryPendingSignalStore()
        service = self._service()
        self._run(service, "a", "BUY", "LONG", 2400.0, "o1")
        with patch.object(
            PaperExecutionAlgorithm, "ack_fill_publication", return_value=False
        ):
            self._run(service, "b", "SELL", "SHORT", 2385.0, self.BROKER_ORDER_ID)
        self.assertEqual(len(service._algo.pending_fill_publications()), 1)
        restarted = self._service()
        restarted.drain_once()
        self.assertEqual(self._types("sb").count("paper_fill_simulated"), 1)
        self.assertEqual(restarted.snapshot()["pending_fill_publication_count"], 0)
        self.assertEqual(self.broker_calls, ["sa", "sb"])

    def _assert_next_event_contiguous_after_replay(self, restart):
        self.store = InMemoryPendingSignalStore()
        service = self._service()
        self._run(service, "a", "BUY", "LONG", 2400.0, "o1")
        with patch.object(
            PaperExecutionAlgorithm, "ack_fill_publication", return_value=False
        ):
            self._run(service, "b", "SELL", "SHORT", 2385.0, self.BROKER_ORDER_ID)
        runtime = self._service() if restart else service
        runtime.drain_once()
        durable = runtime._lifecycle_outbox.chains()
        self.assertEqual(runtime._lifecycle_chains, durable)
        journey_id, chain = next(
            (j, c) for j, c in durable.items() if c["sequence_no"] == 7
        )
        fill = next(
            e for e in self.captured
            if e.get("signal_id") == "sb" and e["event_type"] == "paper_fill_simulated"
        )
        metadata = dict(fill["metadata"])
        metadata["correlation_envelope"] = dict(chain["correlation_envelope"])
        nxt = runtime._emit_lifecycle_telemetry(
            "paper_order_simulated",
            {"action": "noop"},
            metadata,
            event_id=str(uuid.uuid4()),
            created_at=self.created_at,
        )
        self.assertIsNotNone(nxt)
        self.assertEqual(
            runtime._lifecycle_outbox.chains()[journey_id]["sequence_no"], 8
        )
        self.assertEqual(self._types("sb").count("paper_fill_simulated"), 1)
        self.assertEqual(self.broker_calls, ["sa", "sb"])

    def test_next_event_contiguous_after_same_process_replay(self):
        self._assert_next_event_contiguous_after_replay(restart=False)

    def test_next_event_contiguous_after_restart_replay(self):
        self._assert_next_event_contiguous_after_replay(restart=True)

    def _assert_replay_survives_batch_eviction_horizon(self, restart):
        self.store = InMemoryPendingSignalStore()
        service = self._service()
        self._run(service, "a", "BUY", "LONG", 2400.0, "o1")
        with patch.object(
            PaperExecutionAlgorithm, "ack_fill_publication", return_value=False
        ):
            self._run(service, "b", "SELL", "SHORT", 2385.0, self.BROKER_ORDER_ID)
        fill = next(
            e for e in self.captured
            if e.get("signal_id") == "sb" and e["event_type"] == "paper_fill_simulated"
        )
        first_sequence = fill["sequence_no"]
        for _ in range(520):
            _, chain = next(
                (j, c) for j, c in service._lifecycle_outbox.chains().items()
                if c["sequence_no"] >= 7
            )
            metadata = dict(fill["metadata"])
            metadata["correlation_envelope"] = dict(chain["correlation_envelope"])
            batch = _LifecycleBatch(service._lifecycle_chains)
            service._emit_lifecycle_telemetry(
                "paper_order_simulated",
                {"action": "noop"},
                metadata,
                event_id=str(uuid.uuid4()),
                created_at=self.created_at,
                batch=batch,
            )
            service._admit_lifecycle_batch(batch, batch_id=str(uuid.uuid4()))
        self.assertGreater(
            len(service._lifecycle_outbox._state["admitted_batches"]), 512
        )
        runtime = self._service() if restart else service
        runtime.drain_once()
        fills = [
            e for e in self.captured
            if e.get("signal_id") == "sb" and e["event_type"] == "paper_fill_simulated"
        ]
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0]["sequence_no"], first_sequence)
        self.assertEqual(runtime.snapshot()["pending_fill_publication_count"], 0)
        self.assertNotIn(
            fill["event_id"], runtime._lifecycle_outbox._state["admitted_batches"]
        )
        self.assertEqual(self.broker_calls, ["sa", "sb"])

    def test_replay_after_many_batches_same_process(self):
        self._assert_replay_survives_batch_eviction_horizon(restart=False)

    def test_replay_after_many_batches_restart(self):
        self._assert_replay_survives_batch_eviction_horizon(restart=True)


class TestTaiwanPaperLedgerNoNegativeShares(unittest.TestCase):
    """AC1-AC3: Taiwan paper ledger never sells shares it does not hold."""

    @staticmethod
    def _set_market_context(algo: PaperExecutionAlgorithm, price: float = 1000.0) -> None:
        algo.SetCurrentSignalContext(
            {
                "market_price": price,
                "market_price_as_of": "2026-11-06T05:30:00Z",
                "market_price_source": "source-ingest://snapshots/mss-2330",
            }
        )

    def test_sell_with_zero_or_negative_holdings_rejects_without_fill_cash_or_position_change(self):
        events = []
        algo = PaperExecutionAlgorithm(initial_cash=100_000.0, event_sink=events.append)
        self._set_market_context(algo, 1050.0)

        with patch.object(PaperExecutionAlgorithm, "_post_broker_paper_order") as mock_post:
            algo.SubmitTaiwanBrokerOrder(
                "2330.TW",
                signal_id="sig-sell-zero",
                side="sell",
                quantity=2.0,
                quantity_type="SHARES",
                order_type="MARKET",
                action="SELL",
            )
            mock_post.assert_not_called()

        self.assertEqual(len(events), 1)
        rej = events[0]
        self.assertEqual(rej.event_type, "order_rejection")
        self.assertEqual(rej.broker_submission_status, "sell_without_holdings")
        self.assertFalse(rej.submitted_to_broker)
        self.assertEqual(rej.metadata.get("reason"), "sell_without_holdings")
        self.assertEqual(rej.metadata.get("risk_status"), "rejected")
        self.assertEqual(rej.metadata.get("risk_reason"), "sell_without_holdings")
        self.assertEqual(rej.metadata.get("requested_quantity"), 2.0)
        self.assertEqual(rej.metadata.get("holding_quantity"), 0.0)
        self.assertEqual(algo.performance_ledger()["cash"], 100_000.0)
        self.assertEqual(algo.performance_ledger()["fill_count"], 0)
        self.assertEqual(algo.positions(), [])
        self.assertEqual(algo._holding("2330.TW").Quantity, 0.0)

        # Even if a legacy negative holding were present in memory, sell still rejects with sell_without_holdings
        algo._holding("2330.TW").Quantity = -1.0
        events.clear()
        with patch.object(PaperExecutionAlgorithm, "_post_broker_paper_order") as mock_post:
            algo.SubmitTaiwanBrokerOrder(
                "2330.TW",
                signal_id="sig-sell-neg",
                side="sell",
                quantity=1.0,
                quantity_type="SHARES",
                order_type="MARKET",
                action="SELL",
            )
            mock_post.assert_not_called()

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "order_rejection")
        self.assertEqual(events[0].broker_submission_status, "sell_without_holdings")
        self.assertEqual(events[0].metadata.get("reason"), "sell_without_holdings")
        self.assertEqual(events[0].metadata.get("requested_quantity"), 1.0)
        self.assertEqual(events[0].metadata.get("holding_quantity"), -1.0)
        self.assertEqual(algo.performance_ledger()["cash"], 100_000.0)
        self.assertEqual(algo.performance_ledger()["fill_count"], 0)

        # Pre-broker input rejections (e.g. unsupported quantity_type or invalid market fill)
        # must NOT stamp risk_status="rejected".
        events.clear()
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-bad-qtype",
            side="buy",
            quantity=1.0,
            quantity_type="CONTRACTS",
            order_type="MARKET",
            action="BUY",
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "order_rejection")
        self.assertEqual(events[0].broker_submission_status, "tw_unsupported_quantity_type")
        self.assertIsNone(events[0].metadata.get("risk_status"))

        events.clear()
        algo.MarketOrder("2330.TW", 0.0)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "order_rejection")
        self.assertEqual(events[0].metadata.get("reject_reason"), "invalid_market_fill")
        self.assertIsNone(events[0].metadata.get("risk_status"))


    def test_sell_larger_than_holding_clamps_to_held_quantity_and_ends_at_zero(self):
        events = []
        algo = PaperExecutionAlgorithm(initial_cash=100_000.0, event_sink=events.append)
        self._set_market_context(algo, 1000.0)

        def fake_broker(_url, payload):
            return {
                "order_id": f"ord-{payload['client_order_id']}",
                "status": "filled",
                "fill_price": 1000.0,
                "fill_qty": payload["qty"],
                "filled_at": "2026-11-06T05:30:01Z",
            }

        with patch.object(
            PaperExecutionAlgorithm,
            "_post_broker_paper_order",
            side_effect=fake_broker,
        ) as mock_post:
            algo.SubmitTaiwanBrokerOrder(
                "2330.TW",
                signal_id="sig-buy-3",
                side="buy",
                quantity=3.0,
                quantity_type="SHARES",
                order_type="MARKET",
                action="BUY",
            )
            algo.SubmitTaiwanBrokerOrder(
                "2330.TW",
                signal_id="sig-sell-5",
                side="sell",
                quantity=5.0,
                quantity_type="SHARES",
                order_type="MARKET",
                action="SELL",
            )

        self.assertEqual(mock_post.call_count, 2)
        second_payload = mock_post.call_args_list[1][0][1]
        self.assertEqual(second_payload["qty"], 3.0)

        self.assertEqual(len(events), 2)
        sell_fill = events[1]
        self.assertEqual(sell_fill.event_type, "paper_fill_simulated")
        self.assertEqual(sell_fill.quantity, -3.0)
        self.assertIs(sell_fill.metadata.get("paper_order_partial_clamped"), True)
        self.assertEqual(sell_fill.metadata.get("requested_quantity"), 5.0)
        self.assertEqual(sell_fill.metadata.get("clamped_quantity"), 3.0)
        self.assertEqual(algo._holding("2330.TW").Quantity, 0.0)
        self.assertEqual(algo.positions(), [])
        paid = sum(e.metadata["fee"] + e.metadata["tax"] for e in events)
        self.assertGreater(paid, 0)
        self.assertAlmostEqual(algo.performance_ledger()["cash"], 100_000.0 - paid)
        self.assertAlmostEqual(algo.performance_ledger()["total_costs"], paid)

    def test_tw_and_twse_aliases_resolve_to_one_underlying_holding(self):
        events = []
        algo = PaperExecutionAlgorithm(initial_cash=100_000.0, event_sink=events.append)
        self._set_market_context(algo, 1000.0)

        def fake_broker(_url, payload):
            price = 1000.0 if payload["side"] == "buy" else 1010.0
            return {
                "order_id": f"ord-{payload['client_order_id']}",
                "status": "filled",
                "fill_price": price,
                "fill_qty": payload["qty"],
                "filled_at": "2026-11-06T05:30:01Z",
            }

        with patch.object(
            PaperExecutionAlgorithm,
            "_post_broker_paper_order",
            side_effect=fake_broker,
        ):
            algo.SubmitTaiwanBrokerOrder(
                "2330.TW",
                signal_id="sig-buy-tw",
                side="buy",
                quantity=2.0,
                quantity_type="SHARES",
                order_type="MARKET",
                action="BUY",
            )
            self._set_market_context(algo, 1010.0)
            algo.SubmitTaiwanBrokerOrder(
                "2330.TWSE",
                signal_id="sig-sell-twse",
                side="sell",
                quantity=2.0,
                quantity_type="SHARES",
                order_type="MARKET",
                action="SELL",
            )
            algo.SubmitTaiwanBrokerOrder(
                "2330.TWSE",
                signal_id="sig-sell-twse-again",
                side="sell",
                quantity=1.0,
                quantity_type="SHARES",
                order_type="MARKET",
                action="SELL",
            )

        self.assertEqual([e.event_type for e in events], [
            "paper_fill_simulated",
            "paper_fill_simulated",
            "order_rejection",
        ])
        self.assertEqual(events[2].metadata.get("reason"), "sell_without_holdings")
        self.assertEqual(algo.positions(), [])
        paid = sum(e.metadata["fee"] + e.metadata["tax"] for e in events if e.event_type == "paper_fill_simulated")
        self.assertGreater(paid, 0)
        self.assertAlmostEqual(algo.performance_ledger()["cash"], 100_020.0 - paid)

    def test_ledger_never_holds_negative_shares_across_any_buy_sell_sequence(self):
        algo = PaperExecutionAlgorithm(initial_cash=500_000.0)
        self._set_market_context(algo, 200.0)

        def fake_broker(_url, payload):
            return {
                "order_id": f"ord-{payload['client_order_id']}",
                "status": "filled",
                "fill_price": 200.0,
                "fill_qty": payload["qty"],
                "filled_at": "2026-11-06T05:30:01Z",
            }

        sequence = [
            ("2330.TW", "sell", 1.0),
            ("2330.TWSE", "sell", 3.0),
            ("2330.TW", "buy", 2.0),
            ("2330.TWSE", "sell", 5.0),
            ("2330.TW", "sell", 1.0),
            ("2330.TWSE", "buy", 4.0),
            ("2330.TW", "sell", 2.0),
            ("2330.TWSE", "sell", 2.0),
            ("2330.TW", "sell", 2.0),
            ("2317.TW", "sell", 10.0),
            ("2317.TW", "buy", 3.0),
            ("2317.TW", "sell", 4.0),
            ("2317.TW", "sell", 1.0),
        ]
        with patch.object(
            PaperExecutionAlgorithm,
            "_post_broker_paper_order",
            side_effect=fake_broker,
        ):
            for idx, (sym, side, qty) in enumerate(sequence, start=1):
                algo.SubmitTaiwanBrokerOrder(
                    sym,
                    signal_id=f"seq-{idx}",
                    side=side,
                    quantity=qty,
                    quantity_type="SHARES",
                    order_type="MARKET",
                    action=side.upper(),
                )
                for h_sym, holding in algo.Portfolio.items():
                    self.assertGreaterEqual(
                        holding.Quantity,
                        0.0,
                        f"Negative holding {holding.Quantity} on {h_sym} at step {idx}",
                    )
                for pos in algo.performance_ledger()["positions"]:
                    self.assertGreater(
                        pos["quantity"],
                        0.0,
                        f"Non-positive ledger position {pos} at step {idx}",
                    )


class TestPaperFuturesLedgerAndRiskGate(unittest.TestCase):
    """Acceptance tests for PAPER-FUTURES-LEDGER-RISK-GATE-20261107 (Layers D & E)."""

    def test_ac1_mixed_book_holds_equity_and_futures_without_netting_and_reports_net_delta(self):
        events = []
        algo = PaperExecutionAlgorithm(
            initial_cash=500_000.0,
            event_sink=events.append,
            persona_binding_id="pcb-tw-2330",
            in_process_broker=True,
        )
        # Buy 50 cash shares of 2330 @ 2250
        algo.SetCurrentSignalContext(
            {
                "persona_capital_binding_id": "pcb-tw-2330",
                "instrument_id": "eq:2330",
                "kind": "cash_share",
                "market_price": 2250.0,
                "market_price_as_of": "2026-11-06T05:30:00Z",
                "market_price_source": "source-ingest://snapshots/twse-2330",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-eq-buy-50",
            side="buy",
            quantity=50.0,
            quantity_type="SHARES",
            action="BUY",
        )

        # Short 1 QFF (multiplier 100) @ 2247 in the same binding
        algo.SetCurrentSignalContext(
            {
                "persona_capital_binding_id": "pcb-tw-2330",
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2247.0,
                "price_date": "2026-11-05",
                "trade_date": "2026-11-06",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-ssf-sell-1",
            side="sell",
            quantity=1.0,
            quantity_type="CONTRACTS",
            action="SELL",
        )

        # Both positions exist simultaneously in the book keyed by (persona_binding_id, normalised_underlying, instrument_id)
        positions = algo.instrument_positions
        eq_key = ("pcb-tw-2330", "2330", "eq:2330")
        ssf_key = ("pcb-tw-2330", "2330", "ssf:QFF:202611")
        self.assertIn(eq_key, positions)
        self.assertIn(ssf_key, positions)
        self.assertEqual(positions[eq_key]["quantity"], 50.0)
        self.assertEqual(positions[eq_key]["multiplier"], 1.0)
        self.assertEqual(positions[ssf_key]["quantity"], -1.0)
        self.assertEqual(positions[ssf_key]["multiplier"], 100.0)

        exposure = algo.exposure_by_underlying("2330", persona_binding_id="pcb-tw-2330")
        self.assertEqual(set(exposure["instruments"].keys()), {"eq:2330", "ssf:QFF:202611"})
        self.assertEqual(exposure["instruments"]["eq:2330"]["delta_shares"], 50.0)
        self.assertEqual(exposure["instruments"]["ssf:QFF:202611"]["delta_shares"], -100.0)
        # Net delta in shares = Σ q * multiplier = 50*1 + (-1)*100 = -50 shares
        self.assertEqual(exposure["net_delta_shares"], -50.0)
        algo.assert_ledger_reconciliation()

    def test_ac2_worked_numbers_and_futures_accounting_reconciliation_invariant(self):
        # Worked numbers at Date=20261105 on 100,000 capital:
        # QFF @ 2247 -> initial margin 30334.5, max contracts 3
        # DHF @ 237  -> initial margin 63990.0, max contracts 1
        # SRF @ 97.35 -> initial margin 8700.0, max contracts 11
        qff_margin = PaperExecutionAlgorithm.compute_futures_margin_per_contract("QFF", 2247.0)
        dhf_margin = PaperExecutionAlgorithm.compute_futures_margin_per_contract("DHF", 237.0)
        srf_margin = PaperExecutionAlgorithm.compute_futures_margin_per_contract("SRF", 97.35)
        self.assertAlmostEqual(qff_margin["initial_margin_per_contract"], 30334.5, places=4)
        self.assertAlmostEqual(dhf_margin["initial_margin_per_contract"], 63990.0, places=4)
        self.assertAlmostEqual(srf_margin["initial_margin_per_contract"], 8700.0, places=4)
        self.assertEqual(PaperExecutionAlgorithm.max_contracts_for_capital("QFF", 2247.0, 100_000.0), 3)
        self.assertEqual(PaperExecutionAlgorithm.max_contracts_for_capital("DHF", 237.0, 100_000.0), 1)
        self.assertEqual(PaperExecutionAlgorithm.max_contracts_for_capital("SRF", 97.35, 100_000.0), 11)

        # Open, add, partial reduce, flip, and close lifecycle verifying reconciliation after every fill
        events = []
        algo = PaperExecutionAlgorithm(
            initial_cash=100_000.0,
            event_sink=events.append,
            persona_binding_id="pcb-qff",
            in_process_broker=True,
        )
        # 1. Open +1 QFF @ 2247: credits no cash (only deducts open cost 9.494), reserves 30334.5
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2247.0,
                "price_date": "2026-11-05",
                "trade_date": "2026-11-06",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-open-1",
            side="buy",
            quantity=1.0,
            quantity_type="CONTRACTS",
            action="BUY",
        )
        snap1 = algo.assert_ledger_reconciliation()
        self.assertAlmostEqual(snap1["costs"], 9.494, places=6)
        self.assertAlmostEqual(snap1["cash"], 100_000.0 - 9.494, places=6)
        self.assertAlmostEqual(snap1["margin_reserved"], 30334.5, places=4)
        self.assertAlmostEqual(snap1["realized_pnl"], 0.0, places=6)
        self.assertAlmostEqual(snap1["unrealized_pnl"], 0.0, places=6)
        self.assertAlmostEqual(snap1["equity"], snap1["cash"] + snap1["unrealized_pnl"], places=6)

        # 2. Mark to 2267 -> unrealized PnL = 1 * 100 * (2267 - 2247) = +2000
        algo.MarkFuturesSession("2026-11-06", {"ssf:QFF:202611": 2267.0}, check_maintenance=False)
        snap_mark = algo.assert_ledger_reconciliation()
        self.assertAlmostEqual(snap_mark["unrealized_pnl"], 2000.0, places=4)
        self.assertAlmostEqual(snap_mark["equity"], snap_mark["cash"] + 2000.0, places=4)

        # 3. Close 1 QFF @ 2267 -> realized PnL = +2000, unrealized = 0, margin = 0
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2267.0,
                "price_date": "2026-11-06",
                "trade_date": "2026-11-09",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-close-1",
            side="sell",
            quantity=1.0,
            quantity_type="CONTRACTS",
            action="SELL",
        )
        snap2 = algo.assert_ledger_reconciliation()
        self.assertAlmostEqual(snap2["realized_pnl"], 2000.0, places=4)
        self.assertAlmostEqual(snap2["unrealized_pnl"], 0.0, places=4)
        self.assertAlmostEqual(snap2["margin_reserved"], 0.0, places=4)
        self.assertAlmostEqual(
            snap2["equity"] - snap2["initial_cash"],
            snap2["realized_pnl"] + snap2["unrealized_pnl"] - snap2["costs"],
            places=6,
        )

    def test_ac3_risk_gate_evaluates_policy_from_capital_reader_and_rejects_all_reasons_without_fill(self):
        from services.capital.risk_policy import RiskPolicy

        loaded_policies = {
            "rp-leverage-cap": {
                "risk_policy_id": "rp-leverage-cap",
                "version": "1.0",
                "status": "active",
                "max_leverage": 2.0,
                "gross_limit": 5.0,
                "net_limit": 5.0,
                "allowed_asset_classes": ["equity", "future"],
            },
            "rp-gross-cap": {
                "risk_policy_id": "rp-gross-cap",
                "version": "1.0",
                "status": "active",
                "max_leverage": 5.0,
                "gross_limit": 1.8,
                "net_limit": 5.0,
                "allowed_asset_classes": ["equity", "future"],
            },
            "rp-net-cap": {
                "risk_policy_id": "rp-net-cap",
                "version": "1.0",
                "status": "active",
                "max_leverage": 5.0,
                "gross_limit": 5.0,
                "net_limit": 1.5,
                "allowed_asset_classes": ["equity", "future"],
            },
            "rp-equity-only": {
                "risk_policy_id": "rp-equity-only",
                "version": "1.0",
                "status": "active",
                "max_leverage": 5.0,
                "gross_limit": 5.0,
                "net_limit": 5.0,
                "allowed_asset_classes": ["equity"],
            },
        }
        loader_calls = []

        def fake_loader(policy_id: str) -> RiskPolicy:
            loader_calls.append(policy_id)
            return RiskPolicy.from_mapping(loaded_policies[policy_id])

        events = []
        active_policy_ref = {"ref": "rp-leverage-cap"}
        algo = PaperExecutionAlgorithm(
            initial_cash=100_000.0,
            event_sink=events.append,
            capital_pool_id="pool-test-futures",
            capital_pool_reader=lambda pool_id: {
                "capital_pool_id": pool_id,
                "risk_policy_ref": active_policy_ref["ref"],
            },
            risk_policy_loader=fake_loader,
            in_process_broker=True,
        )

        def submit_qff(sig_id: str, policy_ref: str, extra_ctx: dict | None = None):
            active_policy_ref["ref"] = policy_ref
            base_ctx = {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2247.0,
                "price_date": "2026-11-05",
                "trade_date": "2026-11-06",
                "decision_id": f"dec-{sig_id}",
            }
            if extra_ctx:
                base_ctx.update(extra_ctx)
            algo.SetCurrentSignalContext(base_ctx)
            algo.SubmitTaiwanBrokerOrder(
                "2330.TW",
                signal_id=sig_id,
                side="buy",
                quantity=1.0,
                quantity_type="CONTRACTS",
                action="BUY",
            )

        # 1. leverage_limit (1 QFF @ 2247 = 2.247x > 2.0x)
        submit_qff("s-lev", "rp-leverage-cap")
        # 2. gross_limit (2.247x > 1.8x)
        submit_qff("s-gross", "rp-gross-cap")
        # 3. net_limit (2.247x > 1.5x)
        submit_qff("s-net", "rp-net-cap")
        # 4. asset_class_not_allowed (future not in ["equity"])
        submit_qff("s-asset", "rp-equity-only")
        # 5. instrument_not_in_candidates
        submit_qff(
            "s-cand",
            "rp-gross-cap",
            {
                "candidates": [{"instrument_id": "eq:2330"}],
            },
        )
        # 6. price_stale (price_date 2026-11-03 < prev trading day 2026-11-05; or stock_close basis)
        submit_qff(
            "s-stale",
            "rp-leverage-cap",
            {
                "price_date": "2026-11-03",
                "trade_date": "2026-11-06",
            },
        )
        # 7. insufficient_initial_margin (4 QFF @ 2247 requires 121,338 > 100,000 equity)
        active_policy_ref["ref"] = "rp-gross-cap"
        loaded_policies["rp-gross-cap"]["gross_limit"] = 10.0
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2247.0,
                "price_date": "2026-11-05",
                "trade_date": "2026-11-06",
                "decision_id": "dec-s-margin",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="s-margin",
            side="buy",
            quantity=4.0,
            quantity_type="CONTRACTS",
            action="BUY",
        )

        self.assertEqual(algo.performance_ledger()["fill_count"], 0)
        self.assertEqual(algo.instrument_positions, {})
        self.assertEqual(len(events), 7)
        expected_reasons = [
            "leverage_limit",
            "gross_limit",
            "net_limit",
            "asset_class_not_allowed",
            "instrument_not_in_candidates",
            "price_stale",
            "insufficient_initial_margin",
        ]
        for ev, exp_reason in zip(events, expected_reasons):
            self.assertEqual(ev.event_type, "order_rejection")
            self.assertFalse(ev.submitted_to_broker)
            self.assertEqual(ev.metadata.get("reason"), exp_reason)
            self.assertEqual(ev.metadata.get("risk_status"), "rejected")
            self.assertIn("required", ev.metadata)
            self.assertIn("available", ev.metadata)
            self.assertIn("limit", ev.metadata)
            self.assertEqual(ev.metadata.get("instrument_id"), "ssf:QFF:202611")
            self.assertTrue(ev.metadata.get("decision_id"))
        self.assertEqual(
            loader_calls[:4],
            ["rp-leverage-cap", "rp-gross-cap", "rp-net-cap", "rp-equity-only"],
        )

    def test_ac4_sd_section_8_replay_table_e1_e2_e3_long_and_short_and_dhf_margin_rejection(self):
        import math

        # Prices from SD_PERSONA_INSTRUMENT_DECISION_2026-11-07.md §8
        series = {
            "2330": [2370.0, 2330.0, 2295.0, 2260.0, 2240.0, 2135.0],
            "2317": [245.5, 251.0, 245.5, 240.0, 235.0, 224.5],
            "0050": [104.95, 104.1, 100.6, 99.85, 97.15, 92.5],
        }
        ssf_specs = {
            "2330": ("ssf:QFF:202611", "QFF", 100.0),
            "2317": ("ssf:DHF:202611", "DHF", 2000.0),
            "0050": ("ssf:SRF:202611", "SRF", 1000.0),
        }

        def replay_case(underlying: str, mode: str, side: str) -> dict:
            prices = series[underlying]
            entry_price = prices[0]
            inst_id, contract, mult = ssf_specs[underlying]
            policy_map = {
                "risk_policy_id": f"rp-{mode}",
                "version": "1.0",
                "status": "active",
                "max_leverage": 3.0 if mode == "E3" else 10.0,
                "gross_limit": 3.0 if mode == "E3" else 10.0,
                "net_limit": 3.0 if mode == "E3" else 10.0,
                "allowed_asset_classes": ["equity", "future"],
            }
            algo = PaperExecutionAlgorithm(
                initial_cash=100_000.0,
                risk_policy=policy_map,
                futures_costs_enabled=False,
                in_process_broker=True,
            )
            if mode == "E1":
                if side == "sell":
                    # Short cash share is not allowed (0 units)
                    return {
                        "margin_at_entry": 0.0,
                        "pnl_last": 0.0,
                        "worst_equity": 100_000.0,
                        "peak_margin_over_equity": 0.0,
                        "breach": False,
                    }
                algo.SetCurrentSignalContext(
                    {
                        "instrument_id": f"eq:{underlying}",
                        "kind": "cash_share",
                        "market_price": entry_price,
                        "market_price_as_of": "2026-10-30T05:30:00Z",
                        "market_price_source": "source-ingest://twse",
                    }
                )
                algo.SubmitTaiwanBrokerOrder(
                    f"{underlying}.TW",
                    signal_id=f"e1-{underlying}-{side}",
                    side=side,
                    quantity=1.0,
                    quantity_type="SHARES",
                    action=side.upper(),
                )
                worst_eq = 100_000.0
                for p in prices:
                    algo.SetSecurityPrice(f"{underlying}.TW", p)
                    snap = algo.assert_ledger_reconciliation()
                    worst_eq = min(worst_eq, snap["equity"])
                last_snap = algo.ledger_reconciliation_snapshot()
                return {
                    "margin_at_entry": 0.0,
                    "pnl_last": last_snap["unrealized_pnl"],
                    "worst_equity": worst_eq,
                    "peak_margin_over_equity": 0.0,
                    "breach": False,
                }

            qty = 1.0
            if mode == "E3":
                # Floor((3.0 * 100,000) / (entry_price * mult))
                max_by_cap = int(math.floor((3.0 * 100_000.0) / (entry_price * mult)))
                if max_by_cap <= 0:
                    # Verify that submitting 1 contract under E3 is rejected by the risk gate
                    algo.SetCurrentSignalContext(
                        {
                            "instrument_id": inst_id,
                            "kind": "stock_future",
                            "contract": contract,
                            "contract_month": "202611",
                            "multiplier": mult,
                            "price_basis": "futures_daily_settlement_prev_session",
                            "futures_settlement_price": entry_price,
                            "price_date": "2026-10-30",
                            "trade_date": "2026-11-02",
                        }
                    )
                    algo.SubmitTaiwanBrokerOrder(
                        f"{underlying}.TW",
                        signal_id=f"e3-rej-{underlying}",
                        side=side,
                        quantity=1.0,
                        quantity_type="CONTRACTS",
                        action=side.upper(),
                    )
                    self.assertEqual(algo.performance_ledger()["fill_count"], 0)
                    return {
                        "margin_at_entry": 0.0,
                        "pnl_last": 0.0,
                        "worst_equity": 100_000.0,
                        "peak_margin_over_equity": 0.0,
                        "breach": False,
                    }
                qty = float(min(max_by_cap, 2 if underlying == "0050" else 1))

            algo.SetCurrentSignalContext(
                {
                    "instrument_id": inst_id,
                    "kind": "stock_future",
                    "contract": contract,
                    "contract_month": "202611",
                    "multiplier": mult,
                    "price_basis": "futures_daily_settlement_prev_session",
                    "futures_settlement_price": entry_price,
                    "price_date": "2026-10-30",
                    "trade_date": "2026-11-02",
                }
            )
            algo.SubmitTaiwanBrokerOrder(
                f"{underlying}.TW",
                signal_id=f"{mode}-{underlying}-{side}",
                side=side,
                quantity=qty,
                quantity_type="CONTRACTS",
                action=side.upper(),
            )
            entry_snap = algo.assert_ledger_reconciliation()
            margin_at_entry = entry_snap["margin_reserved"]
            worst_eq = entry_snap["equity"]
            peak_m_over_e = entry_snap["margin_to_equity"]
            breach = False
            session_dates = [
                "2026-11-02",
                "2026-11-03",
                "2026-11-04",
                "2026-11-05",
                "2026-11-06",
                "2026-11-09",
            ]
            for s_date, p in zip(session_dates, prices):
                snap = algo.MarkFuturesSession(s_date, {inst_id: p})
                worst_eq = min(worst_eq, snap["equity"])
                peak_m_over_e = max(peak_m_over_e, snap["margin_to_equity"])
                if snap["margin_call_active"]:
                    breach = True
            last_snap = algo.ledger_reconciliation_snapshot()
            return {
                "algo": algo,
                "margin_at_entry": margin_at_entry,
                "pnl_last": last_snap["unrealized_pnl"],
                "worst_equity": worst_eq,
                "peak_margin_over_equity": peak_m_over_e,
                "breach": breach,
            }

        # Verify 2330 E1, E2, E3
        r_2330_e1_l = replay_case("2330", "E1", "buy")
        self.assertAlmostEqual(r_2330_e1_l["pnl_last"], -235.0)
        # the one-share entry also pays the 0.1425% cash-share commission on 2370
        self.assertAlmostEqual(r_2330_e1_l["worst_equity"], 99_765.0 - 2370.0 * 0.001425)

        r_2330_e2_l = replay_case("2330", "E2", "buy")
        r_2330_e2_s = replay_case("2330", "E2", "sell")
        self.assertAlmostEqual(r_2330_e2_l["margin_at_entry"], 31_995.0)
        self.assertAlmostEqual(r_2330_e2_l["pnl_last"], -23_500.0)
        self.assertAlmostEqual(r_2330_e2_s["pnl_last"], 23_500.0)
        self.assertAlmostEqual(r_2330_e2_l["worst_equity"], 76_500.0)
        self.assertAlmostEqual(r_2330_e2_s["worst_equity"], 100_000.0)
        self.assertAlmostEqual(r_2330_e2_l["peak_margin_over_equity"] * 100, 37.7, places=1)
        self.assertAlmostEqual(r_2330_e2_s["peak_margin_over_equity"] * 100, 32.0, places=1)
        self.assertFalse(r_2330_e2_l["breach"])
        self.assertFalse(r_2330_e2_s["breach"])

        r_2330_e3_l = replay_case("2330", "E3", "buy")
        self.assertAlmostEqual(r_2330_e3_l["margin_at_entry"], 31_995.0)
        self.assertAlmostEqual(r_2330_e3_l["pnl_last"], -23_500.0)

        # Verify 2317 E1, E2, E3
        r_2317_e1_l = replay_case("2317", "E1", "buy")
        self.assertAlmostEqual(r_2317_e1_l["pnl_last"], -21.0)
        # less the cash-share commission on the 245.5 entry
        self.assertAlmostEqual(r_2317_e1_l["worst_equity"], 99_979.0 - 245.5 * 0.001425)

        r_2317_e2_l = replay_case("2317", "E2", "buy")
        r_2317_e2_s = replay_case("2317", "E2", "sell")
        self.assertAlmostEqual(r_2317_e2_l["margin_at_entry"], 66_285.0)
        self.assertAlmostEqual(r_2317_e2_l["pnl_last"], -42_000.0)
        self.assertAlmostEqual(r_2317_e2_s["pnl_last"], 42_000.0)
        self.assertAlmostEqual(r_2317_e2_l["worst_equity"], 58_000.0)
        self.assertAlmostEqual(r_2317_e2_s["worst_equity"], 89_000.0)
        self.assertAlmostEqual(r_2317_e2_l["peak_margin_over_equity"] * 100, 104.5, places=1)
        self.assertAlmostEqual(r_2317_e2_s["peak_margin_over_equity"] * 100, 76.1, places=1)
        self.assertFalse(r_2317_e2_l["breach"])
        self.assertFalse(r_2317_e2_s["breach"])

        # In 2317 E2 long at 224.5 (peak margin ÷ equity = 104.5%), a further opening order is rejected
        # with insufficient_initial_margin!
        dhf_algo = r_2317_e2_l["algo"]
        rej_events = []
        dhf_algo._event_sink = rej_events.append
        dhf_algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:DHF:202611",
                "kind": "stock_future",
                "contract": "DHF",
                "contract_month": "202611",
                "multiplier": 2000.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 224.5,
                "price_date": "2026-11-09",
                "trade_date": "2026-11-10",
            }
        )
        dhf_algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="dhf-further-open",
            side="buy",
            quantity=1.0,
            quantity_type="CONTRACTS",
            action="BUY",
        )
        self.assertEqual(len(rej_events), 1)
        self.assertEqual(rej_events[0].event_type, "order_rejection")
        self.assertEqual(rej_events[0].metadata.get("reason"), "insufficient_initial_margin")

        r_2317_e3_l = replay_case("2317", "E3", "buy")
        self.assertEqual(r_2317_e3_l["margin_at_entry"], 0.0)
        self.assertEqual(r_2317_e3_l["pnl_last"], 0.0)

        # Verify 0050 E1, E2, E3
        r_0050_e1_l = replay_case("0050", "E1", "buy")
        self.assertAlmostEqual(r_0050_e1_l["pnl_last"], -12.45, places=2)
        self.assertAlmostEqual(r_0050_e1_l["worst_equity"], 99_987.55 - 104.95 * 0.001425, places=2)

        r_0050_e2_l = replay_case("0050", "E2", "buy")
        r_0050_e2_s = replay_case("0050", "E2", "sell")
        self.assertAlmostEqual(r_0050_e2_l["margin_at_entry"], 8_700.0)
        self.assertAlmostEqual(r_0050_e2_l["pnl_last"], -12_450.0)
        self.assertAlmostEqual(r_0050_e2_s["pnl_last"], 12_450.0)
        self.assertAlmostEqual(r_0050_e2_l["worst_equity"], 87_550.0)
        self.assertAlmostEqual(r_0050_e2_s["worst_equity"], 100_000.0)
        self.assertAlmostEqual(r_0050_e2_l["peak_margin_over_equity"] * 100, 9.9, places=1)
        self.assertAlmostEqual(r_0050_e2_s["peak_margin_over_equity"] * 100, 8.7, places=1)

        r_0050_e3_l = replay_case("0050", "E3", "buy")
        r_0050_e3_s = replay_case("0050", "E3", "sell")
        self.assertAlmostEqual(r_0050_e3_l["margin_at_entry"], 17_400.0)
        self.assertAlmostEqual(r_0050_e3_l["pnl_last"], -24_900.0)
        self.assertAlmostEqual(r_0050_e3_s["pnl_last"], 24_900.0)
        self.assertAlmostEqual(r_0050_e3_l["worst_equity"], 75_100.0)
        self.assertAlmostEqual(r_0050_e3_s["worst_equity"], 100_000.0)
        self.assertAlmostEqual(r_0050_e3_l["peak_margin_over_equity"] * 100, 23.2, places=1)
        self.assertAlmostEqual(r_0050_e3_s["peak_margin_over_equity"] * 100, 17.4, places=1)

    def test_ac5_and_ac8_futures_fill_metadata_price_basis_and_qff_9_494_open_cost(self):
        events = []
        algo = PaperExecutionAlgorithm(
            initial_cash=100_000.0,
            event_sink=events.append,
            in_process_broker=True,
        )
        # Attempt to use stock_close as futures price -> rejected with price_stale
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "stock_close",
                "market_price": 2255.0,
                "market_price_source": "stock_close",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-stock-close-as-fut",
            side="buy",
            quantity=1.0,
            quantity_type="CONTRACTS",
            action="BUY",
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "order_rejection")
        self.assertEqual(events[0].metadata.get("reason"), "price_stale")
        self.assertEqual(algo.performance_ledger()["fill_count"], 0)

        # Valid D-1 regular-session settlement of 2247 -> fills with exact cost 9.494
        events.clear()
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2247.0,
                "price_date": "2026-11-05",
                "trade_date": "2026-11-06",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-valid-qff",
            side="buy",
            quantity=1.0,
            quantity_type="CONTRACTS",
            action="BUY",
        )
        self.assertEqual(len(events), 1)
        fill = events[0]
        self.assertEqual(fill.event_type, "paper_fill_simulated")
        self.assertEqual(fill.fill_price, 2247.0)
        self.assertEqual(fill.metadata.get("instrument_id"), "ssf:QFF:202611")
        self.assertEqual(fill.metadata.get("kind"), "stock_future")
        self.assertEqual(fill.metadata.get("multiplier"), 100.0)
        self.assertEqual(fill.metadata.get("contract_month"), "202611")
        self.assertAlmostEqual(fill.metadata.get("fee"), 5.0, places=6)
        self.assertAlmostEqual(fill.metadata.get("tax"), 4.494, places=6)
        self.assertAlmostEqual(fill.metadata.get("fee") + fill.metadata.get("tax"), 9.494, places=6)
        self.assertAlmostEqual(fill.metadata.get("initial_margin_reserved"), 30334.5, places=4)
        self.assertEqual(fill.metadata.get("price_basis"), "futures_daily_settlement_prev_session")
        snap = algo.assert_ledger_reconciliation()
        self.assertAlmostEqual(snap["costs"], 9.494, places=6)
        self.assertAlmostEqual(
            snap["total_pnl"],
            snap["realized_pnl"] + snap["unrealized_pnl"] - snap["costs"],
            places=6,
        )

    def test_ac6_november_2026_expiry_settlement_example_and_settlement_pending_guard(self):
        from services.execution.lean_runtime.instrument_candidates import (
            governed_twse_holidays,
            last_trading_day,
        )

        holidays = governed_twse_holidays("2026-11-18")
        self.assertEqual(last_trading_day("202611", holidays).isoformat(), "2026-11-18")

        events = []
        algo = PaperExecutionAlgorithm(
            initial_cash=100_000.0,
            event_sink=events.append,
            persona_binding_id="pcb-nov-2026",
            in_process_broker=True,
            holidays=holidays,
        )

        # 2026-11-12 (Thu): Open -1 ssf:QFF:202611 @ 2247 (2026-11-11 settlement)
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2247.0,
                "price_date": "2026-11-11",
                "trade_date": "2026-11-12",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-20261112-open",
            side="sell",
            quantity=1.0,
            quantity_type="CONTRACTS",
            action="SELL",
        )
        self.assertEqual(algo.get_instrument_position("ssf:QFF:202611")["quantity"], -1.0)

        # 2026-11-16 (Mon): Mark to 2026-11-13 (Fri) settlement 2230 -> unrealized +1700
        snap_1116 = algo.MarkFuturesSession("2026-11-16", {"ssf:QFF:202611": 2230.0})
        self.assertAlmostEqual(snap_1116["unrealized_pnl"], 1700.0, places=4)

        # 2026-11-17 (Tue): Same-direction SELL signal -> no-op
        algo.RecordSignalNoop(
            "2330.TW",
            signal_id="sig-20261117-noop",
            noop_reason="same_direction_hold",
            requested_quantity=1.0,
            quantity_type="CONTRACTS",
            order_type="MARKET",
            broker_submission_status="not_submitted_signal_noop",
            submitted_to_broker=False,
        )
        self.assertEqual(algo.get_instrument_position("ssf:QFF:202611")["quantity"], -1.0)

        # 2026-11-18 (Wed, last trading day): No new position opens in expiring 202611
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2225.0,
                "price_date": "2026-11-17",
                "trade_date": "2026-11-18",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-20261118-expiring-open",
            side="sell",
            quantity=1.0,
            quantity_type="CONTRACTS",
            action="SELL",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata.get("reason"), "instrument_not_in_candidates")
        self.assertEqual(algo.get_instrument_position("ssf:QFF:202611")["quantity"], -1.0)

        # First test missing FinalSettlementPriceSSF on 2026-11-18 -> status becomes settlement_pending
        pending_outcomes = algo.SettleExpiringFutures("2026-11-18", final_settlement_source=None)
        self.assertEqual(len(pending_outcomes), 1)
        self.assertEqual(pending_outcomes[0]["status"], "settlement_pending")
        self.assertEqual(algo.get_instrument_position("ssf:QFF:202611")["status"], "settlement_pending")

        # While settlement_pending, new orders on 2330 are rejected with reason="settlement_pending"
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202612",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202612",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2220.0,
                "price_date": "2026-11-17",
                "trade_date": "2026-11-18",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-while-pending",
            side="sell",
            quantity=1.0,
            quantity_type="CONTRACTS",
            action="SELL",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata.get("reason"), "settlement_pending")

        # Now provide FinalSettlementPriceSSF = 2215.40 on 2026-11-18 -> settles at +3160 realized PnL
        settled_outcomes = algo.SettleExpiringFutures(
            "2026-11-18",
            final_settlement_source=[
                {
                    "Date": "20261118",
                    "ContractCode": "QFF",
                    "SettlementMonth": "202611",
                    "SettlementPrice": "2215.40",
                }
            ],
        )
        self.assertEqual(len(settled_outcomes), 1)
        self.assertEqual(settled_outcomes[0]["status"], "settled")
        self.assertAlmostEqual(settled_outcomes[0]["realized_pnl"], 3160.0, places=4)
        # Delivery/settlement fee = 2.0, settlement tax = 2215.40 * 100 * 0.00002 = 4.4308
        self.assertAlmostEqual(settled_outcomes[0]["settlement_fee"], 2.0, places=6)
        self.assertAlmostEqual(settled_outcomes[0]["tax"], 4.4308, places=6)
        self.assertEqual(events[-1].event_type, "paper_futures_settled")
        snap_1118 = algo.assert_ledger_reconciliation()
        self.assertAlmostEqual(snap_1118["realized_pnl"], 3160.0, places=4)
        self.assertAlmostEqual(snap_1118["unrealized_pnl"], 0.0, places=4)
        self.assertAlmostEqual(snap_1118["margin_reserved"], 0.0, places=4)
        # Total costs = open (9.494) + settlement (6.4308) = 15.9248
        self.assertAlmostEqual(snap_1118["costs"], 9.494 + 6.4308, places=6)
        self.assertAlmostEqual(snap_1118["total_pnl"], 3160.0 - 15.9248, places=6)

        # 2026-11-19 (Thu): Next signal opens 202612
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202612",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202612",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2220.0,
                "price_date": "2026-11-18",
                "trade_date": "2026-11-19",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-20261119-open-dec",
            side="sell",
            quantity=1.0,
            quantity_type="CONTRACTS",
            action="SELL",
        )
        self.assertEqual(events[-1].event_type, "paper_fill_simulated")
        self.assertEqual(events[-1].metadata.get("instrument_id"), "ssf:QFF:202612")
        self.assertEqual(algo.get_instrument_position("ssf:QFF:202612")["quantity"], -1.0)
        algo.assert_ledger_reconciliation()

    def test_ac7_maintenance_margin_breach_margin_call_and_forced_liquidation(self):
        events = []
        algo = PaperExecutionAlgorithm(
            initial_cash=100_000.0,
            event_sink=events.append,
            futures_costs_enabled=False,
            in_process_broker=True,
        )
        # Open +2 QFF @ 2247 (initial margin = 60,669 <= 100,000)
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2247.0,
                "price_date": "2026-11-05",
                "trade_date": "2026-11-06",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-open-2-qff",
            side="buy",
            quantity=2.0,
            quantity_type="CONTRACTS",
            action="BUY",
        )

        # Mark 1 at 1950: unrealized = 2 * 100 * (1950 - 2247) = -59,400 -> equity = 40,600
        # Maintenance required = 2 * 1950 * 100 * 0.1035 = 40,365 -> still above maintenance (40,600 >= 40,365)
        # Mark at 1940: unrealized = 2 * 100 * (1940 - 2247) = -61,400 -> equity = 38,600
        # Maintenance required = 2 * 1940 * 100 * 0.1035 = 40,158 -> breach! (38,600 < 40,158)
        snap_call = algo.MarkFuturesSession("2026-11-09", {"ssf:QFF:202611": 1940.0})
        self.assertTrue(snap_call["margin_call_active"])
        self.assertEqual(events[-1].event_type, "paper_margin_call")

        # While margin_call_active, an opening/increasing order is rejected with reason="margin_call_active"
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 1940.0,
                "price_date": "2026-11-09",
                "trade_date": "2026-11-10",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-add-during-call",
            side="buy",
            quantity=1.0,
            quantity_type="CONTRACTS",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata.get("reason"), "margin_call_active")

        # Persistent breach at the next full trading session mark triggers paper_forced_liquidation!
        snap_liq = algo.MarkFuturesSession("2026-11-10", {"ssf:QFF:202611": 1935.0})
        self.assertFalse(snap_liq["margin_call_active"])
        self.assertEqual(events[-1].event_type, "paper_forced_liquidation")
        self.assertEqual(events[-1].metadata.get("liquidated_quantity"), -2.0)
        self.assertEqual(events[-1].metadata.get("liquidation_price"), 1935.0)
        self.assertEqual(algo.instrument_positions, {})
        self.assertAlmostEqual(snap_liq["realized_pnl"], -62_400.0, places=4)
        self.assertAlmostEqual(snap_liq["equity"], 37_600.0, places=4)

        # Also verify that a reducing order during margin_call_active is accepted
        algo2 = PaperExecutionAlgorithm(
            initial_cash=100_000.0,
            futures_costs_enabled=False,
            in_process_broker=True,
        )
        algo2.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2247.0,
                "price_date": "2026-11-05",
                "trade_date": "2026-11-06",
            }
        )
        algo2.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="s-open-2",
            side="buy",
            quantity=2.0,
            quantity_type="CONTRACTS",
            action="BUY",
        )
        algo2.MarkFuturesSession("2026-11-09", {"ssf:QFF:202611": 1940.0})
        self.assertTrue(algo2.ledger_reconciliation_snapshot()["margin_call_active"])
        algo2.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 1940.0,
                "price_date": "2026-11-09",
                "trade_date": "2026-11-10",
            }
        )
        algo2.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="s-reduce-1",
            side="sell",
            quantity=1.0,
            quantity_type="CONTRACTS",
            action="SELL",
        )
        self.assertEqual(algo2.get_instrument_position("ssf:QFF:202611")["quantity"], 1.0)
        # After reducing to 1 contract, maintenance is 20,079 <= 38,600 equity, so margin call clears
        self.assertFalse(algo2.ledger_reconciliation_snapshot()["margin_call_active"])

    def test_p1_1_and_2_real_json_policy_loader_bound_pool_resolution_and_signal_override_ignored(self):
        from unittest import mock
        from services.capital.risk_policy import load_risk_policy, resolve_bound_pool_risk_policy

        with tempfile.TemporaryDirectory() as tmpdir:
            policy_dir = Path(tmpdir) / "risk_policies"
            policy_dir.mkdir(parents=True, exist_ok=True)
            (policy_dir / "paper-tw-equities-500k-v1.json").write_text(
                json.dumps(
                    {
                        "risk_policy_id": "paper-tw-equities-500k-v1",
                        "version": "1.0",
                        "status": "active",
                        "allowed_stages": ["paper"],
                        "allowed_asset_classes": ["equity"],
                        "exposure_limits": {
                            "gross_limit": 1.0,
                            "net_limit": 1.0,
                            "max_leverage": 1.0,
                            "max_single_name_weight": 0.25,
                        },
                    }
                ),
                encoding="utf-8",
            )
            (policy_dir / "paper-tw-futures-500k-v1.json").write_text(
                json.dumps(
                    {
                        "risk_policy_id": "paper-tw-futures-500k-v1",
                        "version": "1.0",
                        "status": "active",
                        "allowed_stages": ["paper"],
                        "allowed_asset_classes": ["equity", "future"],
                        "exposure_limits": {
                            "gross_limit": 2.0,
                            "net_limit": 2.0,
                            "max_leverage": 2.0,
                            "max_single_name_weight": 0.60,
                        },
                    }
                ),
                encoding="utf-8",
            )
            pool_store_path = Path(tmpdir) / "capital_pools.json"
            pool_store_path.write_text(
                json.dumps(
                    {
                        "pools": [
                            {
                                "pool_id": "pool-tw-equity-paper",
                                "risk_policy_ref": "paper-tw-equities-500k-v1",
                                "status": "active",
                            },
                            {
                                "pool_id": "pool-tw-futures-paper",
                                "risk_policy_ref": "paper-tw-futures-500k-v1",
                                "status": "active",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {
                    "CAPITAL_RISK_POLICY_DIR": str(policy_dir),
                    "PANTHEON_CAPITAL_POOL_STORE_PATH": str(pool_store_path),
                },
            ):
                # Real JSON policy files under CAPITAL_RISK_POLICY_DIR load and normalize nested exposure_limits
                eq_policy = load_risk_policy("paper-tw-equities-500k-v1")
                self.assertEqual(eq_policy["allowed_asset_classes"], ["equity"])
                self.assertEqual(eq_policy["max_single_name_weight"], 0.25)

                fut_policy = resolve_bound_pool_risk_policy(capital_pool_id="pool-tw-futures-paper")
                self.assertIsNotNone(fut_policy)
                self.assertEqual(fut_policy.risk_policy_id, "paper-tw-futures-500k-v1")
                self.assertEqual(fut_policy.allowed_asset_classes, ("equity", "future"))

                # Bound equity-only pool (pool-tw-equity-paper -> paper-tw-equities-500k-v1) rejects futures
                # even if signal metadata tries to override risk_policy / risk_policy_id!
                events = []
                algo = PaperExecutionAlgorithm(
                    initial_cash=500_000.0,
                    event_sink=events.append,
                    capital_pool_id="pool-tw-equity-paper",
                    in_process_broker=True,
                )
                algo.SetCurrentSignalContext(
                    {
                        "instrument_id": "ssf:QFF:202611",
                        "kind": "stock_future",
                        "contract": "QFF",
                        "contract_month": "202611",
                        "multiplier": 100.0,
                        "price_basis": "futures_daily_settlement_prev_session",
                        "futures_settlement_price": 2247.0,
                        "price_date": "2026-11-05",
                        "trade_date": "2026-11-06",
                        # Attacker/caller attempts to override policy via signal metadata:
                        "risk_policy_id": "paper-tw-futures-500k-v1",
                        "risk_policy": {
                            "risk_policy_id": "forged-policy",
                            "allowed_asset_classes": ["equity", "future"],
                            "max_leverage": 10.0,
                        },
                    }
                )
                algo.SubmitTaiwanBrokerOrder(
                    "2330.TW",
                    signal_id="sig-forged-policy",
                    side="buy",
                    quantity=1.0,
                    quantity_type="CONTRACTS",
                    action="BUY",
                )
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].event_type, "order_rejection")
                self.assertEqual(events[0].metadata.get("reason"), "asset_class_not_allowed")

                # Bound pool with missing/corrupt policy ref fails closed with risk_policy_unavailable
                events.clear()
                algo_bad_policy = PaperExecutionAlgorithm(
                    initial_cash=500_000.0,
                    event_sink=events.append,
                    capital_pool_id="pool-missing-policy",
                    capital_pool_reader=lambda pid: {
                        "capital_pool_id": pid,
                        "risk_policy_ref": "nonexistent-policy-v99",
                    },
                    in_process_broker=True,
                )
                algo_bad_policy.SetCurrentSignalContext(
                    {
                        "instrument_id": "ssf:QFF:202611",
                        "kind": "stock_future",
                        "contract": "QFF",
                        "contract_month": "202611",
                        "multiplier": 100.0,
                        "price_basis": "futures_daily_settlement_prev_session",
                        "futures_settlement_price": 2247.0,
                        "price_date": "2026-11-05",
                        "trade_date": "2026-11-06",
                    }
                )
                algo_bad_policy.SubmitTaiwanBrokerOrder(
                    "2330.TW",
                    signal_id="sig-missing-policy",
                    side="buy",
                    quantity=1.0,
                    quantity_type="CONTRACTS",
                    action="BUY",
                )
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0].event_type, "order_rejection")
                self.assertEqual(events[0].metadata.get("reason"), "risk_policy_unavailable")

    def test_p1_3_strict_d_minus_1_settlement_date_and_no_market_price_fallback(self):
        events = []
        algo = PaperExecutionAlgorithm(
            initial_cash=500_000.0,
            event_sink=events.append,
            capital_pool_id="pool-tw-futures-paper",
            risk_policy=TEST_POOL_RECORD["risk_policy"],
            in_process_broker=True,
        )
        # 1. Missing price_basis and only market_price supplied -> rejected with price_stale
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:SRF:202611",
                "kind": "stock_future",
                "contract": "SRF",
                "contract_month": "202611",
                "multiplier": 1000.0,
                "market_price": 104.0,
                "price_date": "2026-11-05",
                "trade_date": "2026-11-06",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "0050.TW",
            signal_id="sig-no-basis-no-settlement",
            side="buy",
            quantity=1.0,
            quantity_type="CONTRACTS",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata.get("reason"), "price_stale")

        # 2. Same-day settlement price (price_date == trade_date) -> rejected with price_stale (look-ahead guard)
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:SRF:202611",
                "kind": "stock_future",
                "contract": "SRF",
                "contract_month": "202611",
                "multiplier": 1000.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 104.0,
                "price_date": "2026-11-06",
                "trade_date": "2026-11-06",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "0050.TW",
            signal_id="sig-same-day-settlement",
            side="buy",
            quantity=1.0,
            quantity_type="CONTRACTS",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata.get("reason"), "price_stale")

        # 3. Missing trade_date or malformed price_date -> rejected with price_stale
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:SRF:202611",
                "kind": "stock_future",
                "contract": "SRF",
                "contract_month": "202611",
                "multiplier": 1000.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 104.0,
                "price_date": "not-a-date",
                "trade_date": "2026-11-06",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "0050.TW",
            signal_id="sig-malformed-date",
            side="buy",
            quantity=1.0,
            quantity_type="CONTRACTS",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata.get("reason"), "price_stale")
        self.assertEqual(algo.performance_ledger()["fill_count"], 0)

    def test_p1_4_sign_reversal_orders_enforced_as_opening_new_exposure_leg(self):
        events = []
        algo = PaperExecutionAlgorithm(
            initial_cash=100_000.0,
            event_sink=events.append,
            futures_costs_enabled=False,
            in_process_broker=True,
        )
        # Open +2 QFF @ 2247
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2247.0,
                "price_date": "2026-11-05",
                "trade_date": "2026-11-06",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-open-2",
            side="buy",
            quantity=2.0,
            quantity_type="CONTRACTS",
            action="BUY",
        )
        self.assertEqual(algo.get_instrument_position("ssf:QFF:202611")["quantity"], 2.0)

        # Trigger margin call on 2026-11-09 at 1940
        algo.MarkFuturesSession("2026-11-09", {"ssf:QFF:202611": 1940.0})
        self.assertTrue(algo.ledger_reconciliation_snapshot()["margin_call_active"])

        # Sign-reversal order (+2 with -3 SELL -> -1) while margin_call_active must be REJECTED!
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 1940.0,
                "price_date": "2026-11-09",
                "trade_date": "2026-11-10",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-reversal-during-margin-call",
            side="sell",
            quantity=3.0,
            quantity_type="CONTRACTS",
            action="SELL",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata.get("reason"), "margin_call_active")
        self.assertEqual(algo.get_instrument_position("ssf:QFF:202611")["quantity"], 2.0)

        # Sign-reversal order on last_trading_day (2026-11-18) must be rejected with instrument_not_in_candidates!
        algo.MarkFuturesSession("2026-11-10", {"ssf:QFF:202611": 2250.0})
        self.assertFalse(algo.ledger_reconciliation_snapshot()["margin_call_active"])
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2250.0,
                "price_date": "2026-11-17",
                "trade_date": "2026-11-18",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-reversal-on-ltd",
            side="sell",
            quantity=3.0,
            quantity_type="CONTRACTS",
            action="SELL",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata.get("reason"), "instrument_not_in_candidates")
        self.assertEqual(algo.get_instrument_position("ssf:QFF:202611")["quantity"], 2.0)

    def test_p1_5_mark_futures_session_idempotency_and_service_lifecycle(self):
        events = []
        algo = PaperExecutionAlgorithm(
            initial_cash=100_000.0,
            event_sink=events.append,
            futures_costs_enabled=False,
            in_process_broker=True,
        )
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2247.0,
                "price_date": "2026-11-05",
                "trade_date": "2026-11-06",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-open-2",
            side="buy",
            quantity=2.0,
            quantity_type="CONTRACTS",
            action="BUY",
        )
        # Missing settlement price for open contract raises ValueError
        with self.assertRaises(ValueError):
            algo.MarkFuturesSession("2026-11-09", {})

        # First mark on 2026-11-09 breaches maintenance -> margin_call_active
        snap1 = algo.MarkFuturesSession("2026-11-09", {"ssf:QFF:202611": 1940.0})
        self.assertTrue(snap1["margin_call_active"])
        self.assertEqual(events[-1].event_type, "paper_margin_call")

        # Duplicate mark on the same session date 2026-11-09 must NOT escalate to forced liquidation!
        snap_dup = algo.MarkFuturesSession("2026-11-09", {"ssf:QFF:202611": 1940.0})
        self.assertTrue(snap_dup["margin_call_active"])
        self.assertEqual(algo.get_instrument_position("ssf:QFF:202611")["quantity"], 2.0)
        self.assertEqual(events[-1].event_type, "paper_margin_call")

    def test_p1_6_and_7_durable_futures_ledger_reload_legacy_migration_and_mixed_book_isolation(self):
        from services.execution.lean_runtime.performance_telemetry import (
            MarketMark,
            value_portfolio,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "paper-ledger.json"
            pool_reader = lambda pid: {
                "capital_pool_id": pid,
                "risk_policy": {
                    "risk_policy_id": "rp-futures-2x",
                    "allowed_stages": ["paper"],
                    "allowed_asset_classes": ["equity", "future"],
                    "gross_limit": 2.0,
                    "net_limit": 2.0,
                    "max_leverage": 2.0,
                },
            }
            algo = PaperExecutionAlgorithm(
                initial_cash=500_000.0,
                state_path=str(state_path),
                capital_pool_id="pool-tw-futures-paper",
                capital_pool_reader=pool_reader,
                in_process_broker=True,
            )
            self.assertTrue(algo.BindPerformanceBinding("binding-mixed-001"))

            # 1. Buy 100 cash shares of 2330 @ 1000
            algo.SetCurrentSignalContext(
                {
                    "instrument_id": "eq:2330",
                    "kind": "cash_share",
                    "market_price": 1000.0,
                    "market_price_as_of": "2026-11-06T01:30:00Z",
                    "market_price_source": "source-ingest://twse/2330",
                }
            )
            algo.SubmitTaiwanBrokerOrder(
                "2330.TW",
                signal_id="sig-cash-2330",
                side="buy",
                quantity=100.0,
                quantity_type="SHARES",
                action="BUY",
            )

            # 2. Short 1 QFF future on 2330 @ 2247 (different price scale from cash share!)
            algo.SetCurrentSignalContext(
                {
                    "instrument_id": "ssf:QFF:202611",
                    "kind": "stock_future",
                    "contract": "QFF",
                    "contract_month": "202611",
                    "multiplier": 100.0,
                    "price_basis": "futures_daily_settlement_prev_session",
                    "futures_settlement_price": 2247.0,
                    "price_date": "2026-11-05",
                    "trade_date": "2026-11-06",
                }
            )
            algo.SubmitTaiwanBrokerOrder(
                "2330.TW",
                signal_id="sig-fut-qff",
                side="sell",
                quantity=1.0,
                quantity_type="CONTRACTS",
                action="SELL",
            )

            # Underlying equity mark must remain 1000.0, not overwritten with 2247.0!
            self.assertEqual(algo.Securities["2330.TW"].Price, 1000.0)
            self.assertEqual(algo.Securities["ssf:QFF:202611"].Price, 2247.0)
            self.assertEqual(sorted(algo.mark_symbols()), ["2330.TW", "ssf:QFF:202611"])

            # 3. Reload from disk into a fresh PaperExecutionAlgorithm instance
            restored = PaperExecutionAlgorithm(
                initial_cash=1.0,
                state_path=str(state_path),
                capital_pool_id="pool-tw-futures-paper",
                capital_pool_reader=pool_reader,
                in_process_broker=True,
            )
            self.assertTrue(restored.BindPerformanceBinding("binding-mixed-001"))
            self.assertIsNotNone(restored.get_instrument_position("ssf:QFF:202611"))
            self.assertEqual(restored.get_instrument_position("ssf:QFF:202611")["quantity"], -1.0)
            restored_snap = restored.assert_ledger_reconciliation()
            # futures 9.494 plus the 0.1425% commission on the 100,000 cash-share buy
            self.assertAlmostEqual(restored_snap["costs"], 9.494 + 142.5, places=6)

            # 4. Value mixed portfolio with authoritative marks (2330.TW @ 1010 -> +1000, QFF @ 2237 -> +1000)
            ledger = restored.performance_ledger()
            valuation = value_portfolio(
                initial_cash=ledger["initial_cash"],
                cash=ledger["cash"],
                positions=ledger["positions"],
                marks={
                    "2330.TW": MarketMark(
                        symbol="2330.TW",
                        price=1010.0,
                        as_of="2026-11-06T06:00:00Z",
                        source_ref="source-ingest://twse/2330",
                        observed_at="2026-11-06T06:00:00Z",
                        lineage={
                            "source_ids": ["tw-official:tw_price_daily:TWSE:2330:test"],
                            "connector_ids": ["tw-twse-tpex-official-market"],
                        },
                    ),
                    "ssf:QFF:202611": MarketMark(
                        symbol="ssf:QFF:202611",
                        price=2237.0,
                        as_of="2026-11-06T06:00:00Z",
                        source_ref="source-ingest://taifex/QFF",
                    ),
                },
                fill_count=ledger["fill_count"],
                last_fill_at=ledger["last_fill_at"],
                now=datetime(2026, 11, 6, 6, 5, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(valuation.status, "valued")
            self.assertAlmostEqual(valuation.sample.pnl, 2000.0 - 9.494 - 142.5, places=4)

            # 5. Legacy cash-only ledger migration: remove instrument_positions from JSON and reload
            legacy_path = Path(tmpdir) / "legacy-cash-ledger.json"
            legacy_payload = {
                "schema_version": "paper_performance_ledger.v1",
                "binding_id": "binding-legacy-001",
                "initial_cash": 100_000.0,
                "cash": 50_000.0,
                "fill_count": 1,
                "ledger_started_at": "2026-11-06T01:00:00Z",
                "first_fill_at": "2026-11-06T01:05:00Z",
                "last_fill_at": "2026-11-06T01:05:00Z",
                "performance_window": {},
                "pending_performance_pair": None,
                "pending_fill_publications": [],
                "holdings": {"2330.TW": 50.0},
                "open_episodes": {"2330.TW": "ep-legacy-1"},
                "execution_prices": {"2330.TW": 1000.0},
            }
            legacy_path.write_text(json.dumps(legacy_payload), encoding="utf-8")
            migrated = PaperExecutionAlgorithm(
                state_path=str(legacy_path),
                in_process_broker=True,
            )
            self.assertTrue(migrated.BindPerformanceBinding("binding-legacy-001"))
            migrated.assert_ledger_reconciliation()
            # Subsequent sell of the legacy holding reconciles cleanly
            migrated.SetCurrentSignalContext(
                {
                    "instrument_id": "eq:2330",
                    "kind": "cash_share",
                    "market_price": 1020.0,
                    "market_price_as_of": "2026-11-06T02:00:00Z",
                    "market_price_source": "source-ingest://twse/2330",
                }
            )
            migrated.SubmitTaiwanBrokerOrder(
                "2330.TW",
                signal_id="sig-legacy-sell",
                side="sell",
                quantity=50.0,
                quantity_type="SHARES",
                action="SELL",
            )
            mig_snap = migrated.assert_ledger_reconciliation()
            self.assertAlmostEqual(mig_snap["realized_pnl"], 1000.0, places=4)
            # 50 sold at 1020: commission 0.1425% plus 0.3% tax
            self.assertAlmostEqual(mig_snap["equity"], 101_000.0 - 51_000.0 * (0.001425 + 0.003), places=4)


class PaperLedgerCapitalCostsLimitsTest(unittest.TestCase):
    """Starting cash from the pool budget, statutory costs, fail-closed policy, cash check.

    Neighbouring owners are the real ones: services.capital.risk_policy loads the pool
    record and the policy file from disk, and the in-process broker fills the order.
    """

    @staticmethod
    def _ctx(algo, price):
        algo.SetCurrentSignalContext({
            "market_price": price,
            "market_price_as_of": "2026-11-06T05:30:00Z",
            "market_price_source": "source-ingest://snapshots/mss-2330",
        })

    def _stores(self, tmpdir, *, budget=100_000.0, policy_status="active", with_policy=True):
        policy_dir = Path(tmpdir) / "risk_policies"
        policy_dir.mkdir()
        if with_policy:
            (policy_dir / "rp-1.json").write_text(json.dumps({
                "risk_policy_id": "rp-1", "version": "1.0", "status": policy_status,
                "allowed_stages": ["paper"], "allowed_asset_classes": ["equity"],
                "exposure_limits": {"gross_limit": 2.0, "net_limit": 2.0, "max_leverage": 2.0},
            }), encoding="utf-8")
        pool = {"pool_id": "pool-1", "risk_policy_ref": "rp-1", "status": "active"}
        if budget is not None:
            pool["budget"] = budget
        store = Path(tmpdir) / "capital_pools.json"
        store.write_text(json.dumps({"pools": [pool]}), encoding="utf-8")
        return patch.dict(os.environ, {
            "CAPITAL_RISK_POLICY_DIR": str(policy_dir),
            "PANTHEON_CAPITAL_POOL_STORE_PATH": str(store),
        })

    def _algo(self, events, **kwargs):
        return PaperExecutionAlgorithm(
            event_sink=events.append, capital_pool_id="pool-1", in_process_broker=True,
            unfunded=True, unbound=True, **kwargs,
        )

    def _order(self, algo, side, qty, signal_id):
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW", signal_id=signal_id, side=side, quantity=qty,
            quantity_type="SHARES", action=side.upper(),
        )

    def test_ledger_starts_from_pool_budget_and_pays_costs_through_real_owners(self):
        with tempfile.TemporaryDirectory() as tmpdir, self._stores(tmpdir, budget=250_000.0):
            events = []
            algo = self._algo(events, state_path=str(Path(tmpdir) / "ledger.json"))
            self._ctx(algo, 1000.0)
            self._order(algo, "buy", 100, "b1")
            self.assertEqual(events[0].event_type, "paper_fill_simulated")
            self.assertEqual(algo.performance_ledger()["initial_cash"], 250_000.0)
            buy_cost = 100_000.0 * 0.001425
            self.assertAlmostEqual(events[0].metadata["fee"], buy_cost)
            self.assertEqual(events[0].metadata["tax"], 0.0)
            self._ctx(algo, 1100.0)
            self._order(algo, "sell", 100, "s1")
            sell_fee, sell_tax = 110_000.0 * 0.001425, 110_000.0 * 0.003
            snap = algo.assert_ledger_reconciliation()
            self.assertAlmostEqual(snap["costs"], buy_cost + sell_fee + sell_tax)
            self.assertAlmostEqual(snap["cash"], 250_000.0 + 10_000.0 - snap["costs"])
            self.assertAlmostEqual(snap["equity"] - 250_000.0, 10_000.0 - snap["costs"])

    def test_missing_pool_budget_fails_closed_without_default_amount(self):
        with tempfile.TemporaryDirectory() as tmpdir, self._stores(tmpdir, budget=None):
            events = []
            algo = self._algo(events, state_path=str(Path(tmpdir) / "ledger.json"))
            self._ctx(algo, 1000.0)
            self._order(algo, "buy", 1, "b1")
            self.assertEqual([e.event_type for e in events], ["order_rejection"])
            self.assertEqual(events[0].metadata["reason"], "starting_cash_unavailable")
            self.assertIn("no budget", events[0].metadata["available"])
            self.assertEqual(algo.performance_ledger()["fill_count"], 0)
            self.assertIn("no budget", algo.starting_cash_error)
            self.assertFalse((Path(tmpdir) / "ledger.json").exists())

    def test_unfunded_ledger_without_any_pool_never_uses_a_default(self):
        algo = PaperExecutionAlgorithm(unfunded=True, unbound=True)
        self.assertFalse(algo.resolve_starting_cash())
        self.assertIn("no capital pool id", algo.starting_cash_error)

    def test_existing_ledger_keeps_recorded_starting_cash_when_budget_differs(self):
        with tempfile.TemporaryDirectory() as tmpdir, self._stores(tmpdir, budget=999_999.0):
            path = Path(tmpdir) / "ledger.json"
            first = PaperExecutionAlgorithm(initial_cash=100_000.0, state_path=str(path))
            self.assertTrue(first.BindPerformanceBinding("binding-1"))
            events = []
            restored = self._algo(events, state_path=str(path))
            self.assertTrue(restored.BindPerformanceBinding("binding-1"))
            self.assertEqual(restored.performance_ledger()["initial_cash"], 100_000.0)
            self.assertEqual(restored.performance_ledger()["cash"], 100_000.0)

    def test_unreadable_risk_policy_rejects_instead_of_running_without_limits(self):
        for kwargs in ({"with_policy": False}, {"policy_status": "draft"}):
            with self.subTest(kwargs), tempfile.TemporaryDirectory() as tmpdir, self._stores(tmpdir, **kwargs):
                events = []
                algo = self._algo(events)
                self._ctx(algo, 1000.0)
                self._order(algo, "buy", 1, "b1")
                self.assertEqual([e.event_type for e in events], ["order_rejection"])
                self.assertEqual(events[0].metadata["reason"], "risk_policy_unavailable")
                self.assertEqual(algo.performance_ledger()["fill_count"], 0)

    def test_gate_and_expression_inputs_agree_on_unbound_policy(self):
        from services.execution.lean_runtime.expression_inputs import (
            ExpressionInputsProvider, ExpressionInputsUnavailable,
        )

        with tempfile.TemporaryDirectory() as tmpdir, self._stores(tmpdir, with_policy=False):
            pool = {"pool_id": "pool-1", "risk_policy_ref": "rp-1", "budget": 100_000.0}
            provider = ExpressionInputsProvider(
                capital_pool_reader=lambda _id: pool, runtime_summary_reader=lambda _id: {})
            with self.assertRaises(ExpressionInputsUnavailable) as raised:
                provider({"capital_pool_id": "pool-1", "runtime_id": "rt"})
            self.assertEqual(raised.exception.missing, "risk_policy")
            events = []
            algo = self._algo(events)
            self._ctx(algo, 1000.0)
            self._order(algo, "buy", 1, "b1")
            self.assertEqual(events[0].metadata["reason"], "risk_policy_unavailable")

    def test_buy_beyond_cash_is_rejected_with_insufficient_cash(self):
        with tempfile.TemporaryDirectory() as tmpdir, self._stores(tmpdir, budget=100_000.0):
            events = []
            algo = self._algo(events)
            self._ctx(algo, 1000.0)
            self._order(algo, "buy", 100, "all-cash")  # costs 100,142.5: more than cash
            self.assertEqual(events[0].metadata["reason"], "insufficient_cash")
            self.assertAlmostEqual(events[0].metadata["required"], 100_142.5)
            self.assertEqual(algo.performance_ledger()["cash"], 100_000.0)
            self.assertEqual(algo.performance_ledger()["fill_count"], 0)
            self._order(algo, "buy", 99, "fits")
            self.assertEqual(events[1].event_type, "paper_fill_simulated")
            self.assertGreaterEqual(algo.performance_ledger()["cash"], 0.0)

    def test_hosted_shape_ledger_loads_and_new_ledger_adds_no_keys(self):
        hosted = {
            "schema_version": "paper_performance_ledger.v1", "binding_id": "rb-1",
            "initial_cash": 100000.0, "cash": 100015.0, "fill_count": 3,
            "ledger_started_at": "2026-11-08T12:20:00Z", "first_fill_at": "2026-11-10T07:01:47Z",
            "last_fill_at": "2026-11-14T07:45:09Z", "performance_window": {},
            "pending_performance_pair": None, "pending_fill_publications": [],
            "holdings": {"2330.TWSE": 1.0}, "open_episodes": {"2330.TWSE": "ep-1"},
            "execution_prices": {"2330.TWSE": 2350.0, "eq:2330": 2285.0},
            "realized_pnl": 2365.0, "total_costs": 0.0, "injected_equity_capital": 0.0,
            "instrument_positions": [{
                "persona_binding_id": "rb-1", "normalised_underlying": "2330", "instrument_id": "eq:2330",
                "symbol": "2330.TWSE", "kind": "cash_share", "contract": None, "contract_month": None,
                "quantity": 1.0, "multiplier": 1.0, "average_entry_price": 2350.0, "mark_price": 2350.0,
                "initial_margin_reserved": 0.0, "maintenance_margin_required": 0.0,
                "unrealized_pnl": 0.0, "realized_pnl": 2365.0, "costs": 0.0, "status": "open"}],
            "margin_call_active": False, "margin_call_since": None,
            "last_futures_mark_session_date": None, "futures_mark_diagnostic": None,
            "settled_futures_contracts": [],
        }
        with tempfile.TemporaryDirectory() as tmpdir, self._stores(tmpdir, budget=5.0):
            path = Path(tmpdir) / "ledger.json"
            path.write_text(json.dumps(hosted), encoding="utf-8")
            algo = self._algo([], state_path=str(path))
            self.assertTrue(algo.BindPerformanceBinding("rb-1"))
            ledger = algo.performance_ledger()
            self.assertEqual((ledger["initial_cash"], ledger["cash"], ledger["fill_count"]),
                             (100000.0, 100015.0, 3))
            algo._persist_state()
            written = json.loads(path.read_text(encoding="utf-8"))
            # ledger_revision is the one key a persisted ledger gains; a file without
            # turnover_by_session stays without it until the next account bind.
            self.assertEqual(set(written) - set(hosted), {"ledger_revision"})
            self.assertIsInstance(written["ledger_revision"], int)
            self.assertEqual(written["initial_cash"], 100000.0)

    def test_valuation_method_name_is_unchanged_for_ranking_observations(self):
        with tempfile.TemporaryDirectory() as tmpdir, self._stores(tmpdir):
            events = []
            algo = self._algo(events)
            self._ctx(algo, 1000.0)
            self._order(algo, "buy", 10, "b1")
            self.assertEqual(events[0].event_type, "paper_fill_simulated")
            from services.execution.lean_runtime.performance_telemetry import value_portfolio
            ledger = algo.performance_ledger()
            result = value_portfolio(
                initial_cash=ledger["initial_cash"], cash=ledger["cash"],
                positions=ledger["positions"],
                marks={"2330.TW": MarketMark(symbol="2330.TW", price=1000.0,
                                             as_of=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                             source_ref="source-ingest://snapshots/mss-2330")},
                fill_count=ledger["fill_count"], last_fill_at=ledger["last_fill_at"],
            )
            self.assertEqual(result.diagnostic["valuation_method"], "fill_cash_ledger_mark_to_market")
            # Same fill, marked at the fill price: the only change is the statutory cost.
            snap = algo.assert_ledger_reconciliation()
            self.assertAlmostEqual(snap["equity"] - snap["initial_cash"], -10 * 1000.0 * 0.001425)
            self.assertEqual(ledger["total_costs"], 10 * 1000.0 * 0.001425)


class TestPaperFuturesFillEpisode(unittest.TestCase):
    """PAPER-FUTURES-FILL-EPISODE-20261110: rt-3b65a843 ssf:SRF:202611 +2 @97.1."""

    INST = "ssf:SRF:202611"

    def _algo(self, events, state_path=None):
        return PaperExecutionAlgorithm(
            initial_cash=5_000_000.0,
            event_sink=events.append,
            persona_binding_id="persona-c6c25b85060b0f642c64",
            in_process_broker=True,
            state_path=state_path,
        )

    def _submit(self, algo, sig, side, qty, price=97.1):
        algo.SetCurrentSignalContext(
            {
                "persona_capital_binding_id": "persona-c6c25b85060b0f642c64",
                "instrument_id": self.INST,
                "kind": "stock_future",
                "contract": "SRF",
                "contract_month": "202611",
                "multiplier": 2000.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": price,
                "price_date": "2026-11-09",
                "trade_date": "2026-11-10",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "0050.TW",
            signal_id=sig,
            side=side,
            quantity=qty,
            quantity_type="CONTRACTS",
            action=side.upper(),
        )

    @staticmethod
    def _fills(events):
        return [e for e in events if e.event_type == "paper_fill_simulated"]

    def test_entry_scale_in_close_and_reversal_carry_episode_ids(self):
        events = []
        algo = self._algo(events)
        self._submit(algo, "s1", "buy", 2.0)
        self._submit(algo, "s2", "buy", 1.0)
        fills = self._fills(events)
        self.assertEqual(len(fills), 2)
        ep1 = fills[0].metadata.get("trade_episode_id")
        self.assertTrue(ep1)
        self.assertEqual(fills[1].metadata.get("trade_episode_id"), ep1)
        self.assertEqual(algo.open_episodes, {self.INST: ep1})

        self._submit(algo, "s3", "sell", 5.0)  # +3 -> -2 reversal
        rev = self._fills(events)[2]
        ep2 = rev.metadata.get("trade_episode_id")
        self.assertTrue(ep2)
        self.assertNotEqual(ep2, ep1)
        self.assertEqual(rev.metadata["reversal"]["closed_episode_id"], ep1)
        self.assertEqual(rev.metadata["reversal"]["opened_episode_id"], ep2)
        self.assertEqual(algo.open_episodes, {self.INST: ep2})

        self._submit(algo, "s4", "buy", 2.0)  # flat
        closing = self._fills(events)[3]
        self.assertEqual(closing.metadata.get("trade_episode_id"), ep2)
        self.assertEqual(algo.open_episodes, {})

    def test_open_futures_episode_survives_ledger_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "ledger.json")
            events = []
            algo = self._algo(events, state_path)
            self._submit(algo, "s1", "buy", 2.0)
            ep = self._fills(events)[0].metadata["trade_episode_id"]
            payload = json.loads(Path(state_path).read_text(encoding="utf-8"))
            self.assertEqual(payload["open_episodes"], {self.INST: ep})
            events2 = []
            restored = self._algo(events2, state_path)
            self.assertEqual(restored.open_episodes, {self.INST: ep})
            self._submit(restored, "s2", "buy", 1.0)
            self.assertEqual(self._fills(events2)[0].metadata["trade_episode_id"], ep)

    def test_expiry_settlement_clears_episode(self):
        events = []
        algo = self._algo(events)
        self._submit(algo, "s1", "buy", 2.0)
        self.assertIn(self.INST, algo.open_episodes)
        outcomes = algo.SettleExpiringFutures(
            "2026-11-18",
            final_settlement_source=[
                {
                    "Date": "20261118",
                    "ContractCode": "SRF",
                    "SettlementMonth": "202611",
                    "SettlementPrice": "98.0",
                }
            ],
        )
        self.assertEqual(outcomes[0]["status"], "settled")
        self.assertEqual(algo.open_episodes, {})

    def test_forced_liquidation_clears_episode(self):
        events = []
        algo = PaperExecutionAlgorithm(
            initial_cash=100_000.0,
            event_sink=events.append,
            persona_binding_id="pcb-tw-2330",
            in_process_broker=True,
        )
        algo.SetCurrentSignalContext(
            {
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "price_basis": "futures_daily_settlement_prev_session",
                "futures_settlement_price": 2247.0,
                "price_date": "2026-11-05",
                "trade_date": "2026-11-06",
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW", signal_id="sig-open", side="buy", quantity=2.0,
            quantity_type="CONTRACTS", action="BUY",
        )
        self.assertIn("ssf:QFF:202611", algo.open_episodes)
        algo.MarkFuturesSession("2026-11-09", {"ssf:QFF:202611": 1940.0})
        algo.MarkFuturesSession("2026-11-10", {"ssf:QFF:202611": 1935.0})
        self.assertEqual(events[-1].event_type, "paper_forced_liquidation")
        self.assertEqual(algo.open_episodes, {})


class PoolMemberBaselineRuntimeTest(unittest.TestCase):
    """Production snapshot path: each member carries its own baseline/comparison."""

    _identity = PaperRuntimeServiceTest._identity

    def _outbox(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name) / "lifecycle.json"

    def test_snapshot_attributes_genuine_gate_baseline_per_member_not_combined_account(self):
        """Recorded Taiwan gate proof -> registry entries -> runtime snapshot, per member."""
        from services.evolution.test_approved_baselines import genuine_entry
        from services.execution.lean_runtime.member_virtual_book import virtual_book_metrics
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([]), identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([]),
            telemetry_emitter=_FakeTelemetryEmitter(), poll_interval_seconds=3600,
            lifecycle_outbox_path=self._outbox())
        decay = genuine_entry(tenant="default")
        good = genuine_entry("recorded_backtest_tw_2330_2317", ("2330.TW", "2317.TW"), tenant="default")
        entries = {decay["registry_id"]: decay, good["registry_id"]: good}
        service._member_entry_reader = lambda ref, tenant: entries.get(ref)
        def member(entry, count):
            return {entry["registry_id"]: {
                "artifact_id": entry["registry_id"], "version": "1.0.0", "checksum": entry["checksum"],
                "virtual_only": False, "underlying_count": count,
                "view": {"direction": "LONG", "strength": 1}}}
        decaying = (100, 97, 96, 92, 91)
        steady = (100, 104, 108, 112, 120)
        for day in range(5):
            at = f"2024-10-0{day + 1}T05:30:00Z"
            for symbol, price, members in (
                ("2330.TW", decaying[day], member(decay, 1)),
                ("2330.TW", steady[day], member(good, 2)),
                ("2317.TW", steady[day], member(good, 2)),
            ):
                service._member_virtual_books.observe(
                    binding_id="b", envelope_checksum="sha256:env", symbol=symbol, event_time=at,
                    price=price, open_price=price, source_ref="recorded-twse", members=members, bar_frequency="1d")
        books = {b["member_id"]: b for b in service.snapshot()["paper_state"]["member_virtual_books"]}
        self.assertEqual(set(books), {decay["registry_id"], good["registry_id"]})
        for entry in (decay, good):
            book = books[entry["registry_id"]]
            self.assertEqual(book["baseline"]["status"], "approved")
            self.assertEqual(book["baseline"]["checksum"], book["checksum"])
            self.assertEqual(book["baseline"]["oos_sharpe"],
                             entry["evaluation_summary"]["out_of_sample_sharpe_ratio"])
            # The member is scored on the gate's own share-sized return basis.
            self.assertEqual(book["gate_basis"]["basis"], book["baseline"]["return_basis"])
            self.assertEqual(book["baseline_comparison"]["status"], "compared")
            self.assertAlmostEqual(
                book["baseline_comparison"]["sharpe_delta"],
                book["gate_basis"]["sharpe_ratio"] - book["baseline"]["oos_sharpe"])
        self.assertNotEqual(books[decay["registry_id"]]["baseline"]["backtest_run_id"],
                            books[good["registry_id"]]["baseline"]["backtest_run_id"])
        weak = books[decay["registry_id"]]
        # A combined account of both members would look healthy and hide the decaying member.
        combined = virtual_book_metrics(
            [(a + b) / 2 for a, b in zip(weak["net_of_costs"]["return_series"],
                                         books[good["registry_id"]]["net_of_costs"]["return_series"])],
            basis=weak["net_of_costs"]["basis"])
        self.assertGreater(combined["sharpe_ratio"], 0)
        self.assertGreater(combined["sharpe_ratio"], weak["net_of_costs"]["sharpe_ratio"])
        self.assertTrue(books[decay["registry_id"]]["baseline_comparison"]["below_baseline_sharpe"])
        self.assertFalse(books[good["registry_id"]]["baseline_comparison"]["below_baseline_sharpe"])
        self.assertNotEqual(books[decay["registry_id"]]["baseline_comparison"]["sharpe_delta"],
                            books[good["registry_id"]]["baseline_comparison"]["sharpe_delta"])
        self.assertTrue(all(not b["is_real_order"] for b in books.values()))

    def test_member_without_its_own_approved_proof_does_not_borrow_a_sibling_baseline(self):
        from services.evolution.test_approved_baselines import genuine_entry
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([]), identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([]),
            telemetry_emitter=_FakeTelemetryEmitter(), poll_interval_seconds=3600,
            lifecycle_outbox_path=self._outbox())
        parent = genuine_entry(tenant="default")
        service._member_entry_reader = lambda ref, tenant: parent if ref == parent["registry_id"] else {}
        for day, price in ((1, 100), (2, 110)):
            service._member_virtual_books.observe(
                binding_id="b", envelope_checksum="sha256:env", symbol="2330.TW",
                event_time=f"2024-10-0{day}T05:30:00Z", price=price, open_price=price, source_ref="r",
                members={"child": {"artifact_id": "child", "version": "1", "checksum": parent["checksum"],
                                   "virtual_only": True, "view": {"direction": "LONG", "strength": 1}}},
                bar_frequency="1d")
        [book] = service.snapshot()["paper_state"]["member_virtual_books"]
        self.assertEqual(book["baseline"]["reason"], "registry_entry_missing")
        self.assertNotIn("oos_sharpe", book["baseline"])

    def test_without_registry_reader_each_member_reports_missing_reason(self):
        service = PaperRuntimeService(
            store=InMemoryPendingSignalStore([]), identity=self._identity(),
            runtime_manager_client=_FakeRuntimeManagerClient([]),
            telemetry_emitter=_FakeTelemetryEmitter(), poll_interval_seconds=3600,
            lifecycle_outbox_path=self._outbox())
        for day, price in ((1, 100), (2, 110)):
            service._member_virtual_books.observe(
                binding_id="b", envelope_checksum="sha256:env", symbol="2330.TW",
                event_time=f"2024-10-0{day}T05:30:00Z", price=price, open_price=price, source_ref="r",
                members={"m": {"artifact_id": "m", "version": "1", "checksum": "sha256:m",
                               "virtual_only": True, "view": {"direction": "LONG", "strength": 1}}},
                bar_frequency="1d")
        [book] = service.snapshot()["paper_state"]["member_virtual_books"]
        self.assertEqual(book["baseline"]["reason"], "registry_read_unavailable:RuntimeError")
        self.assertEqual(book["baseline_comparison"]["status"], "no_approved_baseline")


if __name__ == "__main__":
    unittest.main()


def _fill_rate_runtime_scenario(tmp_path, monkeypatch):
    """Real signal consumer/runtime/emitter -> durable telemetry projection."""
    from services.execution.lean_runtime import paper_runtime, signal_consumer
    from services.execution.lean_runtime.signal_producer import build_decision_signals
    from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

    class QuarterClock(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = cls(2026, 11, 12, 4, 10, tzinfo=timezone.utc)
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

    # Freeze both execution event time and signal admission time. The HTTP
    # test must continue proving Q4 after the wall clock enters a new quarter.
    monkeypatch.setattr(paper_runtime, "datetime", QuarterClock)
    monkeypatch.setattr(signal_consumer, "datetime", QuarterClock)
    binding_id = str(uuid.uuid4())
    runtime_id = "return-runtime-0"
    binding = {
        "binding_id": binding_id, "runtime_id": runtime_id,
        "capital_pool_id": "pool-fill-rate", "artifact_id": "artifact-fill-rate",
        "artifact_version": "1", "plan_id": "plan-fill-rate",
        "persona_capital_binding_id": "pcb-fill-rate", "status": "active",
        "deployment_mode": "paper", "execution_mode": "paper",
    }
    monkeypatch.setenv("PANTHEON_PERFORMANCE_STATE_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("PANTHEON_LIFECYCLE_OUTBOX_PATH", str(tmp_path / "outbox.json"))
    projection_path = str(tmp_path / "projection.json")
    events = []

    class Emitter(RuntimeTelemetryEmitter):
        def emit_payload(self, payload):
            events.append(payload)
            RuntimeSummaryProjectionStore(path=projection_path).project_event(payload)
            return True

    identity = RuntimeIdentity.from_env({
        "PANTHEON_RUNTIME_ROLE": "paper", "PANTHEON_RUNTIME_MODE": "paper",
        "PANTHEON_RUNTIME_ID": runtime_id, "PANTHEON_WORKSPACE_REF": "w",
        "PANTHEON_AUTH_PROFILE_REF": "p", "PANTHEON_PERSONA_ID": "fill-persona",
        "PANTHEON_SESSION_ID": "s", "PANTHEON_TRACE_ID": str(uuid.uuid4()),
        "PANTHEON_REQUEST_ID": "r", "PANTHEON_TENANT_ID": "pantheon-dev",
    })
    queue = InMemoryPendingSignalStore()

    def service():
        return PaperRuntimeService(
            store=queue, identity=identity,
            runtime_manager_client=_FakeRuntimeManagerClient([binding]),
            telemetry_emitter=Emitter(identity, _FakeBindingResolver(binding)),
            poll_interval_seconds=3600,
        )

    def run(runtime, suffix, quantity, action="BUY"):
        now = QuarterClock.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        [signal] = build_decision_signals({
            "decision_id": f"decision-{suffix}", "signal_id": f"signal-{suffix}",
            "strategy_id": "strategy-fill-rate", "timestamp": now,
            "tenant_id": "pantheon-dev", "environment": "paper", "symbol": "2330.TW",
            "action": action, "direction": "LONG", "quantity": quantity,
            "quantity_type": "SHARES", "run_id": f"run-{suffix}", "order_type": "MARKET",
            "metadata": {"market_data": {"close": 100.0, "event_time": now,
                                         "source_ref": "local-test-owner://quote"}},
        }, binding_id=binding_id, runtime_id=runtime_id)
        queue.enqueue(signal)
        runtime.drain_once()
        runtime._consumer.flush_rebalance(signal["run_id"], runtime._algo)

    monkeypatch.setattr(PaperExecutionAlgorithm, "_post_broker_paper_order", staticmethod(
        lambda url, payload: {"order_id": "partial-order", "fill_price": 100.0, "fill_qty": 4, "side": "buy"}
    ))
    first = service()
    run(first, "partial", 10)
    partial = RuntimeSummaryProjectionStore(path=projection_path).get(runtime_id)
    restarted = service()
    assert restarted._processed_signal_count == 0
    assert restarted._algo.performance_ledger()["fill_count"] == 1

    def reject(url, payload):
        raise RuntimeError("test broker rejection")

    monkeypatch.setattr(PaperExecutionAlgorithm, "_post_broker_paper_order", staticmethod(reject))
    run(restarted, "reject", 6)
    run(restarted, "noop", 0, "HOLD")
    # Duplicated delivery and projection restarts must not multiply quantities.
    for event in events:
        RuntimeSummaryProjectionStore(path=projection_path).project_event(event)
    summary = RuntimeSummaryProjectionStore(path=projection_path).get(runtime_id)
    return summary, partial, events, restarted


def test_paper_order_telemetry_keeps_original_quantity_and_identity(tmp_path, monkeypatch):
    from dataclasses import replace
    from jsonschema import Draft7Validator
    from services.execution.lean_runtime.test_paper_submission_no_trade_status import produce_case
    from services.telemetry.ingest_svc import TelemetryIngestService

    [order], [payload], _, service = produce_case("cash_close", tmp_path / "paper", monkeypatch)
    assert payload["quantity"] == order.quantity == 0
    assert payload["event_id"] == order.event_id
    for key in ("decision_id", "signal_id", "journey_id"):
        assert payload[key] == payload["metadata"][key]
    schema = json.loads((Path(__file__).resolve().parents[2] / "telemetry/telemetry_event.schema.json").read_text())
    Draft7Validator(schema).validate(payload)
    ingest = TelemetryIngestService(schema=schema, storage_dir=str(tmp_path),
                                    event_reader=lambda eid, **_: payload if eid == order.event_id else None)
    assert ingest.get_accepted_event(order.event_id, tenant_id=payload["tenant_id"]) == payload

    # Zero fill and a different request must not mask the raw order quantity.
    captured = []
    monkeypatch.setattr(service._telemetry, "emit_payload", lambda p: captured.append(p) or True)
    service._on_order_event(replace(order, event_id="50000000-0000-4000-8000-000000000002",
                                    quantity=7.5, metadata={**order.metadata, "requested_quantity": 21}))
    [second] = captured
    assert second["quantity"] == 7.5
    assert second["metrics"]["fill_quantity"] == 0
    assert second["metrics"]["requested_quantity"] == 21


def test_fill_rate_runtime_partial_fill_rejection_noop_and_restart(tmp_path, monkeypatch):
    summary, partial, events, runtime = _fill_rate_runtime_scenario(tmp_path, monkeypatch)
    assert partial["fill_rate"] == 0.4
    assert summary["fill_rate"] == 0.25
    details = summary["fill_rate_details"]
    assert details["numerator"] == 4.0 and details["denominator"] == 16.0
    assert details["window"]["timezone"] == "UTC"
    rejection = next(e for e in events if e["event_type"] == "order_rejection")
    noop = next(e for e in events if e["event_type"] == "paper_order_simulated")
    assert "test broker rejection" in rejection["metadata"]["execution_error_message"]
    assert noop["metadata"]["noop_reason"]
    assert "fill_rate" not in runtime._performance_snapshot_metrics()
    assert all("fill_rate" not in e["metrics"] for e in events)


def test_set_holdings_records_native_order_quantity_not_percent():
    events = []
    algo = PaperExecutionAlgorithm(event_sink=events.append)
    algo.SetCurrentSignalContext({"requested_quantity": 0.1, "quantity_type": "PERCENT_PORTFOLIO"})
    algo.SetHoldings("TEST.US", 0.1)
    assert events[0].quantity == 100.0
    assert events[0].metadata["requested_quantity"] == 100.0


class TestPaperSizingBoundRiskPolicySubmissionRecheck(unittest.TestCase):
    """PAPER-SIZING-BOUND-RISK-POLICY-20261121 AC2 & AC3: submission re-evaluation, resize, no-trade, rejection, retry & exits.

    Note: On hosted dev, pool-persona-paper-039ad01f8bcd2b4aa466 carries the observed historical inline v1.0
    policy rp-pool-persona-paper-039ad01f8bcd2b4aa466 with requested_risk_profile='low' and unresolved owner
    profile-mapping approval (PAPER-RISK-POLICY-PROVENANCE-20261121 / PAPER-RISK-POLICY-BINDING-20261121).
    `_make_2317_algo` injects a synthetic local test fixture approval reader (`with_synthetic_approval=True`)
    to test post-approval submission re-evaluation mechanics, while `with_synthetic_approval=False` verifies
    fail-closed rejection of unapproved opening orders on the observed hosted inline state.
    """

    TJ_2317_DECISION_ID = "dec-rb-a2cb762c5aeb42ebbcf8f2e6894a1bc4-7ed048e23fd14b14546cfb09"

    def _observed_historical_inline_v1_policy_dict(self, **overrides):
        base = {
            "risk_policy_id": "rp-pool-persona-paper-039ad01f8bcd2b4aa466",
            "version": "1.0",
            "status": "active",
            "allowed_stages": ["paper"],
            "allowed_asset_classes": ["equity", "future"],
            "gross_limit": 2.0,
            "net_limit": 2.0,
            "max_leverage": 2.0,
        }
        base.update(overrides)
        return base

    def _make_2317_algo(self, events, *, policy_dict=None, initial_cash=100_000.0, with_synthetic_approval=True):
        from services.capital.risk_policy import capital_pool_approval_digest, risk_policy_digest
        from services.governance.test_approval_authority import (
            SnapshotApprovalReader,
            approval_snapshot,
        )

        pol = self._observed_historical_inline_v1_policy_dict(**(policy_dict or {}))
        pool_id = "pool-persona-paper-039ad01f8bcd2b4aa466"
        pool_record = {
            "pool_id": pool_id,
            "tenant_id": "tenant-dev",
            "owner_id": "tenant-dev",
            "owner_type": "org",
            "currency": "TWD",
            "budget": initial_cash,
            "single_runtime_enforced": True,
            "metadata": {
                "tenant_id": "tenant-dev",
                "requested_risk_profile": "low",
                **(
                    {"profile_mapping_approval_id": "apv-synthetic-fixture-2317"}
                    if with_synthetic_approval
                    else {}
                ),
                "risk_policy": pol,
            },
        }

        class _SyntheticFixtureApprovalReader:
            def get(self, decision_id: str, **_kwargs):
                if not with_synthetic_approval:
                    return None
                cur_pol = pool_record["metadata"]["risk_policy"]
                pool_record["approval_digest"] = capital_pool_approval_digest(pool_record)
                snap = approval_snapshot(
                    decision_id=decision_id,
                    tenant_id="tenant-dev",
                    target_type="capital_pool_activation",
                    target_id=pool_id,
                    target_version=pool_record["approval_digest"],
                    owner_user_id="proposer-1",
                    risk_level="low",
                    metadata={
                        "subject": {
                            "pool_id": pool_id,
                            "risk_direction": "increase",
                            "risk_policy_id": str(cur_pol["risk_policy_id"]),
                            "risk_policy_version": str(cur_pol["version"]),
                            "risk_policy_digest": risk_policy_digest(cur_pol),
                            "requested_risk": "low",
                        },
                        "approvals": [
                            {"actor_id": "reviewer-1", "actor_role": "governance_reviewer"},
                            {"actor_id": "reviewer-2", "actor_role": "governance_reviewer"},
                        ],
                    },
                )
                return SnapshotApprovalReader(snap).get(decision_id)

        from services.capital import risk_policy as _rp_mod
        reader_inst = _SyntheticFixtureApprovalReader()
        self.addCleanup(
            setattr,
            _rp_mod,
            "configured_capital_owner_approval_reader",
            _rp_mod.configured_capital_owner_approval_reader,
        )
        _rp_mod.configured_capital_owner_approval_reader = lambda *a, **kw: reader_inst
        return PaperExecutionAlgorithm(
            initial_cash=initial_cash,
            event_sink=events.append,
            capital_pool_id=pool_id,
            capital_pool_reader=lambda _pid: {
                **pool_record,
                "approval_digest": capital_pool_approval_digest(pool_record),
            },
            in_process_broker=True,
        ), pool_record

    def _set_2317_signal_context(self, algo, price=221.0, **extra):
        ctx = {
            "decision_id": self.TJ_2317_DECISION_ID,
            "instrument_id": "eq:2317",
            "kind": "cash_share",
            "underlying": "2317",
            "market_price": float(price),
            "market_price_as_of": "2026-11-19T01:00:00Z",
            "market_price_source": "source-ingest://snapshots/2317",
            "expression_decision": {
                "decision_id": self.TJ_2317_DECISION_ID,
                "instrument_id": "eq:2317",
                "side": "buy",
                "units": 451,
                "reason_code": "long_cash",
                "strength": 0.91324200913242,
                "target_notional": 182648.401826484,
            },
            "pre_trade_sizing": {
                "risk_policy_id": "rp-pool-persona-paper-039ad01f8bcd2b4aa466",
                "risk_policy_version": "1.0",
                "dated_price": 221.0,
                "capital": 100000.0,
                "target_notional": 182648.401826,
                "permitted_units": 451,
                "binding_limit": "available_cash_after_fees",
                "fee_inclusive_required_cash": 99813.031175,
                "remaining_cash": 186.968825,
                "after_trade_concentration": 0.998128,
            },
        }
        ctx.update(extra)
        algo.SetCurrentSignalContext(ctx)

    def test_observed_unapproved_inline_v1_pool_fails_closed_for_opening_orders(self):
        events = []
        algo, _ = self._make_2317_algo(events, with_synthetic_approval=False)
        self._set_2317_signal_context(algo, price=221.0)
        with patch.object(PaperExecutionAlgorithm, "_post_broker_paper_order") as mock_broker:
            algo.SubmitTaiwanBrokerOrder(
                "2317.TW",
                signal_id="sig-2317-unapproved-profile-mapping",
                side="buy",
                quantity=451,
                quantity_type="SHARES",
                action="BUY",
            )
            mock_broker.assert_not_called()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, "order_rejection")
        self.assertFalse(events[0].submitted_to_broker)
        self.assertEqual(events[0].metadata["reason"], "risk_policy_unavailable")

    def test_baseline_451_share_2317_fills_and_retry_is_idempotent(self):
        events = []
        algo, _ = self._make_2317_algo(events)
        self._set_2317_signal_context(algo, price=221.0)
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-2317-baseline",
            side="buy",
            quantity=451,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(len(events), 1)
        fill = events[0]
        self.assertEqual(fill.event_type, "paper_fill_simulated")
        self.assertEqual(fill.metadata["fill_quantity"], 451.0)
        self.assertAlmostEqual(fill.metadata["cash_after"], 186.968825, places=5)
        ev = fill.metadata["submission_sizing_evidence"]
        self.assertEqual(ev["permitted_units"], 451)
        self.assertEqual(ev["binding_limit"], "available_cash_after_fees")
        self.assertAlmostEqual(ev["fee_inclusive_required_cash"], 99813.031175, places=5)
        self.assertAlmostEqual(ev["remaining_cash"], 186.968825, places=5)
        self.assertAlmostEqual(ev["after_trade_concentration"], 0.998128, places=5)
        self.assertNotIn("constraint_unit_caps", ev)
        self.assertLessEqual(
            len(json.dumps(ev, sort_keys=True, separators=(",", ":")).encode("utf-8")),
            PaperExecutionAlgorithm.SUBMISSION_SIZING_EVIDENCE_MAX_BYTES,
        )

        # Retry with the same signal_id must not create a duplicate reservation or fill
        res_retry = algo.reserve_order(
            "sig-2317-baseline",
            symbol="2317.TW",
            side="buy",
            quantity=451,
            price=221.0,
        )
        self.assertTrue(res_retry["duplicate_retry"])
        self.assertFalse(res_retry["reserved"])
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-2317-baseline",
            side="buy",
            quantity=451,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(len(events), 2)
        dup_ev = events[1]
        self.assertEqual(dup_ev.event_type, "paper_order_simulated")
        self.assertFalse(dup_ev.submitted_to_broker)
        self.assertTrue(dup_ev.metadata["duplicate_retry"])
        self.assertEqual(algo.performance_ledger()["fill_count"], 1)
        self.assertEqual(algo._holding("2317.TW").Quantity, 451.0)

    def test_submission_resizes_on_changed_price_changed_policy_holdings_and_competing_reservation(self):
        # 1. Changed price at submission (D+1 open rose from 221.0 to 225.0 -> 451 resizes to 443)
        events = []
        algo, _ = self._make_2317_algo(events)
        self._set_2317_signal_context(algo, price=225.0)
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-2317-price-up",
            side="buy",
            quantity=451,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "paper_fill_simulated")
        self.assertTrue(events[-1].metadata["resized_at_submission"])
        self.assertEqual(events[-1].metadata["original_quantity"], 451.0)
        self.assertEqual(events[-1].metadata["fill_quantity"], 443.0)
        self.assertEqual(events[-1].metadata["binding_limit"], "available_cash_after_fees")

        # 2. Changed policy at submission (tightened to v1.1 with fixture max_single_name_weight=0.25 -> 451 resizes to 113)
        events_pol = []
        algo_pol, pool_pol = self._make_2317_algo(events_pol)
        pool_pol["metadata"]["risk_policy"] = self._observed_historical_inline_v1_policy_dict(
            version="1.1",
            max_single_name_weight=0.25,
        )
        self._set_2317_signal_context(algo_pol, price=221.0)
        algo_pol.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-2317-policy-tightened",
            side="buy",
            quantity=451,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events_pol[-1].event_type, "paper_fill_simulated")
        self.assertTrue(events_pol[-1].metadata["resized_at_submission"])
        self.assertEqual(events_pol[-1].metadata["fill_quantity"], 113.0)
        self.assertEqual(events_pol[-1].metadata["risk_policy_version"], "1.1")
        self.assertEqual(events_pol[-1].metadata["binding_limit"], "max_single_name_weight")
        self.assertLessEqual(
            events_pol[-1].metadata["submission_sizing_evidence"]["after_trade_concentration"],
            0.25,
        )

        # 3. Competing order reservation at submission (reserves 40 shares of 2330 @ 1000 = 40,057 cash -> 2317 resizes to 270 shares)
        events_res = []
        algo_res, _ = self._make_2317_algo(events_res)
        r1 = algo_res.reserve_order(
            "res-competing-2330",
            symbol="2330.TW",
            side="buy",
            quantity=40,
            price=1000.0,
        )
        self.assertTrue(r1["reserved"])
        self.assertFalse(r1["duplicate_retry"])
        # Idempotent retry of the same reservation must not double-count reserved cash
        r1_retry = algo_res.reserve_order(
            "res-competing-2330",
            symbol="2330.TW",
            side="buy",
            quantity=40,
            price=1000.0,
        )
        self.assertTrue(r1_retry["idempotent_reservation"])
        self.assertEqual(len(algo_res.active_order_reservations()), 1)

        self._set_2317_signal_context(algo_res, price=221.0)
        algo_res.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-2317-with-competing-res",
            side="buy",
            quantity=451,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events_res[-1].event_type, "paper_fill_simulated")
        self.assertTrue(events_res[-1].metadata["resized_at_submission"])
        self.assertEqual(events_res[-1].metadata["fill_quantity"], 270.0)
        self.assertEqual(events_res[-1].metadata["binding_limit"], "competing_reservation")
        self.assertEqual(
            events_res[-1].metadata["submission_sizing_evidence"]["reservations_applied"],
            1,
        )

        # 4. Changed holdings at submission: holdings already reached target -> clean no-trade without broker call
        events_hold = []
        algo_hold, _ = self._make_2317_algo(events_hold)
        self._set_2317_signal_context(algo_hold, price=221.0, target_notional=50000.0)
        # First order fills 226 shares (~49,946 TWD)
        algo_hold.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-2317-first-fill",
            side="buy",
            quantity=226,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events_hold[-1].event_type, "paper_fill_simulated")
        # Second competing order targeting 40,000 TWD when 49,946 TWD is already held -> no_trade_at_submission
        self._set_2317_signal_context(algo_hold, price=221.0, target_notional=40000.0)
        with patch.object(PaperExecutionAlgorithm, "_post_broker_paper_order") as mock_broker:
            algo_hold.SubmitTaiwanBrokerOrder(
                "2317.TW",
                signal_id="sig-2317-already-satisfied",
                side="buy",
                quantity=180,
                quantity_type="SHARES",
                action="BUY",
            )
            mock_broker.assert_not_called()
        self.assertEqual(events_hold[-1].event_type, "paper_order_simulated")
        self.assertFalse(events_hold[-1].submitted_to_broker)
        self.assertTrue(events_hold[-1].metadata["no_trade_at_submission"])
        self.assertEqual(events_hold[-1].metadata["reason_code"], "already_at_target")

    def test_reached_buy_target_wins_over_exhausted_single_name_cap(self):
        events = []
        algo, _ = self._make_2317_algo(events, policy_dict={"max_single_name_weight": .1})
        algo.resolve_starting_cash()
        algo._holding("2317.TW").Quantity = 45.0
        algo._cash = 100309.1246875 - 45 * 225
        self._set_2317_signal_context(algo, price=225, target_notional=10000)
        # The signal's own reservation must be released, not counted as another
        # position, and an idempotent retry must not submit another order.
        algo.reserve_order("sig-at-target", symbol="2317.TW", side="buy", quantity=45, price=225)
        with patch.object(PaperExecutionAlgorithm, "_post_broker_paper_order") as broker:
            for _ in range(2):
                algo.SubmitTaiwanBrokerOrder(
                    "2317.TW", signal_id="sig-at-target", side="buy", quantity=45,
                    quantity_type="SHARES", action="BUY",
                )
            broker.assert_not_called()
        self.assertEqual(len(events), 2)
        self.assertTrue(events[1].metadata["duplicate_retry"])
        self.assertTrue(all(e.event_type == "paper_order_simulated" for e in events))
        event = events[0]
        self.assertEqual(event.event_type, "paper_order_simulated")
        self.assertEqual(event.broker_submission_status, "no_trade_at_submission")
        self.assertEqual(event.metadata["reason_code"], "already_at_target")
        self.assertEqual(event.metadata["permitted_units"], 0)
        self.assertFalse(event.submitted_to_broker)
        self.assertEqual(algo.active_order_reservations(), [])
        self.assertEqual(algo._holding("2317.TW").Quantity, 45.0)
        evidence = event.metadata["no_trade_sizing_evidence"]
        self.assertEqual(evidence["target_notional"], 10000)
        self.assertEqual(evidence["existing_same_direction_exposure"], 10125)
        self.assertAlmostEqual(evidence["existing_same_direction_weight"], .100938, places=6)
        self.assertEqual(evidence["also_zero_caps"], ["max_single_name_weight"])

    def test_below_target_retains_whole_share_rounding_resize_and_rejection(self):
        # At 217.5 the 212.5 remainder cannot buy a share. At 217 it can
        # buy one. A larger target with no single-name room remains rejected.
        cases = (
            (217.5, 10000, .1, "paper_order_simulated", "already_at_target", 45),
            (217, 10000, .1, "paper_fill_simulated", "max_single_name_weight", 46),
            (225, 20000, .1, "order_rejection", "single_name_limit", 45),
            (217.5, 10000, .09, "order_rejection", "single_name_limit", 45),
        )
        for price, target, limit, event_type, reason, expected_holding in cases:
            with self.subTest(price=price, target=target, limit=limit):
                events = []
                algo, _ = self._make_2317_algo(events, policy_dict={"max_single_name_weight": limit})
                algo.resolve_starting_cash()
                algo._holding("2317.TW").Quantity = 45.0
                algo._cash = 100309.1246875 - 45 * price
                self._set_2317_signal_context(algo, price=price, target_notional=target)
                algo.SubmitTaiwanBrokerOrder(
                    "2317.TW", signal_id="sig-below-target", side="buy", quantity=45,
                    quantity_type="SHARES", action="BUY",
                )
                self.assertEqual(events[-1].event_type, event_type)
                key = "reason" if event_type == "order_rejection" else "binding_limit"
                self.assertEqual(events[-1].metadata[key], reason)
                self.assertEqual(algo._holding("2317.TW").Quantity, expected_holding)

    def test_reached_target_sizing_reports_all_zero_caps_including_margin(self):
        from services.capital.risk_policy import RiskPolicy

        algo, _ = self._make_2317_algo([])
        for kind in ("cash_share", "stock_future"):
            for side in ("buy", "sell"):
                for pyramiding in (False, True):
                    with self.subTest(kind=kind, side=side, pyramiding=pyramiding):
                        self._set_2317_signal_context(
                            algo, target_notional=10000, allow_pyramiding=pyramiding,
                        )
                        with patch.object(algo, "compute_futures_margin_per_contract", return_value={
                            "initial_margin_per_contract": 1000,
                        }):
                            ev = algo._compute_submission_sizing_evidence(
                                symbol="2317.TW", underlying="2317", instrument_id="eq:2317",
                                kind=kind, side=side, requested_quantity=45, ref_price=225,
                                multiplier=1, contract=None,
                                policy=RiskPolicy.from_mapping(self._observed_historical_inline_v1_policy_dict(
                                    gross_limit=.1, net_limit=.1, max_leverage=.1, max_single_name_weight=.1,
                                )),
                                q_before=45 if side == "buy" else -45,
                                is_opening_or_increasing=True, raw_cash_before=0,
                                effective_cash_before=0, spendable_cash_before=0,
                                cash_reserve_required=0, reserved_cash=0, reserved_margin=0,
                                equity_before=100309.1246875, gross_before=10125,
                                signed_net_before=10125 if side == "buy" else -10125,
                                underlying_before=10125, underlying_same_dir_before=10125,
                                sector_before=10125, sector_limit_mult=.1,
                                margin_reserved_before=100309.1246875, active_reservations_count=0,
                            )
                        self.assertEqual(ev["permitted_units"], 0)
                        self.assertEqual(ev["binding_limit"], "already_at_target" if side == "buy" else "max_sector_exposure")
                        expected = ["max_single_name_weight", "max_sector_exposure", "gross_limit", "net_limit", "max_leverage"]
                        if kind == "stock_future":
                            expected.append("initial_margin")
                        elif side == "buy":
                            expected.append("available_cash_after_fees")
                        self.assertEqual(ev["also_zero_caps"], expected)
                        diagnostic = {k: ev[k] for k in (
                            "target_notional", "existing_same_direction_exposure",
                            "existing_same_direction_weight", "also_zero_caps",
                        )}
                        self.assertLessEqual(len(json.dumps(diagnostic, separators=(",", ":")).encode()), 384)

    def test_risk_reducing_exits_are_preserved_and_resized_or_no_traded_when_holdings_change(self):
        events = []
        algo, _ = self._make_2317_algo(events)
        self._set_2317_signal_context(algo, price=221.0)
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-open-200",
            side="buy",
            quantity=200,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(algo._holding("2317.TW").Quantity, 200.0)

        # Competing close reservation reserves 120 shares of the 200 held shares
        algo.reserve_order(
            "res-close-120",
            symbol="2317.TW",
            side="sell",
            quantity=120,
            price=221.0,
            is_risk_reducing=True,
        )
        # Second close_leg requesting 200 shares resizes down to the 80 unreserved shares
        self._set_2317_signal_context(
            algo,
            price=221.0,
            reason_code="close_leg",
            expression_decision={
                "decision_id": "dec-close-1",
                "instrument_id": "eq:2317",
                "side": "sell",
                "units": 200,
                "reason_code": "close_leg",
            },
        )
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-close-remaining-80",
            side="sell",
            quantity=200,
            quantity_type="SHARES",
            action="SELL",
        )
        self.assertEqual(events[-1].event_type, "paper_fill_simulated")
        self.assertTrue(events[-1].metadata["resized_at_submission"])
        self.assertEqual(events[-1].metadata["fill_quantity"], 80.0)
        self.assertEqual(algo._holding("2317.TW").Quantity, 120.0)

        # Now execute the reserved 120-share close
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="res-close-120",
            side="sell",
            quantity=120,
            quantity_type="SHARES",
            action="SELL",
        )
        self.assertEqual(algo._holding("2317.TW").Quantity, 0.0)
        self.assertEqual(algo.active_order_reservations(), [])

        # A third close_leg arriving after the position is already 0 records a clean no-trade
        with patch.object(PaperExecutionAlgorithm, "_post_broker_paper_order") as mock_broker:
            algo.SubmitTaiwanBrokerOrder(
                "2317.TW",
                signal_id="sig-close-already-flat",
                side="sell",
                quantity=50,
                quantity_type="SHARES",
                action="SELL",
            )
            mock_broker.assert_not_called()
        self.assertEqual(events[-1].event_type, "paper_order_simulated")
        self.assertFalse(events[-1].submitted_to_broker)
        self.assertTrue(events[-1].metadata["no_trade_at_submission"])
        self.assertEqual(events[-1].metadata["reason_code"], "position_already_closed")

    def test_target_notional_rechecks_remaining_target_at_submission_price_for_zero_and_unchanged_holdings(self):
        # 1. Exact review reproduction: zero holdings, target_position_v1 target=10000 consistently in
        # metadata/pre_trade_sizing/expression_decision, pretrade price=221 and units=45, submission price=300
        # must resize from 45 down to 33 shares (notional=9900 <= 10000; required cash=9920; binding=target_notional).
        events = []
        algo, _ = self._make_2317_algo(events)
        self._set_2317_signal_context(
            algo,
            price=300.0,
            policy_kind="target_position_v1",
            target_notional=10000.0,
            expression_decision={
                "decision_id": "dec-target-10k-zero-holdings",
                "policy_kind": "target_position_v1",
                "instrument_id": "eq:2317",
                "side": "buy",
                "units": 45,
                "reason_code": "long_cash",
                "target_notional": 10000.0,
            },
            pre_trade_sizing={
                "risk_policy_id": "rp-pool-persona-paper-039ad01f8bcd2b4aa466",
                "risk_policy_version": "1.0",
                "policy_kind": "target_position_v1",
                "dated_price": 221.0,
                "capital": 100000.0,
                "target_notional": 10000.0,
                "existing_underlying_exposure": 0.0,
                "permitted_units": 45,
                "binding_limit": "target_notional",
                "fee_inclusive_required_cash": 9965.0,
                "remaining_cash": 90035.0,
                "after_trade_concentration": 0.09947,
            },
        )
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-target-10k-price-300",
            side="buy",
            quantity=45,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "paper_fill_simulated")
        self.assertTrue(events[-1].metadata["resized_at_submission"])
        self.assertEqual(events[-1].metadata["original_quantity"], 45.0)
        self.assertEqual(events[-1].metadata["fill_quantity"], 33.0)
        self.assertEqual(events[-1].metadata["binding_limit"], "target_notional")
        ev_zero = events[-1].metadata["submission_sizing_evidence"]
        self.assertEqual(ev_zero["requested_units"], 45)
        self.assertEqual(ev_zero["permitted_units"], 33)
        self.assertEqual(ev_zero["binding_limit"], "target_notional")
        self.assertAlmostEqual(ev_zero["fee_inclusive_required_cash"], 9914.1075, places=5)

        # 2. Unchanged non-zero share holdings (20 shares held at pretrade price=221 -> 4420 existing exposure;
        # pretrade delta=5580 -> 25 shares). At submission price=300, the unchanged 20 shares are worth 6000,
        # leaving 4000 remaining target -> resizes 25 down to 13 shares (total 33 shares * 300 = 9900 <= 10000).
        events_unchanged = []
        algo_unchanged, _ = self._make_2317_algo(events_unchanged)
        self._set_2317_signal_context(algo_unchanged, price=221.0, target_notional=10000.0)
        algo_unchanged.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-seed-20-shares",
            side="buy",
            quantity=20,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(algo_unchanged._holding("2317.TW").Quantity, 20.0)

        self._set_2317_signal_context(
            algo_unchanged,
            price=300.0,
            policy_kind="target_position_v1",
            target_notional=10000.0,
            expression_decision={
                "decision_id": "dec-target-10k-unchanged-20",
                "policy_kind": "target_position_v1",
                "instrument_id": "eq:2317",
                "side": "buy",
                "units": 25,
                "reason_code": "long_cash",
                "target_notional": 10000.0,
            },
            pre_trade_sizing={
                "risk_policy_id": "rp-pool-persona-paper-039ad01f8bcd2b4aa466",
                "risk_policy_version": "1.0",
                "policy_kind": "target_position_v1",
                "dated_price": 221.0,
                "capital": 100000.0,
                "target_notional": 10000.0,
                "existing_underlying_exposure": 6000.0,
                "permitted_units": 25,
                "binding_limit": "target_notional",
                "fee_inclusive_required_cash": 5545.0,
                "remaining_cash": 90015.0,
                "after_trade_concentration": 0.09945,
            },
        )
        algo_unchanged.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-target-10k-unchanged-holdings-price-300",
            side="buy",
            quantity=25,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events_unchanged[-1].event_type, "paper_fill_simulated")
        self.assertTrue(events_unchanged[-1].metadata["resized_at_submission"])
        self.assertEqual(events_unchanged[-1].metadata["fill_quantity"], 13.0)
        self.assertEqual(algo_unchanged._holding("2317.TW").Quantity, 33.0)

    def test_partial_risk_reducing_exits_succeed_when_existing_exposure_exceeds_tightened_limits(self):
        # Exact review reproduction: buy 200 shares at 221 (~44,200 TWD, concentration ~0.4423),
        # tighten approved synthetic policy v1.1 max_single_name_weight=0.25, then close_leg sell 20:
        # partial reducing exit must succeed and reduce holdings from 200 to 180.
        events = []
        algo, pool_rec = self._make_2317_algo(events)
        self._set_2317_signal_context(algo, price=221.0)
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-buy-200-before-tighten",
            side="buy",
            quantity=200,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(algo._holding("2317.TW").Quantity, 200.0)

        tightened_cases = (
            ("single_name", {"version": "1.1", "max_single_name_weight": 0.25}, 180.0, "single_name_limit"),
            ("gross", {"version": "1.2", "gross_limit": 0.25}, 160.0, "gross_limit"),
            ("net", {"version": "1.3", "net_limit": 0.25}, 140.0, "net_limit"),
            ("leverage", {"version": "1.4", "max_leverage": 0.25}, 120.0, "leverage_limit"),
        )
        for label, pol_overrides, expected_qty_after, expected_buy_reject_reason in tightened_cases:
            with self.subTest(limit=label):
                pool_rec["metadata"]["risk_policy"] = self._observed_historical_inline_v1_policy_dict(**pol_overrides)
                # Exposure-increasing buy while over the tightened limit must be rejected (with zero permitted)
                self._set_2317_signal_context(algo, price=221.0, recheck_sizing_at_submission=False)
                algo.SubmitTaiwanBrokerOrder(
                    "2317.TW",
                    signal_id=f"sig-inc-blocked-{label}",
                    side="buy",
                    quantity=10,
                    quantity_type="SHARES",
                    action="BUY",
                )
                self.assertEqual(events[-1].event_type, "order_rejection")
                self.assertEqual(events[-1].metadata["reason"], expected_buy_reject_reason)

                # Reversal attempt (selling 350 against <=200 held -> flips sign to <=-150 shares, >0.25 limit)
                # must NOT be treated as a reducing exit even when |q_after| < |q_before|
                rev_gate = algo.EvaluateOrderRiskGate(
                    symbol="2317.TW",
                    side="sell",
                    quantity=350,
                    price=221.0,
                    instrument_id="eq:2317",
                    kind="cash_share",
                )
                self.assertFalse(rev_gate["accepted"])
                self.assertEqual(rev_gate["reason"], expected_buy_reject_reason)

                # Partial risk-reducing close_leg sell 20 must succeed and reduce holdings by 20
                self._set_2317_signal_context(
                    algo,
                    price=221.0,
                    reason_code="close_leg",
                    expression_decision={
                        "decision_id": f"dec-partial-close-{label}",
                        "instrument_id": "eq:2317",
                        "side": "sell",
                        "units": 20,
                        "reason_code": "close_leg",
                    },
                )
                algo.SubmitTaiwanBrokerOrder(
                    "2317.TW",
                    signal_id=f"sig-partial-close-20-{label}",
                    side="sell",
                    quantity=20,
                    quantity_type="SHARES",
                    action="SELL",
                )
                self.assertEqual(events[-1].event_type, "paper_fill_simulated")
                self.assertEqual(events[-1].metadata["fill_quantity"], 20.0)
                self.assertEqual(algo._holding("2317.TW").Quantity, expected_qty_after)
                self.assertTrue(algo._last_risk_gate_result.get("risk_reducing_exit_preserved"))

        # Unrelated safety checks (e.g. asset_class_not_allowed) must NEVER be bypassed on a close_leg exit
        pool_rec["metadata"]["risk_policy"] = self._observed_historical_inline_v1_policy_dict(
            version="1.5",
            max_single_name_weight=0.25,
            allowed_asset_classes=["future"],
        )
        self._set_2317_signal_context(
            algo,
            price=221.0,
            reason_code="close_leg",
            expression_decision={
                "decision_id": "dec-close-blocked-by-asset-class",
                "instrument_id": "eq:2317",
                "side": "sell",
                "units": 20,
                "reason_code": "close_leg",
            },
        )
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-close-blocked-by-asset-class",
            side="sell",
            quantity=20,
            quantity_type="SHARES",
            action="SELL",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata["reason"], "asset_class_not_allowed")
        self.assertEqual(algo._holding("2317.TW").Quantity, 120.0)

    def test_reservation_cleanup_on_all_definitive_rejections_and_reconciliation_for_uncertain_broker_outcomes(self):
        events = []
        algo, _ = self._make_2317_algo(events)
        self._set_2317_signal_context(algo, price=221.0)

        # 1. Exact review reproduction: reserve_order(signal_id, 10 shares at 221) -> 2213.14925 reserved cash,
        # then submit same signal with quantity_type="INVALID" -> pre-broker order_rejection must release reservation.
        res_qtype = algo.reserve_order(
            "sig-prebroker-bad-qtype",
            symbol="2317.TW",
            side="buy",
            quantity=10,
            price=221.0,
        )
        self.assertAlmostEqual(res_qtype["cash_reserved"], 2213.14925, places=5)
        self.assertEqual(len(algo.active_order_reservations()), 1)

        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-prebroker-bad-qtype",
            side="buy",
            quantity=10,
            quantity_type="INVALID",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertFalse(events[-1].submitted_to_broker)
        self.assertEqual(events[-1].broker_submission_status, "tw_unsupported_quantity_type")
        self.assertTrue(events[-1].metadata["reservation_released"])
        self.assertEqual(algo.active_order_reservations(), [])

        # Also verify invalid order input (negative quantity) releases reservation
        algo.reserve_order(
            "sig-prebroker-bad-qty",
            symbol="2317.TW",
            side="buy",
            quantity=10,
            price=221.0,
        )
        self.assertEqual(len(algo.active_order_reservations()), 1)
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-prebroker-bad-qty",
            side="buy",
            quantity=-5,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertFalse(events[-1].submitted_to_broker)
        self.assertEqual(events[-1].broker_submission_status, "tw_invalid_order_input")
        self.assertEqual(algo.active_order_reservations(), [])

        # Also verify sell_without_holdings releases reservation
        algo.reserve_order(
            "sig-prebroker-no-holdings",
            symbol="2317.TW",
            side="sell",
            quantity=10,
            price=221.0,
            is_risk_reducing=True,
        )
        self.assertEqual(len(algo.active_order_reservations()), 1)
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-prebroker-no-holdings",
            side="sell",
            quantity=10,
            quantity_type="SHARES",
            action="SELL",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].broker_submission_status, "sell_without_holdings")
        self.assertEqual(algo.active_order_reservations(), [])

        # Also verify definitive broker rejection (HTTP 403) releases reservation
        algo.reserve_order(
            "sig-broker-definitive-403",
            symbol="2317.TW",
            side="buy",
            quantity=10,
            price=221.0,
        )
        self.assertEqual(len(algo.active_order_reservations()), 1)
        with patch.object(
            PaperExecutionAlgorithm,
            "_post_broker_paper_order",
            staticmethod(lambda url, payload: (_ for _ in ()).throw(RuntimeError("broker HTTP 403: forbidden"))),
        ):
            algo.SubmitTaiwanBrokerOrder(
                "2317.TW",
                signal_id="sig-broker-definitive-403",
                side="buy",
                quantity=10,
                quantity_type="SHARES",
                action="BUY",
            )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata["broker_outcome"], "definitive_rejection")
        self.assertTrue(events[-1].metadata["reservation_released"])
        self.assertEqual(algo.active_order_reservations(), [])

        # After pre-broker rejection, a corrected retry of sig-prebroker-bad-qtype can reserve and fill cleanly
        algo.reserve_order(
            "sig-prebroker-bad-qtype",
            symbol="2317.TW",
            side="buy",
            quantity=10,
            price=221.0,
        )
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-prebroker-bad-qtype",
            side="buy",
            quantity=10,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "paper_fill_simulated")
        self.assertEqual(events[-1].metadata["fill_quantity"], 10.0)
        self.assertEqual(algo.active_order_reservations(), [])

        # 2. Uncertain broker outcome (timeout): reservation stays held and duplicate retry is blocked until reconciled
        algo.reserve_order(
            "sig-broker-uncertain-timeout",
            symbol="2317.TW",
            side="buy",
            quantity=20,
            price=221.0,
        )
        with patch.object(
            PaperExecutionAlgorithm,
            "_post_broker_paper_order",
            staticmethod(lambda url, payload: (_ for _ in ()).throw(TimeoutError("broker HTTP 504 gateway timeout"))),
        ):
            algo.SubmitTaiwanBrokerOrder(
                "2317.TW",
                signal_id="sig-broker-uncertain-timeout",
                side="buy",
                quantity=20,
                quantity_type="SHARES",
                action="BUY",
            )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata["broker_outcome"], "uncertain")
        self.assertTrue(events[-1].metadata["reconciliation_required"])
        self.assertFalse(events[-1].metadata["reservation_released"])
        self.assertEqual(len(algo.active_order_reservations()), 1)

        # Blind retry while uncertain outcome is pending reconciliation must not call broker again
        with patch.object(PaperExecutionAlgorithm, "_post_broker_paper_order") as mock_broker:
            algo.SubmitTaiwanBrokerOrder(
                "2317.TW",
                signal_id="sig-broker-uncertain-timeout",
                side="buy",
                quantity=20,
                quantity_type="SHARES",
                action="BUY",
            )
            mock_broker.assert_not_called()
        self.assertEqual(
            events[-1].broker_submission_status,
            "uncertain_broker_outcome_pending_reconciliation",
        )
        self.assertEqual(len(algo.active_order_reservations()), 1)

        # Reconcile uncertain timeout as rejected -> reservation is released and retry can now succeed
        rec_rej = algo.reconcile_uncertain_broker_order(
            "sig-broker-uncertain-timeout",
            outcome="rejected",
        )
        self.assertEqual(rec_rej["status"], "reconciled_rejected")
        self.assertTrue(rec_rej["reservation_released"])
        self.assertEqual(algo.active_order_reservations(), [])

        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-broker-uncertain-timeout",
            side="buy",
            quantity=20,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "paper_fill_simulated")
        self.assertEqual(algo._holding("2317.TW").Quantity, 30.0)

        # 3. Uncertain broker outcome (malformed fill) reconciled as filled -> books fill, releases reservation,
        # and makes subsequent retry idempotent.
        algo.reserve_order(
            "sig-broker-uncertain-fill",
            symbol="2317.TW",
            side="buy",
            quantity=15,
            price=221.0,
        )
        with patch.object(
            PaperExecutionAlgorithm,
            "_post_broker_paper_order",
            staticmethod(lambda url, payload: {"order_id": "ord-unc-15", "fill_price": 0.0, "fill_qty": 15}),
        ):
            algo.SubmitTaiwanBrokerOrder(
                "2317.TW",
                signal_id="sig-broker-uncertain-fill",
                side="buy",
                quantity=15,
                quantity_type="SHARES",
                action="BUY",
            )
        self.assertEqual(events[-1].broker_submission_status, "tw_invalid_broker_fill")
        self.assertTrue(events[-1].metadata["reconciliation_required"])
        self.assertEqual(len(algo.active_order_reservations()), 1)

        rec_fill = algo.reconcile_uncertain_broker_order(
            "sig-broker-uncertain-fill",
            outcome="filled",
            fill_price=221.0,
            fill_qty=15.0,
            order_id="ord-unc-15",
        )
        self.assertEqual(rec_fill["status"], "filled")
        self.assertTrue(rec_fill["reconciled"])
        self.assertEqual(algo.active_order_reservations(), [])
        self.assertEqual(algo._holding("2317.TW").Quantity, 45.0)

        # Subsequent retry after reconciled fill is idempotently skipped
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-broker-uncertain-fill",
            side="buy",
            quantity=15,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events[-1].broker_submission_status, "duplicate_signal_retry")
        self.assertEqual(algo._holding("2317.TW").Quantity, 45.0)

    def test_transport_level_malformed_json_non_object_and_read_failure_preserve_reservation_and_block_retry(self):
        # Transport-level regression through the real HTTP adapter (_post_broker_paper_order with in_process_broker=False)
        # and mocked urllib.request.urlopen: malformed JSON, non-object JSON, stream read failures, and missing-order
        # responses must preserve the reservation as uncertain_broker_outcome and block a second POST on retry.
        class _FakeResp:
            def __init__(self, body_bytes=None, read_exc=None):
                self._body_bytes = body_bytes
                self._read_exc = read_exc

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self):
                if self._read_exc is not None:
                    raise self._read_exc
                return self._body_bytes

        ambiguous_cases = (
            ("malformed_json", _FakeResp(body_bytes=b"{broken")),
            ("non_object_list", _FakeResp(body_bytes=b'["not","an","object"]')),
            ("non_object_scalar", _FakeResp(body_bytes=b"123")),
            ("read_failure", _FakeResp(read_exc=OSError("socket read interrupted after POST"))),
            ("missing_order_key", _FakeResp(body_bytes=b'{"status":"accepted_without_order"}')),
        )
        for case_name, fake_resp in ambiguous_cases:
            with self.subTest(case=case_name):
                events = []
                algo, _ = self._make_2317_algo(events)
                algo._in_process_broker = False
                self._set_2317_signal_context(algo, price=221.0)
                sig_id = f"sig-http-{case_name}"
                algo.reserve_order(sig_id, symbol="2317.TW", side="buy", quantity=10, price=221.0)
                self.assertEqual(len(algo.active_order_reservations()), 1)

                with patch("urllib.request.urlopen", return_value=fake_resp) as mock_urlopen:
                    algo.SubmitTaiwanBrokerOrder(
                        "2317.TW",
                        signal_id=sig_id,
                        side="buy",
                        quantity=10,
                        quantity_type="SHARES",
                        action="BUY",
                    )
                    self.assertEqual(mock_urlopen.call_count, 1)
                    self.assertEqual(events[-1].event_type, "order_rejection")
                    self.assertEqual(events[-1].metadata["broker_outcome"], "uncertain")
                    self.assertFalse(events[-1].metadata["reservation_released"])
                    self.assertTrue(events[-1].metadata["reconciliation_required"])
                    self.assertEqual(len(algo._uncertain_broker_submissions), 1)
                    self.assertEqual(len(algo.active_order_reservations()), 1)

                    # Repeating the same signal must NOT make a second HTTP POST
                    algo.SubmitTaiwanBrokerOrder(
                        "2317.TW",
                        signal_id=sig_id,
                        side="buy",
                        quantity=10,
                        quantity_type="SHARES",
                        action="BUY",
                    )
                    self.assertEqual(mock_urlopen.call_count, 1)
                    self.assertEqual(
                        events[-1].broker_submission_status,
                        "uncertain_broker_outcome_pending_reconciliation",
                    )
                    self.assertFalse(events[-1].submitted_to_broker)
                    self.assertFalse(events[-1].metadata["reservation_released"])
                    self.assertEqual(len(algo.active_order_reservations()), 1)

    def test_own_reservation_excluded_across_every_submission_resize_recheck_without_context_signal_id(self):
        # 1. Exact Codex2 review reproduction: own reservation for 451 shares @ 221.0 (99813.031175 cash),
        # then SubmitTaiwanBrokerOrder at changed price 225.0 with signal_id="self-resize" and NO signal_id
        # duplicated in _current_signal_metadata. Both the initial and post-resize EvaluateOrderRiskGate calls
        # must exclude "self-resize", fill 443 shares once, release the reservation, and deduplicate retries.
        events = []
        algo, _ = self._make_2317_algo(events)
        self._set_2317_signal_context(algo, price=225.0)
        self.assertNotIn("signal_id", algo._current_signal_metadata)

        own_res = algo.reserve_order(
            "self-resize",
            symbol="2317.TW",
            side="buy",
            quantity=451,
            price=221.0,
        )
        self.assertTrue(own_res["reserved"])
        self.assertAlmostEqual(own_res["cash_reserved"], 99813.031175, places=5)
        self.assertEqual(len(algo.active_order_reservations()), 1)
        self.assertEqual(algo.active_order_reservations(exclude_id="self-resize"), [])

        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="self-resize",
            side="buy",
            quantity=451,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[-1].event_type, "paper_fill_simulated")
        self.assertTrue(events[-1].metadata["resized_at_submission"])
        self.assertEqual(events[-1].metadata["original_quantity"], 451.0)
        self.assertEqual(events[-1].metadata["fill_quantity"], 443.0)
        self.assertEqual(events[-1].metadata["binding_limit"], "available_cash_after_fees")
        self.assertEqual(
            events[-1].metadata["submission_sizing_evidence"]["permitted_units"],
            443,
        )
        self.assertEqual(
            events[-1].metadata["submission_sizing_evidence"]["binding_limit"],
            "available_cash_after_fees",
        )
        self.assertEqual(algo.performance_ledger()["fill_count"], 1)
        self.assertEqual(algo._holding("2317.TW").Quantity, 443.0)
        self.assertEqual(algo.active_order_reservations(), [])

        # Retry deduplication for both reserve_order and SubmitTaiwanBrokerOrder on "self-resize"
        retry_res = algo.reserve_order(
            "self-resize",
            symbol="2317.TW",
            side="buy",
            quantity=451,
            price=221.0,
        )
        self.assertTrue(retry_res["duplicate_retry"])
        self.assertFalse(retry_res["reserved"])
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="self-resize",
            side="buy",
            quantity=451,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(len(events), 2)
        self.assertEqual(events[-1].event_type, "paper_order_simulated")
        self.assertEqual(events[-1].broker_submission_status, "duplicate_signal_retry")
        self.assertFalse(events[-1].submitted_to_broker)
        self.assertEqual(algo.performance_ledger()["fill_count"], 1)
        self.assertEqual(algo._holding("2317.TW").Quantity, 443.0)

        # 2. Own reservation + changed policy at submission (tightened to v1.1 max_single_name_weight=0.25 -> 113 shares)
        # with distinct reservation_id and signal_id, without signal_id or reservation_id in _current_signal_metadata.
        events_pol = []
        algo_pol, pool_pol = self._make_2317_algo(events_pol)
        own_pol_res = algo_pol.reserve_order(
            "res-self-policy",
            signal_id="sig-self-policy",
            symbol="2317.TW",
            side="buy",
            quantity=451,
            price=221.0,
        )
        self.assertTrue(own_pol_res["reserved"])
        self.assertAlmostEqual(own_pol_res["cash_reserved"], 99813.031175, places=5)
        pool_pol["metadata"]["risk_policy"] = self._observed_historical_inline_v1_policy_dict(
            version="1.1",
            max_single_name_weight=0.25,
        )
        self._set_2317_signal_context(algo_pol, price=221.0)
        self.assertNotIn("signal_id", algo_pol._current_signal_metadata)
        algo_pol.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-self-policy",
            side="buy",
            quantity=451,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events_pol[-1].event_type, "paper_fill_simulated")
        self.assertTrue(events_pol[-1].metadata["resized_at_submission"])
        self.assertEqual(events_pol[-1].metadata["fill_quantity"], 113.0)
        self.assertEqual(events_pol[-1].metadata["binding_limit"], "max_single_name_weight")
        self.assertEqual(algo_pol.active_order_reservations(), [])
        # Retrying under either reservation_id or signal_id is deduplicated
        self.assertTrue(
            algo_pol.reserve_order(
                "res-self-policy",
                symbol="2317.TW",
                side="buy",
                quantity=451,
                price=221.0,
            )["duplicate_retry"]
        )
        algo_pol.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="res-self-policy",
            side="buy",
            quantity=451,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events_pol[-1].broker_submission_status, "duplicate_signal_retry")
        self.assertEqual(algo_pol.performance_ledger()["fill_count"], 1)

        # 3. Own reservation + independent competing reservation + changed price (225.0) without signal_id in context:
        # own reservation (99813.031175) is excluded in both risk gate calls while the competing 2330 reservation
        # (40 shares @ 1000 = 40057.0 cash) is retained across both rechecks and stays active after fill.
        events_both = []
        algo_both, _ = self._make_2317_algo(events_both)
        comp_res = algo_both.reserve_order(
            "competing-2330",
            symbol="2330.TW",
            side="buy",
            quantity=40,
            price=1000.0,
        )
        self_res = algo_both.reserve_order(
            "self-with-competing",
            symbol="2317.TW",
            side="buy",
            quantity=451,
            price=221.0,
        )
        self.assertAlmostEqual(comp_res["cash_reserved"], 40057.0, places=5)
        self.assertAlmostEqual(self_res["cash_reserved"], 99813.031175, places=5)
        self.assertEqual(len(algo_both.active_order_reservations()), 2)

        self._set_2317_signal_context(algo_both, price=225.0)
        self.assertNotIn("signal_id", algo_both._current_signal_metadata)
        algo_both.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="self-with-competing",
            side="buy",
            quantity=451,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events_both[-1].event_type, "paper_fill_simulated")
        self.assertTrue(events_both[-1].metadata["resized_at_submission"])
        self.assertEqual(events_both[-1].metadata["fill_quantity"], 266.0)
        self.assertEqual(events_both[-1].metadata["binding_limit"], "competing_reservation")
        self.assertEqual(
            events_both[-1].metadata["submission_sizing_evidence"]["reservations_applied"],
            1,
        )
        remaining_res = algo_both.active_order_reservations()
        self.assertEqual(len(remaining_res), 1)
        self.assertEqual(remaining_res[0]["reservation_id"], "competing-2330")
        self.assertAlmostEqual(remaining_res[0]["cash_reserved"], 40057.0, places=5)

    def test_blueprint_limits_enforced_on_real_hosted_shaped_data_and_reduce_only(self) -> None:
        """RISK-POLICY-BLUEPRINT-LIMITS-ENFORCED-20261124: hosted-shaped regression for sector, turnover, liquidity & reduce-only."""
        from services.execution.lean_runtime.instrument_candidates import clear_market_fact_cache

        clear_market_fact_cache()
        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        root = Path(tmp_dir.name)

        # Write real hosted-shaped tw_industry_classification and 20-day bars through the daily bars store writer
        ind_dir = root / "normalized" / "tw_industry_classification" / "date=2026-11-24"
        ind_dir.mkdir(parents=True)
        with (ind_dir / "ingest-ind.jsonl").open("w", encoding="utf-8") as handle:
            for sym, code_int, code_raw in (("2330", 24, "24"), ("2303", 24, "24"), ("2317", 25, "25")):
                handle.write(
                    json.dumps(
                        {
                            "source_id": "tw_official_industry_classification",
                            "symbol": sym,
                            "metadata": {
                                "normalized_row": {
                                    "symbol": sym,
                                    "industry_code": code_int,
                                    "industry_code_raw": code_raw,
                                    "venue": "TWSE",
                                    "observed_at": "2026-11-24T02:00:00Z",
                                }
                            },
                        }
                    )
                    + "\n"
                )
        write_daily_bars_store(
            root,
            [f"2026-11-{day_idx:02d}" for day_idx in range(1, 21)],
            {"2330": 1_000.0, "2303": 50_000.0, "2317": 10_000.0},
        )

        pool_id = "pool-persona-paper-06d4775a9b6a8f63b311"
        blueprint_policy = {
            "risk_policy_id": "rp-blueprint-explicit-v2",
            "version": "2.0",
            "status": "active",
            "allowed_stages": ["paper"],
            "allowed_asset_classes": ["equity", "future"],
            "gross_limit": 1.6,
            "net_limit": 1.0,
            "max_leverage": 1.6,
            "max_single_name_weight": 0.20,
            "min_cash_reserve_pct": 0.10,
            "max_sector_exposure": {"24": 0.25, "25": 0.25},
            "turnover_limit": 0.45,
            "liquidity_constraints": {
                "min_avg_daily_volume": 500.0,
                "max_order_pct_adv": 0.05,
            },
            "metadata": {"tenant_id": "tenant-dev", "explicit_policy": True},
        }
        pool_record = {
            "pool_id": pool_id,
            "tenant_id": "tenant-dev",
            "status": "active",
            "currency": "TWD",
            "budget": 100_000.0,
            "single_runtime_enforced": True,
            "metadata": {"tenant_id": "tenant-dev", "risk_policy": blueprint_policy, "risk_policy_explicit": True},
        }
        events: list[Any] = []
        algo = PaperExecutionAlgorithm(
            initial_cash=100_000.0,
            event_sink=events.append,
            persona_binding_id="pcb-blueprint-1",
            capital_pool_id=pool_id,
            capital_pool_reader=lambda _pid: pool_record,
            risk_policy=blueprint_policy,
            in_process_broker=True,
        )

        # 1. Buy 95 shares of 2303.TW @ 200 TWD = 19,000 TWD (sector "24" exposure = 19%, turnover = 19%, order_pct_adv = 95/50000 = 0.19%).
        algo.SetCurrentSignalContext(
            {
                "market_price": 200.0,
                "market_price_as_of": "2026-11-24T01:30:00Z",
                "market_price_source": "source-ingest://snapshots/2303",
                "as_of_trading_day": "2026-11-24",
                "normalized_root": str(root),
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2303.TW",
            signal_id="sig-2303-open",
            side="buy",
            quantity=95.0,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "paper_fill_simulated")
        self.assertEqual(events[-1].metadata["fill_quantity"], 95.0)
        # Verify the Capital evaluator recorded passed checks for sector_exposure, turnover, and liquidity
        last_checks = {c["check_name"]: c["status"] for c in algo._last_risk_gate_result["evaluation"]["checks"]}
        self.assertEqual(last_checks.get("sector_exposure"), "passed")
        self.assertEqual(last_checks.get("turnover"), "passed")
        self.assertEqual(last_checks.get("liquidity"), "passed")

        # 2. Sector over the cap is reduced with max_sector_exposure named:
        # Sector "24" has 19,000 TWD used against 25% cap (~24,993 TWD). Requesting 45 shares of 2330.TW @ 200 TWD (9,000 TWD, <= 5% of 1,000 ADV = 50 shares)
        # is reduced to 29 shares (5,800 TWD) so sector "24" stays within 25% post-fee equity, naming binding_limit="max_sector_exposure".
        algo.SetCurrentSignalContext(
            {
                "market_price": 200.0,
                "market_price_as_of": "2026-11-24T01:31:00Z",
                "market_price_source": "source-ingest://snapshots/2330",
                "as_of_trading_day": "2026-11-24",
                "normalized_root": str(root),
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-2330-sector-reduced",
            side="buy",
            quantity=45.0,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "paper_fill_simulated")
        self.assertTrue(events[-1].metadata["resized_at_submission"])
        self.assertEqual(events[-1].metadata["fill_quantity"], 29.0)
        self.assertEqual(events[-1].metadata["resize_reason"], "max_sector_exposure")
        self.assertEqual(events[-1].metadata["binding_limit"], "max_sector_exposure")

        # 3. Sector over the cap with 0 room remaining is refused with max_sector_exposure named:
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-2330-sector-refused",
            side="buy",
            quantity=10.0,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata["reason"], "max_sector_exposure")
        self.assertEqual(events[-1].metadata["binding_limit"], "max_sector_exposure")

        # 4. Illiquid order (> configured 5% share of ADV: 600 shares of 2317.TW vs 10,000 ADV = 6% > 5%, priced at 30 TWD so notional 18,000 <= 20% single-name)
        # is refused with liquidity_order_pct_adv_breach.
        algo.SetCurrentSignalContext(
            {
                "market_price": 30.0,
                "market_price_as_of": "2026-11-24T01:32:00Z",
                "market_price_source": "source-ingest://snapshots/2317",
                "as_of_trading_day": "2026-11-24",
                "normalized_root": str(root),
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-2317-illiquid",
            side="buy",
            quantity=600.0,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata["reason"], "liquidity_order_pct_adv_breach")

        # 5. Turnover breach (24,800 TWD already traded in window; buying 105 shares of 2317.TW @ 200 TWD = 21,000 TWD -> 45,800 / ~100,000 > 0.45 turnover_limit,
        # even when single-name cap is 0.25) is refused with turnover_limit.
        algo.SetRiskPolicy({**blueprint_policy, "max_single_name_weight": 0.25})
        algo.SetCurrentSignalContext(
            {
                "market_price": 200.0,
                "market_price_as_of": "2026-11-24T01:33:00Z",
                "market_price_source": "source-ingest://snapshots/2317",
                "as_of_trading_day": "2026-11-24",
                "normalized_root": str(root),
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2317.TW",
            signal_id="sig-2317-turnover-breach",
            side="buy",
            quantity=105.0,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata["reason"], "turnover_limit")

        # 6. Missing fact on order increase fails closed naming the missing fact with Capital evaluator message.
        algo.SetCurrentSignalContext(
            {
                "market_price": 200.0,
                "market_price_as_of": "2026-11-24T01:34:00Z",
                "market_price_source": "source-ingest://snapshots/9999",
                "as_of_trading_day": "2026-11-24",
                "normalized_root": str(root),
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "9999.TW",
            signal_id="sig-9999-missing-facts",
            side="buy",
            quantity=10.0,
            quantity_type="SHARES",
            action="BUY",
        )
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata["reason"], "sector_exposures_unavailable")
        self.assertEqual(
            events[-1].metadata["diagnostic"],
            "Risk policy limit max_sector_exposure cannot be evaluated: sector_exposures unavailable",
        )

        # 7. Reduce-only order (selling 29 held shares of 2330.TW) passes even when sector is at cap, turnover is high, and facts are marked unavailable.
        algo.SetCurrentSignalContext(
            {
                "market_price": 200.0,
                "market_price_as_of": "2026-11-24T01:35:00Z",
                "market_price_source": "source-ingest://snapshots/2330",
                "as_of_trading_day": "2026-11-24",
                "close_leg": True,
                "reason_code": "close_leg",
                "sector_exposures_unavailable": True,
                "turnover_unavailable": True,
                "liquidity_unavailable": True,
            }
        )
        algo.SubmitTaiwanBrokerOrder(
            "2330.TW",
            signal_id="sig-2330-reduce-only",
            side="sell",
            quantity=29.0,
            quantity_type="SHARES",
            action="SELL",
        )
        self.assertEqual(events[-1].event_type, "paper_fill_simulated")
        self.assertEqual(events[-1].metadata["fill_quantity"], 29.0)






def test_r2_mixed_release_real_runtime_ordering_member_books_and_admission(tmp_path, monkeypatch):
    from services.capital.risk_policy import capital_pool_approval_digest
    from services.execution.lean_runtime.test_paper_signal_producer import retirement_r2_case
    from services.execution.lean_runtime.member_virtual_book import MemberVirtualBooks
    producer, stores, old, new, pending = retirement_r2_case()
    now = "2026-12-02T09:00:00Z"
    producer.tick([new, old], now)
    destination = stores[new["binding_id"]]
    signals = destination.get_pending()
    for signal in signals:
        destination.enqueue(signal)
    # Reuse the genuine submission path with explicitly synthetic local approval evidence.
    fixture = TestPaperSizingBoundRiskPolicySubmissionRecheck()
    try:
        _, pool = fixture._make_2317_algo([], policy_dict={"max_single_name_weight": .1})
        monkeypatch.setenv("PANTHEON_MEMBER_VIRTUAL_BOOKS_PATH", str(tmp_path / "books.json"))
        identity = RuntimeIdentity.from_env({
            "PANTHEON_RUNTIME_ROLE": "pantheon-paper-execution-runtime", "PANTHEON_RUNTIME_MODE": "paper",
            "PANTHEON_RUNTIME_ID": new["runtime_id"], "PANTHEON_RUNTIME_BINDING_ID": new["binding_id"],
            "PANTHEON_CAPITAL_POOL_ID": new["capital_pool_id"], "PANTHEON_PERSONA_ID": new["persona_id"],
        })
        service = PaperRuntimeService(store=destination, identity=identity,
            runtime_manager_client=_FakeRuntimeManagerClient([new]), telemetry_emitter=_FakeTelemetryEmitter(),
            capital_pool_reader=lambda _: {**pool, "approval_digest": capital_pool_approval_digest(pool)},
            lifecycle_outbox_path=tmp_path / "lifecycle.json")
        service._member_virtual_books = MemberVirtualBooks(tmp_path / "books.json")
        service._algo._member_virtual_books = service._member_virtual_books
        service._member_entry_reader = lambda *_: None
        service._algo.Time = datetime.fromisoformat(now.replace("Z", "+00:00"))
        service._algo._session_clock = lambda: datetime.fromisoformat(now.replace("Z", "+00:00"))
        service._algo._in_process_broker = True
        before = list(service._member_virtual_books.books)
        assert before == []
        snapshot = service.drain_once()
        assert snapshot["paper_state"]["processed_signal_count"] == 2
        # The first 46-share request is capped at 45; the next request has no remaining allocation.
        fills = [event for event in snapshot["paper_state"]["recent_order_events"] if event["event_type"] == "paper_fill_simulated"]
        assert len(fills) == 1, snapshot["paper_state"]["recent_order_events"]
        assert fills[0]["quantity"] == 45
        book_store = MemberVirtualBooks(tmp_path / "books.json")
        assert len(book_store.books) == 1
        [key] = book_store.books
        [book] = book_store.books.values()
        member_id = next(iter(pending[0]["decision_out"]["metadata"]["portfolio_member_views"]))
        assert json.loads(key) == [new["binding_id"], "sha256:new-envelope", member_id, pending[0]["symbol"]]
        # Each decision is dated on its own decision session, not on the session that settled it.
        assert [r["event_time"][:10] for r in book["observations"]] == ["2026-11-30", "2026-12-01"]
        assert book["admitted_at"] == "2026-11-18T07:00:00Z"
        assert len(book_store.snapshot(binding_id=new["binding_id"], envelope_checksum="sha256:new-envelope")) == 1
        # Read-only hosted probe consumes real runtime output and cannot count a duplicate as proof.
        from services.execution.lean_runtime.paper_signal_producer import retirement_acceptance_report
        # Supply historical binding clocks alongside the real worker snapshot.
        old["effective_at"] = "2026-11-29T10:00:00Z"
        new["metadata"]["session_admission"] = {
            "observed_at": "2026-12-01T11:00:00Z", "reason_code": "market_input_stale",
            "resumed_at": "2026-12-02T00:00:00Z",
        }
        def report(runtime):
            return retirement_acceptance_report([new, old], lambda bid: stores[bid], lambda rid, bid: runtime,
                now=datetime.fromisoformat(now.replace("Z", "+00:00")),
                since=datetime(2026, 12, 1, tzinfo=timezone.utc))
        result = report(snapshot)
        assert result["exit_code"] == 0, (result, fills[0]["metadata"])
        corrupt = json.loads(json.dumps(snapshot))
        corrupt["paper_state"]["recent_order_events"].append(fills[0])
        assert report(corrupt)["exit_code"] == 1
        corrupt["paper_state"]["recent_order_events"] = []
        assert report(corrupt)["exit_code"] == 77
        corrupt["paper_state"]["recent_order_events"] = [{**fills[0], "event_type": "order_rejection"}]
        assert report(corrupt)["exit_code"] == 1
        # The BFF's actual read port returns this one owner book for the persona.
        from types import SimpleNamespace
        from services.control_plane.bff.ports.persona_pool import PersonaPoolViewsPort
        pool_view = {"persona_id": new["persona_id"], "tenant_id": "tenant-dev", "pool_version": 3,
                     "digest": "recorded-test-pool", "members": [{"artifact_ref": member_id,
                     "checksum": book["checksum"], "stage": "active", "risk_weight": 1., "baseline_ref": None}]}
        summary = book_store.snapshot()[0]
        packet = {"packet_id": "cycle-r2", "tenant_id": "tenant-dev", "persona_ids": [new["persona_id"]],
                  "environment": "paper", "persona_cycle": {"observe_bundle": {
                  "tenant_id": "tenant-dev", "persona_id": new["persona_id"], "pool": pool_view,
                  "books": {member_id: summary}}}}
        read_store = SimpleNamespace(ooda_management=SimpleNamespace(ooda=SimpleNamespace(
            get_surface_status=lambda: {"status": "ok"}, list_ooda_packets=lambda: [packet])))
        port = PersonaPoolViewsPort(read_store=read_store, authorization=None)
        port._get = lambda owner, path, tenant: {"versions": [pool_view]} if path.endswith("/versions") else pool_view
        bff, _ = port.read(new["persona_id"], "tenant-dev", snapshot_at=now)
        assert len(bff["memberVirtualBooks"]) == 1
        assert bff["memberVirtualBooks"][0]["book"] == summary
        destination.enqueue(signals[0])  # transport replay uses the original signal-id fence
        repeated = service.drain_once()
        assert repeated["paper_state"]["processed_signal_count"] == 2
        assert report(repeated)["exit_code"] == 0
        assert len(MemberVirtualBooks(tmp_path / "books.json").books) == 1
        assert len(MemberVirtualBooks(tmp_path / "books.json").books[key]["observations"]) == 2
    finally:
        fixture.doCleanups()


def test_runtime_completes_recorded_null_opens_from_the_official_bar_on_its_first_pass(tmp_path, monkeypatch):
    """MEMBER-BOOK-OFFICIAL-OPEN-COMPLETION-20261201: rows written before the release (open null) are
    completed when the runtime starts; only the persona-scoped member-books/ store is written."""
    from services.execution.lean_runtime import member_virtual_book as mvb
    from services.paper_fleet_reconciler.paper_fleet_reconciler import _binding_state_filename

    monkeypatch.setenv("PANTHEON_TENANT_ID", "tenant-dev")
    monkeypatch.delenv("PANTHEON_LIFECYCLE_OUTBOX_PATH", raising=False)
    monkeypatch.setenv("PANTHEON_PERFORMANCE_STATE_PATH", str(tmp_path / _binding_state_filename("rb-1")))
    official = {"2026-11-27": 95.0, "2026-11-30": 95.35}
    calls = []

    def fake_source(**_kwargs):
        def source(symbol, sessions):
            calls.append((symbol, list(sessions)))
            return {"latest_official_bar": "2026-11-30", "sessions": {
                d: {"open": official[d], "source_ref": f"daily_bars:{d}:tw-official:q:TWSE:0050:h"}
                for d in sessions if d in official}}
        return source

    def build():
        return PaperRuntimeService(
            store=InMemoryPendingSignalStore([]), identity=PaperRuntimeServiceTest._identity(None),
            runtime_manager_client=_FakeRuntimeManagerClient([]), telemetry_emitter=_FakeTelemetryEmitter(),
            poll_interval_seconds=3600)

    monkeypatch.setattr(mvb, "governed_official_open_source", lambda **kw: (lambda symbol, sessions: {}))
    first = build()
    books = first._member_virtual_books
    assert books.path.parent.name == "member-books"
    member = {"artifact_id": "a", "version": "1", "checksum": "sha256:m", "virtual_only": True,
              "view": {"direction": "LONG", "strength": 1}}
    for day, close in (("2026-11-27", 96.0), ("2026-11-30", 97.0)):
        books.observe(binding_id="rb-1", envelope_checksum="env", symbol="0050.TW",
                      event_time=f"{day}T05:30:00Z", price=close, open_price=None,
                      source_ref="collector-close", members={"m": member}, bar_frequency="1d")
    assert [r["open"] for b in books.books.values() for r in b["observations"]] == [None, None]

    monkeypatch.setattr(mvb, "governed_official_open_source", fake_source)
    second = build()  # the deploy: a new runtime process reads the same persona store
    [book] = second._member_virtual_books.books.values()
    assert [r["open"] for r in book["observations"]] == [95.0, 95.35]
    assert calls == [("0050.TW", ["2026-11-27", "2026-11-30"])]
    [summary] = second._member_virtual_books.snapshot()
    assert (summary["fills"][0]["filled"], summary["fills"][0]["price"]) == (True, 95.35)
    assert sorted(p.name for p in tmp_path.rglob("*.json")) == sorted(
        p.name for p in (books.path,))  # no new file: the store is the only one written


# --- PAPER-QUANTITY-CORPORATE-ACTION-ADJUST-20261202 -------------------------


def _ca_row(
    *,
    venue: str = "TWSE",
    symbol: str = "0050",
    action_type: str = "split",
    effective_date: str = "2025-06-18",
    previous_close: float = 188.65,
    reference_price: float = 47.16,
    quantity_factor: float | None = 4.0,
    price_factor: float | None = 47.16 / 188.65,
    capital_return: float | None = None,
    cash_dividend: float | None = None,
    halt_start: str | None = "2025-06-11",
    resume_date: str | None = "2025-06-18",
    adjustment_eligible: bool = True,
    available_time: str = "2025-06-10T10:00:00Z",
    raw_fields: dict | None = None,
) -> dict:
    from services.source_ingestion.corporate_action_reader import DATASET, action_id

    aid = action_id(venue, symbol, action_type, effective_date)
    row = {
        "dataset": DATASET,
        "action_id": aid,
        "venue": venue,
        "symbol": symbol,
        "action_type": action_type,
        "effective_date": effective_date,
        "previous_close": previous_close,
        "reference_price": reference_price,
        "quantity_factor": quantity_factor,
        "price_factor": price_factor,
        "capital_return": capital_return,
        "cash_dividend": cash_dividend,
        "halt_start": halt_start,
        "resume_date": resume_date,
        "adjustment_eligible": adjustment_eligible,
        "available_time": available_time,
    }
    if raw_fields is not None:
        row["raw_fields"] = raw_fields
    return row


class TestPaperCorporateActionQuantityAdjustment(unittest.TestCase):
    """AC1-AC3, AC7-AC10 for PAPER-QUANTITY-CORPORATE-ACTION-ADJUST-20261202."""

    def _account_binding(self, binding_id="rb-ca-1", runtime_id="rt-ca-1", persona_id="persona-2448c7053e33ea48da47"):
        return {
            "binding_id": binding_id,
            "runtime_binding_id": binding_id,
            "runtime_id": runtime_id,
            "capital_pool_id": "pool-ca-1",
            "tenant_id": "default",
            "deployment_mode": "paper",
            "deployment_stage": "paper",
            "status": "active",
            "persona_id": persona_id,
            "metadata": {
                "tenant_id": "default",
                "runtime_id": runtime_id,
                "capital_pool_id": "pool-ca-1",
                "deployment_mode": "paper",
                "persona_id": persona_id,
            },
        }

    def _fill_event(
        self,
        *,
        event_id: str,
        binding_id: str,
        runtime_id: str,
        symbol: str,
        fill_qty: float,
        fill_price: float,
        created_at: str,
        ledger_fill_count: int,
        fee: float = 0.0,
        tax: float = 0.0,
        paper_account: dict | None = None,
    ) -> dict:
        return {
            "event_id": event_id,
            "event_type": "paper_fill_simulated",
            "created_at": created_at,
            "tenant_id": "default",
            "runtime_id": runtime_id,
            "capital_pool_id": "pool-ca-1",
            "binding_id": binding_id,
            "runtime_binding_id": binding_id,
            "deployment_stage": "paper",
            "metrics": {
                "fill_quantity": fill_qty,
                "fill_price": fill_price,
                "action": "BUY" if fill_qty > 0 else "SELL",
                "submitted_to_broker": False,
            },
            "metadata": {
                "symbol": symbol,
                "kind": "cash_share",
                "ledger_committed": True,
                "ledger_fill_count": ledger_fill_count,
                "fee": fee,
                "tax": tax,
                **({"paper_account": paper_account} if paper_account else {}),
            },
        }

    def test_0050_one_for_four_split_held_long_idempotency_and_replay_equality(self):
        from services.execution.lean_runtime.paper_runtime import (
            CORPORATE_ACTION_ADJUSTED_EVENT_TYPE,
            paper_account_identity,
            paper_account_state_filename,
        )
        from services.source_ingestion.corporate_action_reader import (
            persist_verified_actions,
            read_corporate_actions,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ca_root = tmp_path / "market_data_store"
            split_0050 = _ca_row()
            persist_verified_actions(ca_root, [split_0050])

            binding = self._account_binding()
            identity = paper_account_identity(binding)
            ledger_path = tmp_path / "ledgers" / paper_account_state_filename(binding)
            ledger_path.parent.mkdir(parents=True, exist_ok=True)

            emitted: list[OrderEvent] = []
            algo = PaperExecutionAlgorithm(
                initial_cash=1_000_000.0,
                state_path=str(ledger_path),
                event_sink=emitted.append,
            )
            algo._paper_account = identity
            algo._binding_lineage = [binding["binding_id"]]
            algo.BindPerformanceBinding(binding["binding_id"])
            algo._commit_fill(
                "0050.TW",
                next_quantity=1000.0,
                next_cash=1_000_000.0 - 1000.0 * 188.65,
                cost_delta=0.0,
                execution_price=188.65,
                price_as_of="2025-06-10T01:05:00Z",
                price_source="paper_fill",
            )
            algo._ledger_started_at = "2025-06-10T01:00:00Z"
            algo._first_fill_at = "2025-06-10T01:05:00Z"
            algo._last_fill_at = "2025-06-10T01:05:00Z"
            algo._persist_state()

            # Read via governed tw_corporate_action reader and apply before ex-date open.
            read_res = read_corporate_actions(ca_root, ["0050.TWSE"], "2025-06-10", "2025-06-18")
            self.assertEqual(len(read_res["actions"]), 1)
            outcomes = algo.ApplyCorporateActions(
                read_res["actions"],
                as_of_session="2025-06-18",
                applied_at="2025-06-18T01:00:00Z",
            )
            self.assertEqual(len(outcomes), 1)
            self.assertEqual(outcomes[0]["status"], "applied")
            self.assertEqual(algo.Portfolio["0050.TW"].Quantity, 4000.0)
            self.assertAlmostEqual(algo.Securities["0050.TW"].Price, 47.16, places=6)
            pos = next(p for p in algo.instrument_positions.values() if p["symbol"] == "0050.TW")
            self.assertAlmostEqual(pos["average_entry_price"], 47.16, places=6)
            self.assertEqual(algo.performance_ledger()["applied_corporate_action_ids"], [split_0050["action_id"]])

            ca_events = [e for e in emitted if e.event_type == CORPORATE_ACTION_ADJUSTED_EVENT_TYPE]
            self.assertEqual(len(ca_events), 1)
            self.assertEqual(ca_events[0].metadata["quantity_before"], 1000.0)
            self.assertEqual(ca_events[0].metadata["quantity_after"], 4000.0)

            # Second application is a strict no-op.
            second = algo.ApplyCorporateAction(
                read_res["actions"][0],
                as_of_session="2025-06-18",
                applied_at="2025-06-18T01:05:00Z",
            )
            self.assertEqual(second["status"], "already_applied")
            self.assertEqual(algo.Portfolio["0050.TW"].Quantity, 4000.0)
            self.assertEqual(
                len([e for e in emitted if e.event_type == CORPORATE_ACTION_ADJUSTED_EVENT_TYPE]),
                1,
            )

            # Execute ex-date SELL of the converted 4000 shares at 47.57.
            algo._commit_fill(
                "0050.TW",
                next_quantity=0.0,
                next_cash=algo._cash + 4000.0 * 47.57,
                cost_delta=0.0,
                execution_price=47.57,
                price_as_of="2025-06-18T01:10:00Z",
                price_source="paper_fill",
            )
            algo._last_fill_at = "2025-06-18T01:10:00Z"
            algo._persist_state()
            live = algo.performance_ledger()

            # Replay fills + corporate actions in ex-date order -> exact equality with live ledger.
            fills = [
                self._fill_event(
                    event_id="fill-pre-split",
                    binding_id=binding["binding_id"],
                    runtime_id=binding["runtime_id"],
                    symbol="0050.TW",
                    fill_qty=1000.0,
                    fill_price=188.65,
                    created_at="2025-06-10T01:05:00Z",
                    ledger_fill_count=1,
                    paper_account=identity,
                ),
                self._fill_event(
                    event_id="fill-post-split",
                    binding_id=binding["binding_id"],
                    runtime_id=binding["runtime_id"],
                    symbol="0050.TW",
                    fill_qty=-4000.0,
                    fill_price=47.57,
                    created_at="2025-06-18T01:10:00Z",
                    ledger_fill_count=2,
                    paper_account=identity,
                ),
            ]
            replay = PaperExecutionAlgorithm._replay_account_fills(
                identity,
                [binding["binding_id"]],
                fills,
                1_000_000.0,
                corporate_actions=read_res["actions"],
            )
            rep = replay.performance_ledger()
            self.assertAlmostEqual(rep["cash"], live["cash"], places=8)
            self.assertAlmostEqual(rep["realized_pnl"], live["realized_pnl"], places=8)
            self.assertEqual(rep["fill_count"], live["fill_count"])
            self.assertEqual(rep["positions"], live["positions"])
            self.assertEqual(rep["applied_corporate_action_ids"], live["applied_corporate_action_ids"])

            # Reloading persisted ledger retains applied_corporate_action_ids cleanly.
            reloaded = PaperExecutionAlgorithm(state_path=str(ledger_path))
            self.assertIsNone(reloaded.performance_ledger()["state_load_error"])
            self.assertEqual(
                reloaded.performance_ledger()["applied_corporate_action_ids"],
                [split_0050["action_id"]],
            )

    def test_four_for_one_reverse_split_with_fractional_remainder(self):
        rev = _ca_row(
            symbol="00632R",
            action_type="reverse_split",
            effective_date="2025-12-11",
            previous_close=12.0,
            reference_price=48.0,
            quantity_factor=0.25,
            price_factor=4.0,
            halt_start="2025-12-04",
            resume_date="2025-12-11",
        )
        algo = PaperExecutionAlgorithm(initial_cash=1_000_000.0)
        algo.BindPerformanceBinding("rb-rev")
        algo._commit_fill(
            "00632R.TW",
            next_quantity=1003.0,
            next_cash=1_000_000.0 - 1003.0 * 10.0,
            execution_price=10.0,
            price_as_of="2025-12-03T01:05:00Z",
        )
        res = algo.ApplyCorporateAction(rev, as_of_session="2025-12-11", applied_at="2025-12-11T01:00:00Z")
        self.assertEqual(res["status"], "applied")
        adj = res["adjustments"][0]
        self.assertEqual(adj["quantity_after"], 250.0)
        self.assertAlmostEqual(adj["fractional_remainder"], 0.75, places=10)
        self.assertAlmostEqual(adj["fractional_cash_credit"], 36.0, places=8)
        self.assertEqual(algo.Portfolio["00632R.TW"].Quantity, 250.0)
        self.assertAlmostEqual(algo._cash, 1_000_000.0 - 10_030.0 + 36.0, places=8)
        self.assertAlmostEqual(algo._realized_pnl, 6.0, places=8)
        self.assertAlmostEqual(algo.Securities["00632R.TW"].Price, 40.0, places=8)
        pos = next(p for p in algo.instrument_positions.values() if p["symbol"] == "00632R.TW")
        self.assertAlmostEqual(pos["average_entry_price"], 40.0, places=8)
        algo.assert_ledger_reconciliation()

    def test_capital_reduction_with_cash_return_and_missing_amount_refused(self):
        cap_red = _ca_row(
            symbol="2371",
            action_type="capital_reduction",
            effective_date="2025-06-23",
            previous_close=100.0,
            reference_price=122.5,
            quantity_factor=0.8,
            price_factor=1.225,
            capital_return=2.0,
            halt_start="2025-06-11",
            resume_date="2025-06-23",
            raw_fields={"減資原因": "退還股款"},
        )
        algo = PaperExecutionAlgorithm(initial_cash=1_000_000.0)
        algo.BindPerformanceBinding("rb-cap")
        algo._commit_fill(
            "2371.TW",
            next_quantity=1000.0,
            next_cash=1_000_000.0 - 80_000.0,
            execution_price=80.0,
            price_as_of="2025-06-10T01:05:00Z",
        )
        # Missing capital_return is refused and leaves the account completely unchanged.
        missing = dict(cap_red, capital_return=None)
        refused = algo.ApplyCorporateAction(missing, as_of_session="2025-06-23")
        self.assertEqual(refused["status"], "refused")
        self.assertEqual(refused["reason"], "corporate_action_missing_capital_return")
        self.assertEqual(algo.Portfolio["2371.TW"].Quantity, 1000.0)
        self.assertAlmostEqual(algo._cash, 920_000.0, places=8)
        self.assertEqual(algo.performance_ledger()["applied_corporate_action_ids"], [])

        # Valid capital reduction credits official cash_per_share (1000 * 2.0 = 2000).
        res = algo.ApplyCorporateAction(cap_red, as_of_session="2025-06-23")
        self.assertEqual(res["status"], "applied")
        self.assertEqual(algo.Portfolio["2371.TW"].Quantity, 800.0)
        self.assertAlmostEqual(algo._cash, 922_000.0, places=8)
        self.assertAlmostEqual(algo._realized_pnl, 400.0, places=8)
        pos = next(p for p in algo.instrument_positions.values() if p["symbol"] == "2371.TW")
        self.assertAlmostEqual(pos["average_entry_price"], 98.0, places=8)
        algo.assert_ledger_reconciliation()

    def test_stock_dividend_par_value_change_and_cash_dividend_unadjusted(self):
        stock_div = _ca_row(
            symbol="6669",
            action_type="stock_dividend",
            effective_date="2026-09-02",
            previous_close=7800.0,
            reference_price=2614.99,
            quantity_factor=2.9828,
            price_factor=2614.99 / 7800.0,
            halt_start=None,
            resume_date=None,
        )
        par_change = _ca_row(
            symbol="2327",
            action_type="par_value_change",
            effective_date="2025-08-25",
            previous_close=546.0,
            reference_price=136.5,
            quantity_factor=4.0,
            price_factor=0.25,
            halt_start="2025-08-14",
            resume_date="2025-08-25",
        )
        cash_div = _ca_row(
            symbol="2317",
            action_type="cash_dividend",
            effective_date="2025-07-30",
            previous_close=200.0,
            reference_price=195.0,
            quantity_factor=1.0,
            price_factor=1.0,
            cash_dividend=5.0,
            halt_start=None,
            resume_date=None,
            adjustment_eligible=False,
        )
        algo = PaperExecutionAlgorithm(initial_cash=20_000_000.0)
        algo.BindPerformanceBinding("rb-multi")
        algo._commit_fill(
            "6669.TW",
            next_quantity=1000.0,
            next_cash=algo._cash - 7_800_000.0,
            execution_price=7800.0,
            price_as_of="2026-09-01T01:05:00Z",
        )
        algo._commit_fill(
            "2327.TW",
            next_quantity=1000.0,
            next_cash=algo._cash - 546_000.0,
            execution_price=546.0,
            price_as_of="2025-08-13T01:05:00Z",
        )
        algo._commit_fill(
            "2317.TW",
            next_quantity=1000.0,
            next_cash=algo._cash - 200_000.0,
            execution_price=200.0,
            price_as_of="2025-07-29T01:05:00Z",
        )
        cash_before = algo._cash

        res_div = algo.ApplyCorporateAction(stock_div, as_of_session="2026-09-02")
        self.assertEqual(res_div["status"], "applied")
        self.assertEqual(algo.Portfolio["6669.TW"].Quantity, 2982.0)
        self.assertAlmostEqual(algo._cash - cash_before, 0.8 * 2614.99, places=6)

        res_par = algo.ApplyCorporateAction(par_change, as_of_session="2025-08-25")
        self.assertEqual(res_par["status"], "applied")
        self.assertEqual(algo.Portfolio["2327.TW"].Quantity, 4000.0)
        self.assertAlmostEqual(algo.Securities["2327.TW"].Price, 136.5, places=6)

        cash_pre_cd = algo._cash
        res_cd = algo.ApplyCorporateAction(cash_div, as_of_session="2025-07-30")
        self.assertEqual(res_cd["status"], "skipped")
        self.assertEqual(res_cd["reason"], "cash_dividend_not_adjusted")
        self.assertEqual(algo.Portfolio["2317.TW"].Quantity, 1000.0)
        self.assertAlmostEqual(algo._cash, cash_pre_cd, places=8)
        algo.assert_ledger_reconciliation()

    def test_stock_future_and_missing_factors_refused_with_named_reasons(self):
        algo = PaperExecutionAlgorithm(initial_cash=1_000_000.0)
        algo.BindPerformanceBinding("rb-fut")
        # Inject an open stock_future position on 0050 (SRF).
        fut_key = ("rb-fut", "0050", "ssf:SRF:202506")
        algo._instrument_positions[fut_key] = {
            "persona_binding_id": "rb-fut",
            "normalised_underlying": "0050",
            "instrument_id": "ssf:SRF:202506",
            "symbol": "0050.TW",
            "kind": "stock_future",
            "contract": "SRF",
            "contract_month": "202506",
            "quantity": 2.0,
            "multiplier": 1000.0,
            "average_entry_price": 188.65,
            "mark_price": 188.65,
            "initial_margin_reserved": 17400.0,
            "maintenance_margin_required": 13400.0,
            "unrealized_pnl": 0.0,
            "realized_pnl": 0.0,
            "costs": 0.0,
            "status": "open",
        }
        split_0050 = _ca_row()
        res_fut = algo.ApplyCorporateAction(split_0050, as_of_session="2025-06-18")
        self.assertEqual(res_fut["status"], "refused")
        self.assertEqual(res_fut["reason"], "corporate_action_non_cash_share_unsupported")
        self.assertEqual(algo._instrument_positions[fut_key]["quantity"], 2.0)
        self.assertEqual(
            algo.performance_ledger()["corporate_action_refusals"][0]["reason"],
            "corporate_action_non_cash_share_unsupported",
        )

        # Missing quantity_factor / price_factor / reference_price on held cash_share.
        algo2 = PaperExecutionAlgorithm(initial_cash=1_000_000.0)
        algo2.BindPerformanceBinding("rb-bad")
        algo2._commit_fill(
            "0050.TW",
            next_quantity=100.0,
            next_cash=1_000_000.0 - 18_865.0,
            execution_price=188.65,
            price_as_of="2025-06-10T01:05:00Z",
        )
        for field_name, expected_reason in (
            ("quantity_factor", "corporate_action_missing_quantity_factor"),
            ("price_factor", "corporate_action_missing_price_factor"),
            ("reference_price", "corporate_action_missing_reference_price"),
        ):
            bad = dict(split_0050, **{field_name: None})
            out = algo2.ApplyCorporateAction(bad, as_of_session="2025-06-18")
            self.assertEqual(out["status"], "refused")
            self.assertEqual(out["reason"], expected_reason)
            self.assertEqual(algo2.Portfolio["0050.TW"].Quantity, 100.0)

    def test_runtime_service_drain_queries_reader_once_per_tick_for_held_symbols_only(self):
        from services.source_ingestion.corporate_action_reader import (
            persist_verified_actions,
            read_corporate_actions,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ca_root = tmp_path / "market_data_store"
            split_0050 = _ca_row()
            persist_verified_actions(ca_root, [split_0050])

            calls: list[tuple[list[str], str, str]] = []

            def spy_reader(symbols, start_session, end_session, *, as_of=None):
                calls.append((list(symbols), start_session, end_session))
                return read_corporate_actions(ca_root, symbols, start_session, end_session, as_of=as_of)

            binding = self._account_binding()
            identity = RuntimeIdentity.from_env(
                {
                    "PANTHEON_RUNTIME_ROLE": "pantheon-paper-execution-runtime",
                    "PANTHEON_RUNTIME_MODE": "paper",
                    "PANTHEON_RUNTIME_ID": binding["runtime_id"],
                    "PANTHEON_RUNTIME_BINDING_ID": binding["binding_id"],
                    "PANTHEON_CAPITAL_POOL_ID": binding["capital_pool_id"],
                    "PANTHEON_PERSONA_ID": binding["persona_id"],
                }
            )
            emitter = _FakeTelemetryEmitter()
            service = PaperRuntimeService(
                store=InMemoryPendingSignalStore(),
                identity=identity,
                runtime_manager_client=_FakeRuntimeManagerClient([binding]),
                telemetry_emitter=emitter,
                lifecycle_outbox_path=tmp_path / "lifecycle.json",
                corporate_action_reader=spy_reader,
            )
            service._valuation_now = lambda: datetime(2025, 6, 18, 1, 0, tzinfo=timezone.utc)
            service._algo._initial_cash = 1_000_000.0
            service._algo._cash = 1_000_000.0
            service._algo._starting_cash_resolved = True

            # No held symbols -> zero reader queries!
            service.drain_once()
            self.assertEqual(calls, [])

            # Buy 1000 0050.TW pre-split, then drain on ex-date -> 1 query, adjusted to 4000.
            service._algo._commit_fill(
                "0050.TW",
                next_quantity=1000.0,
                next_cash=1_000_000.0 - 188_650.0,
                execution_price=188.65,
                price_as_of="2025-06-10T01:05:00Z",
            )
            service.drain_once()
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], ["0050.TWSE"])
            self.assertEqual(service._algo.Portfolio["0050.TW"].Quantity, 4000.0)
            self.assertEqual(
                service._algo.performance_ledger()["applied_corporate_action_ids"],
                [split_0050["action_id"]],
            )

    def test_hosted_probe_exits_77_without_event_0_with_event_1_on_mismatch(self):
        import importlib.machinery
        import importlib.util
        from services.execution.lean_runtime.paper_runtime import (
            paper_account_identity,
            paper_account_state_filename,
        )
        from services.source_ingestion.corporate_action_reader import persist_verified_actions

        probe_path = Path(__file__).resolve().parents[3] / "acceptance" / "probes" / "paper-corporate-action-quantity"
        loader = importlib.machinery.SourceFileLoader("paper_ca_probe", str(probe_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        probe = importlib.util.module_from_spec(spec)
        loader.exec_module(probe)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ca_root = tmp_path / "market_data_store"
            state_root = tmp_path / "ledgers"
            state_root.mkdir(parents=True, exist_ok=True)
            binding = self._account_binding(persona_id="persona-2448c7053e33ea48da47")
            identity = paper_account_identity(binding)
            ledger_path = state_root / paper_account_state_filename(binding)

            algo = PaperExecutionAlgorithm(initial_cash=1_000_000.0, state_path=str(ledger_path))
            algo._paper_account = identity
            algo._binding_lineage = [binding["binding_id"]]
            algo.BindPerformanceBinding(binding["binding_id"])
            algo._commit_fill(
                "0050.TW",
                next_quantity=1000.0,
                next_cash=1_000_000.0 - 188_650.0,
                execution_price=188.65,
                price_as_of="2025-06-10T01:05:00Z",
            )
            algo._ledger_started_at = "2025-06-10T01:00:00Z"
            algo._first_fill_at = "2025-06-10T01:05:00Z"
            algo._last_fill_at = "2025-06-10T01:05:00Z"
            algo._persist_state()

            fill_ev = self._fill_event(
                event_id="f1",
                binding_id=binding["binding_id"],
                runtime_id=binding["runtime_id"],
                symbol="0050.TW",
                fill_qty=1000.0,
                fill_price=188.65,
                created_at="2025-06-10T01:05:00Z",
                ledger_fill_count=1,
                paper_account=identity,
            )
            snapshot = {
                "bindings": [binding],
                "histories": {
                    binding["runtime_id"]: {
                        "complete": True,
                        "initial_cash": 1_000_000.0,
                        "events": [fill_ev],
                    }
                },
            }

            # Store not ingested yet -> exit 77.
            code, payload = probe.audit(snapshot, state_root, ca_root, as_of_session="2025-06-10")
            self.assertEqual(code, 77)
            self.assertEqual(payload["code"], "corporate_action_store_unavailable")

            # Store ingested, before ex-date -> exit 77 (no event yet on held symbol).
            split_0050 = _ca_row()
            persist_verified_actions(ca_root, [split_0050])
            code_pre, payload_pre = probe.audit(snapshot, state_root, ca_root, as_of_session="2025-06-10")
            self.assertEqual(code_pre, 77)
            self.assertEqual(payload_pre["code"], "no_held_or_parked_corporate_action_event_yet")

            # On ex-date before live ledger adjusted -> exit 1 (mismatch caught!).
            code_bad, _ = probe.audit(snapshot, state_root, ca_root, as_of_session="2025-06-18")
            self.assertEqual(code_bad, 1)

            # After live ledger applies the split -> exit 0!
            algo.ApplyCorporateAction(split_0050, as_of_session="2025-06-18", applied_at="2025-06-18T01:00:00Z")
            code_ok, payload_ok = probe.audit(snapshot, state_root, ca_root, as_of_session="2025-06-18")
            self.assertEqual(code_ok, 0, payload_ok)
            self.assertEqual(payload_ok["status"], "passed")
            self.assertEqual(payload_ok["accounts"][0]["applied_corporate_action_ids"], [split_0050["action_id"]])

    def test_post_event_first_buy_and_same_day_ex_date_buy_are_not_split_and_match_replay(self):
        """Regression for PR #8401 P1: post-event acquisitions must never receive past splits."""
        from services.execution.lean_runtime.paper_runtime import paper_account_identity
        from services.execution.lean_runtime.signal_producer import build_decision_signals
        from services.source_ingestion.corporate_action_reader import persist_verified_actions

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ca_root = tmp_path / "market_data_store"
            split_0050 = _ca_row()
            persist_verified_actions(ca_root, [split_0050])

            binding = self._account_binding(binding_id="rb-post-buy")
            identity = paper_account_identity(binding)
            runtime_id = RuntimeIdentity.from_env(
                {
                    "PANTHEON_RUNTIME_ROLE": "pantheon-paper-execution-runtime",
                    "PANTHEON_RUNTIME_MODE": "paper",
                    "PANTHEON_RUNTIME_ID": binding["runtime_id"],
                    "PANTHEON_RUNTIME_BINDING_ID": binding["binding_id"],
                    "PANTHEON_CAPITAL_POOL_ID": binding["capital_pool_id"],
                    "PANTHEON_PERSONA_ID": binding["persona_id"],
                }
            )
            [buy_signal] = build_decision_signals(
                {
                    "decision_id": "dec-post-buy-0050",
                    "signal_id": "sig-post-buy-0050",
                    "strategy_id": "strategy-paper",
                    "timestamp": "2025-06-19T01:05:00Z",
                    "tenant_id": binding["tenant_id"],
                    "environment": "paper",
                    "symbol": "0050.TW",
                    "action": "BUY",
                    "direction": "LONG",
                    "quantity": 1000,
                    "quantity_type": "SHARES",
                    "capital_pool_id": binding["capital_pool_id"],
                    "metadata": {
                        "market_data": {
                            "market_price": 47.57,
                            "as_of": "2025-06-19T01:05:00Z",
                            "source_ref": "source-ingest://twse/0050",
                        },
                    },
                },
                binding_id=binding["binding_id"],
                runtime_id=binding["runtime_id"],
            )
            buy_signal.pop("run_id", None)
            emitter = _FakeTelemetryEmitter()
            service = PaperRuntimeService(
                store=InMemoryPendingSignalStore([buy_signal]),
                identity=runtime_id,
                runtime_manager_client=_FakeRuntimeManagerClient([binding]),
                telemetry_emitter=emitter,
                lifecycle_outbox_path=tmp_path / "lifecycle.json",
                corporate_action_root=ca_root,
                capital_pool_reader=lambda _pid: {
                    **TEST_POOL_RECORD,
                    "pool_id": binding["capital_pool_id"],
                    "budget": 1_000_000.0,
                },
            )
            service._algo._in_process_broker = True
            current_now = [datetime(2025, 6, 19, 1, 5, tzinfo=timezone.utc)]
            service._valuation_now = lambda: current_now[0]
            service._algo.Time = current_now[0]
            service._algo._initial_cash = 1_000_000.0
            service._algo._cash = 1_000_000.0
            service._algo._starting_cash_resolved = True
            service._algo.SetSecurityPrice(
                "0050.TW",
                47.57,
                as_of="2025-06-19T01:05:00Z",
                source="test_post_split_open",
                authoritative=True,
            )

            # Drain 1: buys 1000 shares on 2025-06-19 (after 2025-06-18 split).
            service.drain_once()
            self.assertEqual(service._algo.Portfolio["0050.TW"].Quantity, 1000.0)
            self.assertAlmostEqual(service._algo.Securities["0050.TW"].Price, 47.57, places=6)
            self.assertEqual(service._algo.performance_ledger()["applied_corporate_action_ids"], [])

            # Drain 2 on 2025-06-19 and Drain 3 on 2025-06-20 must leave 1000 shares untouched!
            service.drain_once()
            current_now[0] = datetime(2025, 6, 20, 1, 5, tzinfo=timezone.utc)
            service._algo.Time = current_now[0]
            service.drain_once()
            self.assertEqual(service._algo.Portfolio["0050.TW"].Quantity, 1000.0)
            self.assertAlmostEqual(service._algo.Securities["0050.TW"].Price, 47.57, places=6)
            self.assertEqual(service._algo.performance_ledger()["applied_corporate_action_ids"], [])

            # Direct ApplyCorporateAction with the historical split must also be not_entitled.
            direct_res = service._algo.ApplyCorporateAction(
                split_0050,
                as_of_session="2025-06-20",
                applied_at="2025-06-20T01:05:00Z",
                emit_event=False,
            )
            self.assertEqual(direct_res["status"], "not_entitled")
            self.assertEqual(service._algo.Portfolio["0050.TW"].Quantity, 1000.0)
            self.assertEqual(service._algo.performance_ledger()["applied_corporate_action_ids"], [])

            # Live == ordered replay equality (using the real emitted fee/tax).
            emitted_fill = next(
                ev for ev in emitter.events if ev.get("event_type") == "paper_fill_simulated"
            )
            fill_ev = self._fill_event(
                event_id="f-post-buy-1",
                binding_id=binding["binding_id"],
                runtime_id=binding["runtime_id"],
                symbol="0050.TW",
                fill_qty=1000.0,
                fill_price=47.57,
                created_at="2025-06-19T01:05:00Z",
                ledger_fill_count=1,
                paper_account=identity,
                fee=float(emitted_fill["metadata"].get("fee", 0.0)),
                tax=float(emitted_fill["metadata"].get("tax", 0.0)),
            )
            replay = PaperExecutionAlgorithm._replay_account_fills(
                identity,
                [binding["binding_id"]],
                [fill_ev],
                1_000_000.0,
                corporate_actions=[split_0050],
                as_of_session="2025-06-20",
            )
            self.assertEqual(replay.Portfolio["0050.TW"].Quantity, service._algo.Portfolio["0050.TW"].Quantity)
            self.assertAlmostEqual(replay._cash, service._algo._cash, places=6)
            self.assertEqual(
                replay.performance_ledger()["applied_corporate_action_ids"],
                service._algo.performance_ledger()["applied_corporate_action_ids"],
            )

            # Same-day ex-date first buy (2025-06-18 09:05 TST = 01:05Z) is also post-split.
            algo_same_day = PaperExecutionAlgorithm(initial_cash=1_000_000.0)
            algo_same_day.BindPerformanceBinding("rb-same-day")
            algo_same_day._commit_fill(
                "0050.TW",
                next_quantity=1000.0,
                next_cash=1_000_000.0 - 47_570.0,
                execution_price=47.57,
                price_as_of="2025-06-18T01:05:00Z",
                filled_at="2025-06-18T01:05:00Z",
            )
            same_day_res = algo_same_day.ApplyCorporateAction(
                split_0050, as_of_session="2025-06-18", applied_at="2025-06-18T01:10:00Z"
            )
            self.assertEqual(same_day_res["status"], "not_entitled")
            self.assertEqual(algo_same_day.Portfolio["0050.TW"].Quantity, 1000.0)
            self.assertEqual(algo_same_day.performance_ledger()["applied_corporate_action_ids"], [])

            # Pre-event BUY -> pre-event SELL to flat -> post-event re-BUY must not be split!
            algo_flat = PaperExecutionAlgorithm(initial_cash=1_000_000.0)
            algo_flat.BindPerformanceBinding("rb-flat-rebuy")
            algo_flat._commit_fill(
                "0050.TW",
                next_quantity=1000.0,
                next_cash=1_000_000.0 - 188_650.0,
                execution_price=188.65,
                filled_at="2025-06-10T01:05:00Z",
            )
            algo_flat._commit_fill(
                "0050.TW",
                next_quantity=0.0,
                next_cash=1_000_000.0 - 188_650.0 + 190_000.0,
                execution_price=190.0,
                filled_at="2025-06-11T01:05:00Z",
            )
            algo_flat._commit_fill(
                "0050.TW",
                next_quantity=1000.0,
                next_cash=1_000_000.0 - 188_650.0 + 190_000.0 - 47_570.0,
                execution_price=47.57,
                filled_at="2025-06-19T01:05:00Z",
            )
            flat_res = algo_flat.ApplyCorporateAction(
                split_0050, as_of_session="2025-06-19", applied_at="2025-06-19T01:10:00Z"
            )
            self.assertEqual(flat_res["status"], "not_entitled")
            self.assertEqual(algo_flat.Portfolio["0050.TW"].Quantity, 1000.0)
            self.assertEqual(algo_flat.performance_ledger()["applied_corporate_action_ids"], [])

            replay_flat = PaperExecutionAlgorithm._replay_account_fills(
                identity,
                [binding["binding_id"]],
                [
                    self._fill_event(
                        event_id="rf1",
                        binding_id=binding["binding_id"],
                        runtime_id=binding["runtime_id"],
                        symbol="0050.TW",
                        fill_qty=1000.0,
                        fill_price=188.65,
                        created_at="2025-06-10T01:05:00Z",
                        ledger_fill_count=1,
                        paper_account=identity,
                    ),
                    self._fill_event(
                        event_id="rf2",
                        binding_id=binding["binding_id"],
                        runtime_id=binding["runtime_id"],
                        symbol="0050.TW",
                        fill_qty=-1000.0,
                        fill_price=190.0,
                        created_at="2025-06-11T01:05:00Z",
                        ledger_fill_count=2,
                        paper_account=identity,
                    ),
                    self._fill_event(
                        event_id="rf3",
                        binding_id=binding["binding_id"],
                        runtime_id=binding["runtime_id"],
                        symbol="0050.TW",
                        fill_qty=1000.0,
                        fill_price=47.57,
                        created_at="2025-06-19T01:05:00Z",
                        ledger_fill_count=3,
                        paper_account=identity,
                    ),
                ],
                1_000_000.0,
                corporate_actions=[split_0050],
                as_of_session="2025-06-19",
            )
            self.assertEqual(replay_flat.Portfolio["0050.TW"].Quantity, 1000.0)
            self.assertAlmostEqual(replay_flat._cash, algo_flat._cash, places=6)
            self.assertEqual(replay_flat.performance_ledger()["applied_corporate_action_ids"], [])

    def test_delayed_pre_event_fill_is_entitled_and_mixed_post_ex_date_fill_refused(self):
        from services.execution.lean_runtime.paper_runtime import paper_account_identity
        from services.source_ingestion.corporate_action_reader import persist_verified_actions

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ca_root = tmp_path / "market_data_store"
            split_0050 = _ca_row()
            persist_verified_actions(ca_root, [split_0050])

            binding = self._account_binding(binding_id="rb-delayed-pre")
            identity = paper_account_identity(binding)
            runtime_id = RuntimeIdentity.from_env(
                {
                    "PANTHEON_RUNTIME_ROLE": "pantheon-paper-execution-runtime",
                    "PANTHEON_RUNTIME_MODE": "paper",
                    "PANTHEON_RUNTIME_ID": binding["runtime_id"],
                    "PANTHEON_RUNTIME_BINDING_ID": binding["binding_id"],
                    "PANTHEON_CAPITAL_POOL_ID": binding["capital_pool_id"],
                    "PANTHEON_PERSONA_ID": binding["persona_id"],
                }
            )
            emitter = _FakeTelemetryEmitter()
            service = PaperRuntimeService(
                store=InMemoryPendingSignalStore(),
                identity=runtime_id,
                runtime_manager_client=_FakeRuntimeManagerClient([binding]),
                telemetry_emitter=emitter,
                lifecycle_outbox_path=tmp_path / "lifecycle.json",
                corporate_action_root=ca_root,
            )
            service._valuation_now = lambda: datetime(2025, 6, 19, 1, 5, tzinfo=timezone.utc)
            service._algo._initial_cash = 1_000_000.0
            service._algo._cash = 1_000_000.0
            service._algo._starting_cash_resolved = True

            # Flat drain on 2025-06-19 -> no position, split not recorded.
            service.drain_once()
            self.assertEqual(service._algo.performance_ledger()["applied_corporate_action_ids"], [])

            # Delayed pre-event fill (filled_at 2025-06-17 < 2025-06-18) arrives -> next drain splits 1000 -> 4000!
            service._algo._commit_fill(
                "0050.TW",
                next_quantity=1000.0,
                next_cash=1_000_000.0 - 188_650.0,
                execution_price=188.65,
                price_as_of="2025-06-17T01:05:00Z",
                filled_at="2025-06-17T01:05:00Z",
            )
            service.drain_once()
            self.assertEqual(service._algo.Portfolio["0050.TW"].Quantity, 4000.0)
            self.assertEqual(
                service._algo.performance_ledger()["applied_corporate_action_ids"],
                [split_0050["action_id"]],
            )
            replay = PaperExecutionAlgorithm._replay_account_fills(
                identity,
                [binding["binding_id"]],
                [
                    self._fill_event(
                        event_id="f-delayed-1",
                        binding_id=binding["binding_id"],
                        runtime_id=binding["runtime_id"],
                        symbol="0050.TW",
                        fill_qty=1000.0,
                        fill_price=188.65,
                        created_at="2025-06-17T01:05:00Z",
                        ledger_fill_count=1,
                        paper_account=identity,
                    ),
                ],
                1_000_000.0,
                corporate_actions=[split_0050],
                as_of_session="2025-06-19",
            )
            self.assertEqual(replay.Portfolio["0050.TW"].Quantity, service._algo.Portfolio["0050.TW"].Quantity)
            self.assertAlmostEqual(replay._cash, service._algo._cash, places=6)
            self.assertEqual(
                replay.performance_ledger()["applied_corporate_action_ids"],
                service._algo.performance_ledger()["applied_corporate_action_ids"],
            )

            # Mixed pre-event + post-event fill BEFORE delayed split arrives -> refused without mutating holdings!
            algo_mixed = PaperExecutionAlgorithm(initial_cash=1_000_000.0)
            algo_mixed.BindPerformanceBinding("rb-mixed")
            algo_mixed._commit_fill(
                "0050.TW",
                next_quantity=1000.0,
                next_cash=1_000_000.0 - 188_650.0,
                execution_price=188.65,
                filled_at="2025-06-10T01:05:00Z",
            )
            algo_mixed._commit_fill(
                "0050.TW",
                next_quantity=1500.0,
                next_cash=1_000_000.0 - 188_650.0 - 500.0 * 47.57,
                execution_price=47.57,
                filled_at="2025-06-19T01:05:00Z",
            )
            mixed_res = algo_mixed.ApplyCorporateAction(
                split_0050, as_of_session="2025-06-20", applied_at="2025-06-20T01:00:00Z"
            )
            self.assertEqual(mixed_res["status"], "refused")
            self.assertEqual(
                mixed_res["reason"], "corporate_action_post_ex_date_fill_preceded_adjustment"
            )
            self.assertEqual(algo_mixed.Portfolio["0050.TW"].Quantity, 1500.0)
            self.assertEqual(algo_mixed.performance_ledger()["applied_corporate_action_ids"], [])

    def test_truncated_reverse_split_factors_00632r_00676r_and_genuine_remainders(self):
        from services.execution.lean_runtime.paper_runtime import (
            paper_account_identity,
            validate_corporate_action_row,
        )

        # Exact published 00632R 2024-12-11 row (7:1 reverse split published as 0.14285714).
        row_00632r = _ca_row(
            symbol="00632R",
            action_type="reverse_split",
            effective_date="2024-12-11",
            previous_close=3.28,
            reference_price=22.96,
            quantity_factor=0.14285714,
            price_factor=22.96 / 3.28,
            halt_start="2024-12-04",
            resume_date="2024-12-11",
        )
        row_00632r["ratio_as_published"] = "0.14285714"
        validated_00632r, err_00632r = validate_corporate_action_row(row_00632r)
        self.assertIsNone(err_00632r)
        self.assertIsNotNone(validated_00632r)
        self.assertEqual(validated_00632r["quantity_factor_numerator"], 1)
        self.assertEqual(validated_00632r["quantity_factor_denominator"], 7)

        # Exact published 00676R 2025-02-19 row (6:1 reverse split published as 0.16666667).
        row_00676r = _ca_row(
            symbol="00676R",
            action_type="reverse_split",
            effective_date="2025-02-19",
            previous_close=2.04,
            reference_price=12.23,
            quantity_factor=0.16666667,
            price_factor=12.23 / 2.04,
            halt_start="2025-02-12",
            resume_date="2025-02-19",
        )
        row_00676r["ratio_as_published"] = "0.16666667"
        validated_00676r, err_00676r = validate_corporate_action_row(row_00676r)
        self.assertIsNone(err_00676r)
        self.assertEqual(validated_00676r["quantity_factor_numerator"], 1)
        self.assertEqual(validated_00676r["quantity_factor_denominator"], 6)

        # 7000 shares of 00632R -> exact 1000 shares, zero fractional remainder, zero spurious cash credit.
        algo = PaperExecutionAlgorithm(initial_cash=1_000_000.0)
        algo.BindPerformanceBinding("rb-00632r-exact")
        algo._commit_fill(
            "00632R.TW",
            next_quantity=7000.0,
            next_cash=1_000_000.0 - 7000.0 * 3.28,
            execution_price=3.28,
            price_as_of="2024-12-03T01:05:00Z",
            filled_at="2024-12-03T01:05:00Z",
        )
        res = algo.ApplyCorporateAction(
            row_00632r, as_of_session="2024-12-11", applied_at="2024-12-11T01:00:00Z"
        )
        self.assertEqual(res["status"], "applied")
        adj = res["adjustments"][0]
        self.assertEqual(adj["quantity_after"], 1000.0)
        self.assertEqual(adj["fractional_remainder"], 0.0)
        self.assertEqual(adj["fractional_cash_credit"], 0.0)
        self.assertEqual(algo.Portfolio["00632R.TW"].Quantity, 1000.0)
        self.assertAlmostEqual(algo._cash, 1_000_000.0 - 7000.0 * 3.28, places=8)
        algo.assert_ledger_reconciliation()

        # Replay equality for 00632R 7000 shares.
        identity = {
            "tenant_id": "default",
            "runtime_id": "rt-00632r",
            "capital_pool_id": "pool-00632r",
            "deployment_mode": "paper",
        }
        fill_00632r = self._fill_event(
            event_id="f-00632r-1",
            binding_id="rb-00632r-exact",
            runtime_id="rt-00632r",
            symbol="00632R.TW",
            fill_qty=7000.0,
            fill_price=3.28,
            created_at="2024-12-03T01:05:00Z",
            ledger_fill_count=1,
            paper_account=identity,
        )
        fill_00632r["capital_pool_id"] = "pool-00632r"
        replay = PaperExecutionAlgorithm._replay_account_fills(
            identity,
            ["rb-00632r-exact"],
            [fill_00632r],
            1_000_000.0,
            corporate_actions=[row_00632r],
            as_of_session="2024-12-11",
        )
        self.assertEqual(replay.Portfolio["00632R.TW"].Quantity, 1000.0)
        self.assertAlmostEqual(replay._cash, algo._cash, places=8)

        # Genuine fractional remainders on 00632R (7001 -> 1000 + 1/7; 1000 -> 142 + 6/7).
        for qty_in, expected_whole, expected_cash in (
            (7001.0, 1000.0, 22.96 / 7.0),
            (1000.0, 142.0, 6.0 * 22.96 / 7.0),
        ):
            with self.subTest(qty_in=qty_in):
                algo_f = PaperExecutionAlgorithm(initial_cash=1_000_000.0)
                algo_f.BindPerformanceBinding("rb-00632r-frac")
                algo_f._commit_fill(
                    "00632R.TW",
                    next_quantity=qty_in,
                    next_cash=1_000_000.0 - qty_in * 3.28,
                    execution_price=3.28,
                    price_as_of="2024-12-03T01:05:00Z",
                    filled_at="2024-12-03T01:05:00Z",
                )
                out = algo_f.ApplyCorporateAction(
                    row_00632r, as_of_session="2024-12-11", applied_at="2024-12-11T01:00:00Z"
                )
                self.assertEqual(out["status"], "applied")
                self.assertEqual(algo_f.Portfolio["00632R.TW"].Quantity, expected_whole)
                self.assertAlmostEqual(out["adjustments"][0]["fractional_cash_credit"], expected_cash, places=8)
                self.assertAlmostEqual(
                    algo_f._cash, 1_000_000.0 - qty_in * 3.28 + expected_cash, places=8
                )
                algo_f.assert_ledger_reconciliation()

        # 6000 shares of 00676R -> exact 1000 shares, zero fractional cash; 6005 -> 1000 + 5/6.
        for qty_in, expected_whole, expected_cash in (
            (6000.0, 1000.0, 0.0),
            (6005.0, 1000.0, 5.0 * 12.23 / 6.0),
        ):
            with self.subTest(sym="00676R", qty_in=qty_in):
                algo_6 = PaperExecutionAlgorithm(initial_cash=1_000_000.0)
                algo_6.BindPerformanceBinding("rb-00676r")
                algo_6._commit_fill(
                    "00676R.TW",
                    next_quantity=qty_in,
                    next_cash=1_000_000.0 - qty_in * 2.04,
                    execution_price=2.04,
                    price_as_of="2025-02-11T01:05:00Z",
                    filled_at="2025-02-11T01:05:00Z",
                )
                out_6 = algo_6.ApplyCorporateAction(
                    row_00676r, as_of_session="2025-02-19", applied_at="2025-02-19T01:00:00Z"
                )
                self.assertEqual(out_6["status"], "applied")
                self.assertEqual(algo_6.Portfolio["00676R.TW"].Quantity, expected_whole)
                self.assertAlmostEqual(out_6["adjustments"][0]["fractional_cash_credit"], expected_cash, places=8)
                algo_6.assert_ledger_reconciliation()

        # Contradictory price evidence does NOT normalize to 1/7; conflicting explicit ratio fails closed.
        unconfirmed = dict(row_00632r, previous_close=None, price_factor=5.0)
        val_unconf, err_unconf = validate_corporate_action_row(unconfirmed)
        self.assertIsNone(err_unconf)
        self.assertNotEqual(val_unconf["quantity_factor_denominator"], 7)

        conflicting = dict(row_00632r, quantity_factor_numerator=1, quantity_factor_denominator=5)
        val_conf, err_conf = validate_corporate_action_row(conflicting)
        self.assertIsNone(val_conf)
        self.assertEqual(err_conf, "corporate_action_conflicting_quantity_ratio")

        # Genuine per-1000 capital reduction decimal (e.g. 600.09275/1000) is preserved, never snapped to 3/5.
        cap_genuine = _ca_row(
            symbol="8059",
            action_type="capital_reduction",
            effective_date="2025-08-18",
            previous_close=13.4,
            reference_price=22.33,
            quantity_factor=0.6000927500000001,
            price_factor=22.33 / 13.4,
            capital_return=0.0,
        )
        cap_genuine["ratio_as_published"] = "600.09275000 股"
        val_cap, err_cap = validate_corporate_action_row(cap_genuine)
        self.assertIsNone(err_cap)
        self.assertNotEqual((val_cap["quantity_factor_numerator"], val_cap["quantity_factor_denominator"]), (3, 5))
        self.assertAlmostEqual(val_cap["quantity_factor"], 0.60009275, places=12)

        # Hosted read-only probe verifies 00632R 7000 -> 1000 exact ratio on account & parked SELL.
        import importlib.machinery
        import importlib.util
        from services.execution.lean_runtime.paper_runtime import paper_account_state_filename
        from services.source_ingestion.corporate_action_reader import persist_verified_actions

        probe_path = Path(__file__).resolve().parents[3] / "acceptance" / "probes" / "paper-corporate-action-quantity"
        loader = importlib.machinery.SourceFileLoader("ca_probe_00632r", str(probe_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        probe_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(probe_mod)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ca_root = tmp_path / "market_data_store"
            state_root = tmp_path / "ledgers"
            state_root.mkdir(parents=True, exist_ok=True)
            persist_verified_actions(ca_root, [row_00632r])
            binding_p = self._account_binding(
                binding_id="rb-qinghe-00632r",
                persona_id="persona-2448c7053e33ea48da47",
            )
            id_p = paper_account_identity(binding_p)
            ledger_p = state_root / paper_account_state_filename(binding_p)
            algo_p = PaperExecutionAlgorithm(initial_cash=1_000_000.0, state_path=str(ledger_p))
            algo_p._paper_account = id_p
            algo_p._binding_lineage = [binding_p["binding_id"]]
            algo_p.BindPerformanceBinding(binding_p["binding_id"])
            algo_p._commit_fill(
                "00632R.TW",
                next_quantity=7000.0,
                next_cash=1_000_000.0 - 7000.0 * 3.28,
                execution_price=3.28,
                price_as_of="2024-12-03T01:05:00Z",
                filled_at="2024-12-03T01:05:00Z",
            )
            algo_p._ledger_started_at = "2024-12-03T01:00:00Z"
            algo_p._first_fill_at = "2024-12-03T01:05:00Z"
            algo_p._last_fill_at = "2024-12-03T01:05:00Z"
            algo_p._persist_state()
            res_p = algo_p.ApplyCorporateAction(
                row_00632r, as_of_session="2024-12-11", applied_at="2024-12-11T01:00:00Z"
            )
            self.assertEqual(res_p["status"], "applied")
            self.assertEqual(algo_p.Portfolio["00632R.TW"].Quantity, 1000.0)
            fill_p = self._fill_event(
                event_id="f-probe-00632r",
                binding_id=binding_p["binding_id"],
                runtime_id=binding_p["runtime_id"],
                symbol="00632R.TW",
                fill_qty=7000.0,
                fill_price=3.28,
                created_at="2024-12-03T01:05:00Z",
                ledger_fill_count=1,
                paper_account=id_p,
            )
            snapshot = {
                "bindings": [binding_p],
                "histories": {
                    binding_p["runtime_id"]: {
                        "complete": True,
                        "initial_cash": 1_000_000.0,
                        "events": [fill_p],
                    }
                },
                "parked_decisions": {
                    binding_p["binding_id"]: [
                        {
                            "decision_id": "dec-00632r-7000",
                            "pending": {
                                "symbol": "00632R.TW",
                                "plan": {"decision_day": "2024-12-03", "target_day": "2024-12-11"},
                                "decision_out": {"action": "SELL", "quantity": 7000},
                            },
                            "settled": {
                                "status": "released",
                                "original_quantity": 7000,
                                "converted_quantity": 1000,
                            },
                        }
                    ]
                },
            }
            code, report = probe_mod.audit(snapshot, state_root, ca_root, as_of_session="2024-12-11")
            self.assertEqual(code, 0, report)
            self.assertEqual(report["status"], "passed")

    def test_legacy_position_without_sessions_refuses_until_verified_fill_recovery(self):
        from services.execution.lean_runtime.paper_runtime import paper_account_identity

        split_0050 = _ca_row()
        binding = {
            "binding_id": "rb-legacy-ent",
            "runtime_id": "rt-legacy-ent",
            "capital_pool_id": "pool-legacy-ent",
            "deployment_mode": "paper",
            "status": "active",
            "metadata": {"tenant_id": "default", "persona_id": "persona-legacy-ent"},
        }
        identity = paper_account_identity(binding)

        # Case 1 (exact review reproduction): legacy state bought 2317 on 2025-06-10 and 0050 on 2025-06-19
        # (after 2025-06-18 split); serialized instrument_positions omit opened_session/last_fill_session.
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "legacy_post_split.json"
            algo = PaperExecutionAlgorithm(initial_cash=1_000_000.0, state_path=str(ledger_path))
            algo.BindPerformanceBinding(binding["binding_id"])
            algo._commit_fill(
                "2317.TW",
                next_quantity=1000.0,
                next_cash=1_000_000.0 - 150_000.0,
                execution_price=150.0,
                price_as_of="2025-06-10T01:05:00Z",
                filled_at="2025-06-10T01:05:00Z",
            )
            algo._commit_fill(
                "0050.TW",
                next_quantity=1000.0,
                next_cash=850_000.0 - 47_570.0,
                execution_price=47.57,
                price_as_of="2025-06-19T01:05:00Z",
                filled_at="2025-06-19T01:05:00Z",
            )
            # Strip opened_session/last_fill_session to simulate valid pre-upgrade state file.
            raw_state = json.loads(ledger_path.read_text(encoding="utf-8"))
            raw_state["ledger_started_at"] = "2025-06-01T00:00:00Z"
            for pos in raw_state.get("instrument_positions") or []:
                pos.pop("opened_session", None)
                pos.pop("last_fill_session", None)
            ledger_path.write_text(json.dumps(raw_state), encoding="utf-8")

            reloaded = PaperExecutionAlgorithm(state_path=str(ledger_path))
            self.assertIsNone(reloaded.performance_ledger()["state_load_error"])
            # Without verified fill recovery, ApplyCorporateAction MUST refuse fail-closed (never split 0050 to 4000).
            refused = reloaded.ApplyCorporateAction(
                split_0050, as_of_session="2025-06-20", applied_at="2025-06-20T01:00:00Z"
            )
            self.assertEqual(refused["status"], "refused")
            self.assertEqual(refused["reason"], "corporate_action_legacy_position_entitlement_unknown")
            self.assertEqual(reloaded.Portfolio["0050.TW"].Quantity, 1000.0)
            self.assertEqual(reloaded.performance_ledger()["applied_corporate_action_ids"], [])

            # Adding a later fill to a legacy position with opened_session=None must NOT forge opened_session.
            reloaded_add = PaperExecutionAlgorithm(state_path=str(ledger_path))
            reloaded_add._commit_fill(
                "0050.TW",
                next_quantity=1200.0,
                next_cash=reloaded_add._cash - 200.0 * 48.0,
                execution_price=48.0,
                price_as_of="2025-06-20T01:05:00Z",
                filled_at="2025-06-20T01:05:00Z",
            )
            pos_add = next(p for p in reloaded_add._instrument_positions.values() if p["symbol"] == "0050.TW")
            self.assertIsNone(pos_add.get("opened_session"))
            self.assertEqual(pos_add.get("last_fill_session"), "2025-06-20")

            # Recover per-symbol entitlement via BindPerformanceAccount from verified fills.
            fills = [
                self._fill_event(
                    event_id="f-leg-1",
                    binding_id=binding["binding_id"],
                    runtime_id=binding["runtime_id"],
                    symbol="2317.TW",
                    fill_qty=1000.0,
                    fill_price=150.0,
                    created_at="2025-06-10T01:05:00Z",
                    ledger_fill_count=1,
                    paper_account=identity,
                ),
                self._fill_event(
                    event_id="f-leg-2",
                    binding_id=binding["binding_id"],
                    runtime_id=binding["runtime_id"],
                    symbol="0050.TW",
                    fill_qty=1000.0,
                    fill_price=47.57,
                    created_at="2025-06-19T01:05:00Z",
                    ledger_fill_count=2,
                    paper_account=identity,
                ),
            ]
            for f in fills:
                f["capital_pool_id"] = binding["capital_pool_id"]
            ok = reloaded.BindPerformanceAccount(
                binding,
                [binding],
                history={
                    "complete": True,
                    "initial_cash": 1_000_000.0,
                    "paper_account": identity,
                    "binding_lineage": [binding["binding_id"]],
                    "events": fills,
                    "corporate_actions": [split_0050],
                },
            )
            self.assertTrue(ok, reloaded.performance_ledger())
            pos_0050 = next(p for p in reloaded._instrument_positions.values() if p["symbol"] == "0050.TW")
            self.assertEqual(pos_0050["opened_session"], "2025-06-19")
            self.assertEqual(pos_0050["last_fill_session"], "2025-06-19")

            after_rec = reloaded.ApplyCorporateAction(
                split_0050, as_of_session="2025-06-20", applied_at="2025-06-20T01:00:00Z"
            )
            self.assertEqual(after_rec["status"], "not_entitled")
            self.assertEqual(reloaded.Portfolio["0050.TW"].Quantity, 1000.0)

            # Live/replay equality and restart persistence.
            replay = PaperExecutionAlgorithm._replay_account_fills(
                identity,
                [binding["binding_id"]],
                fills,
                1_000_000.0,
                corporate_actions=[split_0050],
                as_of_session="2025-06-20",
            )
            self.assertEqual(replay.Portfolio["0050.TW"].Quantity, reloaded.Portfolio["0050.TW"].Quantity)
            self.assertAlmostEqual(replay._cash, reloaded._cash, places=6)
            self.assertEqual(
                replay.performance_ledger()["applied_corporate_action_ids"],
                reloaded.performance_ledger()["applied_corporate_action_ids"],
            )
            restarted = PaperExecutionAlgorithm(state_path=str(ledger_path))
            pos_restarted = next(p for p in restarted._instrument_positions.values() if p["symbol"] == "0050.TW")
            self.assertEqual(pos_restarted["opened_session"], "2025-06-19")

        # Case 2 (converse): legacy state bought 0050 BEFORE split (2025-06-10) and 2317 AFTER (2025-06-19).
        with tempfile.TemporaryDirectory() as tmp:
            ledger_path = Path(tmp) / "legacy_pre_split.json"
            algo2 = PaperExecutionAlgorithm(initial_cash=1_000_000.0, state_path=str(ledger_path))
            algo2.BindPerformanceBinding(binding["binding_id"])
            algo2._commit_fill(
                "0050.TW",
                next_quantity=1000.0,
                next_cash=1_000_000.0 - 188_650.0,
                execution_price=188.65,
                price_as_of="2025-06-10T01:05:00Z",
                filled_at="2025-06-10T01:05:00Z",
            )
            algo2._commit_fill(
                "2317.TW",
                next_quantity=1000.0,
                next_cash=811_350.0 - 150_000.0,
                execution_price=150.0,
                price_as_of="2025-06-19T01:05:00Z",
                filled_at="2025-06-19T01:05:00Z",
            )
            raw_state2 = json.loads(ledger_path.read_text(encoding="utf-8"))
            raw_state2["ledger_started_at"] = "2025-06-01T00:00:00Z"
            for pos in raw_state2.get("instrument_positions") or []:
                pos.pop("opened_session", None)
                pos.pop("last_fill_session", None)
            ledger_path.write_text(json.dumps(raw_state2), encoding="utf-8")

            reloaded2 = PaperExecutionAlgorithm(state_path=str(ledger_path))
            refused2 = reloaded2.ApplyCorporateAction(
                split_0050, as_of_session="2025-06-20", applied_at="2025-06-20T01:00:00Z"
            )
            self.assertEqual(refused2["status"], "refused")
            self.assertEqual(refused2["reason"], "corporate_action_legacy_position_entitlement_unknown")

            fills2 = [
                self._fill_event(
                    event_id="f-leg2-1",
                    binding_id=binding["binding_id"],
                    runtime_id=binding["runtime_id"],
                    symbol="0050.TW",
                    fill_qty=1000.0,
                    fill_price=188.65,
                    created_at="2025-06-10T01:05:00Z",
                    ledger_fill_count=1,
                    paper_account=identity,
                ),
                self._fill_event(
                    event_id="f-leg2-2",
                    binding_id=binding["binding_id"],
                    runtime_id=binding["runtime_id"],
                    symbol="2317.TW",
                    fill_qty=1000.0,
                    fill_price=150.0,
                    created_at="2025-06-19T01:05:00Z",
                    ledger_fill_count=2,
                    paper_account=identity,
                ),
            ]
            for f in fills2:
                f["capital_pool_id"] = binding["capital_pool_id"]
            ok2 = reloaded2.BindPerformanceAccount(
                binding,
                [binding],
                history={
                    "complete": True,
                    "initial_cash": 1_000_000.0,
                    "paper_account": identity,
                    "binding_lineage": [binding["binding_id"]],
                    "events": fills2,
                    "corporate_actions": [split_0050],
                },
            )
            self.assertTrue(ok2)
            applied2 = reloaded2.ApplyCorporateAction(
                split_0050, as_of_session="2025-06-20", applied_at="2025-06-20T01:00:00Z"
            )
            self.assertEqual(applied2["status"], "applied")
            self.assertEqual(reloaded2.Portfolio["0050.TW"].Quantity, 4000.0)
            replay2 = PaperExecutionAlgorithm._replay_account_fills(
                identity,
                [binding["binding_id"]],
                fills2,
                1_000_000.0,
                corporate_actions=[split_0050],
                as_of_session="2025-06-20",
            )
            self.assertEqual(replay2.Portfolio["0050.TW"].Quantity, reloaded2.Portfolio["0050.TW"].Quantity)
            self.assertAlmostEqual(replay2._cash, reloaded2._cash, places=6)
            self.assertEqual(
                replay2.performance_ledger()["applied_corporate_action_ids"],
                reloaded2.performance_ledger()["applied_corporate_action_ids"],
            )

    def test_corporate_action_crash_at_publish_entry_recovers_pending_event_and_matches_replay_projection(self):
        from services.execution.lean_runtime.paper_runtime import (
            CORPORATE_ACTION_ADJUSTED_EVENT_TYPE,
            RuntimeTelemetryEmitter,
            paper_account_identity,
            paper_account_state_filename,
        )
        from services.source_ingestion.corporate_action_reader import persist_verified_actions
        from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

        schema_path = Path(__file__).resolve().parents[2] / "telemetry" / "telemetry_event.schema.json"
        telemetry_schema = json.loads(schema_path.read_text(encoding="utf-8"))
        import jsonschema

        split_0050 = _ca_row()
        binding = {
            **self._account_binding(
                binding_id="rb-ca-crash-publish",
                runtime_id="rt-ca-crash-publish",
                persona_id="persona-ca-crash-publish",
            ),
            "artifact_id": "art-ca-crash",
            "artifact_version": "1.0.0",
            "plan_id": "plan-ca-crash",
            "persona_capital_binding_id": "pcb-ca-crash",
        }
        identity = paper_account_identity(binding)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ca_root = tmp_path / "market_data_store"
            persist_verified_actions(ca_root, [split_0050])
            ledger_path = tmp_path / "ledgers" / paper_account_state_filename(binding)
            ledger_path.parent.mkdir(parents=True, exist_ok=True)

            # Persist a valid pre-ex-date BUY 1000 0050.TW @ 188.65 with durable_fill_publication=True.
            seed = PaperExecutionAlgorithm(
                initial_cash=1_000_000.0,
                state_path=str(ledger_path),
                durable_fill_publication=True,
            )
            seed._paper_account = identity
            seed._binding_lineage = [binding["binding_id"]]
            seed.BindPerformanceBinding(binding["binding_id"])
            seed._commit_fill(
                "0050.TW",
                next_quantity=1000.0,
                next_cash=1_000_000.0 - 1000.0 * 188.65,
                cost_delta=0.0,
                execution_price=188.65,
                price_as_of="2025-06-10T01:05:00Z",
                filled_at="2025-06-10T01:05:00Z",
            )
            seed._ledger_started_at = "2025-06-10T01:00:00Z"
            seed._first_fill_at = "2025-06-10T01:05:00Z"
            seed._last_fill_at = "2025-06-10T01:05:00Z"
            seed._persist_state()

            delivered_payloads = []
            projection_store = RuntimeSummaryProjectionStore(
                path=tmp_path / "runtime_summary.json",
            )

            # Seed canonical BUY fill into RuntimeSummaryProjectionStore.
            buy_fill_payload = {
                "event_id": "11111111-1111-4111-8111-111111111111",
                "event_type": "paper_fill_simulated",
                "created_at": "2025-06-10T01:05:00Z",
                "execution_mode": "paper",
                "environment": "paper",
                "deployment_stage": "paper",
                "binding_id": binding["binding_id"],
                "runtime_id": binding["runtime_id"],
                "capital_pool_id": binding["capital_pool_id"],
                "artifact_id": binding["artifact_id"],
                "artifact_version": binding["artifact_version"],
                "plan_id": binding["plan_id"],
                "persona_capital_binding_id": binding["persona_capital_binding_id"],
                "tenant_id": "default",
                "authority_refs": {"persona_id": "persona-ca-crash-publish"},
                "target": {
                    "registry_id": binding["artifact_id"],
                    "strategy_id": "strat-ca-crash",
                    "artifact_version": binding["artifact_version"],
                    "artifact_type": "execution_bundle",
                    "promotion_state": "paper",
                },
                "metrics": {
                    "fill_quantity": 1000.0,
                    "fill_price": 188.65,
                    "action": "market_order",
                    "submitted_to_broker": False,
                },
                "metadata": {
                    "symbol": "0050.TW",
                    "side": "BUY",
                    "ledger_committed": True,
                    "ledger_fill_count": 1,
                    "fee": 0.0,
                    "tax": 0.0,
                    "ledger_cash": 1_000_000.0 - 1000.0 * 188.65,
                    "ledger_initial_cash": 1_000_000.0,
                    "position_quantity": 1000.0,
                    "paper_account": dict(identity),
                },
            }
            jsonschema.validate(buy_fill_payload, telemetry_schema)
            projection_store.project_event(buy_fill_payload)

            def _make_service(deliver_ok: bool = True) -> PaperRuntimeService:
                runtime_ident = RuntimeIdentity.from_env(
                    {
                        "PANTHEON_RUNTIME_ROLE": "pantheon-paper-execution-runtime",
                        "PANTHEON_RUNTIME_MODE": "paper",
                        "PANTHEON_RUNTIME_ID": binding["runtime_id"],
                        "PANTHEON_RUNTIME_BINDING_ID": binding["binding_id"],
                        "PANTHEON_CAPITAL_POOL_ID": binding["capital_pool_id"],
                        "PANTHEON_PERSONA_ID": "persona-ca-crash-publish",
                        "PANTHEON_TELEMETRY_URL": "http://telemetry.local",
                    }
                )
                rm_client = _FakeRuntimeManagerClient([binding])
                resolver = RuntimeBindingResolver(
                    rm_client,
                    binding["runtime_id"],
                    runtime_binding_id=binding["binding_id"],
                )
                emitter = RuntimeTelemetryEmitter(runtime_ident, resolver)

                def _fake_emit_payload(payload) -> bool:
                    if not deliver_ok:
                        return False
                    copied = json.loads(json.dumps(dict(payload)))
                    copied.setdefault("tenant_id", "default")
                    delivered_payloads.append(copied)
                    if copied.get("event_type") == CORPORATE_ACTION_ADJUSTED_EVENT_TYPE:
                        jsonschema.validate(copied, telemetry_schema)
                        projection_store.project_event(copied)
                    return True

                emitter.emit_payload = _fake_emit_payload  # type: ignore[method-assign]
                with patch.dict(
                    os.environ,
                    {
                        "PANTHEON_PERFORMANCE_STATE_PATH": str(ledger_path),
                        "PANTHEON_PAPER_ACCOUNT_LEDGER": "false",
                    },
                    clear=False,
                ):
                    svc = PaperRuntimeService(
                        store=InMemoryPendingSignalStore([]),
                        identity=runtime_ident,
                        runtime_manager_client=rm_client,
                        telemetry_emitter=emitter,
                        lifecycle_outbox_path=tmp_path / "lifecycle.json",
                        corporate_action_root=ca_root,
                        capital_pool_reader=lambda _pid: {
                            **TEST_POOL_RECORD,
                            "pool_id": binding["capital_pool_id"],
                            "budget": 1_000_000.0,
                        },
                    )
                ex_now = datetime(2025, 6, 18, 1, 0, tzinfo=timezone.utc)
                svc._valuation_now = lambda: ex_now
                svc._algo.Time = ex_now
                return svc

            # Fault injection: KeyboardInterrupt at entry to _publish after atomic adjustment commit.
            crashed = _make_service(deliver_ok=True)
            with patch.object(crashed._algo, "_publish", side_effect=KeyboardInterrupt("simulated crash")):
                with self.assertRaises(KeyboardInterrupt):
                    crashed._algo.ApplyCorporateAction(
                        split_0050,
                        as_of_session="2025-06-18",
                        applied_at="2025-06-18T01:00:00Z",
                    )

            # Verify disk state atomically holds adjusted holdings, applied_id, AND pending publication.
            disk_after_crash = json.loads(ledger_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_after_crash["holdings"]["0050.TW"], 4000.0)
            self.assertEqual(
                disk_after_crash["applied_corporate_action_ids"],
                [split_0050["action_id"]],
            )
            self.assertEqual(len(disk_after_crash["pending_fill_publications"]), 1)
            staged_record = disk_after_crash["pending_fill_publications"][0]
            self.assertEqual(staged_record["event_type"], CORPORATE_ACTION_ADJUSTED_EVENT_TYPE)
            self.assertEqual(staged_record["metadata"]["action_id"], split_0050["action_id"])
            self.assertEqual(staged_record["metadata"]["quantity_before"], 1000.0)
            self.assertEqual(staged_record["metadata"]["quantity_after"], 4000.0)
            self.assertEqual(
                [p for p in delivered_payloads if p.get("event_type") == CORPORATE_ACTION_ADJUSTED_EVENT_TYPE],
                [],
            )

            # Restart: ledger reloads cleanly with pending CA publication intact; retry returns already_applied.
            restarted = _make_service(deliver_ok=True)
            self.assertIsNone(restarted._algo.performance_ledger()["state_load_error"])
            self.assertEqual(restarted._algo.Portfolio["0050.TW"].Quantity, 4000.0)
            self.assertEqual(len(restarted._algo.pending_fill_publications()), 1)
            retry_res = restarted._algo.ApplyCorporateAction(
                split_0050,
                as_of_session="2025-06-18",
                applied_at="2025-06-18T01:00:00Z",
            )
            self.assertEqual(retry_res["status"], "already_applied")
            self.assertEqual(len(restarted._algo.pending_fill_publications()), 1)

            # Drain replays pending CA publication once and acks; second drain is a no-op.
            restarted.drain_once()
            restarted.drain_once()
            self.assertEqual(restarted.snapshot()["pending_fill_publication_count"], 0)
            self.assertEqual(restarted._algo.Portfolio["0050.TW"].Quantity, 4000.0)
            ca_delivered = [
                p for p in delivered_payloads
                if p.get("event_type") == CORPORATE_ACTION_ADJUSTED_EVENT_TYPE
            ]
            self.assertEqual(len(ca_delivered), 1)
            self.assertEqual(ca_delivered[0]["event_id"], staged_record["event_id"])
            disk_after_replay = json.loads(ledger_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_after_replay["pending_fill_publications"], [])

            # Replay from delivered canonical events (buy fill + recovered CA event) equals live ledger.
            live = restarted._algo.performance_ledger()
            replay = PaperExecutionAlgorithm._replay_account_fills(
                identity,
                [binding["binding_id"]],
                [buy_fill_payload, ca_delivered[0]],
                1_000_000.0,
                as_of_session="2025-06-18",
            )
            self.assertEqual(replay.Portfolio["0050.TW"].Quantity, 4000.0)
            self.assertAlmostEqual(replay._cash, live["cash"], places=6)
            self.assertEqual(
                replay.performance_ledger()["applied_corporate_action_ids"],
                live["applied_corporate_action_ids"],
            )
            # Positions, cost and cash come only from the book the runtime publishes (account_facts).
            projection_store.project_event({
                **{k: buy_fill_payload[k] for k in ("tenant_id", "runtime_id", "binding_id", "deployment_stage",
                                                    "environment") if k in buy_fill_payload},
                "event_id": "evt-state-after-ca", "event_type": "runtime_state_snapshot",
                "created_at": "2025-06-18T02:00:00Z", "metrics": {"state_snapshot": 1},
                "metadata": {"account_facts": restarted._account_facts()},
            })
            summary = projection_store.get(binding["runtime_id"], tenant_id="default")
            self.assertIsNotNone(summary)
            self.assertEqual(len(summary["positions"]), 1)
            self.assertEqual(summary["positions"][0]["symbol"], "0050.TW")
            self.assertEqual(summary["positions"][0]["quantity"], 4000.0)
            self.assertAlmostEqual(summary["positions"][0]["average_price"], 47.16, places=4)
            self.assertAlmostEqual(summary["ledger_cash"], live["cash"], places=6)
            projection_store.close()

    def test_corporate_action_staging_persistence_failure_rolls_back_and_recovers_on_restart(self):
        from services.execution.lean_runtime.paper_runtime import (
            CORPORATE_ACTION_ADJUSTED_EVENT_TYPE,
            RuntimeTelemetryEmitter,
            paper_account_identity,
            paper_account_state_filename,
        )
        from services.source_ingestion.corporate_action_reader import persist_verified_actions
        from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore

        schema_path = Path(__file__).resolve().parents[2] / "telemetry" / "telemetry_event.schema.json"
        telemetry_schema = json.loads(schema_path.read_text(encoding="utf-8"))
        import jsonschema

        split_0050 = _ca_row()
        binding = {
            **self._account_binding(
                binding_id="rb-ca-stage-fail",
                runtime_id="rt-ca-stage-fail",
                persona_id="persona-ca-stage-fail",
            ),
            "artifact_id": "art-ca-stage",
            "artifact_version": "1.0.0",
            "plan_id": "plan-ca-stage",
            "persona_capital_binding_id": "pcb-ca-stage",
        }
        identity = paper_account_identity(binding)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ca_root = tmp_path / "market_data_store"
            persist_verified_actions(ca_root, [split_0050])
            ledger_path = tmp_path / "ledgers" / paper_account_state_filename(binding)
            ledger_path.parent.mkdir(parents=True, exist_ok=True)

            seed = PaperExecutionAlgorithm(
                initial_cash=1_000_000.0,
                state_path=str(ledger_path),
                durable_fill_publication=True,
            )
            seed._paper_account = identity
            seed._binding_lineage = [binding["binding_id"]]
            seed.BindPerformanceBinding(binding["binding_id"])
            seed._commit_fill(
                "0050.TW",
                next_quantity=1000.0,
                next_cash=1_000_000.0 - 1000.0 * 188.65,
                cost_delta=0.0,
                execution_price=188.65,
                price_as_of="2025-06-10T01:05:00Z",
                filled_at="2025-06-10T01:05:00Z",
            )
            seed._ledger_started_at = "2025-06-10T01:00:00Z"
            seed._first_fill_at = "2025-06-10T01:05:00Z"
            seed._last_fill_at = "2025-06-10T01:05:00Z"
            seed._persist_state()

            delivered_payloads = []
            projection_store = RuntimeSummaryProjectionStore(
                path=tmp_path / "runtime_summary.json",
            )
            buy_fill_payload = {
                "event_id": "22222222-2222-4222-8222-222222222222",
                "event_type": "paper_fill_simulated",
                "created_at": "2025-06-10T01:05:00Z",
                "execution_mode": "paper",
                "environment": "paper",
                "deployment_stage": "paper",
                "binding_id": binding["binding_id"],
                "runtime_id": binding["runtime_id"],
                "capital_pool_id": binding["capital_pool_id"],
                "artifact_id": binding["artifact_id"],
                "artifact_version": binding["artifact_version"],
                "plan_id": binding["plan_id"],
                "persona_capital_binding_id": binding["persona_capital_binding_id"],
                "tenant_id": "default",
                "authority_refs": {"persona_id": "persona-ca-stage-fail"},
                "target": {
                    "registry_id": binding["artifact_id"],
                    "strategy_id": "strat-ca-stage",
                    "artifact_version": binding["artifact_version"],
                    "artifact_type": "execution_bundle",
                    "promotion_state": "paper",
                },
                "metrics": {
                    "fill_quantity": 1000.0,
                    "fill_price": 188.65,
                    "action": "market_order",
                    "submitted_to_broker": False,
                },
                "metadata": {
                    "symbol": "0050.TW",
                    "side": "BUY",
                    "ledger_committed": True,
                    "ledger_fill_count": 1,
                    "fee": 0.0,
                    "tax": 0.0,
                    "ledger_cash": 1_000_000.0 - 1000.0 * 188.65,
                    "ledger_initial_cash": 1_000_000.0,
                    "position_quantity": 1000.0,
                    "paper_account": dict(identity),
                },
            }
            jsonschema.validate(buy_fill_payload, telemetry_schema)
            projection_store.project_event(buy_fill_payload)

            def _make_service(deliver_ok: bool = True) -> PaperRuntimeService:
                runtime_ident = RuntimeIdentity.from_env(
                    {
                        "PANTHEON_RUNTIME_ROLE": "pantheon-paper-execution-runtime",
                        "PANTHEON_RUNTIME_MODE": "paper",
                        "PANTHEON_RUNTIME_ID": binding["runtime_id"],
                        "PANTHEON_RUNTIME_BINDING_ID": binding["binding_id"],
                        "PANTHEON_CAPITAL_POOL_ID": binding["capital_pool_id"],
                        "PANTHEON_PERSONA_ID": "persona-ca-stage-fail",
                        "PANTHEON_TELEMETRY_URL": "http://telemetry.local",
                    }
                )
                rm_client = _FakeRuntimeManagerClient([binding])
                resolver = RuntimeBindingResolver(
                    rm_client,
                    binding["runtime_id"],
                    runtime_binding_id=binding["binding_id"],
                )
                emitter = RuntimeTelemetryEmitter(runtime_ident, resolver)

                def _fake_emit_payload(payload) -> bool:
                    if not deliver_ok:
                        return False
                    copied = json.loads(json.dumps(dict(payload)))
                    copied.setdefault("tenant_id", "default")
                    delivered_payloads.append(copied)
                    if copied.get("event_type") == CORPORATE_ACTION_ADJUSTED_EVENT_TYPE:
                        jsonschema.validate(copied, telemetry_schema)
                        projection_store.project_event(copied)
                    return True

                emitter.emit_payload = _fake_emit_payload  # type: ignore[method-assign]
                with patch.dict(
                    os.environ,
                    {
                        "PANTHEON_PERFORMANCE_STATE_PATH": str(ledger_path),
                        "PANTHEON_PAPER_ACCOUNT_LEDGER": "false",
                    },
                    clear=False,
                ):
                    svc = PaperRuntimeService(
                        store=InMemoryPendingSignalStore([]),
                        identity=runtime_ident,
                        runtime_manager_client=rm_client,
                        telemetry_emitter=emitter,
                        lifecycle_outbox_path=tmp_path / "lifecycle.json",
                        corporate_action_root=ca_root,
                        capital_pool_reader=lambda _pid: {
                            **TEST_POOL_RECORD,
                            "pool_id": binding["capital_pool_id"],
                            "budget": 1_000_000.0,
                        },
                    )
                ex_now = datetime(2025, 6, 18, 1, 0, tzinfo=timezone.utc)
                svc._valuation_now = lambda: ex_now
                svc._algo.Time = ex_now
                return svc

            # Phase 1: Fault-inject staging/commit persistence failure on the account ledger write.
            from services.execution.lean_runtime.paper_runtime import atomic_write_text as _real_atomic_write_text

            def _fail_ledger_write(path, content, **kwargs):
                if Path(path) == ledger_path:
                    raise OSError("ENOSPC: simulated staging persistence failure")
                return _real_atomic_write_text(path, content, **kwargs)

            svc_disk_fail = _make_service(deliver_ok=True)
            with patch(
                "services.execution.lean_runtime.paper_runtime.atomic_write_text",
                side_effect=_fail_ledger_write,
            ):
                svc_disk_fail.drain_once()

            self.assertEqual(svc_disk_fail.snapshot()["status"], "degraded")
            self.assertIn("paper corporate action persistence failed", svc_disk_fail._last_error or "")
            # Full rollback in memory AND untouched disk state: no partial adjustment, no applied_id, no event.
            self.assertEqual(svc_disk_fail._algo.Portfolio["0050.TW"].Quantity, 1000.0)
            self.assertEqual(svc_disk_fail._algo.performance_ledger()["applied_corporate_action_ids"], [])
            self.assertEqual(svc_disk_fail._algo.pending_fill_publications(), [])
            disk_after_stage_fail = json.loads(ledger_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_after_stage_fail["holdings"]["0050.TW"], 1000.0)
            self.assertEqual(disk_after_stage_fail.get("applied_corporate_action_ids", []), [])
            self.assertEqual(disk_after_stage_fail["pending_fill_publications"], [])
            self.assertEqual(
                [p for p in delivered_payloads if p.get("event_type") == CORPORATE_ACTION_ADJUSTED_EVENT_TYPE],
                [],
            )

            # Phase 2: Restart with writable disk, but telemetry delivery fails (event stays durably pending).
            svc_telem_down = _make_service(deliver_ok=False)
            svc_telem_down.drain_once()
            self.assertEqual(svc_telem_down._algo.Portfolio["0050.TW"].Quantity, 4000.0)
            self.assertEqual(
                svc_telem_down._algo.performance_ledger()["applied_corporate_action_ids"],
                [split_0050["action_id"]],
            )
            self.assertEqual(svc_telem_down.snapshot()["pending_fill_publication_count"], 1)
            self.assertIsNotNone(svc_telem_down.snapshot()["fill_publication_error"])
            self.assertEqual(
                [p for p in delivered_payloads if p.get("event_type") == CORPORATE_ACTION_ADJUSTED_EVENT_TYPE],
                [],
            )

            # Phase 3: Restart with telemetry build failure -> still retains pending event (never silently acked).
            svc_build_fail = _make_service(deliver_ok=True)
            self.assertIsNone(svc_build_fail._algo.performance_ledger()["state_load_error"])
            self.assertEqual(len(svc_build_fail._algo.pending_fill_publications()), 1)
            with patch.object(svc_build_fail._telemetry, "build_event", return_value=None):
                svc_build_fail.drain_once()
            self.assertEqual(svc_build_fail.snapshot()["pending_fill_publication_count"], 1)
            self.assertIn("payload build failed", svc_build_fail.snapshot()["fill_publication_error"] or "")

            # Phase 4: Restart with healthy telemetry; replays exactly one event, never double-adjusts.
            svc_recovered = _make_service(deliver_ok=True)
            self.assertIsNone(svc_recovered._algo.performance_ledger()["state_load_error"])
            self.assertEqual(len(svc_recovered._algo.pending_fill_publications()), 1)
            svc_recovered.drain_once()
            svc_recovered.drain_once()
            self.assertEqual(svc_recovered.snapshot()["pending_fill_publication_count"], 0)
            self.assertIsNone(svc_recovered.snapshot()["fill_publication_error"])
            self.assertEqual(svc_recovered._algo.Portfolio["0050.TW"].Quantity, 4000.0)
            ca_delivered = [
                p for p in delivered_payloads
                if p.get("event_type") == CORPORATE_ACTION_ADJUSTED_EVENT_TYPE
            ]
            self.assertEqual(len(ca_delivered), 1)

            # Replay from delivered canonical events (buy fill + recovered CA event) equals live ledger.
            live = svc_recovered._algo.performance_ledger()
            replay = PaperExecutionAlgorithm._replay_account_fills(
                identity,
                [binding["binding_id"]],
                [buy_fill_payload, ca_delivered[0]],
                1_000_000.0,
                as_of_session="2025-06-18",
            )
            self.assertEqual(replay.Portfolio["0050.TW"].Quantity, 4000.0)
            self.assertAlmostEqual(replay._cash, live["cash"], places=6)
            # Positions, cost and cash come only from the book the runtime publishes (account_facts).
            projection_store.project_event({
                **{k: buy_fill_payload[k] for k in ("tenant_id", "runtime_id", "binding_id", "deployment_stage",
                                                    "environment") if k in buy_fill_payload},
                "event_id": "evt-state-after-ca", "event_type": "runtime_state_snapshot",
                "created_at": "2025-06-18T02:00:00Z", "metrics": {"state_snapshot": 1},
                "metadata": {"account_facts": svc_recovered._account_facts()},
            })
            summary = projection_store.get(binding["runtime_id"], tenant_id="default")
            self.assertIsNotNone(summary)
            self.assertEqual(len(summary["positions"]), 1)
            self.assertEqual(summary["positions"][0]["symbol"], "0050.TW")
            self.assertEqual(summary["positions"][0]["quantity"], 4000.0)
            self.assertAlmostEqual(summary["positions"][0]["average_price"], 47.16, places=4)
            self.assertAlmostEqual(summary["ledger_cash"], live["cash"], places=6)
            projection_store.close()






class TestPaperPoolDrawdownLadder(unittest.TestCase):
    """PAPER-POOL-DRAWDOWN-LADDER-20261205: halved at warn, reduce_only at risk_off, close legs always pass.

    Book shapes replay the hosted books of 2026-12-04 (Qinghe 2330 x6, Chengchuan 2317 x45, Hengyue flat). The exact
    hosted cash and equity of that day are not readable from a worker worktree, so cash, marks and peak are fixtures
    named here: budget 100,000 TWD, 2330 marked 1,000, 2317 marked 221.
    """

    _harness = TestPaperSizingBoundRiskPolicySubmissionRecheck
    _observed_historical_inline_v1_policy_dict = _harness._observed_historical_inline_v1_policy_dict
    _make_2317_algo = _harness._make_2317_algo

    LADDER = {"warn": 0.05, "risk_off": 0.10}

    def _algo(self, *, gross=0.6, ladder=None):
        events: list = []
        algo, pool_rec = self._make_2317_algo(events, policy_dict={
            "version": "2.0", "gross_limit": gross, "net_limit": gross, "max_leverage": gross,
            "drawdown_actions": dict(ladder or self.LADDER)})
        return algo, pool_rec, events

    def _signal(self, algo, underlying, price, side, units, *, reason="long_cash"):
        decision = f"dec-ladder-{underlying}-{side}-{units}-{reason}"
        algo.SetCurrentSignalContext({
            "decision_id": decision, "instrument_id": f"eq:{underlying}", "kind": "cash_share",
            "underlying": underlying, "market_price": float(price),
            "market_price_as_of": "2026-12-04T05:30:00Z", "market_price_source": f"source-ingest://snapshots/{underlying}",
            "reason_code": reason, "recheck_sizing_at_submission": reason != "close_leg" or None,
            "expression_decision": {"decision_id": decision, "instrument_id": f"eq:{underlying}", "side": side,
                                    "units": units, "reason_code": reason},
        })

    def _order(self, algo, events, underlying, price, side, units, *, reason="long_cash", sig=None):
        self._signal(algo, underlying, price, side, units, reason=reason)
        algo.SubmitTaiwanBrokerOrder(
            f"{underlying}.TW", signal_id=sig or f"sig-ladder-{underlying}-{side}-{units}-{reason}-{len(events)}",
            side=side, quantity=units, quantity_type="SHARES", action=side.upper())
        return events[-1]

    def _seed_ladder(self, algo, state, peak, trigger_peak=None):
        policy = algo._resolve_active_risk_policy()
        from services.capital.risk_policy import drawdown_ladder_policy_key
        algo._drawdown_ladder = {"state": state, "peak": peak, "trigger_peak": trigger_peak,
                                 "policy_key": drawdown_ladder_policy_key(policy), "as_of": None,
                                 "last_event_day": None}

    def test_normal_state_sizes_against_the_full_policy_limit(self):
        algo, _, events = self._algo()
        self._order(algo, events, "2317", 221.0, "buy", 100)
        fill = self._order(algo, events, "2317", 221.0, "buy", 100)  # 22,100 held; 0.6 x equity = ~60k
        self.assertEqual(fill.event_type, "paper_fill_simulated")
        self.assertEqual(algo.drawdown_ladder_state()["state"], "normal")

    def test_halved_reduces_an_increasing_order_to_half_the_policy_limit_and_records_the_reason(self):
        algo, _, events = self._algo()
        self._order(algo, events, "2317", 221.0, "buy", 100)
        self._seed_ladder(algo, "normal", peak=108_000.0)  # equity ~100k -> 7.4% below peak: warn crossed
        fill = self._order(algo, events, "2317", 221.0, "buy", 100)
        self.assertEqual(algo.drawdown_ladder_state()["state"], "halved")
        self.assertEqual(fill.event_type, "paper_fill_simulated")
        qty_after = algo._holding("2317.TW").Quantity
        equity = algo.ledger_reconciliation_snapshot()["equity"]
        # gross after the order stays within 0.5 x the policy limit (0.6 -> 0.3); the same order was 100 units
        self.assertLessEqual(qty_after * 221.0, 0.3 * equity + 221.0)
        self.assertLess(qty_after, 200.0)
        self.assertTrue(fill.metadata["resized_at_submission"])
        self.assertEqual(fill.metadata["submission_sizing_evidence"]["binding_limit"], "drawdown_halved_budget")
        # the digest of the evidence is the bound policy's, not of the halved copy
        from services.capital.risk_policy import risk_policy_digest
        self.assertEqual(algo._last_risk_gate_result["risk_policy_digest"],
                         risk_policy_digest(algo._resolve_active_risk_policy()))

    def test_halved_refuses_with_budget_exhausted_when_not_one_lot_fits(self):
        algo, _, events = self._algo(gross=0.4)
        self._order(algo, events, "2317", 221.0, "buy", 100)  # 22.1% held: already above 0.5 x 0.4 = 0.2
        self._seed_ladder(algo, "normal", peak=108_000.0)
        rejected = self._order(algo, events, "2317", 221.0, "buy", 10)
        self.assertEqual(rejected.event_type, "order_rejection")
        self.assertEqual(rejected.metadata["reason"], "drawdown_halved_budget_exhausted")
        self.assertEqual(algo._holding("2317.TW").Quantity, 100.0)  # held positions are never force-closed

    def test_reduce_only_refuses_every_opening_or_increasing_order_with_the_reason(self):
        algo, _, events = self._algo()
        self._order(algo, events, "2317", 221.0, "buy", 100)
        self._seed_ladder(algo, "normal", peak=120_000.0)  # >= 10% below peak
        for symbol, price in (("2317", 221.0), ("2330", 1000.0)):
            rejected = self._order(algo, events, symbol, price, "buy", 1)
            self.assertEqual(rejected.event_type, "order_rejection")
            self.assertEqual(rejected.metadata["reason"], "drawdown_risk_off")
        self.assertEqual(algo.drawdown_ladder_state()["state"], "reduce_only")

    def test_close_legs_pass_in_every_state(self):
        for state, peak in (("normal", 100_000.0), ("halved", 108_000.0), ("reduce_only", 120_000.0)):
            with self.subTest(state=state):
                algo, _, events = self._algo()
                self._order(algo, events, "2317", 221.0, "buy", 100)
                self._seed_ladder(algo, "normal", peak=peak)
                sold = self._order(algo, events, "2317", 221.0, "sell", 40, reason="close_leg")
                self.assertEqual(sold.event_type, "paper_fill_simulated", sold.metadata)
                self.assertEqual(algo._holding("2317.TW").Quantity, 60.0)
                self.assertEqual(algo.drawdown_ladder_state()["state"], state if state != "normal" else "normal")

    def test_reduce_only_survives_a_restart_and_clears_only_with_a_new_policy_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "ledger.json"
            events: list = []
            algo, pool_rec = self._make_2317_algo(events, policy_dict={
                "version": "2.0", "gross_limit": 0.6, "net_limit": 0.6, "max_leverage": 0.6,
                "drawdown_actions": dict(self.LADDER)})
            algo._state_path = state_path
            algo.BindPerformanceBinding("binding-a")
            self._seed_ladder(algo, "normal", peak=120_000.0)
            self.assertEqual(self._order(algo, events, "2317", 221.0, "buy", 1).metadata["reason"], "drawdown_risk_off")
            saved = json.loads(state_path.read_text())["drawdown_ladder"]
            self.assertEqual(saved["state"], "reduce_only")
            # worker restart: a new instance on the same ledger file keeps the state
            events2: list = []
            algo2, pool_rec2 = self._make_2317_algo(events2, policy_dict={
                "version": "2.0", "gross_limit": 0.6, "net_limit": 0.6, "max_leverage": 0.6,
                "drawdown_actions": dict(self.LADDER)})
            algo2._state_path = state_path
            algo2._load_state()
            self.assertEqual(algo2.drawdown_ladder_state()["state"], "reduce_only")
            self.assertEqual(self._order(algo2, events2, "2317", 221.0, "buy", 1).metadata["reason"], "drawdown_risk_off")
            # a binding replacement of the same pool (same policy version) keeps it
            self.assertTrue(algo2.BindPerformanceBinding(algo2._performance_binding_id or "binding-a"))
            self.assertEqual(algo2.drawdown_ladder_state()["state"], "reduce_only")
            # a newly approved policy version clears it and resets the peak
            pool_rec2["metadata"]["risk_policy"] = self._observed_historical_inline_v1_policy_dict(
                version="3.0", gross_limit=0.6, net_limit=0.6, max_leverage=0.6, drawdown_actions=dict(self.LADDER))
            ok = self._order(algo2, events2, "2317", 221.0, "buy", 1)
            self.assertEqual(ok.event_type, "paper_fill_simulated", ok.metadata)
            cleared = algo2.drawdown_ladder_state()
            self.assertEqual(cleared["state"], "normal")
            self.assertLess(cleared["peak"], 110_000.0)

    def test_replay_of_the_hosted_books_in_normal_halved_and_reduce_only(self):
        books = {  # name: (underlying, mark, units held)
            "Qinghe": ("2330", 1000.0, 6), "Chengchuan": ("2317", 221.0, 45), "Hengyue": (None, None, 0)}
        for name, (underlying, mark, held) in books.items():
            for state, peak in (("normal", 100_000.0), ("halved", 108_000.0), ("reduce_only", 120_000.0)):
                with self.subTest(book=name, state=state):
                    algo, _, events = self._algo(gross=0.6)
                    symbol, price = underlying or "2317", mark or 221.0
                    if held:
                        self.assertEqual(self._order(algo, events, symbol, price, "buy", held).event_type,
                                         "paper_fill_simulated")
                    self._seed_ladder(algo, "normal", peak=peak)
                    if held:  # the close_leg SELL always passes
                        sold = self._order(algo, events, symbol, price, "sell", held, reason="close_leg")
                        self.assertEqual(sold.event_type, "paper_fill_simulated", sold.metadata)
                        self.assertEqual(algo._holding(f"{symbol}.TW").Quantity, 0.0)
                    # an increasing BUY (a flat book included) is allowed / reduced / refused per state
                    buy = self._order(algo, events, symbol, price, "buy", 60)
                    if state == "reduce_only":
                        self.assertEqual(buy.event_type, "order_rejection")
                        self.assertEqual(buy.metadata["reason"], "drawdown_risk_off")
                    elif state == "halved":
                        self.assertEqual(buy.event_type, "paper_fill_simulated")
                        equity = algo.ledger_reconciliation_snapshot()["equity"]
                        self.assertLessEqual(algo._holding(f"{symbol}.TW").Quantity * price, 0.3 * equity + price)
                    else:
                        self.assertEqual(buy.event_type, "paper_fill_simulated")


class TestAgoraTraderIntentRiskGateRejectionRecord(unittest.TestCase):
    """PAPER-TRADER-BOOK-RISK-RENEWAL-AND-GATE-WRITEBACK-20261206 (AC3)."""

    def test_evaluate_order_risk_gate_rejection_records_binding_store_outcome_for_agora_trader_intent(self):
        from services.capital.risk_policy import RiskPolicyError
        from services.execution.lean_runtime.agora_paper_intent_consumer import (
            AGORA_INTENT_RISK_REJECTION_PREFIX,
            SOURCE_WORKER,
            agora_intent_signal_id,
        )
        from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore
        from services.execution.lean_runtime.signal_consumer import SignalConsumer
        from services.execution.lean_runtime.signal_producer import DecisionSignalProducer

        handoff_id = "hof-risk-gate-reject-001"
        signal_id = agora_intent_signal_id(handoff_id)
        now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        store = InMemoryPendingSignalStore()

        decision = {
            "decision_id": f"agora-intent:{handoff_id}",
            "signal_id": signal_id,
            "strategy_id": "strat-001",
            "symbol": "2330.TW",
            "action": "BUY",
            "direction": "LONG",
            "quantity": 1000.0,
            "quantity_type": "SHARES",
            "order_type": "MARKET",
            "tenant_id": "tenant-dev",
            "environment": "paper",
            "timestamp": now_iso,
            "metadata": {
                "is_real_order": False,
                "is_real_capital": False,
                "environment": "paper",
                "tenant_id": "tenant-dev",
                "capital_pool_id": "pool-servant-expired",
                "market_price": 600.0,
                "market_data": {
                    "price": 600.0,
                    "as_of": now_iso,
                    "source_ref": "src:tw-twse:2330:latest",
                },
                "rebalance_batch_size": 1,
                "source": "agora_trader_intent",
                "execution_observation_kind": "pantheon_paper_proxy",
                "agora_handoff_id": handoff_id,
            },
        }
        DecisionSignalProducer(store).produce(
            decision,
            now_iso=now_iso,
            strategy_id="strat-001",
            source_worker=SOURCE_WORKER,
            binding_id="rb-servant-1",
            runtime_id="rt-servant-1",
            run_id=f"agora-intent-{handoff_id}",
        )

        events: list = []

        def _expired_pool_reader(_pool_id: str) -> dict:
            raise RiskPolicyError("capital_pool_activation approval expired: policy_approval_expired")

        algo = PaperExecutionAlgorithm(
            initial_cash=10_000_000.0,
            event_sink=events.append,
            deployment_stage="paper",
            capital_pool_id="pool-servant-expired",
            capital_pool_reader=_expired_pool_reader,
            signal_store=store,
        )
        consumer = SignalConsumer(
            store_client=store,
            binding_id="rb-servant-1",
            runtime_id="rt-servant-1",
            capital_pool_id="pool-servant-expired",
        )
        consumer.drain(algo=algo)

        rej_events = [e for e in events if e.event_type == "order_rejection"]
        self.assertEqual(len(rej_events), 1)
        self.assertEqual(rej_events[0].metadata["reason"], "risk_policy_unavailable")

        rec = store.get_decision_record(f"{AGORA_INTENT_RISK_REJECTION_PREFIX}{signal_id}")
        self.assertIsNotNone(rec)
        self.assertEqual(rec["status"], "rejected")
        self.assertEqual(rec["stage"], "order_risk_gate")
        self.assertEqual(rec["reason_code"], "broker_rejected")
        self.assertEqual(rec["risk_reason"], "risk_policy_unavailable")
        self.assertEqual(rec["signal_id"], signal_id)
        self.assertEqual(rec["handoff_id"], handoff_id)
        self.assertIn("risk_policy_unavailable", rec["detail"])
        self.assertIn("policy_approval_expired", rec["detail"])

    def test_evaluate_order_risk_gate_rejection_skips_agora_record_for_normal_persona_signal(self):
        from services.capital.risk_policy import RiskPolicyError
        from services.execution.lean_runtime.agora_paper_intent_consumer import (
            AGORA_INTENT_RISK_REJECTION_PREFIX,
        )
        from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore

        store = InMemoryPendingSignalStore()
        events: list = []
        sig_id = "sig-normal-persona-001"

        def _expired_pool_reader(_pool_id: str) -> dict:
            raise RiskPolicyError("policy_approval_expired")

        algo = PaperExecutionAlgorithm(
            initial_cash=10_000_000.0,
            event_sink=events.append,
            deployment_stage="paper",
            capital_pool_id="pool-normal-persona",
            capital_pool_reader=_expired_pool_reader,
            signal_store=store,
        )
        algo.SetCurrentSignalContext(
            {
                "signal_id": sig_id,
                "source_worker": "paper-signal-producer",
                "decision_id": "dec-persona-daily-1",
                "market_price": 600.0,
                "market_price_as_of": "2026-12-06T05:30:00Z",
                "market_price_source": "src:tw-twse:2330",
            }
        )
        try:
            algo.SubmitTaiwanBrokerOrder(
                symbol="2330.TW",
                side="buy",
                action="BUY",
                quantity=100.0,
                quantity_type="SHARES",
                order_type="MARKET",
                signal_id=sig_id,
            )
        finally:
            algo.ClearCurrentSignalContext()

        self.assertEqual(len([e for e in events if e.event_type == "order_rejection"]), 1)
        self.assertIsNone(store.get_decision_record(f"{AGORA_INTENT_RISK_REJECTION_PREFIX}{sig_id}"))

    def test_paper_runtime_service_wires_binding_store_into_algo(self):
        from services.execution.lean_runtime.pending_signal_store import InMemoryPendingSignalStore

        store = InMemoryPendingSignalStore()
        with tempfile.TemporaryDirectory() as tmpdir:
            worker = PaperRuntimeService(
                identity=RuntimeIdentity.from_env(
                    {
                        "PANTHEON_RUNTIME_ID": "rt-wire-check",
                        "PANTHEON_RUNTIME_BINDING_ID": "rb-wire-check",
                        "PANTHEON_CAPITAL_POOL_ID": "pool-wire-check",
                        "PANTHEON_DEPLOYMENT_STAGE": "paper",
                        "PANTHEON_RUNTIME_MODE": "paper",
                        "PANTHEON_RUNTIME_MANAGER_URL": "http://runtime-manager.test",
                        "PANTHEON_RUNTIME_MANAGER_TOKEN": "test-tok",
                    }
                ),
                store=store,
                lifecycle_outbox_path=Path(tmpdir) / "outbox.json",
            )
            self.assertIs(worker._algo._signal_store, store)


class TestRiskFactsSingleSourceGate(unittest.TestCase):
    """PAPER-RISK-FACTS-SINGLE-SOURCE-20261210: decision and gate read the same used facts."""

    POLICY = {
        "risk_policy_id": "rp-facts-3", "version": "3.0", "status": "active",
        "allowed_stages": ["paper"], "allowed_asset_classes": ["equity", "future"],
        "gross_limit": 3.0, "net_limit": 3.0, "max_leverage": 3.0, "max_single_name_weight": 0.5,
        "max_sector_exposure": {"24": 0.5, "*": 0.5}, "turnover_limit": 0.3,
        "liquidity_constraints": {"max_order_pct_adv": 0.5},
        "metadata": {"tenant_id": "tenant-dev", "explicit_policy": True},
    }

    def _root(self):
        from services.execution.lean_runtime.instrument_candidates import clear_market_fact_cache

        clear_market_fact_cache()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        ind = root / "normalized" / "tw_industry_classification" / "date=2026-11-24"
        ind.mkdir(parents=True)
        row = {"symbol": "2330", "industry_code": 24, "industry_code_raw": "24", "venue": "TWSE",
               "observed_at": "2026-11-24T02:00:00Z"}
        (ind / "ingest-ind.jsonl").write_text(json.dumps(
            {"source_id": "tw_official_industry_classification", "metadata": {"normalized_row": row}}) + "\n")
        write_daily_bars_store(root, [f"2026-11-{d:02d}" for d in range(1, 21)], {"2330": 10_000.0})
        return root

    def _algo(self, events, state_path):
        return PaperExecutionAlgorithm(
            initial_cash=100_000.0, event_sink=events.append, persona_binding_id="pcb-facts-1",
            capital_pool_id="pool-facts", capital_pool_reader=lambda _p: {
                "pool_id": "pool-facts", "tenant_id": "tenant-dev", "status": "active", "currency": "TWD",
                "budget": 100_000.0, "single_runtime_enforced": True,
                "metadata": {"tenant_id": "tenant-dev", "risk_policy": self.POLICY, "risk_policy_explicit": True}},
            risk_policy=self.POLICY, in_process_broker=True, state_path=state_path)

    def _order(self, algo, root, side, qty, signal_id):
        algo.SetCurrentSignalContext({
            "market_price": 1000.0, "market_price_as_of": "2026-11-30T09:00:00+08:00",
            "market_price_source": "source-ingest://snapshots/2330", "as_of_trading_day": "2026-11-27",
            "normalized_root": str(root)})
        algo.SubmitTaiwanBrokerOrder("2330.TW", signal_id=signal_id, side=side, quantity=qty,
                                     quantity_type="SHARES", action=side.upper())

    def test_a_fill_written_after_taiwan_midnight_counts_in_its_price_session_and_survives_a_restart(self) -> None:
        from services.execution.lean_runtime.expression_inputs import build_expression_inputs
        from services.capital.risk_policy import RiskPolicy

        root = self._root()
        state = str(Path(tempfile.mkdtemp()) / "ledger.json")
        events: list[Any] = []
        # written 2026-11-30T23:38Z = 2026-12-01 in Taiwan; its price is the 2026-11-30 open.
        with patch("services.execution.lean_runtime.paper_runtime._iso_now", return_value="2026-11-30T23:38:21Z"):
            algo = self._algo(events, state)
            self.assertTrue(algo.BindPerformanceBinding("pcb-facts-1"))  # a production ledger is bound to its binding
            self._order(algo, root, "buy", 6.0, "sig-2330-open")
        self.assertEqual(events[-1].event_type, "paper_fill_simulated")
        self.assertEqual(algo._turnover_by_session, {"2026-11-30": 6000.0})

        self.enterContext(patch.dict(os.environ, {"PANTHEON_TAIFEX_SSF_NORMALIZED_ROOT": str(root)}))
        policy = RiskPolicy.from_mapping(self.POLICY)
        pool = {"pool_id": "pool-facts", "budget": 100_000.0, "metadata": {}}
        restarted = self._algo([], state)  # restarted from its ledger file
        self.assertTrue(restarted.BindPerformanceBinding("pcb-facts-1"))
        for runtime in (algo, restarted):
            book = runtime.published_ledger_book()
            gate_used, _ = runtime._resolve_prior_turnover_notional(policy, session="2026-11-30")
            gate_sector, _ = runtime._resolve_sector_classifications(["2330"], as_of_trading_day="2026-11-27")
            gate_adv = runtime._resolve_order_avg_daily_volume("2330", "eq:2330", "cash_share",
                                                               as_of_trading_day="2026-11-27")
            summary = {"ledger_fill_count": 1, "ledger_cash": 94_000.0, "positions": [],
                       "ledger_book": {"account_facts": book}}
            budget = build_expression_inputs(
                pool=pool, policy=policy, summary=summary, normalized_root=str(root),
                as_of_trading_day="2026-11-27", fill_session="2026-11-30", symbols=["2330"])["risk_budget"]
            self.assertEqual((runtime._turnover_by_session, gate_used), ({"2026-11-30": 6000.0}, 6000.0))
            self.assertEqual(budget["turnover_used_notional"], gate_used)
            self.assertEqual(budget["sector_by_underlying"], {"2330": gate_sector["2330"]})
            self.assertEqual(budget["avg_daily_volume_by_underlying"], {"2330": gate_adv})
            # one session later the 11-30 fill is outside a one-session window, on both sides
            self.assertEqual(runtime._resolve_prior_turnover_notional(policy, session="2026-12-01"), (0.0, False))

    def test_an_unpublished_book_blocks_an_increase_and_still_allows_a_reduce(self) -> None:
        root = self._root()
        events: list[Any] = []
        algo = self._algo(events, None)
        self._order(algo, root, "buy", 6.0, "sig-open")
        self.assertEqual(events[-1].event_type, "paper_fill_simulated")
        algo._turnover_by_session = None  # a refused or not yet rebuilt ledger
        self._order(algo, root, "buy", 1.0, "sig-more")
        self.assertEqual(events[-1].event_type, "order_rejection")
        self.assertEqual(events[-1].metadata["reason"], "turnover_unavailable")
        self._order(algo, root, "sell", 6.0, "sig-close")
        self.assertEqual(events[-1].event_type, "paper_fill_simulated")

    def test_a_refused_runtime_ledger_load_is_turnover_unavailable_for_the_gate(self) -> None:
        from services.capital.risk_policy import RiskPolicy

        root = self._root()
        state = Path(tempfile.mkdtemp()) / "ledger.json"
        state.write_text("{not json")
        algo = self._algo([], str(state))
        self.assertTrue(algo._state_load_error)
        policy = RiskPolicy.from_mapping(self.POLICY)
        self.assertEqual(algo._resolve_prior_turnover_notional(policy, session="2026-11-30"), (None, True))
        algo._turnover_by_session = {}  # live memory must not be trusted over a refused ledger
        self.assertEqual(algo._resolve_prior_turnover_notional(policy, session="2026-11-30"), (None, True))

