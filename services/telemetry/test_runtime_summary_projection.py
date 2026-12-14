"""Tests for telemetry-owned runtime status projection."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from services.telemetry.runtime_summary import RuntimeSummaryProjectionStore


class TestPaperAccountSummaryCarry(unittest.TestCase):
    def setUp(self):
        from unittest.mock import Mock
        from services.execution.lean_runtime.test_paper_runtime import PaperAccountCarryTest
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader
        self.fixture = PaperAccountCarryTest
        self.bindings = self.fixture.bindings()
        self.rows = [self.fixture.fill("buy", "old", 1, 6, 100, 1)]
        self.rows[0]["metadata"].update(ledger_initial_cash=100000, fee=1, tax=0)
        self.owner = Mock()
        self.owner.get_binding.side_effect = lambda bid: next(b for b in self.bindings if b["binding_id"] == bid)
        self.owner.list_by_pool.side_effect = lambda _pool: self.bindings
        self.source = Mock()
        self.source.paper_account_snapshot.side_effect = lambda *_: {"complete": True, "events": self.rows}
        self.reader = CanonicalFillHistoryReader(None, self.source)

    def connect(self, store):
        store.set_paper_account_history_source(self.owner, self.reader)
        return store

    def heartbeat(self, binding="new"):
        event = dict(self.rows[0], event_id="heartbeat-" + binding, event_type="heartbeat",
                     binding_id=binding, created_at="2026-12-02T10:00:00Z", metrics={"heartbeat": 1})
        event["metadata"] = {"account_facts": {"fill_count": len(self.rows)}}
        return event

    def series_store(self, path=None):
        store = self.connect(RuntimeSummaryProjectionStore(path))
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
            restarted = self.connect(RuntimeSummaryProjectionStore(path))
            after = restarted.project_event(self.heartbeat())
            for key in ("quarter_equity_observations", "order_execution_observations",
                        "paper_account_lineage_binding_ids"):
                self.assertEqual(after[key], summary[key])
            # A rejected predecessor reclaim cannot erase the accepted carry.
            late = restarted.project_event(self.heartbeat("old"))
            self.assertEqual(late["binding_id"], "new")
            self.assertEqual(late["paper_account_lineage_binding_ids"], ["old", "new"])

    def test_unverified_forward_and_failed_recovery_clear_series_and_public_lineage(self):
        for failure in ("unverified", "incomplete"):
            with self.subTest(failure=failure):
                self.bindings = self.fixture.bindings()
                store = self.series_store()
                if failure == "unverified":
                    self.bindings[-1]["metadata"] = {}
                else:
                    self.source.paper_account_snapshot.side_effect = lambda *_: {"complete": False}
                # Simulate an earlier carry field: an unverified replacement
                # must remove it along with the historical series.
                current = next(iter(store._summaries.values()))
                current["paper_account_lineage_binding_ids"] = ["ancestor", "old"]
                event = self.heartbeat()
                event["metadata"]["runtime_binding_effective_at"] = event["created_at"]
                summary = store.project_event(event)
                self.assertEqual(summary["binding_id"], "new")
                for key in ("quarter_equity_observations", "order_execution_observations",
                            "paper_account_lineage_binding_ids"):
                    self.assertFalse(summary.get(key), key)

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
            store = self.connect(RuntimeSummaryProjectionStore(path))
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
            self.assertEqual(summary["executed_trade_count"], 2)
            self.assertEqual(summary["ledger_cash"], 100057)
            self.assertEqual(summary["positions"], [])
            self.assertEqual(summary["_cost_by_symbol"]["2330.TW"]["realized_pnl"], 60)
            self.assertEqual(summary["_cost_by_symbol"]["2330.TW"]["costs"], 3)
            self.assertEqual(self.source.paper_account_snapshot.call_count, 1)
            self.rows.append(sell)
            restarted = self.connect(RuntimeSummaryProjectionStore(path))
            summary = restarted.project_event(self.heartbeat())
            self.assertEqual(summary["executed_trade_count"], 2)
            self.assertEqual(summary["positions"], [])
            self.assertEqual(summary["ledger_cash"], 100057)
            late = store.project_event(dict(self.rows[0], event_id="late-parent"))
            self.assertEqual(late["binding_id"], "new")

    def test_recovery_of_already_reset_summary_includes_two_legacy_counter_ones(self):
        second = self.fixture.fill("new-buy", "new", 1, 2, 110, 2)
        self.rows.append(second)
        store = RuntimeSummaryProjectionStore()
        store.project_event(second)  # pre-release reset, missing predecessor
        self.connect(store)
        summary = store.project_event(self.heartbeat())
        self.assertEqual(summary["executed_trade_count"], 2)
        self.assertEqual(summary["positions"][0]["quantity"], 8)
        self.assertEqual(summary["positions"][0]["average_price"], 102.5)
        self.assertEqual(summary["ledger_cash"], 99179)
        summary = store.project_event(second)  # legacy retry is recognized by ID
        self.assertEqual(summary["executed_trade_count"], 2)
        self.assertEqual(summary["positions"][0]["quantity"], 8)

    def test_out_of_order_successor_fills_withhold_gap_and_retries_do_not_inflate(self):
        from services.execution.lean_runtime.paper_runtime import paper_account_identity
        store = self.connect(RuntimeSummaryProjectionStore())
        store.project_event(self.heartbeat())
        account = paper_account_identity(self.bindings[-1])
        second = self.fixture.fill("fill-2", "new", 2, 2, 110, 2)
        third = self.fixture.fill("fill-3", "new", 3, -1, 120, 3)
        for event in (second, third):
            event["metadata"]["paper_account"] = account
        gap = store.project_event(third)
        self.assertEqual(gap["positions_status"], "unavailable")
        self.assertEqual(gap["executed_trade_count"], 2)
        self.assertEqual(store.project_event(third)["executed_trade_count"], 2)
        fixed = store.project_event(second)
        self.assertEqual(fixed["executed_trade_count"], 3)
        self.assertEqual(fixed["positions"][0]["quantity"], 7)
        self.assertNotIn("positions_status", fixed)
        # Cost availability is separate from account-event deduplication.
        key = next(iter(store._summaries))
        store._summaries[key]["_cost_withheld"] = True
        self.assertEqual(store.project_event(second)["executed_trade_count"], 3)

    def test_incomplete_duplicate_and_trailing_gap_refuse_without_partial_book(self):
        import copy
        bad_fill = copy.deepcopy(self.rows[0])
        bad_fill["metadata"]["ledger_fill_count"] = 2
        cases = [self.rows + self.rows, [bad_fill]]
        for rows in cases:
            with self.subTest(rows=rows):
                self.rows = rows
                store = self.connect(RuntimeSummaryProjectionStore())
                summary = store.project_event(self.heartbeat())
                self.assertEqual(summary["positions_status"], "unavailable")
                self.assertEqual(summary["positions"], [])
                self.assertNotIn("executed_trade_count", summary)
        self.source.paper_account_snapshot.side_effect = lambda *_: {
            "complete": False, "reason": "paper_account_history_page_limit"}
        store = self.connect(RuntimeSummaryProjectionStore())
        for _ in range(2):
            summary = store.project_event(self.heartbeat())
            self.assertEqual(summary["positions_unavailable_reason"], "paper_account_history_page_limit")

    def test_foreign_identity_mode_and_unverified_edges_keep_rollover_isolation(self):
        import copy
        for field, value in (("tenant_id", "foreign"), ("runtime_id", "foreign"),
                             ("capital_pool_id", "foreign"), ("deployment_mode", "live"),
                             ("metadata", {})):
            with self.subTest(field=field):
                self.bindings = self.fixture.bindings()
                self.bindings[-1][field] = copy.deepcopy(value)
                store = self.connect(RuntimeSummaryProjectionStore())
                store.project_event(self.rows[0])
                event = self.heartbeat()
                event["metadata"]["runtime_binding_effective_at"] = "2026-12-02T09:00:00Z"
                summary = store.project_event(event)
                self.assertNotIn("_paper_account", summary)
                self.assertNotIn("executed_trade_count", summary)
                self.assertEqual(summary["positions"], [])
        self.source.paper_account_snapshot.assert_not_called()

    def test_closed_ancestor_segments_recover_summary_holdings_cash_and_counts(self):
        from unittest.mock import Mock
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader

        fixtures = self.fixture.hosted_closed_segment_fixtures()
        for runtime_id, case in fixtures.items():
            with self.subTest(runtime_id=runtime_id):
                bindings = case["bindings"]
                rows = list(case["fills"]) + [case["snapshot"]]
                owner = Mock()
                owner.get_binding.side_effect = lambda bid, b=bindings: next(x for x in b if x["binding_id"] == bid)
                owner.list_by_pool.side_effect = lambda _pool, b=bindings: b
                source = Mock()
                source.paper_account_snapshot.side_effect = lambda *_, r=rows: {"complete": True, "events": r}
                reader = CanonicalFillHistoryReader(None, source)
                store = RuntimeSummaryProjectionStore()
                store.set_paper_account_history_source(owner, reader)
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
                    "metadata": {},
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
                total_summary_costs = sum(
                    float(entry.get("costs") or 0.0)
                    for entry in (summary.get("_cost_by_symbol") or {}).values()
                )
                total_summary_realized = sum(
                    float(entry.get("realized_pnl") or 0.0)
                    for entry in (summary.get("_cost_by_symbol") or {}).values()
                )
                self.assertAlmostEqual(total_summary_costs, case["expected_total_costs"], places=6)
                self.assertAlmostEqual(total_summary_realized, case["expected_realized_pnl"], places=6)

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

        owner = Mock()
        owner.get_binding.side_effect = lambda bid: next(x for x in bindings if x["binding_id"] == bid)
        owner.list_by_pool.side_effect = lambda _pool: bindings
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
        store = RuntimeSummaryProjectionStore()
        store.set_paper_account_history_source(owner, reader)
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
            "metadata": {},
        })
        entry = summary["_cost_by_symbol"]["2330.TWSE"]
        self.assertAlmostEqual(summary["ledger_cash"], 88667.09, places=6)
        self.assertAlmostEqual(entry["costs"], 84.91, places=6)
        self.assertAlmostEqual(entry["realized_pnl"], 1730.0, places=6)
        self.assertAlmostEqual(replay._total_costs, entry["costs"], places=6)
        self.assertAlmostEqual(replay._realized_pnl, entry["realized_pnl"], places=6)
        self.assertAlmostEqual(replay._cash, summary["ledger_cash"], places=6)

    def test_closed_ancestor_segment_mismatch_withholds_summary_positions(self):
        from unittest.mock import Mock
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader

        qh = self.fixture.hosted_closed_segment_fixtures()["rt-ad81501b"]
        bindings = qh["bindings"]
        owner = Mock()
        owner.get_binding.side_effect = lambda bid: next(x for x in bindings if x["binding_id"] == bid)
        owner.list_by_pool.side_effect = lambda _pool: bindings
        source = Mock()
        source.paper_account_snapshot.side_effect = lambda *_: {"complete": True, "events": list(qh["fills"])}
        reader = CanonicalFillHistoryReader(None, source)
        store = RuntimeSummaryProjectionStore()
        store.set_paper_account_history_source(owner, reader)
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
            "metadata": {},
        })
        self.assertEqual(summary["positions_status"], "unavailable")
        self.assertEqual(summary["positions_unavailable_reason"], "paper_account_closed_segment_snapshot_missing")
        self.assertNotIn("positions_unavailable_error_class", summary)
        self.assertEqual(summary["positions"], [])

    def test_durable_read_failure_exposes_error_class_alongside_unchanged_reason(self):
        class OperationalError(Exception):
            pass

        for exc in (OSError("connection reset by peer"), OperationalError("server closed the connection")):
            with self.subTest(exc=type(exc).__name__):
                self.source.paper_account_snapshot.side_effect = exc
                store = self.connect(RuntimeSummaryProjectionStore())
                for _ in range(2):
                    summary = store.project_event(self.heartbeat())
                    self.assertEqual(summary["positions_status"], "unavailable")
                    self.assertEqual(
                        summary["positions_unavailable_reason"],
                        "paper_account_durable_history_read_failed",
                    )
                    self.assertEqual(summary["positions_unavailable_error_class"], type(exc).__name__)
                    self.assertEqual(summary["positions"], [])
                    self.assertIsNone(summary["position_count"])
                fetched = store.get(summary["runtime_id"], tenant_id=summary["tenant_id"])
                self.assertIsNotNone(fetched)
                self.assertEqual(
                    fetched["positions_unavailable_reason"],
                    "paper_account_durable_history_read_failed",
                )
                self.assertEqual(fetched["positions_unavailable_error_class"], type(exc).__name__)

    def test_other_incomplete_reasons_and_complete_recovery_omit_error_class(self):
        for side_effect, expected_reason in (
            (TimeoutError("deadline"), "paper_account_history_deadline"),
            (ValueError("bad row"), "paper_account_history_unreadable"),
            (lambda *_: {"complete": False, "reason": "paper_account_history_page_limit"},
             "paper_account_history_page_limit"),
        ):
            with self.subTest(expected_reason=expected_reason):
                self.source.paper_account_snapshot.side_effect = side_effect
                store = self.connect(RuntimeSummaryProjectionStore())
                summary = store.project_event(self.heartbeat())
                self.assertEqual(summary["positions_status"], "unavailable")
                self.assertEqual(summary["positions_unavailable_reason"], expected_reason)
                self.assertNotIn("positions_unavailable_error_class", summary)

        # Complete recovery has no unavailable fields and matches exact rebuilt book.
        self.source.paper_account_snapshot.side_effect = lambda *_: {"complete": True, "events": list(self.rows)}
        store = self.connect(RuntimeSummaryProjectionStore())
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


class TestFillProjection(unittest.TestCase):
    def _store(self):
        tmp = tempfile.mkdtemp()
        return RuntimeSummaryProjectionStore(path=str(Path(tmp) / "summaries.json"))

    def test_paper_fill_projects_trade_count_last_fill_and_positions(self):
        store = self._store()
        summary = store.project_event(_fill_event())
        self.assertEqual(summary["executed_trade_count"], 1)
        self.assertEqual(summary["total_trades"], 1)
        self.assertEqual(summary["last_fill"]["symbol"], "AAPL.US")
        self.assertEqual(summary["last_fill"]["quantity"], 7.0)
        self.assertEqual(summary["last_fill"]["fill_price"], 100.0)
        self.assertEqual(summary["position_count"], 1)
        self.assertEqual(summary["positions"], [{"symbol": "AAPL.US", "quantity": 7.0}])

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
        self.assertNotIn("positions", summary)

    def test_multiple_fills_accumulate_count_and_positions(self):
        store = self._store()
        store.project_event(_fill_event(qty=7.0, created_at="2026-05-01T00:01:00Z"))
        store.project_event(_fill_event(qty=3.0, created_at="2026-05-01T00:02:00Z"))
        summary = store.project_event(_fill_event(symbol="MSFT.US", qty=5.0, created_at="2026-05-01T00:03:00Z"))
        self.assertEqual(summary["executed_trade_count"], 3)
        self.assertEqual(summary["total_trades"], 3)
        self.assertEqual(summary["last_fill"]["symbol"], "MSFT.US")
        positions = {p["symbol"]: p["quantity"] for p in summary["positions"]}
        self.assertEqual(positions, {"AAPL.US": 10.0, "MSFT.US": 5.0})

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


class TestValuationMarkProjection(unittest.TestCase):
    def _store(self):
        tmp = tempfile.mkdtemp()
        return RuntimeSummaryProjectionStore(path=str(Path(tmp) / "summaries.json"))

    def _short_fill(self, store):
        return store.project_event(_fill_event(symbol="2330.TW", qty=-1.0, price=2400.0))

    def test_fill_only_position_has_no_mark(self):
        summary = self._short_fill(self._store())
        self.assertEqual(summary["positions"], [{"symbol": "2330.TW", "quantity": -1.0}])

    def test_snapshot_marks_signed_position_with_quote_asof_not_event_time(self):
        store = self._store()
        self._short_fill(store)
        summary = store.project_event(_valuation_event([_mark()]))
        self.assertEqual(
            summary["positions"],
            [
                {
                    "symbol": "2330.TW",
                    "quantity": -1.0,
                    "mark_price": 2405.0,
                    "mark_as_of": "2026-10-20T00:00:00Z",
                    "mark_source_ref": "source-ingest://snapshots/mss-44f01ca7b8891e2be3fb721f",
                    "market_value": -2405.0,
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
        self.assertEqual(summary["positions"], [{"symbol": "2330.TW", "quantity": -1.0}])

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
        self.assertEqual(summary["positions"], [{"symbol": "2330.TW", "quantity": -1.0}])
        summary = store.project_event(_valuation_event([], event_id="empty"))
        self.assertEqual(summary["positions"], [{"symbol": "2330.TW", "quantity": -1.0}])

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
        self.assertEqual(summary["positions"], [{"symbol": "2330.TW", "quantity": -1.0}])


class TestValuationFailureProjection(unittest.TestCase):
    def _store(self):
        tmp = tempfile.mkdtemp()
        store = RuntimeSummaryProjectionStore(path=str(Path(tmp) / "summaries.json"))
        store.project_event(_fill_event(symbol="2330.TW", qty=-1.0, price=2400.0))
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
        # A second fill is a second event: the synthetic id comes from created_at (3b-1 counts by event id).
        store.project_event(_fill_event(symbol="2317.TW", qty=1.0, price=100.0, created_at="2026-05-01T00:02:00Z"))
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
        store.project_event(_fill_event(symbol="2330.TW", qty=-1.0, price=2400.0))
        store.project_event(
            _valuation_event(
                [_mark(price=2405.0, as_of="2026-10-15T00:00:00Z")],
                created_at="2026-10-15T06:05:00Z",
            )
        )
        hb = _event("heartbeat", created_at="2026-10-21T06:00:00Z")
        hb["event_id"] = "evt-hb-6d-later"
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

        # 1. Reproduce pre-fix 76062 state: fill of -2.0 on 2330.TW, mark_refs without provenance,
        # and later heartbeat on 2026-10-25T21:41:42Z results in mark_stale=True.
        store.project_event(
            _h12_event(
                "paper_fill_simulated",
                "2026-10-20T02:27:49Z",
                event_id="evt-h12-fill-1",
                metrics={"fill_quantity": -2.0, "fill_price": 2400.0, "action": "market_order"},
                metadata={"symbol": "2330.TW", "sim_fill_flag": True},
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
            )
        )
        self.assertEqual(
            legacy_summary["positions"],
            [
                {
                    "symbol": "2330.TW",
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

    def test_missing_close_fill_event_withholds_stale_open_position(self):
        store = self._store()
        self._open_short(store)
        summary = store.project_event(
            self._snapshot("pnl_snapshot", created_at="2026-10-27T13:03:00Z", fill_count=2)
        )
        summary = store.project_event(
            self._snapshot("drawdown_snapshot", created_at="2026-10-27T13:03:00Z", fill_count=2)
        )
        self.assertEqual(summary["executed_trade_count"], 1)
        self.assertEqual(summary["ledger_fill_count"], 2)
        self.assertEqual(summary["positions"], [])
        self.assertIsNone(summary["position_count"])
        self.assertEqual(summary["positions_status"], "unavailable")
        self.assertIn("fill_event_gap", summary["positions_unavailable_reason"])
        # Authoritative ledger financials are still presented.
        self.assertEqual(summary["pnl"], -15.0)
        self.assertEqual(summary["drawdown"], 0.00015)

    def test_close_fill_event_restores_flat_position_and_clears_unavailability(self):
        store = self._store()
        self._open_short(store)
        store.project_event(
            self._snapshot("pnl_snapshot", created_at="2026-10-27T13:03:00Z", fill_count=2)
        )
        summary = store.project_event(
            _fill_event(symbol="2330.TW", qty=1.0, price=2400.0, created_at="2026-10-27T13:01:35Z")
        )
        self.assertEqual(summary["executed_trade_count"], 2)
        self.assertEqual(summary["positions"], [])
        self.assertEqual(summary["position_count"], 0)
        self.assertNotIn("positions_status", summary)
        self.assertEqual(summary["pnl"], -15.0)

    def test_unchanged_heartbeat_fill_count_upgrades_stored_summary(self):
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
        self.assertIn("fill_event_gap", summary["positions_unavailable_reason"])
        # No fabricated fill or financials.
        self.assertEqual(summary["executed_trade_count"], 1)
        self.assertNotIn("pnl", summary)

    def test_consistent_fill_count_does_not_flag_positions(self):
        store = self._store()
        self._open_short(store)
        summary = store.project_event(
            self._snapshot("pnl_snapshot", created_at="2026-10-27T01:44:00Z", fill_count=1, pnl=0.0, drawdown=0.0)
        )
        self.assertNotIn("positions_status", summary)
        self.assertEqual(summary["position_count"], 1)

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
        self.assertIn("fill_event_gap", summary["positions_unavailable_reason"])
        # Real financials and their original as-of are preserved, not refreshed.
        self.assertEqual(summary["pnl"], -15.0)
        self.assertEqual(summary["drawdown"], 0.00015)
        self.assertEqual(summary["pnl_at"], "2026-10-27T13:01:35Z")
        self.assertEqual(summary["drawdown_at"], "2026-10-27T13:01:35Z")
        # No fabricated fill event.
        self.assertEqual(summary["last_fill"]["action"], "SELL")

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

    def test_moving_average_cost_fold_long_short_reduce_flat_and_flip(self) -> None:
        import math

        store = RuntimeSummaryProjectionStore()
        # 1. Open long 2 @ 100, add 2 @ 110 -> avg 105.0, realized 0.0
        store.project_event(
            self._ledger_fill(symbol="AAPL.US", quantity=2.0, price=100.0, ledger_fill_count=1, currency="USD", broker="us-paper-sim")
        )
        summary = store.project_event(
            self._ledger_fill(symbol="AAPL.US", quantity=2.0, price=110.0, ledger_fill_count=2, currency="USD", broker="us-paper-sim")
        )
        row = summary["positions"][0]
        self.assertEqual(row["quantity"], 4.0)
        self.assertEqual(row["average_price"], 105.0)
        self.assertEqual(row["realized_pnl"], 0.0)
        self.assertEqual(math.copysign(1.0, row["realized_pnl"]), 1.0)
        self.assertNotIn("unrealized_pnl", row)

        # 2. Partial reduce: sell -1 @ 115 -> closes 1 * (115 - 105) * (+1) = +10.0, keeps avg 105.0
        summary = store.project_event(
            self._ledger_fill(symbol="AAPL.US", quantity=-1.0, price=115.0, ledger_fill_count=3, currency="USD", broker="us-paper-sim")
        )
        row = summary["positions"][0]
        self.assertEqual(row["quantity"], 3.0)
        self.assertEqual(row["average_price"], 105.0)
        self.assertEqual(row["realized_pnl"], 10.0)

        # 3. Fill to flat: sell -3 @ 101 -> closes 3 * (101 - 105) * (+1) = -12.0 -> cumulative realized -2.0, avg None
        summary = store.project_event(
            self._ledger_fill(symbol="AAPL.US", quantity=-3.0, price=101.0, ledger_fill_count=4, currency="USD", broker="us-paper-sim")
        )
        self.assertEqual(summary["positions"], [])
        self.assertIsNone(summary["_cost_by_symbol"]["AAPL.US"]["average_price"])
        self.assertEqual(summary["_cost_by_symbol"]["AAPL.US"]["realized_pnl"], -2.0)

        # 4. Reopen short -2 @ 120 -> avg 120.0, cumulative realized stays -2.0
        summary = store.project_event(
            self._ledger_fill(symbol="AAPL.US", quantity=-2.0, price=120.0, ledger_fill_count=5, currency="USD", broker="us-paper-sim")
        )
        row = summary["positions"][0]
        self.assertEqual(row["quantity"], -2.0)
        self.assertEqual(row["average_price"], 120.0)
        self.assertEqual(row["realized_pnl"], -2.0)

        # 5. Flip from short -2 @ 120 to long +3 via buy +5 @ 114:
        # closes 2 * (114 - 120) * (-1) = +12.0 -> realized = -2.0 + 12.0 = +10.0; opens +3 @ 114.0
        summary = store.project_event(
            self._ledger_fill(symbol="AAPL.US", quantity=5.0, price=114.0, ledger_fill_count=6, currency="USD", broker="us-paper-sim")
        )
        row = summary["positions"][0]
        self.assertEqual(row["quantity"], 3.0)
        self.assertEqual(row["average_price"], 114.0)
        self.assertEqual(row["realized_pnl"], 10.0)

        # 6. Accepted non-stale mark at 114.0 -> unrealized_pnl is +0.0 (never -0.0)
        summary = store.project_event(
            self._mark_snapshot(symbol="AAPL.US", price=114.0, fill_count=6)
        )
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

    def test_delivery_order_duplicate_out_of_order_reload_and_withholding(self) -> None:
        fill1 = self._ledger_fill(
            runtime_id="rt-order-001",
            binding_id="rb-order-001",
            symbol="2317.TWSE",
            quantity=-1.0,
            price=245.5,
            ledger_fill_count=1,
            created_at="2026-11-05T01:00:01Z",
        )
        fill2 = self._ledger_fill(
            runtime_id="rt-order-001",
            binding_id="rb-order-001",
            symbol="2317.TWSE",
            quantity=1.0,
            price=251.0,
            ledger_fill_count=2,
            created_at="2026-11-05T01:00:02Z",
        )
        fill3 = self._ledger_fill(
            runtime_id="rt-order-001",
            binding_id="rb-order-001",
            symbol="2317.TWSE",
            quantity=-1.0,
            price=240.0,
            ledger_fill_count=3,
            created_at="2026-11-05T01:00:03Z",
        )
        mark_ev = self._mark_snapshot(
            runtime_id="rt-order-001",
            binding_id="rb-order-001",
            symbol="2317.TWSE",
            price=235.0,
            fill_count=3,
        )

        # In-order 1 -> 2 -> 3 with duplicate ledger_fill_count ignored
        store_in_order = RuntimeSummaryProjectionStore()
        store_in_order.project_event(fill1)
        # Duplicate ledger_fill_count=1 with different event_id and bogus price is ignored
        dup_fill1 = dict(fill1, event_id="evt-dup-fill-1", metrics={**fill1["metrics"], "fill_price": 9999.0})
        store_in_order.project_event(dup_fill1)
        store_in_order.project_event(fill2)
        store_in_order.project_event(fill3)
        expected_summary = store_in_order.project_event(mark_ev)

        # Out-of-order 1 -> 3 -> (reload) -> 2
        with tempfile.TemporaryDirectory() as tmp_dir:
            store_path = Path(tmp_dir) / "runtime_summaries.json"
            store_ooo = RuntimeSummaryProjectionStore(path=store_path)
            store_ooo.project_event(fill1)
            after_3 = store_ooo.project_event(fill3)
            after_3_marked = store_ooo.project_event(
                self._mark_snapshot(
                    runtime_id="rt-order-001",
                    binding_id="rb-order-001",
                    symbol="2317.TWSE",
                    price=235.0,
                )
            )
            withheld_row = after_3_marked["positions"][0]
            self.assertNotIn("average_price", withheld_row)
            self.assertNotIn("realized_pnl", withheld_row)
            self.assertNotIn("unrealized_pnl", withheld_row)

            # Survives store reload while withheld
            reloaded_store = RuntimeSummaryProjectionStore(path=store_path)
            reloaded_while_withheld = reloaded_store.get("rt-order-001", tenant_id="tenant-dev")
            reloaded_row = reloaded_while_withheld["positions"][0]
            self.assertNotIn("average_price", reloaded_row)
            self.assertNotIn("realized_pnl", reloaded_row)
            self.assertNotIn("unrealized_pnl", reloaded_row)

            # Arrival of fill 2 closes the gap and produces exact same state as 1 -> 2 -> 3
            reloaded_store.project_event(fill2)
            final_ooo = reloaded_store.project_event(mark_ev)
            self.assertEqual(final_ooo["positions"], expected_summary["positions"])
            self.assertEqual(final_ooo["_cost_by_symbol"], expected_summary["_cost_by_symbol"])
            self.assertEqual(
                final_ooo["_cost_applied_fill_count"],
                expected_summary["_cost_applied_fill_count"],
            )
            self.assertNotIn("_cost_pending_fills", final_ooo)
            self.assertEqual(final_ooo["last_fill"], expected_summary["last_fill"])

        # Invalid fills permanently withhold cost for that binding (key absent, never zero)
        invalid_cases = [
            ("missing_lfc", self._ledger_fill(runtime_id="rt-bad-1", binding_id="rb-bad-1", ledger_fill_count=None)),
            ("bool_lfc", self._ledger_fill(runtime_id="rt-bad-2", binding_id="rb-bad-2", ledger_fill_count=True)),
            ("zero_lfc", self._ledger_fill(runtime_id="rt-bad-3", binding_id="rb-bad-3", ledger_fill_count=0)),
            ("zero_price", self._ledger_fill(runtime_id="rt-bad-4", binding_id="rb-bad-4", price=0.0)),
            ("neg_price", self._ledger_fill(runtime_id="rt-bad-5", binding_id="rb-bad-5", price=-10.0)),
            ("nan_price", self._ledger_fill(runtime_id="rt-bad-6", binding_id="rb-bad-6", price=float("nan"))),
            ("inf_price", self._ledger_fill(runtime_id="rt-bad-7", binding_id="rb-bad-7", price=float("inf"))),
            ("gap_at_1", self._ledger_fill(runtime_id="rt-bad-8", binding_id="rb-bad-8", ledger_fill_count=2)),
        ]
        for label, bad_fill in invalid_cases:
            with self.subTest(case=label):
                bad_store = RuntimeSummaryProjectionStore()
                bad_store.project_event(bad_fill)
                marked = bad_store.project_event(
                    self._mark_snapshot(
                        runtime_id=bad_fill["runtime_id"],
                        binding_id=bad_fill["binding_id"],
                        symbol=bad_fill["metadata"]["symbol"],
                        price=2240.0,
                    )
                )
                row = marked["positions"][0]
                self.assertNotIn("average_price", row)
                self.assertNotIn("realized_pnl", row)
                self.assertNotIn("unrealized_pnl", row)

    def test_currency_precedence_and_broker_id_across_all_row_branches(self) -> None:
        store = RuntimeSummaryProjectionStore()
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

    def test_binding_rollover_clears_cost_currency_and_broker_state(self) -> None:
        store = RuntimeSummaryProjectionStore()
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
                created_at="2026-11-05T01:00:00Z",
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

        # Rollover to rb-gen-2 via heartbeat clears all cost, currency, and broker state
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
                "metrics": {"heartbeat": 1},
                "metadata": {"binding_effective_at": "2026-11-05T02:00:00Z"},
            }
        )
        for cleared_key in (
            "_cost_by_symbol",
            "_cost_applied_fill_count",
            "_cost_pending_fills",
            "_cost_withheld",
            "_currency_by_symbol",
            "_broker_by_symbol",
            "positions",
            "_positions_by_symbol",
        ):
            self.assertNotIn(cleared_key, rolled)

        # New generation starts empty at ledger_fill_count=1 without currency/broker unless supplied
        gen2 = store.project_event(
            self._ledger_fill(
                runtime_id="rt-roll-001",
                binding_id="rb-gen-2",
                symbol="2330.TWSE",
                quantity=1.0,
                price=2100.0,
                ledger_fill_count=1,
                currency=None,
                broker=None,
                created_at="2026-11-05T02:01:00Z",
            )
        )
        row2 = gen2["positions"][0]
        self.assertEqual(row2["quantity"], 1.0)
        self.assertEqual(row2["average_price"], 2100.0)
        self.assertEqual(row2["realized_pnl"], 0.0)
        self.assertNotIn("currency", row2)
        self.assertNotIn("broker_id", row2)

    def test_startup_backfill_rebuilds_once_and_withholds_on_gap_or_quantity_mismatch(self) -> None:
        import uuid
        from services.telemetry.trade_episode_projection import TradeEpisodeProjectionStore

        with tempfile.TemporaryDirectory() as tmp_dir:
            summary_path = Path(tmp_dir) / "runtime_summaries.json"
            ep_proj_path = Path(tmp_dir) / "trade_episode_projections.json"
            ep_events_path = Path(tmp_dir) / "trade_episode_events.json"

            ep_store = TradeEpisodeProjectionStore(ep_proj_path, ep_events_path)
            # Populate retained fills for rt-c98e4223 (including reversal fill stored under 2 episodes)
            ep1, ep2, ep3 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
            fills_c98 = [
                (1, -1.0, 245.5, ep1, None),
                (2, 1.0, 251.0, ep1, None),
                (3, -1.0, 245.5, ep2, {"closed_episode_id": ep1, "close_quantity": 0.0, "opened_episode_id": ep2, "open_quantity": -1.0}),
                (4, -1.0, 240.0, ep2, None),
                (5, -1.0, 235.0, ep2, None),
            ]
            for lfc, qty, price, ep_id, rev in fills_c98:
                extra = {"reversal": rev} if rev else None
                ev = self._ledger_fill(
                    runtime_id="rt-c98e4223",
                    binding_id="rb-eda9b9a3379d4fb5a09f0e8432c84f20",
                    symbol="2317.TWSE",
                    quantity=qty,
                    price=price,
                    ledger_fill_count=lfc,
                    currency="TWD",
                    broker="tw-paper-sim",
                    created_at=f"2026-11-05T01:00:0{lfc}Z",
                    extra_metadata=extra,
                )
                ev["trade_episode_id"] = ep_id
                ev["persona_id"] = "persona-tw"
                ev["instrument_id"] = "2317.TWSE"
                ep_store.project_event(ev)

            # Populate incomplete fills (1 and 3, missing 2) for rt-gap
            for lfc in (1, 3):
                ev = self._ledger_fill(
                    runtime_id="rt-gap",
                    binding_id="rb-gap",
                    symbol="2330.TWSE",
                    quantity=-1.0,
                    price=2300.0,
                    ledger_fill_count=lfc,
                    currency="TWD",
                    broker="tw-paper-sim",
                    created_at=f"2026-11-05T01:00:0{lfc}Z",
                )
                ev["trade_episode_id"] = ep3
                ev["persona_id"] = "persona-tw"
                ev["instrument_id"] = "2330.TWSE"
                ep_store.project_event(ev)

            # Write pre-existing runtime_summaries.json without _cost_by_symbol
            saved_summaries = {
                '["tenant-dev","rt-c98e4223"]': {
                    "id": "rt-c98e4223",
                    "runtime_id": "rt-c98e4223",
                    "tenant_id": "tenant-dev",
                    "binding_id": "rb-eda9b9a3379d4fb5a09f0e8432c84f20",
                    "runtime_binding_id": "rb-eda9b9a3379d4fb5a09f0e8432c84f20",
                    "deployment_stage": "paper",
                    "environment": "paper",
                    "state": "active",
                    "last_event_at": "2026-11-05T02:00:00Z",
                    "_binding_latest_event_at": "2026-11-05T02:00:00Z",
                    "ledger_fill_count": 5,
                    "executed_trade_count": 5,
                    "_positions_by_symbol": {"2317.TWSE": -3.0},
                    "_marks_by_symbol": {
                        "2317.TWSE": {
                            "as_of": "2026-11-04T00:00:00Z",
                            "observed_at": "2026-11-04T06:00:00Z",
                            "lineage": {
                                "source_ids": ["tw-official:tw_price_daily:TWSE:2317:test"],
                                "connector_ids": ["tw-twse-tpex-official-market"],
                            },
                            "binding_id": "rb-eda9b9a3379d4fb5a09f0e8432c84f20",
                            "price": 235.0,
                            "source_ref": "source-ingest://snapshots/mss-2317",
                        }
                    },
                    "positions": [
                        {
                            "symbol": "2317.TWSE",
                            "quantity": -3.0,
                            "mark_price": 235.0,
                            "mark_as_of": "2026-11-04T00:00:00Z",
                            "mark_source_ref": "source-ingest://snapshots/mss-2317",
                            "market_value": -705.0,
                        }
                    ],
                    "position_count": 1,
                },
                '["tenant-dev","rt-gap"]': {
                    "id": "rt-gap",
                    "runtime_id": "rt-gap",
                    "tenant_id": "tenant-dev",
                    "binding_id": "rb-gap",
                    "runtime_binding_id": "rb-gap",
                    "deployment_stage": "paper",
                    "environment": "paper",
                    "state": "active",
                    "last_event_at": "2026-11-05T02:00:00Z",
                    "_binding_latest_event_at": "2026-11-05T02:00:00Z",
                    "ledger_fill_count": 3,
                    "executed_trade_count": 3,
                    "_positions_by_symbol": {"2330.TWSE": -2.0},
                    "_marks_by_symbol": {
                        "2330.TWSE": {
                            "as_of": "2026-11-04T00:00:00Z",
                            "observed_at": "2026-11-04T06:00:00Z",
                            "lineage": {
                                "source_ids": ["tw-official:tw_price_daily:TWSE:2330:test"],
                                "connector_ids": ["tw-twse-tpex-official-market"],
                            },
                            "binding_id": "rb-gap",
                            "price": 2240.0,
                            "source_ref": "source-ingest://snapshots/mss-2330",
                        }
                    },
                    "positions": [{"symbol": "2330.TWSE", "quantity": -2.0}],
                    "position_count": 1,
                },
            }
            summary_path.write_text(json.dumps(saved_summaries), encoding="utf-8")

            summary_store = RuntimeSummaryProjectionStore(path=summary_path)
            with self.assertLogs("services.telemetry.runtime_summary", level="WARNING") as cm:
                updated = summary_store.backfill_open_position_costs(ep_store)
            self.assertEqual(updated, 2)
            self.assertTrue(any("rt-gap" in msg for msg in cm.output))

            rebuilt_c98 = summary_store.get("rt-c98e4223", tenant_id="tenant-dev")
            row_c98 = rebuilt_c98["positions"][0]
            self.assertEqual(row_c98["average_price"], 240.166667)
            self.assertEqual(row_c98["unrealized_pnl"], 15.5)
            self.assertEqual(row_c98["realized_pnl"], -5.5)
            self.assertEqual(row_c98["currency"], "TWD")
            self.assertEqual(row_c98["broker_id"], "tw-paper-sim")

            rebuilt_gap = summary_store.get("rt-gap", tenant_id="tenant-dev")
            row_gap = rebuilt_gap["positions"][0]
            self.assertNotIn("average_price", row_gap)
            self.assertNotIn("realized_pnl", row_gap)
            self.assertNotIn("unrealized_pnl", row_gap)
            self.assertEqual(row_gap["currency"], "TWD")
            self.assertEqual(row_gap["broker_id"], "tw-paper-sim")

            # Second start changes nothing
            before_bytes = summary_path.read_text(encoding="utf-8")
            second_store = RuntimeSummaryProjectionStore(path=summary_path)
            second_updated = second_store.backfill_open_position_costs(ep_store)
            self.assertEqual(second_updated, 0)
            self.assertEqual(summary_path.read_text(encoding="utf-8"), before_bytes)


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

    def test_cash_share_fill_reproduces_hosted_1106_hand_numbers(self) -> None:
        store = self._store()
        store.project_event(self._fill(lfc=1, quantity=-5.0, price=2299.0))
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
        self.assertEqual(row["currency"], "TWD")
        # A cash share row from a fill without instrument fields is unchanged.
        for absent in ("instrument_id", "kind", "multiplier", "margin_reserved"):
            self.assertNotIn(absent, row)

    def test_stock_future_fill_scales_cost_and_realized_by_multiplier(self) -> None:
        store = self._store()
        store.project_event(self._fill(lfc=1, quantity=-5.0, price=2299.0))
        # Buy 2 contracts @ 2300, then sell 1 @ 2350 closing half.
        store.project_event(
            self._fill(lfc=2, quantity=2.0, price=2300.0, future=True, margin_after=92000.0)
        )
        summary = store.project_event(
            self._fill(lfc=3, quantity=-1.0, price=2350.0, future=True, margin_after=46000.0)
        )
        rows = {r.get("instrument_id", r["symbol"]): r for r in summary["positions"]}
        # The future never nets into the underlying cash share row.
        self.assertEqual(rows["2330.TWSE"]["quantity"], -5.0)
        future = rows[self._FUTURE_ID]
        self.assertEqual(future["symbol"], "2330.TWSE")
        self.assertEqual(future["kind"], "stock_future")
        self.assertEqual(future["quantity"], 1.0)
        self.assertEqual(future["multiplier"], 100.0)
        self.assertEqual(future["contract_month"], "202611")
        self.assertEqual(future["margin_reserved"], 46000.0)
        self.assertEqual(future["currency"], "TWD")
        self.assertEqual(future["average_price"], 2300.0)
        # gross realized = 1 contract * 100 * (2350 - 2300); the two fills
        # recognized (40 + 10) each, so net realized is 5000 - 100.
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
        cash = next(r for r in marked["positions"] if "instrument_id" not in r)
        self.assertEqual(cash["quantity"], -5.0)
        self.assertNotIn("market_value", cash)

        group = marked["positions_by_underlying"]["2330.TWSE"]
        self.assertEqual(group["net_delta_units"], -5.0 + 100.0)
        self.assertEqual(
            sorted(i.get("instrument_id", "cash") for i in group["instruments"]),
            ["cash", self._FUTURE_ID],
        )

    def _futures_mark_projection(self, *, as_of: str, created_at: str) -> dict[str, Any]:
        store = self._store()
        store.project_event(
            self._fill(lfc=1, quantity=2.0, price=2300.0, future=True, margin_after=92000.0)
        )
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
        row = summary["positions"][0]
        self.assertEqual(row["instrument_id"], "eq:2330")
        self.assertEqual(row["kind"], "cash_share")
        self.assertEqual(row["multiplier"], 1.0)
        self.assertNotIn("margin_reserved", row)
        self.assertEqual(row["average_price"], 2299.0)
        self.assertIn("2330.TWSE", summary["_cost_by_symbol"])

    def test_future_flip_realizes_only_closed_contracts_times_multiplier(self) -> None:
        store = self._store()
        store.project_event(
            self._fill(lfc=1, quantity=1.0, price=2300.0, future=True, margin_after=46000.0)
        )
        summary = store.project_event(
            self._fill(lfc=2, quantity=-3.0, price=2290.0, future=True, margin_after=92000.0)
        )
        row = summary["positions"][0]
        self.assertEqual(row["quantity"], -2.0)
        self.assertEqual(row["average_price"], 2290.0)
        # closes 1 long contract: 1 * 100 * (2290 - 2300)
        self.assertEqual(row["gross_realized_pnl"], -1000.0)
        self.assertEqual(row["costs"], 100.0)
        self.assertEqual(row["realized_pnl"], -1100.0)
        self.assertEqual(row["margin_reserved"], 92000.0)

    def test_expiry_settlement_closes_the_contract_and_books_realized(self) -> None:
        store = self._store()
        store.project_event(self._fill(lfc=1, quantity=-5.0, price=2299.0))
        store.project_event(
            self._fill(lfc=2, quantity=2.0, price=2300.0, future=True, margin_after=92000.0)
        )
        settled = TestPositionCostCurrencyBrokerProjection._ledger_fill(
            symbol="2330.TWSE",
            quantity=0.0,
            price=2310.0,
            ledger_fill_count=None,
            created_at="2026-11-18T05:30:00Z",
            event_id="evt-settle-001",
            extra_metadata={
                "instrument_id": self._FUTURE_ID,
                "kind": "stock_future",
                "contract": "QFF",
                "contract_month": "202611",
                "multiplier": 100.0,
                "settled_quantity": 2.0,
                "final_settlement_price": 2310.0,
                # (2310 - 2300) * 2 contracts * 100
                "realized_pnl": 2000.0,
                "settlement_fee": 5.0,
                "fee": 10.0,
                "tax": 4.0,
                "price_basis": "FinalSettlementPriceSSF",
            },
        )
        settled["event_type"] = "paper_futures_settled"
        settled["metrics"] = {}
        summary = store.project_event(settled)
        # The cash share short is untouched; the contract is gone.
        self.assertEqual([r["symbol"] for r in summary["positions"]], ["2330.TWSE"])
        self.assertNotIn("instrument_id", summary["positions"][0])
        self.assertEqual(summary["executed_trade_count"], 2)
        self.assertEqual(
            summary["_cost_by_symbol"][self._FUTURE_ID]["realized_pnl"], 2000.0
        )
        # A redelivered settlement does not book realized twice.
        again = store.project_event(dict(settled))
        self.assertEqual(
            again["_cost_by_symbol"][self._FUTURE_ID]["realized_pnl"], 2000.0
        )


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

    def test_no_fill_means_no_ledger_cash(self) -> None:
        store = RuntimeSummaryProjectionStore()
        summary = store.project_event(_event())
        self.assertNotIn("ledger_cash", summary)

    def test_fill_publishes_ledger_cash_and_the_latest_fill_wins(self) -> None:
        store = RuntimeSummaryProjectionStore()
        first = store.project_event(self._fill(1, 77650.0))
        self.assertEqual(first["ledger_cash"], 77650.0)
        self.assertEqual(first["ledger_cash_fill_count"], 1)
        second = store.project_event(self._fill(2, 55300.0))
        self.assertEqual(second["ledger_cash"], 55300.0)
        self.assertEqual(second["ledger_cash_fill_count"], 2)

    def test_a_replayed_older_fill_cannot_move_cash_backwards(self) -> None:
        store = RuntimeSummaryProjectionStore()
        store.project_event(self._fill(1, 77650.0))
        store.project_event(self._fill(2, 55300.0))
        replay = store.project_event(self._fill(1, 77650.0))
        self.assertEqual(replay["ledger_cash"], 55300.0)

    def test_a_non_finite_or_boolean_cash_is_ignored(self) -> None:
        store = RuntimeSummaryProjectionStore()
        store.project_event(self._fill(1, 77650.0))
        for bad in (float("nan"), float("inf"), True, "55300"):
            summary = store.project_event(self._fill(2, bad))
            self.assertEqual(summary["ledger_cash"], 77650.0)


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
        rows = {r.get("instrument_id"): r for r in summary["positions"]}
        cash = rows["eq:2330"]
        self.assertEqual(cash["decision_id"], self._CASH_DECISION)
        self.assertEqual(cash["reason_code"], "long_cash")
        future = rows["ssf:SRF:202611"]
        self.assertEqual(future["decision_id"], self._FUTURE_DECISION)
        self.assertEqual(future["reason_code"], "long_lever")

    def test_later_fill_overwrites_and_missing_decision_leaves_row_without_keys(self) -> None:
        store = RuntimeSummaryProjectionStore()
        summary = store.project_event(
            self._fill(lfc=1, qty=5.0, price=2299.0, meta={})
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

    def test_hosted_real_shape_net_components_sum_to_net_total(self) -> None:
        # Real sanitized rb-3516 shape: 2 contracts @ 97.1, x1000, fee 16 +
        # tax 3.884, ledger cash 99980.116 from 100000, margin 17400.
        store = RuntimeSummaryProjectionStore()
        store.project_event(self._fut_fill(lfc=1, qty=2.0, price=97.1))
        summary = store.project_event(self._mark(97.1, 1))
        row = summary["positions"][0]
        self.assertEqual(row["instrument_id"], self._SRF)
        self.assertEqual(row["gross_realized_pnl"], 0.0)
        self.assertEqual(row["costs"], 19.884)
        self.assertEqual(row["realized_pnl"], -19.884)
        self.assertEqual(row["unrealized_pnl"], 0.0)
        self.assertEqual(row["margin_reserved"], 17400.0)
        net_total = (99980.116 + row["market_value"] * 0.0) - 100000.0
        self.assertAlmostEqual(
            row["realized_pnl"] + row["unrealized_pnl"], net_total, delta=0.01
        )

    def test_duplicate_and_replayed_fill_applies_cost_once(self) -> None:
        store = RuntimeSummaryProjectionStore()
        fill = self._fut_fill(lfc=1, qty=2.0, price=97.1)
        store.project_event(fill)
        store.project_event(dict(fill))
        summary = store.project_event(self._mark(97.1, 1))
        self.assertEqual(summary["positions"][0]["costs"], 19.884)
        # Reload/restart: a fresh store replaying the same fill matches.
        fresh = RuntimeSummaryProjectionStore()
        fresh.project_event(fill)
        again = fresh.project_event(self._mark(97.1, 1))
        self.assertEqual(again["positions"][0]["realized_pnl"], -19.884)

    def test_partial_close_and_reversal_keep_gross_and_costs_separate(self) -> None:
        store = RuntimeSummaryProjectionStore()
        store.project_event(self._fut_fill(lfc=1, qty=-2.0, price=100.0, fee=16.0, tax=4.0))
        # Buy 1 @ 98 closes half a short: gross +2000, costs 20 + 10.
        store.project_event(self._fut_fill(lfc=2, qty=1.0, price=98.0, fee=8.0, tax=2.0))
        summary = store.project_event(
            self._fut_fill(lfc=3, qty=3.0, price=99.0, fee=24.0, tax=6.0)
        )
        row = summary["positions"][0]
        # Short 2 @100, cover 1 @98 (+2000), buy 3 @99 closes 1 short (+1000)
        # and reverses to long 2 @99.
        self.assertEqual(row["quantity"], 2.0)
        self.assertEqual(row["average_price"], 99.0)
        self.assertEqual(row["gross_realized_pnl"], 3000.0)
        self.assertEqual(row["costs"], 60.0)
        self.assertEqual(row["realized_pnl"], 2940.0)

    def test_multi_instrument_costs_are_allocated_per_instrument(self) -> None:
        store = RuntimeSummaryProjectionStore()
        store.project_event(self._fut_fill(lfc=1, qty=2.0, price=97.1))
        summary = store.project_event(
            TestPositionCostCurrencyBrokerProjection._ledger_fill(
                symbol="2330.TWSE",
                quantity=43.0,
                price=2285.0,
                ledger_fill_count=2,
                created_at="2026-11-10T07:01:48Z",
                extra_metadata={"instrument_id": "eq:2330", "kind": "cash_share", "multiplier": 1.0},
            )
        )
        rows = {r["instrument_id"]: r for r in summary["positions"]}
        self.assertEqual(rows[self._SRF]["costs"], 19.884)
        # Zero-cost cash fill: recorded zero, not copied from the runtime total.
        self.assertEqual(rows["eq:2330"]["costs"], 0.0)
        self.assertEqual(rows["eq:2330"]["realized_pnl"], 0.0)

    def test_missing_or_nonfinite_future_cost_is_unknown_not_zero(self) -> None:
        for bad in ({"fee": None, "tax": None}, {"fee": float("nan")}, {"tax": -1.0}):
            store = RuntimeSummaryProjectionStore()
            store.project_event(self._fut_fill(lfc=1, qty=2.0, price=97.1, **bad))
            summary = store.project_event(self._mark(97.1, 1))
            row = summary["positions"][0]
            self.assertEqual(row["costs_status"], "unknown")
            for absent in ("costs", "realized_pnl", "unrealized_pnl"):
                self.assertNotIn(absent, row)
            self.assertEqual(row["gross_realized_pnl"], 0.0)

    def test_cash_fill_with_explicit_null_cost_is_unknown_not_zero(self) -> None:
        store = RuntimeSummaryProjectionStore()
        summary = store.project_event(
            TestPositionCostCurrencyBrokerProjection._ledger_fill(
                symbol="2330.TWSE",
                quantity=2.0,
                price=100.0,
                ledger_fill_count=1,
                created_at="2026-11-10T07:01:41Z",
                extra_metadata={
                    "instrument_id": "eq:2330", "kind": "cash_share",
                    "multiplier": 1.0, "fee": None, "tax": 0.0,
                },
            )
        )
        row = summary["positions"][0]
        self.assertEqual(row["costs_status"], "unknown")
        self.assertNotIn("realized_pnl", row)

    def _legacy_file(self, tmp: str, *, retained: bool):
        path = Path(tmp) / "summary.json"
        store = RuntimeSummaryProjectionStore(path=path)
        fill = self._fut_fill(lfc=1, qty=2.0, price=97.1)
        store.project_event(fill)
        store._persist()
        saved = json.loads(path.read_text(encoding="utf-8"))
        for summary in saved.values():
            summary["ledger_fill_count"] = 1  # carried by runtime pnl snapshots
            for entry in summary["_cost_by_symbol"].values():
                entry.pop("costs", None)
                entry.pop("costs_known", None)
            for key in ("realized_pnl", "gross_realized_pnl", "costs", "costs_status"):
                for row in summary.get("positions", []):
                    row.pop(key, None)
        path.write_text(json.dumps(saved), encoding="utf-8")

        class _Retained:
            def retained_paper_fill_events(self_inner, **_kw):
                return [fill] if retained else []

        return path, fill, _Retained()

    def test_legacy_persisted_future_costs_stay_unknown_without_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path, fill, retained = self._legacy_file(tmp, retained=False)
            store = RuntimeSummaryProjectionStore(path=path)
            store.backfill_open_position_costs(retained)
            summary = store.project_event(dict(fill))  # duplicate event
            summary = store.project_event(self._mark(97.1, 1))
            row = summary["positions"][0]
            self.assertEqual(row["costs_status"], "unknown")
            self.assertNotIn("realized_pnl", row)

    def test_legacy_persisted_future_costs_repaired_from_retained_fills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path, fill, retained = self._legacy_file(tmp, retained=True)
            store = RuntimeSummaryProjectionStore(path=path)
            self.assertEqual(store.backfill_open_position_costs(retained), 1)
            store.project_event(dict(fill))  # duplicate applies once
            summary = store.project_event(self._mark(97.1, 1))
            row = summary["positions"][0]
            self.assertEqual(row["costs"], 19.884)
            self.assertEqual(row["realized_pnl"], -19.884)
            # Restart: reload from disk, nothing more to repair, cost not doubled.
            again = RuntimeSummaryProjectionStore(path=path)
            self.assertEqual(again.backfill_open_position_costs(retained), 0)
            row = again.project_event(self._mark(97.1, 1))["positions"][0]
            self.assertEqual(row["realized_pnl"], -19.884)

    def test_stale_mark_keeps_costs_and_leaves_unrealized_unknown(self) -> None:
        store = RuntimeSummaryProjectionStore()
        store.project_event(self._fut_fill(lfc=1, qty=2.0, price=97.1))
        summary = store.project_event(
            TestPositionCostCurrencyBrokerProjection._mark_snapshot(
                symbol="0050.TWSE", price=97.1, fill_count=1,
                as_of="2026-11-01T00:00:00Z", created_at="2026-11-10T08:00:00Z",
            )
        )
        row = summary["positions"][0]
        self.assertEqual(row["realized_pnl"], -19.884)
        self.assertNotIn("unrealized_pnl", row)

    def test_settlement_cost_applies_once(self) -> None:
        store = RuntimeSummaryProjectionStore()
        store.project_event(self._fut_fill(lfc=1, qty=2.0, price=97.1))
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
        store.project_event(settled)
        again = store.project_event(dict(settled))
        entry = again["_cost_by_symbol"][self._SRF]
        self.assertEqual(entry["realized_pnl"], 1800.0)
        self.assertAlmostEqual(entry["costs"], 19.884 + 14.0, places=9)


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
    snap1["metadata"]["account_facts"] = {"initial_cash": 100000.0, "cash": 100000.0, "fill_count": 0}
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
    snap2["metadata"]["account_facts"] = {"initial_cash": 100000.0, "cash": 100000.0, "fill_count": 0}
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
            "_cost_applied_fill_count": 1,
            "ledger_fill_count": 1,
            "_positions_by_symbol": {symbol: case["quantity"]},
            "_instrument_by_key": {
                symbol: {
                    "symbol": symbol,
                    "instrument_id": case["instrument_id"],
                    "kind": "cash_share",
                    "multiplier": 1.0,
                }
            },
            "_cost_by_symbol": {
                symbol: {
                    "average_price": case["average_price"],
                    "realized_pnl": case["gross_realized_pnl"],
                    "costs": case["costs"],
                    "costs_known": True,
                }
            },
            "_currency_by_symbol": {symbol: "TWD"},
            "_broker_by_symbol": {symbol: "shioaji_paper"},
            "_decision_by_key": {
                symbol: {
                    "decision_id": case["decision_id"],
                    "reason_code": "long_cash",
                }
            },
        }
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
        fill = TestPositionCostCurrencyBrokerProjection._ledger_fill(
            runtime_id=case["runtime_id"],
            binding_id=case["binding_id"],
            symbol=case["symbol"],
            quantity=case["quantity"],
            price=case["average_price"],
            ledger_fill_count=1,
            created_at="2026-12-01T01:05:00Z",
            extra_metadata={
                "instrument_id": case["instrument_id"],
                "kind": "cash_share",
                "multiplier": 1.0,
                "currency": "TWD",
                "broker_id": "shioaji_paper",
                "fee": case["costs"],
                "tax": 0.0,
            },
        )
        store.project_event(fill)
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
            "_positions_by_symbol": {"ssf:SRF:202611": 2.0},
            "_instrument_by_key": {
                "ssf:SRF:202611": {
                    "symbol": "0050.TWSE",
                    "instrument_id": "ssf:SRF:202611",
                    "kind": "stock_future",
                    "multiplier": 1000.0,
                    "contract_month": "202611",
                    "margin_reserved": 17400.0,
                }
            },
            "_valuation_failure": {
                "at": "2026-12-01T05:30:03Z",
                "code": "missing_market_marks",
                "status": "marks_unavailable",
                "symbols": ["2317.TWSE", "ssf:QFF:202611"],
            },
        }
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
    """AC6 & AC8: runtime_summary reflects adjusted quantities/costs/cash across corporate actions."""

    def test_runtime_summary_projects_split_reverse_split_cap_reduction_idempotently(self) -> None:
        store = RuntimeSummaryProjectionStore()
        base = {
            "tenant_id": "default",
            "runtime_id": "rt-ca-proj",
            "capital_pool_id": "pool-ca-proj",
            "binding_id": "rb-ca-proj",
            "runtime_binding_id": "rb-ca-proj",
            "deployment_stage": "paper",
        }
        store.project_event(
            {
                **base,
                "event_id": "fill-0050-1",
                "event_type": "paper_fill_simulated",
                "created_at": "2025-06-10T01:05:00Z",
                "metrics": {"fill_quantity": 1000.0, "fill_price": 188.65, "action": "BUY", "submitted_to_broker": False},
                "metadata": {
                    "symbol": "0050.TW",
                    "kind": "cash_share",
                    "instrument_id": "eq:0050",
                    "ledger_committed": True,
                    "ledger_fill_count": 1,
                    "ledger_cash": 811_350.0,
                    "fee": 0.0,
                    "tax": 0.0,
                },
            }
        )
        store.project_event(
            {
                **base,
                "event_id": "pnl-pre-split",
                "event_type": "pnl_snapshot",
                "created_at": "2025-06-10T05:30:00Z",
                "metrics": {"pnl": 0.0, "fill_count": 1, "initial_cash": 1_000_000.0},
                "metadata": {
                    "mark_refs": [
                        {
                            "symbol": "0050.TW",
                            "price": 188.65,
                            "as_of": "2025-06-10T05:30:00Z",
                            "source_ref": "source-ingest://snapshots/pre-split",
                        }
                    ]
                },
            }
        )
        ca_event = {
            **base,
            "event_id": "ca-0050-split",
            "event_type": "paper_corporate_action_adjusted",
            "created_at": "2025-06-18T01:00:00Z",
            "metrics": {
                "action": "corporate_action_adjusted",
                "quantity_before": 1000.0,
                "quantity_after": 4000.0,
                "quantity_factor": 4.0,
                "price_factor": 47.16 / 188.65,
                "cash_delta": 0.0,
            },
            "metadata": {
                "action_id": "TWSE:0050:split:2025-06-18",
                "action_type": "split",
                "venue": "TWSE",
                "symbol": "0050",
                "effective_date": "2025-06-18",
                "kind": "cash_share",
                "quantity_factor": 4.0,
                "price_factor": 47.16 / 188.65,
                "reference_price": 47.16,
                "capital_return": 0.0,
                "ledger_cash": 811_350.0,
            },
        }
        summary = store.project_event(ca_event)
        self.assertIsNotNone(summary)
        (pos,) = summary["positions"]
        self.assertEqual(pos["symbol"], "0050.TW")
        self.assertEqual(pos["quantity"], 4000.0)
        self.assertAlmostEqual(pos["average_price"], 47.16, places=5)
        self.assertEqual(summary["positions_by_underlying"]["0050.TW"]["net_delta_units"], 4000.0)
        self.assertEqual(summary["ledger_fill_count"], 1)

        # Second projection of same event is a no-op.
        summary_again = store.project_event(ca_event)
        self.assertEqual(summary_again["positions"][0]["quantity"], 4000.0)

        # Reverse split with fractional remainder credits cash and floors quantity.
        store.project_event(
            {
                **base,
                "event_id": "fill-rev-2",
                "event_type": "paper_fill_simulated",
                "created_at": "2025-12-03T01:05:00Z",
                "metrics": {"fill_quantity": 1003.0, "fill_price": 10.0, "action": "BUY", "submitted_to_broker": False},
                "metadata": {
                    "symbol": "00632R.TW",
                    "kind": "cash_share",
                    "instrument_id": "eq:00632R",
                    "ledger_committed": True,
                    "ledger_fill_count": 2,
                    "ledger_cash": 801_320.0,
                    "fee": 0.0,
                    "tax": 0.0,
                },
            }
        )
        summary_rev = store.project_event(
            {
                **base,
                "event_id": "ca-00632R-rev",
                "event_type": "paper_corporate_action_adjusted",
                "created_at": "2025-12-11T01:00:00Z",
                "metrics": {"action": "corporate_action_adjusted"},
                "metadata": {
                    "action_id": "TWSE:00632R:reverse_split:2025-12-11",
                    "action_type": "reverse_split",
                    "venue": "TWSE",
                    "symbol": "00632R",
                    "effective_date": "2025-12-11",
                    "kind": "cash_share",
                    "quantity_factor": 0.25,
                    "price_factor": 4.0,
                    "reference_price": 48.0,
                    "capital_return": 0.0,
                    "ledger_cash": 801_356.0,
                },
            }
        )
        rev_pos = next(p for p in summary_rev["positions"] if p["symbol"] == "00632R.TW")
        self.assertEqual(rev_pos["quantity"], 250.0)
        self.assertAlmostEqual(rev_pos["average_price"], 40.0, places=5)
        self.assertAlmostEqual(summary_rev["ledger_cash"], 801_356.0, places=6)

    def test_account_recovery_replays_fills_and_corporate_actions_in_ex_date_order(self) -> None:
        from services.execution.lean_runtime.paper_runtime import paper_account_identity

        old_b = {
            "binding_id": "rb-old-ca",
            "runtime_binding_id": "rb-old-ca",
            "runtime_id": "rt-rec-ca",
            "capital_pool_id": "pool-rec-ca",
            "tenant_id": "default",
            "deployment_mode": "paper",
            "status": "retired",
            "persona_id": "persona-1",
            "replacement_binding_id": "rb-new-ca",
            "metadata": {"tenant_id": "default", "runtime_id": "rt-rec-ca", "capital_pool_id": "pool-rec-ca", "deployment_mode": "paper", "persona_id": "persona-1"},
        }
        new_b = {
            "binding_id": "rb-new-ca",
            "runtime_binding_id": "rb-new-ca",
            "runtime_id": "rt-rec-ca",
            "capital_pool_id": "pool-rec-ca",
            "tenant_id": "default",
            "deployment_mode": "paper",
            "status": "active",
            "persona_id": "persona-1",
            "metadata": {
                "tenant_id": "default",
                "runtime_id": "rt-rec-ca",
                "capital_pool_id": "pool-rec-ca",
                "deployment_mode": "paper",
                "persona_id": "persona-1",
                "replacement_parent_binding_id": "rb-old-ca",
                "replacement_kind": "forward",
            },
        }
        identity = paper_account_identity(new_b)
        split_0050 = {
            "action_id": "TWSE:0050:split:2025-06-18",
            "action_type": "split",
            "venue": "TWSE",
            "symbol": "0050",
            "effective_date": "2025-06-18",
            "quantity_factor": 4.0,
            "price_factor": 47.16 / 188.65,
            "reference_price": 47.16,
            "capital_return": 0.0,
            "adjustment_eligible": True,
        }
        fills = [
            {
                "event_id": "f-old-1",
                "event_type": "paper_fill_simulated",
                "created_at": "2025-06-10T01:05:00Z",
                "tenant_id": "default",
                "runtime_id": "rt-rec-ca",
                "capital_pool_id": "pool-rec-ca",
                "binding_id": "rb-old-ca",
                "runtime_binding_id": "rb-old-ca",
                "deployment_stage": "paper",
                "metrics": {"fill_quantity": 1000.0, "fill_price": 188.65, "action": "BUY", "submitted_to_broker": False},
                "metadata": {"symbol": "0050.TW", "kind": "cash_share", "ledger_committed": True, "ledger_fill_count": 1, "fee": 0.0, "tax": 0.0, "paper_account": identity},
            },
            {
                "event_id": "f-new-2",
                "event_type": "paper_fill_simulated",
                "created_at": "2025-06-18T01:10:00Z",
                "tenant_id": "default",
                "runtime_id": "rt-rec-ca",
                "capital_pool_id": "pool-rec-ca",
                "binding_id": "rb-new-ca",
                "runtime_binding_id": "rb-new-ca",
                "deployment_stage": "paper",
                "metrics": {"fill_quantity": -1000.0, "fill_price": 47.57, "action": "SELL", "submitted_to_broker": False},
                "metadata": {"symbol": "0050.TW", "kind": "cash_share", "ledger_committed": True, "ledger_fill_count": 2, "fee": 0.0, "tax": 0.0, "paper_account": identity},
            },
        ]

        class _FakeBindingStore:
            def get_binding(self, bid):
                return new_b if bid == "rb-new-ca" else old_b

            def list_by_pool(self, _pid):
                return [old_b, new_b]

        class _FakeHistoryReader:
            def complete_paper_account_history(self, _b, _cat):
                return {
                    "complete": True,
                    "initial_cash": 1_000_000.0,
                    "paper_account": identity,
                    "binding_lineage": ["rb-old-ca", "rb-new-ca"],
                    "events": fills,
                    "corporate_actions": [split_0050],
                }

        store = RuntimeSummaryProjectionStore()
        store.set_paper_account_history_source(_FakeBindingStore(), _FakeHistoryReader())
        summary = store.project_event(
            {
                "event_id": "hb-new-1",
                "event_type": "heartbeat",
                "created_at": "2025-06-18T02:00:00Z",
                "tenant_id": "default",
                "runtime_id": "rt-rec-ca",
                "capital_pool_id": "pool-rec-ca",
                "binding_id": "rb-new-ca",
                "runtime_binding_id": "rb-new-ca",
                "deployment_stage": "paper",
                "metrics": {"heartbeat": 1},
                "metadata": {"paper_account": identity},
            }
        )
        self.assertIsNotNone(summary)
        (pos,) = summary["positions"]
        self.assertEqual(pos["symbol"], "0050.TW")
        # 1000 pre-split -> 4000 post-split -> -1000 SELL = 3000 shares!
        self.assertEqual(pos["quantity"], 3000.0)
        self.assertAlmostEqual(pos["average_price"], 47.16, places=5)
        self.assertAlmostEqual(summary["ledger_cash"], 1_000_000.0 - 188_650.0 + 47_570.0, places=6)

    def test_recovery_with_real_canonical_fill_history_reader_across_rollover_and_restart(self):
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader

        identity = {
            "tenant_id": "default",
            "runtime_id": "rt-real-ca",
            "capital_pool_id": "pool-real-ca",
            "deployment_mode": "paper",
        }
        old_b = {
            "binding_id": "rb-old-real-ca",
            "runtime_id": "rt-real-ca",
            "capital_pool_id": "pool-real-ca",
            "deployment_mode": "paper",
            "status": "retired",
            "replacement_binding_id": "rb-new-real-ca",
            "metadata": {"tenant_id": "default", "persona_id": "persona-real-ca"},
        }
        new_b = {
            "binding_id": "rb-new-real-ca",
            "runtime_id": "rt-real-ca",
            "capital_pool_id": "pool-real-ca",
            "deployment_mode": "paper",
            "status": "active",
            "metadata": {
                "tenant_id": "default",
                "persona_id": "persona-real-ca",
                "replacement_parent_binding_id": "rb-old-real-ca",
                "replacement_kind": "forward",
            },
        }
        buy_ev = {
            "event_id": "fill-buy-real-ca",
            "event_type": "paper_fill_simulated",
            "created_at": "2025-06-17T01:05:00Z",
            "tenant_id": "default",
            "runtime_id": "rt-real-ca",
            "capital_pool_id": "pool-real-ca",
            "binding_id": "rb-old-real-ca",
            "runtime_binding_id": "rb-old-real-ca",
            "deployment_stage": "paper",
            "metrics": {"fill_quantity": 1000.0, "fill_price": 188.65, "action": "BUY", "submitted_to_broker": False},
            "metadata": {
                "symbol": "0050.TW",
                "kind": "cash_share",
                "ledger_committed": True,
                "ledger_fill_count": 1,
                "ledger_initial_cash": 1_000_000.0,
                "fee": 0.0,
                "tax": 0.0,
                "paper_account": identity,
            },
        }
        ca_ev = {
            "event_id": "ca-split-real-ca",
            "event_type": "paper_corporate_action_adjusted",
            "created_at": "2025-06-18T01:00:00Z",
            "tenant_id": "default",
            "runtime_id": "rt-real-ca",
            "capital_pool_id": "pool-real-ca",
            "binding_id": "rb-old-real-ca",
            "runtime_binding_id": "rb-old-real-ca",
            "deployment_stage": "paper",
            "metrics": {
                "action": "corporate_action_adjusted",
                "quantity_before": 1000.0,
                "quantity_after": 4000.0,
                "quantity_factor": 4.0,
                "price_factor": 0.25,
                "cash_delta": 0.0,
            },
            "metadata": {
                "symbol": "0050",
                "venue": "TWSE",
                "kind": "cash_share",
                "action_id": "twse:2025-06-18:0050:split",
                "action_type": "split",
                "effective_date": "2025-06-18",
                "quantity_factor": 4.0,
                "price_factor": 0.25,
                "reference_price": 47.57,
                "capital_return": 0.0,
                "ledger_committed": True,
                "ledger_initial_cash": 1_000_000.0,
                "paper_account": identity,
            },
        }
        sell_all_ev = {
            "event_id": "fill-sell-real-ca",
            "event_type": "paper_fill_simulated",
            "created_at": "2025-06-19T01:05:00Z",
            "tenant_id": "default",
            "runtime_id": "rt-real-ca",
            "capital_pool_id": "pool-real-ca",
            "binding_id": "rb-new-real-ca",
            "runtime_binding_id": "rb-new-real-ca",
            "deployment_stage": "paper",
            "metrics": {"fill_quantity": -4000.0, "fill_price": 47.57, "action": "SELL", "submitted_to_broker": False},
            "metadata": {
                "symbol": "0050.TW",
                "kind": "cash_share",
                "ledger_committed": True,
                "ledger_fill_count": 2,
                "ledger_initial_cash": 1_000_000.0,
                "fee": 0.0,
                "tax": 0.0,
                "paper_account": identity,
            },
        }

        class _BindingStore:
            def get_binding(self, bid):
                return new_b if bid == "rb-new-real-ca" else old_b

            def list_by_pool(self, _pid):
                return [old_b, new_b]

        def _make_real_reader(durable_rows):
            def _be(*_a, **_kw):
                raise AssertionError("legacy partial reader must not be used")

            def _snapshot(ids, tenant):
                self.assertEqual(ids, ["rb-old-real-ca", "rb-new-real-ca"])
                self.assertEqual(tenant, "default")
                return {"complete": True, "events": list(durable_rows)}

            _be.paper_account_snapshot = _snapshot
            return CanonicalFillHistoryReader(None, _be)

        # Case 1: Pre-split BUY 1000 + durable split CA + post-split SELL 4000 across rollover -> flat (0, never -3000)
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "summaries.json"
            store = RuntimeSummaryProjectionStore(path=store_path)
            store.set_paper_account_history_source(
                _BindingStore(), _make_real_reader([buy_ev, ca_ev, sell_all_ev])
            )
            summary = store.project_event(
                {
                    "event_id": "hb-real-ca-flat",
                    "event_type": "heartbeat",
                    "created_at": "2025-06-19T02:00:00Z",
                    "tenant_id": "default",
                    "runtime_id": "rt-real-ca",
                    "capital_pool_id": "pool-real-ca",
                    "binding_id": "rb-new-real-ca",
                    "runtime_binding_id": "rb-new-real-ca",
                    "deployment_stage": "paper",
                    "metrics": {"heartbeat": 1},
                    "metadata": {"paper_account": identity},
                }
            )
            self.assertIsNotNone(summary)
            self.assertEqual(summary["positions"], [])
            self.assertAlmostEqual(
                summary["ledger_cash"],
                1_000_000.0 - 1000.0 * 188.65 + 4000.0 * 47.57,
                places=6,
            )

            # Restart: reload from persisted store and confirm flat state survives cleanly
            reloaded = RuntimeSummaryProjectionStore(path=store_path)
            reloaded_summary = reloaded.get("rt-real-ca", tenant_id="default")
            self.assertIsNotNone(reloaded_summary)
            self.assertEqual(reloaded_summary["positions"], [])
            self.assertAlmostEqual(
                reloaded_summary["ledger_cash"],
                1_000_000.0 - 1000.0 * 188.65 + 4000.0 * 47.57,
                places=6,
            )

        # Case 2: Held across rollover (BUY 1000 + durable split CA) -> 4000 shares preserved across rollover + restart
        with tempfile.TemporaryDirectory() as tmp:
            store_path = Path(tmp) / "summaries_open.json"
            store = RuntimeSummaryProjectionStore(path=store_path)
            store.set_paper_account_history_source(
                _BindingStore(), _make_real_reader([buy_ev, ca_ev])
            )
            summary = store.project_event(
                {
                    "event_id": "hb-real-ca-open",
                    "event_type": "heartbeat",
                    "created_at": "2025-06-18T02:00:00Z",
                    "tenant_id": "default",
                    "runtime_id": "rt-real-ca",
                    "capital_pool_id": "pool-real-ca",
                    "binding_id": "rb-new-real-ca",
                    "runtime_binding_id": "rb-new-real-ca",
                    "deployment_stage": "paper",
                    "metrics": {"heartbeat": 1},
                    "metadata": {"paper_account": identity},
                }
            )
            self.assertIsNotNone(summary)
            (pos,) = summary["positions"]
            self.assertEqual(pos["symbol"], "0050.TW")
            self.assertEqual(pos["quantity"], 4000.0)
            self.assertAlmostEqual(pos["average_price"], 188.65 * 0.25, places=6)

            reloaded = RuntimeSummaryProjectionStore(path=store_path)
            reloaded_summary = reloaded.get("rt-real-ca", tenant_id="default")
            self.assertIsNotNone(reloaded_summary)
            (rpos,) = reloaded_summary["positions"]
            self.assertEqual(rpos["symbol"], "0050.TW")
            self.assertEqual(rpos["quantity"], 4000.0)
            self.assertAlmostEqual(rpos["average_price"], 188.65 * 0.25, places=6)

    def test_corporate_action_reordered_delayed_delivery_and_restart_causality(self) -> None:
        base = {
            "tenant_id": "default",
            "runtime_id": "rt-ca-order",
            "capital_pool_id": "pool-ca-order",
            "binding_id": "rb-ca-order",
            "runtime_binding_id": "rb-ca-order",
            "deployment_stage": "paper",
        }
        buy_ev = {
            **base,
            "event_id": "fill-buy-1",
            "event_type": "paper_fill_simulated",
            "created_at": "2025-06-10T01:05:00Z",
            "metrics": {"fill_quantity": 1000.0, "fill_price": 188.65, "action": "BUY", "submitted_to_broker": False},
            "metadata": {
                "symbol": "0050.TW",
                "kind": "cash_share",
                "instrument_id": "eq:0050",
                "ledger_committed": True,
                "ledger_fill_count": 1,
                "ledger_cash": 811_350.0,
                "fee": 0.0,
                "tax": 0.0,
            },
        }
        ca_ev = {
            **base,
            "event_id": "ca-split-1",
            "event_type": "paper_corporate_action_adjusted",
            "created_at": "2025-06-18T01:00:00Z",
            "metrics": {"action": "corporate_action_adjusted"},
            "metadata": {
                "action_id": "TWSE:0050:split:2025-06-18",
                "action_type": "split",
                "venue": "TWSE",
                "symbol": "0050",
                "effective_date": "2025-06-18",
                "kind": "cash_share",
                "quantity_factor": 4.0,
                "price_factor": 47.16 / 188.65,
                "reference_price": 47.16,
                "capital_return": 0.0,
                "ledger_committed": True,
                "ledger_fill_count": 1,
                "ledger_cash": 811_350.0,
            },
        }
        sell_all_ev = {
            **base,
            "event_id": "fill-sell-2",
            "event_type": "paper_fill_simulated",
            "created_at": "2025-06-19T01:05:00Z",
            "metrics": {"fill_quantity": -4000.0, "fill_price": 47.57, "action": "SELL", "submitted_to_broker": False},
            "metadata": {
                "symbol": "0050.TW",
                "kind": "cash_share",
                "instrument_id": "eq:0050",
                "ledger_committed": True,
                "ledger_fill_count": 2,
                "ledger_cash": 811_350.0 + 4000.0 * 47.57,
                "fee": 0.0,
                "tax": 0.0,
            },
        }
        expected_cash = 811_350.0 + 4000.0 * 47.57
        expected_realized = 4000.0 * 47.57 - 1000.0 * 188.65

        for label, seq in (
            ("ordered_buy_ca_sell", [buy_ev, ca_ev, sell_all_ev]),
            ("delayed_ca_buy_sell_ca", [buy_ev, sell_all_ev, ca_ev]),
            ("early_ca_ca_buy_sell", [ca_ev, buy_ev, sell_all_ev]),
            ("reversed_sell_ca_buy", [sell_all_ev, ca_ev, buy_ev]),
        ):
            with self.subTest(order=label):
                store = RuntimeSummaryProjectionStore()
                first_res = store.project_event(seq[0])
                if label == "early_ca_ca_buy_sell":
                    self.assertEqual(first_res.get("positions_status"), "unavailable")
                    self.assertEqual(first_res["positions"], [])
                mid_res = store.project_event(seq[1])
                if label == "early_ca_ca_buy_sell":
                    self.assertEqual(mid_res["positions"][0]["quantity"], 4000.0)
                    self.assertAlmostEqual(mid_res["positions"][0]["average_price"], 47.16, places=5)
                elif label == "reversed_sell_ca_buy":
                    self.assertEqual(mid_res.get("positions_status"), "unavailable")
                final_res = store.project_event(seq[2])
                self.assertIsNone(final_res.get("positions_status"))
                self.assertEqual(final_res["positions"], [])
                self.assertEqual(final_res["_positions_by_symbol"]["0050.TW"], 0.0)
                self.assertAlmostEqual(final_res["ledger_cash"], expected_cash, places=6)
                self.assertEqual(
                    final_res["_applied_corporate_action_ids"],
                    ["TWSE:0050:split:2025-06-18"],
                )
                self.assertAlmostEqual(
                    final_res["_cost_by_symbol"]["0050.TW"]["realized_pnl"],
                    expected_realized,
                    places=6,
                )

        # Partial sell across restart (BUY, SELL -1000 -> restart -> delayed CA; and CA -> restart -> BUY, SELL -1000).
        sell_part_ev = {
            **sell_all_ev,
            "event_id": "fill-sell-part-2",
            "metrics": {"fill_quantity": -1000.0, "fill_price": 47.57, "action": "SELL", "submitted_to_broker": False},
            "metadata": {
                **sell_all_ev["metadata"],
                "ledger_cash": 811_350.0 + 1000.0 * 47.57,
            },
        }
        for label, before_restart, after_restart in (
            ("restart_delayed_ca", [buy_ev, sell_part_ev], [ca_ev]),
            ("restart_early_ca", [ca_ev], [buy_ev, sell_part_ev]),
        ):
            with self.subTest(restart=label):
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "summary_restart.json"
                    s1 = RuntimeSummaryProjectionStore(path=path)
                    for ev in before_restart:
                        s1.project_event(ev)
                    s1.flush()
                    s2 = RuntimeSummaryProjectionStore(path=path)
                    res = None
                    for ev in after_restart:
                        res = s2.project_event(ev)
                    self.assertIsNotNone(res)
                    self.assertIsNone(res.get("positions_status"))
                    (pos,) = res["positions"]
                    self.assertEqual(pos["symbol"], "0050.TW")
                    self.assertEqual(pos["quantity"], 3000.0)
                    self.assertAlmostEqual(pos["average_price"], 47.16, places=5)
                    self.assertAlmostEqual(res["ledger_cash"], 811_350.0 + 1000.0 * 47.57, places=6)
                    self.assertEqual(
                        res["_applied_corporate_action_ids"],
                        ["TWSE:0050:split:2025-06-18"],
                    )

        # Truncated 00632R reverse-split factor (0.14285714) projects exact 1000 shares (never 999).
        store_00632r = RuntimeSummaryProjectionStore()
        store_00632r.project_event(
            {
                **base,
                "event_id": "fill-00632r-7000",
                "event_type": "paper_fill_simulated",
                "created_at": "2024-12-03T01:05:00Z",
                "metrics": {"fill_quantity": 7000.0, "fill_price": 3.28, "action": "BUY", "submitted_to_broker": False},
                "metadata": {
                    "symbol": "00632R.TW",
                    "kind": "cash_share",
                    "instrument_id": "eq:00632R",
                    "ledger_committed": True,
                    "ledger_fill_count": 1,
                    "ledger_cash": 977_040.0,
                    "fee": 0.0,
                    "tax": 0.0,
                },
            }
        )
        res_00632r = store_00632r.project_event(
            {
                **base,
                "event_id": "ca-00632r-1for7",
                "event_type": "paper_corporate_action_adjusted",
                "created_at": "2024-12-11T01:00:00Z",
                "metrics": {"action": "corporate_action_adjusted"},
                "metadata": {
                    "action_id": "TWSE:00632R:reverse_split:2024-12-11",
                    "action_type": "reverse_split",
                    "venue": "TWSE",
                    "symbol": "00632R",
                    "effective_date": "2024-12-11",
                    "kind": "cash_share",
                    "ratio_as_published": "0.14285714",
                    "quantity_factor": 0.14285714,
                    "previous_close": 3.28,
                    "price_factor": 22.96 / 3.28,
                    "reference_price": 22.96,
                    "capital_return": 0.0,
                    "ledger_committed": True,
                    "ledger_fill_count": 1,
                },
            }
        )
        (pos_r,) = res_00632r["positions"]
        self.assertEqual(pos_r["quantity"], 1000.0)
        self.assertAlmostEqual(pos_r["average_price"], 22.96, places=5)
        self.assertAlmostEqual(res_00632r["ledger_cash"], 977_040.0, places=6)

        # Legacy persisted summary without _book_fill_log fails closed on a late CA instead of folding -3000 -> -12000.
        with tempfile.TemporaryDirectory() as tmp:
            legacy_path = Path(tmp) / "legacy_summary.json"
            s_old = RuntimeSummaryProjectionStore(path=legacy_path)
            s_old.project_event(buy_ev)
            s_old.project_event(sell_all_ev)
            s_old.flush()
            delta_path = legacy_path.with_name(f"{legacy_path.name}.delta.jsonl")
            if delta_path.exists():
                delta_path.unlink()
            raw = json.loads(legacy_path.read_text(encoding="utf-8"))
            container = raw.get("summaries") if isinstance(raw.get("summaries"), dict) else raw
            for row in container.values():
                if isinstance(row, dict):
                    row.pop("_book_fill_log", None)
                    row.pop("_book_fill_log_complete", None)
            legacy_path.write_text(json.dumps(raw), encoding="utf-8")
            s_reloaded = RuntimeSummaryProjectionStore(path=legacy_path)
            res_legacy = s_reloaded.project_event(ca_ev)
            self.assertEqual(res_legacy["positions_status"], "unavailable")
            self.assertEqual(
                res_legacy["positions_unavailable_reason"],
                "corporate_action_causal_order_mismatch",
            )
            self.assertEqual(res_legacy["positions"], [])




class TestOrderFactsRecoverAcrossLineage(unittest.TestCase):
    """Order facts are rebuilt from the verified lineage's durable events.

    Shape-modelled on the 2026-12-05 hosted export (quantities per order, legacy
    fills without order_quantity, 2026-11-08 style rejections that carry only
    requested_quantity); ids are synthetic.
    """

    def setUp(self):
        from unittest.mock import Mock
        from services.execution.lean_runtime.test_paper_runtime import PaperAccountCarryTest
        from services.telemetry.ingest_svc import CanonicalFillHistoryReader
        self.fixture = PaperAccountCarryTest
        base = self.fixture.bindings()
        identity = {k: base[0][k] for k in ("tenant_id", "runtime_id", "capital_pool_id", "deployment_mode")}
        self.bindings = [
            dict(identity, binding_id="b1", status="retired"),
            dict(identity, binding_id="b2", status="retired", metadata={
                "replacement_kind": "forward", "replacement_parent_binding_id": "b1"}),
            dict(identity, binding_id="b3", status="active", metadata={
                "replacement_kind": "forward", "replacement_parent_binding_id": "b2"}),
        ]
        self.fills, self.orders = [], []
        number = 0
        # (binding, order_id, submitted_qty, filled_qty, has_order_quantity_on_fill)
        for idx, (bid, qty, filled, legacy) in enumerate([
                ("b1", 10, 10, True), ("b1", 5, 0, True), ("b2", 20, 20, True),
                ("b2", 8, 6, False), ("b3", 12, 12, True)]):
            oid = f"o{idx}"
            created = f"2026-11-{10 + idx:02d}T01:00:00Z"
            if filled == 0:
                self.orders.append(self.order("order_rejection", f"rej-{oid}", bid, oid, created,
                                              {"requested_quantity": float(qty)}))
                continue
            number += 1
            self.orders.append(self.order("order_submitted", f"sub-{oid}", bid, oid, created,
                                          {"order_quantity": qty}))
            fill = self.fixture.fill(f"fill-{oid}", bid, number, filled, 100, 0)
            fill["created_at"] = f"2026-11-{10 + idx:02d}T02:00:00Z"
            fill["metadata"].update(ledger_initial_cash=1000000, order_id=oid, paper_account={
                k: self.bindings[0][k] for k in ("tenant_id", "runtime_id", "capital_pool_id", "deployment_mode")})
            if not legacy:
                fill["metrics"]["order_quantity"] = qty
                fill["metadata"]["order_submitted_at"] = created
            self.fills.append(fill)
        self.expected_num, self.expected_den = 10 + 20 + 6 + 12, 10 + 5 + 20 + 8 + 12
        self.owner = Mock()
        self.owner.get_binding.side_effect = lambda b: next(x for x in self.bindings if x["binding_id"] == b)
        self.owner.list_by_pool.side_effect = lambda _p: self.bindings
        self.source = Mock()
        self.source.paper_account_snapshot.side_effect = lambda *_: {"complete": True, "events": list(self.fills)}
        self.source.paper_order_snapshot.side_effect = lambda *_: {"complete": True, "events": list(self.orders)}
        self.reader = CanonicalFillHistoryReader(None, self.source)

    def order(self, kind, eid, bid, oid, created, metrics):
        event = self.fixture.fill(eid, bid, 1, 1, 1, 0)
        event.update(event_type=kind, created_at=created, metrics=dict(metrics))
        event["metadata"] = {"order_id": oid}
        return event

    def store(self, path=None):
        store = RuntimeSummaryProjectionStore(path)
        store.set_paper_account_history_source(self.owner, self.reader)
        return store

    def heartbeat(self, binding="b3", at="2026-12-05T00:00:00Z", eid="hb"):
        event = self.fixture.fill(eid, binding, 1, 1, 1, 0)
        event.update(event_type="heartbeat", created_at=at, metrics={"heartbeat": 1})
        event["metadata"] = {"account_facts": {"fill_count": len(self.fills)}}
        return event

    def rate(self, summary):
        from services.telemetry.runtime_summary import period_fill_rate
        # The BFF counts lineage facts under a lineage-normalized record.
        record = {k: v for k, v in summary.items() if k != "binding_id"}
        return period_fill_rate(["runtime-a"], [{**record, "runtime_id": "runtime-a"}])["fill_rate_details"]

    def test_rebuilds_facts_from_every_binding_and_rate_matches_hand_computation(self):
        summary = self.store().project_event(self.heartbeat())
        self.assertEqual(summary["paper_account_lineage_binding_ids"], ["b1", "b2", "b3"])
        facts = summary["order_execution_observations"]
        self.assertEqual({f["binding_id"] for f in facts}, {"b1", "b2", "b3"})
        details = self.rate(summary)
        self.assertEqual((details["numerator"], details["denominator"]),
                         (self.expected_num, self.expected_den))
        self.assertNotIn("_paper_order_history_error", summary)
        self.assertNotIn("_recovered_order_facts", summary)

    def test_foreign_binding_and_identity_mismatch_events_are_dropped(self):
        foreign = self.order("order_submitted", "sub-foreign", "foreign", "ox", "2026-11-20T00:00:00Z",
                             {"order_quantity": 999})
        other_pool = self.order("order_submitted", "sub-pool", "b2", "oy", "2026-11-20T00:00:00Z",
                                {"order_quantity": 999})
        other_pool["capital_pool_id"] = "pool-z"
        paper = self.order("order_submitted", "sub-stage", "b2", "oz", "2026-11-20T00:00:00Z",
                           {"order_quantity": 999})
        paper["deployment_stage"] = "live"
        self.orders += [foreign, other_pool, paper]
        summary = self.store().project_event(self.heartbeat())
        self.assertEqual(self.rate(summary)["denominator"], self.expected_den)

    def test_order_read_failure_keeps_book_and_retained_facts(self):
        baseline = self.store().project_event(self.heartbeat())
        for failure in ({"complete": False, "reason": "paper_order_history_page_limit"}, RuntimeError("db down")):
            with self.subTest(failure=failure):
                self.source.paper_order_snapshot.side_effect = lambda *_: {"complete": True, "events": list(self.orders)}
                store = self.store()
                store.project_event(self.heartbeat("b3", eid="seed"))
                current = next(iter(store._summaries.values()))
                retained = [dict(f) for f in current["order_execution_observations"]]
                self.source.paper_order_snapshot.side_effect = (
                    (lambda *_: failure) if isinstance(failure, dict) else failure)
                store._paper_account_attempts.clear()
                summary = store.project_event(self.heartbeat("b3", eid="again"))
                self.assertEqual(summary["order_execution_observations"], retained)
                self.assertTrue(summary["_paper_order_history_error"].startswith("paper_order_history_"))
                for key in ("ledger_cash", "executed_trade_count", "_paper_account"):
                    self.assertEqual(summary[key], baseline[key])
                self.assertNotIn("_paper_account_recovery_error", summary)
        self.source.paper_order_snapshot.side_effect = lambda *_: {"complete": True, "events": list(self.orders)}

    def test_second_recovery_is_byte_identical_and_later_fact_survives(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.json"
            store = self.store(path)
            first = store.project_event(self.heartbeat())
            later = self.order("order_rejection", "rej-later", "b3", "olater", "2026-12-07T23:36:00Z",
                               {"order_quantity": 4})
            store.project_event(dict(later, event_id="rej-later"))
            before = json.dumps(next(iter(store._summaries.values())), sort_keys=True)
            self.assertIn("olater", before)
            store._paper_account_attempts.clear()
            second = store.project_event(self.heartbeat(at="2026-12-07T23:37:00Z", eid="hb2"))
            self.assertEqual(sum(f["order_id"] == "olater" for f in second["order_execution_observations"]), 1)
            self.assertEqual(second["order_execution_observations"][:len(first["order_execution_observations"])],
                             first["order_execution_observations"])
            # Recovery on identical inputs leaves the facts byte-identical.
            store._paper_account_attempts.clear()
            third = store.project_event(self.heartbeat(at="2026-12-07T23:37:00Z", eid="hb2"))
            self.assertEqual(json.dumps(third["order_execution_observations"], sort_keys=True),
                             json.dumps(second["order_execution_observations"], sort_keys=True))

    def test_rebuilt_series_obeys_quarter_bound(self):
        old = self.order("order_submitted", "sub-old", "b1", "oold", "2026-03-01T00:00:00Z", {"order_quantity": 500})
        self.orders.append(old)
        summary = self.store().project_event(self.heartbeat())
        self.assertNotIn("oold", {f["order_id"] for f in summary["order_execution_observations"]})
        self.assertEqual(self.rate(summary)["denominator"], self.expected_den)
