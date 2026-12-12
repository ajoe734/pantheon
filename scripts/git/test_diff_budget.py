#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import diff_budget

CONFIG = {
    "branch_workflow": {
        "diff_budget": {
            "evidence_max_added_lines": 400,
        }
    }
}


def f(path: str, added: int, deleted: int) -> dict:
    return {"filename": path, "additions": added, "deletions": deleted}


class ClassifyTest(unittest.TestCase):
    def test_classes(self) -> None:
        cases = {
            "services/control-plane/bff/main.py": diff_budget.PRODUCTION,
            ".orchestrator/supervisor.py": diff_budget.PRODUCTION,
            "services/control-plane/bff/tests/test_x.py": diff_budget.TEST,
            "scripts/git/test_diff_budget.py": diff_budget.TEST,
            "services/x/conftest.py": diff_budget.TEST,
            "web/src/a.spec.ts": diff_budget.TEST,
            "docs/deployment/evidence/T-1/evidence.json": diff_budget.DOCS,
            "services/x/README.md": diff_budget.DOCS,
            "ai-task-archive/tasks/T-1.json": diff_budget.DOCS,
        }
        for path, expected in cases.items():
            self.assertEqual(diff_budget.classify(path), expected, path)


class EvidenceCapTest(unittest.TestCase):
    def test_unclassified_task_only_gets_evidence_cap(self) -> None:
        summary_ok = diff_budget.summarize([f("svc/a.py", 5000, 0)])
        self.assertEqual(diff_budget.violations(summary_ok, CONFIG, label="T-1"), [])

        summary_bad = diff_budget.summarize([f("docs/deployment/evidence/T-1/evidence.json", 401, 0)])
        problems = diff_budget.violations(summary_bad, CONFIG, label="T-1")
        self.assertTrue(any("cap 400" in p for p in problems))

    def test_missing_line_counts_fail_closed(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            diff_budget.summarize([{"filename": "svc/a.py"}])
        self.assertIn("line counts unavailable", str(ctx.exception))


class CliTest(unittest.TestCase):
    def test_cli_reports_and_enforces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git = lambda *a: subprocess.run(["git", *a], cwd=root, check=True, capture_output=True)
            git("init", "-q")
            git("config", "user.email", "t@example.com")
            git("config", "user.name", "t")
            (root / "svc").mkdir()
            (root / "svc" / "a.py").write_text("x\n" * 10)
            git("add", ".")
            git("commit", "-qm", "base")
            (root / "svc" / "a.py").write_text("x\n" * 2)
            (root / "svc" / "tests").mkdir()
            (root / "svc" / "tests" / "test_a.py").write_text("y\n" * 4)
            git("add", ".")
            git("commit", "-qm", "head")
            config = root / "config.json"
            config.write_text(json.dumps(CONFIG))
            summary = root / "summary.md"
            argv = ["--base", "HEAD~1", "--head", "HEAD", "--config", str(config), "--summary", str(summary)]
            cwd = Path.cwd()
            try:
                os.chdir(root)
                self.assertEqual(diff_budget.main(argv), 0)
                self.assertIn("| production | +0 | -8 | -8 |", summary.read_text())
                evidence_dir = root / "docs" / "deployment" / "evidence" / "T-1"
                evidence_dir.mkdir(parents=True)
                (evidence_dir / "evidence.json").write_text("z\n" * 401)
                git("add", ".")
                git("commit", "-qm", "add evidence over cap")
                self.assertEqual(
                    diff_budget.main(["--base", "HEAD~1", "--head", "HEAD", "--config", str(config)]),
                    1,
                )
            finally:
                os.chdir(cwd)


class PromoteBudgetTest(unittest.TestCase):
    promote = "promote/v2026.12.11.12"
    evidence = "docs/deployment/evidence/PERSONA-TOOL-P0-B-20261201/evidence.json"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git("init", "-q", "-b", "master")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.git("commit", "--allow-empty", "-qm", "base")
        self.git("checkout", "-qb", "dev")
        (self.root / self.evidence).parent.mkdir(parents=True)
        (self.root / "config.json").write_text(json.dumps(CONFIG))

    def git(self, *args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()

    def merge_to_dev(self, number: int, lines: int) -> str:
        branch = f"task/PERSONA-TOOL-P0-B-{number}"
        self.git("checkout", "-qb", branch)
        with (self.root / self.evidence).open("a") as handle:
            handle.writelines(f"{number}-{i}\n" for i in range(lines))
        self.git("add", self.evidence)
        self.git("commit", "-qm", "append evidence")
        self.git("checkout", "-q", "dev")
        self.git("merge", "--no-ff", "-qm", f"Merge pull request #{number} from ajoe734/{branch}", branch)
        return self.git("rev-parse", "HEAD")

    def publish(self) -> None:
        self.git("branch", "publish/v2026.12.11.12", "dev")
        self.git("checkout", "-qb", self.promote, "master")
        self.git("merge", "--no-ff", "-qm", "promote: v2026.12.11.12", "publish/v2026.12.11.12")
        self.git("checkout", "-qb", "test-merge", "master")
        self.git("merge", "--no-ff", "-qm", "Merge promote head into master", self.promote)

    def budget(
        self, base="master", head="test-merge", event="pull_request", branch=promote
    ) -> subprocess.CompletedProcess[str]:
        sha = self.git("rev-parse", head)
        env = dict(
            os.environ,
            GITHUB_EVENT_NAME=event,
            GITHUB_SHA=sha,
            GITHUB_BASE_REF=base if event == "pull_request" else "",
            GITHUB_HEAD_REF=branch if event == "pull_request" else "",
            GITHUB_REF_NAME="8823/merge" if event == "pull_request" else branch,
        )
        return subprocess.run(
            [sys.executable, diff_budget.__file__, "--base", self.git("rev-parse", base),
             "--head", sha, "--config", "config.json", "--summary", "summary.md"],
            cwd=self.root, env=env, capture_output=True, text=True,
        )

    def test_promote_checks_each_merge_and_keeps_cumulative_table(self) -> None:
        self.merge_to_dev(8242, 300)
        self.merge_to_dev(8336, 300)
        self.publish()
        result = self.budget()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| docs/evidence | +600 | -0 | +600 |", result.stdout)
        self.assertIn(result.stdout, (self.root / "summary.md").read_text())
        dispatch = self.budget("master", self.promote, "workflow_dispatch")
        self.assertEqual(dispatch.returncode, 0, dispatch.stderr)
        self.assertEqual(dispatch.stdout, result.stdout)
        for other in (self.budget(branch="hotfix/evidence"), self.budget("master", "dev", "push", "dev")):
            self.assertEqual(other.returncode, 1)
            self.assertIn("adds 600 lines (cap 400)", other.stderr)

    def test_one_over_cap_dev_merge_fails_promotion(self) -> None:
        bad = self.merge_to_dev(8242, 401)
        self.publish()
        result = self.budget()
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"{bad} Merge pull request #8242", result.stderr)
        self.assertIn("adds 401 lines (cap 400)", result.stderr)

    def test_update_branch_keeps_original_publish_change_in_both_checks(self) -> None:
        bad = self.merge_to_dev(8242, 401)
        self.publish()
        self.git("tag", "-a", "release/v2026.12.11.12", "-m", "publish snapshot", "dev")
        self.git("branch", "-d", "publish/v2026.12.11.12")
        self.git("checkout", "-q", "master")
        (self.root / "hotfix.py").write_text("fixed = True\n")
        self.git("add", "hotfix.py")
        self.git("commit", "-qm", "hotfix on master")
        self.git("update-ref", "refs/remotes/origin/master", "master")
        self.git("checkout", "-q", self.promote)
        self.git("merge", "--no-ff", "-qm", "Merge master into promote", "master")
        self.git("checkout", "-qB", "test-merge", "master")
        self.git("merge", "--no-ff", "-qm", "Merge updated promote head", self.promote)

        pr = self.budget()
        dispatch = self.budget(f"{self.promote}~1", self.promote, "workflow_dispatch")
        self.assertIn("| docs/evidence | +401 | -0 | +401 |", pr.stdout)
        self.assertIn("| production | +1 | -0 | +1 |", dispatch.stdout)
        for event, result in (("pull_request", pr), ("workflow_dispatch", dispatch)):
            with self.subTest(event=event):
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"{bad} Merge pull request #8242", result.stderr)
                self.assertIn("adds 401 lines (cap 400)", result.stderr)

    def test_missing_or_wrong_version_snapshot_fails_closed(self) -> None:
        self.merge_to_dev(8242, 300)
        self.publish()
        wrong_version = "promote/v2026.12.11.13"
        missing = self.budget(branch=wrong_version)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("v2026.12.11.13", missing.stderr)
        self.git("tag", "release/v2026.12.11.13", "master")
        mismatch = self.budget(branch=wrong_version)
        self.assertEqual(mismatch.returncode, 1)
        self.assertIn("v2026.12.11.13", mismatch.stderr)

    def test_remote_publish_ref_and_empty_range(self) -> None:
        self.merge_to_dev(8242, 300)
        self.publish()
        self.git("update-ref", "refs/remotes/origin/publish/v2026.12.11.12", "dev")
        self.git("branch", "-d", "publish/v2026.12.11.12")
        result = self.budget()
        self.assertEqual(result.returncode, 0, result.stderr)

        self.git("checkout", "-q", "master")
        self.git("merge", "--no-ff", "-qm", "snapshot already promoted", "dev")
        self.git("checkout", "-qB", "test-merge", "master")
        self.git("merge", "--no-ff", "-qm", "Merge stale promote head", self.promote)
        for result in (self.budget(), self.budget(f"{self.promote}~1", self.promote, "workflow_dispatch")):
            self.assertEqual(result.returncode, 1)
            self.assertIn("empty promote range", result.stderr)

    def test_direct_dev_change_after_empty_commit_is_checked(self) -> None:
        self.git("commit", "--allow-empty", "-qm", "empty checkpoint")
        (self.root / self.evidence).write_text("x\n" * 401)
        self.git("add", self.evidence)
        self.git("commit", "-qm", "direct evidence update")
        bad = self.git("rev-parse", "HEAD")
        self.publish()
        result = self.budget()
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"{bad} direct evidence update", result.stderr)

    def test_over_cap_merge_identified_even_after_removal(self) -> None:
        bad = self.merge_to_dev(8242, 401)
        self.git("rm", "-q", self.evidence)
        self.git("commit", "-qm", "remove evidence")
        self.publish()
        for result in (self.budget(), self.budget("master", self.promote, "workflow_dispatch")):
            self.assertEqual(result.returncode, 1)
            self.assertIn(f"{bad} Merge pull request #8242", result.stderr)
            self.assertIn(f"'{self.evidence}' adds 401 lines (cap 400)", result.stderr)

    def test_excludes_changes_already_reachable_through_master_merge(self) -> None:
        self.merge_to_dev(8242, 401)
        self.git("checkout", "-q", "master")
        self.git("merge", "--no-ff", "-qm", "previous promotion", "dev")
        self.git("checkout", "-q", "dev")
        self.merge_to_dev(8336, 400)
        self.publish()
        result = self.budget()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| docs/evidence | +400 | -0 | +400 |", result.stdout)

    def test_dev_pr_still_enforces_cap(self) -> None:
        self.git("checkout", "-qb", "task/evidence")
        (self.root / self.evidence).write_text("x\n" * 401)
        self.git("add", self.evidence)
        self.git("commit", "-qm", "append evidence")
        self.git("checkout", "-qb", "test-merge", "dev")
        self.git("merge", "--no-ff", "-qm", "Merge task into dev", "task/evidence")
        for branch in ("task/evidence", self.promote):
            result = self.budget("dev", branch=branch)
            self.assertEqual(result.returncode, 1)
            self.assertIn("adds 401 lines (cap 400)", result.stderr)


if __name__ == "__main__":
    unittest.main()
