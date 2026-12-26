import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, Mock

import rollout as r


class TestRollout(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name).resolve()
        for name, value in {
            "STAGE": self.tmp / "dev-root", "STATE": self.tmp,
            "PAUSES": (self.tmp / "pause", self.tmp / "shared-pause"),
        }.items():
            self.bind(name, value)
        self.old, self.sha, self.head = "1"*40, "2"*40, "3"*40
        self.task = "DISPATCH-T"
        self.review = dict(pr=7, head_branch="task/" + self.task, base="dev", head_sha=self.head)
        self.fact = dict(status="done", terminal_outcome="completed", generation=1)
        self.board = dict(tasks=[], terminal_facts={self.task: self.fact.copy()})
        self.archive = dict(task_id=self.task, terminal_status="done", terminal_outcome="completed",
                            task=dict(self.fact, id=self.task, owner="A", reviewer="B",
                                      integration_receipt=dict(task_generation=1,
                                          source="canonical_auto_integrator", result="landed",
                                          repository=r.REPO, target_branch="dev",
                                          merge_commit_sha=self.sha, head_sha=self.head, pr=7),
                                      github_review_bridge=dict(self.review, decision="approve",
                                          actor="B", mode="pull_request_review", github_review_id=3,
                                          repository=r.REPO, review_proof_ref="refs/tags/pantheon-review/approve/"+self.head),
                                      delivery_binding=dict(self.review, required_merge_method="MERGE"),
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

    def archived(self):
        return r.archived(self.task, self.sha, 7, self.head, self.archive, self.board)

    def ci(self):
        return r.checks(7, self.task, self.sha, self.head, self.snapshot, self.policy)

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
        status = dict(promotion={"phase": "ready"}, watchdog={}, host_storage={"low": False}, workers={})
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

    def test_candidate_changed(self):
        self.bind("native_switch", Mock())
        with self.assertRaises(r.Hold):
            r.promote(self.tmp, {"candidate": self.old}, self.sha)
        r.native_switch.assert_not_called()

    def test_revocation_during_staging(self):
        self.bind("ready", Mock())
        self.bind("verify_change", Mock(side_effect=[dict(merge=self.sha), r.Hold("review withdrawn")]))
        self.bind("integration_clone", Mock())
        self.bind("native_switch", Mock())
        with self.assertRaises(r.Hold):
            r.promote(self.tmp, {"candidate": self.sha}, self.sha)
        r.native_switch.assert_not_called()

    def test_new_process_without_its_first_report_is_awaited(self):
        """Its timestamps are empty until the first loop ends. That once turned a finished switch into a hold."""
        new = self.tmp / self.sha
        for name, value in dict(ready=None, integration_clone=None, native_switch=None, tip="t", git=self.sha,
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
        self.bind("ready", Mock())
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


if __name__ == "__main__":
    unittest.main()
