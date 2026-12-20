"""P0-TEL-001 paper runtime TelemetryEvent ingest contract tests."""

from __future__ import annotations

import asyncio
import copy
import os
import sys
import threading
import types
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from services.execution.lean_runtime.paper_runtime import RuntimeTelemetryEmitter
from services.execution.lean_runtime.runtime_identity import RuntimeIdentity
from services.telemetry.batch_writer import WriteResult
from services.telemetry.feedback_adapter import FeedbackStoreAdapter
from services.telemetry.dead_letter import TAG_BINDING_MISMATCH, TAG_SCHEMA_VIOLATION
from services.telemetry.ingest_svc import TelemetryIngestService
from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore
from services.telemetry.trade_episode_projection import TradeEpisodeProjectionStore


SCHEMA_PATH = str(Path(__file__).with_name("telemetry_event.schema.json"))
KNOWN_BINDING_ID = str(uuid.uuid4())


def _known_binding() -> types.SimpleNamespace:
    return types.SimpleNamespace(
        binding_id=KNOWN_BINDING_ID,
        runtime_id="rt-paper-contract",
        capital_pool_id="pool-paper-contract",
        artifact_id="artifact-paper-contract",
        artifact_version="1.0.0",
        plan_id="plan-paper-contract",
        persona_capital_binding_id="pcb-paper-contract",
        deployment_mode="paper",
        execution_mode="paper",
        effective_at="2026-01-01T00:00:00Z",
        retired_at=None,
    )


class _StubBindingStore:
    def get_binding(self, binding_id: str):
        if binding_id == KNOWN_BINDING_ID:
            return _known_binding()
        return None


class _ControlledBindingStore:
    def __init__(self):
        self.lookup_started = threading.Event()
        self.can_complete_lookup = threading.Event()
        self.can_complete_lookup.set()
        self.lookup_thread_id: int | None = None
        self.call_count = 0

    def block_lookups(self):
        self.can_complete_lookup.clear()
        self.lookup_started.clear()

    def release_lookups(self):
        self.can_complete_lookup.set()

    def get_binding(self, binding_id: str):
        self.call_count += 1
        self.lookup_thread_id = threading.get_ident()
        self.lookup_started.set()
        released = self.can_complete_lookup.wait(timeout=5.0)
        if not released:
            raise TimeoutError("Controlled binding lookup timed out")
        if binding_id == KNOWN_BINDING_ID:
            return _known_binding()
        return None


class _FakeBindingResolver:
    def resolve(self) -> dict[str, Any]:
        binding = _known_binding()
        return {
            "binding_id": binding.binding_id,
            "runtime_id": binding.runtime_id,
            "capital_pool_id": binding.capital_pool_id,
            "artifact_id": binding.artifact_id,
            "artifact_version": binding.artifact_version,
            "plan_id": binding.plan_id,
            "persona_capital_binding_id": binding.persona_capital_binding_id,
            "deployment_mode": binding.deployment_mode,
            "execution_mode": binding.execution_mode,
            "engine_bridge_repo": "ajoe734/pantheon-lean.git",
            "engine_bridge_path": "pantheon/lean",
            "engine_bridge_commit": "abc1234",
            "runtime_adapter_version": "0.1.0",
            "context_source": "launch_manifest",
        }


def _runtime_identity() -> RuntimeIdentity:
    return RuntimeIdentity.from_env(
        {
            "PANTHEON_RUNTIME_ROLE": "paper",
            "PANTHEON_RUNTIME_MODE": "paper",
            "PANTHEON_RUNTIME_ID": "rt-paper-contract",
            "PANTHEON_WORKSPACE_REF": "workspace-paper-contract",
            "PANTHEON_AUTH_PROFILE_REF": "auth-profile-paper-contract",
            "PANTHEON_PERSONA_ID": "persona-paper-contract",
            "PANTHEON_SESSION_ID": "session-paper-contract",
            "PANTHEON_TRACE_ID": str(uuid.uuid4()),
            "PANTHEON_REQUEST_ID": "request-paper-contract",
        }
    )


def _paper_event(
    *,
    event_type: str = "heartbeat",
    event_id: str | None = None,
    created_at: str = "2026-05-01T00:00:00Z",
    deployment_stage: str = "paper",
    binding_id: str | None = KNOWN_BINDING_ID,
    metrics: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    binding = _known_binding()
    event = {
        "event_id": event_id or str(uuid.uuid4()),
        "event_type": event_type,
        "created_at": created_at,
        "execution_mode": deployment_stage,
        "environment": deployment_stage,
        "deployment_stage": deployment_stage,
        "binding_id": binding_id,
        "runtime_id": binding.runtime_id,
        "capital_pool_id": binding.capital_pool_id,
        "artifact_id": binding.artifact_id,
        "artifact_version": binding.artifact_version,
        "plan_id": binding.plan_id,
        "persona_capital_binding_id": binding.persona_capital_binding_id,
        "target": {
            "strategy_id": "strategy-paper-contract",
            "artifact_type": "execution_bundle",
            "artifact_version": binding.artifact_version,
            "lineage_ref": "lineage-paper-contract",
        },
        "metrics": metrics or {"heartbeat": 1},
        "metadata": {
            "engine_bridge_repo": "ajoe734/pantheon-lean.git",
            "engine_bridge_path": "pantheon/lean",
            "engine_bridge_commit": "abc1234",
            "runtime_role": "paper",
            "context_source": "launch_manifest",
            **(metadata or {}),
        },
    }
    if binding_id is None:
        event.pop("binding_id")
    return event


def _book_event(emitter, *, rows, cash, fill_count, created_at, revision=1, realized=0.0, costs=0.0):
    """A runtime_state_snapshot carrying the runtime ledger book, in the row shape the runtime sends."""
    from services.telemetry.test_runtime_summary_ledger_book import facts

    book = facts(revision, cash=cash, rows=rows, binding_lineage=(KNOWN_BINDING_ID,))
    book.update(fill_count=fill_count, realized_pnl=realized, total_costs=costs)
    return emitter.build_event(
        "runtime_state_snapshot", {"state_snapshot": 1}, metadata={"account_facts": book},
        event_id=str(uuid.uuid4()), created_at=created_at,
    )


def _book_row(symbol, instrument_id, underlying, quantity, average, *, costs=0.0, realized=0.0):
    return {
        "instrument_id": instrument_id, "symbol": symbol, "normalised_underlying": underlying,
        "kind": "cash_share", "contract": None, "contract_month": None, "multiplier": 1.0,
        "quantity": quantity, "average_entry_price": average, "costs": costs, "realized_pnl": realized,
        "status": "open", "opened_session": "2026-05-01", "last_fill_session": "2026-05-01",
    }


class PaperRuntimeTelemetryIngestContractTest(unittest.TestCase):
    def test_paper_heartbeat_validates_and_dedupes_by_event_id(self):
        async def scenario():
            svc = TelemetryIngestService(
                schema_path=SCHEMA_PATH,
                binding_store=_StubBindingStore(),
                batch_size=10,
                batch_interval=0.01,
            )
            await svc.start()
            emitter = RuntimeTelemetryEmitter(_runtime_identity(), _FakeBindingResolver())
            event = emitter.build_event(
                "heartbeat",
                {"heartbeat": 1},
                metadata={"runtime_package": "paper_execution_runtime"},
                event_id=str(uuid.uuid4()),
                created_at="2026-05-01T00:00:00Z",
            )
            self.assertIsNotNone(event)
            first = await svc.ingest(event)
            duplicate = await svc.ingest(dict(event))
            await asyncio.sleep(0.05)
            await svc.stop(graceful=True)
            stats = svc.stats()
            return first, duplicate, stats

        first, duplicate, stats = asyncio.run(scenario())

        self.assertTrue(first)
        self.assertTrue(duplicate)
        self.assertEqual(stats["service"]["total_ingested"], 1)
        self.assertEqual(stats["service"]["total_duplicates"], 1)
        self.assertEqual(stats["service"]["total_rejected"], 0)
        self.assertEqual(stats["writer"]["total_written"], 1)

    def test_stage_mismatch_rejected_against_runtime_binding(self):
        async def scenario():
            svc = TelemetryIngestService(
                schema_path=SCHEMA_PATH,
                binding_store=_StubBindingStore(),
            )
            await svc.start()
            ok = await svc.ingest(_paper_event(deployment_stage="live"))
            stats = svc.stats()
            dlq = svc.get_dlq_entries()
            await svc.stop(graceful=True)
            return ok, stats, dlq

        ok, stats, dlq = asyncio.run(scenario())

        self.assertFalse(ok)
        self.assertEqual(stats["service"]["total_rejected"], 1)
        self.assertIn("deployment_stage", dlq[0]["reason"])

    def test_missing_binding_rejected_by_schema_or_evidence_contract(self):
        async def scenario():
            svc = TelemetryIngestService(
                schema_path=SCHEMA_PATH,
                binding_store=_StubBindingStore(),
            )
            await svc.start()
            ok = await svc.ingest(_paper_event(binding_id=None))
            stats = svc.stats()
            dlq = svc.get_dlq_entries()
            await svc.stop(graceful=True)
            return ok, stats, dlq

        ok, stats, dlq = asyncio.run(scenario())

        self.assertFalse(ok)
        self.assertEqual(stats["service"]["total_rejected"], 1)
        self.assertIn("binding", dlq[0]["reason"].lower())

    def test_bracket_order_logged_validates_as_logged_only_not_broker_submission(self):
        async def scenario():
            svc = TelemetryIngestService(
                schema_path=SCHEMA_PATH,
                binding_store=_StubBindingStore(),
                batch_size=10,
                batch_interval=0.01,
            )
            await svc.start()
            event = _paper_event(
                event_type="bracket_order_logged",
                metrics={"action": "bracket_logged_only"},
                metadata={
                    "broker_submission_status": "logged_only",
                    "submitted_to_broker": False,
                    "is_real_order": False,
                    "is_real_capital": False,
                },
            )
            ok = await svc.ingest(event)
            await asyncio.sleep(0.05)
            await svc.stop(graceful=True)
            stats = svc.stats()
            return ok, stats

        ok, stats = asyncio.run(scenario())

        self.assertTrue(ok)
        self.assertEqual(stats["service"]["total_ingested"], 1)
        self.assertEqual(stats["writer"]["total_written"], 1)

    def test_paper_heartbeat_updates_runtime_summary_projection(self):
        async def scenario():
            summary_store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
            svc = TelemetryIngestService(
                schema_path=SCHEMA_PATH,
                binding_store=_StubBindingStore(),
                runtime_summary_store=summary_store,
                batch_size=10,
                batch_interval=0.01,
            )
            await svc.start()
            ok = await svc.ingest(
                _paper_event(
                    event_type="heartbeat",
                    event_id="evt-heartbeat-projection",
                    created_at="2026-05-01T00:01:00Z",
                )
            )
            await asyncio.sleep(0.05)
            summary = svc.get_runtime_summary("rt-paper-contract")
            stats = svc.stats()
            await svc.stop(graceful=True)
            return ok, summary, stats

        ok, summary, stats = asyncio.run(scenario())

        self.assertTrue(ok)
        self.assertEqual(summary["last_heartbeat_at"], "2026-05-01T00:01:00Z")
        self.assertEqual(summary["runtime_binding_id"], KNOWN_BINDING_ID)
        self.assertEqual(summary["deployment_stage"], "paper")
        self.assertEqual(summary["engine_bridge_repo"], "ajoe734/pantheon-lean.git")
        self.assertEqual(summary["engine_bridge_commit"], "abc1234")
        self.assertEqual(stats["runtime_summary_projection"]["summary_count"], 1)

    def test_paired_performance_events_validate_and_project_independent_as_of_values(self):
        async def scenario():
            summary_store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
            svc = TelemetryIngestService(
                schema_path=SCHEMA_PATH,
                binding_store=_StubBindingStore(),
                runtime_summary_store=summary_store,
                batch_size=10,
                batch_interval=0.01,
            )
            await svc.start()
            emitter = RuntimeTelemetryEmitter(_runtime_identity(), _FakeBindingResolver())
            pnl_event = emitter.build_event(
                "pnl_snapshot",
                {
                    "pnl": 125.75,
                    "pnl_as_of": "2026-05-01T00:00:05Z",
                    "valuation_fill_count": 3,
                },
                created_at="2026-05-01T00:01:00Z",
            )
            drawdown_event = emitter.build_event(
                "drawdown_snapshot",
                {
                    "drawdown": 0.0425,
                    "drawdown_as_of": "2026-05-01T00:00:07Z",
                    "valuation_fill_count": 3,
                },
                created_at="2026-05-01T00:01:01Z",
            )
            self.assertIsNotNone(pnl_event)
            self.assertIsNotNone(drawdown_event)
            self.assertIn("pnl", pnl_event["metrics"])
            self.assertNotIn("drawdown", pnl_event["metrics"])
            self.assertNotIn("drawdown_pct", pnl_event["metrics"])
            self.assertEqual(pnl_event["pnl_as_of"], "2026-05-01T00:00:05Z")
            self.assertNotIn("drawdown_as_of", pnl_event)
            self.assertIn("drawdown", drawdown_event["metrics"])
            self.assertNotIn("pnl", drawdown_event["metrics"])
            self.assertEqual(drawdown_event["drawdown_as_of"], "2026-05-01T00:00:07Z")
            self.assertNotIn("pnl_as_of", drawdown_event)

            accepted = [await svc.ingest(pnl_event), await svc.ingest(drawdown_event)]
            await asyncio.sleep(0.05)
            summary = svc.get_runtime_summary("rt-paper-contract")
            await svc.stop(graceful=True)
            stats = svc.stats()
            return accepted, summary, stats, pnl_event, drawdown_event

        accepted, summary, stats, pnl_event, drawdown_event = asyncio.run(scenario())

        self.assertEqual(accepted, [True, True])
        self.assertEqual(stats["service"]["total_ingested"], 2)
        self.assertEqual(stats["service"]["total_rejected"], 0)
        self.assertEqual(stats["writer"]["total_written"], 2)
        self.assertEqual(summary["pnl"], 125.75)
        self.assertEqual(summary["pnl_at"], "2026-05-01T00:00:05Z")
        self.assertEqual(summary["pnl_event_id"], pnl_event["event_id"])
        self.assertEqual(summary["drawdown"], 0.0425)
        self.assertEqual(summary["drawdown_at"], "2026-05-01T00:00:07Z")
        self.assertEqual(summary["drawdown_event_id"], drawdown_event["event_id"])

    def test_metric_event_ids_ignore_heartbeat_out_of_order_and_derived_echo_events(self):
        async def scenario():
            summary_store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
            svc = TelemetryIngestService(
                schema_path=SCHEMA_PATH,
                binding_store=_StubBindingStore(),
                runtime_summary_store=summary_store,
                batch_size=10,
                batch_interval=0.01,
            )
            await svc.start()
            emitter = RuntimeTelemetryEmitter(_runtime_identity(), _FakeBindingResolver())

            heartbeat_only = emitter.build_event(
                "heartbeat",
                {"queue_lag_ms": 4.0, "delivery_lag_ms": 6.0},
                created_at="2026-05-01T00:01:00Z",
            )
            await svc.ingest(heartbeat_only)
            await asyncio.sleep(0.03)
            hb_summary = dict(svc.get_runtime_summary("rt-paper-contract"))

            pnl_event = emitter.build_event(
                "pnl_snapshot",
                {"pnl": -42.0, "pnl_as_of": "2026-05-01T00:01:10Z"},
                created_at="2026-05-01T00:01:10Z",
            )
            drawdown_event = emitter.build_event(
                "drawdown_snapshot",
                {"drawdown": 0.045, "drawdown_as_of": "2026-05-01T00:01:12Z"},
                created_at="2026-05-01T00:01:12Z",
            )
            stale_drawdown_event = emitter.build_event(
                "drawdown_snapshot",
                {"drawdown": 0.09, "drawdown_as_of": "2026-05-01T00:01:05Z"},
                created_at="2026-05-01T00:01:20Z",
            )
            derived_echo_event = emitter.build_event(
                "drawdown_snapshot",
                {"drawdown": 0.09, "drawdown_as_of": "2026-05-01T00:01:30Z"},
                metadata={"derived_from_threshold_evaluation": True},
                created_at="2026-05-01T00:01:30Z",
            )
            later_heartbeat = emitter.build_event(
                "heartbeat",
                {"queue_lag_ms": 3.0, "delivery_lag_ms": 5.0},
                created_at="2026-05-01T00:01:40Z",
            )

            for ev in (
                pnl_event,
                drawdown_event,
                stale_drawdown_event,
                derived_echo_event,
                later_heartbeat,
            ):
                self.assertTrue(await svc.ingest(ev))
            await asyncio.sleep(0.05)
            final_summary = dict(svc.get_runtime_summary("rt-paper-contract"))
            await svc.stop(graceful=True)
            return hb_summary, final_summary, pnl_event, drawdown_event, later_heartbeat

        hb_summary, final_summary, pnl_event, drawdown_event, later_heartbeat = asyncio.run(
            scenario()
        )
        self.assertNotIn("pnl_event_id", hb_summary)
        self.assertNotIn("drawdown_event_id", hb_summary)
        self.assertEqual(final_summary["pnl_event_id"], pnl_event["event_id"])
        self.assertEqual(final_summary["drawdown_event_id"], drawdown_event["event_id"])
        self.assertEqual(final_summary["drawdown"], 0.045)
        self.assertEqual(
            final_summary["last_heartbeat_event_id"],
            later_heartbeat["event_id"],
        )
        self.assertNotEqual(
            final_summary["drawdown_event_id"],
            final_summary["last_heartbeat_event_id"],
        )

    def test_paper_fill_and_position_snapshot_with_trade_episode_id_project_cleanly(self):
        async def scenario():
            summary_store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
            episode_store = TradeEpisodeProjectionStore()
            svc = TelemetryIngestService(
                schema_path=SCHEMA_PATH,
                binding_store=_StubBindingStore(),
                runtime_summary_store=summary_store,
                batch_size=10,
                batch_interval=0.01,
            )
            await svc.start()
            emitter = RuntimeTelemetryEmitter(_runtime_identity(), _FakeBindingResolver())

            episode_id = str(uuid.uuid4())
            fill_event = emitter.build_event(
                "paper_fill_simulated",
                {
                    "fill_quantity": 50.0,
                    "fill_price": 450.0,
                    "fees": 1.5,
                },
                metadata={
                    "trade_episode_id": episode_id,
                    "symbol": "SPY",
                    "side": "buy",
                    "ledger_committed": True,
                    "ledger_fill_count": 1,
                    "position_quantity": 50.0,
                },
                event_id=str(uuid.uuid4()),
                created_at="2026-05-01T00:01:00Z",
            )
            snapshot_event = emitter.build_event(
                "position_snapshot",
                {
                    "position_qty": 50.0,
                    "price": 450.0,
                    "cash": 77500.0,
                },
                metadata={
                    "trade_episode_id": episode_id,
                    "symbol": "SPY",
                    "ledger_committed": True,
                    "ledger_fill_count": 1,
                },
                event_id=str(uuid.uuid4()),
                created_at="2026-05-01T00:01:01Z",
            )

            self.assertIsNotNone(fill_event)
            self.assertIsNotNone(snapshot_event)
            self.assertEqual(fill_event["metadata"]["trade_episode_id"], episode_id)
            self.assertEqual(snapshot_event["metadata"]["trade_episode_id"], episode_id)

            # Ingest both events through TelemetryIngestService (validating schema)
            accepted = [await svc.ingest(fill_event), await svc.ingest(snapshot_event)]
            await asyncio.sleep(0.05)
            await svc.stop(graceful=True)

            # Project both events into TradeEpisodeProjectionStore
            proj1 = episode_store.project_event(fill_event)
            proj2 = episode_store.project_event(snapshot_event)

            return accepted, proj1, proj2, episode_store.get(episode_id), snapshot_event["event_id"]

        accepted, proj1, proj2, final_proj, snap_id = asyncio.run(scenario())

        self.assertEqual(accepted, [True, True])
        self.assertIsNotNone(final_proj)
        self.assertEqual(final_proj["trade_episode_id"], final_proj["trade_episode_id"])
        self.assertEqual(final_proj["instrument_id"], "SPY")
        self.assertEqual(final_proj["filled_quantity"], 50.0)
        self.assertEqual(final_proj["vwap"], 450.0)
        self.assertEqual(final_proj["fees"], 1.5)
        self.assertEqual(final_proj["status"], "open")
        self.assertIsNone(final_proj["closed_at"])
        self.assertEqual(final_proj["position_snapshot_refs"], [snap_id])

    def test_native_fill_without_fee_metric_projects_null_fees(self):
        emitter = RuntimeTelemetryEmitter(_runtime_identity(), _FakeBindingResolver())
        episode_id = str(uuid.uuid4())
        fill_event = emitter.build_event(
            "paper_fill_simulated",
            {"fill_quantity": 50.0, "fill_price": 450.0},
            metadata={
                "trade_episode_id": episode_id,
                "symbol": "SPY",
                "side": "buy",
                "ledger_committed": True,
                "ledger_fill_count": 1,
                "position_quantity": 50.0,
            },
            event_id=str(uuid.uuid4()),
            created_at="2026-05-01T00:01:00Z",
        )
        proj = TradeEpisodeProjectionStore().project_event(fill_event)
        self.assertEqual(proj["filled_quantity"], 50.0)
        self.assertIsNone(proj["fees"])
        self.assertIn("fees", proj["coverage"]["missing_refs"])

    def test_paper_fill_ingest_projects_labels_and_serves_the_ledger_book_row(self):
        async def scenario():
            summary_store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
            episode_store = TradeEpisodeProjectionStore()
            svc = TelemetryIngestService(
                schema_path=SCHEMA_PATH,
                binding_store=_StubBindingStore(),
                runtime_summary_store=summary_store,
                trade_episode_projection_store=episode_store,
                batch_size=10,
                batch_interval=0.01,
            )
            await svc.start()
            emitter = RuntimeTelemetryEmitter(_runtime_identity(), _FakeBindingResolver())
            episode_id = str(uuid.uuid4())
            fill_1 = emitter.build_event(
                "paper_fill_simulated",
                {"fill_quantity": -1.0, "fill_price": 245.5},
                metadata={
                    "trade_episode_id": episode_id,
                    "symbol": "2317.TWSE",
                    "side": "sell",
                    "currency": "TWD",
                    "broker": "tw-paper-sim",
                    "ledger_committed": True,
                    "ledger_fill_count": 1,
                    "position_quantity": -1.0,
                },
                event_id=str(uuid.uuid4()),
                created_at="2026-05-01T00:01:00Z",
            )
            fill_2 = emitter.build_event(
                "paper_fill_simulated",
                {"fill_quantity": 1.0, "fill_price": 251.0},
                metadata={
                    "trade_episode_id": episode_id,
                    "symbol": "2317.TWSE",
                    "side": "buy",
                    "currency": "TWD",
                    "broker": "tw-paper-sim",
                    "ledger_committed": True,
                    "ledger_fill_count": 2,
                    "position_quantity": 0.0,
                },
                event_id=str(uuid.uuid4()),
                created_at="2026-05-01T00:01:05Z",
            )
            fill_3 = emitter.build_event(
                "paper_fill_simulated",
                {"fill_quantity": -1.0, "fill_price": 245.5},
                metadata={
                    "trade_episode_id": episode_id,
                    "symbol": "2317.TWSE",
                    "side": "sell",
                    "currency": "TWD",
                    "broker": "tw-paper-sim",
                    "ledger_committed": True,
                    "ledger_fill_count": 3,
                    "position_quantity": -1.0,
                },
                event_id=str(uuid.uuid4()),
                created_at="2026-05-01T00:01:10Z",
            )
            pnl_snap = emitter.build_event(
                "pnl_snapshot",
                {"pnl": 5.0, "fill_count": 3, "pnl_as_of": "2026-04-30T00:00:00Z"},
                metadata={
                    "mark_refs": [
                        {
                            "symbol": "2317.TWSE",
                            "price": 235.0,
                            "as_of": "2026-04-30T00:00:00Z",
                            "observed_at": "2026-04-30T06:00:00Z",
                            "lineage": {
                                "source_ids": ["tw-official:tw_price_daily:TWSE:2317:test"],
                                "connector_ids": ["tw-twse-tpex-official-market"],
                            },
                            "source_ref": "source-ingest://snapshots/mss-2317",
                        }
                    ]
                },
                event_id=str(uuid.uuid4()),
                created_at="2026-05-01T00:01:15Z",
            )
            # The runtime's book after the three fills: short 1 at 245.5, realized -5.5 from the round trip.
            book = _book_event(
                emitter,
                rows=(_book_row("2317.TWSE", "eq:2317", "2317", -1.0, 245.5, realized=-5.5),),
                cash=1_000_000.0, fill_count=3, realized=-5.5, created_at="2026-05-01T00:01:12Z",
            )
            for ev in (fill_1, fill_2, fill_3, book, pnl_snap):
                self.assertTrue(await svc.ingest(ev))
            await asyncio.sleep(0.05)
            await svc.stop(graceful=True)
            return summary_store.get(_known_binding().runtime_id)

        summary = asyncio.run(scenario())
        self.assertIsNotNone(summary)
        self.assertEqual(summary["positions_source"], "ledger_book")
        self.assertEqual(summary["executed_trade_count"], 3)
        row = summary["positions"][0]
        self.assertEqual(row["symbol"], "2317.TWSE")
        self.assertEqual(row["quantity"], -1.0)
        self.assertEqual(row["average_price"], 245.5)
        self.assertEqual(row["realized_pnl"], -5.5)
        self.assertEqual(row["unrealized_pnl"], 10.5)
        self.assertEqual(row["currency"], "TWD")
        self.assertEqual(row["broker_id"], "tw-paper-sim")

    def test_paper_corporate_action_adjusted_validates_ingests_and_serves_the_book_after_it(self):
        from services.telemetry.backpressure import (
            BackpressureController,
            CRITICAL_EVENT_TYPES,
            PressureLevel,
        )
        from services.telemetry.heartbeat_retention import (
            CANONICAL_FILL_AND_REJECTION_EVENT_TYPES,
            LIFECYCLE_IDENTITY_EVENT_TYPES,
        )

        self.assertIn("paper_corporate_action_adjusted", CRITICAL_EVENT_TYPES)
        self.assertIn("paper_corporate_action_adjusted", CANONICAL_FILL_AND_REJECTION_EVENT_TYPES)
        self.assertIn("paper_corporate_action_adjusted", LIFECYCLE_IDENTITY_EVENT_TYPES)
        bp = BackpressureController()
        bp._pressure_level = PressureLevel.CRITICAL
        self.assertFalse(bp.should_delay("paper_corporate_action_adjusted"))
        self.assertFalse(bp.should_drop("paper_corporate_action_adjusted"))

        async def scenario():
            summary_store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
            svc = TelemetryIngestService(
                schema_path=SCHEMA_PATH,
                binding_store=_StubBindingStore(),
                runtime_summary_store=summary_store,
                batch_size=10,
                batch_interval=0.01,
            )
            await svc.start()
            emitter = RuntimeTelemetryEmitter(_runtime_identity(), _FakeBindingResolver())
            fill_ev = emitter.build_event(
                "paper_fill_simulated",
                {"fill_quantity": 1000.0, "fill_price": 188.65, "action": "BUY", "submitted_to_broker": False},
                metadata={
                    "symbol": "0050.TW",
                    "kind": "cash_share",
                    "currency": "TWD",
                    "broker": "tw-paper-sim",
                    "ledger_committed": True,
                    "ledger_fill_count": 1,
                    "fee": 0.0,
                    "tax": 0.0,
                    "ledger_initial_cash": 1_000_000.0,
                    "ledger_cash": 811_350.0,
                    "position_quantity": 1000.0,
                },
                event_id=str(uuid.uuid4()),
                created_at="2026-06-17T01:05:00Z",
            )
            ca_ev = emitter.build_event(
                "paper_corporate_action_adjusted",
                {
                    "action": "corporate_action_adjusted",
                    "quantity_before": 1000.0,
                    "quantity_after": 4000.0,
                    "quantity_factor": 4.0,
                    "price_factor": 0.25,
                    "cash_delta": 0.0,
                    "submitted_to_broker": False,
                },
                metadata={
                    "symbol": "0050",
                    "instrument_id": "eq:0050",
                    "kind": "cash_share",
                    "action_id": "twse:2026-06-18:0050:split",
                    "venue": "TWSE",
                    "action_type": "split",
                    "effective_date": "2026-06-18",
                    "quantity_factor": 4.0,
                    "price_factor": 0.25,
                    "reference_price": 47.16,
                    "capital_return": 0.0,
                    "quantity_before": 1000.0,
                    "quantity_after": 4000.0,
                    "cash_delta": 0.0,
                    "ledger_cash": 811_350.0,
                    "ledger_initial_cash": 1_000_000.0,
                    "ledger_fill_count": 1,
                    "ledger_committed": True,
                    "applied_corporate_action_ids": ["twse:2026-06-18:0050:split"],
                },
                event_id=str(uuid.uuid4()),
                created_at="2026-06-18T01:00:00Z",
            )
            self.assertIsNotNone(fill_ev)
            self.assertIsNotNone(ca_ev)
            # After the split the runtime's book holds 4000 shares at the adjusted average cost.
            book_ev = _book_event(
                emitter,
                rows=(_book_row("0050.TW", "eq:0050", "0050", 4000.0, 188.65 * 0.25),),
                cash=811_350.0, fill_count=1, created_at="2026-06-18T01:00:05Z",
            )
            accepted = [
                await svc.ingest(fill_ev),
                await svc.ingest(ca_ev),
                await svc.ingest(copy.deepcopy(ca_ev)),
                await svc.ingest(book_ev),
            ]
            await asyncio.sleep(0.05)
            summary = svc.get_runtime_summary(_known_binding().runtime_id)
            stats = svc.stats()
            dlq = svc.get_dlq_entries()
            await svc.stop(graceful=True)
            return accepted, summary, stats, dlq

        accepted, summary, stats, dlq = asyncio.run(scenario())
        self.assertEqual(accepted, [True, True, True, True])
        self.assertEqual(dlq, [])
        self.assertEqual(stats["service"]["total_ingested"], 3)
        self.assertEqual(stats["service"]["total_duplicates"], 1)
        self.assertEqual(stats["service"]["total_rejected"], 0)
        self.assertEqual(stats["writer"]["total_written"], 3)
        self.assertIsNotNone(summary)
        self.assertEqual(summary["positions_source"], "ledger_book")
        self.assertEqual(len(summary["positions"]), 1)
        pos = summary["positions"][0]
        self.assertEqual(pos["symbol"], "0050.TW")
        self.assertEqual(pos["quantity"], 4000.0)
        self.assertAlmostEqual(pos["average_price"], 188.65 * 0.25, places=6)
        self.assertAlmostEqual(summary["ledger_cash"], 811_350.0, places=6)
        self.assertEqual(summary.get("executed_trade_count"), 1)

    def test_real_ingest_reordered_ca_and_truncated_reverse_split_serve_the_published_book(self):
        async def scenario():
            summary_store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
            svc = TelemetryIngestService(
                schema_path=SCHEMA_PATH,
                binding_store=_StubBindingStore(),
                runtime_summary_store=summary_store,
                batch_size=10,
                batch_interval=0.01,
            )
            await svc.start()
            emitter = RuntimeTelemetryEmitter(_runtime_identity(), _FakeBindingResolver())
            buy_ev = emitter.build_event(
                "paper_fill_simulated",
                {"fill_quantity": 1000.0, "fill_price": 188.65, "action": "BUY", "submitted_to_broker": False},
                metadata={
                    "symbol": "0050.TW",
                    "kind": "cash_share",
                    "ledger_committed": True,
                    "ledger_fill_count": 1,
                    "fee": 0.0,
                    "tax": 0.0,
                    "ledger_initial_cash": 1_000_000.0,
                    "ledger_cash": 811_350.0,
                },
                event_id=str(uuid.uuid4()),
                created_at="2026-06-10T01:05:00Z",
            )
            sell_ev = emitter.build_event(
                "paper_fill_simulated",
                {"fill_quantity": -4000.0, "fill_price": 47.57, "action": "SELL", "submitted_to_broker": False},
                metadata={
                    "symbol": "0050.TW",
                    "kind": "cash_share",
                    "ledger_committed": True,
                    "ledger_fill_count": 2,
                    "fee": 0.0,
                    "tax": 0.0,
                    "ledger_initial_cash": 1_000_000.0,
                    "ledger_cash": 811_350.0 + 4000.0 * 47.57,
                },
                event_id=str(uuid.uuid4()),
                created_at="2026-06-19T01:05:00Z",
            )
            delayed_ca = emitter.build_event(
                "paper_corporate_action_adjusted",
                {"action": "corporate_action_adjusted", "submitted_to_broker": False},
                metadata={
                    "symbol": "0050",
                    "instrument_id": "eq:0050",
                    "kind": "cash_share",
                    "action_id": "TWSE:0050:split:2026-06-18",
                    "venue": "TWSE",
                    "action_type": "split",
                    "effective_date": "2026-06-18",
                    "quantity_factor": 4.0,
                    "price_factor": 47.16 / 188.65,
                    "reference_price": 47.16,
                    "capital_return": 0.0,
                    "ledger_cash": 811_350.0,
                    "ledger_fill_count": 1,
                    "ledger_committed": True,
                },
                event_id=str(uuid.uuid4()),
                created_at="2026-06-18T01:00:00Z",
            )
            buy_rev = emitter.build_event(
                "paper_fill_simulated",
                {"fill_quantity": 7000.0, "fill_price": 3.28, "action": "BUY", "submitted_to_broker": False},
                metadata={
                    "symbol": "00632R.TW",
                    "kind": "cash_share",
                    "ledger_committed": True,
                    "ledger_fill_count": 3,
                    "fee": 0.0,
                    "tax": 0.0,
                    "ledger_initial_cash": 1_000_000.0,
                    "ledger_cash": 811_350.0 + 4000.0 * 47.57 - 7000.0 * 3.28,
                },
                event_id=str(uuid.uuid4()),
                created_at="2026-12-03T01:05:00Z",
            )
            rev_ca = emitter.build_event(
                "paper_corporate_action_adjusted",
                {"action": "corporate_action_adjusted", "submitted_to_broker": False},
                metadata={
                    "symbol": "00632R",
                    "instrument_id": "eq:00632R",
                    "kind": "cash_share",
                    "action_id": "TWSE:00632R:reverse_split:2026-12-11",
                    "venue": "TWSE",
                    "action_type": "reverse_split",
                    "effective_date": "2026-12-11",
                    "ratio_as_published": "0.14285714",
                    "quantity_factor": 0.14285714,
                    "previous_close": 3.28,
                    "price_factor": 22.96 / 3.28,
                    "reference_price": 22.96,
                    "capital_return": 0.0,
                    "ledger_fill_count": 3,
                    "ledger_committed": True,
                },
                event_id=str(uuid.uuid4()),
                created_at="2026-12-11T01:00:00Z",
            )
            # The runtime's book after all of it: 0050 sold flat (closed rows are not published) and the
            # reverse split truncated 7000 * 0.14285714 = 999.99998 shares to 1000 at 3.28 * 7000 / 1000.
            book_ev = _book_event(
                emitter,
                rows=(_book_row("00632R.TW", "eq:00632R", "00632R", 1000.0, 22.96),),
                cash=811_350.0 + 4000.0 * 47.57 - 7000.0 * 3.28, fill_count=3,
                created_at="2026-12-11T01:00:05Z",
            )
            # Deliver BUY, SELL, then delayed CA, then 00632R BUY + truncated reverse-split CA, then the book.
            accepted = [await svc.ingest(ev) for ev in (buy_ev, sell_ev, delayed_ca, buy_rev, rev_ca, book_ev)]
            await asyncio.sleep(0.05)
            summary = svc.get_runtime_summary(_known_binding().runtime_id)
            dlq = svc.get_dlq_entries()
            await svc.stop(graceful=True)
            return accepted, summary, dlq

        accepted, summary, dlq = asyncio.run(scenario())
        self.assertEqual(accepted, [True, True, True, True, True, True])
        self.assertEqual(dlq, [])
        self.assertIsNotNone(summary)
        self.assertEqual(summary["positions_source"], "ledger_book")
        self.assertEqual(summary["executed_trade_count"], 3)
        self.assertNotIn("_positions_by_symbol", summary)  # telemetry keeps no second book
        (pos,) = summary["positions"]
        self.assertEqual(pos["symbol"], "00632R.TW")
        self.assertEqual(pos["quantity"], 1000.0)
        self.assertAlmostEqual(
            summary["ledger_cash"],
            811_350.0 + 4000.0 * 47.57 - 7000.0 * 3.28,
            places=6,
        )

    def test_canonical_batch_read_cross_run_and_ineligible_guards(self):
        async def scenario():
            summary_store = RuntimeSummaryProjectionStore(heartbeat_stale_after_seconds=60)
            binding = _known_binding()
            tid = "tenant-paper-recon"

            snap_runA = _paper_event(
                event_type="position_snapshot",
                event_id="evt-snap-runA",
                created_at="2026-05-01T00:01:00Z",
                metrics={"position_qty": 100.0, "price": 500.0, "cash": 50000.0},
                metadata={
                    "run_id": "run-A",
                    "signal_id": "sig-A",
                    "persona_id": "persona-paper-contract",
                    "sequence_no": 7,
                },
            )
            snap_runA.update({
                "tenant_id": tid,
                "trace_id": str(uuid.uuid4()),
                "run_id": "run-A",
                "signal_id": "sig-A",
                "sequence_no": 7,
                "authority_refs": {"persona_id": "persona-paper-contract"},
            })

            order_runB = _paper_event(
                event_type="order_submitted",
                event_id="evt-order-runB",
                created_at="2026-05-01T00:02:00Z",
                metrics={"order_qty": 50.0},
                metadata={
                    "run_id": "run-B",
                    "signal_id": "sig-B",
                    "persona_id": "persona-paper-contract",
                    "sequence_no": 4,
                },
            )
            order_runB.update({
                "tenant_id": tid,
                "trace_id": str(uuid.uuid4()),
                "run_id": "run-B",
                "signal_id": "sig-B",
                "sequence_no": 4,
                "authority_refs": {"persona_id": "persona-paper-contract"},
            })

            db_store = {
                "evt-snap-runA": dict(snap_runA, ingested_seq=101),
                "evt-order-runB": dict(order_runB, ingested_seq=102),
            }

            fake_reader_calls = []

            def fake_event_reader(ids, tenant_id=None, event_types=None):
                fake_reader_calls.append({"ids": list(ids), "tenant_id": tenant_id, "event_types": event_types})
                if event_types is not None:
                    return {k: v for k, v in db_store.items() if k in ids and v.get("event_type") in event_types}
                return {k: v for k, v in db_store.items() if k in ids}

            svc = TelemetryIngestService(
                schema_path=SCHEMA_PATH,
                binding_store=_StubBindingStore(),
                runtime_summary_store=summary_store,
                event_reader=fake_event_reader,
                batch_size=10,
                batch_interval=0.01,
            )
            await svc.start()
            try:
                await svc.ingest(snap_runA)
                await svc.ingest(order_runB)
                await asyncio.sleep(0.05)

                raw_summary = summary_store.get(binding.runtime_id, tenant_id=tid)
                self.assertEqual(raw_summary["last_lifecycle_identity"]["run_id"], "run-B")
                self.assertEqual(raw_summary["last_lifecycle_identity"]["event_type"], "order_submitted")

                summaries = svc.list_runtime_summaries(tenant_id=tid)
                self.assertEqual(len(summaries), 1)
                selected = summaries[0].get("committed_position_snapshot")
                self.assertIsNotNone(selected)
                self.assertEqual(selected["event_id"], "evt-snap-runA")
                self.assertEqual(selected["run_id"], "run-A")
                self.assertEqual(selected["metrics"]["position_qty"], 100.0)
                self.assertEqual(selected["metrics"]["price"], 500.0)
                self.assertEqual(selected["metrics"]["cash"], 50000.0)

                # Observed cardinality: reader was called with reconciliation event_types,
                # and unrelated lifecycle payload evt-order-runB was not hydrated
                self.assertEqual(len(fake_reader_calls), 1)
                self.assertEqual(
                    fake_reader_calls[0]["event_types"],
                    ("position_snapshot", "reconciliation_completed", "reconciliation_failed"),
                )
                self.assertIn("evt-snap-runA", fake_reader_calls[0]["ids"])
                self.assertIn("evt-order-runB", fake_reader_calls[0]["ids"])
                hydrated = fake_event_reader(
                    fake_reader_calls[0]["ids"],
                    tenant_id=tid,
                    event_types=fake_reader_calls[0]["event_types"],
                )
                self.assertIn("evt-snap-runA", hydrated)
                self.assertNotIn("evt-order-runB", hydrated)

                # Already-enriched summaries are skipped before collecting IDs and not queried
                already_enriched_summary = copy.deepcopy(summaries[0])
                reader_call_count = len(fake_reader_calls)
                svc._enrich_with_committed_position_snapshots([already_enriched_summary], tenant_id=tid)
                self.assertEqual(len(fake_reader_calls), reader_call_count)

                # When one summary is enriched and a second is not, only the un-enriched summary's IDs are queried
                not_yet_enriched = {
                    "tenant_id": tid,
                    "binding_id": "binding-second",
                    "runtime_id": "rt-second",
                    "recent_lifecycle_event_ids": ["evt-second-target"],
                }
                queried_mixed = []
                def mixed_reader(ids, tenant_id=None, **kw):
                    queried_mixed.extend(ids)
                    return {}
                svc._event_reader = mixed_reader
                svc._enrich_with_committed_position_snapshots([already_enriched_summary, not_yet_enriched], tenant_id=tid)
                self.assertEqual(queried_mixed, ["evt-second-target"])

                # Reader TypeError propagates directly without swallowing or tenant-less fallback
                err_reader_calls = []
                def raising_reader(ids, tenant_id=None, event_types=None):
                    err_reader_calls.append({"ids": list(ids), "tenant_id": tenant_id, "event_types": event_types})
                    raise TypeError("simulated reader internal TypeError")
                svc._event_reader = raising_reader
                with self.assertRaises(TypeError):
                    svc.list_runtime_summaries(tenant_id=tid)
                self.assertEqual(len(err_reader_calls), 1)
                self.assertEqual(err_reader_calls[0]["tenant_id"], tid)
                self.assertEqual(
                    err_reader_calls[0]["event_types"],
                    ("position_snapshot", "reconciliation_completed", "reconciliation_failed"),
                )

                # AC3: Uncommitted / absence in event reader fails closed
                svc._event_reader = lambda ids, tenant_id=None, **kw: {}
                self.assertNotIn("committed_position_snapshot", svc.list_runtime_summaries(tenant_id=tid)[0])

                # AC1: Cross-tenant guard
                svc._event_reader = lambda ids, tenant_id=None, **kw: {
                    "evt-snap-runA": dict(snap_runA, tenant_id="other-tenant", ingested_seq=101)
                }
                self.assertNotIn("committed_position_snapshot", svc.list_runtime_summaries(tenant_id=tid)[0])

                # AC1: Cross-binding guard
                svc._event_reader = lambda ids, tenant_id=None, **kw: {
                    "evt-snap-runA": dict(snap_runA, binding_id="other-binding", ingested_seq=101)
                }
                self.assertNotIn("committed_position_snapshot", svc.list_runtime_summaries(tenant_id=tid)[0])

                # AC1: Cross-runtime guard
                svc._event_reader = lambda ids, tenant_id=None, **kw: {
                    "evt-snap-runA": dict(snap_runA, runtime_id="other-runtime", ingested_seq=101)
                }
                self.assertNotIn("committed_position_snapshot", svc.list_runtime_summaries(tenant_id=tid)[0])

                # AC1: Cross-artifact guard
                svc._event_reader = lambda ids, tenant_id=None, **kw: {
                    "evt-snap-runA": dict(snap_runA, artifact_id="other-artifact", ingested_seq=101)
                }
                self.assertNotIn("committed_position_snapshot", svc.list_runtime_summaries(tenant_id=tid)[0])

                # AC1 / AC3: Missing numeric metrics guard
                svc._event_reader = lambda ids, tenant_id=None, **kw: {
                    "evt-snap-runA": dict(snap_runA, metrics={}, ingested_seq=101)
                }
                self.assertNotIn("committed_position_snapshot", svc.list_runtime_summaries(tenant_id=tid)[0])

                # Real positive DB sequence guard: bool is not sequence (True != valid seq)
                svc._event_reader = lambda ids, tenant_id=None, **kw: {
                    "evt-snap-runA": dict(snap_runA, ingested_seq=True)
                }
                self.assertNotIn("committed_position_snapshot", svc.list_runtime_summaries(tenant_id=tid)[0])

                # Finite numeric metrics guard (reject inf/nan)
                svc._event_reader = lambda ids, tenant_id=None, **kw: {
                    "evt-snap-runA": dict(snap_runA, metrics={"position_qty": float("inf"), "price": 500.0, "cash": 50000.0}, ingested_seq=101)
                }
                self.assertNotIn("committed_position_snapshot", svc.list_runtime_summaries(tenant_id=tid)[0])

                # 512 bound check: event reader receives at most 512 event ids per ring, and multiple summaries do not starve each other
                queried_counts = []
                def count_reader(ids, tenant_id=None, **kw):
                    queried_counts.append(len(ids))
                    return {}
                svc._event_reader = count_reader
                summary_key = list(summary_store._summaries.keys())[0]
                summary_store._summaries[summary_key]["recent_lifecycle_event_ids"] = [f"evt-{i}" for i in range(1000)]
                svc.list_runtime_summaries(tenant_id=tid)
                self.assertEqual(queried_counts[-1], 512)

                # Two summaries with 512 and 1 event IDs: neither is starved
                two_summaries = [
                    {"recent_lifecycle_event_ids": [f"first-{i}" for i in range(512)]},
                    {"recent_lifecycle_event_ids": ["second-target-id"]},
                ]
                queried_ids = []
                svc._event_reader = lambda ids, tenant_id=None, **kw: queried_ids.extend(ids) or {}
                svc._enrich_with_committed_position_snapshots(two_summaries, tenant_id=tid)
                self.assertIn("second-target-id", queried_ids)
                self.assertEqual(len(queried_ids), 513)

                # Second bindings / older eligible positions are not lost by a global/recent100 shortcut
                older_snap = dict(snap_runA, event_id="evt-older-snap", sequence_no=2)
                second_snap = dict(snap_runA, event_id="evt-second-snap", binding_id="binding-2", runtime_id="rt-2", sequence_no=5)
                db_store["evt-older-snap"] = dict(older_snap, ingested_seq=90)
                db_store["evt-second-snap"] = dict(second_snap, ingested_seq=95)
                ring_with_older_snap = ["evt-older-snap"] + [f"newer-lifecycle-{i}" for i in range(129)]
                summary_ring_deep = {
                    "tenant_id": tid,
                    "binding_id": binding.binding_id,
                    "runtime_id": binding.runtime_id,
                    "artifact_id": binding.artifact_id,
                    "artifact_version": binding.artifact_version,
                    "plan_id": binding.plan_id,
                    "capital_pool_id": binding.capital_pool_id,
                    "persona_capital_binding_id": "pcb-paper-contract",
                    "persona_id": "persona-paper-contract",
                    "recent_lifecycle_event_ids": ring_with_older_snap,
                }
                summary_second_binding = {
                    "tenant_id": tid,
                    "binding_id": "binding-2",
                    "runtime_id": "rt-2",
                    "artifact_id": binding.artifact_id,
                    "artifact_version": binding.artifact_version,
                    "plan_id": binding.plan_id,
                    "capital_pool_id": binding.capital_pool_id,
                    "persona_capital_binding_id": "pcb-paper-contract",
                    "persona_id": "persona-paper-contract",
                    "recent_lifecycle_event_ids": ["evt-second-snap"],
                }
                svc._event_reader = fake_event_reader
                multi_enriched = svc._enrich_with_committed_position_snapshots(
                    [summary_ring_deep, summary_second_binding], tenant_id=tid
                )
                self.assertIn("committed_position_snapshot", multi_enriched[0])
                self.assertEqual(multi_enriched[0]["committed_position_snapshot"]["event_id"], "evt-older-snap")
                self.assertIn("committed_position_snapshot", multi_enriched[1])
                self.assertEqual(multi_enriched[1]["committed_position_snapshot"]["event_id"], "evt-second-snap")

                summary_store._summaries[summary_key]["recent_lifecycle_event_ids"] = ["evt-snap-runA", "evt-order-runB"]

                # Missing cash fail-closed: candidate with only position_qty and price (no cash) is rejected
                partial_snap = copy.deepcopy(snap_runA)
                partial_snap["metrics"].pop("cash", None)
                partial_snap["ingested_seq"] = 101
                svc._event_reader = lambda ids, tenant_id=None, **kw: {"evt-snap-runA": partial_snap}
                self.assertNotIn("committed_position_snapshot", svc.list_runtime_summaries(tenant_id=tid)[0])

                # Tenant conflict guard: conflicting tenant in metadata vs event root is rejected
                conflict_snap = copy.deepcopy(snap_runA)
                conflict_snap["tenant_id"] = tid
                conflict_snap.setdefault("metadata", {})["tenant_id"] = "other-conflicting-tenant"
                conflict_snap["ingested_seq"] = 101
                svc._event_reader = lambda ids, tenant_id=None, **kw: {"evt-snap-runA": conflict_snap}
                self.assertNotIn("committed_position_snapshot", svc.list_runtime_summaries(tenant_id=tid)[0])

                # Missing plan guard: candidate without plan_id or deployment_plan_id is rejected (no synthesis)
                no_plan_snap = copy.deepcopy(snap_runA)
                no_plan_snap.pop("plan_id", None)
                no_plan_snap.pop("deployment_plan_id", None)
                no_plan_snap["ingested_seq"] = 101
                svc._event_reader = lambda ids, tenant_id=None, **kw: {"evt-snap-runA": no_plan_snap}
                self.assertNotIn("committed_position_snapshot", svc.list_runtime_summaries(tenant_id=tid)[0])

                # get_runtime_summary returns raw stored summary without triggering event_reader
                reader_called = []
                svc._event_reader = lambda ids, tenant_id=None, **kw: reader_called.append(True) or {}
                raw_got = svc.get_runtime_summary(binding.runtime_id, tenant_id=tid)
                self.assertIsNotNone(raw_got)
                self.assertNotIn("committed_position_snapshot", raw_got)
                self.assertEqual(len(reader_called), 0)

                # AC2: Already-reconciled position snapshot exclusion
                term_event = _paper_event(
                    event_type="reconciliation_completed",
                    event_id="evt-term-runA",
                    created_at="2026-05-01T00:03:00Z",
                    metadata={
                        "run_id": "run-A",
                        "signal_id": "sig-A",
                        "persona_id": "persona-paper-contract",
                        "sequence_no": 8,
                    },
                )
                term_event.update({
                    "tenant_id": tid,
                    "trace_id": str(uuid.uuid4()),
                    "causal_parent_id": "evt-snap-runA",
                    "run_id": "run-A",
                    "sequence_no": 8,
                    "ingested_seq": 103,
                })
                # If terminal event belongs to another tenant, it does not exclude candidate
                other_term = dict(term_event, tenant_id="other-tenant")
                db_store_term = dict(db_store, **{"evt-term-runA": other_term})
                svc._event_reader = lambda ids, tenant_id=None, **kw: {k: v for k, v in db_store_term.items() if k in ids}
                summary_store.project_event(other_term)
                self.assertIn("committed_position_snapshot", svc.list_runtime_summaries(tenant_id=tid)[0])

                # When terminal matches current tenant/binding/plan, it excludes candidate
                db_store["evt-term-runA"] = term_event
                summary_store.project_event(term_event)
                svc._event_reader = fake_event_reader
                self.assertNotIn("committed_position_snapshot", svc.list_runtime_summaries(tenant_id=tid)[0])
            finally:
                await svc.stop(graceful=False)

        asyncio.run(scenario())

    def test_authoritative_binding_lookup_offloads_from_asyncio_writer_loop(self):
        async def scenario():
            loop = asyncio.get_running_loop()
            main_thread_id = threading.get_ident()
            store = _ControlledBindingStore()
            written_batches: list[list[dict[str, Any]]] = []
            write_in_flight = asyncio.Event()
            can_finish_write = asyncio.Event()
            can_finish_write.set()

            async def controlled_write_fn(batch: list[dict[str, Any]]) -> WriteResult:
                written_batches.append(batch)
                write_in_flight.set()
                await can_finish_write.wait()
                return WriteResult.ok(len(batch))

            svc = TelemetryIngestService(
                schema_path=SCHEMA_PATH,
                binding_store=store,
                write_fn=controlled_write_fn,
                batch_size=1,
                batch_interval=0.01,
            )
            await svc.start()

            try:
                # 1. Normal validation path with concurrent write progress:
                event_a = _paper_event(event_id="evt-paper-A")
                can_finish_write.clear()
                write_in_flight.clear()

                accepted_a = await svc.ingest(event_a)
                self.assertTrue(accepted_a)
                # Wait until background writer picks up Event A and enters write_fn
                await write_in_flight.wait()

                # Writer is now paused in write_fn awaiting can_finish_write.
                # Prepare Event B with blocking lookup
                event_b = _paper_event(event_id="evt-paper-B")
                store.block_lookups()
                loop_callback_ran = False

                def loop_callback():
                    nonlocal loop_callback_ran
                    loop_callback_ran = True

                # Start Event B ingestion concurrently
                ingest_b_task = asyncio.create_task(svc.ingest(event_b))

                # Wait for Event B to enter get_binding on a worker thread
                await asyncio.to_thread(store.lookup_started.wait, 5.0)
                self.assertTrue(store.lookup_started.is_set())
                self.assertIsNotNone(store.lookup_thread_id)
                self.assertNotEqual(store.lookup_thread_id, main_thread_id)

                # Event B is currently blocked in get_binding.
                # Verify Event B has NOT entered buffer yet (authority awaited before buffer)
                self.assertFalse(ingest_b_task.done())
                self.assertEqual(svc._buffer.size(), 0)

                # Show pending write (Event A) and loop callback can progress while B is in lookup
                loop.call_soon(loop_callback)
                can_finish_write.set()

                # Allow loop to process writer completion and loop callback
                await asyncio.sleep(0.02)
                self.assertTrue(loop_callback_ran)
                self.assertEqual(len(written_batches), 1)
                self.assertEqual(written_batches[0][0]["event_id"], "evt-paper-A")

                # Event B must STILL be awaiting authority lookup and NOT in buffer
                self.assertFalse(ingest_b_task.done())
                self.assertEqual(svc._buffer.size(), 0)

                # Release Event B lookup and confirm admission
                store.release_lookups()
                accepted_b = await ingest_b_task
                self.assertTrue(accepted_b)

                # Let writer flush Event B
                await asyncio.sleep(0.05)
                self.assertEqual(len(written_batches), 2)
                self.assertEqual(written_batches[1][0]["event_id"], "evt-paper-B")

                # 2. Duplicate validation path:
                # Event B is now seen. Ingest duplicate with blocking lookup.
                store.block_lookups()
                dup_loop_callback_ran = False

                def dup_loop_callback():
                    nonlocal dup_loop_callback_ran
                    dup_loop_callback_ran = True

                ingest_dup_task = asyncio.create_task(svc.ingest(dict(event_b)))
                await asyncio.to_thread(store.lookup_started.wait, 5.0)
                self.assertTrue(store.lookup_started.is_set())
                self.assertFalse(ingest_dup_task.done())

                # Show loop callback progresses while duplicate is waiting for lookup
                loop.call_soon(dup_loop_callback)
                await asyncio.sleep(0.02)
                self.assertTrue(dup_loop_callback_ran)
                self.assertFalse(ingest_dup_task.done())

                # Release duplicate lookup
                store.release_lookups()
                accepted_dup = await ingest_dup_task
                self.assertTrue(accepted_dup)
                self.assertEqual(svc.stats()["service"]["total_duplicates"], 1)

                # 3. Retain original rejection/identity/idempotency negatives:
                # 3.a Unknown binding rejection
                bad_binding_event = _paper_event(
                    event_id="evt-bad-binding",
                    binding_id="unknown-binding-uuid",
                )
                rejected_binding = await svc.ingest(bad_binding_event)
                self.assertFalse(rejected_binding)

                # 3.b Runtime identity mismatch rejection
                mismatch_event = _paper_event(
                    event_id="evt-mismatch",
                    binding_id=KNOWN_BINDING_ID,
                )
                mismatch_event["runtime_id"] = "rt-wrong-mismatch"
                rejected_mismatch = await svc.ingest(mismatch_event)
                self.assertFalse(rejected_mismatch)

                # 3.c Duplicate content mismatch rejection
                content_mismatch_event = dict(event_b)
                content_mismatch_event["metrics"] = {"heartbeat": 9999}
                rejected_dup_mismatch = await svc.ingest(content_mismatch_event)
                self.assertFalse(rejected_dup_mismatch)

                # 3.d Concurrent same-ID ingestion ordering and conflicting-content rejection:
                store.block_lookups()
                concurrent_evt_1 = _paper_event(
                    event_id="evt-concurrent-same-id",
                    binding_id=KNOWN_BINDING_ID,
                    metrics={"heartbeat": 10},
                )
                concurrent_evt_2 = _paper_event(
                    event_id="evt-concurrent-same-id",
                    binding_id=KNOWN_BINDING_ID,
                    metrics={"heartbeat": 20},
                )
                task_1 = asyncio.create_task(svc.ingest(concurrent_evt_1))
                task_2 = asyncio.create_task(svc.ingest(concurrent_evt_2))
                await asyncio.to_thread(store.lookup_started.wait, 5.0)
                self.assertTrue(store.lookup_started.is_set())
                store.release_lookups()
                outcomes = await asyncio.gather(task_1, task_2)
                self.assertEqual(outcomes, [True, False])
                self.assertEqual(svc._seen_event_ids["evt-concurrent-same-id"]["metrics"], {"heartbeat": 10})
                self.assertNotIn("evt-concurrent-same-id", svc._event_locks)

                # 3.e Concurrent same-ID ingestion with identical content:
                store.block_lookups()
                concurrent_dup_1 = _paper_event(
                    event_id="evt-concurrent-identical",
                    binding_id=KNOWN_BINDING_ID,
                    metrics={"heartbeat": 100},
                )
                concurrent_dup_2 = _paper_event(
                    event_id="evt-concurrent-identical",
                    binding_id=KNOWN_BINDING_ID,
                    metrics={"heartbeat": 100},
                )
                task_dup_1 = asyncio.create_task(svc.ingest(concurrent_dup_1))
                task_dup_2 = asyncio.create_task(svc.ingest(concurrent_dup_2))
                await asyncio.to_thread(store.lookup_started.wait, 5.0)
                self.assertTrue(store.lookup_started.is_set())
                store.release_lookups()
                dup_outcomes = await asyncio.gather(task_dup_1, task_dup_2)
                self.assertEqual(dup_outcomes, [True, True])
                self.assertEqual(svc._seen_event_ids["evt-concurrent-identical"]["metrics"], {"heartbeat": 100})
                self.assertNotIn("evt-concurrent-identical", svc._event_locks)

                # 3.f Cancelled same-ID waiter cleanup without leaking lock entry or unacquired release:
                store.block_lookups()
                cancel_evt_a = _paper_event(
                    event_id="evt-concurrent-cancelled-waiter",
                    binding_id=KNOWN_BINDING_ID,
                    metrics={"heartbeat": 50},
                )
                cancel_evt_b = _paper_event(
                    event_id="evt-concurrent-cancelled-waiter",
                    binding_id=KNOWN_BINDING_ID,
                    metrics={"heartbeat": 60},
                )
                task_cancel_a = asyncio.create_task(svc.ingest(cancel_evt_a))
                task_cancel_b = asyncio.create_task(svc.ingest(cancel_evt_b))
                # Wait until Task A enters lookup on worker thread (holding lock, refcount >= 1)
                await asyncio.to_thread(store.lookup_started.wait, 5.0)
                self.assertTrue(store.lookup_started.is_set())
                # Allow loop to process Task B up to lock.acquire() wait
                await asyncio.sleep(0.01)
                self.assertFalse(task_cancel_b.done())
                # Cancel only Task B while waiting
                task_cancel_b.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task_cancel_b
                # Release lookups and let Task A complete
                store.release_lookups()
                accepted_cancel_a = await task_cancel_a
                self.assertTrue(accepted_cancel_a)
                self.assertEqual(
                    svc._seen_event_ids["evt-concurrent-cancelled-waiter"]["metrics"],
                    {"heartbeat": 50},
                )
                # Verify lock entry is fully cleaned up (no leak of unlocked refcount)
                self.assertNotIn("evt-concurrent-cancelled-waiter", svc._event_locks)

                # Subsequent identical duplicate succeeds and cleans up lock
                accepted_dup_after_cancel = await svc.ingest(dict(cancel_evt_a))
                self.assertTrue(accepted_dup_after_cancel)
                self.assertNotIn("evt-concurrent-cancelled-waiter", svc._event_locks)

                # Subsequent conflicting duplicate rejects to DLQ and cleans up lock
                rejected_conflict_after_cancel = await svc.ingest(dict(cancel_evt_b))
                self.assertFalse(rejected_conflict_after_cancel)
                self.assertNotIn("evt-concurrent-cancelled-waiter", svc._event_locks)

                dlq = svc.get_dlq_entries()
                reasons = [e["reason"].lower() for e in dlq]
                tags = [e["tags"] for e in dlq]

                self.assertTrue(any(TAG_BINDING_MISMATCH in t for t in tags))
                self.assertTrue(any("not found in runtimebinding store" in r for r in reasons))
                self.assertTrue(any("runtimebinding identity mismatch" in r for r in reasons))
                self.assertTrue(any("content mismatch for duplicate event_id" in r for r in reasons))
                self.assertTrue(any("content mismatch for duplicate event_id=evt-concurrent-same-id" in r for r in reasons))
                self.assertTrue(any("content mismatch for duplicate event_id=evt-concurrent-cancelled-waiter" in r for r in reasons))

            finally:
                store.release_lookups()
                can_finish_write.set()
                await svc.stop(graceful=True)
                self.assertEqual(len(svc._event_locks), 0)

        asyncio.run(scenario())

    def test_paper_futures_settled_margin_call_and_forced_liquidation_ingest_and_project_terminal_nonfill(self):
        from datetime import datetime, timezone
        from services.trade_journey.lifecycle_noop_order import (
            PAPER_FUTURES_TERMINAL_NONFILL_EVENT_TYPES,
            is_noop_order,
        )
        from services.trade_journey.lifecycle_projector import (
            LIFECYCLE_EVENT_TYPES,
            LifecycleProjector,
        )
        from services.trade_journey.materializer import JourneyMaterializer

        expected_types = (
            "paper_futures_settled",
            "paper_margin_call",
            "paper_forced_liquidation",
        )
        for et in expected_types:
            self.assertIn(et, PAPER_FUTURES_TERMINAL_NONFILL_EVENT_TYPES)
            self.assertIn(et, LIFECYCLE_EVENT_TYPES)

        async def scenario():
            svc = TelemetryIngestService(
                schema_path=SCHEMA_PATH,
                binding_store=_StubBindingStore(),
                batch_size=10,
                batch_interval=0.01,
            )
            await svc.start()
            emitter = RuntimeTelemetryEmitter(_runtime_identity(), _FakeBindingResolver())
            for idx, et in enumerate(expected_types, start=1):
                journey_id = str(uuid.uuid4())
                trace_id = str(uuid.uuid4())
                ev = emitter.build_event(
                    et,
                    {"fill_quantity": 0.0},
                    metadata={
                        "symbol": "2330.TW",
                        "instrument_id": "ssf:QFF:202611",
                        "kind": "stock_future",
                        "contract_month": "202611",
                        "multiplier": 100.0,
                        "decision_status": "no_order",
                        "order_status": "not_submitted",
                        "risk_status": "skipped",
                        "submitted_to_broker": False,
                        "run_id": f"run-fut-{idx}",
                        "signal_id": f"sig-fut-{idx}",
                        "sequence_no": 1,
                    },
                    event_id=str(uuid.uuid4()),
                    created_at=f"2026-11-18T05:30:0{idx}Z",
                )
                self.assertTrue(await svc.ingest(ev))
                self.assertTrue(is_noop_order(ev))
                proj_ev = copy.deepcopy(ev)
                proj_ev["correlation_envelope"] = {
                    "schema_version": "trade-journey-envelope/1",
                    "tenant_id": "tenant-paper-futures",
                    "environment": "paper",
                    "journey_id": journey_id,
                    "correlation_id": journey_id,
                    "trace_id": trace_id,
                    "event_id": proj_ev["event_id"],
                    "causation_event_id": str(uuid.uuid4()),
                    "event_time": proj_ev["created_at"],
                    "emitted_at": proj_ev["created_at"],
                    "received_at": proj_ev["created_at"],
                    "producer": "paper_runtime",
                    "producer_revision": 1,
                }
                specs = LifecycleProjector._stage_specs(proj_ev)
                self.assertEqual(
                    specs,
                    [("risk_evaluation", "skipped"), ("order_submission", "skipped")],
                )
                identity = LifecycleProjector._identity(proj_ev)
                entry = {
                    "event": proj_ev,
                    "identity": identity,
                    "sequence_no": 1,
                    "ingested_seq": idx,
                    "ingested_at": proj_ev["created_at"],
                    "source_mode": "live",
                    "accepted_live": True,
                }
                j_events = LifecycleProjector._journey_events(entry)
                self.assertEqual(len(j_events), 2)
                reducer = JourneyMaterializer(as_of=datetime.now(timezone.utc))
                reducer.rebuild(j_events)
                projection = reducer.get(
                    journey_id,
                    tenant_id=identity["tenant_id"],
                    environment=identity["environment"],
                )
                self.assertIsNotNone(projection)
                self.assertEqual(projection.snapshot["status"], "no_order")
            await svc.stop(graceful=True)

        asyncio.run(scenario())


# --- LEAN base fill callback (INSTRUMENT-AWARE-TELEMETRY-BFF-DRIFT-20261107 AC 7) ---
_LEAN_DIR = Path(__file__).resolve().parents[2] / "integrations" / "lean"
if str(_LEAN_DIR) not in sys.path:
    sys.path.insert(0, str(_LEAN_DIR))

from pantheon_algo.base import EngineReplayAlgo, PersistentLeanObjectStore  # noqa: E402

_LEAN_CONTEXT_ENV = {
    "PANTHEON_RUNTIME_BINDING_ID": "rtb-paper-001",
    "PANTHEON_RUNTIME_ID": "rt-paper-001",
    "PANTHEON_DEPLOYMENT_PLAN_ID": "dp-paper-001",
    "PANTHEON_DEPLOYMENT_STAGE": "paper",
    "PANTHEON_RUNTIME_ROLE": "paper",
    "PANTHEON_ARTIFACT_ID": "art-001",
    "PANTHEON_ARTIFACT_VERSION": "1.0.0",
    "PANTHEON_ARTIFACT_CHECKSUM": "sha256:abc",
    "PANTHEON_STRATEGY_ID": "strat-001",
    "PANTHEON_CAPITAL_POOL_ID": "pool-001",
    "PANTHEON_PERSONA_CAPITAL_BINDING_ID": "pcb-001",
    "PANTHEON_ENGINE_BRIDGE_REMOTE": "ajoe734/pantheon-lean.git",
    "PANTHEON_ENGINE_BRIDGE_SOURCE_PATH": "pantheon/lean",
    "PANTHEON_ENGINE_BRIDGE_COMMIT": "abc123",
    "PANTHEON_RUNTIME_ADAPTER_VERSION": "0.1.0",
    "PANTHEON_TRACE_ID": "trace-001",
    "PANTHEON_CORRELATION_ID": "corr-001",
}


@contextmanager
def patched_env(values: dict[str, str]):
    keys = set(values) | {key for key in os.environ if key.startswith("PANTHEON_")}
    previous = {key: os.environ.get(key) for key in keys}
    try:
        for key in keys:
            os.environ.pop(key, None)
        os.environ.update(values)
        yield
    finally:
        for key in keys:
            os.environ.pop(key, None)
        for key, value in previous.items():
            if value is not None:
                os.environ[key] = value


class TestInstrumentAwareLineageContext(unittest.TestCase):
    """INSTRUMENT-AWARE-TELEMETRY-BFF-DRIFT-20261107 (AC 2)."""

    def test_stock_future_fill_keeps_instrument_fields_in_order_context(self) -> None:
        adapter = FeedbackStoreAdapter()
        event = {
            "event_id": "evt-ssf-fill-001",
            "event_type": "paper_fill_simulated",
            "created_at": "2026-11-05T01:02:00Z",
            "execution_mode": "paper",
            "binding_id": "rb-ssf-001",
            "target": {"strategy_id": "strat-ssf", "registry_id": "reg-ssf"},
            "metrics": {"fill_quantity": 2.0, "fill_price": 2300.0},
            "metadata": {
                "symbol": "2330.TWSE",
                "broker": "shioaji_paper",
                "sec_type": "future",
                "currency": "TWD",
                "instrument_id": "ssf:QFF:202611",
                "kind": "stock_future",
                "multiplier": 100.0,
                "contract_month": "202611",
                "fee": 40.0,
                "tax": 10.0,
                "initial_margin_reserved": 92000.0,
                "reason_code": "long_lever",
            },
        }
        adapter.ingest_telemetry_event(event, "strat-ssf", "paper")
        records = adapter.query_lineage_records("runtime_binding", "rb-ssf-001")
        self.assertEqual(len(records), 1)
        ctx = records[0]["order_context"]
        self.assertEqual(ctx["instrument_id"], "ssf:QFF:202611")
        self.assertEqual(ctx["kind"], "stock_future")
        self.assertEqual(ctx["multiplier"], 100.0)
        self.assertEqual(ctx["contract_month"], "202611")
        self.assertEqual(ctx["reason_code"], "long_lever")
        self.assertEqual(ctx["initial_margin_reserved"], 92000.0)

    def test_cash_share_fill_order_context_has_no_instrument_fields(self) -> None:
        adapter = FeedbackStoreAdapter()
        event = {
            "event_id": "evt-cash-fill-001",
            "event_type": "paper_fill_simulated",
            "created_at": "2026-11-05T01:02:00Z",
            "execution_mode": "paper",
            "binding_id": "rb-cash-001",
            "target": {"strategy_id": "strat-cash", "registry_id": "reg-cash"},
            "metrics": {"fill_quantity": -5.0, "fill_price": 2299.0},
            "metadata": {"symbol": "2330.TWSE", "broker": "shioaji_paper", "currency": "TWD"},
        }
        adapter.ingest_telemetry_event(event, "strat-cash", "paper")
        ctx = adapter.query_lineage_records("runtime_binding", "rb-cash-001")[0]["order_context"]
        for absent in ("instrument_id", "kind", "multiplier", "contract_month"):
            self.assertNotIn(absent, ctx)


class _OrderEvent:
    """Minimal stand-in for a LEAN OrderEvent; extra attributes are set per test."""

    Status = "Filled"

    def __init__(self, **attributes: object) -> None:
        self.OrderId = 42
        self.Symbol = "2330"
        self.FillPrice = 2300.0
        self.FillQuantity = 2.0
        for name, value in attributes.items():
            setattr(self, name, value)


class ExtendedFillFieldTests(unittest.TestCase):
    """INSTRUMENT-AWARE-TELEMETRY-BFF-DRIFT-20261107 (AC 7): the LEAN base accepts extended fills."""

    def _algo(self) -> EngineReplayAlgo:
        algo = EngineReplayAlgo(object_store=PersistentLeanObjectStore())
        algo.Initialize()
        return algo

    def test_fill_carrying_instrument_id_and_multiplier_is_processed(self) -> None:
        with patched_env(_LEAN_CONTEXT_ENV):
            algo = self._algo()
            algo.OnOrderEvent(
                _OrderEvent(
                    InstrumentId="ssf:QFF:202611",
                    Multiplier=100.0,
                    Kind="stock_future",
                    ContractMonth="202611",
                )
            )

        (record,) = algo.executed_orders
        self.assertEqual(record["fill_quantity"], 2.0)
        self.assertEqual(record["status"], "FILLED")
        self.assertEqual(record["instrument_id"], "ssf:QFF:202611")
        self.assertEqual(record["multiplier"], 100.0)
        self.assertEqual(record["kind"], "stock_future")
        self.assertEqual(record["contract_month"], "202611")
        event = algo._last_pantheon_event
        self.assertEqual(event["event_type"], "OrderFilledReplay")
        self.assertEqual(event["metrics"]["fill_quantity"], 2.0)
        self.assertEqual(event["metadata"]["instrument_id"], "ssf:QFF:202611")
        self.assertEqual(event["metadata"]["multiplier"], 100.0)

    def test_negative_fill_quantity_is_a_sell(self) -> None:
        with patched_env(_LEAN_CONTEXT_ENV):
            algo = self._algo()
            algo.OnOrderEvent(_OrderEvent(FillQuantity=-5.0, InstrumentId="eq:2330", Multiplier=1.0))

        (record,) = algo.executed_orders
        self.assertEqual(record["action"], "SELL")
        self.assertEqual(record["fill_quantity"], -5.0)
        self.assertEqual(record["instrument_id"], "eq:2330")

    def test_cash_share_fill_without_extended_fields_is_unchanged(self) -> None:
        with patched_env(_LEAN_CONTEXT_ENV):
            algo = self._algo()
            algo.OnOrderEvent(_OrderEvent())

        (record,) = algo.executed_orders
        for absent in ("instrument_id", "multiplier", "kind", "contract_month"):
            self.assertNotIn(absent, record)
            self.assertNotIn(absent, algo._last_pantheon_event["metadata"])

    def test_malformed_extended_fields_are_skipped_not_fatal(self) -> None:
        with patched_env(_LEAN_CONTEXT_ENV):
            algo = self._algo()
            algo.OnOrderEvent(
                _OrderEvent(
                    InstrumentId=["not", "text"],
                    Multiplier="100",
                    Kind="   ",
                    ContractMonth=None,
                )
            )
            algo.OnOrderEvent(_OrderEvent(OrderId=43, Multiplier=float("nan")))
            algo.OnOrderEvent(_OrderEvent(OrderId=44, Multiplier=-100.0))
            algo.OnOrderEvent(_OrderEvent(OrderId=45, Multiplier=True))

        self.assertEqual(len(algo.executed_orders), 4)
        for record in algo.executed_orders:
            for absent in ("instrument_id", "multiplier", "kind", "contract_month"):
                self.assertNotIn(absent, record)


if __name__ == "__main__":
    unittest.main()
