"""Tests for the worker sandbox's Git and temporary directory mounts."""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_P = os.path.join(os.path.dirname(__file__), "worker_runner.py")
_spec = importlib.util.spec_from_file_location("worker_runner", _P)
wr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wr)
from rewrite import worker_workspace as ww


class LeasedGitRefWritabilityTests(unittest.TestCase):
    """Only the leased task's own branch and its -v<N> replacements are writable."""

    def _git(self, *args: str, cwd: Path) -> None:
        subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@example.invalid",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@example.invalid",
            },
        )

    def _read_only_refs(self, attached: str) -> set[str]:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            self._git("init", "-q", "-b", "dev", cwd=repo)
            self._git("commit", "-q", "--allow-empty", "-m", "base", cwd=repo)
            for branch in (
                "task/ABC-001",
                "task/ABC-001-v2",
                "task/ABC-001-v3",
                "task/ABC-001-vnext",
                "task/ABC-0011",
                "task/OTHER-001",
            ):
                self._git("branch", branch, cwd=repo)
            workspace = Path(tmp) / "leased"
            self._git("worktree", "add", "-q", str(workspace), attached, cwd=repo)
            bwrap_cmd: list[str] = []
            wr._append_leased_git_metadata_mounts(bwrap_cmd, workspace)
            heads = (repo / ".git" / "refs" / "heads").resolve()
            return {
                Path(bwrap_cmd[index + 1]).relative_to(heads).as_posix()
                for index, arg in enumerate(bwrap_cmd)
                if arg == "--ro-bind"
                and Path(bwrap_cmd[index + 1]).is_relative_to(heads)
            }

    def test_versioned_replacement_branches_of_the_leased_task_are_writable(self) -> None:
        for attached in ("task/ABC-001", "task/ABC-001-v2"):
            with self.subTest(attached=attached):
                self.assertEqual(
                    self._read_only_refs(attached),
                    {"dev", "task/ABC-001-vnext", "task/ABC-0011", "task/OTHER-001"},
                )


class WorkerTempSandboxTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.runtime = self.base / "runtime"
        self.runtime.mkdir()
        self.default = self.base / "default"
        self.custom = self.base / ".cache" / "custom"
        self.enterContext(mock.patch.object(ww, "DEFAULT_WORKER_TEMP_ROOT", str(self.default)))
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.base), ww.WORKER_TEMP_ROOT_ENV: str(self.custom),
        }, clear=True))

    def _mounts(self, temp: Path) -> list[str]:
        return wr.bind_worker_sandbox(
            ["true"], self.runtime, sandbox_binary="/bin/true", worker_temp_dir=temp,
        )

    def test_required_mounts_after_cache_but_no_arbitrary_parent_bind(self) -> None:
        own = ww.create_worker_temp_dir("own", 111)
        cmd = self._mounts(own)
        sealed = cmd.index(str(self.custom))
        writable = cmd.index(str(own))
        self.assertLess(cmd.index(str(self.custom.parent)), sealed)
        self.assertLess(sealed, writable)
        self.assertEqual(cmd[sealed - 1], "--ro-bind")
        self.assertEqual(cmd[writable - 1], "--bind")
        scratch = self.base / "scratch"
        scratch.mkdir()
        cmd = self._mounts(scratch)
        self.assertEqual(cmd[cmd.index(str(scratch)) - 1], "--bind-try")
        self.assertNotIn(str(self.base), cmd)
        for shared in ("/tmp", "/var/tmp"):
            if shared in cmd:
                self.assertEqual(cmd[cmd.index(shared) - 1], "--bind-try")

    def test_never_reopen_symlink_missing_child_or_shared_root(self) -> None:
        own = ww.create_worker_temp_dir("own", 111)
        link = self.custom / "222-link"
        link.symlink_to(own)
        for invalid in (link, self.custom / "333-missing"):
            with self.assertRaises(RuntimeError):
                self._mounts(invalid)
        for shared in (self.base, Path("/tmp")):
            with mock.patch.dict(os.environ, {ww.WORKER_TEMP_ROOT_ENV: str(shared)}):
                with self.assertRaises(RuntimeError):
                    self._mounts(own)

    @unittest.skipUnless(shutil.which("bwrap"), "requires bubblewrap")
    def test_cleared_environment_cannot_sweep_or_modify_siblings(self) -> None:
        probe = subprocess.run(
            ["bwrap", "--unshare-pid", "--ro-bind", "/", "/", "--proc", "/proc", "true"],
            capture_output=True, text=True, timeout=10,
        )
        if probe.returncode:
            self.skipTest(probe.stderr)
        for root in (self.default, self.custom):
            with self.subTest(root=root):
                os.environ[ww.WORKER_TEMP_ROOT_ENV] = "" if root == self.default else str(root)
                own = ww.create_worker_temp_dir("own", 111)
                sibling = ww.create_worker_temp_dir("live", 222)
                (sibling / "marker").write_text("live")
                (own / "alias").symlink_to(root)
                cmd = wr.bind_worker_sandbox(
                    ["/usr/bin/env", "-i", "PATH=/usr/bin:/bin", f"HOME={self.base}",
                     f"TMPDIR={own}", sys.executable, "-B", "-c", _TEMP_PROBE,
                     str(wr.THIS_DIR), str(self.default)],
                    self.runtime, worker_temp_dir=own,
                )
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((sibling / "marker").read_text(), "live")
                self.assertTrue((own / "repo" / ".git").is_dir())
                self.assertTrue(ww.remove_worker_temp_dir(own))


_TEMP_PROBE = """
import errno, os, shutil, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from rewrite import worker_workspace as ww
ww.DEFAULT_WORKER_TEMP_ROOT = sys.argv[2]
own = Path(os.environ["TMPDIR"])
sibling = own.parent / "222-live"
assert ww.WORKER_TEMP_ROOT_ENV not in os.environ
for root in (None, own.parent, own / "alias"):
    assert ww.prune_orphan_worker_temp(root, is_alive=lambda *_: False) == []
for mutate in (
    lambda: (sibling / "marker").write_text("lost"),
    lambda: (ww.worker_temp_root() / "222-live" / "marker").write_text("lost"),
    lambda: (own / "alias" / sibling.name / "marker").unlink(),
    lambda: sibling.rename(own.parent / "renamed"),
    lambda: (own.parent / "new").mkdir(),
):
    try:
        mutate()
    except OSError as exc:
        assert exc.errno == errno.EROFS, exc
    else:
        raise AssertionError("unexpected write to shared worker temp")
assert Path(subprocess.check_output(["mktemp"], text=True).strip()).parent == own
subprocess.run(["git", "init", "-q", own / "repo"], check=True)
if shutil.which("cc"):
    subprocess.run(["cc", "-x", "c", "-c", "-", "-o", own / "test.o"],
                   input=b"int x;", check=True)
"""


class WorkerChildEnvTests(unittest.TestCase):
    def test_child_env_carries_canonical_agent_and_private_temp(self) -> None:
        env = wr.build_worker_child_env(
            {"PANTHEON_WORKER_AGENT": "Other", "X": "1"}, Path("/tmp/wt"), "Claude"
        )
        self.assertEqual(env["PANTHEON_WORKER_AGENT"], "Claude")
        self.assertEqual({env[k] for k in ("TMPDIR", "TMP", "TEMP")}, {"/tmp/wt"})
        self.assertEqual(env["X"], "1")


if __name__ == "__main__":
    unittest.main()
