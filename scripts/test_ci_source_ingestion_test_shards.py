import contextlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from scripts import ci_source_ingestion_test_shards as sh


class ShardPlanTests(unittest.TestCase):
    FILES = [f"services/source_ingestion/tests/test_{c}.py" for c in "abcdefghij"]

    def test_plan_is_deterministic_and_complete(self):
        w = {self.FILES[0]: 100.0, self.FILES[1]: 90.0, self.FILES[2]: 10.0}
        a = sh.plan_shards(self.FILES, 4, w)
        self.assertEqual(a, sh.plan_shards(list(reversed(self.FILES)), 4, w))
        flat = [f for b in a for f in b]
        self.assertEqual(sorted(flat), sorted(self.FILES))
        self.assertEqual(len(flat), len(set(flat)))

    def test_heavy_files_do_not_share_a_shard(self):
        w = {self.FILES[0]: 100.0, self.FILES[1]: 90.0}
        a = sh.plan_shards(self.FILES, 4, w)
        shard_of = {f: i for i, b in enumerate(a) for f in b}
        self.assertNotEqual(shard_of[self.FILES[0]], shard_of[self.FILES[1]])

    def test_slow_test_guard_names_the_test(self):
        xml = ('<testsuites><testsuite time="9"><testcase classname="m.t" name="fast" time="1.0"/>'
               '<testcase classname="m.t" name="slow" time="400.0"/></testsuite></testsuites>')
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "j.xml"
            p.write_text(xml)
            slow = sh.slow_tests([str(p)], 300.0)
        self.assertEqual(slow, [("m.t::slow", 400.0)])

    def test_checked_in_weights_balance_the_real_files(self):
        files = sorted({os.path.relpath(p, sh.REPO_ROOT)
                        for p in (sh.REPO_ROOT / "services/source_ingestion").rglob("test_*.py")})
        plan = sh.plan_shards(files, sh.DEFAULT_SHARDS)
        self.assertEqual(plan, sh.plan_shards(files[::-1], sh.DEFAULT_SHARDS))
        self.assertEqual(sorted(f for b in plan for f in b), files)
        loads = [sum(sh.FILE_WEIGHTS.get(f, sh.DEFAULT_WEIGHT) for f in b) for b in plan]
        self.assertLess(max(loads), 1.05 * sum(loads) / len(loads))

    def test_default_total_limit_leaves_room_before_the_step_limit(self):
        workflow = (sh.REPO_ROOT / ".github/workflows/branch-ci.yml").read_text()
        step = workflow.split("- name: Run source ingestion tests", 1)[1]
        step_limit = 60 * int(re.search(r"timeout-minutes: (\d+)", step).group(1))
        self.assertLessEqual(sh.DEFAULT_MAX_TOTAL_SECONDS + sh.STOP_GRACE_SECONDS + 60, step_limit)


class RunnerTests(unittest.TestCase):
    """Drive main() against a small throwaway tree."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tests = self.root / "services/source_ingestion/tests"
        self.tests.mkdir(parents=True)
        for patcher in (mock.patch.object(sh, "REPO_ROOT", self.root),
                        mock.patch.object(sh, "STOP_GRACE_SECONDS", 5.0),
                        mock.patch.object(tempfile, "tempdir", str(self.root))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, name, body):
        (self.tests / name).write_text(textwrap.dedent(body))

    def run_main(self, *argv):
        out = io.StringIO()
        report = self.root / "report.json"
        with contextlib.redirect_stdout(out):
            rc = sh.main(["--shards", "2", "--report", str(report), *argv])
        return rc, out.getvalue(), json.loads(report.read_text())

    def run_limited(self, *names):
        # Collection is stubbed so the limit covers only the shards.
        counts = {f"services/source_ingestion/tests/{n}": 1 for n in names}
        with mock.patch.object(sh, "collect", return_value=counts):
            return self.run_main("--max-total-seconds", "15")

    def test_normal_run_passes_and_runs_every_test_once(self):
        # Check isolation during collection as well as in each shard. Service
        # fixtures must still load without the cross-service import harness.
        (self.root / "conftest.py").write_text("raise AssertionError('loaded root harness')")
        self.write("conftest.py", """
            import os, pytest
            assert "PANTHEON_TASK_STATE_STORE_MODE" not in os.environ
            assert "PANTHEON_TASK_STATE_EVENT_LOG" not in os.environ

            @pytest.fixture
            def data_dir():
                return os.environ["SOURCE_INGEST_DATA_DIR"]
        """)
        self.write("test_a.py", "def test_1(data_dir): assert data_dir.endswith('data-0')\ndef test_2(): pass\n")
        self.write("test_b.py", "def test_3(data_dir): assert data_dir.endswith('data-1')\n")
        bindings = {"PANTHEON_TASK_STATE_STORE_MODE": "authoritative", "PANTHEON_TASK_STATE_EVENT_LOG": "live"}
        with mock.patch.dict(os.environ, bindings):
            rc, out, report = self.run_main()
            self.assertEqual(os.environ["PANTHEON_TASK_STATE_EVENT_LOG"], "live")
        self.assertEqual(rc, 0, out)
        self.assertEqual((report["collected"], report["ran"], report["unfinished_shards"]), (3, 3, []))
        self.assertIn("all shards finished", out)
        self.assertEqual(sorted(report["per_file_seconds"]),
                         ["services/source_ingestion/tests/test_a.py", "services/source_ingestion/tests/test_b.py"])

    def test_count_mismatch_still_fails(self):
        self.write("test_a.py", "def test_1(): pass\n")
        with mock.patch.object(sh, "collect", return_value={"services/source_ingestion/tests/test_a.py": 2}):
            rc, out, _ = self.run_main()
        self.assertEqual(rc, 1)
        self.assertIn("collected 2 tests but shards ran 1", out)

    def test_total_limit_prints_logs_names_unfinished_shards_and_fails(self):
        self.write("test_a.py", "def test_ok(): pass\n")
        self.write("test_b.py", """
            import subprocess, sys, time
            from pathlib import Path
            def test_stuck():
                child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
                Path(__file__).with_name("child.pid").write_text(str(child.pid))
                print("reached the stuck test")
                time.sleep(600)
        """)
        rc, out, report = self.run_limited("test_a.py", "test_b.py")
        self.assertEqual(rc, 1)
        self.assertEqual(report["unfinished_shards"], [1])
        self.assertRegex(out, r"shard 0 \(exit 0")
        self.assertRegex(out, r"shard 1 \(UNFINISHED")
        self.assertIn("KeyboardInterrupt", out)  # tail of the unfinished shard's log
        self.assertIn("ERROR: shard 1 did not finish; its files: services/source_ingestion/tests/test_b.py", out)
        self.assert_gone(int((self.tests / "child.pid").read_text()))

    def test_shard_that_ignores_the_interrupt_is_killed(self):
        self.write("test_a.py", """
            import signal, time
            def test_deaf():
                signal.signal(signal.SIGINT, signal.SIG_IGN)
                time.sleep(600)
        """)
        with mock.patch.object(sh, "STOP_GRACE_SECONDS", 1.0):
            rc, out, report = self.run_limited("test_a.py")
        self.assertEqual(rc, 1)
        self.assertEqual(report["shards"][0]["exit"], -signal.SIGKILL)
        self.assertIn("did not finish", out)

    def test_terminated_runner_leaves_no_shard_behind(self):
        self.write("test_a.py", """
            import os, time
            from pathlib import Path
            def test_slow():
                Path(__file__).with_name("shard.pid").write_text(str(os.getpid()))
                time.sleep(600)
        """)
        code = ("import sys; from pathlib import Path; from scripts import ci_source_ingestion_test_shards as s; "
                "s.REPO_ROOT = Path(sys.argv[1]); s.main(['--shards', '1'])")
        repo = Path(__file__).resolve().parent.parent
        runner = subprocess.Popen([sys.executable, "-c", code, str(self.root)], cwd=repo,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(runner.kill)
        pid_file = self.tests / "shard.pid"
        end = time.monotonic() + 30
        while not (pid_file.exists() and pid_file.read_text()) and time.monotonic() < end:
            time.sleep(0.1)
        runner.terminate()
        self.assertEqual(runner.wait(timeout=20), 143)
        self.assert_gone(int(pid_file.read_text()))

    def assert_gone(self, pid):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                    return
            except (FileNotFoundError, ProcessLookupError):
                return
            time.sleep(0.1)
        self.fail(f"process {pid} is still running")


if __name__ == "__main__":
    unittest.main()
