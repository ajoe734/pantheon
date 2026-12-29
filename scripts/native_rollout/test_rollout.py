import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, Mock

_ROLLOUT_DIR = str(Path(__file__).resolve().parent)
if _ROLLOUT_DIR not in sys.path:
    sys.path.insert(0, _ROLLOUT_DIR)
import rollout as r


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class TestRollout(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name).resolve()
        for name, value in {
            "DEPLOY": self.tmp / "deploy",
            "STAGE": self.tmp / "dev-root", "STATE": self.tmp,
            "PAUSES": (self.tmp / "pause", self.tmp / "shared-pause"),
        }.items():
            self.bind(name, value)
        self.old, self.sha, self.head = "1"*40, "2"*40, "3"*40
        self.sha2 = "4"*40
        self.sha3 = "5"*40
        self._orig_read_bytes = Path.read_bytes
        self.real_incumbent = "20384e23e70d90747afb9a7cb351c645cc1e733a"
        self.real_candidate = "4f58d647195ea3a9600c9cb9aeebfd0cf9870fe8"
        self.task = "DISPATCH-T"
        self.review = dict(pr=7, head_branch="task/" + self.task, base="dev", head_sha=self.head)
        self.fact = dict(status="done", terminal_outcome="completed", generation=1)
        self.board = dict(tasks=[], terminal_facts={self.task: self.fact.copy()})
        self.archive = dict(task_id=self.task, terminal_status="done", terminal_outcome="completed",
                            task=dict(self.fact, id=self.task, owner="A", reviewer="B",
                                      artifacts=[".orchestrator/supervisor.py", "docs/deployment/evidence/T/evidence.json"],
                                      integration_receipt=dict(task_generation=1,
                                          source="canonical_auto_integrator", result="landed",
                                          repository=r.REPO, target_branch="dev",
                                          merge_commit_sha=self.sha, head_sha=self.head, pr=7),
                                      github_review_bridge=dict(self.review, decision="approve",
                                          actor="B", mode="pull_request_review", github_review_id=3,
                                          repository=r.REPO, review_proof_ref="refs/tags/pantheon-review/approve/"+self.head),
                                      delivery_binding=dict(self.review, required_merge_method="MERGE",
                                          evidence_manifest=dict(path="docs/deployment/evidence/T/evidence.json",
                                                                 blob_sha="9"*40)),
                                      review_binding=self.review.copy()))
        self.snapshot = dict(number=7, state="MERGED", mergedAt="2026-12-14", baseRefName="dev",
                             headRefName="task/"+self.task, headRefOid=self.head,
                             mergeCommit={"oid": self.sha}, labels=[],
                             statusCheckRollup=[dict(context=r.REVIEW, state="SUCCESS"),
                                                dict(name="CI", conclusion="SUCCESS")])
        self.policy = dict(contexts=[r.REVIEW, "CI"], checks=[])

    def bind(self, key, value):
        obj = patch.object(r, key, value)
        obj.start()
        self.addCleanup(obj.stop)

    def _runtime_id(self, sha):
        return {"command_root": str(r.DEPLOY / "command-runtimes" / sha), "source_sha": sha}

    def _terminal_promotion(self, admitted_sha, *, phase="ready", incumbent_sha=None, candidate_sha=None, receipts=None):
        incumbent = incumbent_sha or admitted_sha
        candidate = candidate_sha or admitted_sha
        return {
            "schema_version": 1,
            "epoch": "test-epoch",
            "phase": phase,
            "incumbent": self._runtime_id(incumbent),
            "candidate": self._runtime_id(candidate),
            "admitted_runtime": self._runtime_id(admitted_sha),
            "receipts": {} if receipts is None else receipts,
        }

    def _setup_healthy_env(self, active_sha, promotion, *, pid=424242, health_runtime=None,
                           lifecycle="running", heartbeat_delta=0, last_loop_error=None,
                           health_ok=True, projection_ok=True, caught_up=True,
                           watchdog_active=True, watchdog_bound=True, cron_bound=True):
        home = self.tmp / "home"
        deploy = r.DEPLOY
        stage = r.STAGE
        root = deploy / "coordination-root"
        active = deploy / "command-runtimes" / active_sha
        python = deploy / "runtime/supervisor-python" / active_sha / "bin/python3"
        live = deploy / "runtime/live-supervisor-mainroot-config.json"
        runtime_path = root / ".orchestrator/worker-runtime/state.json"
        board = root / "ai-status.json"
        ep = home / "code/execute-plans"
        authority = deploy / "runtime/supervisor-authority-public.env"
        for d in (stage, stage / ".git", root / ".orchestrator/worker-runtime", active,
                  python.parent, live.parent, ep):
            d.mkdir(parents=True, exist_ok=True)
        authority.write_text("KEY=VAL\n")
        authority.chmod(0o600)
        cmd = [str(python), str(active / ".orchestrator/supervisor.py"), "--config", str(live)]
        cfg = {
            "paths": {"state_file": str(runtime_path), "status_file": str(board)},
            "coordination": {"repositories": {
                "pantheon": {"local_path": str(stage)},
                "execute_plans": {"local_path": str(ep)},
            }},
            "watchdog": {"supervisor_command": cmd},
            "supervisor": {"heartbeat_warn_after_seconds": 300},
        }
        live.write_text(json.dumps(cfg))
        board.write_text(json.dumps({"tasks": [], "terminal_facts": {}}))
        (root / ".orchestrator/supervisor.pid").write_text(f"{pid}\n")
        stamp = _iso(datetime.now(timezone.utc) - timedelta(seconds=heartbeat_delta))
        runtime_payload = {
            "promotion": promotion,
            "watchdog": {},
            "host_storage": {"low": False},
            "workers": {},
            "supervisor": {
                "pid": pid,
                "lifecycle": lifecycle,
                "last_loop_error": last_loop_error,
                "last_heartbeat_at": stamp,
                "last_successful_loop_at": stamp,
                "command_runtime_health": {
                    "healthy": health_ok,
                    "checked_at": stamp,
                    "runtime": self._runtime_id(active_sha) if health_runtime is None else health_runtime,
                },
                "task_state_projection": {
                    "mode": "authoritative",
                    "ok": projection_ok,
                    "caught_up": caught_up,
                    "last_success_at": stamp,
                },
            },
        }
        runtime_path.write_text(json.dumps(runtime_payload))
        for key, value in {
            "HOME": home, "ROOT": root, "LIVE": live,
            "RUNTIME": runtime_path, "BOARD": board, "AUTHORITY": authority,
        }.items():
            self.bind(key, value)
        orig_read_bytes = self._orig_read_bytes

        def fake_read_bytes(path_obj):
            if str(path_obj) == f"/proc/{pid}/cmdline":
                return ("\0".join(cmd) + "\0").encode()
            return orig_read_bytes(path_obj)

        def fake_invoke(*args, **kw):
            if args == ("systemctl", "--user", "is-active", r.TIMER):
                return "active"
            if args == ("systemctl", "--user", "is-active", "pantheon-supervisor-watchdog.timer"):
                return "active" if watchdog_active else "inactive"
            if args[:3] == ("systemctl", "--user", "show"):
                return f"ExecStart={active}/scripts/run-supervisor-watchdog.sh" if watchdog_bound else "ExecStart=/wrong"
            if args == ("crontab", "-l"):
                return f"* * * * * {active}/scripts/run-auto-integrator.sh" if cron_bound else "* * * * * /wrong"
            raise AssertionError(f"unexpected invoke {args}")

        if getattr(self, "_proc_patch", None) is not None:
            self._proc_patch.stop()
        self._proc_patch = patch.object(Path, "read_bytes", fake_read_bytes)
        self._proc_patch.start()
        self.addCleanup(lambda: self._proc_patch.stop() if getattr(self, "_proc_patch", None) is not None else None)
        self.bind("git", Mock(side_effect=lambda *args, **kw: active_sha if args[0] == "rev-parse" else ""))
        self.bind("invoke", Mock(side_effect=fake_invoke))
        return active, runtime_path, runtime_payload, cmd

    def _busy_status(self, **delta):
        status = dict(
            promotion=self._terminal_promotion(self.old),
            watchdog={},
            host_storage={"low": False},
            workers={"w-1": {"status": "running"}},
            supervisor={
                "command_runtime_health": {
                    "healthy": True,
                    "runtime": self._runtime_id(self.old),
                },
            },
        )
        status.update(delta)
        return status

    def _rebind_branch(self, branch):
        self.archive["task"]["review_binding"]["head_branch"] = branch
        self.archive["task"]["delivery_binding"]["head_branch"] = branch
        self.archive["task"]["github_review_bridge"]["head_branch"] = branch
        self.snapshot["headRefName"] = branch

    def archived(self, head_branch=None):
        return r.archived(self.task, self.sha, 7, self.head, self.archive, self.board, head_branch=head_branch)

    def ci(self, head_branch=None):
        return r.checks(7, self.task, self.sha, self.head, self.snapshot, self.policy, head_branch=head_branch)

    def test_independent_merged(self):
        self.assertEqual(self.archived()["reviewer"], "B")
        self.assertEqual(self.ci(), 2)

    def test_revoked_or_wrong_actor(self):
        t = self.archive["task"]
        for record, key, value in [
            (t, "reviewer", "A"), (t, "waiting_for", "Human/Ops"),
            (t, "operator_acceptance", {"mode": "operator_exact_head"}),
            (t["github_review_bridge"], "decision", "reopen"),
            (t["github_review_bridge"], "actor", "A"),
            (t["integration_receipt"], "task_generation", 2),
            (t["integration_receipt"], "merge_commit_sha", self.old),
            (t["review_binding"], "head_sha", self.old),
            (self.board["terminal_facts"][self.task], "terminal_outcome", "superseded"),
            (self.board, "tasks", [{"id": self.task}]),
            (self.board, "blockers", [{"task_id": self.task, "status": "open"}]),
        ]:
            with self.subTest(key=key), patch.dict(record, {key: value}), self.assertRaises(r.Hold):
                self.archived()

    def test_no_ci_shortcuts(self):
        for delta in [
            dict(state="OPEN"), dict(baseRefName="master"), dict(headRefOid=self.old),
            dict(labels=[{"name": "delivery:tooling"}]),
            dict(statusCheckRollup=[dict(name="CI", conclusion="SUCCESS")]),
            dict(statusCheckRollup=[dict(context=r.REVIEW, state="FAILURE")]),
            dict(statusCheckRollup=[dict(context=r.REVIEW, state="SUCCESS"), dict(name="CI", conclusion="SKIPPED")]),
            dict(statusCheckRollup=[dict(context=r.REVIEW, state="SUCCESS"), dict(name="CI", status="QUEUED")]),
        ]:
            with self.subTest(delta=delta), patch.dict(self.snapshot, delta), self.assertRaises(r.Hold):
                self.ci()

    def test_idle_only(self):
        status = dict(promotion=self._terminal_promotion(self.old), watchdog={}, host_storage={"low": False}, workers={})
        r.guards(status)
        for delta in [
            dict(promotion={"phase": "draining"}), dict(host_storage={"low": True}),
            dict(workers={"w": {"status": "running"}}), dict(workers={"w": {"status": "retry_backoff"}}),
            dict(watchdog={"safe_mode_until": "2999-01-01T00:00:00Z"}),
        ]:
            with self.subTest(delta=delta), self.assertRaises(r.Hold):
                r.guards(dict(status, **delta))
        r.PAUSES[1].touch()
        with self.assertRaises(r.Hold):
            r.guards(status)

    def test_bounded_wait_relieves_starvation_and_preserves_start_across_targets(self):
        t0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        busy = self._busy_status()
        with patch.object(r.time, "time", return_value=t0.timestamp()), \
             patch.object(r, "now", return_value=_iso(t0)):
            with self.assertRaisesRegex(r.Hold, r"0s/900s, 1 active"):
                r.guards(busy, self.old, self.sha, record_wait=True)
        wait_file = self.tmp / "wait.json"
        first = json.loads(wait_file.read_text())
        expected_keys = {"at", "from", "first_candidate", "target", "started_at", "limit_seconds"}
        self.assertEqual(set(first.keys()), expected_keys)
        self.assertEqual(first["from"], self.old)
        self.assertEqual(first["first_candidate"], self.sha)
        self.assertEqual(first["target"], self.sha)
        self.assertEqual(first["started_at"], _iso(t0))

        # Advancing candidate target preserves original started_at.
        with patch.object(r.time, "time", return_value=(t0 + timedelta(seconds=300)).timestamp()):
            with self.assertRaisesRegex(r.Hold, r"300s/900s, 1 active"):
                r.guards(busy, self.old, self.sha2, record_wait=True)
        updated = json.loads(wait_file.read_text())
        self.assertEqual(set(updated.keys()), expected_keys)
        self.assertEqual(updated["started_at"], _iso(t0))
        self.assertEqual(updated["first_candidate"], self.sha)
        self.assertEqual(updated["target"], self.sha2)

        with patch.object(r.time, "time", return_value=(t0 + timedelta(seconds=899)).timestamp()):
            with self.assertRaisesRegex(r.Hold, r"899s/900s, 1 active"):
                r.guards(busy, self.old, self.sha2, record_wait=True)

        with patch.object(r.time, "time", return_value=(t0 + timedelta(seconds=900)).timestamp()):
            info = r.guards(busy, self.old, self.sha2, record_wait=True)
        self.assertEqual(info["mode"], "native_drain")
        self.assertEqual(info["busy_workers"], 1)
        self.assertEqual(info["waited_seconds"], 900)
        self.assertEqual(info["wait_started_at"], _iso(t0))

    def test_schedule_and_promote_after_bounded_wait_uses_native_drain(self):
        t0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        wait_file = self.tmp / "wait.json"
        wait_file.write_text(json.dumps({
            "at": _iso(t0),
            "from": self.old,
            "first_candidate": self.sha,
            "target": self.sha,
            "started_at": _iso(t0),
            "limit_seconds": r.WORKER_WAIT_LIMIT_SECONDS,
        }))
        runtime = self.tmp / "state.json"
        runtime.write_text(json.dumps(self._busy_status()))
        authority = self.tmp / "authority.env"
        authority.write_text("KEY=VAL\n")
        authority.chmod(0o600)
        r.STAGE.mkdir()
        (r.STAGE / ".git").mkdir()

        old_active = r.DEPLOY / "command-runtimes" / self.old
        new_active = r.DEPLOY / "command-runtimes" / self.sha
        self.bind("RUNTIME", runtime)
        self.bind("AUTHORITY", authority)
        self.bind("healthy", Mock(return_value=(old_active, {"pid": 8})))
        self.bind("plan", Mock(return_value=(old_active, {
            "active": self.old, "pid": 8, "dev": self.sha, "candidate": self.sha, "candidates": [self.sha],
        })))
        self.bind("git", Mock(side_effect=lambda *args, **kw: self.old if args[0] == "rev-parse" else ""))
        invoker = Mock(return_value="active")
        self.bind("invoke", invoker)

        with patch.object(r.time, "time", return_value=(t0 + timedelta(seconds=900)).timestamp()):
            sched = r.run(argparse.Namespace(schedule=True, promote=None, verify=None))
        self.assertEqual(sched["outcome"], "requested gated validation")
        self.assertEqual(sched["drain_mode"], "native_drain")
        invoker.assert_any_call("systemctl", "--user", "start", "--no-block",
                                f"pantheon-native-activate@{self.sha}.service")

        # Promote runs native_switch, clears wait.json, and records drain_mode.
        (self.tmp / "hold.json").write_text("{}")
        self.bind("integration_clone", Mock())
        self.bind("native_switch", Mock())
        self.bind("tip", Mock(return_value=self.sha))
        self.bind("verify_change", Mock(return_value=dict(merge=self.sha, task=self.task)))
        self.bind("changed", Mock(return_value=set()))
        self.bind("healthy", Mock(side_effect=[
            (old_active, {"pid": 8}),
            (new_active, {"pid": 9}),
        ]))
        self.bind("git", Mock(side_effect=lambda *args, **kw: self.old if args[0] == "rev-parse" and kw.get("cwd") is None and r.native_switch.call_count == 0 else self.sha if args[0] == "rev-parse" else ""))
        with patch.object(r.time, "time", return_value=(t0 + timedelta(seconds=905)).timestamp()), \
             patch.object(r.time, "sleep"):
            receipt = r.run(argparse.Namespace(schedule=False, promote=self.sha, verify=None))
        self.assertEqual(receipt["outcome"], "verified")
        self.assertEqual(receipt["drain_mode"], "native_drain")
        r.native_switch.assert_called_once()
        self.assertFalse(wait_file.exists())

    def test_idle_clears_wait_and_dry_run_does_not_write_wait(self):
        wait_file = self.tmp / "wait.json"
        busy = self._busy_status()
        with self.assertRaises(r.Hold):
            r.guards(busy, self.old, self.sha, record_wait=False)
        self.assertFalse(wait_file.exists())

        wait_file.write_text(json.dumps({
            "from": self.old, "first_candidate": self.sha, "target": self.sha,
            "started_at": _iso(datetime.now(timezone.utc)), "limit_seconds": r.WORKER_WAIT_LIMIT_SECONDS,
        }))
        idle = self._busy_status(workers={"w-1": {"status": "completed"}})
        info = r.guards(idle, self.old, self.sha, record_wait=True)
        self.assertEqual(info["mode"], "idle")
        self.assertFalse(wait_file.exists())

    def test_direct_promote_without_wait_and_stale_or_future_wait_reset(self):
        busy = self._busy_status()
        wait_file = self.tmp / "wait.json"
        # Direct promote with no wait.json stays held.
        with self.assertRaisesRegex(r.Hold, r"0s/900s"):
            r.guards(busy, self.old, self.sha, record_wait=False)
        self.assertFalse(wait_file.exists())

        t0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        # Different incumbent SHA resets wait window instead of bypassing.
        wait_file.write_text(json.dumps({
            "from": "9"*40, "first_candidate": self.sha, "target": self.sha,
            "started_at": _iso(t0 - timedelta(hours=2)), "limit_seconds": r.WORKER_WAIT_LIMIT_SECONDS,
        }))
        with patch.object(r.time, "time", return_value=t0.timestamp()), \
             patch.object(r, "now", return_value=_iso(t0)):
            with self.assertRaisesRegex(r.Hold, r"0s/900s"):
                r.guards(busy, self.old, self.sha, record_wait=True)
        self.assertEqual(json.loads(wait_file.read_text())["from"], self.old)
        self.assertEqual(json.loads(wait_file.read_text())["started_at"], _iso(t0))

        # Future-skewed timestamp resets rather than bypassing.
        wait_file.write_text(json.dumps({
            "from": self.old, "first_candidate": self.sha, "target": self.sha,
            "started_at": _iso(t0 + timedelta(minutes=5)), "limit_seconds": r.WORKER_WAIT_LIMIT_SECONDS,
        }))
        with patch.object(r.time, "time", return_value=t0.timestamp()), \
             patch.object(r, "now", return_value=_iso(t0)):
            with self.assertRaisesRegex(r.Hold, r"0s/900s"):
                r.guards(busy, self.old, self.sha, record_wait=True)
        self.assertEqual(json.loads(wait_file.read_text())["started_at"], _iso(t0))

    def test_no_candidate_schedule_clears_wait(self):
        wait_file = self.tmp / "wait.json"
        wait_file.write_text("{}")
        self.bind("plan", Mock(return_value=(self.tmp / self.old, {
            "active": self.old, "pid": 8, "dev": self.old, "candidate": None, "candidates": [],
        })))
        res = r.run(argparse.Namespace(schedule=True, promote=None, verify=None))
        self.assertEqual(res["outcome"], "no eligible dispatcher change")
        self.assertFalse(wait_file.exists())

    def test_hard_guards_never_bypassed_after_wait_timeout(self):
        t0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        wait_file = self.tmp / "wait.json"
        wait_file.write_text(json.dumps({
            "from": self.old, "first_candidate": self.sha, "target": self.sha,
            "started_at": _iso(t0 - timedelta(seconds=1200)), "limit_seconds": r.WORKER_WAIT_LIMIT_SECONDS,
        }))
        base = self._busy_status()
        with patch.object(r.time, "time", return_value=t0.timestamp()):
            for delta in [
                dict(promotion={"phase": "draining"}),
                dict(watchdog={"safe_mode_until": "2999-01-01T00:00:00Z"}),
                dict(host_storage={"low": True}),
            ]:
                with self.subTest(delta=delta), self.assertRaises(r.Hold):
                    r.guards(dict(base, **delta), self.old, self.sha, record_wait=True)
            for pause_path in r.PAUSES:
                pause_path.touch()
                try:
                    with self.subTest(pause=pause_path.name), self.assertRaises(r.Hold):
                        r.guards(base, self.old, self.sha, record_wait=True)
                finally:
                    pause_path.unlink()

    def test_no_custom_process_termination_calls(self):
        source = Path(r.__file__).read_text(encoding="utf-8")
        for forbidden in (r"\bos\.kill\b", r"\bkillpg\b", r"\bpkill\b", r"\bSIGTERM\b", r"\bSIGKILL\b"):
            self.assertIsNone(re.search(forbidden, source), f"forbidden termination token: {forbidden}")

    def test_no_product_trigger(self):
        self.bind("git", Mock(side_effect=[self.sha, self.old]*4))
        self.bind("changed", Mock(side_effect=[
            {"services/product.py"}, {".orchestrator/supervisor.py", "services/product.py"},
            {"scripts/sync-dev-root.sh"}, {".orchestrator/supervisor.py", ".orchestrator/common.py",
                                       "scripts/test_ai_status.py", "docs/deployment/evidence/T/evidence.json"},
        ]))
        self.assertIsNone(r.candidate(self.old, self.sha))
        for _ in range(2):
            with self.assertRaises(r.Hold):
                r.candidate(self.old, self.sha)
        self.assertEqual(r.candidate(self.old, self.sha), self.sha)

    def test_batch_candidates_stops_before_mixed_or_control_boundary(self):
        prod = "a"*40
        def fake_git(*args, **kw):
            if args[0] == "rev-list":
                return "\n".join([prod, self.sha, self.sha2, self.sha3])
            if args[0] == "rev-parse":
                return self.old
            return ""
        self.bind("git", Mock(side_effect=fake_git))
        self.bind("changed", Mock(side_effect=[
            {"services/product.py"},
            {".orchestrator/supervisor.py"},
            {".orchestrator/watch_events.py", "docs/deployment/evidence/T2/evidence.json"},
            {"scripts/sync-dev-root.sh"},
        ]))
        self.assertEqual(r.candidates(self.old, self.sha3), [self.sha, self.sha2])
        self.bind("changed", Mock(side_effect=[
            {"services/product.py"},
            {".orchestrator/supervisor.py"},
            {".orchestrator/watch_events.py"},
            {"scripts/sync-dev-root.sh"},
        ]))
        self.assertEqual(r.candidate(self.old, self.sha3), self.sha2)
        # Scanning from sha2 directly holds on the boundary commit sha3.
        self.bind("git", Mock(side_effect=lambda *args, **kw: self.sha3 if args[0] == "rev-list" else self.sha2))
        self.bind("changed", Mock(return_value={"scripts/sync-dev-root.sh"}))
        with self.assertRaisesRegex(r.Hold, "separate control change"):
            r.candidates(self.sha2, self.sha3)

    def test_promote_verifies_every_commit_in_batch(self):
        new = self.tmp / self.sha2
        (self.tmp / "hold.json").write_text("{}")
        proof1 = dict(merge=self.sha, task="T1")
        proof2 = dict(merge=self.sha2, task="T2")
        self.bind("ready", Mock(return_value={"mode": "idle", "busy_workers": 0, "waited_seconds": 0}))
        self.bind("integration_clone", Mock())
        self.bind("native_switch", Mock())
        self.bind("tip", Mock(return_value=self.sha2))
        self.bind("verify_change", Mock(side_effect=[proof1, proof2, proof1, proof2]))
        self.bind("changed", Mock(side_effect=[
            {".orchestrator/supervisor.py"},
            {".orchestrator/watch_events.py"},
        ]))
        self.bind("healthy", Mock(return_value=(new, {"pid": 9})))
        self.bind("git", Mock(return_value=self.sha2))
        data = dict(candidate=self.sha2, candidates=[self.sha, self.sha2], dev=self.sha2, pid=8)
        receipt = r.promote(self.tmp / self.old, data, self.sha2)
        self.assertEqual(receipt["outcome"], "verified")
        self.assertEqual(receipt["included_changes"], [proof1, proof2])
        self.assertEqual(r.verify_change.call_count, 4)

        # If the earlier commit fails verification, native_switch is never called.
        r.native_switch.reset_mock()
        self.bind("verify_change", Mock(side_effect=[r.Hold("earlier unapproved"), proof2]))
        with self.assertRaisesRegex(r.Hold, "earlier unapproved"):
            r.promote(self.tmp / self.old, data, self.sha2)
        r.native_switch.assert_not_called()

    def test_verified_prefix_stops_before_later_ineligible_merge_and_never_skips_first(self):
        sha4 = "6" * 40
        proof1 = dict(merge=self.sha, task="T1")
        proof2 = dict(merge=self.sha2, task="T2")
        proof4 = dict(merge=sha4, task="T4")

        # Trailing non-canonical tooling merge stops batch without blocking earlier verified fix.
        verifier = Mock(side_effect=[proof1, r.Hold("not a canonical task merge")])
        self.bind("verify_change", verifier)
        selected, proofs = r.verified_prefix([self.sha, self.sha2], self.tmp / self.old)
        self.assertEqual(selected, [self.sha])
        self.assertEqual(proofs, [proof1])
        self.assertEqual(verifier.call_count, 2)

        # Stops immediately at the first failing commit and never evaluates commits after it.
        verifier = Mock(side_effect=[proof1, proof2, r.Hold("not a canonical task merge"), proof4])
        self.bind("verify_change", verifier)
        selected, proofs = r.verified_prefix([self.sha, self.sha2, self.sha3, sha4], self.tmp / self.old)
        self.assertEqual(selected, [self.sha, self.sha2])
        self.assertEqual(proofs, [proof1, proof2])
        self.assertEqual(verifier.call_count, 3)

        # First commit ineligible raises immediately and never skips to a later valid commit.
        verifier = Mock(side_effect=[r.Hold("not a canonical task merge"), proof2])
        self.bind("verify_change", verifier)
        with self.assertRaisesRegex(r.Hold, "not a canonical task merge"):
            r.verified_prefix([self.sha, self.sha2], self.tmp / self.old)
        self.assertEqual(verifier.call_count, 1)

    def test_busy_schedule_and_promote_lands_verified_prefix_before_tooling_merge_then_holds(self):
        r.STAGE.mkdir()
        (r.STAGE / ".git").mkdir()
        authority = self.tmp / "authority.env"
        authority.write_text("KEY=VAL\n")
        authority.chmod(0o600)
        runtime = self.tmp / "state.json"
        runtime.write_text(json.dumps(self._busy_status()))
        wait_file = self.tmp / "wait.json"
        t0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
        proof1 = dict(merge=self.sha, task=self.task)

        self.bind("RUNTIME", runtime)
        self.bind("AUTHORITY", authority)
        self.bind("staging", Mock())
        self.bind("tip", Mock(return_value=self.sha2))
        self.bind("changed", Mock(side_effect=lambda s: {
            self.sha: {".orchestrator/supervisor.py"},
            self.sha2: {".orchestrator/dispatch_policy.py", "docs/operations/tooling.md"},
            self.sha3: {".orchestrator/watch_events.py"},
        }[s]))

        def fake_verify(commit, active):
            if commit == self.sha:
                return proof1
            if commit == self.sha2:
                raise r.Hold("not a canonical task merge")
            if commit == self.sha3:
                return dict(merge=self.sha3, task="T3")
            raise AssertionError(f"unexpected commit {commit}")

        for elapsed in (901, 1800, 86400):
            with self.subTest(elapsed=elapsed):
                wait_file.write_text(json.dumps({
                    "at": _iso(t0),
                    "from": self.old,
                    "first_candidate": self.sha,
                    "target": self.sha,
                    "started_at": _iso(t0),
                    "limit_seconds": r.WORKER_WAIT_LIMIT_SECONDS,
                }))
                hold_file = self.tmp / "hold.json"
                if hold_file.exists():
                    hold_file.unlink()
                invoker = Mock(return_value="active")
                cloner = Mock()
                switcher = Mock(side_effect=lambda *a, **kw: hold_file.write_text("{}"))
                self.bind("invoke", invoker)
                self.bind("integration_clone", cloner)
                self.bind("native_switch", switcher)
                self.bind("verify_change", Mock(side_effect=fake_verify))
                self.bind("healthy", Mock(return_value=(r.DEPLOY / "command-runtimes" / self.old, {"pid": 8})))

                def fake_git_sched(*args, **kw):
                    if args[0] == "rev-list":
                        return "\n".join([self.sha, self.sha2])
                    if args[0] == "rev-parse":
                        return self.old
                    return ""

                self.bind("git", Mock(side_effect=fake_git_sched))
                with patch.object(r.time, "time", return_value=(t0 + timedelta(seconds=elapsed)).timestamp()), \
                     patch.object(r.subprocess, "run", return_value=Mock(returncode=0)):
                    sched = r.run(argparse.Namespace(schedule=True, promote=None, verify=None))
                self.assertEqual(sched["outcome"], "requested gated validation")
                self.assertEqual(sched["candidate"], self.sha)
                self.assertEqual(sched["candidates"], [self.sha])
                self.assertEqual(sched["drain_mode"], "native_drain")
                invoker.assert_any_call("systemctl", "--user", "start", "--no-block",
                                        f"pantheon-native-activate@{self.sha}.service")

                # Promote using real plan() lands only self.sha and clears wait.json.
                self.bind("healthy", Mock(side_effect=[
                    (r.DEPLOY / "command-runtimes" / self.old, {"pid": 8}),
                    (r.DEPLOY / "command-runtimes" / self.old, {"pid": 8}),
                    (r.DEPLOY / "command-runtimes" / self.sha, {"pid": 9}),
                ]))
                self.bind("git", Mock(side_effect=lambda *args, **kw: (
                    "\n".join([self.sha, self.sha2]) if args[0] == "rev-list"
                    else (self.old if args[0] == "rev-parse" and switcher.call_count == 0
                          else self.sha if args[0] in ("rev-parse", "hash-object") else "")
                )))
                with patch.object(r.time, "time", return_value=(t0 + timedelta(seconds=elapsed + 5)).timestamp()), \
                     patch.object(r.subprocess, "run", return_value=Mock(returncode=0)), \
                     patch.object(r.time, "sleep"):
                    receipt = r.run(argparse.Namespace(schedule=False, promote=self.sha, verify=None))
                self.assertEqual(receipt["outcome"], "verified")
                self.assertEqual(receipt["merge"], self.sha)
                self.assertEqual(receipt["drain_mode"], "native_drain")
                cloner.assert_called_once_with(self.sha)
                switcher.assert_called_once()
                self.assertEqual(switcher.call_args.args[1], self.sha)
                self.assertEqual(switcher.call_args.args[2]["SYNC_REF"], self.sha)
                self.assertFalse(wait_file.exists())

        # Next cycle after self.sha is active: self.sha2 is now first and must hold even with valid self.sha3 behind it.
        invoker = Mock(return_value="active")
        cloner = Mock()
        switcher = Mock()
        self.bind("invoke", invoker)
        self.bind("integration_clone", cloner)
        self.bind("native_switch", switcher)
        self.bind("tip", Mock(return_value=self.sha3))
        self.bind("verify_change", Mock(side_effect=fake_verify))
        self.bind("healthy", Mock(return_value=(self.tmp / self.sha, {"pid": 9})))
        self.bind("git", Mock(side_effect=lambda *args, **kw: (
            "\n".join([self.sha2, self.sha3]) if args[0] == "rev-list" else self.sha if args[0] == "rev-parse" else ""
        )))
        with patch.object(r.subprocess, "run", return_value=Mock(returncode=0)):
            with self.assertRaisesRegex(r.Hold, "not a canonical task merge"):
                r.run(argparse.Namespace(schedule=True, promote=None, verify=None))
        invoker.assert_not_called()
        cloner.assert_not_called()
        switcher.assert_not_called()

    def test_verified_prefix_target_revoked_during_staging_aborts_before_switch(self):
        r.STAGE.mkdir()
        (r.STAGE / ".git").mkdir()
        authority = self.tmp / "authority.env"
        authority.write_text("KEY=VAL\n")
        authority.chmod(0o600)
        runtime = self.tmp / "state.json"
        runtime.write_text(json.dumps(self._busy_status(workers={})))
        proof1 = dict(merge=self.sha, task=self.task)

        calls = {"sha": 0}

        def fake_verify(commit, active):
            if commit == self.sha:
                calls["sha"] += 1
                if calls["sha"] >= 3:
                    raise r.Hold("review proof revoked")
                return proof1
            if commit == self.sha2:
                raise r.Hold("not a canonical task merge")
            raise AssertionError(f"unexpected commit {commit}")

        cloner = Mock()
        switcher = Mock()
        self.bind("RUNTIME", runtime)
        self.bind("AUTHORITY", authority)
        self.bind("staging", Mock())
        self.bind("tip", Mock(return_value=self.sha2))
        self.bind("changed", Mock(return_value={".orchestrator/supervisor.py"}))
        self.bind("verify_change", Mock(side_effect=fake_verify))
        self.bind("integration_clone", cloner)
        self.bind("native_switch", switcher)
        self.bind("invoke", Mock(return_value="active"))
        self.bind("healthy", Mock(return_value=(r.DEPLOY / "command-runtimes" / self.old, {"pid": 8})))
        self.bind("git", Mock(side_effect=lambda *args, **kw: (
            "\n".join([self.sha, self.sha2]) if args[0] == "rev-list" else self.old if args[0] == "rev-parse" else ""
        )))
        with patch.object(r.subprocess, "run", return_value=Mock(returncode=0)):
            with self.assertRaisesRegex(r.Hold, "review proof revoked"):
                r.run(argparse.Namespace(schedule=False, promote=self.sha, verify=None))
        self.assertEqual(calls["sha"], 3)
        cloner.assert_called_once_with(self.sha)
        switcher.assert_not_called()

    def test_task_branch_matches_and_vn_parity_with_common(self):
        cases = [
            ("task/DISPATCH-T", "task/DISPATCH-T", True),
            ("task/DISPATCH-T-v2", "task/DISPATCH-T", True),
            ("task/DISPATCH-T-v10", "task/DISPATCH-T", True),
            ("task/OTHER-v2", "task/DISPATCH-T", False),
            ("task/DISPATCH-T-v", "task/DISPATCH-T", False),
            ("task/DISPATCH-T-v2-v3", "task/DISPATCH-T", False),
            ("task/DISPATCH-T-v2a", "task/DISPATCH-T", False),
            ("task/DISPATCH-T-2", "task/DISPATCH-T", False),
            ("feat/DISPATCH-T-v2", "task/DISPATCH-T", False),
        ]
        for cand, canon, expected in cases:
            with self.subTest(cand=cand, canon=canon):
                self.assertIs(r.task_branch_matches(cand, canon), expected)
        common_path = Path(__file__).resolve().parents[2] / ".orchestrator" / "common.py"
        if common_path.is_file():
            orch_dir = str(common_path.parent)
            if orch_dir not in sys.path:
                sys.path.insert(0, orch_dir)
            import common
            for cand, canon, _ in cases:
                with self.subTest(parity=cand):
                    self.assertEqual(r.task_branch_matches(cand, canon), common.task_branch_matches(cand, canon))

    def test_vn_branch_archived_and_ci_accept_and_reject_drift(self):
        for branch in ("task/" + self.task + "-v2", "task/" + self.task + "-v10"):
            with self.subTest(branch=branch):
                self._rebind_branch(branch)
                self.assertEqual(self.archived(head_branch=branch)["reviewer"], "B")
                self.assertEqual(self.ci(head_branch=branch), 2)

        # Cross-binding drift must be rejected.
        self._rebind_branch("task/" + self.task + "-v2")
        for target_key in ("review_binding", "delivery_binding", "github_review_bridge"):
            for bad_branch in ("task/" + self.task, "task/" + self.task + "-v3", "task/OTHER-v2"):
                with self.subTest(target=target_key, bad=bad_branch), \
                     patch.dict(self.archive["task"][target_key], {"head_branch": bad_branch}), \
                     self.assertRaises(r.Hold):
                    self.archived(head_branch="task/" + self.task + "-v2")

        # Snapshot headRefName mismatch or wrong task / malformed suffix must be rejected.
        for bad_ref in ("task/" + self.task, "task/" + self.task + "-v3", "task/OTHER-v2",
                        "task/" + self.task + "-v", "task/" + self.task + "-v2a", "task/" + self.task + "-2"):
            with self.subTest(bad_ref=bad_ref), patch.dict(self.snapshot, {"headRefName": bad_ref}), \
                 self.assertRaises(r.Hold):
                self.ci(head_branch="task/" + self.task + "-v2")
        # Unapproved head_sha on -v2 still rejected.
        with patch.dict(self.archive["task"]["review_binding"], {"head_sha": self.old}), \
             self.assertRaises(r.Hold):
            self.archived(head_branch="task/" + self.task + "-v2")

    def test_verify_change_accepts_vn_and_resolves_base_archive(self):
        branch = "task/" + self.task + "-v2"
        self._rebind_branch(branch)
        root = self.tmp / "coord"
        archive_dir = root / "ai-task-archive/tasks"
        archive_dir.mkdir(parents=True)
        (archive_dir / f"{self.task}.json").write_text(json.dumps(self.archive))
        board_path = root / "ai-status.json"
        board_path.write_text(json.dumps(self.board))
        self.bind("ROOT", root)
        self.bind("BOARD", board_path)
        self.bind("changed", Mock(return_value={".orchestrator/supervisor.py", "docs/deployment/evidence/T/evidence.json"}))

        def fake_git(*args, **kw):
            if args[:3] == ("show", "-s", "--format=%s"):
                return f"Merge pull request #7 from ajoe734/{branch}"
            if args[:3] == ("show", "-s", "--format=%P"):
                return f"{self.old} {self.head}"
            if args[0] == "rev-parse":
                return "9"*40
            if args[0] == "ls-tree":
                return "100644 blob " + "9"*40 + "\tpath"
            raise AssertionError(f"unexpected git {args}")

        def fake_invoke(*args, **kw):
            if args[0] == "gh" and args[1] == "pr":
                return json.dumps(self.snapshot)
            if args[0] == "gh" and args[1] == "api":
                return json.dumps(self.policy)
            if "canonical_review_gate_ci.py" in args[2]:
                self.assertIn("--head-ref", args)
                self.assertEqual(args[args.index("--head-ref") + 1], branch)
                return json.dumps({"state": "success", "context": r.REVIEW})
            raise AssertionError(f"unexpected invoke {args}")

        self.bind("git", Mock(side_effect=fake_git))
        self.bind("invoke", Mock(side_effect=fake_invoke))
        proof = r.verify_change(self.sha, self.tmp / "active")
        self.assertEqual(proof["task"], self.task)
        self.assertEqual(proof["head_branch"], branch)
        self.assertEqual(proof["pr"], 7)

        # Wrong task ID merge commit cannot pass against DISPATCH-T archive.
        def wrong_git(*args, **kw):
            if args[:3] == ("show", "-s", "--format=%s"):
                return "Merge pull request #7 from ajoe734/task/OTHER-v2"
            return fake_git(*args, **kw)
        self.bind("git", Mock(side_effect=wrong_git))
        with self.assertRaises(r.Hold):
            r.verify_change(self.sha, self.tmp / "active")

    def test_candidate_changed(self):
        self.bind("native_switch", Mock())
        with self.assertRaises(r.Hold):
            r.promote(self.tmp, {"candidate": self.old}, self.sha)
        r.native_switch.assert_not_called()

    def test_revocation_during_staging(self):
        self.bind("ready", Mock(return_value={"mode": "idle", "busy_workers": 0, "waited_seconds": 0}))
        self.bind("verify_change", Mock(side_effect=[dict(merge=self.sha), r.Hold("review withdrawn")]))
        self.bind("integration_clone", Mock())
        self.bind("native_switch", Mock())
        with self.assertRaises(r.Hold):
            r.promote(self.tmp, {"candidate": self.sha}, self.sha)
        r.native_switch.assert_not_called()

    def test_new_process_without_its_first_report_is_awaited(self):
        """Its timestamps are empty until the first loop ends. That once turned a finished switch into a hold."""
        new = self.tmp / self.sha
        for name, value in dict(ready={"mode": "idle", "busy_workers": 0, "waited_seconds": 0},
                                integration_clone=None, native_switch=None, tip="t", git=self.sha,
                                verify_change=dict(merge=self.sha), changed=set()).items():
            self.bind(name, Mock(return_value=value))
        data = dict(candidate=self.sha, dev="t", pid=8)
        try:
            r.age(None)
        except AttributeError as exc:
            empty = exc
        with patch.object(r.time, "sleep"):
            (self.tmp / "hold.json").write_text("{}")
            self.bind("healthy", Mock(side_effect=[empty, r.Hold("not current"), (new, dict(pid=9))]))
            self.assertEqual(r.promote(self.tmp / self.old, data, self.sha)["outcome"], "verified")
            self.assertFalse((self.tmp / "hold.json").exists())
            (self.tmp / "hold.json").write_text("{}")
            self.bind("healthy", Mock(side_effect=empty))
            with patch.object(r.time, "monotonic", side_effect=[0, 5, 601]), self.assertRaises(r.Hold):
                r.promote(self.tmp / self.old, data, self.sha)
            self.assertTrue((self.tmp / "hold.json").exists())

    def test_native_failure_hold(self):
        self.bind("ready", Mock(return_value={"mode": "idle", "busy_workers": 0, "waited_seconds": 0}))
        self.bind("git", Mock(return_value=self.head))
        self.bind("healthy", Mock(return_value=(self.tmp, {"pid": 9})))
        with patch.object(r.subprocess, "run", return_value=Mock(returncode=1)) as call:
            with self.assertRaises(r.Hold):
                r.native_switch(self.tmp, self.sha, {"SYNC_REF": self.sha})
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.kwargs["env"]["SYNC_REF"], self.sha)
        self.assertTrue(json.loads((self.tmp / "hold.json").read_text())["incumbent_healthy"])

    def test_clean_exact_checkout_and_dirty_refusal(self):
        r.STAGE.mkdir()
        self.assertTrue(r.STAGE.resolve().is_relative_to(self.tmp))
        r.git("init", "-q", "-b", "dev", cwd=r.STAGE)
        r.git("remote", "add", "origin", str(r.STAGE), cwd=r.STAGE)
        def commit(value):
            (r.STAGE / "a").write_text(value)
            r.git("add", "a", cwd=r.STAGE)
            r.git("-c", "user.email=test@localhost.invalid", "-c", "user.name=test", "commit", "-qm", value, cwd=r.STAGE)
            return r.git("rev-parse", "HEAD", cwd=r.STAGE)
        target = commit("reviewed")
        latest = commit("newer")
        parent = self.tmp / "integrations"
        parent.mkdir()
        r.integration_clone(target, parent)
        r.integration_clone(target, parent)
        self.assertEqual(r.git("rev-parse", "HEAD"), latest)
        self.assertEqual(r.git("rev-parse", "HEAD", cwd=parent / target), target)
        (parent / target / "a").write_text("local work")
        with self.assertRaises(r.Hold):
            r.integration_clone(target, parent)
        self.assertEqual((parent / target / "a").read_text(), "local work")

    def test_runtime_state_parity(self):
        old_rt = self._runtime_id(self.real_incumbent)
        new_rt = self._runtime_id(self.real_candidate)

        # Standalone pure-stdlib decision matrix (runs in 5-file release installs
        # without .orchestrator/runtime_state.py).
        matrix = [
            ("empty_promotion", {"promotion": {}}, False, False, True),
            ("draining", {"promotion": {
                "schema_version": 1, "epoch": "e1", "phase": "draining",
                "incumbent": old_rt, "candidate": new_rt,
                "admitted_runtime": None, "receipts": {},
            }}, False, False, True),
            ("verifying", {"promotion": {
                "schema_version": 1, "epoch": "e1", "phase": "verifying",
                "incumbent": old_rt, "candidate": new_rt,
                "admitted_runtime": None, "receipts": {},
            }}, False, False, True),
            ("ready_drained", {"promotion": self._terminal_promotion(
                self.real_candidate, phase="ready",
                incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
                receipts={"run-1": {"status": "drained"}},
            )}, False, True, False),
            ("ready_consumed", {"promotion": self._terminal_promotion(
                self.real_candidate, phase="ready",
                incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
                receipts={"run-1": {"status": "consumed"}},
            )}, False, True, True),
            ("ready_empty", {"promotion": self._terminal_promotion(
                self.real_candidate, phase="ready",
                incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
                receipts={},
            )}, False, True, True),
            ("rolled_back_empty", {"promotion": self._terminal_promotion(
                self.real_incumbent, phase="rolled_back",
                incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
                receipts={},
            )}, True, False, True),
            ("rolled_back_drained", {"promotion": self._terminal_promotion(
                self.real_incumbent, phase="rolled_back",
                incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
                receipts={"run-1": {"status": "drained"}},
            )}, True, False, False),
            ("rolled_back_consumed", {"promotion": self._terminal_promotion(
                self.real_incumbent, phase="rolled_back",
                incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
                receipts={"run-1": {"status": "consumed"}},
            )}, True, False, True),
            ("rolled_back_prepared", {"promotion": self._terminal_promotion(
                self.real_incumbent, phase="rolled_back",
                incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
                receipts={"run-1": {"status": "prepared"}},
            )}, True, False, False),
        ]
        for label, state, allow_old, allow_new, receipts_consumed in matrix:
            with self.subTest(matrix=label):
                self.assertIs(r.promotion_admission_allowed(state, old_rt), allow_old)
                self.assertIs(r.promotion_admission_allowed(state, new_rt), allow_new)
                self.assertIs(r.promotion_receipts_consumed(state), receipts_consumed)

        # In a full repository checkout, verify live parity against
        # .orchestrator/runtime_state.py.
        resolved_file = Path(__file__).resolve()
        runtime_state_path = (
            resolved_file.parents[2] / ".orchestrator" / "runtime_state.py"
            if len(resolved_file.parents) > 2
            else None
        )
        if runtime_state_path is not None and runtime_state_path.is_file():
            orch_dir = str(runtime_state_path.parent)
            if orch_dir not in sys.path:
                sys.path.insert(0, orch_dir)
            import runtime_state

            worker = {
                "run_id": "run-1", "task_id": "TASK-1", "task_generation": 1,
                "queue_event_id": "evt-1", "pid": 11, "pid_start_ticks": 22,
                "process_generation": "gen-1", "lease_acquired_at": "2026-12-29T00:00:00Z",
                "status_command_runtime": old_rt,
            }

            # Success path: begin -> draining -> finish(rollback=False) with drained then consumed receipt.
            st = runtime_state.default_state()
            epoch = runtime_state.begin_promotion(st, old_rt, new_rt)
            for rt in (old_rt, new_rt):
                self.assertFalse(runtime_state.promotion_admission_allowed(st, rt))
                self.assertFalse(r.promotion_admission_allowed(st, rt))
            receipt = runtime_state.prepare_promotion_drain(st, worker)
            receipt["status"] = "drained"
            runtime_state.finish_promotion(st, epoch, rollback=False)
            self.assertTrue(runtime_state.promotion_admission_allowed(st, new_rt))
            self.assertTrue(r.promotion_admission_allowed(st, new_rt))
            self.assertFalse(runtime_state.promotion_admission_allowed(st, old_rt))
            self.assertFalse(r.promotion_admission_allowed(st, old_rt))
            self.assertFalse(runtime_state.promotion_launch_allowed(st, new_rt))
            self.assertFalse(r.promotion_receipts_consumed(st))
            with self.assertRaisesRegex(RuntimeError, "unconsumed drain receipts"):
                runtime_state.begin_promotion(st, new_rt, old_rt)
            receipt["status"] = "consumed"
            self.assertTrue(runtime_state.promotion_launch_allowed(st, new_rt))
            self.assertTrue(r.promotion_receipts_consumed(st))
            runtime_state.begin_promotion(st, new_rt, old_rt)

            # Rollback path: prepared receipt discarded; drained receipt kept and blocks relaunch until consumed.
            st_rb = runtime_state.default_state()
            epoch_rb = runtime_state.begin_promotion(st_rb, old_rt, new_rt)
            runtime_state.prepare_promotion_drain(st_rb, worker)
            runtime_state.finish_promotion(st_rb, epoch_rb, rollback=True)
            self.assertTrue(runtime_state.promotion_admission_allowed(st_rb, old_rt))
            self.assertTrue(r.promotion_admission_allowed(st_rb, old_rt))
            self.assertFalse(runtime_state.promotion_admission_allowed(st_rb, new_rt))
            self.assertFalse(r.promotion_admission_allowed(st_rb, new_rt))
            self.assertTrue(runtime_state.promotion_launch_allowed(st_rb, old_rt))
            self.assertTrue(r.promotion_receipts_consumed(st_rb))

            st_rb2 = runtime_state.default_state()
            epoch_rb2 = runtime_state.begin_promotion(st_rb2, old_rt, new_rt)
            rec2 = runtime_state.prepare_promotion_drain(st_rb2, worker)
            rec2["status"] = "drained"
            runtime_state.finish_promotion(st_rb2, epoch_rb2, rollback=True)
            self.assertTrue(runtime_state.promotion_admission_allowed(st_rb2, old_rt))
            self.assertTrue(r.promotion_admission_allowed(st_rb2, old_rt))
            self.assertFalse(runtime_state.promotion_launch_allowed(st_rb2, old_rt))
            self.assertFalse(r.promotion_receipts_consumed(st_rb2))
            rec2["status"] = "consumed"
            self.assertTrue(runtime_state.promotion_launch_allowed(st_rb2, old_rt))
            self.assertTrue(r.promotion_receipts_consumed(st_rb2))

    def test_ready_accepts_candidate_and_rejects_stale_or_corrupt(self):
        promo = self._terminal_promotion(
            self.real_candidate, phase="ready",
            incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
        )
        active, runtime_path, runtime_payload, _ = self._setup_healthy_env(self.real_candidate, promo)
        got, info = r.healthy()
        self.assertEqual(got, active)
        self.assertEqual(info["active"], self.real_candidate)
        self.assertEqual(r.guards(runtime_payload, self.real_candidate, self.sha)["mode"], "idle")
        self.assertEqual(r.ready(active, self.sha)["mode"], "idle")

        # Stale incumbent running under ready must be rejected.
        with self.subTest("stale_incumbent"):
            inc_active, _, inc_payload, _ = self._setup_healthy_env(self.real_incumbent, promo)
            with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                r.healthy()
            with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                r.guards(inc_payload, self.real_incumbent, self.sha)
            with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                r.ready(inc_active, self.sha)

        # Corrupt ready where candidate != admitted_runtime must be rejected.
        with self.subTest("corrupt_ready_candidate_mismatch"):
            bad = self._terminal_promotion(
                self.real_candidate, phase="ready",
                incumbent_sha=self.real_incumbent, candidate_sha=self.real_incumbent,
            )
            bad_active, _, bad_payload, _ = self._setup_healthy_env(self.real_candidate, bad)
            with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                r.healthy()
            with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                r.guards(bad_payload, self.real_candidate, self.sha)
            with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                r.ready(bad_active, self.sha)

    def test_rolled_back_replays_real_shas_and_rejects_failed_or_corrupt(self):
        for label, receipts in (
            ("empty_receipts", {}),
            ("consumed_receipts", {"run-1": {"status": "consumed"}}),
        ):
            with self.subTest(label=label):
                promo = self._terminal_promotion(
                    self.real_incumbent, phase="rolled_back",
                    incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
                    receipts=receipts,
                )
                active, _, payload, _ = self._setup_healthy_env(self.real_incumbent, promo)
                got, info = r.healthy()
                self.assertEqual(got, active)
                self.assertEqual(info["active"], self.real_incumbent)
                self.assertEqual(r.guards(payload, self.real_incumbent, self.real_candidate)["mode"], "idle")
                self.assertEqual(r.ready(active, self.real_candidate)["mode"], "idle")

        promo = self._terminal_promotion(
            self.real_incumbent, phase="rolled_back",
            incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
        )
        # Failed candidate running under rolled_back must be rejected.
        with self.subTest("failed_candidate_running"):
            cand_active, _, cand_payload, _ = self._setup_healthy_env(self.real_candidate, promo)
            with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                r.healthy()
            with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                r.guards(cand_payload, self.real_candidate, self.sha)
            with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                r.ready(cand_active, self.sha)

        # Corrupt rolled_back where incumbent != admitted_runtime (e.g. admitted == candidate).
        with self.subTest("corrupt_rolled_back_incumbent_mismatch"):
            bad = self._terminal_promotion(
                self.real_candidate, phase="rolled_back",
                incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
            )
            bad_active, _, bad_payload, _ = self._setup_healthy_env(self.real_candidate, bad)
            with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                r.healthy()
            with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                r.guards(bad_payload, self.real_candidate, self.sha)
            with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                r.ready(bad_active, self.sha)

    def test_rolled_back_consecutive_two_round_recheck(self):
        promo = self._terminal_promotion(
            self.real_incumbent, phase="rolled_back",
            incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
            receipts={"run-prev": {"status": "consumed"}},
        )
        active, runtime_path, _, _ = self._setup_healthy_env(self.real_incumbent, promo)
        self.bind("staging", Mock())
        self.bind("tip", Mock(return_value=self.real_candidate))
        self.bind("changed", Mock(return_value={".orchestrator/supervisor.py"}))
        self.bind("git", Mock(side_effect=lambda *args, **kw: (
            self.real_candidate if args[0] == "rev-list"
            else self.real_incumbent if args[0] == "rev-parse" else ""
        )))
        verify_calls = []

        def fake_verify(commit, active_dir):
            verify_calls.append((commit, active_dir.name))
            return {"merge": commit, "task": "RETRY-T"}

        self.bind("verify_change", Mock(side_effect=fake_verify))
        orig_invoke = r.invoke
        scheduled = []

        def invoke_with_start(*args, **kw):
            if args[:4] == ("systemctl", "--user", "start", "--no-block"):
                scheduled.append(args[4])
                return ""
            return orig_invoke(*args, **kw)

        self.bind("invoke", Mock(side_effect=invoke_with_start))
        with patch.object(r.subprocess, "run", return_value=Mock(returncode=0)):
            # Round 1: dry-run re-evaluates fresh from incumbent.
            res1 = r.run(argparse.Namespace(schedule=False, promote=None, verify=None))
            # Round 2: schedule re-evaluates fresh against the same persisted rolled_back state.
            res2 = r.run(argparse.Namespace(schedule=True, promote=None, verify=None))

        self.assertEqual(res1["outcome"], "eligible")
        self.assertEqual(res1["active"], self.real_incumbent)
        self.assertEqual(res1["candidate"], self.real_candidate)
        self.assertEqual(res2["outcome"], "requested gated validation")
        self.assertEqual(res2["active"], self.real_incumbent)
        self.assertEqual(res2["candidate"], self.real_candidate)
        self.assertEqual(scheduled, [f"pantheon-native-activate@{self.real_candidate}.service"])
        # Both rounds re-verified freshly (dry-run: plan + explicit verify; schedule: plan).
        self.assertEqual(verify_calls, [
            (self.real_candidate, self.real_incumbent),
            (self.real_candidate, self.real_incumbent),
            (self.real_candidate, self.real_incumbent),
        ])
        self.assertEqual(json.loads(runtime_path.read_text())["promotion"]["phase"], "rolled_back")

        # If the failed candidate's review/CI is revoked, consecutive rounds both hold and never skip.
        revoked = Mock(side_effect=r.Hold("review proof revoked"))
        self.bind("verify_change", revoked)
        self.bind("tip", Mock(return_value=self.sha3))
        self.bind("git", Mock(side_effect=lambda *args, **kw: (
            "\n".join([self.real_candidate, self.sha3]) if args[0] == "rev-list"
            else self.real_incumbent if args[0] == "rev-parse" else ""
        )))
        scheduled.clear()
        with patch.object(r.subprocess, "run", return_value=Mock(returncode=0)):
            for _ in range(2):
                with self.assertRaisesRegex(r.Hold, "review proof revoked"):
                    r.run(argparse.Namespace(schedule=True, promote=None, verify=None))
        self.assertEqual(scheduled, [])
        self.assertEqual([c.args[0] for c in revoked.call_args_list], [self.real_candidate, self.real_candidate])

    def test_incomplete_handoff_and_malformed_fence_rejected(self):
        bad_fences = [
            ("missing_key", "__DELETE__"),
            ("empty_dict", {}),
            ("none", None),
            ("list", []),
            ("string", "ready"),
            ("missing_admitted_legacy_candidate_only", {"phase": "ready", "candidate": self._runtime_id(self.real_incumbent)}),
            ("admitted_none", {"phase": "ready", "admitted_runtime": None}),
            ("admitted_empty", {"phase": "ready", "admitted_runtime": {}}),
        ]
        for phase in ("draining", "verifying", "failed", "", None, "unknown"):
            bad_fences.append((f"phase_{phase}", self._terminal_promotion(self.real_incumbent, phase=phase)))

        for label, fence in bad_fences:
            with self.subTest(case=label):
                promo = {} if fence == "__DELETE__" else fence
                active, runtime_path, payload, _ = self._setup_healthy_env(self.real_incumbent, promo)
                if fence == "__DELETE__":
                    payload.pop("promotion", None)
                    runtime_path.write_text(json.dumps(payload))
                with self.assertRaises(r.Hold):
                    r.healthy()
                with self.assertRaises(r.Hold):
                    r.guards(payload, self.real_incumbent, self.sha)
                with self.assertRaises(r.Hold):
                    r.ready(active, self.sha)

    def test_wrong_command_root_or_source_sha_rejected(self):
        link_dir = self.tmp / "symlink-runtime"
        real_dir = r.DEPLOY / "command-runtimes" / self.real_incumbent
        real_dir.mkdir(parents=True, exist_ok=True)
        link_dir.symlink_to(real_dir)
        bad_identities = [
            ("outside_deploy", {"command_root": str(self.tmp / "other" / self.real_incumbent), "source_sha": self.real_incumbent}),
            ("symlink_root", {"command_root": str(link_dir), "source_sha": self.real_incumbent}),
            ("trailing_slash", {"command_root": str(real_dir) + "/", "source_sha": self.real_incumbent}),
            ("dir_sha_mismatch", {"command_root": str(r.DEPLOY / "command-runtimes" / self.real_candidate), "source_sha": self.real_incumbent}),
            ("wrong_source_sha", self._runtime_id(self.real_candidate)),
            ("short_sha", {"command_root": str(r.DEPLOY / "command-runtimes" / "20384e23e7"), "source_sha": "20384e23e7"}),
            ("uppercase_sha", {"command_root": str(r.DEPLOY / "command-runtimes" / self.real_incumbent.upper()), "source_sha": self.real_incumbent.upper()}),
            ("extra_key", {"command_root": str(real_dir), "source_sha": self.real_incumbent, "extra": "x"}),
        ]
        for label, bad_id in bad_identities:
            with self.subTest(admitted=label):
                promo = self._terminal_promotion(self.real_incumbent, phase="rolled_back", candidate_sha=self.real_candidate)
                promo["admitted_runtime"] = bad_id
                promo["incumbent"] = bad_id
                active, _, payload, _ = self._setup_healthy_env(self.real_incumbent, promo)
                with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                    r.healthy()
                with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                    r.guards(payload, self.real_incumbent, self.sha)
                with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                    r.ready(active, self.sha)

        # health.runtime.command_root mismatch with valid fence must also be rejected.
        for label, bad_health in (
            ("health_outside", {"command_root": str(self.tmp / "other" / self.real_incumbent), "source_sha": self.real_incumbent}),
            ("health_trailing_slash", {"command_root": str(real_dir) + "/", "source_sha": self.real_incumbent}),
            ("health_non_dict", "bad"),
        ):
            with self.subTest(health=label):
                promo = self._terminal_promotion(self.real_incumbent, phase="rolled_back", candidate_sha=self.real_candidate)
                active, _, payload, _ = self._setup_healthy_env(self.real_incumbent, promo, health_runtime=bad_health)
                with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                    r.healthy()
                with self.assertRaisesRegex(r.Hold, "wrong dev runtime binding"):
                    r.ready(active, self.sha)

    def test_unconsumed_receipts_rejected_for_guards_and_ready(self):
        bad_receipts = [
            ("drained", {"run-1": {"status": "drained"}}),
            ("prepared", {"run-1": {"status": "prepared"}}),
            ("mixed_consumed_drained", {"run-1": {"status": "consumed"}, "run-2": {"status": "drained"}}),
            ("missing_status", {"run-1": {}}),
            ("non_dict_receipt", {"run-1": "consumed"}),
            ("receipts_none", None),
            ("receipts_list", []),
        ]
        for phase in ("ready", "rolled_back"):
            inc = self.real_incumbent
            cand = self.real_candidate
            admitted = cand if phase == "ready" else inc
            for label, receipts in bad_receipts:
                with self.subTest(phase=phase, receipts=label):
                    promo = self._terminal_promotion(
                        admitted, phase=phase, incumbent_sha=inc, candidate_sha=cand,
                    )
                    promo["receipts"] = receipts
                    active, _, payload, _ = self._setup_healthy_env(admitted, promo)
                    # healthy() allows valid admitted runtime to report health for receipt recovery.
                    got, _ = r.healthy()
                    self.assertEqual(got, active)
                    with self.assertRaisesRegex(r.Hold, "unconsumed promotion drain receipts"):
                        r.guards(payload, admitted, self.sha)
                    with self.assertRaisesRegex(r.Hold, "unconsumed promotion drain receipts"):
                        r.ready(active, self.sha)

            # All-consumed receipts pass both healthy() and guards()/ready().
            with self.subTest(phase=phase, receipts="all_consumed"):
                promo = self._terminal_promotion(
                    admitted, phase=phase, incumbent_sha=inc, candidate_sha=cand,
                    receipts={"run-1": {"status": "consumed"}, "run-2": {"status": "consumed"}},
                )
                active, _, payload, _ = self._setup_healthy_env(admitted, promo)
                self.assertEqual(r.healthy()[0], active)
                self.assertEqual(r.guards(payload, admitted, self.sha)["mode"], "idle")
                self.assertEqual(r.ready(active, self.sha)["mode"], "idle")

    def test_ready_rejects_concurrent_runtime_mutation(self):
        for phase, active_sha, other_sha, role_key in (
            ("rolled_back", self.real_incumbent, self.real_candidate, "incumbent"),
            ("ready", self.real_candidate, self.real_incumbent, "candidate"),
        ):
            mutations = [
                ("phase_draining", lambda p: p["promotion"].update(phase="draining"), "existing promotion"),
                ("phase_verifying", lambda p: p["promotion"].update(phase="verifying"), "existing promotion"),
                ("changed_admitted_sha", lambda p, o=other_sha, rk=role_key: p["promotion"].update(
                    admitted_runtime=self._runtime_id(o),
                    **{rk: self._runtime_id(o)},
                ), "wrong dev runtime binding"),
                ("changed_admitted_root", lambda p, a=active_sha: p["promotion"].update(
                    admitted_runtime={"command_root": str(self.tmp / "other" / a), "source_sha": a},
                ), "wrong dev runtime binding"),
                ("new_drained_receipt", lambda p: p["promotion"].update(
                    receipts={"run-late": {"status": "drained"}},
                ), "unconsumed promotion drain receipts"),
                ("changed_health_runtime", lambda p, o=other_sha: p["supervisor"]["command_runtime_health"].update(
                    runtime=self._runtime_id(o),
                ), "wrong dev runtime binding"),
                ("deleted_supervisor", lambda p: p.pop("supervisor", None), "wrong dev runtime binding"),
                ("deleted_command_runtime_health", lambda p: p["supervisor"].pop("command_runtime_health", None),
                 "wrong dev runtime binding"),
                ("deleted_health_runtime", lambda p: p["supervisor"]["command_runtime_health"].pop("runtime", None),
                 "wrong dev runtime binding"),
                ("health_runtime_non_dict", lambda p: p["supervisor"]["command_runtime_health"].update(runtime="bad"),
                 "wrong dev runtime binding"),
                ("health_runtime_alias_only", lambda p, a=active_sha: p["supervisor"]["command_runtime_health"].update(
                    runtime={"root": str(r.DEPLOY / "command-runtimes" / a), "head": a},
                ), "wrong dev runtime binding"),
                ("health_false", lambda p: p["supervisor"]["command_runtime_health"].update(healthy=False),
                 "native health or projection not current"),
                ("health_missing", lambda p: p["supervisor"]["command_runtime_health"].pop("healthy", None),
                 "native health or projection not current"),
            ]
            for label, mutate, expected_msg in mutations:
                with self.subTest(phase=phase, mutation=label):
                    promo = self._terminal_promotion(
                        active_sha, phase=phase,
                        incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
                    )
                    active, runtime_path, _, _ = self._setup_healthy_env(active_sha, promo)
                    orig_read = r.read
                    read_count = {"runtime": 0}

                    def racing_read(path, _rt=runtime_path, _orig=orig_read, _cnt=read_count, _mut=mutate):
                        data = _orig(path)
                        if path == _rt:
                            _cnt["runtime"] += 1
                            if _cnt["runtime"] == 2:
                                mutated = json.loads(json.dumps(data))
                                _mut(mutated)
                                return mutated
                        return data

                    with patch.object(r, "read", racing_read):
                        with self.assertRaisesRegex(r.Hold, expected_msg):
                            r.ready(active, self.sha)
                    self.assertEqual(read_count["runtime"], 2)

            # native_switch must abort before creating hold.json or invoking sync-dev-root.sh
            # when its final ready() sees a degraded or missing second snapshot.
            for label, mutate, expected_msg in (
                ("deleted_supervisor", lambda p: p.pop("supervisor", None), "wrong dev runtime binding"),
                ("health_false", lambda p: p["supervisor"]["command_runtime_health"].update(healthy=False),
                 "native health or projection not current"),
            ):
                with self.subTest(phase=phase, native_switch_mutation=label):
                    promo = self._terminal_promotion(
                        active_sha, phase=phase,
                        incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
                    )
                    active, runtime_path, _, _ = self._setup_healthy_env(active_sha, promo)
                    hold_path = r.STATE / "hold.json"
                    if hold_path.exists():
                        hold_path.unlink()
                    self.bind("git", Mock(side_effect=lambda *args, _a=active_sha, **kw: (
                        _a if args[0] == "rev-parse" and len(args) == 2 and ":" not in args[1]
                        else ("b" * 40 if args[0] in ("rev-parse", "hash-object") else "")
                    )))
                    orig_read = r.read
                    read_count = {"runtime": 0}

                    def racing_switch_read(path, _rt=runtime_path, _orig=orig_read, _cnt=read_count, _mut=mutate):
                        data = _orig(path)
                        if path == _rt:
                            _cnt["runtime"] += 1
                            if _cnt["runtime"] == 2:
                                mutated = json.loads(json.dumps(data))
                                _mut(mutated)
                                return mutated
                        return data

                    with patch.object(r, "read", racing_switch_read), \
                         patch.object(r.subprocess, "run") as proc_run:
                        with self.assertRaisesRegex(r.Hold, expected_msg):
                            r.native_switch(active, self.sha, {})
                        proc_run.assert_not_called()
                    self.assertEqual(read_count["runtime"], 2)
                    self.assertFalse(hold_path.exists())

            # Live status_command_runtime_record_from_env records include remote and base_ref.
            with self.subTest(phase=phase, extra_live_health_fields=True):
                promo = self._terminal_promotion(
                    active_sha, phase=phase,
                    incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
                )
                live_health_runtime = dict(
                    self._runtime_id(active_sha),
                    remote=r.REPO,
                    base_ref="origin/dev",
                )
                active, _, _, _ = self._setup_healthy_env(
                    active_sha, promo, health_runtime=live_health_runtime,
                )
                self.assertEqual(r.healthy()[0], active)
                self.assertEqual(r.ready(active, self.sha)["mode"], "idle")

    def test_preserved_protections_under_rolled_back(self):
        promo = self._terminal_promotion(
            self.real_incumbent, phase="rolled_back",
            incumbent_sha=self.real_incumbent, candidate_sha=self.real_candidate,
        )
        # Both pause files block guards()/ready().
        for pause_path in r.PAUSES:
            with self.subTest(pause=pause_path.name):
                active, _, payload, _ = self._setup_healthy_env(self.real_incumbent, promo)
                pause_path.touch()
                try:
                    with self.assertRaisesRegex(r.Hold, "operator pause"):
                        r.guards(payload, self.real_incumbent, self.sha)
                    with self.assertRaisesRegex(r.Hold, "operator pause"):
                        r.ready(active, self.sha)
                finally:
                    pause_path.unlink()

        # hold.json blocks plan().
        with self.subTest("hold_json"):
            self._setup_healthy_env(self.real_incumbent, promo)
            self.bind("staging", Mock())
            (r.STATE / "hold.json").write_text("{}")
            try:
                with self.assertRaisesRegex(r.Hold, "prior attempt requires operator inspection"):
                    r.plan()
            finally:
                (r.STATE / "hold.json").unlink()

        # Process/health/watchdog/crontab checks remain enforced under rolled_back.
        for label, kw, expected in [
            ("lifecycle_stopped", dict(lifecycle="stopped"), "native health or projection not current"),
            ("stale_heartbeat", dict(heartbeat_delta=600), "native health or projection not current"),
            ("loop_error", dict(last_loop_error="boom"), "native health or projection not current"),
            ("health_false", dict(health_ok=False), "native health or projection not current"),
            ("projection_false", dict(projection_ok=False), "native health or projection not current"),
            ("not_caught_up", dict(caught_up=False), "native health or projection not current"),
            ("watchdog_inactive", dict(watchdog_active=False), "watchdog or auto-integrator binding"),
            ("watchdog_unbound", dict(watchdog_bound=False), "watchdog or auto-integrator binding"),
            ("cron_unbound", dict(cron_bound=False), "watchdog or auto-integrator binding"),
        ]:
            with self.subTest(health_guard=label):
                self._setup_healthy_env(self.real_incumbent, promo, **kw)
                with self.assertRaisesRegex(r.Hold, expected):
                    r.healthy()

        # PID / HEAD mismatch remain enforced.
        with self.subTest("git_head_mismatch"):
            self._setup_healthy_env(self.real_incumbent, promo)
            self.bind("git", Mock(return_value=self.real_candidate))
            with self.assertRaisesRegex(r.Hold, "supervisor process mismatch"):
                r.healthy()
        with self.subTest("pid_mismatch"):
            _, runtime_path, payload, cmd = self._setup_healthy_env(self.real_incumbent, promo)
            payload["supervisor"]["pid"] = 999999
            runtime_path.write_text(json.dumps(payload))
            with self.assertRaisesRegex(r.Hold, "supervisor process mismatch"):
                r.healthy()

        # Promotion tooling drift in native_switch and separate control change in candidates().
        with self.subTest("promotion_tooling_drift_9502"):
            active, _, _, _ = self._setup_healthy_env(self.real_incumbent, promo)
            def drift_git(*args, **kw):
                if args[0] == "rev-parse" and args[1] == f"{self.real_candidate}:scripts/promote_supervisor_runtime.py":
                    return "b" * 40
                return "a" * 40
            self.bind("git", Mock(side_effect=drift_git))
            with self.assertRaisesRegex(r.Hold, "promotion tooling drift"):
                r.native_switch(active, self.real_candidate, {})

        with self.subTest("separate_control_change_9502"):
            self.bind("git", Mock(side_effect=lambda *args, **kw: (
                self.real_candidate if args[0] == "rev-list" else self.real_incumbent
            )))
            self.bind("changed", Mock(return_value={"scripts/promote_supervisor_runtime.py"}))
            with self.assertRaisesRegex(r.Hold, "separate control change"):
                r.candidates(self.real_incumbent, self.real_candidate)


if __name__ == "__main__":
    unittest.main()
