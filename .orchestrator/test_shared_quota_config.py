"""Source-config regression: shared quota never merges worker identities.

All observations are synthetic, in memory or in the existing temporary
TaskStore harness. Account labels are read from config, never printed.
"""
from __future__ import annotations

import copy
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import supervisor
import test_supervisor as fixtures
from rewrite import dispatch_admission as admission
from rewrite import provider_health as health

# No two lanes share an account in the source config since 2026-12-10, so the
# shared-account tests put this pair on one account in memory. FALLBACK_* is the
# next owner fallback for them that is on a different account.
SHARED_PAIR = ("antigravity", "antigravity2")
FALLBACK_LANE, FALLBACK_OWNER = "claude", "Claude"


class SharedQuotaConfigTests(unittest.TestCase):
    def setUp(self):
        self.environment = mock.patch.dict(os.environ, {
            k: v for k, v in os.environ.items() if not k.startswith("PANTHEON_")
        }, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.config = json.loads(Path(__file__).with_name("config.json").read_text())
        self.source_config = copy.deepcopy(self.config)
        providers = self.config["providers"]
        providers[SHARED_PAIR[1]]["account"] = providers[SHARED_PAIR[0]]["account"]
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.clock = mock.patch.object(health, "_utc_now", side_effect=lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.lanes = [supervisor.delivery_lane_for_agent(self.config, name)
                      for name in SHARED_PAIR]

    def healthy(self, names=SHARED_PAIR):
        snapshot = health.empty_delivery_health()
        for name in names:
            for endpoint in supervisor.delivery_lane_for_agent(self.config, name).endpoints:
                snapshot = health.apply_probe(
                    snapshot, endpoint_id=endpoint.endpoint_id,
                    account_id=endpoint.account_id,
                    probe={"source": "live", "ready": True},
                    observed_at=self.now, valid_for_seconds=3600)
        return {"workers": {}, "queue": {"events": {}}, "delivery_health": snapshot}

    def decision(self, state, lane, **reservations):
        snapshot = admission.AdmissionSnapshot(
            now=self.now,
            endpoint_health=supervisor._admission_health_records(state["delivery_health"], "endpoints"),
            account_health=supervisor._admission_health_records(state["delivery_health"], "accounts"),
            account_limits=self.config["ready_dispatcher"]["max_concurrent_per_account"],
            **reservations)
        return admission.evaluate_dispatch_intent(
            admission.TaskIntent("QUOTA-TEST", "in_progress", lane.assignment_identity,
                                 "Codex2", True), lane, snapshot)

    def fail_quota(self, state, lane, retry_at=None):
        self.assertTrue(supervisor.record_delivery_health_failure(
            self.config, state, agent_id=lane.lane_id,
            failure_kind="quota_terminal", retry_at=retry_at))

    def test_real_schema_shared_account_and_independent_identity(self):
        try:
            supervisor.validate_provider_accounts(self.config)
        except ValueError:
            self.fail("Source provider-account schema invalid (details redacted)")
        left, right = self.lanes
        a, b = left.endpoints[0], right.endpoints[0]
        self.assertTrue(bool(a.account_id) and a.account_id == b.account_id,
                        "Verified lanes must share the existing account")
        self.assertTrue(a.provider_id != b.provider_id)
        self.assertTrue(a.endpoint_id != b.endpoint_id)
        self.assertNotEqual(left.assignment_identity, right.assignment_identity)
        # Shared-account lanes keep distinct identities, but their same model
        # family requires terminal unavailability of every other family.
        state = self.healthy(tuple(self.config["agents"]))
        task = {"owner": "Antigravity", "reviewer": "Antigravity2", "status": "todo"}
        self.assertIsNone(supervisor.plan_task_assignment_pair(
            self.config, task, state=state, fixed_owner="Antigravity",
            allowed_reviewers=["Antigravity2"]))
        for agent in self.config["agents"]:
            if supervisor.agent_family(agent) != "antigravity":
                lane = supervisor.delivery_lane_for_agent(self.config, agent)
                if lane.endpoints:
                    self.fail_quota(state, lane)
        # Terminal exceptions preserve both logical identities even though
        # their physical account capacity is shared.
        self.assertEqual(supervisor.plan_task_assignment_pair(
            self.config, task, state=state, fixed_owner="Antigravity",
            allowed_reviewers=["Antigravity2"]),
            ("Antigravity", "Antigravity2"))

    def test_active_counts_and_capacity_are_shared(self):
        state = self.healthy()
        account = self.lanes[0].endpoints[0].account_id
        limit = self.config["ready_dispatcher"]["max_concurrent_per_account"][account]
        self.assertGreaterEqual(limit, 2)
        state["workers"] = {
            str(i): {"provider": self.lanes[i % 2].endpoints[0].provider_id, "status": "running"}
            for i in range(limit)
        }
        state["workers"]["finished"] = {
            "provider": self.lanes[0].endpoints[0].provider_id, "status": "completed"}
        counts = supervisor.active_account_counts(self.config, state, {"running"})
        self.assertEqual(len(counts), 1)
        self.assertEqual(counts.get(account), limit)
        for lane in self.lanes:
            self.assertEqual(self.decision(state, lane, account_reserved=counts).reason,
                             admission.DispatchBlockReason.ACCOUNT_CAPACITY_REACHED)

    def test_either_terminal_quota_blocks_both_until_fresh_reset_probe(self):
        for failed_lane in self.lanes:
            for explicit_reset in (False, True):
                with self.subTest(lane=failed_lane.lane_id, explicit_reset=explicit_reset):
                    state = self.healthy()
                    for lane in self.lanes:
                        self.assertTrue(self.decision(state, lane).eligible)
                    retry = self.now + timedelta(seconds=120)
                    self.fail_quota(state, failed_lane, retry.isoformat() if explicit_reset else None)
                    account = failed_lane.endpoints[0].account_id
                    entry = state["delivery_health"]["accounts"][account]
                    self.assertEqual(len(state["delivery_health"]["accounts"]), 1)
                    self.assertEqual(entry["reason_kind"], "quota_terminal")
                    for lane in self.lanes:
                        self.assertEqual(self.decision(state, lane).reason,
                                         admission.DispatchBlockReason.ACCOUNT_RETRY_AFTER)
                    self.now = datetime.fromisoformat(entry["retry_at"].replace("Z", "+00:00")) + timedelta(seconds=1)
                    for lane in self.lanes:
                        decision = self.decision(state, lane)
                        self.assertFalse(decision.eligible)
                        self.assertEqual(decision.reason, admission.DispatchBlockReason.HEALTH_REFRESH_REQUIRED)
                    # Reset time alone is not health evidence. Existing live-probe
                    # semantics restore the shared account; cached evidence cannot.
                    endpoint = failed_lane.endpoints[0]
                    for source in ("cached", "live"):
                        state["delivery_health"] = health.apply_probe(
                            state["delivery_health"], endpoint_id=endpoint.endpoint_id,
                            account_id=account, probe={"source": source, "ready": True},
                            observed_at=self.now)
                        for lane in self.lanes:
                            self.assertEqual(self.decision(state, lane).eligible, source == "live")

    def test_source_sibling_lanes_have_separate_accounts(self):
        self.config = self.source_config
        for pair in (("claude", "claude2"), ("antigravity", "antigravity2")):
            left, right = (supervisor.delivery_lane_for_agent(self.config, name) for name in pair)
            self.assertNotEqual(left.endpoints[0].account_id, right.endpoints[0].account_id)
            for exhausted, peer in ((left, right), (right, left)):
                with self.subTest(exhausted=exhausted.lane_id):
                    state = self.healthy(pair)
                    self.fail_quota(state, exhausted)
                    self.assertEqual(self.decision(state, exhausted).reason,
                                     admission.DispatchBlockReason.ACCOUNT_RETRY_AFTER)
                    self.assertTrue(self.decision(state, peer).eligible)

    def test_auth_failure_remains_endpoint_local(self):
        for failed_lane, peer in (self.lanes, self.lanes[::-1]):
            state = self.healthy()
            supervisor.record_delivery_health_failure(
                self.config, state, agent_id=failed_lane.lane_id, failure_kind="auth")
            self.assertFalse(self.decision(state, failed_lane).eligible)
            self.assertTrue(self.decision(state, peer).eligible)

    def test_recovery_fallback_and_duplicate_lease_admission(self):
        for failed_lane in self.lanes:
            state = self.healthy(SHARED_PAIR + (FALLBACK_LANE,))
            self.fail_quota(state, failed_lane)
            task = fixtures.task_fixture(owner=failed_lane.assignment_identity, reviewer="Human/Ops")
            receipt = {"status": "pending", "recovery_role": "owner",
                       "worker": {"agent": failed_lane.assignment_identity}}
            status = {"tasks": [task]}
            before = copy.deepcopy((task, state))
            self.assertEqual(supervisor.worker_recovery_assignment_pair(
                self.config, state, status, task, receipt), (FALLBACK_OWNER, "Human/Ops"))
            self.assertTrue((task, state) == before, "Selection must not mutate authority")
            fallback = supervisor.delivery_lane_for_agent(self.config, FALLBACK_LANE)
            self.assertTrue(self.decision(state, fallback).eligible)
            self.assertEqual(self.decision(state, fallback, leased_task_ids=frozenset({"QUOTA-TEST"})).reason,
                             admission.DispatchBlockReason.TASK_LEASED)
            self.assertEqual(self.decision(state, fallback, pending_task_ids=frozenset({"QUOTA-TEST"})).reason,
                             admission.DispatchBlockReason.TASK_PENDING)
            # A healthy eligible lane with no spare shared capacity cannot be selected.
            account = fallback.endpoints[0].account_id
            limit = self.config["ready_dispatcher"]["max_concurrent_per_account"][account]
            state["workers"] = {str(i): {
                "provider": fallback.endpoints[0].provider_id, "agent_id": FALLBACK_LANE,
                "task_id": f"OCCUPIED-{i}", "status": "running"} for i in range(limit)}
            self.assertIsNone(supervisor.worker_recovery_assignment_pair(
                self.config, state, status, task, receipt))

    def _lost_owner_replay(self):
        # RC4 WP4.3, 2026-12-12. Use independent source accounts and the
        # recorded occupancy, with relative reset times and synthetic IDs.
        self.config = self.source_config
        harness = fixtures.DurableWorkerRecoveryTests()
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        for key in ("paths", "task_state_store"):
            self.config[key] = harness.config[key]
        harness.config = self.config
        task = fixtures.task_fixture(owner="Claude2", reviewer="Codex", status="in_progress")
        supervisor.write_status(self.config, {"tasks": [task], "blockers": [], "handoffs": []},
                                source="test-owner-quota-seed")
        exhausted = ("claude", "claude2", "antigravity", "antigravity2")
        state = self.healthy((*exhausted, "codex"))
        for name in exhausted:
            self.fail_quota(state, supervisor.delivery_lane_for_agent(self.config, name),
                            (self.now + timedelta(minutes=5)).isoformat())
        lane = supervisor.delivery_lane_for_agent(self.config, "codex")
        self.assertEqual(lane.max_parallel, 4)
        for i, slot in enumerate(lane.endpoints[:2]):
            state["workers"][f"busy-{i}"] = {
                "agent_id": slot.endpoint_id, "logical_agent_id": "codex",
                "provider": slot.provider_id, "status": "running", "task_id": f"OTHER-{i}"}
        self.assertEqual(len(state["workers"]), 2)
        self.assertEqual([name for name in (*exhausted, "codex", "codex2")
                          if supervisor.agent_can_take_task(self.config, name, task, state=state)],
                         ["codex"])
        worker = harness._worker(agent_id="claude2")
        harness._store_started(state, worker)
        return harness, state, worker

    def test_lost_owner_resumes_once_before_independent_review(self):
        harness, state, worker = self._lost_owner_replay()
        with mock.patch.object(supervisor, "sync_status_pipeline", side_effect=harness._drain_status_outbox):
            self.assertTrue(supervisor.recover_lost_worker_lease(
                self.config, state, worker, reason_kind="worker_process_missing",
                reason="synthetic terminal quota"))
            latest = supervisor.load_status(self.config)
            receipts = latest[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]
            (receipt_id,) = receipts
            self.assertEqual(receipts[receipt_id]["status"], "reassigned")
            task = latest["tasks"][0]
            self.assertEqual((task["owner"], task["reviewer"], task["generation"]),
                             ("Codex", "Claude", 3))
            self.assertFalse(supervisor.worker_matches_current_task_generation(worker, task))
            for _ in range(2):
                supervisor.reconcile_pending_worker_recoveries(self.config, state)
            events = [e for e in supervisor.queue_events(state)
                      if e.get("recovery_receipt_id") == receipt_id]
            self.assertEqual([(e["target_agent"], e["task_generation"]) for e in events],
                             [("codex", 3)])
            self.assertEqual(len(state["workers"]), 3)

    def test_canonical_recovery_holds_then_reserves_one_fallback(self):
        # Reuse the existing isolated authoritative TaskStore harness, retaining
        # the complete real source topology, capacity and fallback configuration.
        harness = fixtures.DurableWorkerRecoveryTests()
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        self.config["paths"] = harness.config["paths"]
        self.config["task_state_store"] = harness.config["task_state_store"]
        harness.config = self.config
        task = fixtures.task_fixture(owner="Antigravity", reviewer="Human/Ops", status="in_progress")
        supervisor.write_status(self.config, {"tasks": [task], "blockers": [], "handoffs": []},
                                source="test-shared-quota-seed")
        state = self.healthy()
        worker = harness._worker(agent_id="antigravity")
        harness._store_started(state, worker)
        self.fail_quota(state, self.lanes[0])
        with mock.patch.object(supervisor, "sync_status_pipeline", side_effect=harness._drain_status_outbox):
            self.assertTrue(supervisor.recover_lost_worker_lease(
                self.config, state, worker, reason_kind="worker_process_missing", reason="synthetic terminal quota"))
            held = supervisor.load_status(self.config)
            held_task = held["tasks"][0]
            self.assertTrue(supervisor.task_has_pending_worker_recovery(held_task))
            self.assertEqual(held_task["owner"], "Antigravity")
            self.assertEqual(supervisor.build_dispatch_plan(
                self.config, state, held, supervisor.queue_events(state), live_total=0)["events"], [])
            # Only the unrelated eligible fallback gains fresh health. Shared
            # lanes remain exhausted throughout canonical reassignment/replay.
            refreshed = self.healthy((FALLBACK_LANE,))["delivery_health"]
            for bucket in ("accounts", "endpoints"):
                state["delivery_health"][bucket].update(refreshed[bucket])
            for _ in range(3):
                supervisor.reconcile_pending_worker_recoveries(self.config, state)
            latest = supervisor.load_status(self.config)
            self.assertEqual(latest["tasks"][0]["owner"], FALLBACK_OWNER)
            self.assertEqual(latest["tasks"][0]["generation"], 3)
            receipts = latest[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]
            self.assertEqual(len(receipts), 1)
            receipt_id = next(iter(receipts))
            self.assertEqual(receipts[receipt_id]["status"], "reassigned")
            events = [e for e in supervisor.queue_events(state) if e.get("recovery_receipt_id") == receipt_id]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["target_agent"], FALLBACK_LANE)
            self.assertEqual(worker["status"], "superseded")
            self.assertEqual(len(state["workers"]), 1, "Recovery must leave launch to the existing planner")


if __name__ == "__main__":
    unittest.main()
