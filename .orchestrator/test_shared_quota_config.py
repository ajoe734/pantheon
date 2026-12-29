"""Source-config regression: shared quota never merges worker identities.

All observations are synthetic, in memory or in the existing temporary
TaskStore harness. Account labels are read from config, never printed.
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import supervisor
import test_supervisor as fixtures
from scripts import ai_status
from rewrite import dispatch_admission as admission
from rewrite import provider_health as health

# These two lanes have separate accounts in the source config, so the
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

    def decision(self, state, lane, *, requested_endpoint_id=None, **reservations):
        snapshot = admission.AdmissionSnapshot(
            now=self.now,
            endpoint_health=supervisor._admission_health_records(state["delivery_health"], "endpoints"),
            account_health=supervisor._admission_health_records(state["delivery_health"], "accounts"),
            account_limits=self.config["ready_dispatcher"]["max_concurrent_per_account"],
            **reservations)
        return admission.evaluate_dispatch_intent(
            admission.TaskIntent("QUOTA-TEST", "in_progress", lane.assignment_identity,
                                 "synthetic-reviewer", True), lane, snapshot,
            requested_endpoint_id=requested_endpoint_id)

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
        for pair in (("claude", "claude2"), ("antigravity", "antigravity2"), ("codex", "codex2")):
            left, right = (supervisor.delivery_lane_for_agent(self.config, name) for name in pair)
            self.assertNotEqual(left.endpoints[0].account_id, right.endpoints[0].account_id)
            for exhausted, peer in ((left, right), (right, left)):
                with self.subTest(exhausted=exhausted.lane_id):
                    state = self.healthy(pair)
                    self.fail_quota(state, exhausted)
                    self.assertEqual(self.decision(state, exhausted).reason,
                                     admission.DispatchBlockReason.ACCOUNT_RETRY_AFTER)
                    self.assertTrue(self.decision(state, peer).eligible)

    def test_source_codex_home_is_consistent_per_cli_and_account(self):
        homes_by_cli = {}
        for key, provider in self.source_config["providers"].items():
            if provider.get("delivery_mode") != "codex":
                continue
            settings = provider["codex"]
            cli = settings["cli"].strip()
            home = settings["codex_home"].strip()
            account = supervisor.provider_account_id(self.source_config, key)
            self.assertTrue(cli and home and account, "Incomplete Codex registration")
            homes = homes_by_cli.setdefault(cli, {})
            self.assertTrue(homes.setdefault(account, home) == home,
                            "Same Codex CLI and account use different homes")

        self.assertTrue(any(len(homes) > 1 for homes in homes_by_cli.values()),
                        "Expected distinct accounts on a shared Codex CLI")
        for homes in homes_by_cli.values():
            self.assertEqual(len(set(homes.values())), len(homes),
                             "Different accounts share a Codex home")

    def _codex_slot_lanes(self):
        providers = self.config["providers"]
        for name, agent in self.config["agents"].items():
            provider = providers.get(agent.get("provider"), {})
            slots = supervisor.logical_worker_slot_ids(self.config, name)
            if not slots or provider.get("delivery_mode") != "codex":
                continue
            lane = supervisor.delivery_lane_for_agent(self.config, name)
            account = supervisor.agent_account_id(self.config, name)
            cap = self.config["ready_dispatcher"]["max_concurrent_per_account"][account]
            yield name, provider, slots, lane, account, cap

    def test_source_codex_slots_use_the_registered_profile_and_account_cap(self):
        self.config = self.source_config
        providers = self.config["providers"]
        covered = 0
        for name, provider, slots, lane, account, cap in self._codex_slot_lanes():
            with self.subTest(lane=name):
                self.assertEqual({e.endpoint_id for e in lane.endpoints}, set(slots))
                for endpoint in lane.endpoints:
                    self.assertEqual(endpoint.account_id, account)
                    self.assertEqual(providers[endpoint.provider_id]["codex"]["cli"], provider["codex"]["cli"])
                if 0 < cap < len(slots):
                    state = self.healthy((name,))
                    self.assertTrue(self.decision(state, lane, account_reserved={account: cap - 1}).eligible)
                    at_cap = self.decision(state, lane, account_reserved={account: cap})
                    self.assertEqual(at_cap.reason, admission.DispatchBlockReason.ACCOUNT_CAPACITY_REACHED)
                    covered += 1
        self.assertGreater(covered, 0, "Expected a lane with more slots than account capacity")

    def test_codex_slot_auth_recovery_respects_exact_dispatch_and_account_gates(self):
        self.config = self.source_config
        covered = 0
        for name, _, slots, lane, account, cap in self._codex_slot_lanes():
            if not 0 < cap < len(slots) or len(slots) < 3:
                continue
            with self.subTest(lane=name):
                self._check_slot_auth_recovery(lane, slots, account, cap)
                covered += 1
        self.assertGreater(covered, 0, "Expected shared slots with a binding account cap")

    def _check_slot_auth_recovery(self, lane, slots, account, cap):
        state = self.healthy((lane.lane_id,))
        target, sibling, peer = slots[:3]

        def exact(slot, reserved=0):
            return self.decision(state, lane, requested_endpoint_id=slot,
                                 account_reserved={account: reserved})

        def assert_blocked(slot, reason, reserved=0):
            decision = exact(slot, reserved)
            self.assertFalse(decision.eligible)
            self.assertEqual(decision.reason, reason)

        def observe(slot, source="live", **probe):
            return supervisor.apply_delivery_health_observations(self.config, state, [{
                "endpoint_id": slot, "account_id": account,
                "probe": {"source": source, "ready": True,
                          "checked_at": self.now.isoformat(), **probe},
            }])

        for slot in (target, sibling):
            self.assertTrue(exact(slot).eligible)
            self.assertTrue(supervisor.record_delivery_health_failure(
                self.config, state, agent_id=slot, failure_kind="auth"))
            assert_blocked(slot, admission.DispatchBlockReason.ENDPOINT_HEALTH_UNAVAILABLE)
        failed_at = self.now
        self.now += timedelta(seconds=1)
        self.assertTrue(observe(peer))
        self.assertTrue(exact(peer).eligible)
        for slot in (target, sibling):
            assert_blocked(slot, admission.DispatchBlockReason.ENDPOINT_HEALTH_UNAVAILABLE)
        self.assertFalse(observe(target, source="cached"))
        self.assertFalse(supervisor.record_delivery_health_worker_progress(
            self.config, state, {"agent_id": target,
                                 "last_work_progress_at": failed_at.isoformat()}))
        for slot in (target, sibling):
            assert_blocked(slot, admission.DispatchBlockReason.ENDPOINT_HEALTH_UNAVAILABLE)

        self.assertTrue(observe(target))
        recovered = exact(target, cap - 1)
        self.assertTrue(recovered.eligible)
        self.assertEqual(recovered.endpoint_id, target)
        self.assertEqual(recovered.account_id, account)
        assert_blocked(sibling, admission.DispatchBlockReason.ENDPOINT_HEALTH_UNAVAILABLE)
        assert_blocked(target, admission.DispatchBlockReason.ACCOUNT_CAPACITY_REACHED, reserved=cap)

        # Credential evidence can repair the sibling while the account
        # is cooling down, but cannot attest to available capacity.
        self.assertTrue(supervisor.record_delivery_health_failure(
            self.config, state, agent_id=peer, failure_kind="quota_terminal"))
        assert_blocked(target, admission.DispatchBlockReason.ACCOUNT_RETRY_AFTER)
        self.now += timedelta(seconds=1)
        self.assertTrue(observe(sibling, probe_kind="auth"))
        self.assertEqual(health.endpoint_health_entry(
            state["delivery_health"], sibling)["state"], "healthy")
        for slot in (target, sibling, peer):
            assert_blocked(slot, admission.DispatchBlockReason.ACCOUNT_RETRY_AFTER)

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
        source = harness.root.parent / "source"
        source.mkdir()
        self.source, self.push = self._source_branch(harness)
        self.enterContext(mock.patch.object(supervisor, "worker_worktree_source_root", return_value=source))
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
        return harness, state, task

    def test_lost_owner_deferred_reviewer_requires_configured_independence(self):
        _, state, task = self._lost_owner_replay()
        receipt = {"status": "pending", "recovery_role": "owner",
                   "reason_kind": "worker_process_missing", "worker": {"agent": "Claude2"}}

        def pair(config, **changes):
            candidate = {**task, **changes}
            return supervisor.worker_recovery_assignment_pair(
                config, state, {"tasks": [candidate]}, candidate, receipt)

        self.assertEqual(pair(self.config, reviewer="Human/Ops"), ("Codex", "Human/Ops"))
        for changes in ({"waiting_for": "Human/Ops"}, {"status": "todo"},
                        {"status": "review_approved"}, {"execution_resources": ["pantheon-dev"]},
                        {"completion_tracks": {"hosted": {"status": "pending"}}}):
            with self.subTest(changes=changes):
                self.assertIsNone(pair(self.config, **changes))
        # Neither an implementation-only lane nor a same-family, self,
        # missing or disabled identity can become a deferred reviewer.
        config = copy.deepcopy(self.config)
        policy = config["worker_reassignment"]
        policy["reviewer_fallbacks"] = {"Codex": ["Codex", "Codex2", "Unknown", "PiAstra"]}
        self.assertIsNone(pair(config))
        policy["reviewer_fallbacks"]["Codex"].append("Antigravity2")
        self.assertEqual(pair(config), ("Codex", "Antigravity2"))
        account = supervisor.agent_account_id(config, "antigravity2")
        limits = config["ready_dispatcher"]["max_concurrent_per_account"]
        with mock.patch.dict(limits, {account: 0}):
            self.assertIsNone(pair(config))
        config["agents"]["antigravity2"]["max_parallel"] = 0
        self.assertIsNone(pair(config))
        policy["reviewer_fallbacks"]["Codex"].append("Antigravity")
        del config["providers"]["antigravity"]
        self.assertIsNone(pair(config))

    def test_lost_owner_capacity_and_ready_pair_priority(self):
        _, state, task = self._lost_owner_replay()
        receipt = {"status": "pending", "recovery_role": "owner",
                   "reason_kind": "worker_process_missing", "worker": {"agent": "Claude2"}}

        def pair(snapshot):
            return supervisor.worker_recovery_assignment_pair(
                self.config, snapshot, {"tasks": [task]}, task, receipt)

        down = copy.deepcopy(state)
        lane = supervisor.delivery_lane_for_agent(self.config, "codex")
        self.fail_quota(down, lane)
        self.assertIsNone(pair(down))
        full = copy.deepcopy(state)
        for i, slot in enumerate(lane.endpoints[2:], 2):
            full["workers"][f"busy-{i}"] = {
                "agent_id": slot.endpoint_id, "logical_agent_id": "codex",
                "provider": slot.provider_id, "status": "running", "task_id": f"OTHER-{i}"}
        self.assertIsNone(pair(full))
        transient = copy.deepcopy(state)
        transient["delivery_health"]["accounts"].clear()
        account = lane.endpoints[0].account_id
        transient["delivery_health"]["accounts"][account] = state["delivery_health"]["accounts"][account]
        self.assertIsNone(pair(transient))
        # A later ready pair must beat the first owner's deferred pair.
        policy = self.config["worker_reassignment"]
        policy["owner_fallbacks"] = {"Claude2": ["Codex", "Antigravity"]}
        # Isolate the deferred-vs-ready comparison by keeping Antigravity out
        # of Codex/Codex2 reviewer fallback chains here (transitive walk).
        policy["reviewer_fallbacks"] = {"Codex": ["Antigravity2"], "Codex2": ["Antigravity2"]}
        self.assertEqual(pair(state), ("Codex", "Antigravity2"))
        fresh = self.healthy(("antigravity",))["delivery_health"]
        for bucket in ("accounts", "endpoints"):
            state["delivery_health"][bucket].update(fresh[bucket])
        self.assertEqual(pair(state), ("Antigravity", "Codex"))

    def _source_branch(self, harness):
        source = harness.root.parent / "source"
        git = fixtures.LostLeaseWorkspaceRecoveryTests._git
        git(source, "init", "-b", "dev")
        git(source, "config", "user.name", "Test")
        git(source, "config", "user.email", "test@example.com")
        git(source, "init", "--bare", "../remote.git")
        git(source, "remote", "add", "origin", "../remote.git")
        git(source, "commit", "--allow-empty", "-m", "base")
        git(source, "push", "origin", "dev")
        git(source, "checkout", "-b", "task/TASK-1")

        def push(owner, reviewer):
            (source / "source.txt").write_text(owner)
            git(source, "add", "source.txt")
            git(source, "commit", "-m", "source", "-m",
                f"LLM-Agent: {owner}\nTask-ID: TASK-1\nReviewer: {reviewer}")
            git(source, "push", "origin", "HEAD")
            binding = fixtures.review_admission_binding(head_sha=git(source, "rev-parse", "HEAD"))
            binding["base_sha"] = git(source, "rev-parse", "origin/dev")
            return binding

        return source, push

    def _refresh_dev(self, binding, *, extra_change=False, conflict_trailers=None):
        git = fixtures.LostLeaseWorkspaceRecoveryTests._git
        source = self.source
        git(source, "checkout", "dev")
        path = "source.txt" if conflict_trailers is not None else "upstream"
        (source / path).write_text("from dev")
        git(source, "add", path)
        git(source, "commit", "-m", "advance dev")
        git(source, "push", "origin", "dev")
        git(source, "checkout", "task/TASK-1")
        if conflict_trailers is None:
            git(source, "merge", "--no-ff", "--no-commit", "dev")
        else:
            with self.assertRaises(subprocess.CalledProcessError):
                git(source, "merge", "--no-ff", "--no-commit", "dev")
            self.assertEqual(git(source, "diff", "--name-only", "--diff-filter=U"), path)
            (source / path).write_text("resolved against dev")
            git(source, "add", path)
        if extra_change:
            # Even reverting a cleanly merged file to one parent's version
            # is a source change, invisible to a combined diff.
            git(source, "rm", "-f", "upstream")
        git(source, "commit", "-m", "Merge dev", "-m", conflict_trailers or "")
        git(source, "push", "origin", "HEAD")
        binding.update(base_sha=git(source, "rev-parse", "origin/dev"),
                       head_sha=git(source, "rev-parse", "HEAD"))

    def test_reviewer_only_after_dev_refresh(self):
        self._assert_reviewer_replaced_after_refresh("Codex")

    def test_reviewer_only_after_trailered_conflict_resolution(self):
        # Codex authored only the resolution. Skipping the merge would
        # also lose the owner from the frozen head's author set.
        self._assert_reviewer_replaced_after_refresh(
            "Claude2", "LLM-Agent: Codex\nTask-ID: TASK-1\nReviewer: Antigravity2")

    def _assert_reviewer_replaced_after_refresh(self, first_author, conflict_trailers=None):
        harness, state, task = self._lost_owner_replay()
        binding = self.push(first_author, "Antigravity2")
        self._refresh_dev(binding, conflict_trailers=conflict_trailers)
        task.update(owner="Codex", reviewer="Antigravity2", generation=2, status="review",
                    delivery_binding=binding)
        supervisor.write_status(self.config, {"tasks": [task]}, source="test-review-refresh")
        self.config["worker_reassignment"]["reviewer_fallbacks"] = {"Antigravity2": ["Antigravity"]}
        fresh = self.healthy(("antigravity",))["delivery_health"]
        for bucket in ("accounts", "endpoints"):
            state["delivery_health"][bucket].update(fresh[bucket])
        with mock.patch.object(supervisor, "sync_status_pipeline", side_effect=harness._drain_status_outbox):
            self.assertTrue(supervisor.reconcile_unavailable_assignments(self.config, state))
        latest = supervisor.load_status(self.config)["tasks"][0]
        self.assertEqual((latest["owner"], latest["reviewer"]), ("Codex", "Antigravity"))
        self.assertEqual(latest["delivery_binding"], binding)
        self.assertEqual(supervisor._task_source_authors(self.config, latest, binding),
                         {first_author, "Codex"})

    def test_conflict_resolution_with_mismatched_task_is_rejected(self):
        _, _, task = self._lost_owner_replay()
        binding = self.push("Claude2", "Codex")
        self._refresh_dev(binding, conflict_trailers="LLM-Agent: Codex\nTask-ID: OTHER")
        self.assertIsNone(supervisor._task_source_authors(self.config, task, binding))

    def test_lost_owner_excludes_pushed_authors(self):
        _, state, task = self._lost_owner_replay()
        receipt = {"status": "pending", "recovery_role": "owner",
                   "reason_kind": "worker_process_missing", "worker": {"agent": "Claude2"}}
        first = self.push("Claude", "Codex")
        self.push("Claude2", "Codex")
        self.config["worker_reassignment"]["reviewer_fallbacks"] = {"Codex": ["Claude2", "Claude"]}
        self.assertIsNone(supervisor.worker_recovery_assignment_pair(
            self.config, state, {"tasks": [task]}, task, receipt))
        # The local branch may lag behind the pushed partial head.
        git = fixtures.LostLeaseWorkspaceRecoveryTests._git
        git(self.source, "checkout", "dev")
        git(self.source, "branch", "-f", "task/TASK-1", first["head_sha"])
        self.assertIsNone(supervisor.worker_recovery_assignment_pair(
            self.config, state, {"tasks": [task]}, task, receipt))
        self.config["worker_reassignment"]["reviewer_fallbacks"]["Codex"].append("Antigravity")
        self.assertEqual(supervisor.worker_recovery_assignment_pair(
            self.config, state, {"tasks": [task]}, task, receipt), ("Codex", "Antigravity"))

    def _push_recovery_head(self):
        # Claude2 wrote the source and Codex can take over. Keep deferred
        # review in a third family even on dev builds excluding only exact authors.
        self.config["worker_reassignment"]["reviewer_fallbacks"] = {
            "Codex": ["Antigravity", "Antigravity2"],
        }
        return self.push("Claude2", "Codex")

    def _reopened_owner_replay(self, previous=None, *, refresh=False, extra_change=False):
        harness, state, task = self._lost_owner_replay()
        state["workers"].clear()
        source, push = self.source, self.push
        if previous:
            push(previous, "Codex")
        original = self._push_recovery_head()
        if refresh:
            self._refresh_dev(original, extra_change=extra_change)
        task.update(status="review", generation=3, delivery_binding=original,
                    worker_recovery={"receipt_id": "old", "status": "materialized",
                                     "replacement_generation": 3})
        status = {"tasks": [task], "blockers": [], "handoffs": []}
        bridge = {key: original[key] for key in ("pr", "head_sha", "head_branch", "base")}
        bridge.update(actor="Codex", decision="reopen", mode="pull_request_review",
                      github_review_id=123, repository=supervisor.repository_slug(self.config, "pantheon"))
        with (
            mock.patch.object(ai_status, "append_log"),
            mock.patch.object(ai_status, "current_actor", return_value="Codex"),
            mock.patch.object(ai_status, "consume_external_mutation_preflight",
                              return_value={"github_review_bridge": bridge}),
        ):
            ai_status.command_reopen(status, ["TASK-1", "Fix rejected source"])
        self.assertEqual(task["review_requeue_intent"]["status"], "pending")
        supervisor.write_status(self.config, status, source="test-reopen")
        audit = []

        def drain(config):
            audit.extend(supervisor.load_status(config)["status_activity_outbox"]["events"])
            return harness._drain_status_outbox(config)

        self.enterContext(mock.patch.object(supervisor, "sync_status_pipeline", side_effect=drain))
        return state, status, source, push, original, audit

    def test_reopened_owner_after_dev_refresh(self):
        state, _, _, _, _, _ = self._reopened_owner_replay(refresh=True)
        self.assertTrue(supervisor.reconcile_unavailable_assignments(self.config, state))
        task = supervisor.load_status(self.config)["tasks"][0]
        self.assertEqual((task["owner"], task["reviewer"]), ("Codex", "Antigravity"))

    def test_reopened_owner_rejects_modified_dev_refresh(self):
        state, status, _, _, _, audit = self._reopened_owner_replay(refresh=True, extra_change=True)
        self.assertFalse(supervisor.reconcile_unavailable_assignments(self.config, state))
        self.assertEqual(supervisor.load_status(self.config), status)
        self.assertEqual(audit, [])

    def test_reopened_owner_requeues_once_and_needs_fresh_review(self):
        state, status, source, push, original, audit = self._reopened_owner_replay()
        self.assertTrue(supervisor.reconcile_unavailable_assignments(self.config, state))
        latest = supervisor.load_status(self.config)
        task = latest["tasks"][0]
        self.assertEqual((task["owner"], task["reviewer"], task["generation"]),
                         ("Codex", "Antigravity", 4))
        self.assertIn("Fix rejected source", task["next"])
        self.assertNotIn("review_requeue_intent", task)
        self.assertEqual(task["worker_recovery"], status["tasks"][0]["worker_recovery"])
        self.assertEqual(latest["handoffs"][0]["status"], "done")
        self.assertEqual([e["type"] for e in audit], ["task_reassigned"])
        self.assertNotIn("review_independence_exception", audit[0])
        self.assertFalse(supervisor.reconcile_unavailable_assignments(self.config, state))
        self.assertEqual(supervisor.queue_events(state), [])
        for _ in range(2):
            plan = supervisor.build_dispatch_plan(
                self.config, state, latest, supervisor.queue_events(state), live_total=0)
            supervisor.reserve_dispatch_plan(self.config, state, plan)
            state = json.loads(json.dumps(state))
        (event,) = supervisor.queue_events(state)
        self.assertEqual((event["target_agent"], event["task_generation"], event["reason"]),
                         ("codex", 4, supervisor.REASON_OWNED_IN_PROGRESS))
        self.assertNotIn("review_requeue_intent_id", event)
        old = status["tasks"][0]
        stale = supervisor.build_dispatch_event(
            old, old["owner"], supervisor.REASON_OWNED_IN_PROGRESS, {old["id"]: old})
        self.assertIn("generation changed", supervisor.stale_dispatch_skip_message(
            self.config, stale, {task["id"]: task}))
        state["queue"]["events"][event["event_id"]]["status"] = "completed"
        self._verify_changed_head_review(state, latest, source, push, original, audit)

    def test_reopened_owner_requires_current_unapproved_rejection(self):
        state, status, _, _, _, audit = self._reopened_owner_replay()
        task = status["tasks"][0]
        intent = task["review_requeue_intent"]
        bridge = task["github_review_bridge"]
        cases = [
            {"review_requeue_intent": None}, {"status": "review_approved"},
            {"delivery_binding": bridge}, {"review_binding": bridge},
            {"operator_acceptance": bridge}, {"review_decision_intent": {"nonce": "busy"}},
            {"github_review_bridge": None}, {"waiting_for": "Human/Ops"},
            {"owner": "Human/Ops"}, {"reviewer": "Human/Ops"},
            {"depends_on": ["UNFINISHED"]}, {"execution_resources": ["pantheon-dev"]},
            {"acceptance": ["Claude2 must own this change"]},
            {"completion_tracks": {"hosted": {"status": "pending"}}},
            {"worker_recovery": {"status": "pending", "fence_generation": 3}},
            {"worker_recovery": {"status": "reassigned", "replacement_generation": 3}},
        ]
        for changes in ({"task_generation": 2}, {"task_id": "OTHER"}, {"owner": "Claude"},
                        {"reviewer": "Claude"}, {"reopened_by": "Claude2"},
                        {"reopened_by": "Human/Ops"}, {"intent_id": "review-requeue-invalid"},
                        {"status": "materialized", "event_key": "old",
                         "queue_event_id": "old", "materialized_at": intent["reopened_at"]}):
            cases.append({"review_requeue_intent": {**intent, **changes}})
        for changes in ({"decision": "approve"}, {"actor": "Claude"}, {"head_sha": "f" * 40},
                        {"head_branch": "task/OTHER"}, {"repository": "other/repository"},
                        {"mode": "operator_exact_head"}, {"github_review_id": None}):
            cases.append({"github_review_bridge": {**bridge, **changes}})
        for changes in cases:
            with self.subTest(changes=changes):
                seeded = {**status, "tasks": [{**task, **changes}]}
                supervisor.write_status(self.config, seeded, source="test-reopen-negative")
                self.assertFalse(supervisor.reconcile_unavailable_assignments(self.config, state))
                self.assertEqual(supervisor.load_status(self.config), seeded)
        self.assertEqual(audit, [])

    def test_reopened_owner_holds_dispatch_and_policy_fences(self):
        state, status, _, _, _, audit = self._reopened_owner_replay()
        task = status["tasks"][0]

        def held(snapshot=state):
            self.assertFalse(supervisor.reconcile_unavailable_assignments(self.config, snapshot))
            self.assertEqual(audit, [])

        for key in ("handoffs", "blockers"):
            extra = {"task_id": task["id"], "status": "pending", "from": "Human/Ops"}
            supervisor.write_status(self.config, {**status, key: status[key] + [extra]},
                                    source="test-extra-hold")
            held()
        supervisor.write_status(self.config, status, source="test-clear-hold")
        live = copy.deepcopy(state)
        live["workers"]["active"] = {"task_id": task["id"], "agent_id": "claude2", "status": "running"}
        held(live)
        queued = copy.deepcopy(state)
        event = supervisor.build_dispatch_event(
            task, "Claude2", supervisor.REASON_OWNED_IN_PROGRESS, {task["id"]: task})
        event.update(event_id="current", event_key=event["key"], target_agent="claude2",
                     target_display_name="Claude2")
        fixtures.with_queue_intents(queued, event)
        held(queued)
        unavailable = copy.deepcopy(state)
        self.fail_quota(unavailable, supervisor.delivery_lane_for_agent(self.config, "codex"))
        held(unavailable)
        policy = self.config["worker_reassignment"]
        with mock.patch.dict(policy, owner_fallbacks={"Claude2": ["Claude"]}):
            held()
        with mock.patch.dict(policy, reviewer_fallbacks={"Codex": ["Claude2", "Codex2", "Unknown"]}):
            held()
        account = supervisor.agent_account_id(self.config, "codex")
        with mock.patch.dict(self.config["ready_dispatcher"]["max_concurrent_per_account"], {account: 0}):
            held()

    def test_reopened_owner_ready_pair_wins(self):
        state, _, _, _, _, _ = self._reopened_owner_replay()
        fresh = self.healthy(("antigravity",))["delivery_health"]
        for bucket in ("accounts", "endpoints"):
            state["delivery_health"][bucket].update(fresh[bucket])
        self.assertTrue(supervisor.reconcile_unavailable_assignments(self.config, state))
        task = supervisor.load_status(self.config)["tasks"][0]
        self.assertEqual((task["owner"], task["reviewer"]), ("Antigravity", "Codex"))

    def test_reopened_owner_prefers_ready_independent_reviewer(self):
        state, status, _, _, original, _ = self._reopened_owner_replay(previous="Claude")
        self.assertEqual(supervisor._task_source_authors(self.config, status["tasks"][0], original),
                         {"Claude", "Claude2"})
        policy = self.config["worker_reassignment"]
        policy["owner_fallbacks"] = {"Claude2": ["Codex"]}
        policy["reviewer_fallbacks"] = {"Codex": ["Claude", "Antigravity2", "Antigravity"]}
        # Claude is ready but authored the earlier commit. Antigravity2
        # is independent but still exhausted. Only Antigravity is both.
        fresh = self.healthy(("claude", "antigravity"))["delivery_health"]
        for bucket in ("accounts", "endpoints"):
            state["delivery_health"][bucket].update(fresh[bucket])
        self.assertTrue(supervisor.reconcile_unavailable_assignments(self.config, state))
        task = supervisor.load_status(self.config)["tasks"][0]
        self.assertEqual((task["owner"], task["reviewer"]), ("Codex", "Antigravity"))

    def test_reopened_owner_excludes_unknown_history(self):
        state, status, source, _, _, audit = self._reopened_owner_replay()
        task = status["tasks"][0]
        git = fixtures.LostLeaseWorkspaceRecoveryTests._git
        git(source, "commit", "--allow-empty", "-m", "unattributed")
        task["github_review_bridge"]["head_sha"] = git(source, "rev-parse", "HEAD")
        supervisor.write_status(self.config, status, source="test-unknown-history")
        self.assertFalse(supervisor.reconcile_unavailable_assignments(self.config, state))
        self.assertEqual(audit, [])

    def test_reopened_owner_prior_author_cannot_review(self):
        state, status, _, _, _, audit = self._reopened_owner_replay(previous="Claude")
        with mock.patch.dict(
            self.config["worker_reassignment"],
            reviewer_fallbacks={"Codex": ["Claude", "Claude2"], "Codex2": ["Claude", "Claude2"]},
        ):
            self.assertFalse(supervisor.reconcile_unavailable_assignments(self.config, state))
            self.assertEqual(audit, [])
            self.assertEqual(supervisor.load_status(self.config), status)
        # With the real config, both prior authors (Claude, Claude2) remain
        # excluded while non-author Antigravity is chosen as deferred reviewer.
        del self.config["worker_reassignment"]["reviewer_fallbacks"]
        self.assertTrue(supervisor.reconcile_unavailable_assignments(self.config, state))
        task = supervisor.load_status(self.config)["tasks"][0]
        self.assertEqual((task["owner"], task["reviewer"]), ("Codex", "Antigravity"))

    def test_reopened_owner_same_cycle_capacity_and_retry(self):
        state, status, _, _, _, audit = self._reopened_owner_replay()
        second = copy.deepcopy(status["tasks"][0])
        second["id"] = second["review_requeue_intent"]["task_id"] = "TASK-2"
        second["review_requeue_intent"]["intent_id"] = "review-requeue-" + "f" * 64
        second["github_review_bridge"]["head_branch"] = "task/TASK-2"
        status["tasks"].append(second)
        status["handoffs"].append({**status["handoffs"][0], "task_id": "TASK-2"})
        supervisor.write_status(self.config, status, source="test-two-reopens")
        account = supervisor.agent_account_id(self.config, "codex")
        self.config["ready_dispatcher"]["max_concurrent_per_account"][account] = 1
        with mock.patch.object(supervisor, "_task_source_authors", return_value={"Claude2"}):
            self.assertTrue(supervisor.reconcile_unavailable_assignments(self.config, state))
            latest = supervisor.load_status(self.config)
            self.assertEqual(latest["tasks"][1], second)
            plan = supervisor.build_dispatch_plan(self.config, state, latest, [], live_total=0)
            self.assertTrue(supervisor.reserve_dispatch_plan(self.config, state, plan))
            for _ in range(2):
                self.assertFalse(supervisor.reconcile_unavailable_assignments(self.config, state))
            self.assertEqual(supervisor.load_status(self.config), latest)
            self.assertEqual(len(audit), 1)

    def test_reopened_owner_cas_refuses_concurrent_reopen(self):
        state, status, _, _, _, audit = self._reopened_owner_replay()
        persist = supervisor.persist_task_reassignment

        def replace_intent(config, **kwargs):
            status["tasks"][0]["review_requeue_intent"]["intent_id"] = "review-requeue-" + "a" * 64
            supervisor.write_status(config, status, source="test-concurrent-reopen")
            return persist(config, **kwargs)

        with mock.patch.object(supervisor, "persist_task_reassignment", side_effect=replace_intent):
            self.assertFalse(supervisor.reconcile_unavailable_assignments(self.config, state))
        self.assertEqual(supervisor.load_status(self.config), status)
        self.assertEqual(audit, [])

    def test_reopened_owner_prior_author_stays_excluded_at_review(self):
        state, _, _, push, _, audit = self._reopened_owner_replay()
        self.assertTrue(supervisor.reconcile_unavailable_assignments(self.config, state))
        latest = supervisor.load_status(self.config)
        task = latest["tasks"][0]
        self.assertEqual((task["owner"], task["reviewer"]), ("Codex", "Antigravity"))
        task.update(status="review", delivery_binding=push("Codex", "Antigravity"))
        task.pop("github_review_bridge")
        supervisor.write_status(self.config, latest, source="test-new-review")
        self.config["worker_reassignment"]["reviewer_fallbacks"] = {
            "Antigravity": ["Claude2", "Codex2", "Antigravity2"],
        }
        fresh = self.healthy(("claude2",))["delivery_health"]
        for bucket in ("accounts", "endpoints"):
            state["delivery_health"][bucket].update(fresh[bucket])
        self.assertFalse(supervisor.reconcile_unavailable_assignments(self.config, state))
        self.assertEqual(len(audit), 1)
        # Even if every other family is terminal, no exception for the
        # replacement's sibling. A ready independent non-author can take it.
        self.fail_quota(state, supervisor.delivery_lane_for_agent(self.config, "claude2"))
        for lane in ("codex2", "antigravity2"):
            fresh = self.healthy((lane,))["delivery_health"]
            for bucket in ("accounts", "endpoints"):
                state["delivery_health"][bucket].update(fresh[bucket])
            self.assertEqual(supervisor.reconcile_unavailable_assignments(self.config, state),
                             lane == "antigravity2")
        self.assertEqual(supervisor.load_status(self.config)["tasks"][0]["reviewer"], "Antigravity2")

    def test_lost_owner_resumes_once_before_independent_review(self):
        harness, state, task = self._lost_owner_replay()
        worker = harness._worker(agent_id="claude2")
        harness._store_started(state, worker)
        audit = []

        def drain(config):
            audit.extend(supervisor.load_status(config)["status_activity_outbox"]["events"])
            return harness._drain_status_outbox(config)

        source, push = self.source, self.push
        original = self._push_recovery_head()
        self.assertEqual(supervisor.task_branch_incumbent_pair(self.config, task), ("Claude2", "Codex"))
        with mock.patch.object(supervisor, "sync_status_pipeline", side_effect=drain):
            self.assertTrue(supervisor.recover_lost_worker_lease(
                self.config, state, worker, reason_kind="worker_process_missing",
                reason="synthetic terminal quota"))
            latest = supervisor.load_status(self.config)
            receipts = latest[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]
            (receipt_id,) = receipts
            self.assertEqual(receipts[receipt_id]["status"], "reassigned")
            task = latest["tasks"][0]
            self.assertEqual((task["owner"], task["reviewer"], task["generation"]),
                             ("Codex", "Antigravity", 3))
            self.assertFalse(supervisor.worker_matches_current_task_generation(worker, task))
            for _ in range(2):
                supervisor.reconcile_pending_worker_recoveries(self.config, state)
            events = [e for e in supervisor.queue_events(state)
                      if e.get("recovery_receipt_id") == receipt_id]
            self.assertEqual([(e["target_agent"], e["task_generation"]) for e in events],
                             [("codex", 3)])
            self.assertEqual(len(state["workers"]), 3)
            # Restart after launch, before lineage backfill.
            event_id = events[0]["event_id"]
            state["workers"]["replacement"] = {
                "run_id": "replacement", "queue_event_id": event_id, "task_id": "TASK-1",
                "task_generation": 3, "status": "running", "recovery_receipt_id": receipt_id,
            }
            supervisor.reconcile_pending_worker_recoveries(self.config, state)
            latest = supervisor.load_status(self.config)
            self.assertEqual(latest[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][receipt_id]["status"],
                             "materialized")
            state["workers"]["replacement"]["status"] = "completed"
            state["queue"]["events"][event_id]["status"] = "completed"

        (assignment,) = [e for e in audit if e["type"] == "task_reassigned"]
        self.assertNotIn("review_independence_exception", assignment)
        self._verify_changed_head_review(state, latest, source, push, original, audit)

    def _verify_changed_head_review(self, state, latest, source, push, original, audit):
        task = latest["tasks"][0]
        args = ["TASK-1", task["reviewer"], "review the replacement head"]
        # Only the external PR lookup and I/O are simulated. Check real git
        # trailers and the supervisor's generation-bound reassignment event.
        with (
            mock.patch.object(Path, "cwd", return_value=source),
            mock.patch.object(ai_status, "_activity_events_across_sources", return_value=audit),
            mock.patch.object(ai_status, "append_log"),
            mock.patch.object(ai_status, "consume_external_mutation_preflight",
                              return_value={"delivery_binding": original}) as preflight,
            mock.patch.object(ai_status, "current_actor", return_value="Claude2") as actor,
        ):
            with self.assertRaisesRegex(SystemExit, "Only the owner"):
                ai_status.command_handoff(latest, args)
            actor.return_value = "Codex"
            with self.assertRaisesRegex(SystemExit, "Reviewer: Codex"):
                ai_status.command_handoff(latest, args)
            changed = push("Codex", task["reviewer"])
            authors = supervisor._task_source_authors(self.config, task, changed)
            self.assertEqual(authors, {"Claude2", "Codex"})
            self.assertNotIn(supervisor.agent_family(task["reviewer"]),
                             {supervisor.agent_family(author) for author in authors})
            self.assertEqual(supervisor.task_branch_incumbent_pair(self.config, task),
                             ("Codex", task["reviewer"]))
            preflight.return_value = {"delivery_binding": changed}
            with mock.patch.object(ai_status, "_activity_events_across_sources", return_value=[]):
                with self.assertRaisesRegex(SystemExit, "LLM-Agent: Claude2"):
                    ai_status.command_handoff(latest, args)
            ai_status.command_handoff(latest, args)
        self.assertEqual(task["status"], "review")
        self.assertEqual(task["delivery_binding"], changed)
        self.assertNotIn("review_binding", task)
        supervisor.write_status(self.config, latest, source="test-replacement-handoff")

        def plan():
            return supervisor.build_dispatch_plan(
                self.config, state, latest, supervisor.queue_events(state), live_total=sum(
                    worker["status"] == "running" for worker in state["workers"].values()))

        self.assertEqual(plan()["events"], [])
        self.now += timedelta(minutes=6)
        self.assertEqual(plan()["events"], [])
        endpoint = supervisor.delivery_lane_for_agent(self.config, "antigravity").endpoints[0]
        state["delivery_health"] = health.apply_probe(
            state["delivery_health"], endpoint_id=endpoint.endpoint_id, account_id=endpoint.account_id,
            probe={"source": "live", "ready": True}, observed_at=self.now)
        review = plan()
        self.assertEqual([(e["target_agent"], e["reason"]) for e in review["events"]],
                         [("Antigravity", supervisor.REASON_REVIEW_READY)])
        self.assertTrue(supervisor.reserve_dispatch_plan(self.config, state, review))
        self.assertFalse(supervisor.reserve_dispatch_plan(self.config, state, review))
        with (
            mock.patch.object(supervisor, "prepare_worker_workspace", return_value=(True, None)),
            mock.patch.object(supervisor, "check_worker_tree_clean", return_value=(True, None)),
            mock.patch.object(supervisor, "sync_dispatched_task_status"),
            mock.patch.object(supervisor, "start_worker_for_request",
                              return_value=(True, "review-run", {"auto_delivered": True})) as launch,
        ):
            supervisor.process_queue(self.config, state)
            supervisor.process_queue(self.config, state)
        launch.assert_called_once()
        request = launch.call_args.args[2]
        self.assertEqual((request.agent_id, request.reason), ("antigravity", supervisor.REASON_REVIEW_READY))
        self.assertEqual(request.metadata["task"]["delivery_binding"], changed)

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

    def test_codex_reviewer_recovery_reaches_agy_after_existing_fallbacks(self):
        # RC4 WP4.3, 2026-12-13: Claude2 authored; codex1 terminal and Claude
        # exhausted. Test unmodified repo config (no provider/account edits).
        self.config = self.source_config
        supervisor.validate_provider_accounts(self.config)
        policy = self.config["worker_reassignment"]
        self.assertNotIn("reviewer_fallbacks", policy)
        for name in ("Codex", "Codex2"):
            targets = supervisor.reassignment_candidate_order(self.config, None, roots=[name], exclude={name})
            self.assertLessEqual({"Claude", "Claude2", "Antigravity", "Antigravity2"}, set(targets))
        # Existing routing, permissions, and owner fallbacks remain intact.
        # Operator 2026-12-15: Codex2 moved to its own account.
        self.assertNotEqual(
            supervisor.agent_account_id(self.config, "codex"),
            supervisor.agent_account_id(self.config, "codex2"),
        )
        self.assertNotEqual(
            supervisor.agent_account_id(self.config, "antigravity"),
            supervisor.agent_account_id(self.config, "antigravity2"),
        )
        self.assertTrue(self.config["review_gate"]["github_review_bridge_required"])
        self.assertEqual(
            policy["owner_fallbacks"]["Codex"],
            ["Codex2", "Claude", "Claude2", "Antigravity", "Antigravity2", "PiAstra"],
        )
        self.assertEqual(
            policy["owner_fallbacks"]["Codex2"],
            ["Codex", "Claude", "Claude2", "Antigravity", "Antigravity2", "PiAstra"],
        )
        roster = ("codex", "codex2", "claude", "claude2", "antigravity", "antigravity2")

        def state_without(*exhausted, spare=None):
            state = self.healthy(roster)
            # Keep the other Codex account available only where it is the
            # last independent reviewer. The lost incumbent stays terminal.
            for name in ("codex", "codex2", *exhausted):
                if name == spare:
                    continue
                for endpoint in supervisor.delivery_lane_for_agent(self.config, name).endpoints:
                    state["delivery_health"] = health.apply_failure(
                        state["delivery_health"],
                        endpoint_id=endpoint.endpoint_id,
                        account_id=endpoint.account_id,
                        failure_kind="quota_terminal",
                    )
            return state

        for incumbent in ("Codex", "Codex2"):
            for receipt_status in ("pending", "reassigned"):
                with self.subTest(incumbent=incumbent, receipt=receipt_status):
                    task = fixtures.task_fixture(owner="Claude2", reviewer=incumbent, status="review")
                    task["delivery_binding"] = fixtures.review_admission_binding()
                    receipt = {
                        "status": receipt_status,
                        "recovery_role": "reviewer",
                        "reason_kind": "worker_process_missing",
                        "worker": {"agent": incumbent},
                    }

                    def pair(state, config=self.config, role="reviewer", **changes):
                        candidate = {**task, **changes}
                        rec = {**receipt, "recovery_role": role}
                        return supervisor.worker_recovery_assignment_pair(
                            config, state, {"tasks": [candidate]}, candidate, rec
                        )

                    state = state_without("claude")
                    before = copy.deepcopy((task, state))
                    self.assertEqual(pair(state), ("Claude2", "Antigravity"))
                    self.assertTrue((task, state) == before, "Selection must not mutate authority")
                    # Before the fix, Claude (quota) + Claude2 (author) had no eligible pair.
                    previous = copy.deepcopy(self.config)
                    previous["worker_reassignment"].setdefault("reviewer_fallbacks", {}).update(
                        Codex=["Claude", "Claude2"], Codex2=["Claude", "Claude2"]
                    )
                    self.assertIsNone(pair(state, previous))
                    # Prior order wins first for cross-family owners.
                    spare = "Codex2" if incumbent == "Codex" else "Codex"
                    self.assertEqual(pair(state_without(), owner="Antigravity"), ("Antigravity", "Claude"))
                    self.assertEqual(pair(state_without("claude"), owner="Antigravity"), ("Antigravity", "Claude2"))
                    self.assertEqual(
                        pair(state_without("claude", "claude2", spare=spare.lower()), owner="Antigravity"),
                        ("Antigravity", spare),
                    )
                    # For a Claude2-authored task, cross-family AGY beats same-family Claude.
                    self.assertEqual(pair(state_without()), ("Claude2", "Antigravity"))
                    self.assertEqual(pair(state_without("claude", "antigravity")), ("Claude2", "Antigravity2"))
                    self.assertEqual(
                        pair(state_without("antigravity", "antigravity2", spare=spare.lower())),
                        ("Claude2", spare),
                    )
                    # Exhausted candidates stay excluded; Claude2 never self-reviews.
                    self.assertIsNone(pair(state_without("claude", "antigravity", "antigravity2")))
                    # Zero-capacity or saturated AGY accounts stay excluded.
                    limits = self.config["ready_dispatcher"]["max_concurrent_per_account"]
                    closed = {
                        supervisor.agent_account_id(self.config, name): 0
                        for name in ("antigravity", "antigravity2")
                    }
                    with mock.patch.dict(limits, closed):
                        self.assertIsNone(pair(state))
                    busy_agy1 = copy.deepcopy(state)
                    agy1_lane = supervisor.delivery_lane_for_agent(self.config, "antigravity")
                    agy1_cap = limits[agy1_lane.endpoints[0].account_id]
                    for i in range(agy1_cap):
                        busy_agy1["workers"][f"agy1-{i}"] = {
                            "provider": agy1_lane.endpoints[0].provider_id,
                            "agent_id": "antigravity",
                            "task_id": f"BUSY-AGY1-{i}",
                            "status": "running",
                        }
                    self.assertEqual(pair(busy_agy1), ("Claude2", "Antigravity2"))
                    busy_both = copy.deepcopy(busy_agy1)
                    agy2_lane = supervisor.delivery_lane_for_agent(self.config, "antigravity2")
                    agy2_cap = limits[agy2_lane.endpoints[0].account_id]
                    for i in range(agy2_cap):
                        busy_both["workers"][f"agy2-{i}"] = {
                            "provider": agy2_lane.endpoints[0].provider_id,
                            "agent_id": "antigravity2",
                            "task_id": f"BUSY-AGY2-{i}",
                            "status": "running",
                        }
                    self.assertIsNone(pair(busy_both))
                    # An approved pair stays frozen when the original owner is unavailable.
                    for role in ("reviewer", "owner"):
                        self.assertIsNone(
                            pair(
                                state,
                                role=role,
                                owner=incumbent,
                                reviewer="Claude2",
                                status="review_approved",
                            )
                        )

    def test_codex_reviewer_pending_and_reassigned_receipt_replay_preserves_binding(self):
        harness, state, task = self._lost_owner_replay()
        state["workers"].clear()
        binding = self.push("Claude2", "Codex")
        drain = harness._drain_status_outbox

        def exhaust_lanes(snapshot, *names):
            for name in names:
                for endpoint in supervisor.delivery_lane_for_agent(self.config, name).endpoints:
                    snapshot["delivery_health"] = health.apply_failure(
                        snapshot["delivery_health"],
                        endpoint_id=endpoint.endpoint_id,
                        account_id=endpoint.account_id,
                        failure_kind="quota_terminal",
                    )

        # Subtest A: pending reviewer receipt (mirrors RC3-ALPHA-REPLICATION-TICK-MEMORY-20261212).
        with self.subTest(case="pending_reviewer_receipt"):
            pending_task = copy.deepcopy(task)
            pending_task.update(
                owner="Claude2",
                reviewer="Codex",
                status="review",
                generation=1,
                delivery_binding=binding,
            )
            supervisor.write_status(
                self.config, {"tasks": [pending_task], "blockers": [], "handoffs": []},
                source="test-pending-reviewer-seed",
            )
            pending_state = self.healthy(("codex", "codex2", "claude", "claude2", "antigravity", "antigravity2"))
            worker = harness._worker(agent_id="codex", generation=1, task_id="TASK-1")
            worker["request_snapshot"]["reason"] = supervisor.REASON_REVIEW_READY
            harness._store_started(pending_state, worker)
            exhaust_lanes(pending_state, "codex", "codex2", "claude", "antigravity", "antigravity2")
            with mock.patch.object(supervisor, "sync_status_pipeline", side_effect=drain):
                self.assertTrue(
                    supervisor.recover_lost_worker_lease(
                        self.config,
                        pending_state,
                        worker,
                        reason_kind="worker_process_missing",
                        reason="synthetic codex1 terminal quota",
                    )
                )
                held = supervisor.load_status(self.config)
                held_task = held["tasks"][0]
                self.assertEqual(held_task["reviewer"], "Codex")
                receipts = held[supervisor.WORKER_RECOVERY_RECEIPTS_KEY]
                (receipt_id,) = receipts
                self.assertEqual(receipts[receipt_id]["status"], "pending")
                self.assertEqual(receipts[receipt_id]["recovery_role"], "reviewer")

                # Restore live health on Antigravity only and replay twice for idempotency.
                refreshed = self.healthy(("antigravity",))["delivery_health"]
                for bucket in ("accounts", "endpoints"):
                    pending_state["delivery_health"][bucket].update(refreshed[bucket])
                for _ in range(2):
                    supervisor.reconcile_pending_worker_recoveries(self.config, pending_state)

                latest = supervisor.load_status(self.config)
                latest_task = latest["tasks"][0]
                self.assertEqual((latest_task["owner"], latest_task["reviewer"]), ("Claude2", "Antigravity"))
                self.assertEqual(latest_task["status"], "review")
                self.assertEqual(latest_task["delivery_binding"], binding)
                self.assertEqual(latest[supervisor.WORKER_RECOVERY_RECEIPTS_KEY][receipt_id]["status"], "reassigned")
                events = [
                    e for e in supervisor.queue_events(pending_state)
                    if e.get("recovery_receipt_id") == receipt_id
                ]
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["target_agent"], "antigravity")

        # Subtest B: reassigned reviewer receipt with pending unmaterialized intent
        # (mirrors PAPER-FACTS-WITHOUT-RECOMPUTE-R2-20261213).
        with self.subTest(case="reassigned_reviewer_pending_intent"):
            receipt_id = "lost-lease-reassigned-codex2"
            reassigned_task = copy.deepcopy(task)
            reassigned_task.update(
                owner="Claude2",
                reviewer="Codex2",
                status="review",
                generation=2,
                delivery_binding=binding,
                worker_recovery={
                    "receipt_id": receipt_id,
                    "status": "reassigned",
                    "recovery_role": "reviewer",
                    "task_generation": 1,
                    "fence_generation": 1,
                    "replacement_generation": 2,
                },
            )
            receipt = {
                "receipt_id": receipt_id,
                "task_id": "TASK-1",
                "task_generation": 1,
                "fence_generation": 1,
                "recovery_role": "reviewer",
                "reason_kind": "worker_process_missing",
                "reason": "synthetic codex1 terminal quota",
                "status": "reassigned",
                "worker": {"agent": "Codex", "run_id": "run-lost-codex"},
                "previous": {"owner": "Claude2", "reviewer": "Codex"},
                "replacement": {
                    "owner": "Claude2",
                    "reviewer": "Codex2",
                    "agent": "Codex2",
                    "task_generation": 2,
                },
                "detected_at": self.now.isoformat().replace("+00:00", "Z"),
            }
            seeded = {
                "tasks": [reassigned_task],
                "blockers": [],
                "handoffs": [],
                supervisor.WORKER_RECOVERY_RECEIPTS_KEY: {receipt_id: receipt},
            }
            supervisor.write_status(self.config, seeded, source="test-reassigned-reviewer-seed")
            reassigned_state = self.healthy(("codex", "codex2", "claude", "claude2", "antigravity", "antigravity2"))
            with mock.patch.object(supervisor, "sync_status_pipeline", side_effect=drain):
                self.assertTrue(
                    supervisor.reserve_worker_recovery_replacement(
                        self.config, reassigned_state, seeded, reassigned_task, receipt
                    )
                )
                old_events = [
                    (eid, rec) for eid, rec in reassigned_state["queue"]["events"].items()
                    if (rec.get("intent") or {}).get("recovery_receipt_id") == receipt_id
                ]
                self.assertEqual(len(old_events), 1)
                old_eid, old_rec = old_events[0]
                self.assertEqual(old_rec["status"], "queued")

                # Codex and Codex2 (codex1 + lupinchen) and Claude hit terminal quota; Antigravity stays healthy.
                exhaust_lanes(reassigned_state, "codex", "codex2", "claude")
                for _ in range(2):
                    supervisor.reconcile_pending_worker_recoveries(self.config, reassigned_state)

                latest = supervisor.load_status(self.config)
                latest_task = latest["tasks"][0]
                self.assertEqual((latest_task["owner"], latest_task["reviewer"]), ("Claude2", "Antigravity"))
                self.assertEqual(latest_task["generation"], 3)
                self.assertEqual(latest_task["status"], "review")
                self.assertEqual(latest_task["delivery_binding"], binding)
                self.assertEqual(reassigned_state["queue"]["events"][old_eid]["status"], "completed")
                self.assertEqual(
                    reassigned_state["queue"]["events"][old_eid]["skip_reason"],
                    "worker_recovery_replacement_superseded",
                )
                active_events = [
                    e for e in supervisor.queue_events(reassigned_state)
                    if e.get("recovery_receipt_id") == receipt_id
                    and reassigned_state["queue"]["events"][e["event_id"]]["status"] != "completed"
                ]
                self.assertEqual(
                    [(e["target_agent"], e["task_generation"]) for e in active_events],
                    [("antigravity", 3)],
                )


if __name__ == "__main__":
    unittest.main()
