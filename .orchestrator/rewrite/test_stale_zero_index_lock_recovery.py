"""Exhaustive stale 0-byte index.lock recovery tests (SUP-STALE-ZERO-INDEX-LOCK-RECOVERY-20261230).

Zero-overlap split from .orchestrator/rewrite/test_worker_workspace.py so the
stale 0-byte index.lock suite runs in CI shard 1 instead of pushing shard 2's
test_worker_workspace.py over the 600s sweep timeout.
"""
from __future__ import annotations

import copy
import fcntl
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))


_SCANDIR_AUDIT_CALLBACKS: list = []
_SCANDIR_AUDIT_HOOK_INSTALLED = False


def _register_scandir_audit_callback(callback):
    global _SCANDIR_AUDIT_HOOK_INSTALLED
    if not _SCANDIR_AUDIT_HOOK_INSTALLED:
        def _dispatch(event, args):
            if event != "os.scandir":
                return
            for cb in list(_SCANDIR_AUDIT_CALLBACKS):
                cb(args)
        sys.addaudithook(_dispatch)
        _SCANDIR_AUDIT_HOOK_INSTALLED = True
    _SCANDIR_AUDIT_CALLBACKS.append(callback)


def _unregister_scandir_audit_callback(callback):
    try:
        _SCANDIR_AUDIT_CALLBACKS.remove(callback)
    except ValueError:
        pass


class StaleZeroIndexLockRecoveryTests(unittest.TestCase):
    """Isolated stale 0-byte index.lock recovery, race, and watch tests."""

    def setUp(self):
        import test_supervisor as integration

        self.module = integration.worker_workspace
        self.fixture = integration.LostLeaseWorkspaceRecoveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        directory = tempfile.TemporaryDirectory(prefix="review lock ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo, self.task, self.state, self.workspace = self.fixture._started_workspace(self.root)
        self.config = self.fixture.config
        (self.workspace / "中文路徑").write_bytes(b"unchanged")
        self.git("add", ".")
        self.git("commit", "-m", "parent with Unicode path")
        self.source = self.workspace / "AI_COLLABORATION_GUIDE.md"
        self.source.write_bytes(b"candidate\n")
        (self.workspace / "new file").write_bytes(b"new\n")
        self.git("add", ".")
        self.git("commit", "-m", "candidate")
        self.head = self.git("rev-parse", "HEAD")
        self.git("read-tree", "HEAD^")
        self.index = Path(self.git("rev-parse", "--absolute-git-dir")) / "index"
        self.original = self.index.read_bytes()
        self.lock = self.index.with_name("index.lock")
        self.lock.touch()
        self.task.update(status="review", delivery_binding=integration.review_admission_binding(
            head_sha=self.head,
        ))
        self.task["delivery_binding"]["base_sha"] = self.git("rev-parse", "HEAD^")
        self.fixture._seed_status(self.config, self.task)
        self.event = "evt-review"
        self.state["queue"]["events"][self.event] = {
            "status": "pending",
            "intent": {
                "task_id": self.task["id"], "task_generation": self.task["generation"],
                "reason": self.module.REASON_REVIEW_READY, "target_agent": "codex2",
                "metadata": {"task": self.task},
            },
        }
        self.leases = self.state["worker_worktrees"]["leases"]

        # Exercise the real proc entries of this process and all its children.
        # Unrelated runner services may deny cwd access even for the same uid.
        # The separate host probe above intentionally has no such boundary.
        iterdir = Path.iterdir

        def fixture_iterdir(path):
            if path != Path("/proc"):
                return iterdir(path)
            children = Path("/proc/thread-self/children").read_text().split()
            return (path / pid for pid in [str(os.getpid()), *children])

        self.enterContext(mock.patch.object(Path, "iterdir", fixture_iterdir))

    def git(self, *args):
        return self.fixture._git(self.workspace, *args)

    def prepare(self):
        return self.fixture._prepare(
            self.config, self.state, self.task, agent_id="codex2",
            reason=self.module.REASON_REVIEW_READY, queue_event_id=self.event,
        )

    def refused(self, reason, *, locked=True):
        before = self.index.read_bytes()
        lock_stat = self.lock.lstat() if locked else None
        previous = dict(self.leases[self.task["id"]])
        ok, error, request = self.prepare()
        self.assertFalse(ok, error)
        self.assertIn(reason, error)
        self.assertNotIn("workspace_path", request.metadata)
        self.assertEqual(self.leases[self.task["id"]], previous)
        self.assertEqual(self.index.read_bytes(), before)
        if lock_stat:
            self.assertEqual(self.lock.lstat().st_ino, lock_stat.st_ino)
        else:
            self.assertFalse(self.lock.exists())

    @contextmanager
    def nondumpable(self, *fds, git=False):
        # Inherit descriptors without leaking the target path via argv or cwd.
        executable = Path(sys.executable)
        if git:
            # A bare argv[0] of "git" makes Python resolve its library prefix
            # relative to the runner's system Git instead of its own toolchain.
            executable = self.root / "git"
            executable.symlink_to(sys.executable)
        code = (
            "import ctypes, sys; "
            "assert ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) == 0; "  # PR_SET_DUMPABLE
            "print('ready', flush=True); sys.stdin.read()"
        )
        with subprocess.Popen(
            [executable, "-c", code], pass_fds=fds, cwd="/",
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        ) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), "ready")
                process = Path("/proc") / str(child.pid)
                self.assertEqual(process.stat().st_uid, os.geteuid())
                self.assertIn(process, Path("/proc").iterdir())
                if git:
                    argv0 = (process / "cmdline").read_bytes().split(b"\0", 1)[0]
                    self.assertEqual(os.path.basename(argv0), b"git")
                with self.assertRaises(PermissionError):
                    os.readlink(process / "cwd")
                yield
            finally:
                child.communicate(timeout=5)

    def _add_committed_submodule(self, target_root: Path, name: str = "sub") -> Path:
        sub_origin = target_root / f"{name}-origin"
        sub_origin.mkdir(exist_ok=True)
        self.fixture._git(sub_origin, "init", "-q", "-b", "main")
        self.fixture._git(sub_origin, "config", "user.name", "Test")
        self.fixture._git(sub_origin, "config", "user.email", "test@example.com")
        (sub_origin / "a.txt").write_text("sub base\n", encoding="utf-8")
        self.fixture._git(sub_origin, "add", "a.txt")
        self.fixture._git(sub_origin, "commit", "-qm", "sub init")
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_origin), name)
        self.git("commit", "-qm", f"add submodule {name}")
        return self.workspace / name

    def _setup_clean_zero_lock(self):
        if os.path.lexists(self.lock):
            self.lock.unlink()
        self.git("read-tree", "HEAD")
        self.lock.touch()
        self.original = self.index.read_bytes()
        return self.lock.lstat()

    @staticmethod
    def _aged_time_ns(info, age_seconds=300):
        return max(info.st_mtime_ns, info.st_ctime_ns) + age_seconds * 10**9

    @contextmanager
    def _git_update_ref_tx(self, cmd, *, cwd, env=None, verify_head=None, prepare=False):
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        aborted = False
        try:
            proc.stdin.write("start\n")
            proc.stdin.flush()
            self.assertEqual(proc.stdout.readline().strip(), "start: ok")
            if prepare:
                proc.stdin.write(f"verify HEAD {verify_head}\nprepare\n")
                proc.stdin.flush()
                self.assertEqual(proc.stdout.readline().strip(), "prepare: ok")
            yield proc
        finally:
            try:
                if proc.poll() is None and proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.write("abort\n")
                    proc.stdin.flush()
                    abort_line = proc.stdout.readline().strip() if proc.stdout is not None else ""
                    _, stderr = proc.communicate(timeout=5)
                    aborted = abort_line == "abort: ok" and proc.returncode == 0
                    self.assertTrue(aborted, f"abort failed: {abort_line!r} rc={proc.returncode} err={stderr!r}")
                else:
                    proc.communicate(timeout=5)
            except Exception:
                proc.kill()
                proc.communicate(timeout=5)
                raise

    @staticmethod
    def _fd_count() -> int:
        return len(list(Path("/proc/self/fd").iterdir()))

    def _info_exclude_path(self) -> Path:
        raw = Path(self.git("rev-parse", "--git-path", "info/exclude"))
        return raw if raw.is_absolute() else (self.workspace / raw)

    def _populate_bulk_ignored(self, count: int = 1000) -> Path:
        exclude = self._info_exclude_path()
        exclude.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if "bulk_ignored/\n" not in existing:
            exclude.write_text(existing + "bulk_ignored/\n", encoding="utf-8")
        bulk_dir = self.workspace / "bulk_ignored"
        bulk_dir.mkdir(exist_ok=True)
        for i in range(count):
            (bulk_dir / f"f{i:04d}.tmp").write_bytes(b"x")
        return bulk_dir

    @contextmanager
    def _git_ref_update_tx(self, ref_name, new_sha, old_sha):
        proc = subprocess.Popen(
            ["git", "update-ref", "--stdin"],
            cwd=self.repo,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            proc.stdin.write(f"start\nupdate {ref_name} {new_sha} {old_sha}\nprepare\n")
            proc.stdin.flush()
            self.assertEqual(proc.stdout.readline().strip(), "start: ok")
            self.assertEqual(proc.stdout.readline().strip(), "prepare: ok")
            yield proc
        finally:
            try:
                if proc.poll() is None and proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.write("abort\n")
                    proc.stdin.flush()
                    abort_line = proc.stdout.readline().strip() if proc.stdout is not None else ""
                    _, stderr = proc.communicate(timeout=5)
                    self.assertEqual(abort_line, "abort: ok", stderr)
                    self.assertEqual(proc.returncode, 0, stderr)
                else:
                    proc.communicate(timeout=5)
            except Exception:
                proc.kill()
                proc.communicate(timeout=5)
                raise

    @contextmanager
    def _git_repo_update_ref_prepare(self, commands, *, cwd=None):
        proc = subprocess.Popen(
            ["git", "update-ref", "--stdin"],
            cwd=cwd or self.repo,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            payload = "start\n" + "\n".join(commands) + "\nprepare\n"
            proc.stdin.write(payload)
            proc.stdin.flush()
            self.assertEqual(proc.stdout.readline().strip(), "start: ok")
            self.assertEqual(proc.stdout.readline().strip(), "prepare: ok")
            yield proc
        finally:
            try:
                if proc.poll() is None and proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.write("abort\n")
                    proc.stdin.flush()
                    abort_line = proc.stdout.readline().strip() if proc.stdout is not None else ""
                    _, stderr = proc.communicate(timeout=5)
                    self.assertEqual(abort_line, "abort: ok", stderr)
                    self.assertEqual(proc.returncode, 0, stderr)
                else:
                    proc.communicate(timeout=5)
            except Exception:
                proc.kill()
                proc.communicate(timeout=5)
                raise

    def test_stale_zero_index_lock_core_recovery_age_and_refusals(self):
        initial_lease = dict(self.leases[self.task["id"]])
        initial_events = copy.deepcopy(self.state["queue"]["events"])
        initial_origin_dev = self.git("rev-parse", "refs/remotes/origin/dev")

        def _reset():
            self.leases[self.task["id"]] = dict(initial_lease)
            self.state["queue"]["events"] = copy.deepcopy(initial_events)
            self.state["workers"].clear()
            self.git("update-ref", "refs/remotes/origin/dev", initial_origin_dev)

        def _part_recovers_clean_review_worktree():
            # Exact threshold (300s) and incident duration (4560s = 1h16m), contains_base & diverged.
            for label, age_seconds, advance_dev in (
                ("exact_threshold_contains_base", 300, False),
                ("incident_age_diverged_dev", 4560, True),
            ):
                with self.subTest(label):
                    if advance_dev:
                        ahead = self.git("commit-tree", "HEAD^{tree}", "-p", "HEAD^", "-m", "dev moved")
                        self.git("update-ref", "refs/remotes/origin/dev", ahead)
                    info = self._setup_clean_zero_lock()
                    prior_event = self.leases[self.task["id"]]["last_queue_event_id"]
                    prior_agent = self.leases[self.task["id"]]["last_target_agent"]
                    with mock.patch.object(
                        self.module.time, "time_ns", return_value=self._aged_time_ns(info, age_seconds)
                    ):
                        ok, error, request = self.prepare()
                    self.assertTrue(ok, error)
                    self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                    self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
                    self.assertNotEqual(self.leases[self.task["id"]]["last_queue_event_id"], prior_event)
                    self.assertFalse(self.lock.exists())
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
                    self.assertEqual(self.git("status", "--porcelain"), "")
                    self.assertFalse((self.root / "archive").exists())
                    # Reset lease back for next subtest after verifying replay refuses.
                    self.state["queue"]["events"][self.event].update(status="started", lease_owner="rev-w")
                    ok, error, _ = self.prepare()
                    self.assertFalse(ok)
                    self.assertIn("review_workspace_already_leased", error)
                    self.state["queue"]["events"][self.event] = {
                        "status": "pending",
                        "intent": {
                            "task_id": self.task["id"], "task_generation": self.task["generation"],
                            "reason": self.module.REASON_REVIEW_READY, "target_agent": "codex2",
                            "metadata": {"task": self.task},
                        },
                    }
                    self.leases[self.task["id"]]["last_queue_event_id"] = prior_event
                    self.leases[self.task["id"]]["last_target_agent"] = prior_agent

            # Failed identical reviewer retry can also recover a stale 0-byte lock.
            info = self._setup_clean_zero_lock()
            lease = self.leases[self.task["id"]]
            lease["last_target_agent"] = "codex2"
            intent = dict(self.state["queue"]["events"][self.event]["intent"])
            self.state["queue"]["events"][lease["last_queue_event_id"]] = {
                "status": "failed", "intent": intent,
            }
            with mock.patch.object(
                self.module.time, "time_ns", return_value=self._aged_time_ns(info, 600)
            ):
                ok, error, _ = self.prepare()
            self.assertTrue(ok, error)
            self.assertFalse(self.lock.exists())
            self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)

            # Non-dumpable bystander still allows recovery while holding kernel write leases.
            info = self._setup_clean_zero_lock()
            self.leases[self.task["id"]]["last_queue_event_id"] = "evt-lost-1"
            lock_key = (info.st_dev, info.st_ino)
            index_info = self.index.lstat()
            index_key = (index_info.st_dev, index_info.st_ino)
            leased_inodes: list[tuple[int, int]] = []
            real_fcntl = fcntl.fcntl

            def track_fcntl(fd, command, *args):
                result = real_fcntl(fd, command, *args)
                if command == fcntl.F_SETLEASE and args == (fcntl.F_WRLCK,):
                    st = os.fstat(fd)
                    leased_inodes.append((st.st_dev, st.st_ino))
                return result

            with self.nondumpable(), mock.patch.object(
                self.module.time, "time_ns", return_value=self._aged_time_ns(info, 600)
            ), mock.patch.object(fcntl, "fcntl", side_effect=track_fcntl):
                ok, error, _ = self.prepare()
            self.assertTrue(ok, error)
            self.assertEqual(leased_inodes.count(lock_key), 2)
            self.assertGreaterEqual(leased_inodes.count(index_key), 2)
            self.assertFalse(self.lock.exists())
            self.assertFalse((self.root / "archive").exists())


        def _part_refuses_unexpired_backdated_future_and_invalid_age():
            info = self._setup_clean_zero_lock()
            latest_ns = max(info.st_mtime_ns, info.st_ctime_ns)
            # Fresh (0s), boundary (min_age_ns - 1), and future timestamp all fail closed.
            for label, now_ns in (
                ("fresh_0s", latest_ns),
                ("one_ns_below_threshold", latest_ns + 300 * 10**9 - 1),
                ("future_timestamp", latest_ns - 10**9),
            ):
                with self.subTest(label), mock.patch.object(
                    self.module.time, "time_ns", return_value=now_ns
                ):
                    self.refused("index_lock_no_parent_split: lock_not_stale")

            # Backdated mtime via utime with fresh ctime must STILL be refused.
            old_sec = time.time() - 86400
            os.utime(self.lock, (old_sec, old_sec))
            self.assertLess(self.lock.lstat().st_mtime_ns, self.lock.lstat().st_ctime_ns - 10**9)
            self.refused("index_lock_no_parent_split: lock_not_stale")

            # Invalid min_age_seconds values fail closed without touching the lock.
            before_ino = self.lock.lstat().st_ino
            base_sha = self.git("rev-parse", "HEAD^")
            for bad_age in (0, -1, float("nan"), float("inf"), True, 1e308, 10**400):
                with self.subTest(bad_age=bad_age):
                    ok, status = self.module._refresh_reused_worker_worktree(
                        self.workspace, base_sha, stale_lock_min_age_seconds=bad_age,
                    )
                    self.assertFalse(ok)
                    self.assertIn("index_lock_invalid_stale_age", status)
                    self.assertEqual(self.lock.lstat().st_ino, before_ino)


        def _part_refuses_nonempty_unsafe_writers_and_git_ops():
            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 600)
            with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                # Non-empty lock.
                self.lock.write_bytes(b"live index")
                self.refused("index_lock_nonempty")
                self.assertEqual(self.lock.read_bytes(), b"live index")

                # Symlink lock.
                self.lock.unlink()
                self.lock.symlink_to(self.source)
                self.refused("index_unsafe_file")
                self.lock.unlink()

                # Hardlinked lock (nlink == 2).
                self.lock.touch()
                extra = self.root / "stale-lock-hardlink"
                os.link(self.lock, extra)
                try:
                    self.refused("index_unsafe_file")
                finally:
                    extra.unlink()

            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 600)
            with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                # Active lease / worker / live PID / unexpired expiry / foreign lease / foreign event.
                cases = (
                    (
                        "own_lease_active",
                        lambda: self.leases[self.task["id"]].update(active=True),
                        lambda: self.leases[self.task["id"]].pop("active", None),
                        "index_lock_conflicting_lease",
                    ),
                    (
                        "active_worker",
                        lambda: self.state["workers"].update({
                            "w-run": {"task_id": self.task["id"], "status": "running"},
                        }),
                        lambda: self.state["workers"].pop("w-run", None),
                        "index_lock_active_lease",
                    ),
                    (
                        "exited_worker_live_pid",
                        lambda: self.state["workers"].update({
                            "w-pid": {"task_id": self.task["id"], "status": "completed", "pid": os.getpid()},
                        }),
                        lambda: self.state["workers"].pop("w-pid", None),
                        "index_lock_active_lease",
                    ),
                    (
                        "unexpired_worker_lease",
                        lambda: self.state["workers"].update({
                            "w-exp": {"task_id": self.task["id"], "lease_expires_at": "2999-01-01T00:00:00Z"},
                        }),
                        lambda: self.state["workers"].pop("w-exp", None),
                        "index_lock_active_lease",
                    ),
                    (
                        "foreign_conflicting_lease",
                        lambda: self.leases.update({"OTHER": {"path": str(self.workspace)}}),
                        lambda: self.leases.pop("OTHER", None),
                        "index_lock_conflicting_lease",
                    ),
                    (
                        "foreign_inflight_event",
                        lambda: self.state["queue"]["events"].update({
                            "evt-other": {
                                "status": "started", "run_id": "run-other", "lease_owner": "run-other",
                                "intent": {"task_id": "OTHER", "metadata": {"workspace_path": str(self.workspace)}},
                            }
                        }),
                        lambda: self.state["queue"]["events"].pop("evt-other", None),
                        "index_lock_active_lease",
                    ),
                    (
                        "mismatched_source_root",
                        lambda: self.leases[self.task["id"]].update(source_root=str(self.root)),
                        lambda: self.leases[self.task["id"]].update(source_root=str(self.repo.resolve())),
                        "index_lock_lease_mismatch",
                    ),
                )
                for name, apply_fn, clear_fn, expected in cases:
                    with self.subTest(name):
                        apply_fn()
                        try:
                            self.refused(expected)
                        finally:
                            clear_fn()

                # Missing lease record for task.
                saved_lease = self.leases.pop(self.task["id"])
                try:
                    ok, error, request = self.prepare()
                    self.assertFalse(ok, error)
                    self.assertIn("index_lock_lease_mismatch", error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertTrue(self.lock.exists())
                finally:
                    self.leases[self.task["id"]] = saved_lease

                # Wrong review delivery binding.
                self.fixture._seed_status(
                    self.config,
                    dict(self.task, delivery_binding=dict(self.task["delivery_binding"], head_sha=self.git("rev-parse", "HEAD^"))),
                )
                try:
                    self.refused("index_lock_review_binding_mismatch")
                finally:
                    self.fixture._seed_status(self.config, self.task)

                # Live processes holding lock, holding index, or cwd inside workspace.
                for label, cwd, target in (
                    ("hold_lock", self.root, self.lock),
                    ("hold_index", self.root, self.index),
                    ("cwd_inside", self.workspace, None),
                ):
                    code = (
                        "f = open(sys.argv[1], 'rb'); print('ready', flush=True); sys.stdin.read()"
                        if target is not None
                        else "import sys; print('ready', flush=True); sys.stdin.read()"
                    )
                    with self.subTest(label), subprocess.Popen(
                        [sys.executable, "-c", f"import sys; {code}", *([str(target.relative_to(cwd))] if target else [])],
                        cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                    ) as holder:
                        try:
                            self.assertEqual(holder.stdout.readline().strip(), "ready")
                            self.refused("index_lock_in_use")
                        finally:
                            holder.communicate(timeout=5)

                # Non-dumpable git process.
                with self.subTest("nondumpable_git"), self.nondumpable(git=True):
                    self.refused("index_lock_process_view_unknown")

                # In-progress git operation markers.
                for marker, is_dir in (
                    ("MERGE_HEAD", False),
                    ("CHERRY_PICK_HEAD", False),
                    ("REVERT_HEAD", False),
                    ("rebase-merge", True),
                    ("index.lock.pid", False),
                ):
                    path = self.index.parent / marker
                    if is_dir:
                        path.mkdir()
                    else:
                        path.write_text(self.head + "\n")
                    try:
                        with self.subTest(marker=marker):
                            self.refused("index_lock_git_operation_in_progress")
                    finally:
                        if is_dir:
                            path.rmdir()
                        else:
                            path.unlink()


        def _part_refuses_non_clean_and_owner_dispatches():
            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 600)
            with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                # Scratch-only tree must remain refused.
                scratch = self.workspace / ".orchestrator" / "reviews" / "note.md"
                scratch.parent.mkdir(parents=True, exist_ok=True)
                scratch.write_text("scratch note\n", encoding="utf-8")
                try:
                    self.refused("index_lock_no_parent_split")
                    self.assertEqual(scratch.read_text(encoding="utf-8"), "scratch note\n")
                finally:
                    scratch.unlink()

                # core.filemode=false hiding chmod 0o755 must be caught by -c core.filemode=true.
                self.git("config", "core.filemode", "false")
                self.source.chmod(0o755)
                try:
                    self.refused("index_lock_worktree_changed")
                finally:
                    self.source.chmod(0o644)
                    self.git("config", "core.filemode", "true")

                # Hidden index flags (--assume-unchanged / --skip-worktree).
                for flag in ("--assume-unchanged", "--skip-worktree"):
                    with self.subTest(flag=flag):
                        self.lock.unlink()
                        self.git("read-tree", "HEAD")
                        self.git("update-index", flag, ".gitignore")
                        self.lock.touch()
                        info = self.lock.lstat()
                        try:
                            with mock.patch.object(
                                self.module.time, "time_ns", return_value=self._aged_time_ns(info, 600)
                            ):
                                self.refused("index_hidden_entries")
                        finally:
                            self.lock.unlink()
                            self.git("update-index", f"--no-{flag.lstrip('-')}", ".gitignore")
                            self.lock.touch()
            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 600)
            with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                # behind_base relation must remain refused.
                ahead = self.git("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "dev ahead")
                self.git("update-ref", "refs/remotes/origin/dev", ahead)
                try:
                    self.refused("index_lock_unsafe_base_relation")
                finally:
                    self.git("update-ref", "refs/remotes/origin/dev", self.git("rev-parse", "HEAD^"))

                # Owner / non-review dispatches must remain refused even with a stale 0-byte lock.
                for reason in (
                    self.module.REASON_OWNED_IN_PROGRESS,
                    self.module.REASON_OWNED_READY,
                    self.module.REASON_OWNED_FINALIZE,
                ):
                    with self.subTest(reason=reason):
                        owner_task = dict(self.task, status="in_progress")
                        self.fixture._seed_status(self.config, owner_task)
                        prior_lease = dict(self.leases[self.task["id"]])
                        lock_ino = self.lock.lstat().st_ino
                        ok, error, request = self.fixture._prepare(
                            self.config, self.state, owner_task, agent_id="codex",
                            reason=reason, queue_event_id=f"evt-{reason}",
                        )
                        self.assertFalse(ok, error)
                        self.assertNotIn("workspace_path", request.metadata)
                        self.assertEqual(self.leases[self.task["id"]], prior_lease)
                        self.assertEqual(self.lock.lstat().st_ino, lock_ino)
                self.fixture._seed_status(self.config, self.task)

                # Dirty submodule with stale 0-byte lock must remain refused.
                self.lock.unlink()
                sub_path = self._add_committed_submodule(self.root)
                self.head = self.git("rev-parse", "HEAD")
                self.task["delivery_binding"]["head_sha"] = self.head
                self.task["delivery_binding"]["base_sha"] = self.git("rev-parse", "HEAD^")
                self.fixture._seed_status(self.config, self.task)
                self.state["queue"]["events"][self.event]["intent"]["metadata"]["task"] = self.task
                info = self._setup_clean_zero_lock()
                (sub_path / "a.txt").write_text("dirty submodule\n", encoding="utf-8")
                with mock.patch.object(
                    self.module.time, "time_ns", return_value=self._aged_time_ns(info, 600)
                ):
                    try:
                        # --ignore-submodules=none classifies a dirty submodule as real dirt,
                        # so stale-lock recovery is never entered and the lock stays refused.
                        self.refused("index_lock_not_parent_split")
                        self.assertEqual((sub_path / "a.txt").read_text(encoding="utf-8"), "dirty submodule\n")
                    finally:
                        (sub_path / "a.txt").write_text("sub base\n", encoding="utf-8")


        for _part in (
            _part_recovers_clean_review_worktree,
            _part_refuses_unexpired_backdated_future_and_invalid_age,
            _part_refuses_nonempty_unsafe_writers_and_git_ops,
            _part_refuses_non_clean_and_owner_dispatches,
        ):
            _reset()
            _part()

    def test_stale_zero_index_lock_late_replacement_and_release_races(self):
        initial_lease = dict(self.leases[self.task["id"]])

        def _part_refuses_late_replacement_and_races():
            real_check = self.module._check_index_users
            real_auth = self.module._review_index_authority
            real_unlink = Path.unlink
            real_rename = os.rename

            for change in (
                "replace_lock_inode",
                "write_lock_nonempty",
                "lease_break",
                "late_merge_head",
                "late_task_status",
                "late_worker",
                "late_worktree_edit",
                "late_head_move",
                "authority_string_drift",
                "replace_lock_during_final_auth",
                "unlink_oserror",
                "rename_oserror",
                "rename_missing",
            ):
                with self.subTest(change=change):
                    info = self._setup_clean_zero_lock()
                    orig_lock_ino = info.st_ino
                    aged = self._aged_time_ns(info, 600)
                    calls = {"check": 0, "auth": 0}
                    replaced_ino = None

                    def inject_check(*args, **kwargs):
                        nonlocal replaced_ino
                        calls["check"] += 1
                        if calls["check"] == 2 and change == "write_lock_nonempty":
                            # Write before real_check acquires F_WRLCK to avoid a 45s
                            # same-thread break_lease self-deadlock while keeping the
                            # exact same inode and identity-mismatch check.
                            self.lock.write_bytes(b"late writer")
                        leases = real_check(*args, **kwargs)
                        if calls["check"] == 2:
                            if change == "replace_lock_inode":
                                repl = self.root / "lock-repl"
                                repl.write_bytes(b"")
                                repl.replace(self.lock)
                                replaced_ino = self.lock.lstat().st_ino
                            elif change == "lease_break":
                                with self.assertRaises(BlockingIOError):
                                    os.close(os.open(self.lock, os.O_RDONLY | os.O_NONBLOCK))
                            elif change == "late_merge_head":
                                (self.index.parent / "MERGE_HEAD").write_text(self.head + "\n")
                        return leases

                    def inject_auth(*args, **kwargs):
                        calls["auth"] += 1
                        if calls["auth"] == 2:
                            if change == "late_task_status":
                                self.fixture._seed_status(self.config, dict(self.task, status="in_progress"))
                            elif change == "late_worker":
                                self.state["workers"]["late-w"] = {
                                    "task_id": self.task["id"], "status": "running",
                                }
                            elif change == "late_worktree_edit":
                                self.source.write_bytes(b"late edit\n")
                            elif change == "late_head_move":
                                self.git("update-ref", "HEAD", "HEAD^")
                        result = real_auth(*args, **kwargs)
                        if change == "authority_string_drift" and calls["auth"] == 2:
                            return result + "-drifted"
                        if change == "replace_lock_during_final_auth" and calls["auth"] == 4:
                            repl = self.root / "lock-repl-auth"
                            repl.write_bytes(b"")
                            repl.replace(self.lock)
                            nonlocal replaced_ino
                            replaced_ino = self.lock.lstat().st_ino
                        return result

                    def inject_unlink(path, *args, **kwargs):
                        if (
                            change == "unlink_oserror"
                            and path.name == "index.lock"
                            and path.parent != self.index.parent
                        ):
                            raise OSError("injected unlink failure")
                        return real_unlink(path, *args, **kwargs)

                    def inject_rename(src, dst, *args, **kwargs):
                        if Path(src) == self.lock:
                            if change == "rename_oserror":
                                raise OSError("injected rename failure")
                            if change == "rename_missing":
                                real_unlink(self.lock)
                        return real_rename(src, dst, *args, **kwargs)

                    expected = {
                        "replace_lock_inode": "index_lock_identity_changed",
                        "write_lock_nonempty": "index_lock_identity_changed",
                        "lease_break": "index_lock_in_use: lease break requested",
                        "late_merge_head": "index_lock_git_operation_in_progress",
                        "late_task_status": "index_lock_review_binding_mismatch",
                        "late_worker": "index_lock_active_lease",
                        "late_worktree_edit": "index_lock_worktree_changed",
                        "late_head_move": "index_lock_candidate_changed",
                        "authority_string_drift": "index_lock_authority_changed",
                        "replace_lock_during_final_auth": "index_lock_identity_changed",
                        "unlink_oserror": "index_lock_release_failed",
                        "rename_oserror": "index_lock_release_failed",
                        "rename_missing": "index_lock_identity_changed",
                    }[change]

                    prior_lease = dict(self.leases[self.task["id"]])
                    try:
                        with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                                mock.patch.object(self.module, "_check_index_users", inject_check), \
                                mock.patch.object(self.module, "_review_index_authority", inject_auth), \
                                mock.patch.object(Path, "unlink", inject_unlink), \
                                mock.patch.object(self.module.os, "rename", inject_rename):
                            ok, error, request = self.prepare()
                        self.assertFalse(ok, error)
                        self.assertIn(expected, error)
                        self.assertNotIn("workspace_path", request.metadata)
                        self.assertEqual(self.leases[self.task["id"]], prior_lease)
                        self.assertEqual(list(self.index.parent.glob("stale-lock-*")), [])
                        if change == "rename_missing":
                            self.assertFalse(os.path.lexists(self.lock))
                        else:
                            self.assertTrue(self.lock.exists())
                        if change in ("unlink_oserror", "rename_oserror"):
                            self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                        if change in ("replace_lock_inode", "replace_lock_during_final_auth"):
                            self.assertEqual(self.lock.lstat().st_ino, replaced_ino)
                        if change == "write_lock_nonempty":
                            self.assertEqual(self.lock.read_bytes(), b"late writer")
                    finally:
                        # Clean up injected side effects before next subtest.
                        (self.index.parent / "MERGE_HEAD").unlink(missing_ok=True)
                        self.state["workers"].pop("late-w", None)
                        self.fixture._seed_status(self.config, self.task)
                        self.source.write_bytes(b"candidate\n")
                        if self.git("rev-parse", "HEAD") != self.head:
                            self.git("update-ref", "HEAD", self.head)


        def _part_preserves_live_and_closed_replacement_at_release():
            payload = b"live replacement lock!"
            self.assertEqual(len(payload), 22)
            real_fcntl = fcntl.fcntl
            real_rename = os.rename
            child_code = (
                "import os, sys; "
                "path, keep_open = sys.argv[1], sys.argv[2] == '1'; "
                "payload = b'live replacement lock!'; "
                "os.unlink(path); "
                "fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600); "
                "os.write(fd, payload); "
                "os.fsync(fd); "
                "print(f'ready {os.fstat(fd).st_ino}', flush=True); "
                "(\n"
                "  sys.stdin.read(),\n"
                "  print(f'nlink {os.fstat(fd).st_nlink}', flush=True),\n"
                ") if keep_open else None; "
                "os.close(fd)"
            )

            for hook in ("before_first_f_getlease", "before_release_rename"):
                for keep_open in (True, False):
                    with self.subTest(hook=hook, keep_open=keep_open):
                        self._setup_clean_zero_lock()
                        info = self.lock.lstat()
                        aged = self._aged_time_ns(info, 600)
                        prior_lease = dict(self.leases[self.task["id"]])
                        injected = {"done": False, "ino": None, "proc": None}

                        def spawn_replacement():
                            proc = subprocess.Popen(
                                [sys.executable, "-c", child_code, str(self.lock), "1" if keep_open else "0"],
                                cwd="/",
                                stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE,
                                text=True,
                            )
                            line = proc.stdout.readline().strip()
                            self.assertTrue(line.startswith("ready "), line)
                            injected["ino"] = int(line.split()[1])
                            injected["done"] = True
                            if keep_open:
                                injected["proc"] = proc
                            else:
                                out, _ = proc.communicate(timeout=5)
                                self.assertEqual(proc.returncode, 0, out)

                        def wrapped_fcntl(fd, command, *args):
                            if (
                                hook == "before_first_f_getlease"
                                and command == fcntl.F_GETLEASE
                                and not injected["done"]
                            ):
                                spawn_replacement()
                            return real_fcntl(fd, command, *args)

                        def wrapped_rename(src, dst, *args, **kwargs):
                            if (
                                hook == "before_release_rename"
                                and Path(src) == self.lock
                                and not injected["done"]
                            ):
                                spawn_replacement()
                            return real_rename(src, dst, *args, **kwargs)

                        try:
                            with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                                    mock.patch.object(fcntl, "fcntl", wrapped_fcntl), \
                                    mock.patch.object(self.module.os, "rename", wrapped_rename):
                                ok, error, request = self.prepare()
                            self.assertTrue(injected["done"])
                            self.assertFalse(ok, error)
                            self.assertIn("index_lock_identity_changed", error)
                            self.assertNotIn("live_process", error)
                            self.assertNotIn("workspace_path", request.metadata)
                            self.assertEqual(self.leases[self.task["id"]], prior_lease)
                            self.assertTrue(self.lock.exists())
                            self.assertEqual(self.lock.lstat().st_ino, injected["ino"])
                            self.assertEqual(self.lock.read_bytes(), payload)
                            self.assertEqual(list(self.index.parent.glob("stale-lock-*")), [])
                            if keep_open and injected["proc"] is not None:
                                out, _ = injected["proc"].communicate(input="\n", timeout=5)
                                self.assertEqual(injected["proc"].returncode, 0, out)
                                self.assertEqual(out.strip(), "nlink 1")
                                injected["proc"] = None
                        finally:
                            if injected["proc"] is not None:
                                injected["proc"].kill()
                                injected["proc"].communicate(timeout=5)

            # Symlink replacement right before os.rename must be restored and refused.
            with self.subTest(hook="before_release_rename_symlink"):
                self._setup_clean_zero_lock()
                info = self.lock.lstat()
                aged = self._aged_time_ns(info, 600)
                prior_lease = dict(self.leases[self.task["id"]])
                target = self.root / "symlink-target"
                target.write_bytes(b"do not delete")
                swapped = {"done": False}

                def swap_to_symlink(src, dst, *args, **kwargs):
                    if Path(src) == self.lock and not swapped["done"]:
                        swapped["done"] = True
                        os.unlink(self.lock)
                        self.lock.symlink_to(target)
                    return real_rename(src, dst, *args, **kwargs)

                with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                        mock.patch.object(self.module.os, "rename", swap_to_symlink):
                    ok, error, request = self.prepare()
                self.assertTrue(swapped["done"])
                self.assertFalse(ok, error)
                self.assertIn("index_unsafe_file", error)
                self.assertNotIn("workspace_path", request.metadata)
                self.assertEqual(self.leases[self.task["id"]], prior_lease)
                self.assertTrue(self.lock.is_symlink())
                self.assertEqual(Path(os.readlink(self.lock)), target)
                self.assertEqual(target.read_bytes(), b"do not delete")
                self.assertEqual(list(self.index.parent.glob("stale-lock-*")), [])


        def _part_post_rename_competing_lock_preserves_new_writer_and_cleans_hold():
            real_rename = os.rename
            gitdir = self.index.parent
            payload = b"competing post-rename lock!"
            child_code = (
                "import os, sys; "
                "path, keep_open = sys.argv[1], sys.argv[2] == '1'; "
                "payload = b'competing post-rename lock!'; "
                "fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600); "
                "os.write(fd, payload); "
                "os.fsync(fd); "
                "print(f'ready {os.fstat(fd).st_ino}', flush=True); "
                "(\n"
                "  sys.stdin.read(),\n"
                "  print(f'nlink {os.fstat(fd).st_nlink}', flush=True),\n"
                ") if keep_open else None; "
                "os.close(fd)"
            )

            for label, keep_open in (
                ("post_rename_xb_new_lock_open", True),
                ("post_rename_xb_new_lock_closed", False),
            ):
                with self.subTest(label):
                    self._setup_clean_zero_lock()
                    info = self.lock.lstat()
                    aged = self._aged_time_ns(info, 4560)
                    prior_lease = dict(self.leases[self.task["id"]])
                    injected = {"done": False, "ino": None, "proc": None}

                    def wrapped_rename(src, dst, *args, **kwargs):
                        result = real_rename(src, dst, *args, **kwargs)
                        if Path(src) == self.lock and not injected["done"]:
                            injected["done"] = True
                            proc = subprocess.Popen(
                                [sys.executable, "-c", child_code, str(self.lock), "1" if keep_open else "0"],
                                cwd="/",
                                stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE,
                                text=True,
                            )
                            line = proc.stdout.readline().strip()
                            self.assertTrue(line.startswith("ready "), line)
                            injected["ino"] = int(line.split()[1])
                            if keep_open:
                                injected["proc"] = proc
                            else:
                                out, _ = proc.communicate(timeout=5)
                                self.assertEqual(proc.returncode, 0, out)
                        return result

                    try:
                        with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                                mock.patch.object(self.module.os, "rename", wrapped_rename):
                            ok, error, request = self.prepare()
                        self.assertTrue(injected["done"])
                        self.assertFalse(ok, error)
                        self.assertNotIn("workspace_path", request.metadata)
                        self.assertEqual(self.leases[self.task["id"]], prior_lease)
                        self.assertTrue(self.lock.exists())
                        self.assertEqual(self.lock.lstat().st_ino, injected["ino"])
                        self.assertEqual(self.lock.read_bytes(), payload)
                        self.assertEqual(self.index.read_bytes(), self.original)
                        self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                        if keep_open and injected["proc"] is not None:
                            out, _ = injected["proc"].communicate(input="\n", timeout=5)
                            self.assertEqual(injected["proc"].returncode, 0, out)
                            self.assertEqual(out.strip(), "nlink 1")
                            injected["proc"] = None
                    finally:
                        if injected["proc"] is not None:
                            injected["proc"].kill()
                            injected["proc"].communicate(timeout=5)

            with self.subTest("double_race_preserves_both_writers_inodes"):
                self._setup_clean_zero_lock()
                info = self.lock.lstat()
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                w1_payload = b"writer-one-replacement"
                w2_payload = b"writer-two-xb"
                state = {"done": False, "w1_ino": None, "w2_ino": None}

                def double_race_rename(src, dst, *args, **kwargs):
                    if Path(src) == self.lock and not state["done"]:
                        state["done"] = True
                        repl = self.root / "writer1-repl"
                        repl.write_bytes(w1_payload)
                        repl.replace(self.lock)
                        state["w1_ino"] = self.lock.lstat().st_ino
                        result = real_rename(src, dst, *args, **kwargs)
                        fd = os.open(self.lock, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                        try:
                            os.write(fd, w2_payload)
                            state["w2_ino"] = os.fstat(fd).st_ino
                        finally:
                            os.close(fd)
                        return result
                    return real_rename(src, dst, *args, **kwargs)

                try:
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                            mock.patch.object(self.module.os, "rename", double_race_rename):
                        ok, error, request = self.prepare()
                    self.assertTrue(state["done"])
                    self.assertFalse(ok, error)
                    self.assertIn("index_lock_identity_changed", error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertEqual(self.leases[self.task["id"]], prior_lease)
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(self.lock.lstat().st_ino, state["w2_ino"])
                    self.assertEqual(self.lock.read_bytes(), w2_payload)
                    hold_dirs = list(gitdir.glob("stale-lock-*"))
                    self.assertEqual(len(hold_dirs), 1)
                    held = hold_dirs[0] / "index.lock"
                    self.assertEqual(held.lstat().st_ino, state["w1_ino"])
                    self.assertEqual(held.read_bytes(), w1_payload)
                finally:
                    for leftover in gitdir.glob("stale-lock-*"):
                        shutil.rmtree(leftover, ignore_errors=True)


        for _part in (
            _part_refuses_late_replacement_and_races,
            _part_preserves_live_and_closed_replacement_at_release,
            _part_post_rename_competing_lock_preserves_new_writer_and_cleans_hold,
        ):
            self.leases[self.task["id"]] = dict(initial_lease)
            _part()

    def test_stale_zero_index_lock_clean_revalidation_watch_hardlinks_and_pinned(self):
        initial_lease = dict(self.leases[self.task["id"]])

        def _part_revalidates_clean_state_across_second_user_scan():
            real_check = self.module._check_index_users
            untracked = self.workspace / "late_untracked.py"
            orig_source = self.source.read_bytes()

            for mutation in ("edit_source", "untracked_file", "mode_change_filemode_false"):
                with self.subTest(mutation=mutation):
                    info = self._setup_clean_zero_lock()
                    orig_lock_ino = info.st_ino
                    aged = self._aged_time_ns(info, 600)
                    prior_lease = dict(self.leases[self.task["id"]])
                    calls = {"check": 0}
                    if mutation == "mode_change_filemode_false":
                        self.git("config", "core.filemode", "false")

                    def mutate_on_second_scan(*args, **kwargs):
                        calls["check"] += 1
                        if calls["check"] == 2:
                            if mutation == "edit_source":
                                self.source.write_bytes(b"dirty edit on second scan\n")
                            elif mutation == "untracked_file":
                                untracked.write_bytes(b"# late untracked\n")
                            elif mutation == "mode_change_filemode_false":
                                self.source.chmod(0o755)
                        return real_check(*args, **kwargs)

                    try:
                        with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                                mock.patch.object(self.module, "_check_index_users", mutate_on_second_scan):
                            ok, error, request = self.prepare()
                        self.assertEqual(calls["check"], 2)
                        self.assertFalse(ok, error)
                        self.assertIn("index_lock_worktree_changed", error)
                        self.assertNotIn("index_lock_postcondition_failed", error)
                        self.assertNotIn("workspace_path", request.metadata)
                        self.assertEqual(self.leases[self.task["id"]], prior_lease)
                        self.assertTrue(self.lock.exists())
                        self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                        self.assertEqual(self.lock.read_bytes(), b"")
                        if mutation == "edit_source":
                            self.assertEqual(self.source.read_bytes(), b"dirty edit on second scan\n")
                        elif mutation == "untracked_file":
                            self.assertEqual(untracked.read_bytes(), b"# late untracked\n")
                        elif mutation == "mode_change_filemode_false":
                            self.assertEqual(stat.S_IMODE(self.source.lstat().st_mode), 0o755)
                    finally:
                        self.source.write_bytes(orig_source)
                        self.source.chmod(0o644)
                        self.git("config", "core.filemode", "true")
                        untracked.unlink(missing_ok=True)

            real_auth = self.module._review_index_authority
            real_scan = self.module._scan_process_users
            untracked_final = self.workspace / "late_untracked_final.py"
            for hook in ("fourth_auth", "final_process_scan"):
                for mutation in ("mode_change_filemode_false", "edit_source", "untracked_file"):
                    with self.subTest(hook=hook, mutation=mutation):
                        info = self._setup_clean_zero_lock()
                        orig_lock_ino = info.st_ino
                        aged = self._aged_time_ns(info, 600)
                        prior_lease = dict(self.leases[self.task["id"]])
                        state = {"auth_calls": 0, "fired": 0}
                        if mutation == "mode_change_filemode_false":
                            self.git("config", "core.filemode", "false")
                            self.source.chmod(0o644)

                        def apply_mutation():
                            state["fired"] += 1
                            if mutation == "mode_change_filemode_false":
                                self.source.chmod(0o755)
                            elif mutation == "edit_source":
                                self.source.write_bytes(b"dirty edit at final hook\n")
                            elif mutation == "untracked_file":
                                untracked_final.write_bytes(b"# late untracked\n")

                        def wrapped_auth(*args, **kwargs):
                            state["auth_calls"] += 1
                            if hook == "fourth_auth" and state["auth_calls"] == 4:
                                apply_mutation()
                            return real_auth(*args, **kwargs)

                        def wrapped_scan(*args, **kwargs):
                            if (
                                hook == "final_process_scan"
                                and kwargs.get("prefix") == "index_lock"
                                and kwargs.get("lock_stat") is None
                            ):
                                apply_mutation()
                            return real_scan(*args, **kwargs)

                        try:
                            with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                                    mock.patch.object(self.module, "_review_index_authority", wrapped_auth), \
                                    mock.patch.object(self.module, "_scan_process_users", wrapped_scan):
                                ok, error, request = self.prepare()
                            self.assertEqual(state["fired"], 1)
                            self.assertFalse(ok, error)
                            self.assertIn("index_lock_worktree_changed", error)
                            self.assertNotIn("index_lock_postcondition_failed", error)
                            self.assertNotIn("workspace_path", request.metadata)
                            self.assertEqual(self.leases[self.task["id"]], prior_lease)
                            self.assertTrue(self.lock.exists())
                            self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                            self.assertEqual(self.lock.read_bytes(), b"")
                            if mutation == "mode_change_filemode_false":
                                self.assertEqual(stat.S_IMODE(self.source.lstat().st_mode), 0o755)
                            elif mutation == "edit_source":
                                self.assertEqual(self.source.read_bytes(), b"dirty edit at final hook\n")
                            elif mutation == "untracked_file":
                                self.assertEqual(untracked_final.read_bytes(), b"# late untracked\n")
                        finally:
                            self.source.write_bytes(orig_source)
                            self.source.chmod(0o644)
                            self.git("config", "core.filemode", "true")
                            untracked_final.unlink(missing_ok=True)

            with self.subTest(control="control_unchanged_filemode_false"):
                initial_lease = dict(self.leases[self.task["id"]])
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 600)
                self.git("config", "core.filemode", "false")
                self.source.chmod(0o644)
                try:
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                        ok, error, request = self.prepare()
                    self.assertTrue(ok, error)
                    self.assertFalse(self.lock.exists())
                    self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                    self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
                finally:
                    self.git("config", "core.filemode", "true")
                    self.leases[self.task["id"]] = dict(initial_lease)

            with self.subTest(phase="strict_postcondition_refuses_post_release_mode_change"):
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 600)
                prior_lease = dict(self.leases[self.task["id"]])
                self.git("config", "core.filemode", "false")
                self.source.chmod(0o644)
                real_recover = self.module._recover_stale_zero_index_lock

                def mutate_after_release(*args, **kwargs):
                    result = real_recover(*args, **kwargs)
                    self.assertEqual(result, "stale_zero_index_lock_removed")
                    self.source.chmod(0o755)
                    return result

                try:
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                            mock.patch.object(
                                self.module, "_recover_stale_zero_index_lock", mutate_after_release
                            ):
                        ok, error, request = self.prepare()
                    self.assertFalse(ok, error)
                    self.assertIn("index_lock_postcondition_failed: index_lock_worktree_changed", error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertEqual(self.leases[self.task["id"]], prior_lease)
                finally:
                    self.source.chmod(0o644)
                    self.git("config", "core.filemode", "true")


        def _part_preserves_lock_on_late_authority_or_worktree_mutation():
            real_index_git = self.module._index_git
            real_scan = self.module._scan_process_users
            real_rename = os.rename
            orig_source = self.source.read_bytes()

            cases = (
                ("after_private_index_status", "lease_active"),
                ("after_private_index_status", "tracked_edit"),
                ("final_index_lock_scan", "lease_active"),
                ("final_index_lock_scan", "tracked_edit"),
                ("before_release_rename", "lease_active"),
            )
            for hook, mutation in cases:
                with self.subTest(hook=hook, mutation=mutation):
                    info = self._setup_clean_zero_lock()
                    orig_lock_ino = info.st_ino
                    aged = self._aged_time_ns(info, 4560)
                    prior_event = self.leases[self.task["id"]]["last_queue_event_id"]
                    state = {"fired": 0}
                    edited_bytes = f"post-{hook} tracked edit\n".encode()

                    def apply_mutation():
                        state["fired"] += 1
                        if mutation == "lease_active":
                            self.leases[self.task["id"]]["active"] = True
                        else:
                            self.source.write_bytes(edited_bytes)

                    def wrapped_index_git(worktree, *args, **kwargs):
                        result = real_index_git(worktree, *args, **kwargs)
                        if (
                            hook == "after_private_index_status"
                            and kwargs.get("index") is not None
                            and "status" in args
                            and state["fired"] == 0
                        ):
                            self.assertEqual(result, "")
                            apply_mutation()
                        return result

                    def wrapped_scan(*args, **kwargs):
                        result = real_scan(*args, **kwargs)
                        if (
                            hook == "final_index_lock_scan"
                            and kwargs.get("prefix") == "index_lock"
                            and kwargs.get("lock_stat") is None
                            and state["fired"] == 0
                        ):
                            apply_mutation()
                        return result

                    def wrapped_rename(src, dst, *args, **kwargs):
                        if (
                            hook == "before_release_rename"
                            and Path(src) == self.lock
                            and state["fired"] == 0
                        ):
                            apply_mutation()
                        return real_rename(src, dst, *args, **kwargs)

                    try:
                        with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                                mock.patch.object(self.module, "_index_git", wrapped_index_git), \
                                mock.patch.object(self.module, "_scan_process_users", wrapped_scan), \
                                mock.patch.object(self.module.os, "rename", wrapped_rename):
                            ok, error, request = self.prepare()
                        self.assertEqual(state["fired"], 1)
                        self.assertFalse(ok, error)
                        self.assertNotIn("lease_changed_before_handover", error)
                        self.assertNotIn("index_lock_postcondition_failed", error)
                        if mutation == "tracked_edit":
                            self.assertIn("index_lock_worktree_changed", error)
                            self.assertEqual(self.source.read_bytes(), edited_bytes)
                        else:
                            self.assertIn("index_lock_", error)
                        self.assertNotIn("workspace_path", request.metadata)
                        self.assertTrue(self.lock.exists())
                        self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                        self.assertEqual(self.lock.read_bytes(), b"")
                        self.assertEqual(self.index.read_bytes(), self.original)
                        self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], prior_event)
                        self.assertEqual(list(self.index.parent.glob("stale-lock-*")), [])
                    finally:
                        self.leases[self.task["id"]].pop("active", None)
                        self.source.write_bytes(orig_source)


        def _part_tree_watch_release_mutation_hardlink_and_fail_closed():
            orig_source = self.source.read_bytes()
            gitdir = self.index.parent

            with self.subTest("before_release_rename_tracked_edit"):
                info = self._setup_clean_zero_lock()
                orig_lock_ino = info.st_ino
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                fd_before = self._fd_count()
                real_rename = os.rename
                state = {"fired": 0}

                def wrapped_rename(src, dst, *args, **kwargs):
                    if Path(src) == self.lock and state["fired"] == 0:
                        state["fired"] += 1
                        self.source.write_bytes(b"edit before release rename\n")
                    return real_rename(src, dst, *args, **kwargs)

                try:
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                            mock.patch.object(self.module.os, "rename", wrapped_rename):
                        ok, error, request = self.prepare()
                    self.assertEqual(state["fired"], 1)
                    self.assertFalse(ok, error)
                    self.assertIn("index_lock_worktree_changed", error)
                    self.assertNotIn("index_lock_postcondition_failed", error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertEqual(self.leases[self.task["id"]], prior_lease)
                    self.assertTrue(self.lock.exists())
                    self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                    self.assertEqual(self.lock.read_bytes(), b"")
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                    self.assertEqual(self._fd_count(), fd_before)
                finally:
                    self.source.write_bytes(orig_source)

            with self.subTest("external_hardlink_write_after_private_status"):
                ext_link = self.root / "guide-ext-hardlink"
                os.link(self.source, ext_link)
                info = self._setup_clean_zero_lock()
                orig_lock_ino = info.st_ino
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                fd_before = self._fd_count()
                real_index_git = self.module._index_git
                state = {"fired": 0}

                def wrapped_index_git(worktree, *args, **kwargs):
                    result = real_index_git(worktree, *args, **kwargs)
                    if kwargs.get("index") is not None and "status" in args and state["fired"] == 0:
                        state["fired"] += 1
                        ext_link.write_bytes(b"written via external hardlink\n")
                    return result

                try:
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                            mock.patch.object(self.module, "_index_git", wrapped_index_git):
                        ok, error, request = self.prepare()
                    self.assertEqual(state["fired"], 1)
                    self.assertFalse(ok, error)
                    self.assertIn("index_lock_worktree_changed", error)
                    self.assertNotIn("index_lock_postcondition_failed", error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertEqual(self.leases[self.task["id"]], prior_lease)
                    self.assertTrue(self.lock.exists())
                    self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                    self.assertEqual(self.lock.read_bytes(), b"")
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                    self.assertEqual(self._fd_count(), fd_before)
                finally:
                    ext_link.unlink(missing_ok=True)
                    self.source.write_bytes(orig_source)

            with self.subTest("inotify_enospc_fail_closed"):
                info = self._setup_clean_zero_lock()
                orig_lock_ino = info.st_ino
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                fd_before = self._fd_count()

                class _FakeLibc:
                    def inotify_init1(self, flags):
                        return real_libc.inotify_init1(flags)

                    def inotify_add_watch(self, fd, path, mask):
                        ctypes.set_errno(errno.ENOSPC)
                        return -1

                import ctypes, errno
                real_libc = self.module._inotify_libc()
                with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                        mock.patch.object(self.module, "_inotify_libc", return_value=_FakeLibc()):
                    ok, error, request = self.prepare()
                self.assertFalse(ok, error)
                self.assertIn("index_lock_watch_unavailable", error)
                self.assertNotIn("workspace_path", request.metadata)
                self.assertEqual(self.leases[self.task["id"]], prior_lease)
                self.assertTrue(self.lock.exists())
                self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                self.assertEqual(self.lock.read_bytes(), b"")
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(self._fd_count(), fd_before)

            with self.subTest("inotify_q_overflow_fail_closed"):
                info = self._setup_clean_zero_lock()
                orig_lock_ino = info.st_ino
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                fd_before = self._fd_count()

                def fake_drain(self_watch):
                    return [(-1, self.module._IN_Q_OVERFLOW, b"")]

                with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                        mock.patch.object(self.module._ScopedTreeWatch, "_drain_events", fake_drain):
                    ok, error, request = self.prepare()
                self.assertFalse(ok, error)
                self.assertIn("index_lock_worktree_changed", error)
                self.assertNotIn("workspace_path", request.metadata)
                self.assertEqual(self.leases[self.task["id"]], prior_lease)
                self.assertTrue(self.lock.exists())
                self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                self.assertEqual(self.lock.read_bytes(), b"")
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(self._fd_count(), fd_before)


        def _part_refuses_new_external_hardlink_created_after_private_status():
            real_index_git = self.module._index_git
            real_pinned = self.module._ScopedTreeWatch.assert_pinned_files_unchanged
            real_rename = os.rename
            orig_source = self.source.read_bytes()
            gitdir = self.index.parent

            for hook in ("after_private_status", "before_pinned_lstat"):
                with self.subTest(hook=hook):
                    info = self._setup_clean_zero_lock()
                    orig_lock_ino = info.st_ino
                    aged = self._aged_time_ns(info, 4560)
                    prior_lease = dict(self.leases[self.task["id"]])
                    ext_link = self.root / f"ext-{hook}"
                    payload = f"written-via-{hook}\n".encode()
                    fired = {"count": 0, "renamed": 0}

                    def link_and_write():
                        fired["count"] += 1
                        os.link(self.source, ext_link)
                        ext_link.write_bytes(payload)

                    def wrapped_index_git(worktree, *args, **kwargs):
                        result = real_index_git(worktree, *args, **kwargs)
                        if (
                            hook == "after_private_status"
                            and kwargs.get("index") is not None
                            and "status" in args
                            and fired["count"] == 0
                        ):
                            self.assertEqual(result, "")
                            link_and_write()
                        return result

                    def wrapped_pinned(self_watch):
                        if hook == "before_pinned_lstat" and fired["count"] == 0:
                            link_and_write()
                        return real_pinned(self_watch)

                    def wrapped_rename(src, dst, *args, **kwargs):
                        if Path(src) == self.lock:
                            fired["renamed"] += 1
                        return real_rename(src, dst, *args, **kwargs)

                    try:
                        with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                                mock.patch.object(self.module, "_index_git", wrapped_index_git), \
                                mock.patch.object(self.module._ScopedTreeWatch, "assert_pinned_files_unchanged", wrapped_pinned), \
                                mock.patch.object(self.module.os, "rename", wrapped_rename):
                            ok, error, request = self.prepare()
                        self.assertEqual(fired["count"], 1)
                        self.assertEqual(fired["renamed"], 0)
                        self.assertFalse(ok, error)
                        self.assertIn("index_lock_worktree_changed", error)
                        self.assertNotIn("index_lock_postcondition_failed", error)
                        self.assertNotIn("workspace_path", request.metadata)
                        self.assertEqual(self.leases[self.task["id"]], prior_lease)
                        self.assertTrue(self.lock.exists())
                        self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                        self.assertEqual(self.lock.read_bytes(), b"")
                        self.assertEqual(self.index.read_bytes(), self.original)
                        self.assertEqual(self.source.read_bytes(), payload)
                        self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                    finally:
                        ext_link.unlink(missing_ok=True)
                        self.source.write_bytes(orig_source)

            with self.subTest(hook="preexisting_hardlink_before_release_rename"):
                ext_link = self.root / "ext-preexisting-before-rename"
                os.link(self.source, ext_link)
                payload = b"written-via-preexisting-before-rename\n"
                info = self._setup_clean_zero_lock()
                orig_lock_ino = info.st_ino
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                fired = {"count": 0}

                def wrapped_rename(src, dst, *args, **kwargs):
                    if Path(src) == self.lock and fired["count"] == 0:
                        fired["count"] += 1
                        ext_link.write_bytes(payload)
                    return real_rename(src, dst, *args, **kwargs)

                try:
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                            mock.patch.object(self.module.os, "rename", wrapped_rename):
                        ok, error, request = self.prepare()
                    self.assertEqual(fired["count"], 1)
                    self.assertFalse(ok, error)
                    self.assertIn("index_lock_worktree_changed", error)
                    self.assertNotIn("index_lock_postcondition_failed", error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertEqual(self.leases[self.task["id"]], prior_lease)
                    self.assertTrue(self.lock.exists())
                    self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                    self.assertEqual(self.lock.read_bytes(), b"")
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(self.source.read_bytes(), payload)
                    self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                finally:
                    ext_link.unlink(missing_ok=True)
                    self.source.write_bytes(orig_source)


        def _part_catches_activity_during_pinned_lstat_pass():
            real_pinned = self.module._ScopedTreeWatch.assert_pinned_files_unchanged
            real_events = self.module._ScopedTreeWatch.assert_events_unchanged
            real_lstat = os.lstat
            real_rename = os.rename
            orig_source = self.source.read_bytes()
            new_file_str = str(self.workspace / "new file")
            guide_str = str(self.source)
            extra_py = self.workspace / "extra.py"
            ext_link = self.root / "ext-hardlink-guide"
            gitdir = self.index.parent
            common_dir = Path(self.fixture._git(self.repo, "rev-parse", "--absolute-git-dir"))
            branch_ref = self.git("symbolic-ref", "HEAD")
            parent_sha = self.git("rev-parse", "HEAD^")
            ref_lock = common_dir / f"{branch_ref}.lock"

            def cleanup_action_state(ctx):
                if "tx_cm" in ctx:
                    ctx["tx_cm"].__exit__(None, None, None)
                self.leases[self.task["id"]].pop("active", None)
                ext_link.unlink(missing_ok=True)
                extra_py.unlink(missing_ok=True)
                self.source.write_bytes(orig_source)

            def run_action(action, ctx):
                if action == "edit_already_statted_guide" or action == "edit_guide":
                    self.source.write_bytes(b"concurrent guide rewrite\n")
                elif action in ("hardlink_and_write_already_statted_guide", "hardlink_and_write_guide"):
                    os.link(self.source, ext_link)
                    ext_link.write_bytes(b"changed via link\n")
                elif action == "create_untracked_extra_py" or action == "create_extra_py":
                    extra_py.write_bytes(b"# concurrent extra\n")
                elif action == "external_git_update_ref_start":
                    cm = self._git_update_ref_tx(
                        ["git", f"--git-dir={gitdir}", "update-ref", "--stdin"], cwd="/",
                    )
                    ctx["tx_cm"] = cm
                    cm.__enter__()
                elif action == "lease_active_true":
                    self.leases[self.task["id"]]["active"] = True
                elif action == "same_branch_ref_prepare":
                    cm = self._git_ref_update_tx(branch_ref, parent_sha, self.head)
                    ctx["tx_cm"] = cm
                    cm.__enter__()
                elif action == "competing_replacement_lock":
                    repl = self.root / "pinned-competing-lock"
                    repl.write_bytes(b"competing replacement")
                    repl.replace(self.lock)
                    ctx["competing_ino"] = self.lock.lstat().st_ino
                    ctx["competing_bytes"] = b"competing replacement"
                elif action == "competing_xb_lock":
                    fd = os.open(self.lock, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                    try:
                        os.write(fd, b"competing xb")
                        ctx["competing_ino"] = os.fstat(fd).st_ino
                        ctx["competing_bytes"] = b"competing xb"
                    finally:
                        os.close(fd)

            expected_errors = {
                "edit_already_statted_guide": "index_lock_worktree_changed",
                "edit_guide": "index_lock_worktree_changed",
                "hardlink_and_write_already_statted_guide": "index_lock_worktree_changed",
                "hardlink_and_write_guide": "index_lock_worktree_changed",
                "create_untracked_extra_py": "index_lock_worktree_changed",
                "create_extra_py": "index_lock_worktree_changed",
                "external_git_update_ref_start": "index_lock_in_use",
                "lease_active_true": "index_lock_conflicting_lease",
                "same_branch_ref_prepare": "index_lock_git_operation_in_progress",
                "competing_replacement_lock": "index_lock_identity_changed",
                "competing_xb_lock": "index_lock_candidate_changed",
            }

            for action in (
                "edit_already_statted_guide",
                "hardlink_and_write_already_statted_guide",
                "create_untracked_extra_py",
                "external_git_update_ref_start",
                "lease_active_true",
                "same_branch_ref_prepare",
                "competing_replacement_lock",
            ):
                with self.subTest(phase="during_pinned_lstat", action=action):
                    info = self._setup_clean_zero_lock()
                    orig_lock_ino = info.st_ino
                    aged = self._aged_time_ns(info, 4560)
                    prior_lease = dict(self.leases[self.task["id"]])
                    ctx = {"in_pinned": False, "fired": 0, "renamed": 0}

                    def wrapped_lstat(path, *args, **kwargs):
                        result = real_lstat(path, *args, **kwargs)
                        if (
                            ctx["in_pinned"]
                            and ctx["fired"] == 0
                            and os.fsdecode(path) == new_file_str
                        ):
                            ctx["fired"] += 1
                            run_action(action, ctx)
                        return result

                    def wrapped_pinned(self_watch):
                        ctx["in_pinned"] = True
                        try:
                            return real_pinned(self_watch)
                        finally:
                            ctx["in_pinned"] = False

                    def wrapped_rename(src, dst, *args, **kwargs):
                        if Path(src) == self.lock:
                            ctx["renamed"] += 1
                        return real_rename(src, dst, *args, **kwargs)

                    try:
                        with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                                mock.patch.object(self.module._ScopedTreeWatch, "assert_pinned_files_unchanged", wrapped_pinned), \
                                mock.patch.object(self.module.os, "lstat", wrapped_lstat), \
                                mock.patch.object(self.module.os, "rename", wrapped_rename):
                            ok, error, request = self.prepare()
                        self.assertEqual(ctx["fired"], 1)
                        self.assertEqual(ctx["renamed"], 0)
                        self.assertFalse(ok, error)
                        self.assertIn(expected_errors[action], error)
                        self.assertNotIn("index_lock_postcondition_failed", error)
                        self.assertNotIn("live_process", error)
                        self.assertNotIn("lease_changed_before_handover", error)
                        self.assertNotIn("workspace_path", request.metadata)
                        if action == "lease_active_true":
                            self.assertEqual(
                                {k: v for k, v in self.leases[self.task["id"]].items() if k != "active"},
                                prior_lease,
                            )
                        else:
                            self.assertEqual(self.leases[self.task["id"]], prior_lease)
                        self.assertEqual(self.index.read_bytes(), self.original)
                        self.assertTrue(self.lock.exists())
                        if "competing_ino" in ctx:
                            self.assertEqual(self.lock.lstat().st_ino, ctx["competing_ino"])
                            self.assertEqual(self.lock.read_bytes(), ctx["competing_bytes"])
                        else:
                            self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                            self.assertEqual(self.lock.read_bytes(), b"")
                        self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                    finally:
                        cleanup_action_state(ctx)
                    self.assertFalse(ref_lock.exists())

            for action in (
                "edit_guide",
                "hardlink_and_write_guide",
                "create_extra_py",
                "external_git_update_ref_start",
                "lease_active_true",
                "same_branch_ref_prepare",
                "competing_xb_lock",
            ):
                with self.subTest(phase="post_rename", action=action):
                    info = self._setup_clean_zero_lock()
                    orig_lock_ino = info.st_ino
                    aged = self._aged_time_ns(info, 4560)
                    prior_lease = dict(self.leases[self.task["id"]])
                    ctx = {"fired": 0}

                    def wrapped_rename_post(src, dst, *args, **kwargs):
                        result = real_rename(src, dst, *args, **kwargs)
                        if Path(src) == self.lock and ctx["fired"] == 0:
                            ctx["fired"] += 1
                            run_action(action, ctx)
                        return result

                    try:
                        with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                                mock.patch.object(self.module.os, "rename", wrapped_rename_post):
                            ok, error, request = self.prepare()
                        self.assertEqual(ctx["fired"], 1)
                        self.assertFalse(ok, error)
                        self.assertIn(expected_errors[action], error)
                        self.assertNotIn("index_lock_postcondition_failed", error)
                        self.assertNotIn("live_process", error)
                        self.assertNotIn("lease_changed_before_handover", error)
                        self.assertNotIn("workspace_path", request.metadata)
                        if action == "lease_active_true":
                            self.assertEqual(
                                {k: v for k, v in self.leases[self.task["id"]].items() if k != "active"},
                                prior_lease,
                            )
                        else:
                            self.assertEqual(self.leases[self.task["id"]], prior_lease)
                        self.assertEqual(self.index.read_bytes(), self.original)
                        self.assertTrue(self.lock.exists())
                        if "competing_ino" in ctx:
                            self.assertEqual(self.lock.lstat().st_ino, ctx["competing_ino"])
                            self.assertEqual(self.lock.read_bytes(), ctx["competing_bytes"])
                        else:
                            self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                            self.assertEqual(self.lock.read_bytes(), b"")
                        self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                    finally:
                        cleanup_action_state(ctx)
                    self.assertFalse(ref_lock.exists())

            with self.subTest(phase="positive_control_zero_lstat_in_release_watch"):
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                real_add_watch = self.module._ScopedTreeWatch._add_watch
                trace = {
                    "order": [],
                    "pinned_calls": 0,
                    "in_release_events": False,
                    "release_file_lstats": [],
                    "release_add_watch_calls": [],
                }

                def wrapped_pinned_ok(self_watch):
                    trace["pinned_calls"] += 1
                    trace["order"].append("pinned")
                    return real_pinned(self_watch)

                def wrapped_add_watch_ok(self_watch, path, *, mask, bucket):
                    if trace["in_release_events"]:
                        trace["release_add_watch_calls"].append(os.fsdecode(path))
                    return real_add_watch(self_watch, path, mask=mask, bucket=bucket)

                def wrapped_rename_ok(src, dst, *args, **kwargs):
                    if Path(src) == self.lock:
                        trace["order"].append("rename")
                    return real_rename(src, dst, *args, **kwargs)

                def wrapped_events_ok(self_watch, *, allowed_release_events=None):
                    if allowed_release_events is not None:
                        trace["order"].append("release_events")
                        trace["in_release_events"] = True
                    try:
                        return real_events(self_watch, allowed_release_events=allowed_release_events)
                    finally:
                        if allowed_release_events is not None:
                            trace["in_release_events"] = False

                def wrapped_lstat_ok(path, *args, **kwargs):
                    if trace["in_release_events"]:
                        p = os.fsdecode(path)
                        if p in (new_file_str, guide_str):
                            trace["release_file_lstats"].append(p)
                    return real_lstat(path, *args, **kwargs)

                with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                        mock.patch.object(self.module._ScopedTreeWatch, "assert_pinned_files_unchanged", wrapped_pinned_ok), \
                        mock.patch.object(self.module._ScopedTreeWatch, "_add_watch", wrapped_add_watch_ok), \
                        mock.patch.object(self.module._ScopedTreeWatch, "assert_events_unchanged", wrapped_events_ok), \
                        mock.patch.object(self.module.os, "lstat", wrapped_lstat_ok), \
                        mock.patch.object(self.module.os, "rename", wrapped_rename_ok):
                    ok, error, request = self.prepare()
                self.assertTrue(ok, error)
                self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                self.assertEqual(trace["pinned_calls"], 1)
                self.assertEqual(trace["order"], ["pinned", "rename", "release_events"])
                self.assertEqual(trace["release_file_lstats"], [])
                self.assertEqual(trace["release_add_watch_calls"], [])
                self.assertFalse(self.lock.exists())
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(list(gitdir.glob("stale-lock-*")), [])


        for _part in (
            _part_revalidates_clean_state_across_second_user_scan,
            _part_preserves_lock_on_late_authority_or_worktree_mutation,
            _part_tree_watch_release_mutation_hardlink_and_fail_closed,
            _part_refuses_new_external_hardlink_created_after_private_status,
            _part_catches_activity_during_pinned_lstat_pass,
        ):
            self.leases[self.task["id"]] = dict(initial_lease)
            _part()

    def test_stale_zero_index_lock_live_git_and_release_proc_scan_races(self):
        initial_lease = dict(self.leases[self.task["id"]])

        def _part_refuses_external_git_dir_work_tree_and_head_lock():
            other_repo = self.root / "unrelated-repo"
            other_repo.mkdir()
            self.fixture._git(other_repo, "init", "-b", "main")
            (other_repo / "file.txt").write_text("unrelated\n", encoding="utf-8")
            self.fixture._git(other_repo, "add", "file.txt")
            self.fixture._git(
                other_repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                "commit", "-m", "unrelated initial",
            )
            gitdir = self.index.parent
            rel_gitdir = os.path.relpath(gitdir, self.repo)
            initial_lease = dict(self.leases[self.task["id"]])
            target_ptr_bytes = (self.workspace / ".git").read_bytes()

            def assert_refused_clean(expected_err, orig_lock_ino, prior_lease, aged):
                with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                    ok, error, request = self.prepare()
                self.assertFalse(ok, error)
                self.assertIn(expected_err, error)
                self.assertNotIn("workspace_path", request.metadata)
                self.assertEqual(self.leases[self.task["id"]], prior_lease)
                self.assertTrue(self.lock.exists())
                self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                self.assertEqual(self.lock.read_bytes(), b"")
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(list(gitdir.glob("stale-lock-*")), [])

            def assert_recovered_clean(aged):
                with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                    ok, error, request = self.prepare()
                self.assertTrue(ok, error)
                self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                self.assertFalse(self.lock.exists())
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)

            def assert_live_target_prepare(proc):
                proc.stdin.write(f"verify HEAD {self.head}\nprepare\n")
                proc.stdin.flush()
                self.assertEqual(proc.stdout.readline().strip(), "prepare: ok")
                self.assertTrue((gitdir / "HEAD.lock").exists())

            with self.subTest("git_dir_eq_prepare_head_lock"):
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                with self._git_update_ref_tx(
                    ["git", f"--git-dir={gitdir}", "update-ref", "--stdin"],
                    cwd="/", verify_head=self.head, prepare=True,
                ):
                    self.assertTrue((gitdir / "HEAD.lock").exists())
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                        ok, error, request = self.prepare()
                    self.assertFalse(ok, error)
                    self.assertTrue(
                        "index_lock_git_operation_in_progress" in error or "index_lock_in_use" in error,
                        error,
                    )
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertEqual(self.leases[self.task["id"]], prior_lease)
                    self.assertEqual(self.lock.lstat().st_ino, info.st_ino)
                    self.assertEqual(self.index.read_bytes(), self.original)

            for label, cmd, cwd, env in (
                ("git_dir_eq_start_only", ["git", f"--git-dir={gitdir}", "update-ref", "--stdin"], "/", None),
                ("git_dir_eq_trailing_slash", ["git", f"--git-dir={gitdir}/", "update-ref", "--stdin"], "/", None),
                ("git_dir_eq_relative_cwd", ["git", f"--git-dir={rel_gitdir}", "update-ref", "--stdin"], self.repo, None),
                (
                    "work_tree_eq_with_unrelated_git_dir",
                    ["git", f"--git-dir={other_repo / '.git'}", f"--work-tree={self.workspace}", "update-ref", "--stdin"],
                    "/",
                    None,
                ),
                (
                    "git_dir_env_var",
                    ["git", "update-ref", "--stdin"],
                    "/",
                    dict(os.environ, GIT_DIR=str(gitdir)),
                ),
            ):
                with self.subTest(label):
                    info = self._setup_clean_zero_lock()
                    aged = self._aged_time_ns(info, 4560)
                    with self._git_update_ref_tx(cmd, cwd=cwd, env=env):
                        self.assertFalse((gitdir / "HEAD.lock").exists())
                        with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                            self.refused("index_lock_in_use")

            with self.subTest("orphan_head_lock_without_live_process"):
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                head_lock = gitdir / "HEAD.lock"
                head_lock.write_text(self.head + "\n", encoding="utf-8")
                try:
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                        self.refused("index_lock_git_operation_in_progress")
                finally:
                    head_lock.unlink(missing_ok=True)

            # P1 regressions (PR #9602 @36d60899): Git chdirs to --work-tree / GIT_WORK_TREE
            # after startup, so /proc/<pid>/cwd cannot recover the base used for relative ptr.
            for label, cmd, use_env in (
                ("p1_chdir_work_tree_cli_git_dir_ptr", ["git", "--git-dir=ptr", "--work-tree=..", "update-ref", "--stdin"], False),
                ("p1_chdir_work_tree_env_git_dir_ptr", ["git", "update-ref", "--stdin"], True),
            ):
                with self.subTest(label):
                    repo_o = self.root / label
                    sub = repo_o / "sub"
                    sub.mkdir(parents=True)
                    self.fixture._git(repo_o, "init", "-q", "-b", "main")
                    (sub / "ptr").write_bytes(target_ptr_bytes)
                    (repo_o / "ptr").write_text(f"gitdir: {repo_o.resolve() / '.git'}\n", encoding="utf-8")
                    env = dict(os.environ, GIT_DIR="ptr", GIT_WORK_TREE="..") if use_env else None
                    check_cmd = (
                        ["rev-parse", "--absolute-git-dir"]
                        if use_env
                        else ["--git-dir=ptr", "--work-tree=..", "rev-parse", "--absolute-git-dir"]
                    )
                    resolved = subprocess.run(
                        ["git", *check_cmd], cwd=sub, env=env,
                        capture_output=True, text=True, check=True,
                    ).stdout.strip()
                    self.assertTrue(os.path.samefile(resolved, gitdir))
                    info = self._setup_clean_zero_lock()
                    aged = self._aged_time_ns(info, 4560)
                    prior_lease = dict(self.leases[self.task["id"]])
                    with self._git_update_ref_tx(cmd, cwd=sub, env=env) as proc:
                        self.assertEqual(os.readlink(f"/proc/{proc.pid}/cwd"), str(repo_o.resolve()))
                        assert_refused_clean("index_lock_process_view_unknown", info.st_ino, prior_lease, aged)
                        assert_live_target_prepare(proc)
                    self.assertFalse((gitdir / "HEAD.lock").exists())

            # P2 regressions (PR #9602 @36d60899): repo-less stdin Git processes must not
            # block unlocked dispatch, while locked stale 0-byte recovery stays fail-closed.
            non_repo_dir = self.root / "non-repo-empty"
            non_repo_dir.mkdir()
            uncreated_wt = self.root / "brand-new-uncreated-wt"
            for label, cmd in (
                ("p2_hash_object_stdin", ["git", "hash-object", "--stdin"]),
                ("p2_patch_id_stable", ["git", "patch-id", "--stable"]),
            ):
                with self.subTest(f"{label}_unlocked_and_locked"):
                    proc = subprocess.Popen(
                        cmd, cwd=non_repo_dir,
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        text=True,
                    )
                    try:
                        self.assertIsNone(proc.poll())
                        # Unlocked contrast: shared scanner and prepare() must succeed.
                        self.lock.unlink(missing_ok=True)
                        self.assertFalse(
                            self.module._scan_process_users((str(self.workspace), str(gitdir)), prefix="checkout")
                        )
                        self.assertFalse(
                            self.module._scan_process_users((str(uncreated_wt),), prefix="checkout")
                        )
                        self.assertFalse(self.module._worktree_has_live_process(self.workspace))
                        ok, error, request = self.prepare()
                        self.assertTrue(ok, error)
                        self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                        self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
                        self.leases[self.task["id"]] = dict(initial_lease)

                        # Locked contrast: stale 0-byte recovery fails closed while Git is alive.
                        info = self._setup_clean_zero_lock()
                        aged = self._aged_time_ns(info, 4560)
                        prior_lease = dict(self.leases[self.task["id"]])
                        assert_refused_clean("active git process", info.st_ino, prior_lease, aged)
                        proc.stdin.close()
                        proc.wait(timeout=5)
                        self.assertEqual(proc.returncode, 0)
                        assert_recovered_clean(aged)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                        if proc.stdin and not proc.stdin.closed:
                            proc.communicate(timeout=5)
                        else:
                            proc.stdout.close()
                            proc.stderr.close()
                            proc.wait(timeout=5)
                        self.leases[self.task["id"]] = dict(initial_lease)

            # Ensure P2 fix preserves unlocked refusals on real target users, FDs, and locks.
            for label, cmd, cwd, env in (
                ("unlocked_target_cwd", ["git", "update-ref", "--stdin"], self.workspace, None),
                ("unlocked_target_git_dir_eq", ["git", f"--git-dir={gitdir}", "update-ref", "--stdin"], "/", None),
                ("unlocked_target_git_dir_env", ["git", "update-ref", "--stdin"], "/", dict(os.environ, GIT_DIR=str(gitdir))),
                (
                    "unlocked_target_work_tree_eq",
                    ["git", f"--git-dir={other_repo / '.git'}", f"--work-tree={self.workspace}", "update-ref", "--stdin"],
                    "/",
                    None,
                ),
            ):
                with self.subTest(label):
                    self.lock.unlink(missing_ok=True)
                    with self._git_update_ref_tx(cmd, cwd=cwd, env=env):
                        self.refused("index_lock_in_use", locked=False)

            with self.subTest("unlocked_target_open_fd"):
                self.lock.unlink(missing_ok=True)
                with self.source.open("rb") as held:
                    holder = subprocess.Popen(
                        [sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
                        cwd="/", pass_fds=(held.fileno(),), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                    )
                    try:
                        held.close()
                        self.assertEqual(holder.stdout.readline().strip(), "ready")
                        self.refused("index_lock_in_use", locked=False)
                    finally:
                        holder.communicate(timeout=5)

            with self.subTest("unlocked_target_head_lock"):
                self.lock.unlink(missing_ok=True)
                head_lock = gitdir / "HEAD.lock"
                head_lock.write_text(self.head + "\n", encoding="utf-8")
                try:
                    self.refused("index_lock_git_operation_in_progress", locked=False)
                finally:
                    head_lock.unlink(missing_ok=True)

            # Unrelated -m note F_WRLCK lease must survive both unlocked and locked prepare().
            with self.subTest("unrelated_repo_m_note_preserves_f_wrlck"):
                note = other_repo / "note"
                note.write_bytes(f"gitdir: {gitdir}\n".encode())
                fd = os.open(note, os.O_RDONLY)
                try:
                    fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
                    fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)
                    self.assertEqual(fcntl.fcntl(fd, fcntl.F_GETLEASE), fcntl.F_WRLCK)
                    with self._git_update_ref_tx(["git", "update-ref", "--stdin", "-m", "note"], cwd=other_repo):
                        self.lock.unlink(missing_ok=True)
                        ok, error, _ = self.prepare()
                        self.assertTrue(ok, error)
                        self.assertEqual(fcntl.fcntl(fd, fcntl.F_GETLEASE), fcntl.F_WRLCK)
                        self.leases[self.task["id"]] = dict(initial_lease)
                        info = self._setup_clean_zero_lock()
                        aged = self._aged_time_ns(info, 4560)
                        assert_refused_clean("active git process", info.st_ino, dict(initial_lease), aged)
                        self.assertEqual(fcntl.fcntl(fd, fcntl.F_GETLEASE), fcntl.F_WRLCK)
                finally:
                    os.close(fd)
                    note.unlink(missing_ok=True)
                    self.leases[self.task["id"]] = dict(initial_lease)

            # Indirect / symlink / pointer / alias / unlinked / retargeted / bare cases:
            # stale 0-byte recovery fails closed uniformly on any live same-UID Git process.
            current = self.root / "current"
            current.symlink_to(gitdir)
            ptr_dir = self.root / "ptr-dir"
            ptr_dir.mkdir()
            pointer = ptr_dir / "gitptr"
            pointer.write_bytes(target_ptr_bytes)
            ext_cwd = self.root / "ext-cwd"
            ext_cwd.mkdir()
            (ext_cwd / ".git").write_text(f"gitdir: {os.path.relpath(gitdir, ext_cwd)}\n", encoding="utf-8")
            raw_ptr_dir = self.root / "raw-ptr-dir"
            raw_ptr_dir.mkdir()
            (raw_ptr_dir / "admin\ndir").symlink_to(gitdir)
            raw_ptr = raw_ptr_dir / "ptr-newline"
            raw_ptr.write_bytes(b"gitdir: admin\ndir\n")
            git_alias = self.root / "git.real"
            git_alias.symlink_to(Path(os.path.realpath(shutil.which("git"))))
            deleted_link_dir = self.root / "deleted-suffix-dir"
            deleted_link_dir.mkdir()
            admin_deleted_link = deleted_link_dir / "admin (deleted)"
            admin_deleted_link.symlink_to(gitdir)
            spec_root = self.root / "spec-root"
            spec_sub = spec_root / "sub"
            spec_sub.mkdir(parents=True)
            (spec_sub / "ptr").write_bytes(target_ptr_bytes)
            bare_repo = self.root / "unrelated-bare.git"
            self.fixture._git(self.root, "init", "--bare", "-q", "-b", "main", str(bare_repo))
            ambig_bare = self.root / "ambig-bare.git"
            self.fixture._git(self.root, "init", "--bare", "-q", "-b", "main", str(ambig_bare))
            (ambig_bare / ".git").write_bytes(target_ptr_bytes)

            try:
                for label, cmd, cwd, env, expected_err, unlink_path in (
                    (
                        "git_dir_separate_arg",
                        ["git", "--git-dir", str(gitdir), "update-ref", "--stdin"],
                        "/", None, "index_lock_in_use", None,
                    ),
                    (
                        "symlink_dotdot_git_dir_eq",
                        ["git", f"--git-dir=current/../{gitdir.name}", "update-ref", "--stdin"],
                        self.root, None, "index_lock_in_use", None,
                    ),
                    (
                        "git_dir_eq_external_pointer",
                        ["git", f"--git-dir={pointer}", "update-ref", "--stdin"],
                        "/", None, "index_lock_process_view_unknown", None,
                    ),
                    (
                        "git_dir_raw_embedded_newline",
                        ["git", f"--git-dir={raw_ptr}", "update-ref", "--stdin"],
                        "/", None, "index_lock_process_view_unknown", None,
                    ),
                    (
                        "external_cwd_relative_dotgit",
                        ["git", "update-ref", "--stdin"],
                        ext_cwd, None, "index_lock_process_view_unknown", None,
                    ),
                    (
                        "empty_dash_C_git_dir_eq",
                        ["git", "-C", "", f"--git-dir={gitdir}", "update-ref", "--stdin"],
                        "/", None, "index_lock_in_use", None,
                    ),
                    (
                        "git_real_symlink_alias",
                        [str(git_alias), f"--git-dir={pointer}", "update-ref", "--stdin"],
                        "/", None, "index_lock_process_view_unknown", None,
                    ),
                    (
                        "literal_deleted_suffix_symlink",
                        ["git", f"--git-dir={admin_deleted_link}", "update-ref", "--stdin"],
                        "/", None, "index_lock_in_use", None,
                    ),
                    (
                        "speculative_C_unlinked_ptr",
                        ["git", "-C", "sub", "--git-dir=ptr", "update-ref", "--stdin"],
                        spec_root, None, "index_lock_process_view_unknown", spec_sub / "ptr",
                    ),
                    (
                        "ambiguous_bare_dotgit_unlinked",
                        ["git", "update-ref", "--stdin"],
                        ambig_bare, None, "index_lock_process_view_unknown", ambig_bare / ".git",
                    ),
                    (
                        "target_gitdir_cwd",
                        ["git", "update-ref", "--stdin"],
                        gitdir, None, "index_lock_in_use", None,
                    ),
                ):
                    with self.subTest(label):
                        info = self._setup_clean_zero_lock()
                        aged = self._aged_time_ns(info, 4560)
                        prior_lease = dict(self.leases[self.task["id"]])
                        with self._git_update_ref_tx(cmd, cwd=cwd, env=env) as proc:
                            if unlink_path is not None:
                                unlink_path.unlink()
                            assert_refused_clean(expected_err, info.st_ino, prior_lease, aged)
                            assert_live_target_prepare(proc)
                        self.assertFalse((gitdir / "HEAD.lock").exists())
            finally:
                current.unlink(missing_ok=True)

            # Unrelated bare repo git processes must not block unlocked dispatch.
            for label, bare_cwd in (("bare_root", bare_repo), ("bare_refs_subdir", bare_repo / "refs")):
                with self.subTest(f"p2_unrelated_{label}_unlocked"):
                    self.lock.unlink(missing_ok=True)
                    try:
                        with self._git_update_ref_tx(["git", "update-ref", "--stdin"], cwd=bare_cwd):
                            self.assertFalse(self.module._worktree_has_live_process(self.workspace))
                            ok, error, request = self.prepare()
                            self.assertTrue(ok, error)
                            self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                    finally:
                        self.leases[self.task["id"]] = dict(initial_lease)

            # Non-git process in a dir with a .git FIFO must never block recovery.
            with self.subTest("fifo_dotgit_nonblocking_control"):
                fifo_dir = self.root / "fifo-dotgit-dir"
                fifo_dir.mkdir()
                os.mkfifo(fifo_dir / ".git")
                proc = subprocess.Popen(
                    ["sh", "-c", "printf 'ready\n'; read line"],
                    cwd=fifo_dir, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                try:
                    self.assertEqual(proc.stdout.readline().strip(), "ready")
                    info = self._setup_clean_zero_lock()
                    aged = self._aged_time_ns(info, 4560)
                    assert_recovered_clean(aged)
                finally:
                    try:
                        if proc.poll() is None:
                            proc.stdin.write("\n")
                            proc.stdin.flush()
                        proc.communicate(timeout=5)
                    except Exception:
                        proc.kill()
                        proc.communicate(timeout=5)
                        raise
                    self.leases[self.task["id"]] = dict(initial_lease)


        def _part_refuses_live_git_started_during_private_index_status():
            real_index_git = self.module._index_git
            gitdir = self.index.parent

            for label, cmd, cwd in (
                ("in_worktree", ["git", "update-ref", "--stdin"], self.workspace),
                ("external_git_dir_eq", ["git", f"--git-dir={gitdir}", "update-ref", "--stdin"], "/"),
            ):
                with self.subTest(label):
                    info = self._setup_clean_zero_lock()
                    orig_lock_ino = info.st_ino
                    aged = self._aged_time_ns(info, 4560)
                    prior_lease = dict(self.leases[self.task["id"]])
                    holder = {"proc": None, "fired": 0}

                    def wrapped_index_git(worktree, *args, **kwargs):
                        if kwargs.get("index") is not None and "status" in args and holder["fired"] == 0:
                            holder["fired"] += 1
                            proc = subprocess.Popen(
                                cmd,
                                cwd=cwd,
                                stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                text=True,
                            )
                            holder["proc"] = proc
                            proc.stdin.write("start\n")
                            proc.stdin.flush()
                            self.assertEqual(proc.stdout.readline().strip(), "start: ok")
                        return real_index_git(worktree, *args, **kwargs)

                    try:
                        with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                                mock.patch.object(self.module, "_index_git", wrapped_index_git):
                            ok, error, request = self.prepare()
                        self.assertEqual(holder["fired"], 1)
                        self.assertFalse(ok, error)
                        self.assertIn("index_lock_in_use", error)
                        self.assertNotIn("live_process", error)
                        self.assertNotIn("workspace_path", request.metadata)
                        self.assertEqual(self.leases[self.task["id"]], prior_lease)
                        self.assertTrue(self.lock.exists())
                        self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                        self.assertEqual(self.lock.read_bytes(), b"")
                        self.assertEqual(self.index.read_bytes(), self.original)
                        self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                    finally:
                        proc = holder["proc"]
                        if proc is not None:
                            try:
                                if proc.poll() is None:
                                    proc.stdin.write("abort\n")
                                    proc.stdin.flush()
                                    abort_line = proc.stdout.readline().strip()
                                    _, stderr = proc.communicate(timeout=5)
                                    self.assertEqual(abort_line, "abort: ok", stderr)
                                    self.assertEqual(proc.returncode, 0, stderr)
                                else:
                                    proc.communicate(timeout=5)
                            except Exception:
                                proc.kill()
                                proc.communicate(timeout=5)
                                raise


        def _part_refuses_live_git_started_during_state_only_authorize():
            real_state_only = self.module._authorize_state_only
            gitdir = self.index.parent

            for label, target_call in (
                ("first_state_only_authorize", 1),
                ("release_verify_authority", 3),
            ):
                with self.subTest(label):
                    info = self._setup_clean_zero_lock()
                    orig_lock_ino = info.st_ino
                    aged = self._aged_time_ns(info, 4560)
                    prior_lease = dict(self.leases[self.task["id"]])
                    state = {"calls": 0, "proc": None}

                    def wrapped_state_only(*args, **kwargs):
                        state["calls"] += 1
                        if state["calls"] == target_call:
                            proc = subprocess.Popen(
                                ["git", "update-ref", "--stdin"],
                                cwd=self.workspace,
                                stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                text=True,
                            )
                            state["proc"] = proc
                            proc.stdin.write("start\n")
                            proc.stdin.flush()
                            self.assertEqual(proc.stdout.readline().strip(), "start: ok")
                        return real_state_only(*args, **kwargs)

                    try:
                        with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                                mock.patch.object(self.module, "_authorize_state_only", wrapped_state_only):
                            ok, error, request = self.prepare()
                        self.assertEqual(state["calls"], 2 if target_call == 1 else 3)
                        self.assertFalse(ok, error)
                        self.assertIn("index_lock_in_use", error)
                        self.assertNotIn("live_process", error)
                        self.assertNotIn("workspace_path", request.metadata)
                        self.assertEqual(self.leases[self.task["id"]], prior_lease)
                        self.assertTrue(self.lock.exists())
                        self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                        self.assertEqual(self.lock.read_bytes(), b"")
                        self.assertEqual(self.index.read_bytes(), self.original)
                        self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                    finally:
                        proc = state["proc"]
                        if proc is not None:
                            try:
                                if proc.poll() is None:
                                    proc.stdin.write("abort\n")
                                    proc.stdin.flush()
                                    abort_line = proc.stdout.readline().strip()
                                    _, stderr = proc.communicate(timeout=5)
                                    self.assertEqual(abort_line, "abort: ok", stderr)
                                    self.assertEqual(proc.returncode, 0, stderr)
                                else:
                                    proc.communicate(timeout=5)
                            except Exception:
                                proc.kill()
                                proc.communicate(timeout=5)
                                raise


        def _part_refuses_git_spawned_during_release_proc_scan():
            gitdir = self.index.parent
            real_iterdir = Path.iterdir
            real_readlink = os.readlink
            real_rename = os.rename
            real_scan = self.module._scan_process_users
            real_read_bytes = Path.read_bytes

            def stop_proc(proc, *, abort_git=False):
                if proc is None:
                    return
                try:
                    if proc.poll() is None:
                        if abort_git:
                            proc.stdin.write("abort\n")
                            proc.stdin.flush()
                            abort_line = proc.stdout.readline().strip()
                            _, stderr = proc.communicate(timeout=5)
                            self.assertEqual(abort_line, "abort: ok", stderr)
                            self.assertEqual(proc.returncode, 0, stderr)
                        else:
                            proc.stdin.write("\n")
                            proc.stdin.flush()
                            proc.communicate(timeout=5)
                    else:
                        proc.communicate(timeout=5)
                except Exception:
                    proc.kill()
                    proc.communicate(timeout=5)
                    raise

            def start_benign():
                proc = subprocess.Popen(
                    ["sh", "-c", "printf 'ready\\n'; read line"],
                    cwd="/",
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                self.assertEqual(proc.stdout.readline().strip(), "ready")
                return proc

            with self.subTest("git_spawned_during_release_proc_scan_pass0"):
                info = self._setup_clean_zero_lock()
                orig_lock_ino = info.st_ino
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                benign = start_benign()
                holder = {
                    "post_rename": False, "in_release_scan": False,
                    "iterdir_calls": 0, "git_proc": None, "spawned": False,
                }

                def wrapped_rename(src, dst, *args, **kwargs):
                    result = real_rename(src, dst, *args, **kwargs)
                    if Path(src) == self.lock:
                        holder["post_rename"] = True
                    return result

                def wrapped_scan(*args, **kwargs):
                    if holder["post_rename"]:
                        holder["in_release_scan"] = True
                    try:
                        return real_scan(*args, **kwargs)
                    finally:
                        holder["in_release_scan"] = False

                def wrapped_iterdir(path):
                    if holder["in_release_scan"] and path == Path("/proc"):
                        holder["iterdir_calls"] += 1
                        pids = [str(os.getpid()), str(benign.pid)]
                        if holder["git_proc"] is not None and holder["iterdir_calls"] >= 2:
                            pids.append(str(holder["git_proc"].pid))
                        return iter(path / pid for pid in pids)
                    return real_iterdir(path)

                def wrapped_readlink(path, *args, **kwargs):
                    result = real_readlink(path, *args, **kwargs)
                    if (
                        holder["in_release_scan"]
                        and not holder["spawned"]
                        and os.fsdecode(path) == f"/proc/{benign.pid}/cwd"
                    ):
                        holder["spawned"] = True
                        proc = subprocess.Popen(
                            ["git", f"--git-dir={gitdir}", "update-ref", "--stdin"],
                            cwd="/",
                            stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                        )
                        holder["git_proc"] = proc
                        proc.stdin.write("start\n")
                        proc.stdin.flush()
                        self.assertEqual(proc.stdout.readline().strip(), "start: ok")
                        holder["hold_locks_at_start_ok"] = [
                            p.name for p in gitdir.glob("stale-lock-*/index.lock")
                        ]
                    return result

                try:
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                            mock.patch.object(self.module.os, "rename", wrapped_rename), \
                            mock.patch.object(self.module, "_scan_process_users", wrapped_scan), \
                            mock.patch.object(Path, "iterdir", wrapped_iterdir), \
                            mock.patch.object(self.module.os, "readlink", wrapped_readlink):
                        ok, error, request = self.prepare()
                    self.assertTrue(holder["spawned"])
                    self.assertTrue(holder.get("hold_locks_at_start_ok"))
                    self.assertGreaterEqual(holder["iterdir_calls"], 2)
                    self.assertFalse(ok, error)
                    self.assertIn("index_lock_in_use", error)
                    self.assertNotIn("live_process", error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertEqual(self.leases[self.task["id"]], prior_lease)
                    self.assertTrue(self.lock.exists())
                    self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                    self.assertEqual(self.lock.read_bytes(), b"")
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                finally:
                    stop_proc(holder["git_proc"], abort_git=True)
                    stop_proc(benign)

            with self.subTest("existing_process_execs_git_during_release_proc_scan_pass0"):
                info = self._setup_clean_zero_lock()
                orig_lock_ino = info.st_ino
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                helper = subprocess.Popen(
                    ["sh", "-c", "printf 'ready\\n'; IFS= read -r gd; exec git \"--git-dir=$gd\" update-ref --stdin"],
                    cwd="/",
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                self.assertEqual(helper.stdout.readline().strip(), "ready")
                holder = {
                    "post_rename": False, "in_release_scan": False,
                    "iterdir_calls": 0, "execed": False,
                }

                def wrapped_rename(src, dst, *args, **kwargs):
                    result = real_rename(src, dst, *args, **kwargs)
                    if Path(src) == self.lock:
                        holder["post_rename"] = True
                    return result

                def wrapped_scan(*args, **kwargs):
                    if holder["post_rename"]:
                        holder["in_release_scan"] = True
                    try:
                        return real_scan(*args, **kwargs)
                    finally:
                        holder["in_release_scan"] = False

                def wrapped_iterdir(path):
                    if holder["in_release_scan"] and path == Path("/proc"):
                        holder["iterdir_calls"] += 1
                        return iter(path / pid for pid in (str(os.getpid()), str(helper.pid)))
                    return real_iterdir(path)

                def wrapped_readlink(path, *args, **kwargs):
                    result = real_readlink(path, *args, **kwargs)
                    if (
                        holder["in_release_scan"]
                        and not holder["execed"]
                        and os.fsdecode(path) == f"/proc/{helper.pid}/cwd"
                    ):
                        holder["execed"] = True
                        helper.stdin.write(f"{gitdir}\nstart\n")
                        helper.stdin.flush()
                        self.assertEqual(helper.stdout.readline().strip(), "start: ok")
                        holder["hold_locks_at_start_ok"] = [
                            p.name for p in gitdir.glob("stale-lock-*/index.lock")
                        ]
                    return result

                try:
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                            mock.patch.object(self.module.os, "rename", wrapped_rename), \
                            mock.patch.object(self.module, "_scan_process_users", wrapped_scan), \
                            mock.patch.object(Path, "iterdir", wrapped_iterdir), \
                            mock.patch.object(self.module.os, "readlink", wrapped_readlink):
                        ok, error, request = self.prepare()
                    self.assertTrue(holder["execed"])
                    self.assertTrue(holder.get("hold_locks_at_start_ok"))
                    self.assertGreaterEqual(holder["iterdir_calls"], 2)
                    self.assertFalse(ok, error)
                    self.assertIn("index_lock_in_use", error)
                    self.assertNotIn("live_process", error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertEqual(self.leases[self.task["id"]], prior_lease)
                    self.assertTrue(self.lock.exists())
                    self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                    self.assertEqual(self.lock.read_bytes(), b"")
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                finally:
                    stop_proc(helper, abort_git=holder["execed"])

            with self.subTest("unbounded_proc_churn_fails_closed"):
                info = self._setup_clean_zero_lock()
                orig_lock_ino = info.st_ino
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                benign = start_benign()
                holder = {
                    "post_rename": False, "in_release_scan": False,
                    "iterdir_calls": 0, "cmdline_calls": 0,
                }
                cmdline_target = Path(f"/proc/{benign.pid}/cmdline")

                def wrapped_rename(src, dst, *args, **kwargs):
                    result = real_rename(src, dst, *args, **kwargs)
                    if Path(src) == self.lock:
                        holder["post_rename"] = True
                    return result

                def wrapped_scan(*args, **kwargs):
                    if holder["post_rename"]:
                        holder["in_release_scan"] = True
                    try:
                        return real_scan(*args, **kwargs)
                    finally:
                        holder["in_release_scan"] = False

                def wrapped_iterdir(path):
                    if holder["in_release_scan"] and path == Path("/proc"):
                        holder["iterdir_calls"] += 1
                        return iter(path / pid for pid in (str(os.getpid()), str(benign.pid)))
                    return real_iterdir(path)

                def wrapped_read_bytes(path_self):
                    if holder["in_release_scan"] and path_self == cmdline_target:
                        holder["cmdline_calls"] += 1
                        return f"churn-{holder['cmdline_calls']}\0".encode()
                    return real_read_bytes(path_self)

                try:
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                            mock.patch.object(self.module.os, "rename", wrapped_rename), \
                            mock.patch.object(self.module, "_scan_process_users", wrapped_scan), \
                            mock.patch.object(Path, "iterdir", wrapped_iterdir), \
                            mock.patch.object(Path, "read_bytes", wrapped_read_bytes):
                        ok, error, request = self.prepare()
                    self.assertEqual(holder["iterdir_calls"], self.module._SCAN_PROCESS_USERS_MAX_PASSES)
                    self.assertFalse(ok, error)
                    self.assertIn("index_lock_process_view_unknown", error)
                    self.assertIn("process churn during scan", error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertEqual(self.leases[self.task["id"]], prior_lease)
                    self.assertTrue(self.lock.exists())
                    self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                    self.assertEqual(self.lock.read_bytes(), b"")
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                finally:
                    stop_proc(benign)

            with self.subTest("benign_process_spawned_during_release_proc_scan_converges_and_succeeds"):
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                fd_before = self._fd_count()
                benign1 = start_benign()
                holder = {
                    "post_rename": False, "in_release_scan": False,
                    "iterdir_calls": 0, "benign2": None, "spawned": False,
                }

                def wrapped_rename(src, dst, *args, **kwargs):
                    result = real_rename(src, dst, *args, **kwargs)
                    if Path(src) == self.lock:
                        holder["post_rename"] = True
                    return result

                def wrapped_scan(*args, **kwargs):
                    if holder["post_rename"]:
                        holder["in_release_scan"] = True
                    try:
                        return real_scan(*args, **kwargs)
                    finally:
                        holder["in_release_scan"] = False

                def wrapped_iterdir(path):
                    if holder["in_release_scan"] and path == Path("/proc"):
                        holder["iterdir_calls"] += 1
                        pids = [str(os.getpid()), str(benign1.pid)]
                        if holder["benign2"] is not None and holder["iterdir_calls"] >= 2:
                            pids.append(str(holder["benign2"].pid))
                        return iter(path / pid for pid in pids)
                    return real_iterdir(path)

                def wrapped_readlink(path, *args, **kwargs):
                    result = real_readlink(path, *args, **kwargs)
                    if (
                        holder["in_release_scan"]
                        and not holder["spawned"]
                        and os.fsdecode(path) == f"/proc/{benign1.pid}/cwd"
                    ):
                        holder["spawned"] = True
                        holder["benign2"] = start_benign()
                    return result

                try:
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                            mock.patch.object(self.module.os, "rename", wrapped_rename), \
                            mock.patch.object(self.module, "_scan_process_users", wrapped_scan), \
                            mock.patch.object(Path, "iterdir", wrapped_iterdir), \
                            mock.patch.object(self.module.os, "readlink", wrapped_readlink):
                        ok, error, request = self.prepare()
                    self.assertTrue(holder["spawned"])
                    self.assertGreaterEqual(holder["iterdir_calls"], 3)
                    self.assertTrue(ok, error)
                    self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                    self.assertFalse(self.lock.exists())
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                finally:
                    stop_proc(holder["benign2"])
                    stop_proc(benign1)
                self.assertEqual(self._fd_count(), fd_before)


        for _part in (
            _part_refuses_external_git_dir_work_tree_and_head_lock,
            _part_refuses_live_git_started_during_private_index_status,
            _part_refuses_live_git_started_during_state_only_authorize,
            _part_refuses_git_spawned_during_release_proc_scan,
        ):
            self.leases[self.task["id"]] = dict(initial_lease)
            _part()

    def test_stale_zero_index_lock_refuses_in_progress_current_branch_ref_transaction(self):
        gitdir = self.index.parent
        common_dir = Path(self.fixture._git(self.repo, "rev-parse", "--absolute-git-dir"))
        branch_ref = self.git("symbolic-ref", "HEAD")
        parent_sha = self.git("rev-parse", "HEAD^")
        ref_lock = common_dir / f"{branch_ref}.lock"

        with self.subTest("preexisting_same_branch_prepare"):
            info = self._setup_clean_zero_lock()
            orig_lock_ino = info.st_ino
            aged = self._aged_time_ns(info, 4560)
            prior_lease = dict(self.leases[self.task["id"]])
            with self._git_ref_update_tx(branch_ref, parent_sha, self.head):
                self.assertTrue(ref_lock.exists())
                self.assertFalse((gitdir / "HEAD.lock").exists())
                with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                    ok, error, request = self.prepare()
                self.assertFalse(ok, error)
                self.assertIn("index_lock_git_operation_in_progress", error)
                self.assertNotIn("workspace_path", request.metadata)
                self.assertEqual(self.leases[self.task["id"]], prior_lease)
                self.assertTrue(self.lock.exists())
                self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                self.assertEqual(self.lock.read_bytes(), b"")
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
            self.assertFalse(ref_lock.exists())

        with self.subTest("late_same_branch_prepare_before_release_rename"):
            info = self._setup_clean_zero_lock()
            orig_lock_ino = info.st_ino
            aged = self._aged_time_ns(info, 4560)
            prior_lease = dict(self.leases[self.task["id"]])
            real_rename = os.rename
            tx_ctx = {}

            def prepare_tx_before_rename(src, dst, *args, **kwargs):
                if Path(src) == self.lock and "cm" not in tx_ctx:
                    cm = self._git_ref_update_tx(branch_ref, parent_sha, self.head)
                    tx_ctx["cm"] = cm
                    cm.__enter__()
                return real_rename(src, dst, *args, **kwargs)

            try:
                with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                        mock.patch.object(self.module.os, "rename", prepare_tx_before_rename):
                    ok, error, request = self.prepare()
                self.assertIn("cm", tx_ctx)
                self.assertTrue(ref_lock.exists())
                self.assertFalse((gitdir / "HEAD.lock").exists())
                self.assertFalse(ok, error)
                self.assertIn("index_lock_git_operation_in_progress", error)
                self.assertNotIn("workspace_path", request.metadata)
                self.assertEqual(self.leases[self.task["id"]], prior_lease)
                self.assertTrue(self.lock.exists())
                self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                self.assertEqual(self.lock.read_bytes(), b"")
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
            finally:
                if "cm" in tx_ctx:
                    tx_ctx["cm"].__exit__(None, None, None)

        with self.subTest("no_transaction_control"):
            initial_lease = dict(self.leases[self.task["id"]])
            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 4560)
            try:
                with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                    ok, error, request = self.prepare()
                self.assertTrue(ok, error)
                self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                self.assertFalse(self.lock.exists())
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
            finally:
                self.leases[self.task["id"]] = dict(initial_lease)

        with self.subTest("unrelated_branch_transaction_control"):
            initial_lease = dict(self.leases[self.task["id"]])
            other_ref = "refs/heads/task/OTHER-TASK"
            self.fixture._git(self.repo, "update-ref", other_ref, self.head)
            other_lock = common_dir / f"{other_ref}.lock"
            try:
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                other_lock.write_text(f"{self.head}\n", encoding="utf-8")
                self.assertEqual(other_lock.parent, ref_lock.parent)
                with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                    ok, error, request = self.prepare()
                self.assertTrue(ok, error)
                self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                self.assertFalse(self.lock.exists())
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
                self.assertTrue(other_lock.exists())
            finally:
                other_lock.unlink(missing_ok=True)
                self.fixture._git(self.repo, "update-ref", "-d", other_ref)
                self.leases[self.task["id"]] = dict(initial_lease)

        # Symbolic HEAD formatting variants (tab, no-space, standard space) verified against Git 2.43.
        head_file = gitdir / "HEAD"
        orig_head_bytes = head_file.read_bytes()
        for label, head_bytes in (
            ("symref_tab", f"ref:\t{branch_ref}\n".encode("utf-8")),
            ("symref_nospace", f"ref:{branch_ref}\n".encode("utf-8")),
            ("symref_standard_space", f"ref: {branch_ref}\n".encode("utf-8")),
        ):
            with self.subTest(label):
                try:
                    head_file.write_bytes(head_bytes)
                    self.assertEqual(self.git("symbolic-ref", "HEAD"), branch_ref)
                    self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
                    info = self._setup_clean_zero_lock()
                    orig_lock_ino = info.st_ino
                    aged = self._aged_time_ns(info, 4560)
                    prior_lease = dict(self.leases[self.task["id"]])
                    with self._git_ref_update_tx(branch_ref, parent_sha, self.head):
                        self.assertTrue(ref_lock.exists())
                        with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                            ok, error, request = self.prepare()
                        self.assertFalse(ok, error)
                        self.assertIn("index_lock_git_operation_in_progress", error)
                        self.assertNotIn("workspace_path", request.metadata)
                        self.assertEqual(self.leases[self.task["id"]], prior_lease)
                        self.assertTrue(self.lock.exists())
                        self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                        self.assertEqual(self.lock.read_bytes(), b"")
                        self.assertEqual(self.index.read_bytes(), self.original)
                        self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                finally:
                    head_file.write_bytes(orig_head_bytes)

        # Malformed or unauthorized HEAD contents must fail closed.
        for label, bad_head in (
            ("detached_head", f"{self.head}\n".encode("utf-8")),
            ("malformed_multiline_symref", f"ref: {branch_ref}\nextra\n".encode("utf-8")),
            ("wrong_branch_symref", b"ref: refs/heads/task/OTHER\n"),
        ):
            with self.subTest(label):
                try:
                    info = self._setup_clean_zero_lock()
                    orig_lock_ino = info.st_ino
                    aged = self._aged_time_ns(info, 4560)
                    prior_lease = dict(self.leases[self.task["id"]])
                    head_file.write_bytes(bad_head)
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                        ok, error, request = self.prepare()
                    self.assertFalse(ok, error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertEqual(self.leases[self.task["id"]], prior_lease)
                    self.assertTrue(self.lock.exists())
                    self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                    self.assertEqual(self.lock.read_bytes(), b"")
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                finally:
                    head_file.write_bytes(orig_head_bytes)

        # Worktree private ref and root transaction locks (sharing gitdir/common_dir/initial_lease).
        wt_id = gitdir.name
        initial_lease = dict(self.leases[self.task["id"]])

        def assert_refused_with_tx(tx_commands, lock_rel):
            info = self._setup_clean_zero_lock()
            orig_lock_ino = info.st_ino
            aged = self._aged_time_ns(info, 4560)
            prior_lease = dict(self.leases[self.task["id"]])
            lock_target = gitdir / lock_rel
            with self._git_repo_update_ref_prepare(tx_commands):
                self.assertTrue(lock_target.exists(), f"missing lock {lock_target}")
                with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                    ok, error, request = self.prepare()
                self.assertFalse(ok, error)
                self.assertIn("index_lock_git_operation_in_progress", error)
                self.assertNotIn("workspace_path", request.metadata)
                self.assertEqual(self.leases[self.task["id"]], prior_lease)
                self.assertTrue(self.lock.exists())
                self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                self.assertEqual(self.lock.read_bytes(), b"")
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
            self.assertFalse(lock_target.exists())

        with self.subTest("preexisting_worktree_private_ref_probe"):
            assert_refused_with_tx(
                [f"create worktrees/{wt_id}/refs/worktree/probe {self.head}"],
                "refs/worktree/probe.lock",
            )

        with self.subTest("preexisting_worktree_nested_private_ref"):
            assert_refused_with_tx(
                [f"create worktrees/{wt_id}/refs/worktree/nested/probe {self.head}"],
                "refs/worktree/nested/probe.lock",
            )

        with self.subTest("preexisting_worktree_orig_head_lock"):
            assert_refused_with_tx(
                [f"update worktrees/{wt_id}/ORIG_HEAD {self.head}"],
                "ORIG_HEAD.lock",
            )

        with self.subTest("late_worktree_private_ref_before_release_rename"):
            info = self._setup_clean_zero_lock()
            orig_lock_ino = info.st_ino
            aged = self._aged_time_ns(info, 4560)
            prior_lease = dict(self.leases[self.task["id"]])
            real_rename = os.rename
            tx_ctx = {}
            probe_lock = gitdir / "refs/worktree/probe.lock"

            def prepare_private_ref_before_rename(src, dst, *args, **kwargs):
                if Path(src) == self.lock and "cm" not in tx_ctx:
                    cm = self._git_repo_update_ref_prepare(
                        [f"create worktrees/{wt_id}/refs/worktree/probe {self.head}"],
                    )
                    tx_ctx["cm"] = cm
                    cm.__enter__()
                return real_rename(src, dst, *args, **kwargs)

            try:
                with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                        mock.patch.object(self.module.os, "rename", prepare_private_ref_before_rename):
                    ok, error, request = self.prepare()
                self.assertIn("cm", tx_ctx)
                self.assertTrue(probe_lock.exists())
                self.assertFalse(ok, error)
                self.assertIn("index_lock_git_operation_in_progress", error)
                self.assertNotIn("workspace_path", request.metadata)
                self.assertEqual(self.leases[self.task["id"]], prior_lease)
                self.assertTrue(self.lock.exists())
                self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                self.assertEqual(self.lock.read_bytes(), b"")
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
            finally:
                if "cm" in tx_ctx:
                    tx_ctx["cm"].__exit__(None, None, None)

        with self.subTest("main_repo_private_ref_control"):
            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 4560)
            main_probe_lock = common_dir / "refs/worktree/probe.lock"
            try:
                main_probe_lock.parent.mkdir(parents=True, exist_ok=True)
                main_probe_lock.write_text(f"{self.head}\n", encoding="utf-8")
                with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                    ok, error, request = self.prepare()
                self.assertTrue(ok, error)
                self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                self.assertFalse(self.lock.exists())
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
                self.assertTrue(main_probe_lock.exists())
            finally:
                main_probe_lock.unlink(missing_ok=True)
                self.leases[self.task["id"]] = dict(initial_lease)

        with self.subTest("sibling_worktree_private_ref_control"):
            sibling_path = self.root / "sibling-worktree"
            self.fixture._git(
                self.repo, "worktree", "add", "-b", "sibling-probe-branch",
                str(sibling_path), "HEAD",
            )
            try:
                sibling_gitdir = Path(
                    self.fixture._git(sibling_path, "rev-parse", "--absolute-git-dir")
                )
                sibling_probe_lock = sibling_gitdir / "refs/worktree/probe.lock"
                sibling_probe_lock.parent.mkdir(parents=True, exist_ok=True)
                sibling_probe_lock.write_text(f"{self.head}\n", encoding="utf-8")
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                    ok, error, request = self.prepare()
                self.assertTrue(ok, error)
                self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                self.assertFalse(self.lock.exists())
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
                self.assertTrue(sibling_probe_lock.exists())
            finally:
                sibling_probe_lock.unlink(missing_ok=True)
                self.leases[self.task["id"]] = dict(initial_lease)
                self.fixture._git(self.repo, "worktree", "remove", "--force", str(sibling_path))
                self.fixture._git(self.repo, "branch", "-D", "sibling-probe-branch")

    def test_stale_zero_index_lock_refuses_mid_walk_git_and_already_scanned_write_with_bulk_ignored_files(self):
        bulk_dir = self._populate_bulk_ignored(1000)
        gitdir = self.index.parent
        orig_source = self.source.read_bytes()
        ignored_root_file = self.workspace / "root_ignored.log"
        gitignore = self.workspace / ".gitignore"
        orig_gitignore = gitignore.read_bytes() if gitignore.exists() else None
        real_walk = self.module._walk_and_stamp_tree
        real_recover = self.module._recover_stale_zero_index_lock

        def count_walks_during_recover(fn):
            counts = {"worktree": 0, "gitdir": 0, "in_recover": False, "max_watches": 0}
            wt_resolved = self.workspace.resolve()
            gd_resolved = gitdir.resolve()

            def wrapped_recover(*args, **kwargs):
                counts["in_recover"] = True
                try:
                    return fn(*args, **kwargs)
                finally:
                    counts["in_recover"] = False

            def wrapped_walk(top, *args, **kwargs):
                resolved = Path(top).resolve()
                if counts["in_recover"]:
                    if resolved == wt_resolved:
                        counts["worktree"] += 1
                    elif resolved == gd_resolved:
                        counts["gitdir"] += 1
                result = real_walk(top, *args, **kwargs)
                watch = kwargs.get("watch")
                if watch is not None and watch.watch_count > counts["max_watches"]:
                    counts["max_watches"] = watch.watch_count
                return result

            return counts, wrapped_recover, wrapped_walk

        for label, cmd, cwd in (
            ("mid_walk_git_in_worktree", ["git", "update-ref", "--stdin"], self.workspace),
            ("mid_walk_git_external_git_dir", ["git", f"--git-dir={gitdir}", "update-ref", "--stdin"], "/"),
        ):
            with self.subTest(label):
                info = self._setup_clean_zero_lock()
                orig_lock_ino = info.st_ino
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                fd_before = self._fd_count()
                walk_state = {"in_recover": False, "wt_walk": 0, "fired": False, "ready_line": ""}
                wt_resolved = self.workspace.resolve()
                bulk_str = str(bulk_dir)
                tx_holder: dict[str, subprocess.Popen | None] = {"proc": None}

                def on_scandir(args):
                    if walk_state["fired"] or not walk_state["in_recover"] or walk_state["wt_walk"] != 2:
                        return
                    raw_path = args[0] if args else None
                    if raw_path is None:
                        return
                    try:
                        path_str = os.fsdecode(raw_path)
                    except TypeError:
                        return
                    if path_str != bulk_str:
                        return
                    walk_state["fired"] = True
                    proc = subprocess.Popen(
                        cmd,
                        cwd=cwd,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    tx_holder["proc"] = proc
                    proc.stdin.write("start\n")
                    proc.stdin.flush()
                    walk_state["ready_line"] = proc.stdout.readline().strip()

                def wrapped_recover(*args, **kwargs):
                    walk_state["in_recover"] = True
                    try:
                        return real_recover(*args, **kwargs)
                    finally:
                        walk_state["in_recover"] = False

                def wrapped_walk(top, *args, **kwargs):
                    if walk_state["in_recover"] and Path(top).resolve() == wt_resolved:
                        walk_state["wt_walk"] += 1
                    return real_walk(top, *args, **kwargs)

                _register_scandir_audit_callback(on_scandir)
                try:
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                            mock.patch.object(self.module, "_recover_stale_zero_index_lock", wrapped_recover), \
                            mock.patch.object(self.module, "_walk_and_stamp_tree", wrapped_walk):
                        ok, error, request = self.prepare()
                    fd_after = self._fd_count()
                    self.assertTrue(walk_state["fired"])
                    self.assertEqual(walk_state["ready_line"], "start: ok")
                    self.assertFalse(ok, error)
                    self.assertIn("index_lock_in_use", error)
                    self.assertNotIn("live_process", error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertEqual(self.leases[self.task["id"]], prior_lease)
                    self.assertTrue(self.lock.exists())
                    self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                    self.assertEqual(self.lock.read_bytes(), b"")
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                    self.assertEqual(fd_after, fd_before + 3)
                finally:
                    _unregister_scandir_audit_callback(on_scandir)
                    proc = tx_holder["proc"]
                    if proc is not None:
                        try:
                            if proc.poll() is None:
                                proc.stdin.write("abort\n")
                                proc.stdin.flush()
                                abort_line = proc.stdout.readline().strip()
                                _, stderr = proc.communicate(timeout=5)
                                self.assertEqual(abort_line, "abort: ok", stderr)
                                self.assertEqual(proc.returncode, 0, stderr)
                            else:
                                proc.communicate(timeout=5)
                        except Exception:
                            proc.kill()
                            proc.communicate(timeout=5)
                            raise
                self.assertEqual(self._fd_count(), fd_before)

        with self.subTest("mid_walk_write_already_scanned_guide"):
            info = self._setup_clean_zero_lock()
            orig_lock_ino = info.st_ino
            aged = self._aged_time_ns(info, 4560)
            prior_lease = dict(self.leases[self.task["id"]])
            fd_before = self._fd_count()
            walk_state = {"in_recover": False, "wt_walk": 0, "fired": False}
            wt_resolved = self.workspace.resolve()
            bulk_str = str(bulk_dir)
            writers: list[subprocess.Popen] = []

            def on_scandir(args):
                if walk_state["fired"] or not walk_state["in_recover"] or walk_state["wt_walk"] != 2:
                    return
                raw_path = args[0] if args else None
                if raw_path is None:
                    return
                try:
                    path_str = os.fsdecode(raw_path)
                except TypeError:
                    return
                if path_str != bulk_str:
                    return
                walk_state["fired"] = True
                subprocess.run(
                    [sys.executable, "-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(b'mid-walk write\\n')",
                     str(self.source)],
                    cwd="/",
                    check=True,
                )

            def wrapped_recover(*args, **kwargs):
                walk_state["in_recover"] = True
                try:
                    return real_recover(*args, **kwargs)
                finally:
                    walk_state["in_recover"] = False

            def wrapped_walk(top, *args, **kwargs):
                if walk_state["in_recover"] and Path(top).resolve() == wt_resolved:
                    walk_state["wt_walk"] += 1
                return real_walk(top, *args, **kwargs)

            _register_scandir_audit_callback(on_scandir)
            try:
                with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                        mock.patch.object(self.module, "_recover_stale_zero_index_lock", wrapped_recover), \
                        mock.patch.object(self.module, "_walk_and_stamp_tree", wrapped_walk):
                    ok, error, request = self.prepare()
                for proc in writers:
                    proc.wait(timeout=5)
                fd_after = self._fd_count()
                self.assertTrue(walk_state["fired"])
                self.assertFalse(ok, error)
                self.assertIn("index_lock_worktree_changed", error)
                self.assertNotIn("index_lock_postcondition_failed", error)
                self.assertNotIn("workspace_path", request.metadata)
                self.assertEqual(self.leases[self.task["id"]], prior_lease)
                self.assertTrue(self.lock.exists())
                self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                self.assertEqual(self.lock.read_bytes(), b"")
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(self.source.read_bytes(), b"mid-walk write\n")
                self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                self.assertEqual(fd_after, fd_before)
            finally:
                _unregister_scandir_audit_callback(on_scandir)
                for proc in writers:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                self.source.write_bytes(orig_source)

        with self.subTest("mid_walk_write_already_scanned_ignored_file"):
            ignored_root_file.write_bytes(b"ignored-before\n")
            exclude = self._info_exclude_path()
            exclude.write_text(exclude.read_text(encoding="utf-8") + "root_ignored.log\n", encoding="utf-8")
            info = self._setup_clean_zero_lock()
            orig_lock_ino = info.st_ino
            aged = self._aged_time_ns(info, 4560)
            prior_lease = dict(self.leases[self.task["id"]])
            fd_before = self._fd_count()
            walk_state = {"in_recover": False, "wt_walk": 0, "fired": False}
            wt_resolved = self.workspace.resolve()
            bulk_str = str(bulk_dir)
            writers: list[subprocess.Popen] = []

            def on_scandir(args):
                if walk_state["fired"] or not walk_state["in_recover"] or walk_state["wt_walk"] != 2:
                    return
                raw_path = args[0] if args else None
                if raw_path is None:
                    return
                try:
                    path_str = os.fsdecode(raw_path)
                except TypeError:
                    return
                if path_str != bulk_str:
                    return
                walk_state["fired"] = True
                subprocess.run(
                    [sys.executable, "-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(b'ignored-after\\n')",
                     str(ignored_root_file)],
                    cwd="/",
                    check=True,
                )

            def wrapped_recover(*args, **kwargs):
                walk_state["in_recover"] = True
                try:
                    return real_recover(*args, **kwargs)
                finally:
                    walk_state["in_recover"] = False

            def wrapped_walk(top, *args, **kwargs):
                if walk_state["in_recover"] and Path(top).resolve() == wt_resolved:
                    walk_state["wt_walk"] += 1
                return real_walk(top, *args, **kwargs)

            _register_scandir_audit_callback(on_scandir)
            try:
                with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                        mock.patch.object(self.module, "_recover_stale_zero_index_lock", wrapped_recover), \
                        mock.patch.object(self.module, "_walk_and_stamp_tree", wrapped_walk):
                    ok, error, request = self.prepare()
                for proc in writers:
                    proc.wait(timeout=5)
                fd_after = self._fd_count()
                self.assertTrue(walk_state["fired"])
                self.assertFalse(ok, error)
                self.assertIn("index_lock_worktree_changed", error)
                self.assertNotIn("index_lock_postcondition_failed", error)
                self.assertNotIn("workspace_path", request.metadata)
                self.assertEqual(self.leases[self.task["id"]], prior_lease)
                self.assertTrue(self.lock.exists())
                self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                self.assertEqual(self.lock.read_bytes(), b"")
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(ignored_root_file.read_bytes(), b"ignored-after\n")
                self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                self.assertEqual(fd_after, fd_before)
            finally:
                _unregister_scandir_audit_callback(on_scandir)
                for proc in writers:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                ignored_root_file.unlink(missing_ok=True)
                if orig_gitignore is not None:
                    gitignore.write_bytes(orig_gitignore)

        with self.subTest("positive_control_scan_count_and_fd_release"):
            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 4560)
            fd_before = self._fd_count()
            counts, wrapped_recover, wrapped_walk = count_walks_during_recover(real_recover)
            with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                    mock.patch.object(self.module, "_recover_stale_zero_index_lock", wrapped_recover), \
                    mock.patch.object(self.module, "_walk_and_stamp_tree", wrapped_walk):
                ok, error, request = self.prepare()
            fd_after = self._fd_count()
            self.assertTrue(ok, error)
            self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
            self.assertFalse(self.lock.exists())
            self.assertEqual(self.index.read_bytes(), self.original)
            self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
            self.assertEqual(counts["worktree"], 2)
            self.assertEqual(counts["gitdir"], 2)
            self.assertGreater(counts["max_watches"], 0)
            self.assertEqual(fd_after, fd_before)
            self.assertEqual(list(gitdir.glob("stale-lock-*")), [])

    def test_stale_zero_index_lock_bulk_tracked_files_bounded_release_tail(self):
        import threading

        if os.path.lexists(self.lock):
            self.lock.unlink()
        self.git("read-tree", "HEAD")
        bulk_dir = self.workspace / "zzbulk"
        bulk_dir.mkdir(exist_ok=True)
        for i in range(2000):
            (bulk_dir / f"f{i:05d}").write_bytes(b"x")
        self.git("add", "zzbulk")
        self.git("commit", "-qm", "bulk 2000 tracked files")
        self.head = self.git("rev-parse", "HEAD")
        self.task["delivery_binding"]["head_sha"] = self.head
        self.fixture._seed_status(self.config, self.task)
        self.state["queue"]["events"][self.event]["intent"]["metadata"]["task"] = self.task

        gitdir = self.index.parent
        orig_source = self.source.read_bytes()
        extra_py = self.workspace / "extra.py"
        real_walk = self.module._walk_and_stamp_tree
        real_recover = self.module._recover_stale_zero_index_lock
        real_pinned = self.module._ScopedTreeWatch.assert_pinned_files_unchanged
        real_rename = os.rename
        real_unlink = Path.unlink

        with self.subTest("positive_control_and_bounded_tail"):
            initial_lease = dict(self.leases[self.task["id"]])
            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 4560)
            fd_before = self._fd_count()
            metrics = {
                "in_recover": False,
                "worktree_walks": 0,
                "gitdir_walks": 0,
                "pinned_calls": 0,
                "max_watches": 0,
                "pinned_done_ns": 0,
                "rename_ns": 0,
                "unlink_ns": 0,
            }
            wt_resolved = self.workspace.resolve()
            gd_resolved = gitdir.resolve()

            def wrapped_recover(*args, **kwargs):
                metrics["in_recover"] = True
                try:
                    return real_recover(*args, **kwargs)
                finally:
                    metrics["in_recover"] = False

            def wrapped_walk(top, *args, **kwargs):
                if metrics["in_recover"]:
                    resolved = Path(top).resolve()
                    if resolved == wt_resolved:
                        metrics["worktree_walks"] += 1
                    elif resolved == gd_resolved:
                        metrics["gitdir_walks"] += 1
                return real_walk(top, *args, **kwargs)

            def wrapped_pinned(self_watch):
                metrics["pinned_calls"] += 1
                result = real_pinned(self_watch)
                metrics["max_watches"] = max(metrics["max_watches"], self_watch.watch_count)
                metrics["pinned_done_ns"] = time.monotonic_ns()
                return result

            def wrapped_rename(src, dst, *args, **kwargs):
                if Path(src) == self.lock:
                    metrics["rename_ns"] = time.monotonic_ns()
                return real_rename(src, dst, *args, **kwargs)

            def wrapped_unlink(path, *args, **kwargs):
                if path.name == "index.lock" and path.parent != gitdir:
                    metrics["unlink_ns"] = time.monotonic_ns()
                return real_unlink(path, *args, **kwargs)

            try:
                with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                        mock.patch.object(self.module, "_recover_stale_zero_index_lock", wrapped_recover), \
                        mock.patch.object(self.module, "_walk_and_stamp_tree", wrapped_walk), \
                        mock.patch.object(self.module._ScopedTreeWatch, "assert_pinned_files_unchanged", wrapped_pinned), \
                        mock.patch.object(self.module.os, "rename", wrapped_rename), \
                        mock.patch.object(Path, "unlink", wrapped_unlink):
                    ok, error, request = self.prepare()
                fd_after = self._fd_count()
                self.assertTrue(ok, error)
                self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
                self.assertFalse(self.lock.exists())
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
                self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                self.assertEqual(fd_after, fd_before)
                self.assertEqual(metrics["worktree_walks"], 2)
                self.assertEqual(metrics["gitdir_walks"], 2)
                self.assertEqual(metrics["pinned_calls"], 1)
                self.assertGreaterEqual(metrics["max_watches"], 2003)
                self.assertGreater(metrics["rename_ns"], metrics["pinned_done_ns"])
                self.assertGreater(metrics["unlink_ns"], metrics["rename_ns"])
                tail_ms = (metrics["unlink_ns"] - metrics["rename_ns"]) / 1e6
                self.assertLess(tail_ms, 250.0, f"release tail too slow: {tail_ms:.2f}ms")
            finally:
                self.leases[self.task["id"]] = dict(initial_lease)

        real_iterdir = Path.iterdir
        real_lstat = os.lstat
        guide_str = str(self.source)
        ext_link = self.root / "ext-12500-hardlink"
        for action in (
            "edit_guide",
            "hardlink_and_write_guide",
            "create_extra_py",
            "external_git_update_ref_start",
        ):
            with self.subTest(phase="real_thread_during_pinned_lstat", action=action):
                info = self._setup_clean_zero_lock()
                orig_lock_ino = info.st_ino
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                fd_before = self._fd_count()
                wake = threading.Event()
                holder = {
                    "proc": None, "renamed": 0, "error": None,
                    "extra_pids": set(), "in_pinned": False, "woke": False,
                    "action_done_ns": 0, "prepare_done_ns": 0,
                }

                def worker():
                    try:
                        wake.wait(timeout=5)
                        if action == "edit_guide":
                            self.source.write_bytes(b"thread rewrite during pinned lstat\n")
                        elif action == "hardlink_and_write_guide":
                            os.link(self.source, ext_link)
                            ext_link.write_bytes(b"changed via link\n")
                        elif action == "create_extra_py":
                            extra_py.write_bytes(b"# thread extra during pinned lstat\n")
                        else:
                            proc = subprocess.Popen(
                                ["git", f"--git-dir={gitdir}", "update-ref", "--stdin"],
                                cwd="/",
                                stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                text=True,
                            )
                            holder["proc"] = proc
                            holder["extra_pids"].add(proc.pid)
                            proc.stdin.write("start\n")
                            proc.stdin.flush()
                            line = proc.stdout.readline().strip()
                            if line != "start: ok":
                                holder["error"] = f"unexpected start response: {line!r}"
                        holder["action_done_ns"] = time.monotonic_ns()
                    except BaseException as exc:
                        holder["error"] = exc

                def iterdir_with_thread_child(path):
                    result = real_iterdir(path)
                    if path != Path("/proc") or not holder["extra_pids"]:
                        return result
                    entries = list(result)
                    seen = {p.name for p in entries}
                    for pid in list(holder["extra_pids"]):
                        if str(pid) not in seen:
                            entries.append(path / str(pid))
                    return iter(entries)

                def wrapped_lstat_wake(path, *args, **kwargs):
                    result = real_lstat(path, *args, **kwargs)
                    if (
                        action == "hardlink_and_write_guide"
                        and holder["in_pinned"]
                        and not holder["woke"]
                        and os.fsdecode(path) == guide_str
                    ):
                        holder["woke"] = True
                        wake.set()
                    return result

                def wrapped_pinned_wake(self_watch):
                    if action == "hardlink_and_write_guide":
                        holder["in_pinned"] = True
                        try:
                            return real_pinned(self_watch)
                        finally:
                            holder["in_pinned"] = False
                    wake.set()
                    return real_pinned(self_watch)

                def wrapped_rename_count(src, dst, *args, **kwargs):
                    if Path(src) == self.lock:
                        holder["renamed"] += 1
                    return real_rename(src, dst, *args, **kwargs)

                t = threading.Thread(target=worker, daemon=True)
                t.start()
                try:
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged), \
                            mock.patch.object(self.module._ScopedTreeWatch, "assert_pinned_files_unchanged", wrapped_pinned_wake), \
                            mock.patch.object(self.module.os, "lstat", wrapped_lstat_wake), \
                            mock.patch.object(self.module.os, "rename", wrapped_rename_count), \
                            mock.patch.object(Path, "iterdir", iterdir_with_thread_child):
                        ok, error, request = self.prepare()
                        holder["prepare_done_ns"] = time.monotonic_ns()
                    t.join(timeout=5)
                    self.assertFalse(t.is_alive())
                    self.assertIsNone(holder["error"])
                    self.assertGreater(holder["action_done_ns"], 0)
                    self.assertLess(holder["action_done_ns"], holder["prepare_done_ns"])
                    if action == "hardlink_and_write_guide":
                        self.assertTrue(holder["woke"])
                        self.assertTrue(ext_link.exists())
                    self.assertEqual(holder["renamed"], 0)
                    self.assertFalse(ok, error)
                    self.assertNotIn("index_lock_postcondition_failed", error)
                    self.assertNotIn("live_process", error)
                    if action == "external_git_update_ref_start":
                        self.assertIn("index_lock_in_use", error)
                    else:
                        self.assertIn("index_lock_worktree_changed", error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertEqual(self.leases[self.task["id"]], prior_lease)
                    self.assertTrue(self.lock.exists())
                    self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                    self.assertEqual(self.lock.read_bytes(), b"")
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(list(gitdir.glob("stale-lock-*")), [])
                finally:
                    wake.set()
                    t.join(timeout=5)
                    proc = holder["proc"]
                    if proc is not None:
                        try:
                            if proc.poll() is None:
                                proc.stdin.write("abort\n")
                                proc.stdin.flush()
                                abort_line = proc.stdout.readline().strip()
                                _, stderr = proc.communicate(timeout=5)
                                self.assertEqual(abort_line, "abort: ok", stderr)
                                self.assertEqual(proc.returncode, 0, stderr)
                            else:
                                proc.communicate(timeout=5)
                        except Exception:
                            proc.kill()
                            proc.communicate(timeout=5)
                            raise
                    ext_link.unlink(missing_ok=True)
                    extra_py.unlink(missing_ok=True)
                    self.source.write_bytes(orig_source)
                self.assertEqual(self._fd_count(), fd_before)


if __name__ == "__main__":
    unittest.main()
