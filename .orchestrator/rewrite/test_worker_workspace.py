"""DTG-CLEAN-M4 characterization tests for the standalone worker-workspace
filesystem module -- not a re-test of .orchestrator/test_supervisor.py's
extensive coverage (which already exercises this exact code through
supervisor.py's re-export and continues to pass unchanged), but proof that
this module is genuinely usable on its own: no circular import, and the
lazy supervisor handback resolves for the handful of symbols supervisor.py
still owns.
"""
from __future__ import annotations

import fcntl
import signal
import copy
import os
import sys
import itertools
import json
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import worker_workspace


_UNSEEN_BY_STAMPS = ("MERGE_HEAD", "index.lock", "process")


def _start_unseen_writer(test, worktree, change):
    """Start what changes no checkout file: a git marker, a lock or a process."""
    if change == "process":
        holder = subprocess.Popen(
            [sys.executable, "-c", "import sys; print(flush=True); sys.stdin.read()"],
            cwd=worktree, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        test.addCleanup(holder.communicate)
        holder.stdout.readline()
        return
    gitdir, head = (subprocess.run(
        ["git", "-C", str(worktree), "rev-parse", *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip() for args in (["--absolute-git-dir"], ["HEAD"]))
    (Path(gitdir) / change).write_text("" if change == "index.lock" else head + "\n")


@contextmanager
def _during_scan(hook, worktree, at=None, action=None):
    """Count ``hook`` calls on the checkout; run ``action`` inside call ``at``."""
    real, calls = getattr(worker_workspace, hook), []

    def wrapped(*args, **kwargs):
        if Path(args[0]).resolve() == worktree().resolve():
            calls.append(1)
            if len(calls) == at:
                action()
        return real(*args, **kwargs)

    with mock.patch.object(worker_workspace, hook, wrapped):
        yield calls


class WorkerWorkspaceModuleTests(unittest.TestCase):
    def probe_disposable_index_users(self):
        """Explicit unittest target for the Supervisor's unfiltered host PID view."""
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory) / "checkout"
            checkout.mkdir()
            index = Path(directory) / "metadata" / "index"
            index.parent.mkdir()
            files = (index, index.with_name("index.lock"))
            for path in files:
                path.touch()
            before = [worker_workspace._index_identity(path) for path in files]
            print("euid", os.geteuid(), "pid1", Path("/proc/1/comm").read_text().strip(),
                  "namespace", os.readlink("/proc/self/ns/pid"))
            for _ in range(2):
                with ExitStack() as guards:
                    leases = worker_workspace._check_index_users(checkout, index, guards)
                    print("kernel leases", len(leases))
                    for fd in leases:
                        self.assertEqual(fcntl.fcntl(fd, fcntl.F_GETLEASE), fcntl.F_WRLCK)
                self.assertEqual([worker_workspace._index_identity(path) for path in files], before)

    def test_module_imports_with_no_circular_dependency(self) -> None:
        # supervisor.py imports this module at its own top level; importing
        # supervisor here (a second, independent path into the same
        # dependency graph) must not raise, proving the graph is a DAG
        # (supervisor -> worker_workspace -> {common, dispatch_policy,
        # multi_repo_registry, adapters.base}, with the reverse edge only
        # ever taken lazily, at call time, via _supervisor_module()).
        import supervisor  # noqa: F401

    def test_lazy_supervisor_handback_resolves(self) -> None:
        supervisor = worker_workspace._supervisor_module()
        self.assertTrue(hasattr(supervisor, "write_activity_log"))
        self.assertTrue(hasattr(supervisor, "pid_is_alive"))
        self.assertTrue(hasattr(supervisor, "parse_runtime_timestamp"))
        self.assertTrue(hasattr(supervisor, "materialize_worker_context_files"))
        self.assertTrue(hasattr(supervisor, "bind_external_worker_context"))

    def test_pure_helpers_work_standalone(self) -> None:
        self.assertEqual(worker_workspace._task_id_slug("REG-002"), "reg-002")
        self.assertEqual(worker_workspace._task_id_slug(None), "unknown-task")
        self.assertEqual(
            worker_workspace.worker_task_branch({}, "REG-002"), "task/REG-002"
        )
        clean, dirty_paths = worker_workspace._classify_worktree_dirt("")
        self.assertEqual(clean, "clean")
        self.assertEqual(dirty_paths, [])

    def test_settings_helpers_apply_defaults(self) -> None:
        settings = worker_workspace.worktree_cleanup_settings({})
        self.assertTrue(settings["enabled"])
        self.assertTrue(settings["cleanup_inactive_leases"])
        self.assertGreater(settings["orphan_prune_interval_seconds"], 0)

    def test_entry_points_are_exported(self) -> None:
        for name in (
            "prepare_worker_workspace",
            "cleanup_inactive_worker_worktrees",
            "prune_orphan_worktrees",
            "active_worker_workspace_roots",
            "validate_worker_workspace_binding",
            "recover_currentbase_worktree",
            "recover_worker_currentbase_delivery",
        ):
            self.assertTrue(callable(getattr(worker_workspace, name)), name)


class RecoveryWorktreeQuarantineTests(unittest.TestCase):
    """Recovery archives WIP without replacing the committed task source."""

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="recovery source ")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._git(self.repo, "init", "-b", "dev")
        self._git(self.repo, "config", "user.name", "Test")
        self._git(self.repo, "config", "user.email", "test@example.com")
        (self.repo / "source.txt").write_text("base\n", encoding="utf-8")
        (self.repo / "deleted source.txt").write_text("keep in source\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text("*.cache\n", encoding="utf-8")
        self._git(self.repo, "add", ".")
        self._git(self.repo, "commit", "-m", "initial")
        self.base_sha = self._git(self.repo, "rev-parse", "HEAD")
        self.branch = "task/TASK-RECOVERY"
        self.worktree = self.root / "task worktree"
        self._git(
            self.repo, "worktree", "add", "-b", self.branch,
            str(self.worktree), self.base_sha,
        )
        (self.worktree / "source.txt").write_text("committed task source\n", encoding="utf-8")
        self._git(self.worktree, "add", "source.txt")
        self._git(self.worktree, "commit", "-m", "task source ahead of dev")
        self.source_head = self._git(self.worktree, "rev-parse", "HEAD")
        self.archive_root = self.root / "archive"

    @staticmethod
    def _git(cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def _dirty_worktree(self) -> None:
        (self.worktree / "source.txt").write_text("staged task WIP\n", encoding="utf-8")
        (self.worktree / "staged new.txt").write_text("staged addition\n", encoding="utf-8")
        self._git(self.worktree, "add", "source.txt", "staged new.txt")
        (self.worktree / "source.txt").write_text("unstaged task WIP\n", encoding="utf-8")
        (self.worktree / "staged new.txt").write_text("unstaged addition\n", encoding="utf-8")
        (self.worktree / "deleted source.txt").unlink()
        (self.worktree / "draft notes.txt").write_bytes(b"untracked WIP\x00\n")
        (self.worktree / "local.cache").write_bytes(b"ignored local state\n")

    def _snapshot(self, worktree: Path | None = None) -> dict:
        path = worktree or self.worktree
        return {
            "head": self._git(path, "rev-parse", "HEAD"),
            "status": self._git(path, "status", "--porcelain", "--untracked-files=all"),
            "staged": self._git(path, "diff", "--cached", "--binary"),
            "unstaged": self._git(path, "diff", "--binary"),
            "files": {
                str(file.relative_to(path)): (
                    ("symlink", str(file.readlink()))
                    if file.is_symlink() else ("file", file.read_bytes())
                )
                for file in path.rglob("*")
                if file.name != ".git" and (file.is_file() or file.is_symlink())
            },
        }

    def test_each_removal_needs_authority_and_no_live_writer(self) -> None:
        for change in ("writer", "authority", "MERGE_HEAD", "index.lock"):
            with self.subTest(change):
                self.doCleanups()
                self.setUp()
                self._dirty_worktree()
                (self.worktree / "z-draft").write_text("second\n", encoding="utf-8")
                real = worker_workspace._remove_archived_source
                removed: list = []

                def remove(source, *args, change=change):
                    result = real(source, *args)
                    removed.append(source.name)
                    if len(removed) == 1 and change == "writer":
                        holder = subprocess.Popen(
                            [sys.executable, "-c",
                             "import sys; print(flush=True); sys.stdin.read()"],
                            cwd=self.worktree, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        )
                        self.addCleanup(holder.communicate)
                        holder.stdout.readline()
                    elif len(removed) == 1 and change in ("MERGE_HEAD", "index.lock"):
                        gitdir = Path(self._git(self.worktree, "rev-parse", "--absolute-git-dir"))
                        (gitdir / change).write_text(self.base_sha + "\n")
                    return result

                def authority(change=change):
                    return "lease_changed" if change == "authority" and removed else None

                with mock.patch.object(worker_workspace, "_remove_archived_source", remove):
                    ok, status, _ = self._quarantine(
                        lambda facts: True, authority_refusal=authority,
                    )
                self.assertFalse(ok, status)
                self.assertEqual(removed, ["draft notes.txt"])
                self.assertEqual((self.worktree / "z-draft").read_text(), "second\n")

    def test_writer_appearing_inside_the_last_scan_removes_nothing(self) -> None:
        for change in (*_UNSEEN_BY_STAMPS, None):
            with self.subTest(change):
                self.doCleanups()
                self.setUp()
                self._dirty_worktree()
                real_check = worker_workspace._check_checkout_clean_state
                real_scan = worker_workspace._scan_process_users
                removing, planted = [], []

                def check(path, *, include_leases=True, change=change):
                    removing[:] = [not include_leases]
                    try:
                        return real_check(path, include_leases=include_leases)
                    finally:
                        removing.clear()

                def scan(*args, change=change, **kwargs):
                    if change and removing == [True] and not planted:
                        planted.append(1)
                        _start_unseen_writer(self, self.worktree, change)
                    return real_scan(*args, **kwargs)

                with mock.patch.object(worker_workspace, "_check_checkout_clean_state", check), \
                        mock.patch.object(worker_workspace, "_scan_process_users", scan):
                    ok, status, _ = self._quarantine(lambda facts: True)
                draft = self.worktree / "draft notes.txt"
                if change:
                    self.assertTrue(planted)
                    self.assertFalse(ok, status)
                    self.assertTrue(draft.exists())
                else:
                    self.assertTrue(ok, status)
                    self.assertFalse(draft.exists())

    def test_archive_damaged_during_publication_keeps_the_checkout(self) -> None:
        for name in ("files/draft notes.txt", "diff-staged.patch"):
            with self.subTest(name):
                self.doCleanups()
                self.setUp()
                self._dirty_worktree()
                before = self._snapshot()

                def publish(binding, name=name):
                    (Path(binding["archive_path"]) / name).unlink()
                    return True

                ok, status, _ = self._quarantine(publish)
                self.assertFalse(ok, status)
                self.assertEqual(self._snapshot(), before)

    def test_untracked_rewrite_after_restore_keeps_the_new_content(self) -> None:
        self._dirty_worktree()
        draft = self.worktree / "draft notes.txt"
        real = worker_workspace._verify_archive_payloads
        fired: list = []

        def verify(*args):
            result = real(*args)
            # The source is restored once source.txt reads as committed again.
            if not fired and (self.worktree / "source.txt").read_text() == "committed task source\n":
                fired.append(1)
                draft.write_text("newer\n")
            return result

        with mock.patch.object(worker_workspace, "_verify_archive_payloads", verify):
            ok, status, _ = self._quarantine(lambda _binding: True)
        self.assertTrue(fired)
        self.assertFalse(ok, status)
        self.assertEqual(draft.read_text(), "newer\n")
        self.assertEqual(list(self.root.glob(".recovery-hold-*")), [])

    def test_untracked_file_held_open_is_not_deleted(self) -> None:
        self._dirty_worktree()
        draft = self.worktree / "draft notes.txt"
        real = worker_workspace._remove_archived_source

        def remove(source, *args):
            with source.open("r+b"):
                return real(source, *args)

        with mock.patch.object(worker_workspace, "_remove_archived_source", remove):
            ok, status, _ = self._quarantine(lambda _binding: True)
        self.assertFalse(ok, status)
        self.assertEqual(draft.read_bytes(), b"untracked WIP\x00\n")

    def test_ignored_content_created_during_publication_is_not_restored_over(self) -> None:
        def as_directory():
            (self.worktree / "source.txt").mkdir()
            (self.worktree / "source.txt" / "kept.cache").write_text("only copy\n")
            return self.worktree / "source.txt" / "kept.cache"

        def as_file():
            (self.worktree / "source.txt").write_text("only copy\n")
            return self.worktree / "source.txt"

        for name, create in (("ancestor", as_directory), ("same path", as_file)):
            with self.subTest(name):
                self.doCleanups()
                self.setUp()
                if create is as_file:
                    exclude = self._git(self.worktree, "rev-parse", "--git-path", "info/exclude")
                    (self.worktree / exclude).write_text("source.txt\n")
                self._git(self.worktree, "rm", "-q", "source.txt")
                created = []

                def publish(_binding, create=create):
                    created.append(create())
                    return True

                ok, status, _ = self._quarantine(publish)
                self.assertFalse(ok, status)
                self.assertEqual(status, "recovery_tracked_untracked_overlap")
                self.assertEqual(created[0].read_text(), "only copy\n")

    def test_source_replaced_after_the_hold_link_leaves_no_hold(self) -> None:
        self._dirty_worktree()
        draft = self.worktree / "draft notes.txt"
        real = os.link

        def link(source, held, **kwargs):
            real(source, held, **kwargs)
            if Path(held).parent.name.startswith(".recovery-hold-"):
                replacement = self.root / "replacement"
                replacement.write_text("newer\n")
                replacement.replace(source)

        with mock.patch.object(worker_workspace.os, "link", link):
            ok, status, _ = self._quarantine(lambda _binding: True)
        self.assertFalse(ok, status)
        self.assertEqual(draft.read_text(), "newer\n")
        self.assertEqual(list(self.root.glob(".recovery-hold-*")), [])

    def test_unconfirmed_hold_is_kept_and_blocks_further_attempts(self) -> None:
        self._dirty_worktree()
        holding = self.root / (
            worker_workspace._recovery_hold_prefix(self.worktree) + "earlier"
        )
        holding.mkdir()
        (holding / "source").write_text("only copy\n")
        ok, status, _ = self._quarantine(lambda _binding: True)
        self.assertEqual((ok, status), (False, "recovery_hold_pending"))
        self.assertEqual((holding / "source").read_text(), "only copy\n")
        self.assertFalse(self.archive_root.exists())
        # A hold whose content has another name loses nothing.
        os.link(holding / "source", self.root / "reconciled")
        ok, status, _ = self._quarantine(lambda _binding: True)
        self.assertTrue(ok, status)
        self.assertFalse(holding.exists())

    def test_path_both_tracked_and_untracked_is_refused_untouched(self) -> None:
        def unstaged_delete():
            self._git(self.worktree, "rm", "-q", "--cached", "source.txt")
            (self.worktree / "source.txt").write_text("only copy\n")

        def ignored_replacement():
            self._git(self.worktree, "rm", "-q", "--cached", "source.txt")
            (self.worktree / "source.txt").unlink()
            (self.worktree / "source.txt").mkdir()
            (self.worktree / "source.txt" / "kept.cache").write_text("ignored\n")

        for name, arrange in (("untracked", unstaged_delete), ("ignored below", ignored_replacement)):
            with self.subTest(name):
                self.doCleanups()
                self.setUp()
                arrange()
                before = self._snapshot()
                ok, status, _ = self._quarantine(lambda _binding: True)
                self.assertFalse(ok)
                self.assertEqual(status, "recovery_tracked_untracked_overlap")
                self.assertEqual(self._snapshot(), before)

    def test_change_during_per_file_comparison_keeps_every_copy(self) -> None:
        def rewrite_read_file(_archive):
            (self.worktree / "source.txt").write_text("newest\n")

        def restage(_archive):
            (self.worktree / "source.txt").write_text("newest staged\n")
            self._git(self.worktree, "add", "source.txt")

        def edit_clean_file(_archive):
            (self.worktree / ".gitignore").write_text("*.cache\n*.log\n")

        def drop_archived_file(archive):
            (archive / "files" / "draft notes.txt").unlink()

        for name, action in (
            ("rewrite read file", rewrite_read_file), ("restage", restage),
            ("edit clean file", edit_clean_file), ("drop archived file", drop_archived_file),
        ):
            with self.subTest(name):
                self.doCleanups()
                self.setUp()
                self._dirty_worktree()
                published: list[Path] = []
                after: list = []
                real = worker_workspace.read_regular_file_snapshot

                def publish(binding):
                    published.append(Path(binding["archive_path"]))
                    return True

                def read(path, *, source, action=action):
                    result = real(path, source=source)
                    if (published and not after and source == "recovery WIP"
                            and path == self.worktree / "staged new.txt"):
                        action(published[0])
                        after.append(self._snapshot())
                    return result

                with mock.patch.object(worker_workspace, "read_regular_file_snapshot", read):
                    ok, status, _ = self._quarantine(publish)
                self.assertTrue(after)
                self.assertFalse(ok, status)
                self.assertEqual(self._snapshot(), after[0])

    def test_draft_replaced_as_it_is_removed_is_never_lost(self) -> None:
        for competing in (False, True):
            with self.subTest(competing=competing):
                self.doCleanups()
                self.setUp()
                self._dirty_worktree()
                draft = self.worktree / "draft notes.txt"
                real, moved = os.rename, []

                def rename(source, target, *args, **kwargs):
                    if Path(source) != draft or moved:
                        return real(source, target, *args, **kwargs)
                    moved.append(1)
                    replacement = self.root / "replacement"
                    replacement.write_bytes(b"new draft\n")
                    replacement.replace(draft)
                    real(source, target, *args, **kwargs)
                    if competing:
                        draft.write_bytes(b"competing draft\n")

                with mock.patch.object(worker_workspace.os, "rename", rename):
                    ok, status, binding = self._quarantine(lambda facts: True)
                self.assertTrue(moved)
                self.assertFalse(ok, status)
                held = [p.read_bytes() for p in self.root.glob(".recovery-hold-*/*")]
                if competing:
                    self.assertEqual(draft.read_bytes(), b"competing draft\n")
                    self.assertEqual(held, [b"new draft\n"])
                    # The unarchived draft is never reclaimed by a later attempt.
                    again = self._quarantine(lambda facts: True, existing_archive=binding)
                    self.assertEqual(again[1], "recovery_hold_pending")
                    self.assertEqual(
                        [p.read_bytes() for p in self.root.glob(".recovery-hold-*/*")], held,
                    )
                else:
                    self.assertEqual(draft.read_bytes(), b"new draft\n")
                    self.assertEqual(held, [])

    def _quarantine(
        self, publish_archive, *, max_file_bytes: int = 1024 * 1024, existing_archive=None,
        authority_refusal=None,
    ):
        return worker_workspace._quarantine_recovery_worktree(
            self.repo,
            self.worktree,
            branch=self.branch,
            archive_root=self.archive_root,
            task_id="TASK-RECOVERY",
            repository_id="pantheon",
            max_file_bytes=max_file_bytes,
            publish_archive=publish_archive,
            existing_archive=existing_archive,
            authority_refusal=authority_refusal,
        )

    def _check_split_refresh(self, old_tree, *, scratch=False):
        head = self._git(self.worktree, "rev-parse", "HEAD")
        self._git(self.worktree, "read-tree", old_tree)
        index = Path(self._git(self.worktree, "rev-parse", "--absolute-git-dir")) / "index"
        original = index.read_bytes()
        lock = index.with_name("index.lock")
        lock.touch()
        ok, status = worker_workspace._refresh_reused_worker_worktree(self.worktree, self.base_sha)
        self.assertFalse(ok, status)
        self.assertIn("index_split_unrelated_wip" if scratch else "index_lock_not_parent_split", status)
        self.assertEqual(index.read_bytes(), original)
        self.assertEqual(lock.read_bytes(), b"")
        lock.unlink()
        ok, status = worker_workspace._refresh_reused_worker_worktree(self.worktree, self.base_sha)
        self.assertTrue(ok, status)
        self.assertTrue(status.endswith("+scratch_restored+index_restored" if scratch else "+index_restored"), status)
        self.assertEqual(self._git(self.worktree, "rev-parse", "HEAD"), head)
        self.assertEqual(self._git(self.worktree, "status", "--porcelain"), "")

    def test_split_refresh_with_managed_scratch(self):
        scratch = self.worktree / ".orchestrator/reviews/note"
        scratch.parent.mkdir(parents=True)
        scratch.write_text("tracked")
        self._git(self.worktree, "add", ".")
        self._git(self.worktree, "commit", "-m", "tracked review note")
        (self.worktree / "source.txt").write_text("candidate")
        self._git(self.worktree, "commit", "-am", "candidate")
        scratch.write_text("regenerated")
        self._check_split_refresh("HEAD^", scratch=True)
        self.assertEqual(scratch.read_text(), "tracked")

    def test_split_refresh_two_commits_behind(self):
        (self.worktree / "source.txt").write_text("second change")
        self._git(self.worktree, "commit", "-am", "another task change")
        self._check_split_refresh("HEAD~2")

    def test_split_refresh_from_merge_parent(self):
        (self.repo / "other.txt").write_text("dev change")
        self._git(self.repo, "add", "other.txt")
        self._git(self.repo, "commit", "-m", "other change")
        self._git(self.worktree, "merge", "--no-edit", "dev")
        self._check_split_refresh("HEAD^2")

    def test_refresh_rejects_missing_base_instead_of_classifying_it_as_diverged(self) -> None:
        before = self._snapshot()
        missing_base = "f" * 40

        self.assertEqual(
            worker_workspace.worker_worktree_base_relation(self.worktree, missing_base),
            "base_relation_failed",
        )
        ok, status = worker_workspace._refresh_reused_worker_worktree(self.worktree, missing_base)
        self.assertFalse(ok, status)
        self.assertTrue(status.startswith("merge_failed:"), status)
        self.assertEqual(self._snapshot(), before)

    def test_refresh_rejects_either_ancestry_probe_failure(self) -> None:
        self._git(self.repo, "commit", "--allow-empty", "-m", "independent dev commit")
        base_sha = self._git(self.repo, "rev-parse", "HEAD")
        before = self._snapshot()
        real_run = subprocess.run
        for failed_pair in ((base_sha, "HEAD"), ("HEAD", base_sha)):
            for returncode in (128, -9):
                with self.subTest(failed_pair=failed_pair, returncode=returncode):
                    def failed_ancestry(args, **kwargs):
                        if args == ["git", "merge-base", "--is-ancestor", *failed_pair]:
                            return subprocess.CompletedProcess(
                                args, returncode, stdout="", stderr="injected ancestry read failure",
                            )
                        return real_run(args, **kwargs)

                    with mock.patch.object(worker_workspace.subprocess, "run", side_effect=failed_ancestry):
                        self.assertEqual(
                            worker_workspace.worker_worktree_base_relation(self.worktree, base_sha),
                            "base_relation_failed",
                        )
                        ok, status = worker_workspace._refresh_reused_worker_worktree(self.worktree, base_sha)
                    self.assertFalse(ok, status)
                    self.assertTrue(status.startswith("merge_failed:"), status)
                    self.assertEqual(self._snapshot(), before)

    def test_refresh_still_preserves_ahead_and_genuinely_diverged_task_commits(self) -> None:
        before = self._snapshot()
        self.assertEqual(
            worker_workspace.worker_worktree_base_relation(self.worktree, self.base_sha),
            "contains_base",
        )
        ok, status = worker_workspace._refresh_reused_worker_worktree(self.worktree, self.base_sha)
        self.assertTrue(ok, status)
        self._git(self.repo, "commit", "--allow-empty", "-m", "independent dev commit")
        base_sha = self._git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(
            worker_workspace.worker_worktree_base_relation(self.worktree, base_sha), "diverged",
        )
        self.assertEqual(
            worker_workspace._refresh_reused_worker_worktree(self.worktree, base_sha),
            (False, "skipped_non_fast_forward"),
        )
        self.assertEqual(self._snapshot(), before)

    def _assert_quarantine_preserves_committed_source(self) -> None:
        self._dirty_worktree()
        original = self._snapshot()
        worktree_inode = self.worktree.stat().st_ino
        git_registration = (self.worktree / ".git").read_bytes()
        commit_count = self._git(self.repo, "rev-list", "--all", "--count")
        published = []

        def publish(binding):
            # Canonical publication is the boundary before any WIP is removed.
            self.assertEqual(self._snapshot(), original)
            self.assertEqual(binding["repository_id"], "pantheon")
            self.assertEqual(binding["workspace_path"], str(self.worktree))
            self.assertEqual(binding["branch"], self.branch)
            self.assertEqual(binding["source_head"], self.source_head)
            archive = Path(binding["archive_path"])
            self.assertTrue((archive / "manifest.json").is_file())
            self.assertEqual(
                self._git(self.repo, "rev-parse", binding["preserved_branch_ref"]),
                self.source_head,
            )
            published.append(dict(binding))
            return True

        ok, status, binding = self._quarantine(publish)
        self.assertTrue(ok, status)
        self.assertEqual(published, [binding])
        assert binding is not None
        self.assertEqual(self._git(self.worktree, "rev-parse", "HEAD"), self.source_head)
        self.assertEqual(self._git(self.repo, "rev-parse", self.branch), self.source_head)
        self.assertEqual(self._git(self.repo, "rev-list", "--all", "--count"), commit_count)
        self.assertEqual(self._git(self.worktree, "status", "--porcelain"), "")
        self.assertEqual(self.worktree.stat().st_ino, worktree_inode)
        self.assertEqual((self.worktree / ".git").read_bytes(), git_registration)
        self.assertIn(
            f"worktree {self.worktree}\n", self._git(self.repo, "worktree", "list", "--porcelain")
        )
        self.assertEqual(
            (self.worktree / "source.txt").read_text(encoding="utf-8"), "committed task source\n"
        )
        self.assertEqual(
            (self.worktree / "deleted source.txt").read_text(encoding="utf-8"), "keep in source\n"
        )
        self.assertEqual((self.worktree / "local.cache").read_bytes(), b"ignored local state\n")
        self.assertFalse((self.worktree / "draft notes.txt").exists())
        self.assertFalse((self.worktree / "staged new.txt").exists())

        archive = Path(binding["archive_path"])
        manifest = json.loads((archive / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["preserved_branch_ref"], binding["preserved_branch_ref"])
        for name in ("source.txt", "staged new.txt", "draft notes.txt"):
            self.assertEqual((archive / "files" / name).read_bytes(), original["files"][name][1])

        # Restoring both patches on the preserved source reproduces the index
        # and working tree, including a tracked deletion and paths with spaces.
        replay = self.root / "replayed worktree"
        self._git(self.repo, "worktree", "add", "--detach", str(replay), binding["source_head"])
        self._git(replay, "apply", "--index", str(archive / "diff-staged.patch"))
        self._git(replay, "apply", str(archive / "diff.patch"))
        shutil.copy2(archive / "files" / "draft notes.txt", replay / "draft notes.txt")
        shutil.copy2(self.worktree / "local.cache", replay / "local.cache")
        self.assertEqual(self._snapshot(replay), original)

    def test_quarantine_preserves_ahead_task_head_and_recoverable_wip(self) -> None:
        self.assertNotEqual(self.source_head, self.base_sha)
        self._assert_quarantine_preserves_committed_source()

    def test_quarantine_preserves_diverged_task_head(self) -> None:
        (self.repo / "dev only.txt").write_text("new dev source\n", encoding="utf-8")
        self._git(self.repo, "add", "dev only.txt")
        self._git(self.repo, "commit", "-m", "dev advances independently")
        dev_head = self._git(self.repo, "rev-parse", "dev")
        self.assertEqual(self._git(self.repo, "merge-base", "dev", self.branch), self.base_sha)
        self._assert_quarantine_preserves_committed_source()
        self.assertEqual(self._git(self.repo, "rev-parse", "dev"), dev_head)
        self.assertFalse((self.worktree / "dev only.txt").exists())

    def test_quarantine_replays_distinct_crlf_index_and_worktree_bytes(self) -> None:
        staged_bytes = b"only in index\r\nsecond staged line\r\n"
        working_bytes = b"only in worktree\r\nsecond unstaged line\r\n"
        source = self.worktree / "source.txt"
        source.write_bytes(staged_bytes)
        self._git(self.worktree, "add", "source.txt")
        source.write_bytes(working_bytes)

        ok, status, binding = self._quarantine(mock.Mock(return_value=True))
        self.assertTrue(ok, status)
        archive = Path(binding["archive_path"])
        replay = self.root / "crlf replay"
        self._git(self.repo, "worktree", "add", "--detach", str(replay), binding["source_head"])
        self._git(replay, "apply", "--index", str(archive / "diff-staged.patch"))
        self._git(replay, "apply", str(archive / "diff.patch"))
        restored_index = subprocess.run(
            ["git", "show", ":source.txt"], cwd=replay,
            capture_output=True, check=True,
        ).stdout
        self.assertEqual(restored_index, staged_bytes)
        self.assertEqual((replay / "source.txt").read_bytes(), working_bytes)
        self.assertEqual((archive / "files" / "source.txt").read_bytes(), working_bytes)

    def _assert_publication_mutation_preserved(self, mutation, expected_status) -> None:
        self._dirty_worktree()
        changed = []

        def publish(binding):
            mutation()
            changed.append(self._snapshot())
            return True

        ok, status, binding = self._quarantine(publish)
        self.assertFalse(ok)
        self.assertEqual(status, expected_status)
        self.assertEqual(len(changed), 1)
        self.assertEqual(self._snapshot(), changed[0])
        self.assertTrue((Path(binding["archive_path"]) / "manifest.json").is_file())

    def test_tracked_change_during_publication_is_not_overwritten(self) -> None:
        self._assert_publication_mutation_preserved(
            lambda: (self.worktree / "source.txt").write_bytes(b"late tracked WIP\n"),
            "recovery_wip_changed_after_publication",
        )

    def test_index_change_during_publication_is_not_overwritten(self) -> None:
        def mutate_index():
            source = self.worktree / "source.txt"
            original_working_bytes = source.read_bytes()
            source.write_bytes(b"late staged WIP\n")
            self._git(self.worktree, "add", "source.txt")
            source.write_bytes(original_working_bytes)

        self._assert_publication_mutation_preserved(
            mutate_index, "recovery_wip_changed_after_publication",
        )

    def test_head_change_during_publication_is_not_overwritten(self) -> None:
        self._assert_publication_mutation_preserved(
            lambda: self._git(self.worktree, "commit", "-m", "late committed source"),
            "recovery_branch_changed_after_publication",
        )

    def test_publication_denied_leaves_index_working_tree_and_source_unchanged(self) -> None:
        self._dirty_worktree()
        original = self._snapshot()
        publish = mock.Mock(return_value=False)
        ok, status, _binding = self._quarantine(publish)
        self.assertFalse(ok, status)
        publish.assert_called_once()
        archived_binding = publish.call_args.args[0]
        self.assertTrue(Path(archived_binding["archive_path"]).is_dir())
        self.assertEqual(self._snapshot(), original)
        self.assertEqual(self._git(self.repo, "rev-parse", self.branch), self.source_head)

    def test_archive_failure_does_not_publish_or_change_wip(self) -> None:
        self._dirty_worktree()
        original = self._snapshot()
        publish = mock.Mock(return_value=True)
        with mock.patch.object(worker_workspace, "_archive_dirty_worktree", return_value=None):
            ok, status, _binding = self._quarantine(publish)
        self.assertFalse(ok, status)
        publish.assert_not_called()
        self.assertEqual(self._snapshot(), original)

    def test_missing_archive_patch_does_not_publish_or_change_wip(self) -> None:
        self._dirty_worktree()
        original = self._snapshot()
        publish = mock.Mock(return_value=True)
        real_archive = worker_workspace._archive_dirty_worktree

        def incomplete_archive(*args, **kwargs):
            archive = real_archive(*args, **kwargs)
            assert archive is not None
            (archive / "diff-staged.patch").unlink()
            return archive

        with mock.patch.object(worker_workspace, "_archive_dirty_worktree", side_effect=incomplete_archive):
            ok, status, _binding = self._quarantine(publish)
        self.assertFalse(ok, status)
        publish.assert_not_called()
        self.assertEqual(self._snapshot(), original)

    def test_oversized_untracked_file_does_not_publish_or_change_wip(self) -> None:
        self._dirty_worktree()
        (self.worktree / "oversized draft.txt").write_bytes(b"x" * 2048)
        original = self._snapshot()
        publish = mock.Mock(return_value=True)
        ok, status, _binding = self._quarantine(publish, max_file_bytes=1024)
        self.assertFalse(ok, status)
        publish.assert_not_called()
        self.assertEqual(self._snapshot(), original)

    def test_untracked_symlink_does_not_publish_or_change_wip(self) -> None:
        self._dirty_worktree()
        outside = self.root / "outside source.txt"
        outside.write_bytes(b"external contents\n")
        (self.worktree / "linked draft.txt").symlink_to(outside)
        original = self._snapshot()
        publish = mock.Mock(return_value=True)
        ok, status, _binding = self._quarantine(publish)
        self.assertFalse(ok, status)
        publish.assert_not_called()
        self.assertEqual(self._snapshot(), original)
        self.assertEqual(outside.read_bytes(), b"external contents\n")

    def test_unreadable_untracked_file_does_not_publish_or_change_wip(self) -> None:
        self._dirty_worktree()
        original = self._snapshot()
        publish = mock.Mock(return_value=True)
        real_read = worker_workspace.read_regular_file_snapshot

        def read_readable(path, *args, **kwargs):
            if Path(path) == self.worktree / "draft notes.txt":
                raise PermissionError("untracked source cannot be read")
            return real_read(path, *args, **kwargs)

        with mock.patch.object(worker_workspace, "read_regular_file_snapshot", side_effect=read_readable):
            ok, status, _binding = self._quarantine(publish)
        self.assertFalse(ok, status)
        publish.assert_not_called()
        self.assertEqual(self._snapshot(), original)

    def _assert_retry_reuses_archive(self, binding) -> None:
        archive_paths = set(self.archive_root.iterdir())
        recovery_refs = self._git(self.repo, "for-each-ref", "refs/pantheon/recovery/")
        publish = mock.Mock(return_value=True)
        with mock.patch.object(worker_workspace, "_archive_dirty_worktree") as archive:
            ok, status, replayed_binding = self._quarantine(publish, existing_archive=binding)
        self.assertTrue(ok, status)
        archive.assert_not_called()
        publish.assert_called_once_with(binding)
        self.assertEqual(replayed_binding, binding)
        self.assertEqual(set(self.archive_root.iterdir()), archive_paths)
        self.assertEqual(self._git(self.repo, "for-each-ref", "refs/pantheon/recovery/"), recovery_refs)
        self.assertEqual(self._git(self.worktree, "status", "--porcelain"), "")
        self.assertEqual(self._git(self.worktree, "rev-parse", "HEAD"), self.source_head)
        self.assertEqual((self.worktree / "local.cache").read_bytes(), b"ignored local state\n")

    def test_retry_after_publication_before_restore_reuses_the_same_archive(self) -> None:
        self._dirty_worktree()
        original = self._snapshot()
        publish = mock.Mock(return_value=True)
        real_run = subprocess.run

        def run_until_restore(args, **kwargs):
            if "restore" in args:
                return subprocess.CompletedProcess(args, 1, "", "interrupted restore")
            return real_run(args, **kwargs)

        with mock.patch.object(worker_workspace.subprocess, "run", side_effect=run_until_restore):
            ok, status, binding = self._quarantine(publish)
        self.assertFalse(ok, status)
        publish.assert_called_once_with(binding)
        self.assertEqual(self._snapshot(), original)
        self._assert_retry_reuses_archive(binding)

    def test_retry_after_restore_before_untracked_cleanup_reuses_the_same_archive(self) -> None:
        self._dirty_worktree()
        publish = mock.Mock(return_value=True)
        real_rename = os.rename

        def rename_until_interruption(source, target, *args, **kwargs):
            if Path(source) == self.worktree / "draft notes.txt":
                raise PermissionError("interrupted before untracked cleanup")
            return real_rename(source, target, *args, **kwargs)

        with mock.patch.object(worker_workspace.os, "rename", rename_until_interruption):
            ok, status, binding = self._quarantine(publish)
        self.assertFalse(ok, status)
        publish.assert_called_once_with(binding)
        self.assertEqual(self._git(self.worktree, "diff", "--cached"), "")
        self.assertEqual(self._git(self.worktree, "diff"), "")
        self.assertEqual((self.worktree / "draft notes.txt").read_bytes(), b"untracked WIP\x00\n")
        self._assert_retry_reuses_archive(binding)
        # A second dispatch sees the same already-completed quarantine.
        self._assert_retry_reuses_archive(binding)

    def test_retry_rejects_wip_changed_since_the_archive(self) -> None:
        self._dirty_worktree()
        ok, status, binding = self._quarantine(mock.Mock(return_value=False))
        self.assertFalse(ok, status)
        (self.worktree / "draft notes.txt").write_bytes(b"new work since archive\n")
        changed = self._snapshot()
        publish = mock.Mock(return_value=True)
        with mock.patch.object(worker_workspace, "_archive_dirty_worktree") as archive:
            ok, status, _binding = self._quarantine(publish, existing_archive=binding)
        self.assertFalse(ok, status)
        archive.assert_not_called()
        publish.assert_not_called()
        self.assertEqual(self._snapshot(), changed)

    def test_incomplete_archive_returns_none_to_every_cleanup_caller(self) -> None:
        self._dirty_worktree()
        original = self._snapshot()
        failure: dict = {}
        archive = worker_workspace._archive_dirty_worktree(
            self.worktree, self.archive_root, reason="ordinary_cleanup", max_file_bytes=1,
            failure=failure,
        )
        self.assertIsNone(archive)
        # The partial copy is deleted: the source still holds every byte, and
        # a kept partial copy per tick filled the host disk (2026-12-10).
        self.assertEqual(list(self.archive_root.iterdir()), [])
        self.assertEqual(failure["reason"], "incomplete")
        self.assertTrue(any("too_large" in item for item in failure["skipped"]))
        self.assertEqual(self._snapshot(), original)

    def _link_and_nested_repo(self) -> Path:
        outside = self.root / "outside source.txt"
        outside.write_bytes(b"external contents\n")
        (self.worktree / "linked draft.txt").symlink_to(outside)
        nested = self.worktree / "scratch" / "repo-copy"
        nested.mkdir(parents=True)
        self._git(nested, "init", "-q")
        (nested / "copied.txt").write_bytes(b"nested work\n")
        (nested / "dangling").symlink_to(self.root / "missing target")
        return outside

    def test_disposal_archive_keeps_links_and_nested_repositories(self) -> None:
        self._dirty_worktree()
        outside = self._link_and_nested_repo()
        original = self._snapshot()
        archive = worker_workspace._archive_dirty_worktree(
            self.worktree, self.archive_root, reason="worker_lifecycle",
            max_file_bytes=1024 * 1024, allow_links_and_trees=True,
        )
        self.assertIsNotNone(archive)
        manifest = json.loads((archive / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest["complete"])
        self.assertEqual(manifest["symlinks"], {"linked draft.txt": str(outside)})
        self.assertIn("scratch/repo-copy/", manifest["trees"])
        files = archive / "files"
        # The link itself is archived, never the file it points to.
        self.assertTrue((files / "linked draft.txt").is_symlink())
        self.assertEqual(os.readlink(files / "linked draft.txt"), str(outside))
        self.assertEqual((files / "scratch/repo-copy/copied.txt").read_bytes(), b"nested work\n")
        self.assertTrue((files / "scratch/repo-copy/.git").is_dir())
        self.assertTrue((files / "scratch/repo-copy/dangling").is_symlink())
        self.assertEqual(self._snapshot(), original)

    def test_recovery_archive_still_rejects_links_and_nested_repositories(self) -> None:
        self._dirty_worktree()
        self._link_and_nested_repo()
        failure: dict = {}
        archive = worker_workspace._archive_dirty_worktree(
            self.worktree, self.archive_root, reason="recovery_uncommitted_wip_quarantine",
            max_file_bytes=1024 * 1024, failure=failure,
        )
        self.assertIsNone(archive)
        self.assertEqual(list(self.archive_root.iterdir()), [])
        skipped = "\n".join(failure["skipped"])
        self.assertIn("linked draft.txt\tunsupported_path", skipped)
        self.assertIn("scratch/repo-copy/\tunsupported_file", skipped)

    def test_disposal_archive_over_total_budget_copies_nothing(self) -> None:
        self._dirty_worktree()
        (self.worktree / "big draft.bin").write_bytes(b"x" * 4096)
        original = self._snapshot()
        failure: dict = {}
        archive = worker_workspace._archive_dirty_worktree(
            self.worktree, self.archive_root, reason="worker_lifecycle",
            max_file_bytes=1024 * 1024, allow_links_and_trees=True,
            max_total_bytes=1024, failure=failure,
        )
        self.assertIsNone(archive)
        self.assertEqual(failure["reason"], "total_too_large")
        self.assertGreater(failure["planned_bytes"], 1024)
        self.assertFalse(self.archive_root.exists())
        self.assertEqual(self._snapshot(), original)

    def test_archive_preserves_untracked_executable_mode(self) -> None:
        self._dirty_worktree()
        source = self.worktree / "draft notes.txt"
        source.chmod(0o751)
        ok, status, binding = self._quarantine(mock.Mock(return_value=True))
        self.assertTrue(ok, status)
        archived = Path(binding["archive_path"]) / "files" / "draft notes.txt"
        self.assertEqual(stat.S_IMODE(archived.stat().st_mode), 0o751)

    def test_durable_archive_write_failure_leaves_wip_unpublished_and_unchanged(self) -> None:
        self._dirty_worktree()
        original = self._snapshot()
        real_write = worker_workspace.durable_write_bytes

        for failed_name in ("diff.patch", "draft notes.txt", "manifest.json"):
            with self.subTest(failed_name=failed_name):
                publish = mock.Mock(return_value=True)

                def fail_write(path, payload, **kwargs):
                    if path.name == failed_name:
                        raise OSError("durable archive write failed")
                    return real_write(path, payload, **kwargs)

                with mock.patch.object(worker_workspace, "durable_write_bytes", side_effect=fail_write):
                    ok, status, _binding = self._quarantine(publish)
                self.assertFalse(ok, status)
                publish.assert_not_called()
                self.assertEqual(self._snapshot(), original)

    def test_completed_retry_rejects_corrupt_archived_patch_or_file(self) -> None:
        self._dirty_worktree()
        ok, status, binding = self._quarantine(mock.Mock(return_value=True))
        self.assertTrue(ok, status)
        clean = self._snapshot()
        archive = Path(binding["archive_path"])
        for path in (archive / "diff.patch", archive / "files" / "source.txt"):
            with self.subTest(path=path.relative_to(archive)):
                original_bytes = path.read_bytes()
                path.write_bytes(b"corrupted archive payload\n")
                publish = mock.Mock(return_value=True)
                ok, status, _binding = self._quarantine(publish, existing_archive=binding)
                self.assertFalse(ok, status)
                publish.assert_not_called()
                self.assertEqual(self._snapshot(), clean)
                path.write_bytes(original_bytes)

    def _completed_quarantine_binding(self):
        self._dirty_worktree()
        ok, status, binding = self._quarantine(mock.Mock(return_value=True))
        self.assertTrue(ok, status)
        self.assertEqual(self._git(self.worktree, "status", "--porcelain"), "")
        return binding

    def _assert_changed_head_retry_rejected(self, binding) -> None:
        before = self._snapshot()
        historical_binding = dict(binding)
        manifest_path = Path(binding["archive_path"]) / "manifest.json"
        historical_manifest = manifest_path.read_bytes()
        recovery_refs = self._git(self.repo, "for-each-ref", "refs/pantheon/recovery/")
        publish = mock.Mock(return_value=True)

        ok, status, returned_binding = self._quarantine(publish, existing_archive=binding)

        self.assertFalse(ok, status)
        self.assertEqual(status, "recovery_branch_changed_after_archive")
        publish.assert_not_called()
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(binding, historical_binding)
        self.assertEqual(returned_binding, historical_binding)
        self.assertEqual(manifest_path.read_bytes(), historical_manifest)
        self.assertEqual(
            self._git(self.repo, "for-each-ref", "refs/pantheon/recovery/"), recovery_refs,
        )

    def test_changed_head_retry_rejects_dirty_descendant_without_restoring_wip(self) -> None:
        binding = self._completed_quarantine_binding()
        self._git(self.worktree, "commit", "--allow-empty", "-m", "committed descendant")
        self._git(self.worktree, "merge-base", "--is-ancestor", binding["source_head"], "HEAD")
        self._dirty_worktree()

        self._assert_changed_head_retry_rejected(binding)

    def test_changed_head_retry_rejects_clean_non_descendant(self) -> None:
        binding = self._completed_quarantine_binding()
        # This is the isolated fixture's clean task tree, not a source checkout.
        # Its original dev base is not a descendant of the archived task commit.
        self._git(self.worktree, "reset", "--hard", self.base_sha)
        self.assertEqual(self._git(self.worktree, "status", "--porcelain"), "")

        self._assert_changed_head_retry_rejected(binding)

    def test_changed_head_retry_rejects_ancestry_git_errors_before_publication(self) -> None:
        binding = self._completed_quarantine_binding()
        self._git(self.worktree, "commit", "--allow-empty", "-m", "committed descendant")
        current_head = self._git(self.worktree, "rev-parse", "HEAD")
        ancestry_command = [
            "git", "-C", str(self.worktree), "merge-base", "--is-ancestor",
            binding["source_head"], current_head,
        ]
        real_run = subprocess.run
        for returncode in (128, -9):
            with self.subTest(returncode=returncode):
                def fail_ancestry(args, **kwargs):
                    if args == ancestry_command:
                        return subprocess.CompletedProcess(
                            args, returncode, stdout="", stderr="injected ancestry read failure",
                        )
                    return real_run(args, **kwargs)

                with mock.patch.object(worker_workspace.subprocess, "run", side_effect=fail_ancestry):
                    self._assert_changed_head_retry_rejected(binding)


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


class ReviewIndexLockTests(unittest.TestCase):
    """Real linked index, canonical delivery, and the supervisor lease entry."""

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

    def test_review_recovers_once_after_repeated_refusals(self):
        with self.lock.open("rb"):
            for _ in range(2):
                self.refused("index_lock_in_use")
        self.assertFalse((self.root / "archive").exists())
        ok, error, request = self.prepare()
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
        self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertEqual(self.source.read_bytes(), b"candidate\n")
        self.assertFalse(self.lock.exists())
        self.state["queue"]["events"][self.event].update(status="started", lease_owner="review-worker")
        with mock.patch.object(self.module, "materialize_worker_context_files") as materialize:
            ok, error, _ = self.prepare()
            self.assertFalse(ok)
            self.assertIn("review_workspace_already_leased", error)
            materialize.assert_not_called()
        archive, = (self.root / "archive").iterdir()
        self.assertEqual((archive / "index").read_bytes(), self.original)
        self.assertEqual((archive / "index.lock").read_bytes(), b"")
        self.assertEqual(json.loads((archive / "manifest.json").read_text())["source_head"], self.head)

    def test_unlocked_review_refresh_checks_writers_after_the_card(self):
        self.lock.unlink()
        self.git("read-tree", "HEAD")
        ahead = self.git("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "dev advanced")
        self.git("update-ref", "refs/remotes/origin/dev", ahead)
        real, calls, holders = self.module._card_authority, [], []

        def authority(*args):
            result = real(*args)
            calls.append(1)
            if len(calls) == 2:
                holders.append(subprocess.Popen(
                    [sys.executable, "-c",
                     "import sys; f = open(sys.argv[1], 'r+b'); print(flush=True); sys.stdin.read()",
                     str(self.source)],
                    cwd=self.workspace, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                ))
                self.addCleanup(holders[0].communicate)
                holders[0].stdout.readline()
            return result

        lease = dict(self.leases[self.task["id"]])
        with mock.patch.object(self.module, "_card_authority", authority):
            ok, error, _ = self.prepare()
        self.assertTrue(holders)
        self.assertFalse(ok, error)
        self.assertIn("live_process", error)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertEqual(self.leases[self.task["id"]], lease)

    def test_archive_is_bounded_deduplicated_and_swept(self):
        archive = self.module._archive_review_index

        def fail_after_archive(*args):
            archive(*args)
            raise OSError("injected archive interruption")

        with mock.patch.object(self.module, "_archive_review_index", fail_after_archive):
            for _ in range(2):
                self.refused("injected archive interruption")
        snapshot, = (self.root / "archive").iterdir()
        (snapshot / "index").write_bytes(b"corrupt archive")
        self.refused("index_lock_archive_mismatch")
        self.module.host_storage.sweep_worktree_archives(
            snapshot.parent, retention_seconds=14 * 86400, max_total_bytes=20 * 1024**3,
            now=time.time() + 15 * 86400,
        )
        self.assertFalse(snapshot.exists())
        self.assertEqual(self.lock.read_bytes(), b"")

    def test_mode_change_and_index_flags_fail_closed(self):
        self.git("config", "core.filemode", "false")
        self.source.chmod(0o755)
        self.refused("index_lock_worktree_changed")
        self.source.chmod(0o644)
        self.lock.unlink()
        self.git("update-index", "--assume-unchanged", ".gitignore")
        self.lock.touch()
        self.refused("index_lock_not_parent_split")

    def test_branch_changed_to_same_head_after_archive(self):
        alternate = "refs/heads/task/TASK-1-v2"
        self.git("update-ref", alternate, self.head)
        original = self.module._archive_review_index

        def race(*args):
            archive = original(*args)
            self.git("symbolic-ref", "HEAD", alternate)
            return archive

        with mock.patch.object(self.module, "_archive_review_index", race):
            self.refused("index_lock_review_binding_mismatch")
        self.assertEqual(self.git("symbolic-ref", "HEAD"), alternate)

    def test_clean_locked_index_is_not_a_split(self):
        self.lock.unlink()
        self.git("read-tree", "HEAD")
        self.lock.touch()
        self.refused("index_lock_no_parent_split")

    def test_interrupted_release_preserves_archive_and_does_not_guess_lock_ownership(self):
        unlink = Path.unlink

        def interrupt(path, *args, **kwargs):
            if path == self.lock:
                raise OSError("release interrupted")
            return unlink(path, *args, **kwargs)

        previous = dict(self.leases[self.task["id"]])
        with mock.patch.object(Path, "unlink", interrupt):
            ok, error, request = self.prepare()
        self.assertFalse(ok)
        self.assertIn("release interrupted", error)
        self.assertIn("index_lock_release_failed: index published", error)
        self.assertNotIn("workspace_path", request.metadata)
        self.assertEqual(self.leases[self.task["id"]], previous)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.refused("index_lock_no_parent_split")
        archive, = (self.root / "archive").iterdir()
        self.assertEqual((archive / "index").read_bytes(), self.original)
        self.assertEqual(self.lock.read_bytes(), b"")

    def test_only_failed_identical_review_can_precede_reviewer_retry(self):
        lease = self.leases[self.task["id"]]
        lease["last_target_agent"] = "codex2"
        events = self.state["queue"]["events"]
        intent = dict(events[self.event]["intent"])
        prior = events[lease["last_queue_event_id"]] = {"status": "started", "intent": intent}
        self.refused("index_lock_lease_mismatch")
        prior.update(status="failed", pid=os.getpid())
        self.refused("index_lock_active_lease")
        prior.pop("pid")
        for change in ({"task_generation": 0}, {"metadata": {}}, {"target_agent": "codex"}):
            with self.subTest(change=change), mock.patch.dict(intent, change):
                self.refused("index_lock_lease_mismatch")
        ok, error, _ = self.prepare()
        self.assertTrue(ok, error)
        self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
        self.assertFalse(self.lock.exists())

    def test_lock_free_split_and_clean_reuse(self):
        self.lock.unlink()
        for _ in range(2):
            ok, error, _request = self.prepare()
            self.assertTrue(ok, error)
            self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse((self.root / "archive").exists())

    def test_review_split_refuses_competing_writers_locked_and_unlocked(self):
        # Locked parent split with a foreign card's started event pointing at this tree.
        foreign_event = {
            "status": "started",
            "run_id": "run-9",
            "lease_owner": "run-9",
            "intent": {
                "task_id": "OTHER",
                "metadata": {"workspace_path": str(self.workspace)},
            },
        }
        self.state["queue"]["events"]["evt-foreign"] = foreign_event
        self.refused("index_lock_active_lease", locked=True)
        self.state["queue"]["events"].pop("evt-foreign")

        # Unlocked parent split must still check competing writers before rewriting index.
        self.lock.unlink()
        cases = (
            (
                "foreign started event overlapping path",
                lambda: self.state["queue"]["events"].update({"evt-foreign": foreign_event}),
                lambda: self.state["queue"]["events"].pop("evt-foreign", None),
                "index_lock_active_lease",
            ),
            (
                "same-task running worker",
                lambda: self.state["workers"].update({
                    "run-same": {"run_id": "run-same", "task_id": self.task["id"], "status": "running"},
                }),
                lambda: self.state["workers"].pop("run-same", None),
                "index_lock_active_lease",
            ),
            (
                "own lease active",
                lambda: self.leases[self.task["id"]].update(active=True),
                lambda: self.leases[self.task["id"]].pop("active", None),
                "index_lock_conflicting_lease",
            ),
            (
                "foreign lease overlapping path",
                lambda: self.leases.update({"OTHER": {"task_id": "OTHER", "path": str(self.workspace)}}),
                lambda: self.leases.pop("OTHER", None),
                "index_lock_conflicting_lease",
            ),
        )
        for name, apply_conflict, clear_conflict, expected in cases:
            with self.subTest(name):
                apply_conflict()
                try:
                    self.refused(expected, locked=False)
                finally:
                    clear_conflict()
        # Quiescent positive control: unlocked split repairs cleanly.
        ok, error, _ = self.prepare()
        self.assertTrue(ok, error)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)

    def test_unlocked_review_split_refuses_live_process(self):
        self.lock.unlink()
        with subprocess.Popen(["sleep", "30"], cwd=self.workspace) as holder:
            try:
                self.refused("index_lock_in_use", locked=False)
            finally:
                holder.kill()
                holder.wait()
        ok, error, _ = self.prepare()
        self.assertTrue(ok, error)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_unlocked_review_clean_and_scratch_refuse_live_process(self):
        self.lock.unlink()
        self.git("read-tree", "HEAD")
        # Clean tree with live holder cwd in workspace.
        with subprocess.Popen(["sleep", "30"], cwd=self.workspace) as holder:
            try:
                self.refused("index_lock_in_use", locked=False)
            finally:
                holder.kill()
                holder.wait()
        # Scratch-only tree with live holder cwd in workspace must keep inflight.md untouched.
        scratch = self.workspace / ".orchestrator" / "reviews" / "inflight.md"
        scratch.parent.mkdir(parents=True, exist_ok=True)
        scratch.write_text("in-flight review note\n", encoding="utf-8")
        with subprocess.Popen(["sleep", "30"], cwd=self.workspace) as holder:
            try:
                self.refused("index_lock_in_use", locked=False)
                self.assertTrue(scratch.exists())
                self.assertEqual(scratch.read_text(encoding="utf-8"), "in-flight review note\n")
            finally:
                holder.kill()
                holder.wait()
        ok, error, _ = self.prepare()
        self.assertTrue(ok, error)
        self.assertFalse(scratch.exists())

    def test_review_split_refuses_foreign_expired_unreleased_pending_event(self):
        foreign_event = {
            "status": "pending",
            "run_id": "other-run",
            "lease_owner": "other-run",
            "lease_acquired_at": "2020-01-01T00:00:00Z",
            "lease_expires_at": "2020-01-01T00:05:00Z",
            "intent": {
                "task_id": "OTHER",
                "reason": self.module.REASON_OWNED_IN_PROGRESS,
                "target_agent": "codex",
                "metadata": {"workspace_path": str(self.workspace)},
            },
        }
        self.assertTrue(
            self.module._unreleased_delivery(
                self.config,
                {**self.state, "queue": {"events": {**self.state["queue"]["events"], "evt-foreign": foreign_event}}},
                self.task["id"],
                self.workspace,
            )
        )
        for locked in (True, False):
            with self.subTest(locked=locked):
                if locked and not self.lock.exists():
                    self.lock.touch()
                if not locked and self.lock.exists():
                    self.lock.unlink()
                self.state["queue"]["events"]["evt-foreign"] = dict(foreign_event)
                try:
                    self.refused("index_lock_active_lease", locked=locked)
                finally:
                    self.state["queue"]["events"].pop("evt-foreign", None)
        # Positive control after removing the unreleased foreign event.
        ok, error, _ = self.prepare()
        self.assertTrue(ok, error)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)

    def test_process_outside_worktree_holding_lock_or_inside_checkout(self):
        for cwd, hold_lock in (
            (self.root, True),
            (self.workspace, False),
            (self.root, False),
        ):
            code = "held = open(sys.argv[1], 'ab')" if hold_lock else "held = None"
            with self.subTest(cwd=cwd, hold_lock=hold_lock), subprocess.Popen(
                [sys.executable, "-c", f"import sys; {code}; print('ready', flush=True); sys.stdin.read()",
                 *([str(self.lock.relative_to(cwd))] if hold_lock else [])],
                cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            ) as child:
                process = Path("/proc") / str(child.pid)
                try:
                    self.assertEqual(child.stdout.readline().strip(), "ready")
                    if hold_lock or cwd == self.workspace:
                        self.refused("index_lock_in_use")
                    readlink = os.readlink

                    def deny_cwd(path, *args, **kwargs):
                        if path == process / "cwd":
                            raise PermissionError(13, "Permission denied", str(path))
                        return readlink(path, *args, **kwargs)

                    # EACCES alone cannot classify even an unrelated child.
                    with mock.patch.object(os, "readlink", deny_cwd):
                        self.refused("index_lock_process_view_unknown: [Errno 13]")
                finally:
                    child.communicate(timeout=5)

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

    def test_nondumpable_bystander_does_not_prevent_review(self):
        lock_stat = self.lock.lstat()
        index_stat = self.index.lstat()
        guide_stat = (self.workspace / "AI_COLLABORATION_GUIDE.md").lstat()
        leased_inodes: list[tuple[int, int]] = []
        real_fcntl = fcntl.fcntl

        def track_fcntl(fd, command, *args):
            result = real_fcntl(fd, command, *args)
            if command == fcntl.F_SETLEASE and args == (fcntl.F_WRLCK,):
                info = os.fstat(fd)
                leased_inodes.append((info.st_dev, info.st_ino))
            return result

        with self.nondumpable(), mock.patch.object(fcntl, "fcntl", side_effect=track_fcntl):
            ok, error, _ = self.prepare()
            self.assertTrue(ok, error)
            # Both lock and original index inodes must be leased at both checks,
            # and checkout files (including AI_COLLABORATION_GUIDE.md) must be leased.
            self.assertEqual(leased_inodes.count((lock_stat.st_dev, lock_stat.st_ino)), 2)
            self.assertEqual(leased_inodes.count((index_stat.st_dev, index_stat.st_ino)), 2)
            self.assertGreaterEqual(leased_inodes.count((guide_stat.st_dev, guide_stat.st_ino)), 1)
            self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
            self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
            self.assertFalse(self.lock.exists())

    def test_nondumpable_holder_preserves_checkout(self):
        for path in (self.lock, self.index):
            with self.subTest(path=path), path.open("rb") as held:
                with self.nondumpable(held.fileno()):
                    held.close()
                    for _ in range(2):
                        self.refused("index_lock_in_use")
        self.assertFalse((self.root / "archive").exists())

    def test_nondumpable_unknown_or_git_process_preserves_checkout(self):
        with self.nondumpable(git=True):
            self.refused("index_lock_process_view_unknown")
        real = fcntl.fcntl

        def unsupported(fd, command, *args):
            if command == fcntl.F_SETLEASE:
                raise OSError("leases unavailable")
            return real(fd, command, *args)

        with self.nondumpable(), mock.patch.object(fcntl, "fcntl", unsupported):
            self.refused("index_lock_process_view_unknown: leases unavailable")

    def test_nondumpable_bystander_lease_break_before_publication(self):
        check = self.module._check_index_users

        def contend(*args):
            leases = check(*args)
            if (self.root / "archive").exists():
                with self.assertRaises(BlockingIOError):
                    os.close(os.open(self.lock, os.O_RDONLY | os.O_NONBLOCK))
            return leases

        with self.nondumpable(), mock.patch.object(self.module, "_check_index_users", contend):
            self.refused("index_lock_in_use: lease break requested")
        self.assertEqual(self.lock.read_bytes(), b"")

    def test_unknown_process_visibility_is_not_absence(self):
        real = Path.iterdir

        def fail(path):
            if path == Path("/proc"):
                raise PermissionError("injected process scan failure")
            return real(path)

        with mock.patch.object(Path, "iterdir", fail):
            self.refused("index_lock_process_view_unknown")

    def test_nonempty_symlink_hardlink_and_in_progress_git(self):
        self.lock.write_bytes(b"live index")
        self.refused("index_lock_nonempty")
        self.assertEqual(self.lock.read_bytes(), b"live index")
        self.lock.unlink()
        self.lock.symlink_to(self.source)
        self.refused("index_unsafe_file")
        self.lock.unlink()
        self.lock.touch()
        extra = self.root / "extra"
        os.link(self.lock, extra)
        self.refused("index_unsafe_file")
        extra.unlink()
        (self.index.parent / "MERGE_HEAD").write_text(self.head)
        self.refused("index_lock_git_operation_in_progress")

    def test_worker_or_unexpired_lease_excludes_review(self):
        for record in (
            {"status": "running"}, {"status": "completed", "pid": os.getpid()},
            {"lease_expires_at": "2999-01-01T00:00:00Z"}, {"lease_expires_at": "unknown"},
        ):
            with self.subTest(record=record):
                self.state["workers"]["busy"] = {"task_id": self.task["id"], **record}
                self.refused("index_lock_active_lease")
        self.state["workers"].clear()
        self.leases["elsewhere"] = {"path": str(self.workspace)}
        self.refused("index_lock_conflicting_lease")
        self.leases.pop("elsewhere")
        self.leases[self.task["id"]]["source_root"] = str(self.root)
        self.refused("index_lock_lease_mismatch")

    def test_unknown_or_wrong_delivery_never_unlocks(self):
        for binding in (None, dict(self.task["delivery_binding"], head_sha=self.git("rev-parse", "HEAD^"))):
            self.fixture._seed_status(self.config, dict(self.task, delivery_binding=binding))
            self.refused("index_lock_review_binding_mismatch")

    def test_real_staged_content_even_with_matching_worktree_is_preserved(self):
        self.lock.unlink()
        self.source.write_bytes(b"actual staged WIP\n")
        self.git("add", self.source.name)
        self.source.write_bytes(b"candidate\n")
        self.lock.touch()
        self.refused("index_lock_not_parent_split")
        self.lock.unlink()
        ok, error, _ = self.prepare()
        self.assertFalse(ok)
        self.assertIn("skipped_dirty_worktree", error)
        self.assertEqual(self.git("show", ":" + self.source.name), "actual staged WIP")

    def test_unrelated_tracked_and_untracked_wip_blocks_before_publication(self):
        for path in (self.workspace / ".gitignore", self.workspace / "draft"):
            before = path.read_bytes() if path.exists() else None
            path.write_bytes(b"real WIP\n")
            self.refused("index_split_unrelated_wip")
            self.assertEqual(path.read_bytes(), b"real WIP\n")
            if before is None:
                path.unlink()
            else:
                path.write_bytes(before)
        self.assertFalse((self.root / "archive").exists())

    def test_git_probe_or_restore_failure_preserves_original_diagnostics(self):
        real = subprocess.run
        for locked in (True, False):
            if not locked:
                self.lock.unlink()
            for command in ("diff", "ls-files", "hash-object", "restore"):
                def fail(args, **kwargs):
                    if args[:2] == ["git", command]:
                        return subprocess.CompletedProcess(args, 128, "", "injected git error")
                    return real(args, **kwargs)

                reason = f"index_git_{command}_failed (128): injected git error"
                with self.subTest(locked=locked, command=command), mock.patch.object(subprocess, "run", fail):
                    self.refused(reason, locked=locked)

    def test_late_changes_after_archive_do_not_publish(self):
        original = self.module._archive_review_index
        for change in ("worker", "lease", "worktree", "authority", "lock", "index", "head"):
            def race(*args):
                archive = original(*args)
                if change == "worker":
                    self.state["workers"]["late"] = {"task_id": self.task["id"], "status": "running"}
                elif change == "lease":
                    self.leases[self.task["id"]]["last_queue_event_id"] = "late"
                elif change == "worktree":
                    self.source.write_bytes(b"late edit")
                elif change == "authority":
                    self.fixture._seed_status(self.config, dict(self.task, status="in_progress"))
                elif change == "head":
                    self.git("update-ref", "HEAD", "HEAD^")
                else:
                    path = self.lock if change == "lock" else self.index
                    replacement = self.root / "replacement"
                    replacement.write_bytes(path.read_bytes())
                    replacement.replace(path)
                    self.replaced = path.lstat().st_ino
                return archive

            with self.subTest(change=change), mock.patch.object(self.module, "_archive_review_index", race):
                ok, error, request = self.prepare()
                self.assertFalse(ok, error)
                self.assertIn("index_lock_", error)
                self.assertNotIn("workspace_path", request.metadata)
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(self.lock.read_bytes(), b"")
                if change in {"lock", "index"}:
                    path = self.lock if change == "lock" else self.index
                    self.assertEqual(path.lstat().st_ino, self.replaced)
                if change == "head":
                    self.assertNotEqual(self.git("rev-parse", "HEAD"), self.head)
                if change == "worktree":
                    self.assertEqual(self.source.read_bytes(), b"late edit")
                self.state["workers"].clear()
                self.leases[self.task["id"]]["last_queue_event_id"] = "evt-lost-1"
                self.source.write_bytes(b"candidate\n")
                self.fixture._seed_status(self.config, self.task)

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

    def test_unlocked_review_refuses_hidden_index_submodule_and_probe_error(self):
        self.lock.unlink()
        self.git("read-tree", "HEAD")
        prior_event = self.leases[self.task["id"]]["last_queue_event_id"]

        for flag in ("--assume-unchanged", "--skip-worktree"):
            with self.subTest(flag=flag):
                self.git("update-index", flag, ".orchestrator/supervisor.py")
                sup_file = self.workspace / ".orchestrator/supervisor.py"
                orig_bytes = sup_file.read_bytes()
                sup_file.write_bytes(orig_bytes + b"# hidden edit\n")
                try:
                    ok, error, request = self.prepare()
                    self.assertFalse(ok, error)
                    self.assertIn("index_hidden_entries", error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], prior_event)
                    self.assertEqual(sup_file.read_bytes(), orig_bytes + b"# hidden edit\n")
                finally:
                    self.git("update-index", f"--no-{flag.lstrip('-')}", ".orchestrator/supervisor.py")
                    sup_file.write_bytes(orig_bytes)

        # Injected git ls-files probe failure must refuse instead of looking clean.
        real_run = subprocess.run

        def fail_ls_files(args, **kwargs):
            if args[:2] == ["git", "ls-files"]:
                return subprocess.CompletedProcess(args, 128, b"", b"injected ls-files error")
            return real_run(args, **kwargs)

        with self.subTest("git_probe_error"), mock.patch.object(subprocess, "run", fail_ls_files):
            ok, error, request = self.prepare()
            self.assertFalse(ok, error)
            self.assertIn("index_git_ls-files_failed", error)
            self.assertNotIn("workspace_path", request.metadata)
            self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], prior_event)

        # Dirty submodule must refuse unlocked review reuse.
        sub_path = self._add_committed_submodule(self.root)
        self.head = self.git("rev-parse", "HEAD")
        self.task["delivery_binding"]["head_sha"] = self.head
        self.task["delivery_binding"]["base_sha"] = self.git("rev-parse", "HEAD^")
        self.fixture._seed_status(self.config, self.task)
        self.state["queue"]["events"][self.event]["intent"]["metadata"]["task"] = self.task
        (sub_path / "a.txt").write_text("dirty submodule\n", encoding="utf-8")
        try:
            with self.subTest("dirty_submodule"):
                ok, error, request = self.prepare()
                self.assertFalse(ok, error)
                self.assertIn("submodule_changes", error)
                self.assertNotIn("workspace_path", request.metadata)
                self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], prior_event)
                self.assertEqual((sub_path / "a.txt").read_text(encoding="utf-8"), "dirty submodule\n")
        finally:
            (sub_path / "a.txt").write_text("sub base\n", encoding="utf-8")

        # Positive control: clean unlocked checkout succeeds.
        ok, error, request = self.prepare()
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
        self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)

    def test_removed_review_checkout_refuses_rebuild_with_competing_writers(self):
        self.lock.unlink()
        self.git("read-tree", "HEAD")
        self.fixture._git(self.repo, "worktree", "remove", str(self.workspace))
        self.assertFalse(self.workspace.exists())
        prior_lease = dict(self.leases[self.task["id"]])

        cases = (
            (
                "same_task_running_worker_live_pid",
                lambda: self.state["workers"].update({
                    "run-live": {
                        "run_id": "run-live",
                        "task_id": self.task["id"],
                        "status": "running",
                        "pid": os.getpid(),
                    }
                }),
                lambda: self.state["workers"].pop("run-live", None),
            ),
            (
                "lease_active_true",
                lambda: self.leases[self.task["id"]].update(active=True),
                lambda: self.leases[self.task["id"]].pop("active", None),
            ),
            (
                "lease_released_false",
                lambda: self.leases[self.task["id"]].update(released=False),
                lambda: self.leases[self.task["id"]].pop("released", None),
            ),
            (
                "foreign_pending_unreleased_lease_owner",
                lambda: self.state["queue"]["events"].update({
                    "evt-foreign": {
                        "status": "pending",
                        "lease_owner": "other-run",
                        "intent": {
                            "task_id": "OTHER",
                            "metadata": {"workspace_path": str(self.workspace)},
                        },
                    }
                }),
                lambda: self.state["queue"]["events"].pop("evt-foreign", None),
            ),
        )
        for name, apply_conflict, clear_conflict in cases:
            with self.subTest(name):
                apply_conflict()
                snapshot_lease = dict(self.leases[self.task["id"]])
                try:
                    ok, error, request = self.prepare()
                    self.assertFalse(ok, error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertFalse(self.workspace.exists())
                    self.assertEqual(self.leases[self.task["id"]], snapshot_lease)
                finally:
                    clear_conflict()

        # Positive control: quiescent removed review checkout rebuilds and leases.
        ok, error, request = self.prepare()
        self.assertTrue(ok, error)
        self.assertTrue(self.workspace.exists())
        self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
        self.assertNotEqual(self.leases[self.task["id"]]["last_queue_event_id"], prior_lease["last_queue_event_id"])

    def test_owned_finalize_and_recovery_replacement_refuse_live_process_and_git_op(self):
        import test_supervisor as integration

        # Subtest 1: live subprocess with cwd in tree blocks owned_finalize and dirty recovery replacement.
        for mode in ("owned_finalize", "recovery_replacement"):
            with self.subTest(mode=mode):
                fix = integration.LostLeaseWorkspaceRecoveryTests()
                fix.setUp()
                self.addCleanup(fix.doCleanups)
                with tempfile.TemporaryDirectory(prefix="live-holder-") as d:
                    _repo, task, state, workspace = fix._started_workspace(Path(d))
                    target_file = workspace / ".orchestrator/supervisor.py"
                    orig_text = target_file.read_text(encoding="utf-8")
                    if mode == "owned_finalize":
                        task["status"] = "review_approved"
                        fix._seed_status(fix.config, task)
                    else:
                        target_file.write_text("# dirty owner wip\n", encoding="utf-8")
                        task, receipt_id, repl_event = fix._fence_and_reassign(state)
                    lease_before = dict(state["worker_worktrees"]["leases"][task["id"]])
                    with subprocess.Popen(["sleep", "30"], cwd=workspace) as holder:
                        try:
                            self.assertTrue(self.module._worktree_has_live_process(workspace))
                            if mode == "owned_finalize":
                                ok, error, _ = fix._prepare(
                                    fix.config, state, task, agent_id="codex",
                                    reason=self.module.REASON_OWNED_FINALIZE,
                                    queue_event_id="evt-finalize",
                                )
                                self.assertFalse(ok, error)
                                self.assertEqual(state["worker_worktrees"]["leases"][task["id"]], lease_before)
                            else:
                                req = fix._replacement_request(task, receipt_id, repl_event)
                                ok, error = fix._prepare_replacement(state, req, repl_event)
                                self.assertFalse(ok, error)
                                self.assertEqual(target_file.read_text(encoding="utf-8"), "# dirty owner wip\n")
                                self.assertEqual(state["worker_worktrees"]["leases"][task["id"]], lease_before)
                        finally:
                            holder.kill()
                            holder.wait()

                    # Positive control: succeeds once holder exits.
                    if mode == "owned_finalize":
                        ok, error, _ = fix._prepare(
                            fix.config, state, task, agent_id="codex",
                            reason=self.module.REASON_OWNED_FINALIZE,
                            queue_event_id="evt-finalize-after",
                        )
                        self.assertTrue(ok, error)
                        self.assertEqual(
                            state["worker_worktrees"]["leases"][task["id"]]["last_queue_event_id"],
                            "evt-finalize-after",
                        )
                    else:
                        req = fix._replacement_request(task, receipt_id, repl_event)
                        ok, error = fix._prepare_replacement(state, req, repl_event)
                        self.assertTrue(ok, error)
                        self.assertEqual(target_file.read_text(encoding="utf-8"), orig_text)
                        self.assertIn("recovery_workspace", req.metadata)

        # Subtest 2: unfinished git operation (MERGE_HEAD) also blocks owned_finalize and recovery replacement.
        for mode in ("owned_finalize", "recovery_replacement"):
            with self.subTest(mode=f"{mode}_merge_head"):
                fix = integration.LostLeaseWorkspaceRecoveryTests()
                fix.setUp()
                self.addCleanup(fix.doCleanups)
                with tempfile.TemporaryDirectory(prefix="merge-head-") as d:
                    _repo, task, state, workspace = fix._started_workspace(Path(d))
                    target_file = workspace / ".orchestrator/supervisor.py"
                    head = fix._git(workspace, "rev-parse", "HEAD")
                    gitdir = Path(fix._git(workspace, "rev-parse", "--absolute-git-dir"))
                    merge_head = gitdir / "MERGE_HEAD"
                    merge_head.write_text(head + "\n", encoding="utf-8")
                    if mode == "owned_finalize":
                        task["status"] = "review_approved"
                        fix._seed_status(fix.config, task)
                    else:
                        target_file.write_text("# dirty wip during merge\n", encoding="utf-8")
                        task, receipt_id, repl_event = fix._fence_and_reassign(state)
                    lease_before = dict(state["worker_worktrees"]["leases"][task["id"]])
                    if mode == "owned_finalize":
                        ok, error, _ = fix._prepare(
                            fix.config, state, task, agent_id="codex",
                            reason=self.module.REASON_OWNED_FINALIZE,
                            queue_event_id="evt-finalize-merge",
                        )
                        self.assertFalse(ok, error)
                        self.assertEqual(state["worker_worktrees"]["leases"][task["id"]], lease_before)
                    else:
                        req = fix._replacement_request(task, receipt_id, repl_event)
                        ok, error = fix._prepare_replacement(state, req, repl_event)
                        self.assertFalse(ok, error)
                        self.assertEqual(target_file.read_text(encoding="utf-8"), "# dirty wip during merge\n")
                        self.assertEqual(state["worker_worktrees"]["leases"][task["id"]], lease_before)
                    merge_head.unlink()

    def test_locked_review_refuses_external_hardlink_writer(self):
        guide = self.workspace / "AI_COLLABORATION_GUIDE.md"
        hardlink = self.root / "external-guide-link.md"
        os.link(guide, hardlink)
        code = (
            "import sys; "
            "f = open(sys.argv[1], 'ab'); "
            "print('ready', flush=True); "
            "sys.stdin.read()"
        )
        with subprocess.Popen(
            [sys.executable, "-c", code, str(hardlink)],
            cwd=str(self.root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as holder:
            try:
                self.assertEqual(holder.stdout.readline().strip(), "ready")
                self.assertTrue(self.module._worktree_has_live_process(self.workspace))
                self.refused("index_lock_in_use")
                self.assertEqual(self.lock.read_bytes(), b"")
                self.assertFalse((self.root / "archive").exists())
                self.assertNotEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
            finally:
                holder.communicate(timeout=5)
        ok, error, _ = self.prepare()
        self.assertTrue(ok, error)
        self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
        self.assertFalse(self.lock.exists())

    def test_review_prepare_rechecks_branch_and_dirt_after_materialization(self):
        self.lock.unlink()
        self.git("read-tree", "HEAD")
        real_materialize = self.module.materialize_worker_context_files
        prior_lease = dict(self.leases[self.task["id"]])

        def switch_during_materialize(*args, **kwargs):
            result = real_materialize(*args, **kwargs)
            self.git("switch", "-qc", "task/UNRELATED")
            return result

        with mock.patch.object(
            self.module, "materialize_worker_context_files", side_effect=switch_during_materialize
        ):
            ok, error, _ = self.prepare()
        self.assertFalse(ok, error)
        self.assertEqual(self.leases[self.task["id"]], prior_lease)
        self.git("switch", "-q", self.task["delivery_binding"]["head_branch"])
        self.git("branch", "-D", "task/UNRELATED")

        extra = self.workspace / "unexpected_post_mat.py"

        def dirty_during_materialize(*args, **kwargs):
            result = real_materialize(*args, **kwargs)
            extra.write_text("# injected dirt\n", encoding="utf-8")
            return result

        with mock.patch.object(
            self.module, "materialize_worker_context_files", side_effect=dirty_during_materialize
        ):
            ok, error, _ = self.prepare()
        self.assertFalse(ok, error)
        self.assertEqual(self.leases[self.task["id"]], prior_lease)
        extra.unlink()

        ok, error, _ = self.prepare()
        self.assertTrue(ok, error)
        self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)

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

    def test_stale_zero_index_lock_recovers_clean_review_worktree(self):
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

    def test_stale_zero_index_lock_refuses_unexpired_backdated_future_and_invalid_age(self):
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

    def test_stale_zero_index_lock_refuses_nonempty_unsafe_writers_and_git_ops(self):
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

    def test_stale_zero_index_lock_refuses_non_clean_and_owner_dispatches(self):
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

    def test_stale_zero_index_lock_refuses_late_replacement_and_races(self):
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

                def inject_check(*args):
                    nonlocal replaced_ino
                    calls["check"] += 1
                    leases = real_check(*args)
                    if calls["check"] == 2:
                        if change == "replace_lock_inode":
                            repl = self.root / "lock-repl"
                            repl.write_bytes(b"")
                            repl.replace(self.lock)
                            replaced_ino = self.lock.lstat().st_ino
                        elif change == "write_lock_nonempty":
                            self.lock.write_bytes(b"late writer")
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

    def test_stale_zero_index_lock_preserves_live_and_closed_replacement_at_release(self):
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

    def test_stale_zero_index_lock_revalidates_clean_state_across_second_user_scan(self):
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

                def mutate_on_second_scan(*args):
                    calls["check"] += 1
                    if calls["check"] == 2:
                        if mutation == "edit_source":
                            self.source.write_bytes(b"dirty edit on second scan\n")
                        elif mutation == "untracked_file":
                            untracked.write_bytes(b"# late untracked\n")
                        elif mutation == "mode_change_filemode_false":
                            self.source.chmod(0o755)
                    return real_check(*args)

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

    def test_stale_zero_index_lock_refuses_external_git_dir_work_tree_and_head_lock(self):
        other_repo = self.root / "unrelated-repo"
        other_repo.mkdir()
        self.fixture._git(other_repo, "init", "-b", "main")
        (other_repo / "file.txt").write_text("unrelated\n", encoding="utf-8")
        self.fixture._git(other_repo, "add", "file.txt")
        self.fixture._git(
            other_repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "-m", "unrelated initial",
        )
        other_head = self.fixture._git(other_repo, "rev-parse", "HEAD")
        gitdir = self.index.parent
        rel_gitdir = os.path.relpath(gitdir, self.repo)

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
            ("git_dir_separate_arg", ["git", "--git-dir", str(gitdir), "update-ref", "--stdin"], "/", None),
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

        with self.subTest("unrelated_repo_control"):
            initial_lease = dict(self.leases[self.task["id"]])
            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 4560)
            try:
                with self._git_update_ref_tx(
                    ["git", f"--git-dir={other_repo / '.git'}", f"--work-tree={other_repo}", "update-ref", "--stdin"],
                    cwd="/", verify_head=other_head, prepare=True,
                ):
                    self.assertTrue((other_repo / ".git" / "HEAD.lock").exists())
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                        ok, error, request = self.prepare()
                    self.assertTrue(ok, error)
                    self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                    self.assertFalse(self.lock.exists())
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
                    self.assertTrue((other_repo / ".git" / "HEAD.lock").exists())
            finally:
                self.leases[self.task["id"]] = dict(initial_lease)

        with self.subTest("unrelated_repo_m_note_preserves_f_wrlck"):
            initial_lease = dict(self.leases[self.task["id"]])
            for note_label, note_bytes in (
                ("plain_note", b"unrelated note\n"),
                ("gitdir_prefixed_note", f"gitdir: {gitdir}\n".encode()),
            ):
                with self.subTest(note_label):
                    note = other_repo / "note"
                    note.write_bytes(note_bytes)
                    # unrelated_repo_control just touched other_repo/.git (HEAD.lock)
                    # and writing note just touched other_repo; wait past the
                    # SC_CLK_TCK start-floor margin so both stably predate git.
                    time.sleep(0.03)
                    fd = os.open(note, os.O_RDONLY)
                    try:
                        fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
                        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)
                        self.assertEqual(fcntl.fcntl(fd, fcntl.F_GETLEASE), fcntl.F_WRLCK)
                        info = self._setup_clean_zero_lock()
                        aged = self._aged_time_ns(info, 4560)
                        with self._git_update_ref_tx(
                            ["git", "update-ref", "--stdin", "-m", "note"], cwd=other_repo,
                        ):
                            with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                                ok, error, request = self.prepare()
                            self.assertTrue(ok, error)
                            self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                            self.assertFalse(self.lock.exists())
                            self.assertEqual(self.index.read_bytes(), self.original)
                            self.assertEqual(
                                fcntl.fcntl(fd, fcntl.F_GETLEASE), fcntl.F_WRLCK,
                                "unrelated -m note F_WRLCK lease must survive scan",
                            )
                    finally:
                        os.close(fd)
                        note.unlink(missing_ok=True)
                        self.leases[self.task["id"]] = dict(initial_lease)

        # Symlink+.. forms (sharing other_repo).
        current = self.root / "current"
        other_link = self.root / "other_link"
        current.symlink_to(gitdir)
        other_link.symlink_to(other_repo / ".git")
        try:
            p = f"current/../{gitdir.name}"
            resolved = self.fixture._git(self.root, f"--git-dir={p}", "rev-parse", "--absolute-git-dir")
            self.assertTrue(os.path.samefile(resolved, gitdir))
            for label, cmd, env in (
                ("symlink_dotdot_git_dir_eq", ["git", f"--git-dir={p}", "update-ref", "--stdin"], None),
                (
                    "symlink_dotdot_git_dir_env",
                    ["git", "update-ref", "--stdin"],
                    dict(os.environ, GIT_DIR=p),
                ),
                (
                    "symlink_dotdot_cumulative_C",
                    ["git", "-C", "current", "-C", f"../{gitdir.name}", "update-ref", "--stdin"],
                    None,
                ),
                (
                    "symlink_dotdot_C_plus_env",
                    ["git", "-C", "current", "update-ref", "--stdin"],
                    dict(os.environ, GIT_DIR=f"../{gitdir.name}"),
                ),
                (
                    "symlink_dotdot_C_plus_git_dir_eq",
                    ["git", "-C", "current", f"--git-dir=../{gitdir.name}", "update-ref", "--stdin"],
                    None,
                ),
            ):
                with self.subTest(label):
                    info = self._setup_clean_zero_lock()
                    aged = self._aged_time_ns(info, 4560)
                    prior_lease = dict(self.leases[self.task["id"]])
                    with self._git_update_ref_tx(cmd, cwd=self.root, env=env):
                        self.assertFalse((gitdir / "HEAD.lock").exists())
                        with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                            ok, error, request = self.prepare()
                        self.assertFalse(ok, error)
                        self.assertIn("index_lock_in_use", error)
                        self.assertNotIn("workspace_path", request.metadata)
                        self.assertEqual(self.leases[self.task["id"]], prior_lease)
                        self.assertTrue(self.lock.exists())
                        self.assertEqual(self.lock.lstat().st_ino, info.st_ino)
                        self.assertEqual(self.lock.read_bytes(), b"")
                        self.assertEqual(self.index.read_bytes(), self.original)

            with self.subTest("unrelated_symlink_dotdot_control"):
                initial_lease = dict(self.leases[self.task["id"]])
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                other_p = "other_link/../.git"
                other_resolved = self.fixture._git(
                    self.root, f"--git-dir={other_p}", "rev-parse", "--absolute-git-dir",
                )
                self.assertTrue(os.path.samefile(other_resolved, other_repo / ".git"))
                try:
                    with self._git_update_ref_tx(
                        ["git", f"--git-dir={other_p}", "update-ref", "--stdin"],
                        cwd=self.root,
                    ):
                        with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                            ok, error, request = self.prepare()
                        self.assertTrue(ok, error)
                        self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                        self.assertFalse(self.lock.exists())
                        self.assertEqual(self.index.read_bytes(), self.original)
                        self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
                finally:
                    self.leases[self.task["id"]] = dict(initial_lease)
        finally:
            current.unlink(missing_ok=True)
            other_link.unlink(missing_ok=True)

        # Git pointer files (standard, leading-space, embedded-newline, symlink, -C, and cwd .git discovery).
        initial_lease = dict(self.leases[self.task["id"]])
        ptr_dir = self.root / "ptr-dir"
        ptr_dir.mkdir()
        pointer = ptr_dir / "gitptr"
        pointer.write_bytes((self.workspace / ".git").read_bytes())
        resolved_ptr = self.fixture._git("/", f"--git-dir={pointer}", "rev-parse", "--absolute-git-dir")
        self.assertTrue(os.path.samefile(resolved_ptr, gitdir))

        sym_ptr = self.root / "sym-gitptr"
        sym_ptr.symlink_to(pointer)

        ext_cwd = self.root / "ext-cwd"
        nested_cwd = ext_cwd / "sub" / "deep"
        nested_cwd.mkdir(parents=True)
        rel_to_gitdir = os.path.relpath(gitdir, ext_cwd)
        (ext_cwd / ".git").write_text(f"gitdir: {rel_to_gitdir}\n", encoding="utf-8")
        for check_dir in (ext_cwd, nested_cwd):
            resolved_cwd = self.fixture._git(check_dir, "rev-parse", "--absolute-git-dir")
            self.assertTrue(os.path.samefile(resolved_cwd, gitdir))

        other_ptr = ptr_dir / "other-gitptr"
        other_ptr.write_text(f"gitdir: {other_repo / '.git'}\n", encoding="utf-8")
        other_ext = self.root / "other-ext-cwd"
        other_ext.mkdir()
        (other_ext / ".git").write_text(
            f"gitdir: {os.path.relpath(other_repo / '.git', other_ext)}\n", encoding="utf-8",
        )

        # Raw-byte preserving pointer targets verified against Git 2.43.
        raw_ptr_dir = self.root / "raw-ptr-dir"
        raw_ptr_dir.mkdir()
        raw_ptr_cases = []
        for label, link_name, ptr_bytes in (
            ("leading_space", " admin", b"gitdir:  admin\n"),
            ("embedded_newline", "admin\ndir", b"gitdir: admin\ndir\n"),
            ("plain_admin", "admin", b"gitdir: admin\n"),
        ):
            (raw_ptr_dir / link_name).symlink_to(gitdir)
            raw_ptr = raw_ptr_dir / f"ptr-{label}"
            raw_ptr.write_bytes(ptr_bytes)
            resolved_raw = self.fixture._git("/", f"--git-dir={raw_ptr}", "rev-parse", "--absolute-git-dir")
            self.assertTrue(os.path.samefile(resolved_raw, gitdir), label)
            raw_cwd = self.root / f"raw-cwd-{label}"
            raw_cwd.mkdir()
            (raw_cwd / link_name).symlink_to(gitdir)
            (raw_cwd / ".git").write_bytes(ptr_bytes)
            resolved_raw_cwd = self.fixture._git(raw_cwd, "rev-parse", "--absolute-git-dir")
            self.assertTrue(os.path.samefile(resolved_raw_cwd, gitdir), label)
            raw_ptr_cases.extend((
                (f"git_dir_eq_raw_{label}", ["git", f"--git-dir={raw_ptr}", "update-ref", "--stdin"], "/", None),
                (
                    f"git_dir_env_raw_{label}",
                    ["git", "update-ref", "--stdin"],
                    "/",
                    dict(os.environ, GIT_DIR=str(raw_ptr)),
                ),
                (f"cwd_dotgit_raw_{label}", ["git", "update-ref", "--stdin"], raw_cwd, None),
            ))

        # Git pointer files > 8192 bytes (including 1 MiB boundary) and empty argv option values.
        ptr_8200_bytes = b"gitdir: " + os.fsencode(gitdir) + b"\n" * 8200
        ptr_8200 = ptr_dir / "gitptr-8200"
        ptr_8200.write_bytes(ptr_8200_bytes)
        self.assertTrue(os.path.samefile(
            self.fixture._git("/", f"--git-dir={ptr_8200}", "rev-parse", "--absolute-git-dir"),
            gitdir,
        ))

        ext_cwd_8200 = self.root / "ext-cwd-8200"
        nested_cwd_8200 = ext_cwd_8200 / "sub"
        nested_cwd_8200.mkdir(parents=True)
        (ext_cwd_8200 / ".git").write_bytes(ptr_8200_bytes)
        for check_dir in (ext_cwd_8200, nested_cwd_8200):
            self.assertTrue(os.path.samefile(
                self.fixture._git(check_dir, "rev-parse", "--absolute-git-dir"),
                gitdir,
            ))

        prefix_1mib = b"gitdir: " + os.fsencode(gitdir)
        ptr_1mib = ptr_dir / "gitptr-1mib"
        ptr_1mib.write_bytes(prefix_1mib + b"\n" * ((1 << 20) - len(prefix_1mib)))
        self.assertEqual(ptr_1mib.stat().st_size, 1 << 20)
        self.assertTrue(os.path.samefile(
            self.fixture._git("/", f"--git-dir={ptr_1mib}", "rev-parse", "--absolute-git-dir"),
            gitdir,
        ))

        other_ptr_8200_bytes = b"gitdir: " + os.fsencode(other_repo / ".git") + b"\n" * 8200
        other_ptr_8200 = ptr_dir / "other-gitptr-8200"
        other_ptr_8200.write_bytes(other_ptr_8200_bytes)
        other_ext_8200 = self.root / "other-ext-cwd-8200"
        other_ext_8200.mkdir()
        (other_ext_8200 / ".git").write_bytes(other_ptr_8200_bytes)

        for label, verify_cmd in (
            ("empty_dash_C_git_dir_eq", ["git", "-C", "", f"--git-dir={gitdir}", "rev-parse", "--absolute-git-dir"]),
            ("empty_dash_C_git_dir_sep", ["git", "-C", "", "--git-dir", str(gitdir), "rev-parse", "--absolute-git-dir"]),
            ("empty_namespace_git_dir_eq", ["git", "--namespace", "", f"--git-dir={gitdir}", "rev-parse", "--absolute-git-dir"]),
            ("empty_dash_C_ptr_8200", ["git", "-C", "", f"--git-dir={ptr_8200}", "rev-parse", "--absolute-git-dir"]),
        ):
            resolved_empty = self.fixture._git("/", *verify_cmd[1:])
            self.assertTrue(os.path.samefile(resolved_empty, gitdir), label)

        refusal_cases = (
            ("git_dir_eq_external_pointer", ["git", f"--git-dir={pointer}", "update-ref", "--stdin"], "/", None),
            ("git_dir_sep_external_pointer", ["git", "--git-dir", str(pointer), "update-ref", "--stdin"], "/", None),
            (
                "git_dir_env_external_pointer",
                ["git", "update-ref", "--stdin"],
                "/",
                dict(os.environ, GIT_DIR=str(pointer)),
            ),
            ("git_dir_symlink_to_pointer", ["git", f"--git-dir={sym_ptr}", "update-ref", "--stdin"], "/", None),
            (
                "git_dir_rel_before_C_pointer",
                ["git", f"--git-dir={pointer.name}", "-C", str(ptr_dir), "update-ref", "--stdin"],
                "/",
                None,
            ),
            ("external_cwd_relative_dotgit_discovery", ["git", "update-ref", "--stdin"], ext_cwd, None),
            ("external_cwd_nested_relative_dotgit_discovery", ["git", "update-ref", "--stdin"], nested_cwd, None),
            (
                "dash_C_external_nested_relative_dotgit_discovery",
                ["git", "-C", str(nested_cwd), "update-ref", "--stdin"],
                "/",
                None,
            ),
            ("empty_dash_C_git_dir_eq", ["git", "-C", "", f"--git-dir={gitdir}", "update-ref", "--stdin"], "/", None),
            ("empty_dash_C_git_dir_sep", ["git", "-C", "", "--git-dir", str(gitdir), "update-ref", "--stdin"], "/", None),
            ("empty_namespace_git_dir_eq", ["git", "--namespace", "", f"--git-dir={gitdir}", "update-ref", "--stdin"], "/", None),
            ("empty_dash_C_ptr_8200", ["git", "-C", "", f"--git-dir={ptr_8200}", "update-ref", "--stdin"], "/", None),
            ("ptr_8200_git_dir_eq", ["git", f"--git-dir={ptr_8200}", "update-ref", "--stdin"], "/", None),
            (
                "ptr_8200_git_dir_env",
                ["git", "update-ref", "--stdin"],
                "/",
                dict(os.environ, GIT_DIR=str(ptr_8200)),
            ),
            ("ptr_8200_cwd_dotgit", ["git", "update-ref", "--stdin"], ext_cwd_8200, None),
            ("ptr_8200_nested_cwd_dotgit", ["git", "update-ref", "--stdin"], nested_cwd_8200, None),
            ("ptr_1mib_git_dir_eq", ["git", f"--git-dir={ptr_1mib}", "update-ref", "--stdin"], "/", None),
            *raw_ptr_cases,
        )
        for label, cmd, cwd, env in refusal_cases:
            with self.subTest(label):
                info = self._setup_clean_zero_lock()
                orig_lock_ino = info.st_ino
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                with self._git_update_ref_tx(cmd, cwd=cwd, env=env):
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                        ok, error, request = self.prepare()
                    self.assertFalse(ok, error)
                    self.assertIn("index_lock_in_use", error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertEqual(self.leases[self.task["id"]], prior_lease)
                    self.assertTrue(self.lock.exists())
                    self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                    self.assertEqual(self.lock.read_bytes(), b"")
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(list(gitdir.glob("stale-lock-*")), [])

        for label, cmd, cwd in (
            ("unresolved_ptr_8200_git_dir_eq_fails_closed", ["git", f"--git-dir={ptr_8200}", "update-ref", "--stdin"], "/"),
            ("unresolved_ptr_8200_cwd_dotgit_fails_closed", ["git", "update-ref", "--stdin"], ext_cwd_8200),
        ):
            with self.subTest(label):
                info = self._setup_clean_zero_lock()
                orig_lock_ino = info.st_ino
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                with self._git_update_ref_tx(cmd, cwd=cwd):
                    with mock.patch.object(self.module, "_GITFILE_MAX_BYTES", 4096), \
                            mock.patch.object(self.module.time, "time_ns", return_value=aged):
                        ok, error, request = self.prepare()
                    self.assertFalse(ok, error)
                    self.assertIn("index_lock_process_view_unknown", error)
                    self.assertNotIn("workspace_path", request.metadata)
                    self.assertEqual(self.leases[self.task["id"]], prior_lease)
                    self.assertTrue(self.lock.exists())
                    self.assertEqual(self.lock.lstat().st_ino, orig_lock_ino)
                    self.assertEqual(self.lock.read_bytes(), b"")
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(list(gitdir.glob("stale-lock-*")), [])

        with self.subTest("gitfile_and_discovery_bounds_fail_closed_helpers"):
            over_1mib_gitfile = ptr_dir / "gitptr-over-1mib"
            over_1mib_gitfile.write_bytes(prefix_1mib + b"\n" * ((1 << 20) + 1 - len(prefix_1mib)))
            with self.assertRaises(self.module._UnresolvedGitCandidateError):
                self.module._resolve_gitfile_targets(str(over_1mib_gitfile))
            large_non_gitfile = ptr_dir / "large-non-gitfile"
            large_non_gitfile.write_bytes(b"not a git pointer\n" + b"X" * (1 << 20))
            self.assertEqual(self.module._resolve_gitfile_targets(str(large_non_gitfile)), ())
            deep_empty = self.root / "deep-empty" / "a" / "b"
            deep_empty.mkdir(parents=True)
            with mock.patch.object(self.module, "_GIT_DISCOVERY_MAX_DEPTH", 1):
                with self.assertRaises(self.module._UnresolvedGitCandidateError):
                    self.module._discover_git_dotgit_targets(str(deep_empty))

        control_cases = (
            ("unrelated_pointer_git_dir_eq_control", ["git", f"--git-dir={other_ptr}", "update-ref", "--stdin"], "/", None),
            (
                "unrelated_pointer_git_dir_env_control",
                ["git", "update-ref", "--stdin"],
                "/",
                dict(os.environ, GIT_DIR=str(other_ptr)),
            ),
            ("unrelated_external_cwd_dotgit_control", ["git", "update-ref", "--stdin"], other_ext, None),
            (
                "unrelated_empty_dash_C_git_dir_eq_control",
                ["git", "-C", "", f"--git-dir={other_repo / '.git'}", "update-ref", "--stdin"],
                "/",
                None,
            ),
            ("unrelated_ptr_8200_git_dir_eq_control", ["git", f"--git-dir={other_ptr_8200}", "update-ref", "--stdin"], "/", None),
            (
                "unrelated_ptr_8200_git_dir_env_control",
                ["git", "update-ref", "--stdin"],
                "/",
                dict(os.environ, GIT_DIR=str(other_ptr_8200)),
            ),
            ("unrelated_ptr_8200_cwd_dotgit_control", ["git", "update-ref", "--stdin"], other_ext_8200, None),
        )
        for label, cmd, cwd, env in control_cases:
            with self.subTest(label):
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                try:
                    with self._git_update_ref_tx(cmd, cwd=cwd, env=env):
                        with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                            ok, error, request = self.prepare()
                        self.assertTrue(ok, error)
                        self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                        self.assertFalse(self.lock.exists())
                        self.assertEqual(self.index.read_bytes(), self.original)
                        self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
                finally:
                    self.leases[self.task["id"]] = dict(initial_lease)

        with self.subTest("fifo_dotgit_nonblocking_control"):
            fifo_dir = self.root / "fifo-dotgit-dir"
            fifo_dir.mkdir()
            os.mkfifo(fifo_dir / ".git")
            self.assertEqual(
                self.module._discover_git_dotgit_targets(str(fifo_dir)),
                (str(fifo_dir / ".git"),),
            )
            proc = subprocess.Popen(
                ["sh", "-c", "printf 'ready\\n'; read line"],
                cwd=fifo_dir,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertEqual(proc.stdout.readline().strip(), "ready")
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                    ok, error, request = self.prepare()
                self.assertTrue(ok, error)
                self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                self.assertFalse(self.lock.exists())
                self.assertEqual(self.index.read_bytes(), self.original)
                self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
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

        # Converged Git identity, literal " (deleted)" suffix, unlinked targets,
        # and speculative -C base controls (PR #9602 @c97103e928af review).
        def assert_refused_clean(expected_err, orig_lock_ino, prior_lease):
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

        def assert_recovered_clean():
            with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                ok, error, request = self.prepare()
            self.assertTrue(ok, error)
            self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
            self.assertFalse(self.lock.exists())
            self.assertEqual(self.index.read_bytes(), self.original)
            self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)

        real_git = Path(os.path.realpath(shutil.which("git")))
        git_alias = self.root / "git.real"
        git_alias.symlink_to(real_git)

        deleted_link_dir = self.root / "deleted-suffix-dir"
        deleted_link_dir.mkdir()
        admin_deleted_link = deleted_link_dir / "admin (deleted)"
        admin_deleted_link.symlink_to(gitdir)
        other_deleted_link = deleted_link_dir / "other (deleted)"
        other_deleted_link.symlink_to(other_repo / ".git")

        work_deleted_cwd = self.root / "work (deleted)"
        work_deleted_cwd.mkdir()
        (work_deleted_cwd / ".git").write_bytes((self.workspace / ".git").read_bytes())
        other_deleted_cwd = self.root / "other-work (deleted)"
        other_deleted_cwd.mkdir()
        (other_deleted_cwd / ".git").write_text(f"gitdir: {other_repo / '.git'}\n", encoding="utf-8")

        for label, cmd, cwd, env in (
            ("git_real_symlink_git_dir_ptr", [str(git_alias), f"--git-dir={pointer}", "update-ref", "--stdin"], "/", None),
            ("git_real_symlink_cwd_dotgit", [str(git_alias), "update-ref", "--stdin"], ext_cwd, None),
            ("literal_deleted_suffix_git_dir_symlink", ["git", f"--git-dir={admin_deleted_link}", "update-ref", "--stdin"], "/", None),
            ("literal_deleted_suffix_cwd_dotgit", ["git", "update-ref", "--stdin"], work_deleted_cwd, None),
        ):
            with self.subTest(label):
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                with self._git_update_ref_tx(cmd, cwd=cwd, env=env):
                    assert_refused_clean("index_lock_in_use", info.st_ino, prior_lease)

        spec_root = self.root / "spec-root"
        spec_sub = spec_root / "sub"
        spec_sub.mkdir(parents=True)
        (spec_sub / "other-ptr").write_text(f"gitdir: {other_repo / '.git'}\n", encoding="utf-8")
        (spec_sub / ".git").write_text(f"gitdir: {other_repo / '.git'}\n", encoding="utf-8")
        self.assertFalse((spec_sub / "sub").exists())

        for label, cmd, cwd, env in (
            ("unrelated_git_real_symlink_ptr_control", [str(git_alias), f"--git-dir={other_ptr}", "update-ref", "--stdin"], "/", None),
            ("unrelated_git_real_symlink_cwd_control", [str(git_alias), "update-ref", "--stdin"], other_ext, None),
            ("unrelated_literal_deleted_symlink_control", ["git", f"--git-dir={other_deleted_link}", "update-ref", "--stdin"], "/", None),
            ("unrelated_literal_deleted_cwd_control", ["git", "update-ref", "--stdin"], other_deleted_cwd, None),
            ("speculative_C_relative_git_dir_control", ["git", "-C", "sub", "--git-dir=other-ptr", "update-ref", "--stdin"], spec_root, None),
            ("speculative_C_dotgit_discovery_control", ["git", "-C", "sub", "update-ref", "--stdin"], spec_root, None),
        ):
            with self.subTest(label):
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                try:
                    with self._git_update_ref_tx(cmd, cwd=cwd, env=env):
                        assert_recovered_clean()
                finally:
                    self.leases[self.task["id"]] = dict(initial_lease)

        for label, mode in (
            ("unlinked_git_dir_ptr", "git_dir"),
            ("unlinked_git_dir_env_ptr", "git_dir_env"),
            ("unlinked_cwd_dotgit_ptr", "cwd_dotgit"),
        ):
            with self.subTest(label):
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                if mode == "cwd_dotgit":
                    eph_cwd = self.root / f"eph-cwd-{mode}"
                    eph_cwd.mkdir()
                    eph_ptr = eph_cwd / ".git"
                    cmd, cwd, env = ["git", "update-ref", "--stdin"], eph_cwd, None
                elif mode == "git_dir":
                    eph_ptr = self.root / f"eph-{mode}.ptr"
                    cmd, cwd, env = ["git", f"--git-dir={eph_ptr}", "update-ref", "--stdin"], "/", None
                else:
                    eph_ptr = self.root / f"eph-{mode}.ptr"
                    cmd, cwd, env = ["git", "update-ref", "--stdin"], "/", dict(os.environ, GIT_DIR=str(eph_ptr))
                eph_ptr.write_bytes((self.workspace / ".git").read_bytes())
                with self._git_update_ref_tx(cmd, cwd=cwd, env=env) as proc:
                    eph_ptr.unlink()
                    self.assertFalse(eph_ptr.exists())
                    assert_refused_clean("index_lock_process_view_unknown", info.st_ino, prior_lease)
                    proc.stdin.write(f"verify HEAD {self.head}\nprepare\n")
                    proc.stdin.flush()
                    self.assertEqual(proc.stdout.readline().strip(), "prepare: ok")
                    self.assertTrue((gitdir / "HEAD.lock").exists())
                self.assertFalse((gitdir / "HEAD.lock").exists())

        with self.subTest("unlinked_work_tree_symlink_fails_closed"):
            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 4560)
            prior_lease = dict(self.leases[self.task["id"]])
            sym_wt = self.root / "eph-sym-wt"
            sym_wt.symlink_to(other_repo)
            with self._git_update_ref_tx(
                ["git", f"--git-dir={other_repo / '.git'}", f"--work-tree={sym_wt}", "update-ref", "--stdin"],
                cwd="/",
            ):
                sym_wt.unlink()
                assert_refused_clean("index_lock_process_view_unknown", info.st_ino, prior_lease)

        # Stable unrelated-Git evidence regressions (PR #9602 @c1ac041082 review):
        # parent fallback, speculative second -C masking missing ptr/dotgit,
        # and post-start retargeting/replacement of gitfile/symlink/dir selectors.
        outside_repo = self.root / "outside-stable"
        outside_clean_sub = outside_repo / "clean-sub"
        outside_clean_sub.mkdir(parents=True)
        self.fixture._git(outside_repo, "init", "-q", "-b", "main")
        outside_gitdir = outside_repo / ".git"
        outside_ptr_bytes = f"gitdir: {outside_gitdir}\n".encode("utf-8")
        target_ptr_bytes = (self.workspace / ".git").read_bytes()

        def assert_live_target_prepare(proc):
            proc.stdin.write(f"verify HEAD {self.head}\nprepare\n")
            proc.stdin.flush()
            self.assertEqual(proc.stdout.readline().strip(), "prepare: ok")
            self.assertTrue((gitdir / "HEAD.lock").exists())

        with self.subTest("parent_fallback_unlinked_sub_dotgit"):
            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 4560)
            prior_lease = dict(self.leases[self.task["id"]])
            sub = outside_repo / "sub-fallback"
            sub.mkdir()
            (sub / ".git").write_bytes(target_ptr_bytes)
            with self._git_update_ref_tx(["git", "update-ref", "--stdin"], cwd=sub) as proc:
                (sub / ".git").unlink()
                assert_refused_clean("index_lock_process_view_unknown", info.st_ino, prior_lease)
                assert_live_target_prepare(proc)
            self.assertFalse((gitdir / "HEAD.lock").exists())

        with self.subTest("speculative_second_C_masks_unlinked_git_dir_ptr"):
            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 4560)
            prior_lease = dict(self.leases[self.task["id"]])
            spec_outer = self.root / "spec-mask-ptr"
            spec_inner = spec_outer / "sub"
            spec_double = spec_inner / "sub"
            spec_double.mkdir(parents=True)
            (spec_inner / "ptr").write_bytes(target_ptr_bytes)
            (spec_double / "ptr").write_bytes(outside_ptr_bytes)
            with self._git_update_ref_tx(
                ["git", "-C", "sub", "--git-dir=ptr", "update-ref", "--stdin"],
                cwd=spec_outer,
            ) as proc:
                (spec_inner / "ptr").unlink()
                assert_refused_clean("index_lock_process_view_unknown", info.st_ino, prior_lease)
                assert_live_target_prepare(proc)
            self.assertFalse((gitdir / "HEAD.lock").exists())

        with self.subTest("speculative_second_C_masks_unlinked_dotgit_discovery"):
            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 4560)
            prior_lease = dict(self.leases[self.task["id"]])
            spec_outer = self.root / "spec-mask-dotgit"
            spec_inner = spec_outer / "sub"
            spec_double = spec_inner / "sub"
            spec_double.mkdir(parents=True)
            (spec_inner / ".git").write_bytes(target_ptr_bytes)
            (spec_double / ".git").write_bytes(outside_ptr_bytes)
            with self._git_update_ref_tx(
                ["git", "-C", "sub", "update-ref", "--stdin"],
                cwd=spec_outer,
            ) as proc:
                (spec_inner / ".git").unlink()
                assert_refused_clean("index_lock_process_view_unknown", info.st_ino, prior_lease)
                assert_live_target_prepare(proc)
            self.assertFalse((gitdir / "HEAD.lock").exists())

        retarget_modes = (
            "retargeted_git_dir_ptr_inplace",
            "retargeted_git_dir_ptr_atomic_replace",
            "retargeted_git_dir_env_ptr",
            "retargeted_cwd_dotgit_ptr",
            "retargeted_git_dir_symlink",
            "retargeted_git_dir_ptr_replaced_with_dir",
        )
        for mode in retarget_modes:
            with self.subTest(mode):
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                retarget_dir = self.root / f"rt-{mode}"
                retarget_dir.mkdir()
                if mode == "retargeted_cwd_dotgit_ptr":
                    ptr = retarget_dir / ".git"
                    ptr.write_bytes(target_ptr_bytes)
                    cmd, cwd, env = ["git", "update-ref", "--stdin"], retarget_dir, None
                elif mode == "retargeted_git_dir_env_ptr":
                    ptr = retarget_dir / "ptr"
                    ptr.write_bytes(target_ptr_bytes)
                    cmd, cwd, env = ["git", "update-ref", "--stdin"], "/", dict(os.environ, GIT_DIR=str(ptr))
                elif mode == "retargeted_git_dir_symlink":
                    real_ptr = retarget_dir / "real-ptr"
                    real_ptr.write_bytes(target_ptr_bytes)
                    ptr = retarget_dir / "sym-ptr"
                    ptr.symlink_to(real_ptr)
                    cmd, cwd, env = ["git", f"--git-dir={ptr}", "update-ref", "--stdin"], "/", None
                else:
                    ptr = retarget_dir / "ptr"
                    ptr.write_bytes(target_ptr_bytes)
                    cmd, cwd, env = ["git", f"--git-dir={ptr}", "update-ref", "--stdin"], "/", None
                dir_copy = None
                if mode == "retargeted_git_dir_ptr_replaced_with_dir":
                    dir_copy = retarget_dir / "gitdir-copy"
                    shutil.copytree(outside_gitdir, dir_copy)
                with self._git_update_ref_tx(cmd, cwd=cwd, env=env) as proc:
                    if mode == "retargeted_git_dir_ptr_atomic_replace":
                        repl = retarget_dir / "repl-ptr"
                        repl.write_bytes(outside_ptr_bytes)
                        os.replace(repl, ptr)
                    elif mode == "retargeted_git_dir_symlink":
                        tmp_sym = retarget_dir / "tmp-sym"
                        tmp_sym.symlink_to(outside_gitdir)
                        os.replace(tmp_sym, ptr)
                    elif mode == "retargeted_git_dir_ptr_replaced_with_dir":
                        ptr.unlink()
                        os.rename(dir_copy, ptr)
                    else:
                        ptr.write_bytes(outside_ptr_bytes)
                    assert_refused_clean("index_lock_process_view_unknown", info.st_ino, prior_lease)
                    assert_live_target_prepare(proc)
                self.assertFalse((gitdir / "HEAD.lock").exists())

        with self.subTest("unrelated_parent_subdir_dotgit_control"):
            # Ensure outside_repo and clean-sub stably predate git's SC_CLK_TCK start floor.
            time.sleep(0.03)
            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 4560)
            try:
                with self._git_update_ref_tx(["git", "update-ref", "--stdin"], cwd=outside_clean_sub):
                    assert_recovered_clean()
            finally:
                self.leases[self.task["id"]] = dict(initial_lease)

        # P1 regressions (PR #9602 @d50ff267): relative gitfile targets resolved
        # from the logical directory must stay separate from realpath-dirname
        # speculative candidates across --git-dir, GIT_DIR, and cwd discovery.
        unrelated_u = self.root / "unrelated-u"
        unrelated_u.mkdir()
        self.fixture._git(unrelated_u, "init", "-q", "-b", "main")
        unrelated_u_gitdir = unrelated_u / ".git"

        p1_explicit_cases = (
            ("git_dir", "unlink", "index_lock_process_view_unknown"),
            ("git_dir", "repoint", "index_lock_process_view_unknown"),
            ("git_dir", "intact", "index_lock_in_use"),
            ("git_dir", "unrelated", None),
            ("git_dir_env", "unlink", "index_lock_process_view_unknown"),
            ("git_dir_env", "repoint", "index_lock_process_view_unknown"),
            ("git_dir_env", "unrelated", None),
        )
        for idx, (mode, action, expected_err) in enumerate(p1_explicit_cases):
            with self.subTest(f"p1_symlink_gitfile_{mode}_{action}"):
                repo_o = self.root / f"p1-o-{idx}"
                sub = repo_o / "sub"
                sub.mkdir(parents=True)
                self.fixture._git(repo_o, "init", "-q", "-b", "main")
                (repo_o / "gitfile").write_text("gitdir: .git\n", encoding="utf-8")
                ptr = sub / "ptr"
                ptr.symlink_to(repo_o / "gitfile")
                sub_dotgit = sub / ".git"
                sub_dotgit.symlink_to(unrelated_u_gitdir if action == "unrelated" else gitdir)
                time.sleep(0.05)
                cmd = (
                    ["git", f"--git-dir={ptr}", "update-ref", "--stdin"]
                    if mode == "git_dir"
                    else ["git", "update-ref", "--stdin"]
                )
                env = None if mode == "git_dir" else dict(os.environ, GIT_DIR=str(ptr))
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                try:
                    with self._git_update_ref_tx(cmd, cwd="/", env=env) as proc:
                        if action == "unlink":
                            sub_dotgit.unlink()
                        elif action == "repoint":
                            tmp_sym = sub / "tmp-dotgit"
                            tmp_sym.symlink_to(repo_o / ".git")
                            os.replace(tmp_sym, sub_dotgit)
                        if expected_err is not None:
                            assert_refused_clean(expected_err, info.st_ino, prior_lease)
                            assert_live_target_prepare(proc)
                        else:
                            assert_recovered_clean()
                finally:
                    self.leases[self.task["id"]] = dict(initial_lease)
                self.assertFalse((gitdir / "HEAD.lock").exists())

        p1_cwd_cases = (
            ("unlink", "index_lock_process_view_unknown"),
            ("repoint", "index_lock_process_view_unknown"),
            ("intact", "index_lock_in_use"),
            ("unrelated", None),
        )
        for idx, (action, expected_err) in enumerate(p1_cwd_cases):
            with self.subTest(f"p1_symlink_gitfile_cwd_{action}"):
                repo_o2 = self.root / f"p1-o2-{idx}"
                sub2 = repo_o2 / "sub"
                sub2.mkdir(parents=True)
                self.fixture._git(repo_o2, "init", "-q", "-b", "main")
                (repo_o2 / "gitfile").write_text("gitdir: link\n", encoding="utf-8")
                (repo_o2 / "link").symlink_to(repo_o2 / ".git")
                (sub2 / ".git").symlink_to(repo_o2 / "gitfile")
                sub2_link = sub2 / "link"
                sub2_link.symlink_to(unrelated_u_gitdir if action == "unrelated" else gitdir)
                time.sleep(0.05)
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                prior_lease = dict(self.leases[self.task["id"]])
                try:
                    with self._git_update_ref_tx(["git", "update-ref", "--stdin"], cwd=sub2) as proc:
                        if action == "unlink":
                            sub2_link.unlink()
                        elif action == "repoint":
                            tmp_link = sub2 / "tmp-link"
                            tmp_link.symlink_to(repo_o2 / ".git")
                            os.replace(tmp_link, sub2_link)
                        if expected_err is not None:
                            assert_refused_clean(expected_err, info.st_ino, prior_lease)
                            assert_live_target_prepare(proc)
                        else:
                            assert_recovered_clean()
                finally:
                    self.leases[self.task["id"]] = dict(initial_lease)
                self.assertFalse((gitdir / "HEAD.lock").exists())

        # P2 regressions (PR #9602 @d50ff267): verified unrelated bare roots must
        # not block unlocked checkouts or recovery, while ambiguous bare+dotgit
        # roots and target gitdir cwds remain fail-closed.
        bare_repo = self.root / "unrelated-bare.git"
        self.fixture._git(self.root, "init", "--bare", "-q", "-b", "main", str(bare_repo))
        time.sleep(0.05)

        for label, bare_cwd in (
            ("bare_root", bare_repo),
            ("bare_refs_subdir", bare_repo / "refs"),
        ):
            with self.subTest(f"p2_unrelated_{label}_unlocked_and_recovery"):
                self.lock.unlink(missing_ok=True)
                try:
                    with self._git_update_ref_tx(["git", "update-ref", "--stdin"], cwd=bare_cwd):
                        self.assertFalse(self.module._worktree_has_live_process(self.workspace))
                        ok, error, request = self.prepare()
                        self.assertTrue(ok, error)
                        self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                        self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
                finally:
                    self.leases[self.task["id"]] = dict(initial_lease)

                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                try:
                    with self._git_update_ref_tx(["git", "update-ref", "--stdin"], cwd=bare_cwd):
                        self.assertFalse(self.module._worktree_has_live_process(self.workspace))
                        assert_recovered_clean()
                finally:
                    self.leases[self.task["id"]] = dict(initial_lease)

        with self.subTest("p2_ambiguous_bare_dotgit_unlinked_fails_closed"):
            ambig_bare = self.root / "ambig-bare.git"
            self.fixture._git(self.root, "init", "--bare", "-q", "-b", "main", str(ambig_bare))
            (ambig_bare / ".git").write_bytes(target_ptr_bytes)
            time.sleep(0.05)
            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 4560)
            prior_lease = dict(self.leases[self.task["id"]])
            with self._git_update_ref_tx(["git", "update-ref", "--stdin"], cwd=ambig_bare) as proc:
                (ambig_bare / ".git").unlink()
                self.assertTrue(self.module._worktree_has_live_process(self.workspace))
                assert_refused_clean("index_lock_process_view_unknown", info.st_ino, prior_lease)
                assert_live_target_prepare(proc)
            self.assertFalse((gitdir / "HEAD.lock").exists())

        with self.subTest("p2_target_gitdir_cwd_refused"):
            info = self._setup_clean_zero_lock()
            aged = self._aged_time_ns(info, 4560)
            prior_lease = dict(self.leases[self.task["id"]])
            with self._git_update_ref_tx(["git", "update-ref", "--stdin"], cwd=gitdir) as proc:
                self.assertTrue(self.module._worktree_has_live_process(self.workspace))
                assert_refused_clean("index_lock_in_use", info.st_ino, prior_lease)
                assert_live_target_prepare(proc)
            self.assertFalse((gitdir / "HEAD.lock").exists())

    def test_stale_zero_index_lock_refuses_live_git_started_during_private_index_status(self):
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

    def test_stale_zero_index_lock_preserves_lock_on_late_authority_or_worktree_mutation(self):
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

    @staticmethod
    def _fd_count() -> int:
        return len(list(Path("/proc/self/fd").iterdir()))

    def _info_exclude_path(self) -> Path:
        raw = Path(self.git("rev-parse", "--git-path", "info/exclude"))
        return raw if raw.is_absolute() else (self.workspace / raw)

    def _populate_bulk_ignored(self, count: int = 6500) -> Path:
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

    def test_stale_zero_index_lock_refuses_mid_walk_git_and_already_scanned_write_with_6500_ignored_files(self):
        bulk_dir = self._populate_bulk_ignored(6500)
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
                writers.append(subprocess.Popen(
                    [sys.executable, "-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(b'mid-walk write\\n')",
                     str(self.source)],
                    cwd="/",
                ))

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
                writers.append(subprocess.Popen(
                    [sys.executable, "-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(b'ignored-after\\n')",
                     str(ignored_root_file)],
                    cwd="/",
                ))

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

    def test_stale_zero_index_lock_tree_watch_release_mutation_hardlink_and_fail_closed(self):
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
                with self._git_ref_update_tx(other_ref, parent_sha, self.head):
                    self.assertTrue(other_lock.exists())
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
                with self._git_repo_update_ref_prepare(
                    [f"create refs/worktree/probe {self.head}"],
                ):
                    self.assertTrue(main_probe_lock.exists())
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                        ok, error, request = self.prepare()
                    self.assertTrue(ok, error)
                    self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                    self.assertFalse(self.lock.exists())
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
                    self.assertTrue(main_probe_lock.exists())
            finally:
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
                info = self._setup_clean_zero_lock()
                aged = self._aged_time_ns(info, 4560)
                with self._git_repo_update_ref_prepare(
                    [f"create worktrees/{sibling_gitdir.name}/refs/worktree/probe {self.head}"],
                ):
                    self.assertTrue(sibling_probe_lock.exists())
                    with mock.patch.object(self.module.time, "time_ns", return_value=aged):
                        ok, error, request = self.prepare()
                    self.assertTrue(ok, error)
                    self.assertEqual(request.metadata["workspace_path"], str(self.workspace))
                    self.assertFalse(self.lock.exists())
                    self.assertEqual(self.index.read_bytes(), self.original)
                    self.assertEqual(self.leases[self.task["id"]]["last_queue_event_id"], self.event)
                    self.assertTrue(sibling_probe_lock.exists())
            finally:
                self.leases[self.task["id"]] = dict(initial_lease)
                self.fixture._git(self.repo, "worktree", "remove", "--force", str(sibling_path))
                self.fixture._git(self.repo, "branch", "-D", "sibling-probe-branch")

    def test_stale_zero_index_lock_refuses_live_git_started_during_state_only_authorize(self):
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

    def test_stale_zero_index_lock_refuses_new_external_hardlink_created_after_private_status(self):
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

    def test_stale_zero_index_lock_post_rename_competing_lock_preserves_new_writer_and_cleans_hold(self):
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

    def test_stale_zero_index_lock_catches_activity_during_pinned_lstat_pass(self):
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

    def test_stale_zero_index_lock_12500_tracked_files_bounded_release_tail(self):
        import threading

        if os.path.lexists(self.lock):
            self.lock.unlink()
        self.git("read-tree", "HEAD")
        bulk_dir = self.workspace / "zzbulk"
        bulk_dir.mkdir(exist_ok=True)
        for i in range(12500):
            (bulk_dir / f"f{i:05d}").write_bytes(b"x")
        self.git("add", "zzbulk")
        self.git("commit", "-qm", "bulk 12500 tracked files")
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
                self.assertGreaterEqual(metrics["max_watches"], 12503)
                self.assertGreater(metrics["rename_ns"], metrics["pinned_done_ns"])
                self.assertGreater(metrics["unlink_ns"], metrics["rename_ns"])
                tail_ms = (metrics["unlink_ns"] - metrics["rename_ns"]) / 1e6
                self.assertLess(tail_ms, 50.0, f"release tail too slow: {tail_ms:.2f}ms")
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

    def test_stale_zero_index_lock_refuses_git_spawned_during_release_proc_scan(self):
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

class RecoveryWorktreeCleanRetryTests(unittest.TestCase):
    """Exercise archive revalidation through the real canonical handoff."""

    def setUp(self) -> None:
        # Reuse the established real-Git / TaskStore integration fixture. Its
        # external fetch and projection seams never reach live state or GitHub.
        import test_supervisor as integration

        self.integration = integration
        self.workspace_module = integration.worker_workspace
        self.fixture = integration.LostLeaseWorkspaceRecoveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        directory = tempfile.TemporaryDirectory(prefix="recovery clean retry ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo, _task, self.state, self.workspace = self.fixture._started_workspace(self.root)
        (self.workspace / ".orchestrator/supervisor.py").write_bytes(b"# uncommitted source\n")
        (self.workspace / "draft.txt").write_bytes(b"untracked draft\n")
        self.task, self.receipt_id, self.event_id = self.fixture._fence_and_reassign(self.state)
        request = self._rebuilt_request()
        with mock.patch.object(
            self.workspace_module, "_refresh_reused_worker_worktree",
            return_value=(False, "worktree_status_failed"),
        ):
            ok, error = self.fixture._prepare_replacement(self.state, request, self.event_id)
        self.assertFalse(ok, error)
        self.assertIn("worktree_status_failed", str(error))
        self.assertEqual(self.fixture._git(self.workspace, "status", "--porcelain"), "")
        self.receipt = self._canonical_receipt()
        self.binding = self.receipt["workspace"]
        self.archive = Path(self.binding["archive_path"])
        self.archive_paths = set((self.root / "archive").iterdir())
        self.recovery_refs = self.fixture._git(self.repo, "for-each-ref", "refs/pantheon/recovery/")

    def _canonical_receipt(self):
        status = self.integration.supervisor.load_status(self.fixture.config)
        return status[self.integration.supervisor.WORKER_RECOVERY_RECEIPTS_KEY][self.receipt_id]

    def _rebuilt_request(self):
        status = self.integration.supervisor.load_status(self.fixture.config)
        return self.fixture._replacement_request(status["tasks"][0], self.receipt_id, self.event_id)

    def _assert_same_history(self) -> None:
        self.assertEqual(self._canonical_receipt(), self.receipt)
        self.assertEqual(set((self.root / "archive").iterdir()), self.archive_paths)
        self.assertEqual(
            self.fixture._git(self.repo, "for-each-ref", "refs/pantheon/recovery/"),
            self.recovery_refs,
        )

    def test_authority_revoked_during_publication_keeps_the_sources(self) -> None:
        fixture = self.integration.LostLeaseWorkspaceRecoveryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        directory = tempfile.TemporaryDirectory(prefix="recovery revoked ")
        self.addCleanup(directory.cleanup)
        _, _, state, workspace = fixture._started_workspace(Path(directory.name))
        source = workspace / ".orchestrator/supervisor.py"
        source.write_bytes(b"# uncommitted source\n")
        (workspace / "draft.txt").write_bytes(b"untracked draft\n")
        task, receipt_id, event_id = fixture._fence_and_reassign(state)
        request = fixture._replacement_request(task, receipt_id, event_id)
        real = self.integration.supervisor.persist_worker_recovery_workspace
        published: list = []

        def publish(*args, **kwargs):
            published.append(real(*args, **kwargs))
            rival = fixture._worker()
            rival.update(run_id="run-rival", queue_event_id="evt-rival", status="running")
            rival["workspace_path"] = str(workspace)
            state["workers"]["run-rival"] = rival
            return published[-1]

        with mock.patch.object(
            self.integration.supervisor, "persist_worker_recovery_workspace", publish,
        ):
            ok, error = fixture._prepare_replacement(state, request, event_id)
        self.assertEqual(published, [True])
        self.assertFalse(ok, error)
        self.assertIn("recovery_authority_changed_after_publication", str(error))
        self.assertEqual(source.read_bytes(), b"# uncommitted source\n")
        self.assertEqual((workspace / "draft.txt").read_bytes(), b"untracked draft\n")

    def test_branch_switched_after_restore_keeps_the_untracked_source(self) -> None:
        fixture = self.integration.LostLeaseWorkspaceRecoveryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        directory = tempfile.TemporaryDirectory(prefix="recovery switched ")
        self.addCleanup(directory.cleanup)
        _, _, state, workspace = fixture._started_workspace(Path(directory.name))
        source = workspace / ".orchestrator/supervisor.py"
        source.write_bytes(b"# uncommitted source\n")
        (workspace / "draft.txt").write_bytes(b"untracked draft\n")
        task, receipt_id, event_id = fixture._fence_and_reassign(state)
        request = fixture._replacement_request(task, receipt_id, event_id)
        real, switched = self.workspace_module._card_authority, []

        def authority(*args):
            result = real(*args)
            if not switched and source.read_bytes() != b"# uncommitted source\n":
                switched.append(1)
                fixture._git(workspace, "switch", "-qc", "task/OTHER")
            return result

        with mock.patch.object(self.workspace_module, "_card_authority", authority):
            ok, error = fixture._prepare_replacement(state, request, event_id)
        self.assertTrue(switched)
        self.assertFalse(ok, error)
        self.assertIn("recovery_checkout_changed_before_removal", str(error))
        self.assertEqual((workspace / "draft.txt").read_bytes(), b"untracked draft\n")

    def test_clean_retry_revalidates_existing_archive_without_republication(self) -> None:
        request = self._rebuilt_request()
        with mock.patch.object(
            self.workspace_module, "_quarantine_recovery_worktree",
            wraps=self.workspace_module._quarantine_recovery_worktree,
        ) as quarantine:
            ok, error = self.fixture._prepare_replacement(self.state, request, self.event_id)
        self.assertTrue(ok, error)
        quarantine.assert_called_once()
        self.assertEqual(request.metadata["recovery_workspace"], self.binding)
        self._assert_same_history()

    def test_clean_retry_blocks_missing_or_corrupt_archive_before_materialization(self) -> None:
        for relative_path in ("diff.patch", "files/.orchestrator/supervisor.py"):
            for missing in (True, False):
                with self.subTest(relative_path=relative_path, missing=missing):
                    artifact = self.archive / relative_path
                    saved_bytes = artifact.read_bytes()
                    if missing:
                        artifact.unlink()
                    else:
                        artifact.write_bytes(b"corrupt recovery evidence\n")
                    try:
                        request = self._rebuilt_request()
                        with mock.patch.object(
                            self.workspace_module, "materialize_worker_context_files",
                        ) as materialize:
                            ok, error = self.fixture._prepare_replacement(self.state, request, self.event_id)
                        self.assertFalse(ok, error)
                        materialize.assert_not_called()
                        self.assertNotIn("workspace_path", request.metadata)
                        self.assertNotIn("recovery_workspace", request.metadata)
                        self.assertEqual(self.fixture._git(self.workspace, "status", "--porcelain"), "")
                        self._assert_same_history()
                    finally:
                        artifact.write_bytes(saved_bytes)

    def test_clean_retry_after_fast_forward_preserves_historical_archive_binding(self) -> None:
        source_path = ".orchestrator/supervisor.py"
        new_source = b"# committed dev advancement\n"
        (self.repo / source_path).write_bytes(new_source)
        self.fixture._git(self.repo, "add", source_path)
        self.fixture._git(self.repo, "commit", "-m", "advance dev")
        new_base = self.fixture._git(self.repo, "rev-parse", "HEAD")
        self.fixture._git(self.repo, "update-ref", "refs/remotes/origin/dev", new_base)
        first = self._rebuilt_request()
        ok, error = self.fixture._prepare_replacement(self.state, first, self.event_id)
        self.assertTrue(ok, error)
        self.assertEqual(self.fixture._git(self.workspace, "rev-parse", "HEAD"), new_base)
        self.assertNotEqual(new_base, self.binding["source_head"])

        retry = self._rebuilt_request()
        with mock.patch.object(
            self.workspace_module, "_quarantine_recovery_worktree",
            wraps=self.workspace_module._quarantine_recovery_worktree,
        ) as quarantine:
            ok, error = self.fixture._prepare_replacement(self.state, retry, self.event_id)
        self.assertTrue(ok, error)
        quarantine.assert_called_once()
        self.assertEqual(retry.metadata["recovery_workspace"], self.binding)
        self.assertEqual(self.fixture._git(self.workspace, "rev-parse", "HEAD"), new_base)
        self.assertEqual((self.workspace / source_path).read_bytes(), new_source)
        self._assert_same_history()

        # The legitimate source advancement must not turn off the archive
        # integrity barrier on another retry of the same receipt.
        (self.archive / "diff.patch").unlink()
        rejected = self._rebuilt_request()
        with mock.patch.object(self.workspace_module, "materialize_worker_context_files") as materialize:
            ok, error = self.fixture._prepare_replacement(self.state, rejected, self.event_id)
        self.assertFalse(ok, error)
        materialize.assert_not_called()
        self.assertEqual(self.fixture._git(self.workspace, "rev-parse", "HEAD"), new_base)
        self.assertEqual((self.workspace / source_path).read_bytes(), new_source)
        self._assert_same_history()


class CleanupFinalJudgmentTests(unittest.TestCase):
    """Cleanup removes only what the state at removal still allows."""

    def _cleanup_fixture(self, *, status: str = "done"):
        import test_supervisor as integration

        self.integration = integration
        fixture = integration.LostLeaseWorkspaceRecoveryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        directory = tempfile.TemporaryDirectory(prefix="cleanup judgment ")
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        _, task, state, workspace = fixture._started_workspace(root)
        fixture.config["worker_worktree_cleanup"] = {
            "enabled": True,
            "cleanup_inactive_leases": True,
            "archive_dirty_worktrees": True,
            "force_remove_archived_dirty": True,
            "archive_root": str(root / "archive"),
            "max_removals_per_tick": 25,
            "orphan_unmerged_max_age_days": 14,
        }
        task["status"] = status
        fixture._seed_status(fixture.config, task)
        return fixture, task, state, workspace

    @staticmethod
    def _after(hook, call, action):
        real, seen = getattr(worker_workspace, hook), []

        def wrapped(*args, **kwargs):
            result = real(*args, **kwargs)
            seen.append(1)
            if len(seen) == call:
                action()
            return result

        return mock.patch.object(worker_workspace, hook, wrapped), seen

    def _queued_event(self, task_id):
        return {"status": "queued", "intent": {"task_id": task_id}}

    def test_cleanup_judges_the_state_as_it_is_at_removal(self) -> None:
        for dirty, hook, calls in (
            (True, "_disposal_archive_matches", (1,)),
            (False, "_check_checkout_clean_state", (2, 3)),
        ):
            for change in ("queued", "replaced"):
                for call in calls:
                    with self.subTest(dirty=dirty, change=change, call=call):
                        fixture, task, state, workspace = self._cleanup_fixture()
                        if dirty:
                            (workspace / "draft.txt").write_text("draft\n", encoding="utf-8")

                        def apply(change=change):
                            leases = state["worker_worktrees"]["leases"]
                            if change == "queued":
                                state["queue"]["events"]["evt-new"] = self._queued_event(task["id"])
                            else:
                                state["worker_worktrees"]["leases"] = {
                                    task["id"]: dict(leases[task["id"]], branch="task/OTHER"),
                                }

                        patcher, seen = self._after(hook, call, apply)
                        with patcher:
                            worker_workspace.cleanup_inactive_worker_worktrees(fixture.config, state)
                        self.assertGreaterEqual(len(seen), call)
                        self.assertTrue(workspace.exists())
                        self.assertIn(task["id"], state["worker_worktrees"]["leases"])

    def test_delivery_arriving_during_the_last_checkout_look_keeps_the_tree(self) -> None:
        for change in ("queued", "worker"):
            with self.subTest(change):
                fixture, task, state, workspace = self._cleanup_fixture()
                (workspace / "draft.txt").write_text("draft\n", encoding="utf-8")

                def apply(change=change, state=state, task=task):
                    if change == "queued":
                        state["queue"]["events"]["evt-new"] = self._queued_event(task["id"])
                    else:
                        state["workers"]["run-new"] = {
                            "run_id": "run-new", "task_id": task["id"], "status": "running",
                        }

                patcher, seen = self._after("_check_checkout_clean_state", 4, apply)
                with patcher:
                    worker_workspace.cleanup_inactive_worker_worktrees(fixture.config, state)
                self.assertGreaterEqual(len(seen), 4)
                self.assertTrue((workspace / "draft.txt").exists())
                self.assertIn(task["id"], state["worker_worktrees"]["leases"])

    def test_missing_lease_rebound_during_the_judgement_is_kept(self) -> None:
        for rebound in (True, False):
            with self.subTest(rebound=rebound):
                # A finished card, so only the rebound lease can keep the row.
                fixture, task, state, workspace = self._cleanup_fixture(status="done")
                (workspace / "draft.txt").write_text("draft\n", encoding="utf-8")
                leases = state["worker_worktrees"]["leases"]
                leases[task["id"]] = dict(
                    leases[task["id"]], path=str(workspace.parent / "vanished"),
                )
                replacement = dict(leases[task["id"]], path=str(workspace), active=True)

                def apply(rebound=rebound, leases=leases, task=task, replacement=replacement):
                    if rebound:
                        leases[task["id"]] = replacement

                patcher, seen = self._after("_cleanup_worktree_protection", 1, apply)
                with patcher:
                    worker_workspace.cleanup_inactive_worker_worktrees(
                        fixture.config, state,
                    )
                self.assertTrue(seen)
                if rebound:
                    self.assertEqual(leases.get(task["id"]), replacement)
                    self.assertEqual(
                        state["worker_worktree_cleanup"]["last_run"]["missing_leases"], 0,
                    )
                else:
                    self.assertNotIn(task["id"], leases)

    def test_cleanup_never_drops_a_lease_rebound_while_the_card_is_read(self) -> None:
        for when, hook, call in (
            ("card read", "load_status", 2), ("removal", "_remove_worker_worktree", 1),
        ):
            with self.subTest(when):
                fixture, task, state, workspace = self._cleanup_fixture()
                (workspace / "draft.txt").write_text("draft\n", encoding="utf-8")
                rebound = {"path": str(workspace.parent / "elsewhere"), "branch": "task/OTHER"}

                def apply(state=state, task=task, rebound=rebound):
                    state["worker_worktrees"]["leases"][task["id"]] = dict(rebound)

                patcher, seen = self._after(hook, call, apply)
                with patcher:
                    worker_workspace.cleanup_inactive_worker_worktrees(fixture.config, state)
                self.assertGreaterEqual(len(seen), call)
                self.assertEqual(workspace.exists(), when == "card read")
                self.assertEqual(state["worker_worktrees"]["leases"][task["id"]], rebound)

    def test_dirty_tree_is_kept_when_the_final_card_is_live_or_unreadable(self) -> None:
        for change in ("live", "unreadable"):
            with self.subTest(change):
                fixture, task, state, workspace = self._cleanup_fixture()
                (workspace / "draft.txt").write_text("draft\n", encoding="utf-8")
                offline = mock.patch.object(
                    worker_workspace, "load_status", side_effect=RuntimeError("offline"),
                )

                def apply(change=change):
                    if change == "live":
                        fixture._seed_status(fixture.config, dict(task, status="in_progress"))
                    else:
                        offline.start()
                        self.addCleanup(offline.stop)

                patcher, seen = self._after("_disposal_archive_matches", 1, apply)
                with patcher:
                    worker_workspace.cleanup_inactive_worker_worktrees(fixture.config, state)
                self.assertTrue(seen)
                self.assertEqual(state["worker_worktree_cleanup"]["last_run"]["removed"], 0)
                self.assertTrue((workspace / "draft.txt").exists())
                self.assertIn(task["id"], state["worker_worktrees"]["leases"])

    def test_checkout_changed_while_the_final_card_is_read_is_kept(self) -> None:
        for call, leased, change in itertools.product(
            (2, 3), (True, False), ("rewritten", "added", "writer", "MERGE_HEAD", "index.lock"),
        ):
            with self.subTest(change, leased=leased, call=call):
                if leased:
                    fixture, _, state, workspace = self._cleanup_fixture()
                    (workspace / "draft.txt").write_text("draft\n", encoding="utf-8")
                else:
                    fixture, _, state, workspace = self._unleased(status="done")

                def apply(change=change, fixture=fixture, workspace=workspace):
                    if change == "writer":
                        holder = subprocess.Popen(
                            [sys.executable, "-c", "import sys; print(flush=True); sys.stdin.read()"],
                            cwd=workspace, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        )
                        self.addCleanup(holder.communicate)
                        holder.stdout.readline()
                    elif change in ("MERGE_HEAD", "index.lock"):
                        gitdir = Path(fixture._git(workspace, "rev-parse", "--absolute-git-dir").strip())
                        (gitdir / change).write_text(
                            fixture._git(workspace, "rev-parse", "HEAD").strip() + "\n",
                        )
                    else:
                        name = "draft.txt" if change == "rewritten" else "late.txt"
                        (workspace / name).write_text("newer draft\n", encoding="utf-8")

                leases = copy.deepcopy(state["worker_worktrees"]["leases"])
                patcher, seen = self._after("load_status", call, apply)
                with patcher:
                    worker_workspace.cleanup_inactive_worker_worktrees(fixture.config, state) \
                        if leased else self._prune(fixture, state)
                self.assertGreaterEqual(len(seen), call)
                self.assertEqual(state["worker_worktree_cleanup"]["last_run"]["removed"], 0)
                self.assertTrue((workspace / "draft.txt").exists())
                self.assertEqual(state["worker_worktrees"]["leases"], leases)

    def test_writer_appearing_inside_the_last_scan_keeps_the_checkout(self) -> None:
        for leased, hook in itertools.product((True, False), ("_lease_every_file", "_checkout_stamp")):
            last = None
            # The first round is the control: it removes, and counts the scans.
            for change in (None, *_UNSEEN_BY_STAMPS):
                with self.subTest(change, leased=leased, hook=hook):
                    if leased:
                        fixture, _, state, workspace = self._cleanup_fixture()
                        (workspace / "draft.txt").write_text("draft\n", encoding="utf-8")
                    else:
                        fixture, _, state, workspace = self._unleased(status="done")
                    leases = copy.deepcopy(state["worker_worktrees"]["leases"])
                    with _during_scan(
                        hook, lambda: workspace, at=change and last,
                        action=lambda: _start_unseen_writer(self, workspace, change),
                    ) as calls:
                        worker_workspace.cleanup_inactive_worker_worktrees(fixture.config, state) \
                            if leased else self._prune(fixture, state)
                    removed = state["worker_worktree_cleanup"]["last_run"]["removed"]
                    if change is None:
                        last = len(calls)
                        self.assertEqual(removed, 1)
                        continue
                    self.assertGreaterEqual(len(calls), last)
                    self.assertEqual(removed, 0)
                    self.assertTrue((workspace / "draft.txt").exists())
                    self.assertEqual(state["worker_worktrees"]["leases"], leases)

    def test_cleanup_refuses_null_delivery_without_raising(self) -> None:
        fixture, _, state, workspace = self._cleanup_fixture()
        state["queue"]["events"]["evt-lost-1"] = None
        worker_workspace.cleanup_inactive_worker_worktrees(fixture.config, state)
        self.assertTrue(workspace.exists())

    def test_ignored_artifact_draft_of_a_live_card_is_kept(self) -> None:
        name = "docs/evidence/approval-notes.md"
        for entry, draft in itertools.product(
            ("inactive lease", "merged, no lease", "unmerged, no lease"), (True, False),
        ):
            with self.subTest(entry, draft=draft):
                if entry == "unmerged, no lease":
                    fixture, task, state, workspace = self._unleased(
                        status="in_progress", dirty=False,
                    )
                else:
                    fixture, task, state, workspace = self._cleanup_fixture(status="in_progress")
                    if entry == "merged, no lease":
                        state["worker_worktrees"]["leases"].clear()
                task["artifacts"] = [f"pantheon:{name}"]
                fixture._seed_status(fixture.config, task)
                common = Path(fixture._git(workspace, "rev-parse", "--git-common-dir").strip())
                exclude = (workspace / common).resolve() / "info" / "exclude"
                exclude.parent.mkdir(exist_ok=True)
                exclude.write_text(f"{name}\n", encoding="utf-8")
                if draft:
                    (workspace / name).parent.mkdir(parents=True, exist_ok=True)
                    (workspace / name).write_text("only copy\n", encoding="utf-8")
                if entry == "inactive lease":
                    worker_workspace.cleanup_inactive_worker_worktrees(fixture.config, state)
                    summary = state["worker_worktree_cleanup"]["last_run"]
                else:
                    summary = self._prune(fixture, state)
                self.assertEqual(summary["removed"], 0 if draft else 1, summary)
                self.assertEqual((workspace / name).exists(), draft)

    def test_finished_card_ignored_draft_survives_both_cleanup_entries(self) -> None:
        from scripts import ai_status
        import task_archive

        name = "docs/evidence/approval-notes.md"
        for record, entry, content in itertools.product(
            ("row", "projection", "projection, no archive"),
            ("inactive lease", "lost lease"),
            ("draft", "draft and visible", "none"),
        ):
            if record == "projection, no archive" and content == "none":
                continue
            with self.subTest(record=record, entry=entry, content=content):
                if entry == "lost lease":
                    fixture, task, state, workspace = self._unleased(
                        status="done", dirty=False,
                    )
                else:
                    fixture, task, state, workspace = self._cleanup_fixture()
                task.update(
                    artifacts=[f"pantheon:{name}"], terminal_outcome="superseded",
                )
                fixture._seed_status(fixture.config, task)
                if record != "row":
                    status_file = Path(fixture.config["paths"]["status_file"])
                    directory = task_archive.archive_tasks_dir_for_status_root(status_file.parent)
                    if record == "projection":
                        directory.mkdir(parents=True, exist_ok=True)
                        task_archive.archive_task_path_in_dir(task["id"], directory).write_text(
                            json.dumps({"task_id": task["id"], "task": task}), encoding="utf-8",
                        )
                    compact = {"tasks": [], "terminal_facts": {
                        task["id"]: ai_status._terminal_fact_for_task(task),
                    }}
                common = Path(fixture._git(workspace, "rev-parse", "--git-common-dir").strip())
                exclude = (workspace / common).resolve() / "info" / "exclude"
                exclude.parent.mkdir(exist_ok=True)
                exclude.write_text(f"{name}\n", encoding="utf-8")
                if content != "none":
                    (workspace / name).parent.mkdir(parents=True, exist_ok=True)
                    (workspace / name).write_text("only copy\n", encoding="utf-8")
                if content == "draft and visible":
                    (workspace / "visible.txt").write_text("visible\n", encoding="utf-8")
                patcher = (
                    mock.patch.object(worker_workspace, "load_status", return_value=compact)
                    if record != "row" else nullcontext()
                )
                with patcher:
                    if entry == "inactive lease":
                        worker_workspace.cleanup_inactive_worker_worktrees(fixture.config, state)
                        summary = state["worker_worktree_cleanup"]["last_run"]
                    else:
                        summary = self._prune(fixture, state)
                self.assertEqual(summary["removed"], 1 if content == "none" else 0, summary)
                if content != "none":
                    self.assertEqual((workspace / name).read_text(encoding="utf-8"), "only copy\n")

    def _unleased(self, *, status: str, dirty: bool = True):
        """An old, unmerged checkout of the card's branch with no lease."""
        fixture, task, state, workspace = self._cleanup_fixture(status=status)
        old = dict(os.environ, GIT_COMMITTER_DATE="2026-01-01T00:00:00")
        (workspace / "old.txt").write_text("old\n", encoding="utf-8")
        fixture._git(workspace, "add", "old.txt")
        subprocess.run(["git", "commit", "-qm", "old work"], cwd=workspace, env=old, check=True)
        if dirty:
            (workspace / "draft.txt").write_text("draft\n", encoding="utf-8")
        state["worker_worktrees"]["leases"].clear()
        return fixture, task, state, workspace

    def _prune(self, fixture, state):
        worker_workspace.prune_orphan_worktrees(fixture.config, state)
        return state["worker_worktree_cleanup"]["last_run"]

    def test_unleased_wip_of_a_live_card_is_kept(self) -> None:
        fixture, task, state, workspace = self._unleased(status="in_progress")
        worker = fixture._worker()
        worker.pop("pid")
        state["workers"]["run-lost-1"] = worker
        state["queue"]["events"]["evt-new"] = self._queued_event(task["id"])
        summary = self._prune(fixture, state)
        self.assertTrue((workspace / "draft.txt").exists())
        self.assertEqual((summary["archived"], summary["removed"]), (0, 0))

    def test_checkout_of_a_live_card_survives_a_branch_switch_after_restart(self) -> None:
        draft = Path("docs/evidence/approval-notes.md")
        for tree, dirty in itertools.product(
            ("switched", "detached", "moved", "own-branch-no-draft"), (False, True),
        ):
            with self.subTest(tree=tree, dirty=dirty):
                fixture, task, state, workspace = self._unleased(status="in_progress", dirty=dirty)
                task["artifacts"] = [f"pantheon:{draft}"]
                fixture._seed_status(fixture.config, task)
                if tree == "own-branch-no-draft":
                    # No conflict and the card is finished: still removed.
                    fixture._seed_status(fixture.config, dict(task, status="done"))
                else:
                    (workspace / draft).parent.mkdir(parents=True, exist_ok=True)
                    (workspace / draft).write_text("only copy\n", encoding="utf-8")
                    exclude = Path(fixture._git(workspace, "rev-parse", "--git-path", "info/exclude"))
                    with (workspace / exclude).open("a", encoding="utf-8") as handle:
                        handle.write(f"{draft}\n")
                    if tree == "detached":
                        fixture._git(workspace, "switch", "-q", "--detach")
                    else:
                        fixture._git(workspace, "switch", "-qc", "task/OTHER-111")
                if tree == "moved":
                    moved = workspace.with_name("moved")
                    fixture._git(workspace, "worktree", "move", str(workspace), str(moved))
                    workspace = moved
                summary = self._prune(fixture, state)
                if tree == "own-branch-no-draft":
                    self.assertEqual(summary["removed"], 1, summary)
                    self.assertFalse(workspace.exists())
                else:
                    self.assertEqual((summary["archived"], summary["removed"]), (0, 0), summary)
                    self.assertEqual((workspace / draft).read_text(encoding="utf-8"), "only copy\n")

    def test_card_named_like_a_numbered_gitdir_does_not_hide_the_first(self) -> None:
        draft = Path("docs/evidence/approval-notes.md")
        for other, branch, kept in (
            (None, "task/TASK-11", True),
            ("done", "task/TASK-11", True),
            ("in_progress", "task/TASK-11", True),
            ("done", "task/OTHER-111", True),
            ("done", "task/TASK-11", False),  # nothing to lose: still removed
        ):
            with self.subTest(other=other, branch=branch, kept=kept):
                fixture, task, state, workspace = self._unleased(
                    status="in_progress", dirty=False,
                )
                task["artifacts"] = [f"pantheon:{draft}"]
                cards = [task]
                if other:
                    cards.append(dict(
                        task, id="TASK-11", status=other, artifacts=["pantheon:other.py"],
                    ))
                status = {"tasks": cards, "blockers": [], "handoffs": []}
                self.integration.supervisor.rewrite_task_state_store.append_state_commit(
                    Path(fixture.config["task_state_store"]["event_log"]),
                    status, source="test-seed",
                )
                self.integration.supervisor.write_json(
                    Path(fixture.config["paths"]["status_file"]), status)
                # The default path again: Git numbers the new private gitdir.
                repo = Path(fixture._git(
                    workspace, "rev-parse", "--path-format=absolute", "--git-common-dir")).parent
                prior = workspace.with_name("prior")
                fixture._git(repo, "worktree", "move", str(workspace), str(prior))
                fixture._git(prior, "switch", "-q", "--detach")
                fixture._git(repo, "worktree", "add", "-q", str(workspace), f"task/{task['id']}")
                gitdir = Path(fixture._git(workspace, "rev-parse", "--absolute-git-dir"))
                self.assertEqual(gitdir.name, "task-11")
                if kept:
                    (workspace / draft).parent.mkdir(parents=True, exist_ok=True)
                    (workspace / draft).write_text("only copy\n", encoding="utf-8")
                    exclude = Path(fixture._git(workspace, "rev-parse", "--git-path", "info/exclude"))
                    with (workspace / exclude).open("a", encoding="utf-8") as handle:
                        handle.write(f"{draft}\n")
                fixture._git(workspace, "switch", "-qc", branch)
                moved = workspace.with_name("moved")
                fixture._git(repo, "worktree", "move", str(workspace), str(moved))
                summary = self._prune(fixture, state)
                if kept:
                    self.assertEqual((moved / draft).read_text(encoding="utf-8"), "only copy\n")
                else:
                    self.assertFalse(moved.exists(), summary)


        for change in ("unreadable", "card_appears", "leased"):
            with self.subTest(change):
                fixture, task, state, workspace = self._unleased(status="done")
                if change == "card_appears":
                    fixture._seed_status(fixture.config, dict(task, id="OTHER-1", status="done"))

                def apply(change=change):
                    if change == "card_appears":
                        fixture._seed_status(fixture.config, dict(task, status="in_progress"))
                    else:
                        state["worker_worktrees"]["leases"][task["id"]] = {
                            "path": str(workspace), "branch": f"task/{task['id']}",
                            "wip_resume": {"digest": "d"},
                        }

                if change == "unreadable":
                    with mock.patch.object(
                        worker_workspace, "load_status", side_effect=RuntimeError("offline"),
                    ):
                        summary = self._prune(fixture, state)
                else:
                    patcher, seen = self._after("_disposal_archive_matches", 1, apply)
                    with patcher:
                        summary = self._prune(fixture, state)
                    self.assertTrue(seen)
                self.assertEqual(summary["removed"], 0, summary)
                self.assertTrue((workspace / "draft.txt").exists())

    def test_unleased_checkout_of_a_finished_card_is_still_removed(self) -> None:
        fixture, _, state, workspace = self._unleased(status="done")
        self.assertEqual(self._prune(fixture, state)["removed"], 1)
        self.assertFalse(workspace.exists())


class RecoveryCurrentbaseDeliveryTests(unittest.TestCase):
    """Current-base scoped recovery to versioned branch preserving old branch byte-identical."""

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="recovery currentbase ")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._git(self.repo, "init", "-b", "dev")
        self._git(self.repo, "config", "user.name", "Test")
        self._git(self.repo, "config", "user.email", "test@example.com")
        self._git(self.repo, "remote", "add", "origin", "https://github.com/ajoe734/pantheon.git")

        (self.repo / "scoped_service.py").write_text("def run():\n    return 'base'\n", encoding="utf-8")
        (self.repo / "unrelated.py").write_text("# initial dev code\n", encoding="utf-8")
        self._git(self.repo, "add", ".")
        self._git(self.repo, "commit", "-m", "initial base commit")
        self.old_base = self._git(self.repo, "rev-parse", "HEAD")

        self.task_id = "TEST-REDIS-CONTAINER-LEAK-20261010"
        self.source_branch = f"task/{self.task_id}"
        self.worktree = self.root / "task worktree"
        self._git(self.repo, "worktree", "add", "-b", self.source_branch, str(self.worktree), self.old_base)

        (self.worktree / "scoped_service.py").write_text("def run():\n    return 'redis leak fixed'\n", encoding="utf-8")
        evidence_dir = self.worktree / "docs" / "evidence"
        evidence_dir.mkdir(parents=True)
        (evidence_dir / "evidence.json").write_text('{"status": "verified"}\n', encoding="utf-8")
        self._git(self.worktree, "add", ".")
        self._git(self.worktree, "commit", "-m", "bad trailer task commit that cannot be pushed")
        self.source_head = self._git(self.worktree, "rev-parse", "HEAD")

        (self.repo / "unrelated.py").write_text("# newer dev changes\nprint('new dev')\n", encoding="utf-8")
        (self.repo / "other_feature.py").write_text("x = 42\n", encoding="utf-8")
        self._git(self.repo, "add", ".")
        self._git(self.repo, "commit", "-m", "dev advanced")
        self.current_dev_sha = self._git(self.repo, "rev-parse", "dev")

        self.declared_paths = ["scoped_service.py", "docs/evidence/evidence.json"]
        self.owner = "Antigravity2"
        self.task_generation = 1
        # The real repository ignores materialized worker context.
        with (self.repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as handle:
            handle.write(".orchestrator/worker-runtime/\n")
        self.lease = {
            "task_id": self.task_id,
            "owner": self.owner,
            "task_generation": self.task_generation,
            "repository_id": "pantheon",
        }
        self.published_provenances: list[dict[str, Any]] = []
        self.publish_provenance = lambda prov: self.published_provenances.append(prov) or True

    @staticmethod
    def _git(cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def test_currentbase_recovery_preserves_old_branch_and_applies_scoped_patch(self) -> None:
        target_branch = f"task/{self.task_id}-v2"
        ok, status, prov = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id,
            base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths,
            source_branch=self.source_branch,
            target_branch=target_branch,
            owner=self.owner,
            task_generation=self.task_generation,
            lease=self.lease,
            publish_provenance=self.publish_provenance,
        )
        self.assertTrue(ok, status)
        self.assertEqual(status, "currentbase_recovered")
        self.assertIsNotNone(prov)
        self.assertEqual(prov["target_branch"], target_branch)
        self.assertEqual(prov["base_sha"], self.current_dev_sha)
        self.assertEqual(prov["source_head"], self.source_head)
        self.assertTrue(self.published_provenances)
        self.assertEqual(self.published_provenances[0]["task_id"], self.task_id)
        self.assertTrue(prov["patch_sha256"])

        old_head_after = self._git(self.repo, "rev-parse", f"refs/heads/{self.source_branch}")
        self.assertEqual(old_head_after, self.source_head)

        curr_b = self._git(self.worktree, "symbolic-ref", "--short", "HEAD")
        self.assertEqual(curr_b, target_branch)

        ancestry = subprocess.run(
            ["git", "-C", str(self.worktree), "merge-base", "--is-ancestor", self.current_dev_sha, "HEAD"],
            capture_output=True,
        )
        self.assertEqual(ancestry.returncode, 0)

        self.assertEqual((self.worktree / "other_feature.py").read_text(encoding="utf-8"), "x = 42\n")
        self.assertIn("newer dev changes", (self.worktree / "unrelated.py").read_text(encoding="utf-8"))

        self.assertEqual((self.worktree / "scoped_service.py").read_text(encoding="utf-8"), "def run():\n    return 'redis leak fixed'\n")
        self.assertEqual((self.worktree / "docs" / "evidence" / "evidence.json").read_text(encoding="utf-8"), '{"status": "verified"}\n')

    def test_recovery_rejects_missing_lease_fail_closed(self) -> None:
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=None,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "lease_required")
        curr_b = self._git(self.worktree, "symbolic-ref", "--short", "HEAD")
        self.assertEqual(curr_b, self.source_branch)

    def test_recovery_rejects_stale_base_fail_closed(self) -> None:
        stale_base = self.old_base
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=stale_base,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "stale_base")
        curr_b = self._git(self.worktree, "symbolic-ref", "--short", "HEAD")
        self.assertEqual(curr_b, self.source_branch)
        self.assertTrue((self.repo / "other_feature.py").exists())

        bad_base_lease = dict(self.lease, base_ref=self.old_base)
        ok_bad_base, status_bad_base, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.old_base,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=bad_base_lease,
            publish_provenance=self.publish_provenance,
        )
        self.assertFalse(ok_bad_base)
        self.assertEqual(status_bad_base, "stale_base")

    def test_recovery_rejects_missing_or_stale_generation(self) -> None:
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            owner=self.owner, task_generation=0,
            lease=self.lease,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "invalid_task_metadata")

        bad_lease = dict(self.lease, task_generation=999)
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=bad_lease,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "lease_mismatch")

        missing_gen_lease = dict(self.lease)
        missing_gen_lease.pop("task_generation", None)
        ok_miss, status_miss, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=missing_gen_lease,
            publish_provenance=self.publish_provenance,
        )
        self.assertFalse(ok_miss)
        self.assertEqual(status_miss, "lease_mismatch")

    def test_recovery_rejects_owner_mismatch(self) -> None:
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            owner="", task_generation=self.task_generation,
            lease=self.lease,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "invalid_task_metadata")

        bad_lease = dict(self.lease, owner="OtherWorker")
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=bad_lease,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "lease_mismatch")

    def test_recovery_rejects_lease_task_or_repo_mismatch(self) -> None:
        bad_task_lease = dict(self.lease, task_id="OTHER-TASK")
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=bad_task_lease,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "lease_mismatch")

        bad_repo_lease = dict(self.lease, repository_id="other-repo")
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=bad_repo_lease,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "lease_mismatch")

    def test_recovery_rejects_unresolved_base_or_source_branch(self) -> None:
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha="0000000000000000000000000000000000000000",
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "base_or_source_unresolved")

        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch="nonexistent-branch",
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "base_or_source_unresolved")

    def test_recovery_rejects_target_branch_already_exists_collision(self) -> None:
        target_branch = f"task/{self.task_id}-v2"
        self._git(self.repo, "branch", target_branch, self.old_base)
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            target_branch=target_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "target_branch_already_exists")

    def test_recovery_rejects_patch_conflict_fail_closed(self) -> None:
        (self.repo / "scoped_service.py").write_text("def completely_different():\n    pass\n", encoding="utf-8")
        self._git(self.repo, "add", "scoped_service.py")
        self._git(self.repo, "commit", "-m", "conflicting dev commit")
        conflicting_dev = self._git(self.repo, "rev-parse", "dev")

        before_branch = self._git(self.worktree, "symbolic-ref", "--short", "HEAD")
        before_head = self._git(self.worktree, "rev-parse", "HEAD")
        before_refs = self._git(self.repo, "show-ref")

        target_branch = f"task/{self.task_id}-v2"
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=conflicting_dev,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            target_branch=target_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
            publish_provenance=self.publish_provenance,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "patch_conflict")
        self.assertEqual(self._git(self.worktree, "symbolic-ref", "--short", "HEAD"), before_branch)
        self.assertEqual(self._git(self.worktree, "rev-parse", "HEAD"), before_head)
        self.assertEqual(self._git(self.repo, "show-ref"), before_refs)
        self.assertNotIn(f"refs/heads/{target_branch}", self._git(self.repo, "for-each-ref", "refs/heads/"))

    def test_recovery_rejects_dirty_worktree(self) -> None:
        (self.worktree / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
            publish_provenance=self.publish_provenance,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "worktree_dirty_cannot_recover")

    def test_recovery_rejects_provenance_publication_failure(self) -> None:
        target_branch = f"task/{self.task_id}-v2"
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            target_branch=target_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
            publish_provenance=lambda _prov: False,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "provenance_publication_failed")
        self.assertNotIn(f"refs/heads/{target_branch}", self._git(self.repo, "for-each-ref", "refs/heads/"))
        curr_b = self._git(self.worktree, "symbolic-ref", "--short", "HEAD")
        self.assertEqual(curr_b, self.source_branch)

        ok_none, status_none, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            target_branch=target_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
            publish_provenance=None,
        )
        self.assertFalse(ok_none)
        self.assertEqual(status_none, "publication_callback_required")

        ok_scope, status_scope, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=[], source_branch=self.source_branch,
            target_branch=target_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
            publish_provenance=self.publish_provenance,
        )
        self.assertFalse(ok_scope)
        self.assertEqual(status_scope, "empty_declared_scope")

    def test_recovery_retry_idempotency_and_provenance_mismatch(self) -> None:
        target_branch = f"task/{self.task_id}-v2"
        ok1, status1, prov1 = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            target_branch=target_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
            publish_provenance=self.publish_provenance,
        )
        self.assertTrue(ok1, status1)
        self.assertEqual(status1, "currentbase_recovered")

        bad_prov = dict(prov1, owner="OtherWorker")
        ok_bad, status_bad, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            target_branch=target_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
            existing_provenance=bad_prov,
            publish_provenance=self.publish_provenance,
        )
        self.assertFalse(ok_bad)
        self.assertEqual(status_bad, "recovery_provenance_mismatch")

        ok_no_prov, status_no_prov, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            target_branch=target_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
            existing_provenance=None,
            publish_provenance=self.publish_provenance,
        )
        self.assertFalse(ok_no_prov)
        self.assertEqual(status_no_prov, "recovery_provenance_mismatch")

        new_gen_lease = dict(self.lease, task_generation=self.task_generation + 1)
        ok_stale_gen, status_stale_gen, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            target_branch=target_branch,
            owner=self.owner, task_generation=self.task_generation + 1,
            lease=new_gen_lease,
            existing_provenance=prov1,
            publish_provenance=self.publish_provenance,
        )
        self.assertFalse(ok_stale_gen)
        self.assertEqual(status_stale_gen, "recovery_provenance_mismatch")

        ok2, status2, prov2 = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            target_branch=target_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
            existing_provenance=prov1,
            publish_provenance=self.publish_provenance,
        )
        self.assertTrue(ok2, status2)
        self.assertEqual(status2, "already_recovered")
        self.assertEqual(prov1["base_sha"], prov2["base_sha"])
        self.assertEqual(prov2["preserved_source_ref"], prov1["preserved_source_ref"])
        self.assertEqual(prov2["recovered_at"], prov1["recovered_at"])
        self._git(self.repo, "rev-parse", "--verify", prov2["preserved_source_ref"])

    def test_recovery_rejects_an_unregistered_clone_of_the_worktree(self) -> None:
        clone = self.root / "clone"
        self._git(self.root, "clone", "-q", "--no-hardlinks", "-b", self.source_branch,
                  str(self.repo), str(clone))
        lease = dict(self.lease, path=str(clone), source_root=str(self.repo))
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, clone,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=lease, publish_provenance=self.publish_provenance,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "workspace_binding_rejected")
        self.assertEqual(self.published_provenances, [])
        self.assertEqual(self._git(clone, "symbolic-ref", "--short", "HEAD"), self.source_branch)
        self.assertEqual(self._git(clone, "status", "--porcelain"), "")

    def test_recovery_rejects_foreign_source_worktree_fail_closed(self) -> None:
        foreign_branch = "task/OTHER-OWNER-SOURCE"
        self._git(self.worktree, "checkout", "-b", foreign_branch)
        (self.worktree / "foreign.txt").write_text("foreign\n", encoding="utf-8")
        self._git(self.worktree, "add", "foreign.txt")
        self._git(self.worktree, "commit", "-m", "foreign branch commit")
        foreign_head = self._git(self.worktree, "rev-parse", "HEAD")
        before_refs = self._git(self.repo, "show-ref")

        target_branch = f"task/{self.task_id}-v2"
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            target_branch=target_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
            publish_provenance=self.publish_provenance,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "source_branch_mismatch")
        self.assertEqual(self._git(self.worktree, "symbolic-ref", "--short", "HEAD"), foreign_branch)
        self.assertEqual(self._git(self.worktree, "rev-parse", "HEAD"), foreign_head)
        self.assertEqual(self._git(self.repo, "show-ref"), before_refs)
        self.assertNotIn(f"refs/heads/{target_branch}", self._git(self.repo, "for-each-ref", "refs/heads/"))

    def test_recovery_rejects_physical_shared_root_fail_closed(self) -> None:
        before_branch = self._git(self.repo, "symbolic-ref", "--short", "HEAD")
        before_head = self._git(self.repo, "rev-parse", "HEAD")
        before_refs = self._git(self.repo, "show-ref")

        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.repo,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch="dev",
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
            publish_provenance=self.publish_provenance,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "physical_shared_root_cannot_recover")
        self.assertEqual(self._git(self.repo, "symbolic-ref", "--short", "HEAD"), before_branch)
        self.assertEqual(self._git(self.repo, "rev-parse", "HEAD"), before_head)
        self.assertEqual(self._git(self.repo, "show-ref"), before_refs)

    def test_recovery_rejects_current_dev_race_during_publication_fail_closed(self) -> None:
        before_branch = self._git(self.worktree, "symbolic-ref", "--short", "HEAD")
        before_head = self._git(self.worktree, "rev-parse", "HEAD")

        def pub_racing(p: dict[str, Any]) -> bool:
            (self.repo / "racing_feature.py").write_text("concurrent dev change\n", encoding="utf-8")
            self._git(self.repo, "add", ".")
            self._git(self.repo, "commit", "-m", "racing dev commit")
            return True

        target_branch = f"task/{self.task_id}-v2"
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            target_branch=target_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
            publish_provenance=pub_racing,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "stale_base")
        self.assertEqual(self._git(self.worktree, "symbolic-ref", "--short", "HEAD"), before_branch)
        self.assertEqual(self._git(self.worktree, "rev-parse", "HEAD"), before_head)
        self.assertNotIn(f"refs/heads/{target_branch}", self._git(self.repo, "for-each-ref", "refs/heads/"))
        self.assertFalse((self.worktree / "racing_feature.py").exists())

    def test_recovery_rejects_source_head_race_during_publication_fail_closed(self) -> None:
        before_branch = self._git(self.worktree, "symbolic-ref", "--short", "HEAD")
        before_head = self._git(self.worktree, "rev-parse", "HEAD")

        def pub_racing_source(p: dict[str, Any]) -> bool:
            (self.worktree / "scoped_service.py").write_text("concurrent source change\n", encoding="utf-8")
            self._git(self.worktree, "add", "scoped_service.py")
            self._git(self.worktree, "commit", "-m", "racing source commit")
            return True

        target_branch = f"task/{self.task_id}-v2"
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            target_branch=target_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
            publish_provenance=pub_racing_source,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "stale_source")
        self.assertEqual(self._git(self.worktree, "symbolic-ref", "--short", "HEAD"), before_branch)
        self.assertNotIn(f"refs/heads/{target_branch}", self._git(self.repo, "for-each-ref", "refs/heads/"))

    def test_recovery_rejects_lease_generation_change_during_publication_fail_closed(self) -> None:
        before_branch = self._git(self.worktree, "symbolic-ref", "--short", "HEAD")
        before_head = self._git(self.worktree, "rev-parse", "HEAD")

        def pub_racing_lease(p: dict[str, Any]) -> bool:
            self.lease["task_generation"] = self.task_generation + 1
            return True

        target_branch = f"task/{self.task_id}-v2"
        ok, status, _ = worker_workspace.recover_currentbase_worktree(
            self.repo, self.worktree,
            task_id=self.task_id, base_sha=self.current_dev_sha,
            declared_paths=self.declared_paths, source_branch=self.source_branch,
            target_branch=target_branch,
            owner=self.owner, task_generation=self.task_generation,
            lease=self.lease,
            publish_provenance=pub_racing_lease,
        )
        self.assertFalse(ok)
        self.assertEqual(status, "lease_mismatch")
        self.assertEqual(self._git(self.worktree, "symbolic-ref", "--short", "HEAD"), before_branch)
        self.assertEqual(self._git(self.worktree, "rev-parse", "HEAD"), before_head)
        self.assertNotIn(f"refs/heads/{target_branch}", self._git(self.repo, "for-each-ref", "refs/heads/"))

    def test_preflight_index_is_private_and_preserves_preexisting_global_file(self) -> None:
        nonce = worker_workspace.time.time_ns()
        legacy = Path(tempfile.gettempdir()) / f".recov_idx_{worker_workspace.os.getpid()}_{nonce}"
        with legacy.open("xb"):
            pass
        self.addCleanup(lambda: legacy.unlink(missing_ok=True))
        subprocess.run(["git", "-C", str(self.repo), "read-tree", self.old_base],
                       env=dict(worker_workspace.os.environ, GIT_INDEX_FILE=str(legacy)),
                       check=True, capture_output=True)
        original_bytes = legacy.read_bytes()
        original_run = subprocess.run
        indexes = []

        def inspect_index(argv, **kwargs):
            if "read-tree" in argv:
                index = Path(kwargs["env"]["GIT_INDEX_FILE"])
                indexes.append(index)
                self.assertNotEqual(index, legacy)
                self.assertEqual(stat.S_IMODE(index.parent.stat().st_mode), 0o700)
                self.assertFalse(index.parent.is_symlink())
            return original_run(argv, **kwargs)

        with mock.patch.object(worker_workspace.time, "time_ns", return_value=nonce), \
                mock.patch.object(worker_workspace.subprocess, "run", side_effect=inspect_index):
            ok, reason, _ = worker_workspace.recover_currentbase_worktree(
                self.repo, self.worktree, task_id=self.task_id, base_sha=self.current_dev_sha,
                declared_paths=self.declared_paths, source_branch=self.source_branch,
                owner=self.owner, task_generation=self.task_generation, lease=self.lease,
                publish_provenance=lambda prov: False,
            )
        self.assertFalse(ok)
        self.assertEqual(reason, "provenance_publication_failed")
        self.assertEqual(len(indexes), 1)
        self.assertFalse(indexes[0].parent.exists())
        self.assertEqual(legacy.read_bytes(), original_bytes)
        self.assertEqual(self._git(self.worktree, "rev-parse", "HEAD"), self.source_head)

    def test_preflight_failure_removes_private_index_directory_without_git_mutation(self) -> None:
        original_run = subprocess.run
        indexes = []

        def fail_read_tree(argv, **kwargs):
            if "read-tree" in argv:
                index = Path(kwargs["env"]["GIT_INDEX_FILE"])
                indexes.append(index)
                self.assertEqual(stat.S_IMODE(index.parent.stat().st_mode), 0o700)
                index.write_bytes(b"owned partial index")
                return subprocess.CompletedProcess(argv, 1, stdout=b"", stderr=b"owned failure")
            return original_run(argv, **kwargs)

        with mock.patch.object(worker_workspace.subprocess, "run", side_effect=fail_read_tree):
            ok, reason, _ = worker_workspace.recover_currentbase_worktree(
                self.repo, self.worktree, task_id=self.task_id, base_sha=self.current_dev_sha,
                declared_paths=self.declared_paths, source_branch=self.source_branch,
                owner=self.owner, task_generation=self.task_generation, lease=self.lease,
                publish_provenance=self.publish_provenance,
            )
        self.assertFalse(ok)
        self.assertEqual(reason, "read_tree_failed")
        self.assertEqual(len(indexes), 1)
        self.assertFalse(indexes[0].parent.exists())
        self.assertFalse(self.published_provenances)
        self.assertEqual(self._git(self.worktree, "rev-parse", "HEAD"), self.source_head)
        self.assertEqual(self._git(self.repo, "rev-parse", "dev"), self.current_dev_sha)

    def _cycle_base_snapshots(self) -> dict[str, dict[str, str]]:
        # Reuse the cycle-pinned base snapshot against the local fixture repo so
        # these worktree-recovery tests do not perform a live HTTPS git fetch.
        return {
            "pantheon": {
                "repository_id": "pantheon",
                "source_root": str(self.repo.resolve()),
                "base_ref": "origin/dev",
                "base_sha": self.current_dev_sha,
                "fetched_at": worker_workspace.utc_now(),
            }
        }

    def test_prepare_worker_workspace_adopts_versioned_branch(self) -> None:
        config = {
            "paths": {
                "status_file": str(self.root / "ai-status.json"),
                "activity_log": str(self.root / "ai-activity-log.jsonl"),
            },
            "worker_worktrees": {"path": str(self.root / "worktrees")},
            "coordination": {"repositories": {"pantheon": {"local_path": str(self.repo), "default_branch": "dev"}}},
        }
        (self.root / "ai-status.json").write_text("{}", encoding="utf-8")
        target_branch = f"task/{self.task_id}-v2"
        self._git(self.worktree, "checkout", "-b", target_branch)
        state = {"worker_worktrees": {"leases": {}}}
        request = worker_workspace.DeliveryRequest(
            agent_id="Antigravity2",
            provider="test",
            delivery_mode="auto",
            message="launch",
            task_id=self.task_id,
            metadata={"workspace_path": str(self.worktree)},
        )
        ok, error = worker_workspace.prepare_worker_workspace(
            config,
            state,
            request,
            queue_event_id="evt-1",
            target_agent="Antigravity2",
            worker_base_snapshots=self._cycle_base_snapshots(),
        )
        self.assertTrue(ok, error)
        self.assertEqual(request.metadata["workspace_branch"], target_branch)
        self.assertEqual(state["worker_worktrees"]["leases"][self.task_id]["branch"], target_branch)

    def test_prepare_worker_workspace_recreates_branch_when_registered_directory_vanished(self) -> None:
        config = {
            "paths": {
                "status_file": str(self.root / "ai-status.json"),
                "activity_log": str(self.root / "ai-activity-log.jsonl"),
            },
            "worker_worktrees": {"path": str(self.root / "worktrees")},
            "coordination": {"repositories": {"pantheon": {"local_path": str(self.repo), "default_branch": "dev"}}},
        }
        config["worker_worktrees"] = {"root": str(self.root / "worktrees")}
        (self.root / "ai-status.json").write_text("{}", encoding="utf-8")
        # Simulate /tmp being cleared by a reboot: Git still registers the
        # worktree, but its directory is gone.
        shutil.rmtree(self.worktree)
        porcelain = self._git(self.repo, "worktree", "list", "--porcelain")
        self.assertIn("prunable", porcelain)
        state = {"worker_worktrees": {"leases": {}}}
        request = worker_workspace.DeliveryRequest(
            agent_id="Antigravity",
            provider="test",
            delivery_mode="auto",
            message="launch",
            task_id=self.task_id,
            metadata={},
        )
        ok, error = worker_workspace.prepare_worker_workspace(
            config,
            state,
            request,
            queue_event_id="evt-1",
            target_agent="Antigravity",
            worker_base_snapshots=self._cycle_base_snapshots(),
        )
        self.assertTrue(ok, error)
        new_path = Path(request.metadata["workspace_path"])
        self.assertTrue(new_path.is_dir())
        self.assertNotEqual(new_path.resolve(), self.worktree.resolve())
        self.assertTrue(new_path.resolve().is_relative_to(self.root.resolve()))
        self.assertEqual(request.metadata["workspace_branch"], self.source_branch)
        # The committed task branch is preserved and checked out again.
        self.assertEqual(self._git(self.repo, "rev-parse", self.source_branch), self.source_head)
        self.assertEqual(self._git(new_path, "rev-parse", "HEAD"), self.source_head)
        self.assertNotIn(
            "prunable", self._git(self.repo, "worktree", "list", "--porcelain")
        )


    # -- same-owner reopen WIP resumption -------------------------------------

    def _resume_fixture(self, *, owner: str = "Claude2", reviewer: str = "Codex"):
        config = {
            "paths": {
                "status_file": str(self.root / "ai-status.json"),
                "activity_log": str(self.root / "ai-activity-log.jsonl"),
            },
            "worker_worktrees": {"path": str(self.root / "worktrees")},
            "worker_worktree_cleanup": {"archive_root": str(self.root / "archive")},
            "coordination": {"repositories": {"pantheon": {"local_path": str(self.repo), "default_branch": "dev"}}},
        }
        (self.root / "ai-status.json").write_text("{}", encoding="utf-8")
        # No network fetch in this unit test: pin the remote-tracking base locally.
        self._git(self.repo, "update-ref", "refs/remotes/origin/dev", self.current_dev_sha)
        intent = {
            "schema_version": 1,
            "intent_id": "review-requeue-" + "a" * 64,
            "status": "pending",
            "task_id": self.task_id,
            "task_generation": 1,
            "owner": owner,
            "reviewer": reviewer,
            "reopened_at": "2026-11-12T14:37:57Z",
            "reopened_by": "Human/Ops",
            "reason": "resume",
        }
        task = {
            "id": self.task_id,
            "status": "in_progress",
            "owner": owner,
            "reviewer": reviewer,
            "generation": 1,
            "artifacts": ["scoped_service.py", "docs/evidence/"],
            "review_requeue_intent": intent,
        }
        return config, task

    def _prepare(self, config, task, agent, *, state=None):
        request = worker_workspace.DeliveryRequest(
            agent_id=agent, provider="test", delivery_mode="auto", message="launch",
            task_id=self.task_id, reason=worker_workspace.REASON_OWNED_IN_PROGRESS,
            metadata={
                "workspace_path": str(self.worktree),
                "task_generation": 1,
                "task": {"review_requeue_intent": task.get("review_requeue_intent")},
            },
        )
        state = state if state is not None else {"worker_worktrees": {"leases": {}}}
        sup = worker_workspace._supervisor_module()
        with (
            mock.patch.object(worker_workspace, "load_status", return_value={}),
            mock.patch.object(worker_workspace, "_fetch_worker_base_ref", return_value=(True, None)),
            mock.patch.object(sup, "task_index_from_status", return_value={self.task_id: task}),
            mock.patch.object(sup, "canonical_agent_name", side_effect=lambda c, v: str(v or "")),
            mock.patch.object(sup, "task_current_dispatch_responsibility", return_value="owner"),
            mock.patch.object(worker_workspace, "validate_task_repository_scope", return_value="pantheon"),
        ):
            return worker_workspace.prepare_worker_workspace(
                config, state, request, queue_event_id="evt-1", target_agent=agent,
            ), state

    def _snapshot(self):
        return {
            "head": self._git(self.worktree, "rev-parse", "HEAD"),
            "status": self._git(self.worktree, "status", "--porcelain", "--untracked-files=all"),
            "files": {
                name: (self.worktree / name).read_bytes()
                for name in ("scoped_service.py", "docs/evidence/new.json")
                if (self.worktree / name).exists()
            },
        }

    def _dirty_owned_wip(self):
        (self.worktree / "scoped_service.py").write_text("def run():\n    return 'wip'\n", encoding="utf-8")
        (self.worktree / "docs" / "evidence" / "new.json").write_text('{"wip": 1}\n', encoding="utf-8")

    def test_same_owner_resumes_own_dirty_artifact_wip_byte_for_byte(self) -> None:
        config, task = self._resume_fixture()
        self._dirty_owned_wip()
        before = self._snapshot()
        (ok, error), state = self._prepare(config, task, "Claude2")
        self.assertTrue(ok, error)
        after = self._snapshot()
        self.assertEqual(after["files"], before["files"])
        self.assertEqual(after["status"], before["status"])
        self.assertEqual(self._git(self.worktree, "stash", "list"), "")
        self.assertEqual(self._git(self.repo, "rev-parse", self.source_branch), self.source_head)
        self.assertEqual(state["worker_worktrees"]["leases"][self.task_id]["last_target_agent"], "Claude2")

    def test_reviewer_and_other_agents_never_inherit_dirty_wip(self) -> None:
        config, task = self._resume_fixture()
        self._dirty_owned_wip()
        before = self._snapshot()
        for agent in ("Codex", "Claude"):
            (ok, error), _ = self._prepare(config, task, agent)
            self.assertFalse(ok)
            self.assertIn("refresh failed (skipped_dirty_worktree)", error)
        self.assertEqual(self._snapshot(), before)

    def test_unrelated_file_or_missing_reopen_intent_or_wrong_state_refused(self) -> None:
        config, task = self._resume_fixture()
        self._dirty_owned_wip()
        (self.worktree / "unrelated.py").write_text("# stray\n", encoding="utf-8")
        (ok, error), _ = self._prepare(config, task, "Claude2")
        self.assertFalse(ok)
        self.assertIn("skipped_dirty_worktree", error)
        self._git(self.worktree, "checkout", "--", "unrelated.py")

        no_intent = {k: v for k, v in task.items() if k != "review_requeue_intent"}
        (ok, error), _ = self._prepare(config, no_intent, "Claude2")
        self.assertFalse(ok)

        stale_generation = {**task, "generation": 2}
        (ok, error), _ = self._prepare(config, stale_generation, "Claude2")
        self.assertFalse(ok)

        reviewing = {**task, "status": "review"}
        (ok, error), _ = self._prepare(config, reviewing, "Claude2")
        self.assertFalse(ok)

        (ok, error), _ = self._prepare(
            config, task, "Claude2",
            state={"worker_worktrees": {"leases": {self.task_id: {
                "path": str(self.worktree), "branch": self.source_branch,
                "last_target_agent": "Codex",
            }}}},
        )
        self.assertFalse(ok)
        self.assertEqual(
            (self.worktree / "scoped_service.py").read_text(encoding="utf-8"),
            "def run():\n    return 'wip'\n",
        )
        self.assertEqual(self._git(self.worktree, "rev-parse", "HEAD"), self.source_head)

    def _run_process_queue(self, config, task, agent, *, state):
        """Real process_queue + real prepare + real block-mode tree guard."""
        sup = worker_workspace._supervisor_module()
        config = {**config, "worker_tree_guard": {"enabled": True, "mode": "block"},
                  "ready_dispatcher": {"enabled": True}}
        request = worker_workspace.DeliveryRequest(
            agent_id=agent, provider="test", delivery_mode="auto", message="launch",
            task_id=self.task_id, reason=worker_workspace.REASON_OWNED_IN_PROGRESS,
            metadata={
                "workspace_path": str(self.worktree), "task_generation": 1,
                "task": {"review_requeue_intent": task.get("review_requeue_intent")},
            },
        )
        event = {
            "event_id": "evt-q", "task_id": self.task_id, "task_generation": 1,
            "target_agent": agent, "delivery_endpoint_id": "ep",
            "reason": worker_workspace.REASON_OWNED_IN_PROGRESS, "message": "wake",
        }
        import runtime_state
        if "evt-q" not in (state.get("queue") or {}).get("events", {}):
            runtime_state.store_queue_event(state, event)
        launches = []
        decision = mock.Mock(eligible=True)
        with (
            mock.patch.object(sup, "load_status", return_value={}),
            mock.patch.object(worker_workspace, "load_status", return_value={}),
            mock.patch.object(worker_workspace, "_fetch_worker_base_ref", return_value=(True, None)),
            mock.patch.object(sup, "task_index_from_status", return_value={self.task_id: task}),
            mock.patch.object(sup, "canonical_agent_name", side_effect=lambda c, v: str(v or "")),
            mock.patch.object(sup, "task_current_dispatch_responsibility", return_value="owner"),
            mock.patch.object(worker_workspace, "validate_task_repository_scope", return_value="pantheon"),
            mock.patch.object(sup, "ready_dispatch_settings", return_value={"enabled": True, "active_worker_statuses": []}),
            mock.patch.object(sup, "command_runtime_dispatch_block_reason", return_value=None),
            mock.patch.object(sup, "queue_events", return_value=[event]),
            mock.patch.object(sup, "stale_dispatch_skip_message", return_value=None),
            mock.patch.object(sup, "evaluate_queued_delivery_admission", return_value=decision),
            mock.patch.object(sup, "build_request", return_value=request),
            mock.patch.object(sup, "prepare_worker_workspace", worker_workspace.prepare_worker_workspace),
            mock.patch.object(sup, "start_worker_for_request",
                              side_effect=lambda *a, **k: launches.append(1) or (True, {}, {})),
            mock.patch.object(sup, "write_activity_log"),
            mock.patch.object(sup, "sync_dispatched_task_status", create=True),
        ):
            try:
                sup.process_queue(config, state)
            except Exception as exc:  # surfaced with context for iteration
                raise AssertionError(f"process_queue failed: {exc!r}") from exc
        return launches, state["queue"]["events"].get("evt-q", {})

    def test_process_queue_launches_owner_wip_through_block_guard_but_not_others(self) -> None:
        config, task = self._resume_fixture()
        self._dirty_owned_wip()
        before = self._snapshot()
        launches, record = self._run_process_queue(
            config, task, "Claude2", state={"worker_worktrees": {"leases": {}}}
        )
        self.assertEqual(launches, [1], record)
        self.assertEqual(self._snapshot(), before)
        # Reviewer: refused at preparation, never launched, WIP untouched.
        launches, record = self._run_process_queue(
            config, task, "Codex", state={"worker_worktrees": {"leases": {}}}
        )
        self.assertEqual(launches, [])
        self.assertEqual(record.get("status"), "pending")
        self.assertEqual(self._snapshot(), before)
        # Unrelated dirty file: refused.
        (self.worktree / "unrelated.py").write_text("# stray\n", encoding="utf-8")
        launches, record = self._run_process_queue(
            config, task, "Claude2", state={"worker_worktrees": {"leases": {}}}
        )
        self.assertEqual(launches, [])

    # -- exited same-owner writer (no reopen or scope amendment) -------------

    def _exited_fixture(self):
        config, task = self._resume_fixture()
        self._resume_fixture_intent = task["review_requeue_intent"]
        task = {k: v for k, v in task.items() if k != "review_requeue_intent"}

        def event(status="failed", **extra):
            return {"status": status, "intent": {
                "task_id": self.task_id, "task_generation": 1, "target_agent": "Claude2",
                "reason": worker_workspace.REASON_OWNED_IN_PROGRESS,
            }, **extra}

        state = {
            "workers": {},
            "queue": {"events": {
                "evt-0": event(
                    lease_owner="run-0", lease_released_at="2026-12-29T00:00:00Z",
                    lease_expires_at="2026-12-29T00:00:00Z",
                ),
                "evt-1": event("queued"),
            }},
            "worker_worktrees": {"leases": {self.task_id: {
                "task_id": self.task_id, "workspace_task_id": self.task_id,
                "repository_id": "pantheon", "branch": self.source_branch,
                "path": str(self.worktree), "source_root": str(self.repo),
                "base_ref": "origin/dev", "last_target_agent": "Claude2",
                "last_queue_event_id": "evt-0",
            }}},
        }
        self._dirty_owned_wip()
        self._git(self.worktree, "add", "scoped_service.py")
        (self.worktree / "scoped_service.py").write_text("unstaged\n", encoding="utf-8")
        (self.worktree / "docs" / "evidence" / "raw.bin").write_bytes(b"\xff\r\n\x00")
        return config, task, state

    def _worker(self, run="run-0", event="evt-0", **extra):
        return {
            "run_id": run, "queue_event_id": event, "task_id": self.task_id,
            "logical_agent_id": "Claude2", "status": "failed", **extra,
        }

    def _full_snapshot(self):
        return {**self._snapshot(), "index": self._git(self.worktree, "ls-files", "--stage")}

    def _assert_exit_resume_refused(self, config, task, state, agent="Claude2"):
        before = self._full_snapshot()
        lease = dict(state["worker_worktrees"]["leases"][self.task_id])
        archives = sorted(self.root.rglob("manifest.json"))
        (ok, error), _ = self._prepare(config, task, agent, state=state)
        self.assertFalse(ok, error)
        self.assertEqual(self._full_snapshot(), before)
        self.assertEqual(state["worker_worktrees"]["leases"][self.task_id], lease)
        self.assertEqual(sorted(self.root.rglob("manifest.json")), archives)

    def test_exited_owner_wip_is_preserved_then_resumed_once_per_content(self) -> None:
        config, task, state = self._exited_fixture()
        before = self._full_snapshot()
        (ok, error), _ = self._prepare(config, task, "Claude2", state=state)
        self.assertTrue(ok, error)
        self.assertEqual(self._full_snapshot(), before)
        lease = state["worker_worktrees"]["leases"][self.task_id]
        self.assertEqual(lease["last_queue_event_id"], "evt-1")
        archive = Path(lease["wip_resume"]["archive"])
        self.assertEqual((archive / "files" / "scoped_service.py").read_text(), "unstaged\n")
        self.assertIn("return 'wip'", (archive / "diff-staged.patch").read_text())
        self.assertEqual(
            (archive / "files" / "docs" / "evidence" / "raw.bin").read_bytes(), b"\xff\r\n\x00"
        )
        # Admitted but never launched: the same delivery is admitted again
        # without piling up archives of identical bytes.
        (ok, error), _ = self._prepare(config, task, "Claude2", state=state)
        self.assertTrue(ok, error)
        self.assertEqual(len(list(self.root.rglob("manifest.json"))), 1)
        # Once that delivery is running, it is the only writer.
        state["queue"]["events"]["evt-1"]["status"] = "started"
        (ok, _), _ = self._prepare(config, task, "Claude2", state=state)
        self.assertFalse(ok)
        self.assertEqual(self._full_snapshot(), before)

    def test_lost_lease_keeps_declared_review_notes_and_cleans_undeclared(self) -> None:
        name = f".orchestrator/reviews/{self.task_id}-owner-finalization.md"
        for shape, declared in itertools.product(
            ("untracked", "added then edited", "modified"), (name, ".orchestrator/reviews/", None),
        ):
            with self.subTest(shape=shape, declared=declared):
                self.setUp()
                self.addCleanup(self.doCleanups)
                config, task, state = self._exited_fixture()
                self._git(self.worktree, "reset", "-q", "--hard")
                self._git(self.worktree, "clean", "-qfd")
                note = self.worktree / name
                note.parent.mkdir(parents=True, exist_ok=True)
                if shape == "modified":
                    note.write_text("committed\n", encoding="utf-8")
                    self._git(self.worktree, "add", "-f", name)
                    self._git(self.worktree, "commit", "-qm", "note")
                note.write_text("only copy\n", encoding="utf-8")
                if shape == "added then edited":
                    self._git(self.worktree, "add", "-f", name)
                    note.write_text("only copy, edited\n", encoding="utf-8")
                expected = note.read_text(encoding="utf-8")
                index = self._git(self.worktree, "ls-files", "--stage")
                if declared:
                    task["artifacts"] = [*task["artifacts"], f"pantheon:{declared}"]
                state["queue"]["events"].pop("evt-1")
                state["worker_worktrees"]["leases"].clear()
                launches, record = self._run_process_queue(config, task, "Claude2", state=state)
                if declared:
                    self.assertEqual(launches, [])
                    self.assertEqual(record.get("status"), "pending")
                    self.assertEqual(note.read_text(encoding="utf-8"), expected)
                    self.assertEqual(self._git(self.worktree, "ls-files", "--stage"), index)
                else:
                    self.assertEqual(len(launches), 1, record)
                    self.assertEqual(self._git(self.worktree, "status", "--porcelain"), "")

    def test_dead_terminal_worker_record_proves_exit_for_a_queued_retry(self) -> None:
        config, task, state = self._exited_fixture()
        state["queue"]["events"]["evt-0"] = {
            **state["queue"]["events"]["evt-0"], "status": "queued", "lease_released_at": None,
        }
        state["workers"]["run-0"] = self._worker(status="retry_queued", pid=None)
        (ok, error), _ = self._prepare(config, task, "Claude2", state=state)
        self.assertTrue(ok, error)

    def test_live_or_unproven_writer_keeps_dirty_refusal(self) -> None:
        config, task, state = self._exited_fixture()
        events = state["queue"]["events"]
        finalized = dict(events["evt-0"])
        # Same card, same branch, expired lease: expiry is not proof of exit.
        events["evt-0"] = {**finalized, "status": "started", "lease_released_at": None}
        self._assert_exit_resume_refused(config, task, state)
        events["evt-0"] = {**finalized, "status": "queued", "lease_released_at": None}
        self._assert_exit_resume_refused(config, task, state)
        events["evt-0"] = finalized
        for worker in (
            {"status": "running"}, {"status": "stalled"}, {"status": "retry_backoff"},
            {"status": "failed", "pid": os.getpid()},
        ):
            state["workers"] = {"run-0": {
                "task_id": self.task_id, "queue_event_id": "evt-0", **worker,
            }}
            self._assert_exit_resume_refused(config, task, state)
        state["workers"] = {}
        holder = subprocess.Popen(["sleep", "30"], cwd=self.worktree)
        try:
            self._assert_exit_resume_refused(config, task, state)
        finally:
            holder.kill()
            holder.wait()

    def test_exit_resume_refuses_other_owner_scope_branch_or_git_state(self) -> None:
        config, task, state = self._exited_fixture()
        lease = state["worker_worktrees"]["leases"][self.task_id]
        self._assert_exit_resume_refused(config, task, state, agent="Codex")
        for change in (
            {"generation": 2}, {"waiting_for": "Human/Ops"}, {"artifacts": ["docs/evidence/"]},
        ):
            self._assert_exit_resume_refused(config, {**task, **change}, state)
        for field, value in (("branch", "task/OTHER"), ("last_target_agent", "Codex")):
            original, lease[field] = lease[field], value
            self._assert_exit_resume_refused(config, task, state)
            lease[field] = original
        gitdir = Path(self._git(self.worktree, "rev-parse", "--absolute-git-dir"))
        for marker in ("MERGE_HEAD", "index.lock"):
            (gitdir / marker).write_text(self.source_head + "\n", encoding="utf-8")
            self._assert_exit_resume_refused(config, task, state)
            (gitdir / marker).unlink()
        with mock.patch.object(worker_workspace, "_archive_dirty_worktree", return_value=None):
            self._assert_exit_resume_refused(config, task, state)
        self._git(self.worktree, "checkout", "-q", "-b", "wrong-branch")
        self._assert_exit_resume_refused(config, task, state)

    def test_process_queue_launches_exited_owner_once_through_block_guard(self) -> None:
        config, task, state = self._exited_fixture()
        before = self._full_snapshot()
        launches, record = self._run_process_queue(config, task, "Claude2", state=state)
        self.assertEqual(launches, [1], record)
        self.assertEqual(self._full_snapshot(), before)

    def test_exit_resume_refuses_contradicting_branch_or_delivery_lease(self) -> None:
        config, task, state = self._exited_fixture()
        lease = state["worker_worktrees"]["leases"][self.task_id]
        lease["branch"] = self.source_branch + "-v2"
        self._assert_exit_resume_refused(config, task, state)
        lease["branch"] = self.source_branch
        (ok, error), _ = self._prepare(config, task, "Claude2", state=state)
        self.assertTrue(ok, error)
        # wip_resume names this event, but another run has since leased it.
        state["queue"]["events"]["evt-1"].update(status="pending", lease_owner="run-9")
        self._assert_exit_resume_refused(config, task, state)
        # An exited record of some other run does not prove that run-9 exited.
        state["workers"]["run-0"] = self._worker(event="evt-1")
        self._assert_exit_resume_refused(config, task, state)

    def _gitdir(self):
        return Path(self._git(self.worktree, "rev-parse", "--absolute-git-dir"))

    def test_process_using_private_gitdir_is_a_live_writer(self) -> None:
        config, task, state = self._exited_fixture()
        with (self._gitdir() / "index").open("r+b") as handle:
            holder = subprocess.Popen(["sleep", "30"], cwd=self.root, pass_fds=(handle.fileno(),))
        try:
            self._assert_exit_resume_refused(config, task, state)
        finally:
            holder.kill()
            holder.wait()

    def test_safety_refusal_never_falls_back_to_index_repair(self) -> None:
        config, task, state = self._exited_fixture()
        self._git(self.worktree, "reset", "-q", "--hard")
        self._git(self.worktree, "clean", "-qfd")
        # Only the index is behind: the ordinary refresh would repair this.
        entry = self._git(self.worktree, "ls-tree", "HEAD^", "scoped_service.py").split()
        self._git(self.worktree, "update-index", "--cacheinfo", f"{entry[0]},{entry[2]},scoped_service.py")
        holder = subprocess.Popen(["sleep", "30"], cwd=self.worktree)
        try:
            self._assert_exit_resume_refused(config, task, state)
            launches, _ = self._run_process_queue(config, task, "Claude2", state=state)
            self.assertEqual(launches, [])
        finally:
            holder.kill()
            holder.wait()

    def test_hidden_changes_and_index_override_are_refused(self) -> None:
        config, task, state = self._exited_fixture()
        for flag in ("assume-unchanged", "skip-worktree"):
            self._git(self.worktree, "update-index", f"--{flag}", "unrelated.py")
            (self.worktree / "unrelated.py").write_text("hidden\n", encoding="utf-8")
            self._assert_exit_resume_refused(config, task, state)
            self._git(self.worktree, "update-index", f"--no-{flag}", "unrelated.py")
            self._git(self.worktree, "checkout", "-q", "--", "unrelated.py")
        other = str(self.root / "other-index")
        with mock.patch.dict(os.environ, {"GIT_INDEX_FILE": other}):
            self._git(self.worktree, "read-tree", "HEAD")
            (ok, _), _ = self._prepare(config, task, "Claude2", state=state)
        self.assertFalse(ok)
        self.assertFalse(list(self.root.rglob("manifest.json")))

    def _assert_change_after_archive_refused(self, mutate) -> None:
        config, task, state = self._exited_fixture()
        lease = dict(state["worker_worktrees"]["leases"][self.task_id])
        real = worker_workspace._preserve_owner_wip

        def preserve_then_mutate(*args):
            preserved = real(*args)
            mutate()
            return preserved

        with mock.patch.object(worker_workspace, "_preserve_owner_wip", preserve_then_mutate):
            (ok, error), _ = self._prepare(config, task, "Claude2", state=state)
        self.assertFalse(ok)
        self.assertIn("owner_wip_changed_before_refresh", error)
        self.assertEqual(state["worker_worktrees"]["leases"][self.task_id], lease)

    def test_out_of_scope_change_after_archive_is_refused(self) -> None:
        self._assert_change_after_archive_refused(
            lambda: (self.worktree / "unrelated.py").write_text("late\n", encoding="utf-8")
        )

    def test_branch_switch_after_archive_is_refused(self) -> None:
        self._assert_change_after_archive_refused(
            lambda: self._git(self.worktree, "checkout", "-q", "-b", "wrong-branch")
        )

    def test_damaged_archive_is_rebuilt_or_refused(self) -> None:
        config, task, state = self._exited_fixture()
        (ok, error), _ = self._prepare(config, task, "Claude2", state=state)
        self.assertTrue(ok, error)
        lease = state["worker_worktrees"]["leases"][self.task_id]
        damaged = Path(lease["wip_resume"]["archive"])
        (damaged / "diff-staged.patch").unlink()
        with mock.patch.object(worker_workspace, "_archive_dirty_worktree", return_value=None):
            self._assert_exit_resume_refused(config, task, state)
        (ok, error), _ = self._prepare(config, task, "Claude2", state=state)
        self.assertTrue(ok, error)
        rebuilt = Path(state["worker_worktrees"]["leases"][self.task_id]["wip_resume"]["archive"])
        self.assertNotEqual(rebuilt, damaged)
        self.assertIn("return 'wip'", (rebuilt / "diff-staged.patch").read_text())

    def test_wip_over_archive_budget_is_refused_before_copying(self) -> None:
        config, task, state = self._exited_fixture()
        for limit in ("archive_max_file_bytes", "archive_max_total_bytes"):
            cleanup = {**config["worker_worktree_cleanup"], limit: 4}
            self._assert_exit_resume_refused(
                {**config, "worker_worktree_cleanup": cleanup}, task, state
            )

    def _assert_no_launch_untouched(self, config, task, state) -> None:
        """Real process_queue: nothing launched, lease, index and files intact."""
        before = self._full_snapshot()
        lease = dict(state["worker_worktrees"]["leases"][self.task_id])
        launches, record = self._run_process_queue(config, task, "Claude2", state=state)
        self.assertEqual(launches, [], record)
        self.assertEqual(self._full_snapshot(), before)
        self.assertEqual(state["worker_worktrees"]["leases"][self.task_id], lease)

    def _only_index_behind(self):
        self._git(self.worktree, "reset", "-q", "--hard")
        self._git(self.worktree, "clean", "-qfd")
        entry = self._git(self.worktree, "ls-tree", "HEAD^", "scoped_service.py").split()
        self._git(self.worktree, "update-index", "--cacheinfo", f"{entry[0]},{entry[2]},scoped_service.py")

    def test_refused_resume_never_repairs_the_index(self) -> None:
        config, task, state = self._exited_fixture()
        self._only_index_behind()
        self._assert_no_launch_untouched(config, {**task, "artifacts": ["docs/evidence/"]}, state)
        lease = state["worker_worktrees"]["leases"][self.task_id]
        lease["last_target_agent"] = "Codex"
        self._assert_no_launch_untouched(config, task, state)
        lease["last_target_agent"] = "Claude2"
        with mock.patch.object(worker_workspace, "_archive_dirty_worktree", return_value=None):
            self._assert_no_launch_untouched(config, task, state)

    def test_clean_tree_with_live_writer_or_unfinished_merge_is_not_launched(self) -> None:
        config, task, state = self._exited_fixture()
        self._git(self.worktree, "reset", "-q", "--hard")
        self._git(self.worktree, "clean", "-qfd")
        holder = subprocess.Popen(["sleep", "30"], cwd=self.worktree)
        try:
            self._assert_no_launch_untouched(config, task, state)
        finally:
            holder.kill()
            holder.wait()
        (self._gitdir() / "MERGE_HEAD").write_text(self.source_head + "\n", encoding="utf-8")
        self._assert_no_launch_untouched(config, task, state)

    def test_requeued_record_is_not_proof_of_never_launched(self) -> None:
        config, task, state = self._exited_fixture()
        (ok, error), _ = self._prepare(config, task, "Claude2", state=state)
        self.assertTrue(ok, error)
        record = state["queue"]["events"]["evt-1"]
        record.update(status="started", run_id="run-9", lease_owner="run-9")
        worker_workspace._supervisor_module()._reset_queue_record_for_redispatch(
            record, reason="boot reconciliation"
        )
        self._assert_exit_resume_refused(config, task, state)

    def test_exit_record_of_another_run_proves_nothing(self) -> None:
        config, task, state = self._exited_fixture()
        state["queue"]["events"]["evt-0"] = {
            "status": "queued", "run_id": "run-9",
            "intent": state["queue"]["events"]["evt-0"]["intent"],
        }
        state["workers"]["run-0"] = self._worker()
        self._assert_exit_resume_refused(config, task, state)

    def test_backslash_name_cannot_alias_an_artifact_path(self) -> None:
        config, task, state = self._exited_fixture()
        (self.worktree / "docs\\evidence\\new.json").write_text("stray\n", encoding="utf-8")
        self._git(self.worktree, "add", "docs\\evidence\\new.json")
        self._assert_exit_resume_refused(config, task, state)

    def test_inconsistent_archive_manifest_is_rebuilt_from_the_checkout(self) -> None:
        config, task, state = self._exited_fixture()
        (ok, error), _ = self._prepare(config, task, "Claude2", state=state)
        self.assertTrue(ok, error)

        def omit_raw(manifest):
            for key in ("file_checksums", "file_modes"):
                del manifest[key]["docs/evidence/raw.bin"]
            manifest["deleted_files"].append("docs/evidence/raw.bin")
            return manifest

        for damage in (omit_raw, lambda m: [], lambda m: {**m, "file_checksums": None}):
            lease = state["worker_worktrees"]["leases"][self.task_id]
            archive = Path(lease["wip_resume"]["archive"])
            path = archive / "manifest.json"
            path.write_text(json.dumps(damage(json.loads(path.read_text()))), encoding="utf-8")
            (ok, error), _ = self._prepare(config, task, "Claude2", state=state)
            self.assertTrue(ok, error)
            rebuilt = state["worker_worktrees"]["leases"][self.task_id]["wip_resume"]["archive"]
            self.assertNotEqual(Path(rebuilt), archive)
            self.assertTrue((Path(rebuilt) / "files" / "docs" / "evidence" / "raw.bin").is_file())

    def test_old_content_and_patches_count_against_archive_limits(self) -> None:
        config, task, state = self._exited_fixture()
        large = self.worktree / "docs" / "evidence" / "large.txt"
        large.write_text("x\n" * 32768, encoding="utf-8")
        self._git(self.worktree, "add", "docs/evidence/large.txt")
        self._git(self.worktree, "commit", "-q", "-m", "large", "--", "docs/evidence/large.txt")
        large.unlink()
        both = {"archive_max_file_bytes": 4096, "archive_max_total_bytes": 4096}
        for limits in (both, {"archive_max_total_bytes": 4096}):
            cleanup = {**config["worker_worktree_cleanup"], **limits}
            self._assert_exit_resume_refused(
                {**config, "worker_worktree_cleanup": cleanup}, task, state
            )

    def test_archive_failing_verification_is_not_left_behind(self) -> None:
        config, task, state = self._exited_fixture()
        with mock.patch.object(worker_workspace, "_owner_archive_matches", return_value=False):
            self._assert_exit_resume_refused(config, task, state)
            self._assert_exit_resume_refused(config, task, state)

    def test_unreadable_holder_of_a_wip_file_is_not_an_exited_writer(self) -> None:
        config, task, state = self._exited_fixture()
        with (self.worktree / "scoped_service.py").open("r+b") as held:
            with ReviewIndexLockTests.nondumpable(self, held.fileno()):
                held.close()
                self._assert_no_launch_untouched(config, task, state)

    def test_unreadable_bystander_does_not_block_resume(self) -> None:
        config, task, state = self._exited_fixture()
        with ReviewIndexLockTests.nondumpable(self):
            launches, record = self._run_process_queue(config, task, "Claude2", state=state)
        self.assertEqual(launches, [1], record)

    def test_clean_tree_with_live_old_worker_is_not_launched(self) -> None:
        config, task, state = self._exited_fixture()
        self._git(self.worktree, "reset", "-q", "--hard")
        self._git(self.worktree, "clean", "-qfd")
        holder = subprocess.Popen(["sleep", "30"], cwd=self.root)
        try:
            state["workers"]["run-0"] = self._worker(
                pid=holder.pid, workspace_path=str(self.worktree),
            )
            self._assert_no_launch_untouched(config, task, state)
        finally:
            holder.kill()
            holder.wait()

    def test_contradicting_worker_record_is_not_exit_evidence(self) -> None:
        config, task, state = self._exited_fixture()
        events = state["queue"]["events"]
        finalized = dict(events["evt-0"])
        unreleased = {**finalized, "status": "queued", "lease_released_at": None}
        for record in (unreleased, finalized):
            events["evt-0"] = record
            for conflict in (
                {"task_id": "OTHER"}, {"logical_agent_id": "Codex"}, {"run_id": "run-9"},
                {"queue_event_id": "evt-9"},
            ):
                state["workers"] = {"run-0": self._worker(
                    workspace_path=str(self.worktree), **conflict,
                )}
                self._assert_no_launch_untouched(config, task, state)

    def test_every_unreleased_event_needs_its_own_exit_proof(self) -> None:
        config, task, state = self._exited_fixture()
        state["workers"]["run-0"] = self._worker()
        for runs in ({"lease_owner": "run-0", "run_id": "run-9"}, {"lease_owner": "run-0"}):
            state["queue"]["events"]["evt-1"] = {
                "status": "pending", "intent": state["queue"]["events"]["evt-0"]["intent"], **runs,
            }
            self._assert_no_launch_untouched(config, task, state)

    def test_archive_damaged_before_lease_is_not_launched(self) -> None:
        config, task, state = self._exited_fixture()
        real = worker_workspace._preserve_owner_wip

        def preserve_then_damage(*args):
            preserved = real(*args)
            (Path(preserved["archive"]) / "diff-staged.patch").unlink()
            return preserved

        with mock.patch.object(worker_workspace, "_preserve_owner_wip", preserve_then_damage):
            self._assert_no_launch_untouched(config, task, state)

    def test_change_during_context_handling_is_not_launched(self) -> None:
        config, task, state = self._exited_fixture()
        lease = dict(state["worker_worktrees"]["leases"][self.task_id])

        def materialize(*args):
            (self.worktree / "unrelated.py").write_text("late\n", encoding="utf-8")
            return []

        with mock.patch.object(worker_workspace, "materialize_worker_context_files", materialize):
            launches, record = self._run_process_queue(config, task, "Claude2", state=state)
        self.assertEqual(launches, [], record)
        self.assertEqual(state["worker_worktrees"]["leases"][self.task_id], lease)

    def test_fast_forward_that_would_restate_wip_is_skipped(self) -> None:
        config, task, state = self._exited_fixture()
        upstream = self.root / "upstream"
        self._git(self.repo, "worktree", "add", "--detach", str(upstream), self.source_head)
        (upstream / "scoped_service.py").write_text(
            self._git(self.worktree, "show", ":scoped_service.py") + "\n", encoding="utf-8")
        self._git(upstream, "commit", "-qam", "upstream takes the staged content")
        base = self._git(upstream, "rev-parse", "HEAD")
        self._git(self.repo, "worktree", "remove", "--force", str(upstream))
        for ref in ("refs/heads/dev", "refs/remotes/origin/dev"):
            self._git(self.repo, "update-ref", ref, base)
        before = self._full_snapshot()
        launches, record = self._run_process_queue(config, task, "Claude2", state=state)
        self.assertEqual(launches, [1], record)
        self.assertEqual(self._full_snapshot(), before)

    def _advance_base(self, name, content="upstream\n"):
        upstream = self.root / "upstream"
        self._git(self.repo, "worktree", "add", "--detach", str(upstream), self.source_head)
        path = upstream / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        self._git(upstream, "add", "-f", name)
        self._git(upstream, "commit", "-qm", "upstream adds a path")
        base = self._git(upstream, "rev-parse", "HEAD")
        self._git(self.repo, "worktree", "remove", "--force", str(upstream))
        for ref in ("refs/heads/dev", "refs/remotes/origin/dev"):
            self._git(self.repo, "update-ref", ref, base)

    def _ignored_file(self, name="docs/evidence/local.bin"):
        exclude = Path(self._git(self.worktree, "rev-parse", "--git-path", "info/exclude"))
        exclude = self.worktree / exclude
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text(name + "\n", encoding="utf-8")
        path = self.worktree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("local wip\n", encoding="utf-8")
        return path

    def test_ordinary_refresh_keeps_ignored_content_on_an_incoming_path(self) -> None:
        for ignored, incoming in (
            ("docs/evidence/local.bin", "docs/evidence/local.bin"),
            ("docs/evidence/local.bin", "docs/evidence/local.bin/child"),
            ("docs/evidence/cache/local.bin", "docs/evidence/cache"),
            ("docs/evidence/local.bin", "upstream.txt"),
        ):
            with self.subTest(incoming=incoming):
                self.doCleanups()
                self.setUp()
                config, task = self._resume_fixture()
                local = self._ignored_file(ignored)
                self._git(self.repo, "config", "merge.autoStash", "true")
                self._advance_base(incoming)
                head = self._git(self.worktree, "rev-parse", "HEAD")
                launches, record = self._run_process_queue(
                    config, task, "Claude2", state={"worker_worktrees": {"leases": {}}},
                )
                collides = incoming != "upstream.txt"
                self.assertEqual(launches, [] if collides else [1], record)
                self.assertEqual(local.read_text(), "local wip\n")
                self.assertEqual(
                    self._git(self.worktree, "rev-parse", "HEAD") == head, collides,
                )

    def test_branch_switched_after_the_judgement_is_not_fast_forwarded(self) -> None:
        config, task, state = self._exited_fixture()
        self._advance_base("upstream.txt")
        real = worker_workspace._fast_forward_would_alter_wip

        def switch(*args, **kwargs):
            result = real(*args, **kwargs)
            self._git(self.worktree, "switch", "-qc", "task/UNRELATED")
            return result

        head = self._git(self.worktree, "rev-parse", "HEAD")
        with mock.patch.object(worker_workspace, "_fast_forward_would_alter_wip", switch):
            (ok, error), _ = self._prepare(config, task, "Claude2", state=state)
        self.assertFalse(ok, error)
        self.assertEqual(self._git(self.worktree, "rev-parse", "HEAD"), head)
        self.assertFalse((self.worktree / "upstream.txt").exists())

    def test_fast_forward_never_overwrites_ignored_content(self) -> None:
        # Same path, a directory where the file is, and a file where its
        # parent directory is.
        for ignored, incoming in (
            ("docs/evidence/local.bin", "docs/evidence/local.bin"),
            ("docs/evidence/local.bin", "docs/evidence/local.bin/child"),
            ("docs/evidence/cache/local.bin", "docs/evidence/cache"),
        ):
            with self.subTest(incoming=incoming):
                self.setUp()
                config, task, state = self._exited_fixture()
                local = self._ignored_file(ignored)
                self._advance_base(incoming)
                before = self._full_snapshot()
                launches, record = self._run_process_queue(config, task, "Claude2", state=state)
                self.assertEqual(launches, [1], record)
                self.assertEqual(local.read_text(encoding="utf-8"), "local wip\n")
                self.assertEqual(self._full_snapshot(), before)
                self.assertEqual(self._git(self.worktree, "rev-parse", "HEAD"), self.source_head)

    def test_unreadable_holder_of_an_unlisted_file_is_not_an_exited_writer(self) -> None:
        config, task, state = self._exited_fixture()
        local = self._ignored_file()
        exclude = self.worktree / self._git(self.worktree, "rev-parse", "--git-path", "info/exclude")
        with exclude.open("a", encoding="utf-8") as handle:
            handle.write("docs/evidence/nested/\n")
        nested = self.worktree / "docs" / "evidence" / "nested"
        nested.mkdir()
        self._git(nested, "init", "-q")
        (nested / "inner.txt").write_text("nested\n", encoding="utf-8")
        for path in (local, nested / "inner.txt"):
            with self.subTest(path=path.name), path.open("r+b") as held:
                with ReviewIndexLockTests.nondumpable(self, held.fileno()):
                    held.close()
                    self._assert_no_launch_untouched(config, task, state)

    def test_conflicting_retry_and_approval_parents_prove_nothing(self) -> None:
        config, task, state = self._exited_fixture()
        state["queue"]["events"]["evt-0"] = {
            "status": "queued", "intent": state["queue"]["events"]["evt-0"]["intent"],
            "approval_parent_run_id": "run-new", "retry_parent_run_id": "run-old",
        }
        state["workers"]["run-old"] = self._worker("run-old", status="retry_queued")
        self._assert_no_launch_untouched(config, task, state)

    def test_worker_record_for_another_checkout_is_not_exit_evidence(self) -> None:
        config, task, state = self._exited_fixture()
        events = state["queue"]["events"]
        events["evt-0"] = {**events["evt-0"], "status": "queued", "lease_released_at": None}
        for field in (
            "workspace_path", "workspace_branch", "workspace_repository_id",
            "workspace_source_root",
        ):
            with self.subTest(field=field):
                state["workers"] = {"run-0": self._worker(**{field: str(self.root / "other")})}
                self._assert_no_launch_untouched(config, task, state)

    def test_refused_admissions_do_not_pile_up_archives(self) -> None:
        config, task, state = self._exited_fixture()
        stray = self.worktree / "unrelated.py"
        original = stray.read_text(encoding="utf-8")

        def late_write(*args):
            stray.write_text("late\n", encoding="utf-8")
            return []

        with mock.patch.object(worker_workspace, "materialize_worker_context_files", late_write):
            for _ in range(2):
                launches, record = self._run_process_queue(config, task, "Claude2", state=state)
                self.assertEqual(launches, [], record)
                stray.write_text(original, encoding="utf-8")
        self.assertEqual(len(list(self.root.rglob("manifest.json"))), 1)

    def _assert_alias_writer_refused(self, script):
        config, task, state = self._exited_fixture()
        target = self.worktree / "scoped_service.py"
        alias = self.root / "alias"
        os.link(target, alias)
        outside = self.root / "outside"
        outside.write_text("unrelated\n", encoding="utf-8")
        for path, related in ((outside, False), (alias, True)):
            writer = subprocess.Popen(
                [sys.executable, "-c", script, str(path)], cwd=self.root,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            )
            try:
                self.assertEqual(writer.stdout.readline(), b"ready\n")
                if related:
                    self._assert_no_launch_untouched(config, task, state)
                    writer.communicate(b"go\n", timeout=30)
                    self.assertEqual(target.read_bytes()[:1], b"Y")
                else:
                    # An unrelated process of the same kind does not block.
                    alias.unlink()
                    launches, record = self._run_process_queue(
                        config, task, "Claude2", state=copy.deepcopy(state))
                    self.assertEqual(launches, [1], record)
                    os.link(target, alias)
            finally:
                writer.kill()
                writer.communicate()

    def test_hard_link_writer_outside_the_tree_is_a_live_writer(self) -> None:
        self._assert_alias_writer_refused(
            "import sys\n"
            "f = open(sys.argv[1], 'r+b', buffering=0)\n"
            "print('ready', flush=True)\n"
            "sys.stdin.readline()\n"
            "f.write(b'Y')\n"
        )

    def test_shared_mapping_without_a_descriptor_is_a_live_writer(self) -> None:
        # CPython's mmap keeps its own descriptor, so call mmap(2) directly.
        self._assert_alias_writer_refused(
            "import ctypes, os, sys\n"
            "libc = ctypes.CDLL(None)\n"
            "libc.mmap.restype = ctypes.c_void_p\n"
            "libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,"
            " ctypes.c_int, ctypes.c_int, ctypes.c_long]\n"
            "fd = os.open(sys.argv[1], os.O_RDWR)\n"
            "address = libc.mmap(None, 1, 3, 1, fd, 0)\n"
            "os.close(fd)\n"
            "print('ready', flush=True)\n"
            "sys.stdin.readline()\n"
            "ctypes.memmove(address, b'Y', 1)\n"
        )

    def _assert_every_entry_refuses(self, mutate):
        for requeue in (False, True):
            with self.subTest(requeue=requeue):
                self.setUp()
                config, task, state = self._exited_fixture()
                if requeue:
                    task["review_requeue_intent"] = self._resume_fixture_intent
                mutate(state)
                self._assert_no_launch_untouched(config, task, state)

    def test_contradicting_or_unproven_prior_delivery_refuses_every_entry(self) -> None:
        def event(state):
            return state["queue"]["events"]["evt-0"]

        def worker(state, **extra):
            state["workers"]["run-0"] = self._worker(**extra)

        def unproven(field):
            def mutate(state):
                state["queue"]["events"]["evt-0"] = {
                    "status": "queued", "intent": event(state)["intent"],
                    field: "2026-12-29T00:00:00Z",
                }
            return mutate

        cases = {
            "intent agent": lambda s: event(s)["intent"].update(target_agent="Codex"),
            "worker agent": lambda s: worker(s, logical_agent_id="Codex"),
            "snapshot agent": lambda s: worker(
                s, request_snapshot={"metadata": {"logical_agent_id": "Codex"}}),
            "other card": lambda s: event(s)["intent"].update(metadata={"task": {"id": "OTHER"}}),
            "run conflict": lambda s: event(s).update(run_id="run-9"),
            "requeued": unproven("requeued_at"),
            "acquired": unproven("lease_acquired_at"),
            "running elsewhere": lambda s: s["workers"].update({"run-7": {
                "task_id": "OTHER", "status": "running",
                "request_snapshot": {"metadata": {"workspace_path": str(self.worktree)}},
            }}),
            "snapshot string": lambda s: worker(s, request_snapshot="broken"),
            "metadata list": lambda s: worker(s, request_snapshot={"metadata": ["broken"]}),
            "intent metadata list": lambda s: event(s)["intent"].update(metadata=["broken"]),
        }
        for name, mutate in cases.items():
            with self.subTest(case=name):
                self._assert_every_entry_refuses(mutate)

    def test_consistent_prior_delivery_is_admitted_by_both_entries(self) -> None:
        for requeue in (False, True):
            with self.subTest(requeue=requeue):
                self.setUp()
                config, task, state = self._exited_fixture()
                if requeue:
                    task["review_requeue_intent"] = self._resume_fixture_intent
                state["workers"]["run-0"] = self._worker(
                    agent_id="claude2-slot-2", logical_agent_id="Claude2",
                    request_snapshot={"agent_id": "claude2-slot-2", "metadata": {
                        "logical_agent_id": "Claude2", "workspace_path": str(self.worktree),
                        "task": {"id": self.task_id},
                    }},
                )
                launches, record = self._run_process_queue(config, task, "Claude2", state=state)
                self.assertEqual(launches, [1], record)

    def test_hidden_submodule_changes_are_refused(self) -> None:
        for nested in (False, True):
            with self.subTest(nested=nested):
                self.setUp()
                config, task, state = self._exited_fixture()
                lean = self.worktree / "lean"
                lean.mkdir()
                repos = [lean]
                if nested:
                    repos.append(lean / "inner")
                    repos[-1].mkdir()
                for repo in reversed(repos):
                    self._git(repo, "init", "-q")
                    (repo / "engine.py").write_text("base\n", encoding="utf-8")
                    self._git(repo, "add", ".")
                    self._git(repo, "-c", "user.name=Test", "-c", "user.email=t@example.com",
                              "commit", "-qm", "base")
                    self._git(repo, "config", "diff.ignoreSubmodules", "all")
                # Commit only the gitlink, keeping the fixture's staged WIP staged.
                head = self._git(lean, "rev-parse", "HEAD")
                staged = self._git(self.worktree, "rev-parse", ":scoped_service.py")
                self._git(self.worktree, "reset", "-q", "--", "scoped_service.py")
                self._git(self.worktree, "update-index", "--add", "--cacheinfo", f"160000,{head},lean")
                self._git(self.worktree, "commit", "-qm", "add gitlink")
                self._git(self.worktree, "update-index", "--cacheinfo",
                          f"100644,{staged},scoped_service.py")
                self._git(self.worktree, "config", "diff.ignoreSubmodules", "all")
                (repos[-1] / "engine.py").write_text("unauthorized\n", encoding="utf-8")
                self._assert_no_launch_untouched(config, task, state)

    def test_archive_damaged_by_this_admission_is_removed_but_older_ones_kept(self) -> None:
        config, task, state = self._exited_fixture()
        real = worker_workspace._preserve_owner_wip
        damaged = []

        def preserve_then_damage(*args):
            preserved = real(*args)
            damaged.append(Path(preserved["archive"]))
            (damaged[-1] / "diff-staged.patch").unlink()
            return preserved

        with mock.patch.object(worker_workspace, "_preserve_owner_wip", preserve_then_damage):
            for _ in range(2):
                self._assert_no_launch_untouched(config, task, state)
            self.assertEqual(list(self.root.rglob("manifest.json")), [])
        # A reused archive is not this call's copy, so it stays for inspection.
        (ok, error), _ = self._prepare(config, task, "Claude2", state=state)
        self.assertTrue(ok, error)
        with mock.patch.object(worker_workspace, "_preserve_owner_wip", preserve_then_damage):
            self._assert_no_launch_untouched(config, task, state)
        self.assertTrue((damaged[-1] / "manifest.json").exists())

    # -- exited writer through planner -> reservation -> process_queue -------

    def _planned_exit_resume(self, corrupt=None, *, requeue=False, lease_kept=True):
        """One real plan/reserve/process round in a fresh checkout."""
        import contextlib
        self.doCleanups()
        self.setUp()
        sup, ts, config, task = self._real_flow_fixture()
        config["worker_worktrees"] = {"root": str(self.root / "worktrees")}
        _, _, state = self._exited_fixture()
        del state["queue"]["events"]["evt-1"]
        if not requeue:
            del task["review_requeue_intent"]
        self._write_status(config, task)
        state = ts.with_healthy_delivery_health(config, state)
        before, launches = self._full_snapshot(), []
        with contextlib.ExitStack() as stack:
            for patcher in self._flow_patches(sup, launches):
                stack.enter_context(patcher)
            plan = sup.build_dispatch_plan(
                config, state, {"tasks": [task]}, [], live_total=0, activity_events=[]
            )
            self.assertTrue(sup.reserve_dispatch_plan(config, state, plan, activity_events=[]))
            if corrupt:
                corrupt(state)
            lease = dict(state["worker_worktrees"]["leases"].get(self.task_id) or {})
            sup.process_queue(config, state)
        if not launches and lease_kept:
            self.assertEqual(state["worker_worktrees"]["leases"][self.task_id], lease)
        return launches, before, state

    def test_writer_in_another_checkout_of_the_card_blocks_dispatch(self) -> None:
        def tree(suffix):
            path = self.root / "worktrees" / f"card{suffix}"
            path.parent.mkdir(exist_ok=True)
            return path

        def split(written, used, *, lease="cleared", writer=True):
            def corrupt(state):
                self._git(self.worktree, "stash", "push", "-u")
                if written:
                    self._git(self.worktree, "switch", "-qc", self.source_branch + written)
                moved = tree(written or "-base")
                self._git(self.repo, "worktree", "move", str(self.worktree), str(moved))
                if used:
                    self._git(
                        self.repo, "worktree", "add", "-qb", self.source_branch + used,
                        str(tree(used)), self.source_head,
                    )
                leases = state["worker_worktrees"]["leases"]
                row = dict(leases[self.task_id], branch=self.source_branch + (used or ""))
                if lease == "kept":
                    row["path"] = str(tree(used))
                    leases[self.task_id] = row
                else:
                    # A restart loses the records, not the registrations.
                    state["workers"].clear()
                    del state["queue"]["events"]["evt-0"]
                    leases.clear()
                if lease == "bound":
                    for record in state["queue"]["events"].values():
                        record["intent"]["metadata"]["workspace_path"] = str(tree(used))
                if writer:
                    self._hold_wip_writer(cwd=moved)
            return corrupt

        cases = (
            ("-v2", "", {}),
            ("", "-v2", {"lease": "kept"}),
            ("-v3", "-v2", {"lease": "kept"}),
            ("-v3", "-v2", {}),
            ("", "-v2", {"lease": "bound"}),
        )
        for requeue, (written, used, extra) in itertools.product((False, True), cases):
            with self.subTest(written=written, used=used, requeue=requeue, **extra):
                launches, _, _ = self._planned_exit_resume(
                    split(written, used, **extra), requeue=requeue, lease_kept=False,
                )
                self.assertEqual(launches, [])
        for written, used, extra in cases:
            with self.subTest("no writer", written=written, used=used, **extra):
                launches, _, state = self._planned_exit_resume(
                    split(written, used, writer=False, **extra), lease_kept=False,
                )
                self.assertEqual(launches, [1], state["queue"]["events"])

    def test_writer_under_a_numbered_gitdir_of_the_card_blocks_dispatch(self) -> None:
        def numbered(*, writer=True, branch=None):
            def corrupt(state):
                self._git(self.worktree, "stash", "push", "-u")
                self._git(self.worktree, "switch", "-q", "--detach")
                slug = worker_workspace._task_id_slug(self.task_id)
                default = self.root / "worktrees" / "pantheon" / slug
                self._git(self.repo, "worktree", "add", "-q", "--detach", str(default))
                self._git(self.repo, "worktree", "move", str(default), str(
                    default.with_name("prior")))
                # The default path again: Git numbers the new private gitdir.
                self._git(self.repo, "worktree", "add", "-q", str(default), self.source_branch)
                gitdir = Path(self._git(default, "rev-parse", "--absolute-git-dir"))
                self.assertEqual(gitdir.name, f"{slug}1")
                if writer:
                    self._hold_wip_writer(cwd=default)
                self._git(default, "switch", "-qc", branch or "task/OTHER-111")
                self._git(self.repo, "worktree", "move", str(default), str(
                    default.with_name("moved")))
                state["workers"].clear()
                del state["queue"]["events"]["evt-0"]
                state["worker_worktrees"]["leases"].clear()
            return corrupt

        for requeue in (False, True):
            with self.subTest(requeue=requeue):
                launches, _, _ = self._planned_exit_resume(
                    numbered(), requeue=requeue, lease_kept=False,
                )
                self.assertEqual(launches, [])
        with self.subTest("no writer"):
            launches, _, state = self._planned_exit_resume(
                numbered(writer=False), lease_kept=False,
            )
            self.assertEqual(launches, [1], state["queue"]["events"])
        # The branch of a card called <slug>1 proves nothing about the writer.
        for requeue, suffix in ((False, "1"), (True, "1-v2")):
            with self.subTest("branch named like the gitdir", requeue=requeue):
                launches, _, _ = self._planned_exit_resume(
                    lambda state: numbered(branch=self.source_branch + suffix)(state),
                    requeue=requeue, lease_kept=False,
                )
                self.assertEqual(launches, [])
            with self.subTest("no writer on that branch", requeue=requeue):
                launches, _, state = self._planned_exit_resume(
                    lambda state: numbered(
                        writer=False, branch=self.source_branch + suffix)(state),
                    requeue=requeue, lease_kept=False,
                )
                self.assertEqual(launches, [1], state["queue"]["events"])

    def _at_archive_compare(self, call, action):
        real, calls = worker_workspace._owner_archive_matches, []

        def compare(*args):
            calls.append(1)
            if len(calls) == call:
                action()
            return real(*args)

        return mock.patch.object(worker_workspace, "_owner_archive_matches", compare)

    def test_writer_appearing_inside_the_last_scan_is_not_leased(self) -> None:
        real = worker_workspace.materialize_worker_context_files
        for requeue, hook in itertools.product(
            (False, True), ("_lease_every_file", "_checkout_stamp"),
        ):
            last = None
            # The first round is the control: it launches, and counts the scans.
            for change in (None, *_UNSEEN_BY_STAMPS):
                written, leased, calls = [], {}, []

                def materialize(config, request, path):
                    result = real(config, request, path)
                    written.append(1)
                    return result

                def capture(state):
                    leased.update(state=state, lease=copy.deepcopy(
                        state["worker_worktrees"]["leases"][self.task_id]
                    ))

                def counted(*args, _real=getattr(worker_workspace, hook), change=change, **kwargs):
                    if written and Path(args[0]).resolve() == self.worktree.resolve():
                        calls.append(1)
                        if change and len(calls) == last:
                            _start_unseen_writer(self, self.worktree, change)
                    return _real(*args, **kwargs)

                with self.subTest(change, requeue=requeue, hook=hook), mock.patch.object(
                    worker_workspace, "materialize_worker_context_files", materialize
                ), mock.patch.object(worker_workspace, hook, counted):
                    launches, _, _ = self._planned_exit_resume(
                        capture, requeue=requeue, lease_kept=False,
                    )
                    if change is None:
                        last = len(calls)
                        self.assertEqual(launches, [1])
                        continue
                    self.assertGreaterEqual(len(calls), last)
                    self.assertEqual(launches, [])
                    self.assertEqual(
                        leased["state"]["worker_worktrees"]["leases"][self.task_id],
                        leased["lease"],
                    )

    def test_authority_or_writer_changed_after_context_is_not_leased(self) -> None:
        real = worker_workspace.materialize_worker_context_files
        seen: dict = {}

        def card(**fields):
            def change():
                status = json.loads(Path(seen["config"]["paths"]["status_file"]).read_text())
                next(t for t in status["tasks"] if t["id"] == self.task_id).update(fields)
                self._write_status(seen["config"], next(
                    t for t in status["tasks"] if t["id"] == self.task_id
                ))
            return change

        def writer():
            seen["state"]["workers"]["run-0"] = self._worker(logical_agent_id="Codex")

        def capture(state):
            seen["state"] = state

        for requeue in (False, True):
            for name, change in {
                "artifacts": card(artifacts=["docs/evidence/"]),
                "owner": card(owner="Codex"),
                "generation": card(generation=2),
                "blocked": card(status="blocked"),
                "prior writer": writer,
            }.items():
                def materialize(config, request, path, change=change):
                    result = real(config, request, path)
                    seen["config"] = config
                    change()
                    return result

                with self.subTest(name, requeue=requeue), mock.patch.object(
                    worker_workspace, "materialize_worker_context_files", materialize
                ):
                    launches, _, _ = self._planned_exit_resume(capture, requeue=requeue)
                    self.assertEqual(launches, [])

    def test_changed_or_unreadable_authority_moves_and_writes_nothing(self) -> None:
        def advance_base(state):
            seen["state"] = state
            other = self.root / "advance"
            self._git(self.repo, "worktree", "add", "-q", "--detach", str(other), self.source_head)
            (other / "unrelated.py").write_text("# advanced\n", encoding="utf-8")
            self._git(other, "commit", "-qam", "unrelated advance")
            self._git(self.repo, "update-ref", "refs/remotes/origin/dev",
                      self._git(other, "rev-parse", "HEAD"))

        def writer():
            seen["state"]["workers"]["run-9"] = self._worker(
                "run-9", logical_agent_id="Codex", status="running",
            )

        def owner():
            status = json.loads((self.root / "ai-status.json").read_text())
            card = next(t for t in status["tasks"] if t["id"] == self.task_id)
            card.update(owner="Codex")
            self._write_status(seen["config"], card)

        real_preserve = worker_workspace._preserve_owner_wip
        real_fixture = self._real_flow_fixture

        def fixture():
            result = real_fixture()
            seen["config"] = result[2]
            return result

        for change in (writer, owner):
            seen: dict = {}

            def preserve(*args, change=change):
                result = real_preserve(*args)
                change()
                return result

            with self.subTest(change.__name__), \
                    mock.patch.object(self, "_real_flow_fixture", fixture), \
                    mock.patch.object(worker_workspace, "_preserve_owner_wip", preserve):
                launches, before, _ = self._planned_exit_resume(advance_base)
                self.assertEqual(launches, [])
                self.assertEqual(self._full_snapshot(), before)
                self.assertFalse((self.worktree / ".orchestrator").exists())

        real_authority, real_load = worker_workspace._card_authority, worker_workspace.load_status
        calls: list = []

        def authority(config, task_id):
            calls.append(1)
            if len(calls) != 1 and len(calls) != last:
                return real_authority(config, task_id)
            with mock.patch.object(worker_workspace, "load_status", side_effect=RuntimeError("offline")):
                return real_authority(config, task_id)

        for last in (1, 2):
            calls.clear()
            with self.subTest("unreadable", last=last), \
                    mock.patch.object(worker_workspace, "_card_authority", authority):
                launches, before, _ = self._planned_exit_resume()
                self.assertEqual(launches, [])
                self.assertEqual(self._full_snapshot(), before)
        self.assertIs(worker_workspace.load_status, real_load)

    def test_lease_or_archive_changed_during_the_last_card_read_is_not_leased(self) -> None:
        real = worker_workspace._card_authority
        calls: list = []
        seen: dict = {}

        def count(config, task_id):
            calls.append(1)
            return real(config, task_id)

        with mock.patch.object(worker_workspace, "_card_authority", count):
            launches, _, _ = self._planned_exit_resume()
        self.assertEqual(launches, [1])
        last = len(calls)

        def rebind():
            leases = seen["state"]["worker_worktrees"]["leases"]
            leases[self.task_id] = dict(leases[self.task_id], last_target_agent="Codex")

        def damage():
            for path in self.root.rglob("files/scoped_service.py"):
                path.write_text("damaged\n")

        for change in (rebind, damage):
            calls.clear()

            def authority(config, task_id, change=change):
                result = count(config, task_id)
                if len(calls) == last:
                    change()
                return result

            with self.subTest(change.__name__), \
                    mock.patch.object(worker_workspace, "_card_authority", authority):
                launches, _, state = self._planned_exit_resume(
                    lambda state: seen.update(state=state), lease_kept=False,
                )
                self.assertEqual(len(calls), last)
                self.assertEqual(launches, [])
                lease = state["worker_worktrees"]["leases"][self.task_id]
                self.assertNotIn("wip_resume", lease)
                if change is rebind:
                    self.assertEqual(lease["last_target_agent"], "Codex")

    def test_checkout_changed_while_the_card_is_read_is_not_handed_over(self) -> None:
        real = worker_workspace._card_authority
        head: dict = {}

        def out_of_scope():
            (self.worktree / "unrelated.py").write_text("# concurrent\n", encoding="utf-8")

        for name, change in (("out_of_scope", out_of_scope), ("writer", self._hold_wip_writer)):
            for call, advance in ((2, False), (2, True), (3, True), (4, False), (4, True)):
                calls: list = []

                def authority(config, task_id, call=call, advance=advance, change=change):
                    calls.append(1)
                    if len(calls) == 1 and advance:
                        self._advance_base("advance.txt")
                    if len(calls) == call:
                        head["at_change"] = self._git(self.worktree, "rev-parse", "HEAD")
                        change()
                    return real(config, task_id)

                with self.subTest(name, call=call, advance=advance), \
                        mock.patch.object(worker_workspace, "_card_authority", authority):
                    launches, before, state = self._planned_exit_resume(lease_kept=False)
                    self.assertGreaterEqual(len(calls), call)
                    self.assertEqual(launches, [])
                    self.assertNotIn("wip_resume", state["worker_worktrees"]["leases"][self.task_id])
                    # Nothing moves after the change was made.
                    self.assertEqual(
                        self._git(self.worktree, "rev-parse", "HEAD"), head["at_change"],
                    )
                    if call == 2:
                        briefs = self.root.rglob(".orchestrator/worker-runtime/task-context/*")
                        self.assertEqual(list(briefs), [])

    def test_null_prior_delivery_is_refused_without_raising(self) -> None:
        launches, before, _ = self._planned_exit_resume(
            lambda state: state["queue"]["events"].update({"evt-0": None})
        )
        self.assertEqual(launches, [])
        self.assertEqual(self._full_snapshot(), before)

    def test_checkout_changed_during_last_archive_compare_is_not_leased(self) -> None:
        def hold_writer():
            holder = subprocess.Popen(
                [sys.executable, "-c",
                 "import sys; f = open(sys.argv[1], 'r+b'); print(flush=True); sys.stdin.read()",
                 "scoped_service.py"],
                cwd=self.worktree, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            )
            self.addCleanup(holder.communicate)
            holder.stdout.readline()

        def start_merge():
            path = self._git(self.worktree, "rev-parse", "--git-path", "MERGE_HEAD")
            (self.worktree / path).write_text(self.current_dev_sha + "\n", encoding="utf-8")

        launches, before, _ = self._planned_exit_resume()
        self.assertEqual(launches, [1])
        self.assertEqual(self._full_snapshot(), before)
        for name, action in {
            "live writer": hold_writer,
            "wrong branch": lambda: self._git(self.worktree, "switch", "-qc", "wrong"),
            "merge": start_merge,
        }.items():
            with self.subTest(name), self._at_archive_compare(2, action):
                launches, _, _ = self._planned_exit_resume()
                self.assertEqual(launches, [])

    def test_source_rewritten_during_compare_keeps_the_only_copy(self) -> None:
        for call in (1, 2):
            with self.subTest(call=call), self._at_archive_compare(
                call, lambda: (self.worktree / "scoped_service.py").write_text("newer\n"),
            ):
                launches, _, _ = self._planned_exit_resume()
                self.assertEqual(launches, [])
                self.assertEqual(
                    [p.read_text() for p in self.root.rglob("files/scoped_service.py")],
                    ["unstaged\n"],
                )

    def test_source_rewritten_while_the_card_is_read_keeps_the_only_copy(self) -> None:
        real, calls = worker_workspace._card_authority, []

        def authority(config, task_id):
            calls.append(1)
            if len(calls) == 4:
                (self.worktree / "scoped_service.py").write_text("newer\n")
                status = json.loads(Path(config["paths"]["status_file"]).read_text())
                card = next(t for t in status["tasks"] if t["id"] == task_id)
                card["owner"] = "Codex"
                self._write_status(config, card)
            return real(config, task_id)

        with mock.patch.object(worker_workspace, "_card_authority", authority):
            launches, _, _ = self._planned_exit_resume()
        self.assertGreaterEqual(len(calls), 4)
        self.assertEqual(launches, [])
        self.assertEqual(
            [p.read_text() for p in self.root.rglob("files/scoped_service.py")], ["unstaged\n"],
        )

    def test_lease_or_worker_changed_during_the_last_compare_is_not_leased(self) -> None:
        seen: dict = {}

        def worker():
            seen["state"]["workers"]["run-9"] = self._worker(
                "run-9", logical_agent_id="Codex", status="running",
            )

        def lease():
            seen["state"]["worker_worktrees"]["leases"][self.task_id]["last_target_agent"] = "Codex"

        for change in (worker, lease):
            with self.subTest(change.__name__), self._at_archive_compare(5, change):
                launches, _, _ = self._planned_exit_resume(
                    lambda state: seen.update(state=state), lease_kept=False,
                )
                self.assertEqual(launches, [])
                lease_row = seen["state"]["worker_worktrees"]["leases"][self.task_id]
                self.assertNotIn("wip_resume", lease_row)

    def test_unreadable_names_never_escape_the_queue(self) -> None:
        def stage_raw_name(state):
            folder = self.worktree / "docs" / "evidence"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / os.fsdecode(b"name-\xff")).write_bytes(b"raw\n")
            self._git(self.worktree, "add", "docs/evidence")

        self._planned_exit_resume(stage_raw_name, lease_kept=False)
        self.assertEqual(
            (self.worktree / "docs/evidence" / os.fsdecode(b"name-\xff")).read_bytes(), b"raw\n",
        )
        for error in (RuntimeError("probe"), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")):
            with self.subTest(type(error).__name__), mock.patch.object(
                worker_workspace, "_checkout_stamp", side_effect=error,
            ):
                launches, _, _ = self._planned_exit_resume(lease_kept=False)
                self.assertEqual(launches, [])

    def test_archive_damaged_after_it_was_verified_is_not_leased(self) -> None:
        real_verify = worker_workspace._verify_archive_payloads

        def drop_on(call):
            calls: list[int] = []

            def verify(archive_dir, manifest):
                result = real_verify(archive_dir, manifest)
                calls.append(1)
                if len(calls) == call:
                    (archive_dir / "diff-staged.patch").unlink()
                return result

            return mock.patch.object(worker_workspace, "_verify_archive_payloads", verify)

        for call in (1, 2):
            with self.subTest(call=call), drop_on(call):
                launches, before, _ = self._planned_exit_resume()
                self.assertEqual(launches, [])
                self.assertEqual(self._full_snapshot(), before)

    def test_prior_delivery_owner_and_generation_must_agree(self) -> None:
        def embed(**fields):
            return {"task": {"id": self.task_id, **fields}}

        def intent(**fields):
            return lambda state: state["queue"]["events"]["evt-0"]["intent"].update(fields)

        def snapshot(**fields):
            return lambda state: state["workers"].update({"run-0": self._worker(
                request_snapshot={"metadata": embed(**fields)},
            )})

        for requeue in (False, True):
            for name, corrupt in {
                "intent owner": intent(metadata=embed(owner="Codex")),
                "intent generation": intent(metadata=embed(generation=2)),
                "newer delivery": intent(task_generation=2),
                "worker owner": snapshot(owner="Codex"),
                "worker generation": snapshot(generation=2),
            }.items():
                with self.subTest(name, requeue=requeue):
                    launches, before, _ = self._planned_exit_resume(corrupt, requeue=requeue)
                    self.assertEqual(launches, [])
                    self.assertEqual(self._full_snapshot(), before)
            with self.subTest("agreeing", requeue=requeue):
                launches, _, _ = self._planned_exit_resume(
                    intent(metadata=embed(owner="Claude2", generation=1)), requeue=requeue,
                )
                self.assertEqual(launches, [1])

    def test_malformed_records_refuse_or_are_ignored_without_raising(self) -> None:
        def event(**record):
            return lambda state: state["queue"]["events"].update({"evt-bad": record})

        def leased(**fields):
            return lambda state: state["queue"]["events"]["evt-0"]["intent"].update(fields)

        def lease(state):
            state["worker_worktrees"]["leases"][self.task_id]["wip_resume"] = ["broken"]

        for name, corrupt, expected in (
            ("unrelated completed", event(status="completed", intent=["broken"]), [1]),
            ("unrelated reason", event(status="started", intent={
                "task_id": "OTHER", "reason": ["broken"]}), [1]),
            ("unknown task in flight", event(status="started", intent=["broken"]), []),
            ("own malformed", event(status="completed", intent={
                "task_id": self.task_id, "reason": ["broken"]}), []),
            ("wip_resume", lease, []),
            ("leased reason", leased(reason=["broken"]), []),
            ("leased agent", leased(target_agent=["broken"]), []),
        ):
            with self.subTest(name):
                launches, _, _ = self._planned_exit_resume(corrupt)
                self.assertEqual(launches, expected)

    def test_change_during_archive_compare_leaves_checkout_unadvanced(self) -> None:
        def upstream():
            self._advance_base("unrelated.py")

        def switch():
            self._git(self.worktree, "switch", "-qc", "wrong")

        def hard_link_writer():
            alias = self.root / "alias.py"
            os.link(self.worktree / "unrelated.py", alias)
            holder = subprocess.Popen(
                [sys.executable, "-c",
                 "import sys; f = open(sys.argv[1], 'r+b'); print(flush=True); sys.stdin.read()",
                 str(alias)],
                cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            )
            self.addCleanup(holder.communicate)
            holder.stdout.readline()

        for name, action, expected in (
            ("quiet", lambda: None, [1]),
            ("wrong branch", switch, []),
            ("hard link writer", hard_link_writer, []),
        ):
            def during(action=action):
                upstream()
                action()
                during.seen = self._full_snapshot()

            # The base moves only during the compare, so a fast-forward is possible.
            with self.subTest(name), self._at_archive_compare(1, during):
                launches, _, _ = self._planned_exit_resume()
                self.assertEqual(launches, expected)
                if not expected:
                    self.assertEqual(self._full_snapshot(), during.seen)
                    self.assertEqual(
                        (self.worktree / "unrelated.py").read_text(), "# initial dev code\n",
                    )

    def test_in_flight_delivery_of_unknown_task_refuses(self) -> None:
        def other(status, intent, **record):
            return lambda state: state["queue"]["events"].update({"evt-2": {
                "status": status, "intent": intent,
                "run_id": "run-2", "lease_owner": "run-2", **record,
            }})

        mine = {"task_id": self.task_id}
        # Sorted after this card's delivery, so process_queue has not closed it yet.
        live = {"created_at": "2099-01-01T00:00:00Z"}
        for name, corrupt, expected in (
            ("empty intent", other("started", {}), []),
            ("metadata task", other("started", {"metadata": mine}), []),
            ("metadata embedded task", other("started", {"metadata": {"task": {"id": self.task_id}}}), []),
            ("waiting", other("waiting_approval", {}), []),
            ("unknown status", other("running", live), []),
            ("queued unreleased", other("queued", live), []),
            ("conflicting names", other("started", {"task_id": "OTHER", "metadata": mine}), []),
            ("ended", other("completed", {}), [1]),
            ("released", other("queued", {}, lease_released_at="2026-12-29T00:00:00Z"), [1]),
            ("other task", other("started", {"task_id": "OTHER"}), [1]),
        ):
            with self.subTest(name):
                launches, before, _ = self._planned_exit_resume(corrupt)
                self.assertEqual(launches, expected)
                if not expected:
                    self.assertEqual(self._full_snapshot(), before)

    def test_malformed_run_identity_or_release_time_is_not_exit_proof(self) -> None:
        def leased(**fields):
            return lambda state: state["queue"]["events"]["evt-0"].update(fields)

        earlier = {
            "lease_acquired_at": "2026-12-29T00:00:01Z",
            "lease_released_at": "2026-12-29T00:00:00Z",
        }
        for name, corrupt, expected in (
            ("unreadable release", leased(lease_released_at="unknown"), []),
            ("release list", leased(lease_released_at=["2026-12-29T00:00:00Z"]), []),
            ("release without zone", leased(lease_released_at="2026-12-29T00:00:00"), []),
            ("release before acquisition", leased(**earlier), []),
            ("unreadable acquisition", leased(lease_acquired_at="unknown"), []),
            ("owner list", leased(lease_owner=["run-0"]), []),
            ("empty owner list", leased(lease_owner=[]), []),
            ("run number", leased(run_id=7), []),
            ("parent list", leased(retry_parent_run_id=["run-0"]), []),
            ("ordered times", leased(lease_acquired_at="2026-12-28T00:00:00Z"), [1]),
        ):
            with self.subTest(name):
                launches, before, _ = self._planned_exit_resume(corrupt)
                self.assertEqual(launches, expected)
                if not expected:
                    self.assertEqual(self._full_snapshot(), before)

    def test_unjudgeable_worker_pid_refuses_without_raising(self) -> None:
        for pid in ("invalid", -1, 2**80, [], True):
            with self.subTest(pid=pid):
                launches, before, _ = self._planned_exit_resume(
                    lambda state: state["workers"].update({"run-0": self._worker(pid=pid)}),
                )
                self.assertEqual(launches, [])
                self.assertEqual(self._full_snapshot(), before)

    def _assert_planned_resumes(self, cases) -> None:
        for name, corrupt, expected in cases:
            with self.subTest(name):
                launches, before, state = self._planned_exit_resume(corrupt)
                self.assertEqual(launches, expected)
                if not expected:
                    self.assertEqual(self._full_snapshot(), before)
                    self.assertEqual(list(self.root.rglob("manifest.json")), [])

    def test_every_worker_layer_names_task_and_checkout(self) -> None:
        def live(**layers):
            return lambda state: state["workers"].update({"run-9": {
                "run_id": "run-9", "task_id": "OTHER", "status": "running",
                "pid": os.getpid(), **layers,
            }})

        def previous(**layers):
            return lambda state: state["workers"].update({"run-0": self._worker(**layers)})

        away = "/nonexistent/elsewhere"

        def mine(state):
            path = state["worker_worktrees"]["leases"][self.task_id]["path"]
            live(metadata={"workspace_path": path})(state)

        task = {"id": self.task_id}
        self._assert_planned_resumes((
            ("live metadata path", mine, []),
            ("live snapshot task", live(request_snapshot={"task_id": self.task_id}), []),
            ("live metadata task", live(metadata={"task": task}), []),
            ("live snapshot metadata task",
             live(request_snapshot={"metadata": {"task_id": self.task_id}}), []),
            ("previous metadata path", previous(metadata={"workspace_path": away}), []),
            ("previous metadata task", previous(metadata={"task_id": "OTHER"}), []),
            ("previous snapshot task", previous(request_snapshot={"task_id": "OTHER"}), []),
            ("unrelated live worker", live(metadata={"workspace_path": away}), [1]),
            ("previous slot", previous(
                agent_id="claude2_1", metadata={"task": task},
            ), [1]),
        ))

    def test_new_and_previous_delivery_identity_must_agree(self) -> None:
        def new(change):
            def corrupt(state):
                events = state["queue"]["events"]
                intent = events[next(key for key in events if key != "evt-0")]["intent"]
                change(intent)
            return corrupt

        def previous(**fields):
            return lambda state: state["queue"]["events"]["evt-0"]["intent"].update(fields)

        self._assert_planned_resumes((
            ("new logical agent", new(
                lambda i: i["metadata"].update(logical_agent_id="codex")), []),
            ("new task", new(lambda i: i["metadata"]["task"].update(id="OTHER")), []),
            ("new owner", new(lambda i: i["metadata"]["task"].update(owner="Codex")), []),
            ("new generation", new(lambda i: i["metadata"]["task"].update(generation=2)), []),
            ("new display name", new(lambda i: i.update(target_display_name="Codex")), []),
            ("previous display name", previous(target_display_name="Codex"), []),
            ("previous logical agent",
             previous(metadata={"logical_agent_id": "codex"}), []),
            ("agreeing", new(
                lambda i: i["metadata"].update(logical_agent_id="claude2")), [1]),
        ))

    def test_lease_without_run_name_needs_exit_proof(self) -> None:
        def later(task_id=None, worker=None, **record):
            intent = {
                "task_generation": 1, "target_agent": "Claude2",
                "reason": worker_workspace.REASON_OWNED_IN_PROGRESS,
                "created_at": "2099-01-01T00:00:00Z",
                **({"task_id": task_id} if task_id else {}),
            }

            def corrupt(state):
                state["queue"]["events"]["evt-2"] = {
                    "status": "queued", "intent": intent, **record,
                }
                if worker:
                    state["workers"]["run-2"] = self._worker("run-2", "evt-2", status=worker)

            return corrupt

        acquired = {"lease_acquired_at": "2026-12-29T00:00:00Z"}
        expires = {"lease_expires_at": "2099-01-01T00:00:00Z"}
        retry = {**acquired, "retry_parent_run_id": "run-2"}
        cases = []
        for task_id in (self.task_id, None):
            cases += [
                (f"acquired and expiring {task_id}", later(task_id, **acquired, **expires), []),
                (f"expiring {task_id}", later(task_id, **expires), []),
                (f"unreadable release {task_id}", later(task_id, lease_released_at="?"), []),
                (f"released {task_id}", later(
                    task_id, **acquired, lease_released_at="2026-12-29T00:00:01Z"), [1]),
            ]
        cases += [
            ("parent without record", later(self.task_id, **retry), []),
            ("parent still running", later(self.task_id, worker="running", **retry), []),
            ("retry with exited parent",
             later(self.task_id, worker="retry_queued", **retry), [1]),
        ]
        self._assert_planned_resumes(cases)

    def test_leased_checkout_is_verified_before_any_other_tree(self) -> None:
        def lease(state):
            return state["worker_worktrees"]["leases"][self.task_id]

        def stash(state):
            self._git(self.worktree, "stash", "push", "-u")

        def shared(state):
            self._git(self.worktree, "switch", "--detach")
            self._git(self.repo, "switch", self.source_branch)
            (self.repo / "scoped_service.py").write_text("shared\n", encoding="utf-8")
            lease(state)["path"] = str(self.repo)

        def other_tree(prepare_original):
            def corrupt(state):
                other = self.root / "worktrees" / "other-v2"
                stash(state)
                self._git(
                    self.repo, "worktree", "add", "-b", self.source_branch + "-v2",
                    str(other), self.source_branch,
                )
                prepare_original(state)
                for key, record in state["queue"]["events"].items():
                    if key != "evt-0":
                        record["intent"]["metadata"]["workspace_path"] = str(other)
            return corrupt

        def wrong_branch(state):
            self._git(self.worktree, "switch", "-c", "task/OTHER")

        def merge_head(state):
            head = self._git(self.worktree, "rev-parse", "HEAD")
            (self._gitdir() / "MERGE_HEAD").write_text(head + "\n", encoding="utf-8")

        def hidden(state):
            self._git(self.worktree, "update-index", "--assume-unchanged", "scoped_service.py")
            (self.worktree / "scoped_service.py").write_text("hidden\n", encoding="utf-8")

        def renumbered(then):
            def corrupt(state):
                branch = self.source_branch + "-v2"
                self._git(self.worktree, "switch", "-c", branch)
                first = self.root / "worktrees" / "moved-v2"
                first.parent.mkdir(exist_ok=True)
                self._git(self.repo, "worktree", "move", str(self.worktree), str(first))
                lease(state).update(branch=branch, path=str(first))
                then(first)
            return corrupt

        def moved_again(first):
            self._git(
                self.repo, "worktree", "move", str(first), str(first.with_name("again")),
            )

        def removed(*, pid=None, drop=None, **fields):
            def corrupt(state):
                self._git(self.worktree, "reset", "-q")
                shutil.rmtree(self.worktree)
                if pid:
                    state["workers"]["run-0"] = self._worker(pid=pid)
                if drop:
                    del lease(state)[drop]
                lease(state).update(fields)
            return corrupt

        def held(change):
            def corrupt(state):
                change(lease(state))
                self._hold_wip_writer()
            return corrupt

        def clean(change):
            def corrupt(state):
                stash(state)
                change(state)
            return corrupt

        def queued(state):
            state["queue"]["events"]["evt-9"] = {
                "status": "queued", "lease_owner": "run-9",
                "lease_acquired_at": "2026-12-29T00:00:00Z",
                "intent": {"task_id": "OTHER", "workspace_path": str(self.worktree)},
            }

        def overlap(state):
            state["worker_worktrees"]["leases"]["OTHER"] = {"path": str(self.worktree)}

        cases = (
            ("control", None, [1]),
            ("lease names the shared checkout", shared, []),
            ("clean replacement", other_tree(lambda state: None), [1]),
            ("original held", other_tree(lambda state: self._hold_wip_writer()), []),
            ("original on wrong branch", other_tree(wrong_branch), []),
            ("original mid merge", other_tree(merge_head), []),
            ("original hides a change", other_tree(hidden), []),
            ("original moved twice", renumbered(moved_again), []),
            ("vanished", removed(), [1]),
            ("vanished, recorded writer alive", removed(pid=os.getpid()), []),
            ("vanished, lease without path", removed(drop="path"), []),
            ("vanished, other repository", removed(repository_id="other"), []),
            ("lease without path", held(lambda row: row.pop("path")), []),
            ("other repository", held(lambda row: row.update(repository_id="other")), []),
            ("clean, unreleased delivery of another task", clean(queued), []),
            ("clean, overlapping lease", clean(overlap), []),
        )
        for requeue in (False, True):
            for name, corrupt, expected in cases:
                with self.subTest(name, requeue=requeue):
                    launches, _, state = self._planned_exit_resume(corrupt, requeue=requeue)
                    self.assertEqual(launches, expected)
                    if not expected:
                        self.assertEqual(list(self.root.rglob("manifest.json")), [])
                        briefs = self.root.rglob(".orchestrator/worker-runtime/task-context/*")
                        self.assertEqual(list(briefs), [])

    def _hold_wip_writer(self, path="scoped_service.py", cwd=None) -> None:
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import sys; f = open(sys.argv[1], 'r+b'); print(flush=True); sys.stdin.read()",
             str(path)],
            cwd=cwd or self.worktree, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        self.addCleanup(holder.communicate)
        holder.stdout.readline()

    def test_vanished_checkout_keeps_what_only_its_private_gitdir_holds(self) -> None:
        kept = {}

        def vanished(change=lambda gitdir: None, *, clean=False):
            def corrupt(state):
                if clean:
                    self._git(self.worktree, "reset", "-q")
                gitdir = self._gitdir()
                # Another task's vanished checkout, holding staged work.
                other = self.root / "other-task"
                self._git(self.repo, "worktree", "add", "-qb", "task/OTHER", str(other))
                (other / "scoped_service.py").write_text("other staged\n", encoding="utf-8")
                self._git(other, "add", "scoped_service.py")
                shutil.rmtree(other)
                shutil.rmtree(self.worktree)
                change(gitdir)
                kept.update(gitdir=gitdir, index=(gitdir / "index").read_bytes())
            return corrupt

        def locked(gitdir):
            (gitdir / "index.lock").write_bytes(b"held")

        def merging(gitdir):
            (gitdir / "MERGE_HEAD").write_text(self.current_dev_sha + "\n", encoding="utf-8")

        def held(gitdir):
            self._hold_wip_writer(gitdir / "index", cwd=self.root)

        for requeue in (False, True):
            for name, corrupt, expected in (
                ("clean", vanished(clean=True), [1]),
                ("staged", vanished(), []),
                ("index lock", vanished(locked, clean=True), []),
                ("unfinished merge", vanished(merging, clean=True), []),
                ("index held", vanished(held, clean=True), []),
            ):
                with self.subTest(name, requeue=requeue):
                    launches, _, _ = self._planned_exit_resume(corrupt, requeue=requeue)
                    self.assertEqual(launches, expected)
                    self.assertIn(
                        "other-task", self._git(self.repo, "worktree", "list", "--porcelain")
                    )
                    if not expected:
                        self.assertEqual((kept["gitdir"] / "index").read_bytes(), kept["index"])
                        self.assertFalse(self.worktree.exists())

    def test_moved_or_rebranched_original_is_never_replaced(self) -> None:
        def moved(*switch):
            def corrupt(state):
                self._git(self.worktree, "switch", "-q", *switch)
                away = self.root / "elsewhere" / "moved"
                away.parent.mkdir()
                self._git(self.repo, "worktree", "move", str(self.worktree), str(away))
                self._hold_wip_writer(cwd=away)
            return corrupt

        def leased(branch, *, switch=None):
            def corrupt(state):
                self._git(self.worktree, "stash", "push", "-qu")
                if switch:
                    self._git(self.worktree, "switch", "-qc", switch)
                state["worker_worktrees"]["leases"][self.task_id]["branch"] = branch
            return corrupt

        def continued(state):
            self._git(self.worktree, "stash", "push", "-qu")
            self._git(self.worktree, "switch", "-qc", self.source_branch + "-v2")
            self._git(self.worktree, "commit", "-q", "--allow-empty", "-m", "continued")

        for requeue in (False, True):
            with self.subTest("version with its own commits", requeue=requeue):
                launches, _, _ = self._planned_exit_resume(continued, requeue=requeue)
                self.assertEqual(launches, [1])
            for name, corrupt in (
                ("moved on a new version", moved("-c", self.source_branch + "-v2")),
                ("detached and moved", moved("--detach")),
                ("unrelated lease branch", leased("task/UNRELATED")),
                ("unsynced version", leased(self.source_branch, switch=self.source_branch + "-v2")),
            ):
                with self.subTest(name, requeue=requeue):
                    launches, _, _ = self._planned_exit_resume(corrupt, requeue=requeue)
                    self.assertEqual(launches, [])

    def test_vanished_checkout_off_its_leased_branch_is_kept(self) -> None:
        kept = {}

        def vanished(*switch):
            def corrupt(state):
                gitdir = self._gitdir()
                self._git(self.worktree, "stash", "push", "-qu")
                self._git(self.worktree, "switch", "-q", *switch)
                (self.worktree / "scoped_service.py").write_text("only here\n", encoding="utf-8")
                self._git(self.worktree, "commit", "-qam", "private")
                kept.update(gitdir=gitdir, head=(gitdir / "HEAD").read_bytes())
                shutil.rmtree(self.worktree)
            return corrupt

        for requeue in (False, True):
            for name, corrupt in (
                ("detached", vanished("--detach")),
                ("other task", vanished("-c", "task/OTHER")),
                ("unsynced version", vanished("-c", self.source_branch + "-v2")),
            ):
                with self.subTest(name, requeue=requeue):
                    launches, _, _ = self._planned_exit_resume(corrupt, requeue=requeue)
                    self.assertEqual(launches, [])
                    self.assertEqual((kept["gitdir"] / "HEAD").read_bytes(), kept["head"])

    def test_similarly_named_registration_of_another_task_is_kept(self) -> None:
        kept = {}

        def neighbour(state):
            other = self.worktree.with_name(self.worktree.name + "2")
            self._git(self.repo, "worktree", "add", "-qb", "task/OTHER", str(other))
            kept["gitdir"] = Path(self._git(other, "rev-parse", "--absolute-git-dir"))
            shutil.rmtree(other)

        for requeue in (False, True):
            with self.subTest(requeue=requeue):
                launches, _, _ = self._planned_exit_resume(neighbour, requeue=requeue)
                self.assertEqual(launches, [1])
                self.assertTrue((kept["gitdir"] / "HEAD").is_file())

    def test_lease_never_moves_back_to_an_earlier_version(self) -> None:
        def behind(recorded):
            def corrupt(state):
                self._git(self.worktree, "stash", "push", "-qu")
                self._git(self.repo, "branch", self.source_branch + recorded, "HEAD")
                self._git(self.worktree, "commit", "-q", "--allow-empty", "-m", "newer")
                state["worker_worktrees"]["leases"][self.task_id]["branch"] = (
                    self.source_branch + recorded
                )
            return corrupt

        for requeue in (False, True):
            for recorded in ("-v2", "-v1"):
                with self.subTest(recorded, requeue=requeue):
                    launches, _, _ = self._planned_exit_resume(behind(recorded), requeue=requeue)
                    self.assertEqual(launches, [])

    def test_unnamed_delivery_of_the_checkout_must_be_released(self) -> None:
        def unnamed(status, *, clean=False, **extra):
            def corrupt(state):
                if clean:
                    self._git(self.worktree, "stash", "push", "-qu")
                state["queue"]["events"]["evt-9"] = {
                    "status": status, "lease_owner": "run-9",
                    "lease_acquired_at": "2026-12-29T00:00:00Z",
                    "lease_expires_at": "2026-12-29T01:00:00Z",
                    "intent": {"metadata": {"workspace_path": str(self.worktree)}},
                    **extra,
                }
            return corrupt

        for requeue in (False, True):
            for name, corrupt, expected in (
                ("queued, clean", unnamed("queued", clean=True), []),
                ("completed, dirty", unnamed("completed"), []),
                ("failed, dirty", unnamed("failed"), []),
                ("released", unnamed("failed", lease_released_at="2026-12-29T01:00:00Z"), [1]),
            ):
                with self.subTest(name, requeue=requeue):
                    launches, _, _ = self._planned_exit_resume(corrupt, requeue=requeue)
                    self.assertEqual(launches, expected)

    def test_directory_artifact_covers_children_with_or_without_slash(self) -> None:
        def declared(entry):
            def corrupt(state):
                status = self.root / "ai-status.json"
                data = json.loads(status.read_text(encoding="utf-8"))
                data["tasks"][0]["artifacts"] = ["scoped_service.py", entry]
                status.write_text(json.dumps(data), encoding="utf-8")
            return corrupt

        for entry, expected in (
            ("docs/evidence", [1]), ("pantheon:docs/evidence", [1]),
            ("docs/evidence/", [1]), ("docs/evid", []),
        ):
            with self.subTest(entry):
                launches, _, _ = self._planned_exit_resume(declared(entry))
                self.assertEqual(launches, expected)

    def test_process_exiting_during_the_scan_is_not_a_user(self) -> None:
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        self.addCleanup(os.waitpid, pid, 0)
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
        real = os.readlink

        def before_exit(path, *args, **kwargs):
            # cwd was read while it ran; its descriptors are refused afterwards.
            if str(path) == f"/proc/{pid}/cwd":
                return "/"
            return real(path, *args, **kwargs)

        with mock.patch.object(worker_workspace.os, "readlink", before_exit):
            worker_workspace._scan_process_users(("/nonexistent",), prefix="checkout")
            with mock.patch.object(worker_workspace, "_process_is_exiting", return_value=False):
                with self.assertRaisesRegex(RuntimeError, "checkout_process_view_unknown"):
                    worker_workspace._scan_process_users(("/nonexistent",), prefix="checkout")
        self.assertFalse(worker_workspace._process_is_exiting(Path("/proc/self")))

    def test_denied_cwd_is_hidden_only_with_proof_of_extra_capabilities(self) -> None:
        ptrace = 1 << 19
        checkout = str(self.root / "leased")
        read_link, read_caps = os.readlink, worker_workspace._capability_set
        read_dir = Path.iterdir
        for label, argv, theirs, ours, hidden in (
            ("extra capability", ["sh"], 0x400, 0, True),
            ("no extra capability", ["sh"], 0x400, 0x400, False),
            ("reader may trace", ["sh"], 0x400, ptrace, False),
            ("git", ["git"], 0x400, 0, False),
            ("names the checkout", ["sh", f"-C{checkout}"], 0x400, 0, False),
        ):
            with self.subTest(label):
                # A shell blocked on stdin keeps whatever extra argv it is given.
                with subprocess.Popen(
                    [argv[0], "-c", "printf 'ready\\n'; read line", *argv[1:]],
                    executable="/bin/sh",
                    cwd="/",
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    text=True,
                ) as child:
                    try:
                        self.assertEqual(child.stdout.readline().strip(), "ready")
                        denied = f"/proc/{child.pid}/cwd"

                        def readlink(path, *args, **kwargs):
                            if str(path) == denied:
                                raise PermissionError(13, "Permission denied", denied)
                            return read_link(path, *args, **kwargs)

                        def capabilities(process, name):
                            if process.name == str(child.pid):
                                return theirs
                            return ours if process.name == "self" else read_caps(process, name)

                        def iterdir(path):
                            # The mocked reader rights would otherwise apply to the host's
                            # own processes, and one of those may be refused first.
                            if str(path) == "/proc":
                                return iter([path / str(child.pid)])
                            return read_dir(path)

                        with mock.patch.object(worker_workspace.os, "readlink", readlink), \
                                mock.patch.object(worker_workspace, "_capability_set", capabilities), \
                                mock.patch.object(Path, "iterdir", iterdir):
                            scan = lambda: worker_workspace._scan_process_users(
                                (checkout,), prefix="checkout")
                            if hidden:
                                self.assertTrue(scan())
                            else:
                                with self.assertRaisesRegex(
                                    RuntimeError, "checkout_(process_view_unknown|in_use)",
                                ) as refused:
                                    scan()
                                if label.startswith(("no", "reader")):
                                    self.assertIn("CapPrm 400", str(refused.exception))
                    finally:
                        child.kill()
                        child.communicate(timeout=5)

    def _leased_paths(self, state):
        return state["worker_worktrees"]["leases"][self.task_id]["path"]

    def test_present_original_lease_is_checked_before_any_other_tree(self) -> None:
        def switch(branch, *, sync=False, writer=False):
            def corrupt(state):
                self._git(self.worktree, "switch", "-qc", branch.format(self.source_branch))
                if sync:
                    state["worker_worktrees"]["leases"][self.task_id]["branch"] = (
                        branch.format(self.source_branch)
                    )
                if writer:
                    self._hold_wip_writer()
            return corrupt

        for requeue in (False, True):
            for name, corrupt, expected in (
                ("original", None, [1]),
                ("writer", lambda state: self._hold_wip_writer(), []),
                ("wrong branch", switch("other-branch"), []),
                ("wrong branch and writer", switch("other-branch", writer=True), []),
                ("versioned branch", switch("{}-v2", sync=True), [1]),
                ("versioned branch and writer",
                 switch("{}-v2", sync=True, writer=True), []),
            ):
                with self.subTest(name, requeue=requeue):
                    launches, before, state = self._planned_exit_resume(corrupt, requeue=requeue)
                    self.assertEqual(launches, expected)
                    self.assertEqual(self._full_snapshot(), before)
                    self.assertEqual(
                        Path(self._leased_paths(state)).resolve(), self.worktree.resolve()
                    )
                    self.assertFalse((self.root / "worktrees").exists())
                    if expected and not requeue:
                        self.assertEqual(len(list(self.root.rglob("manifest.json"))), 1)

    def test_context_destination_alias_is_refused_before_any_write(self) -> None:
        def alias(kind):
            def corrupt(state):
                brief = self.worktree / worker_workspace._supervisor_module(
                )._generated_worker_task_brief_path(self.task_id)
                target = self.worktree / "scoped_service.py"
                if kind == "parent symlink":
                    brief.parent.parent.mkdir(parents=True)
                    brief.parent.symlink_to(self.worktree / "docs" / "evidence")
                    return
                brief.parent.mkdir(parents=True)
                if kind == "hard link":
                    os.link(target, brief)
                else:
                    brief.symlink_to(target)
            return corrupt

        for requeue in (False, True):
            for kind in ("hard link", "symlink", "parent symlink"):
                with self.subTest(kind, requeue=requeue):
                    launches, before, _ = self._planned_exit_resume(alias(kind), requeue=requeue)
                    self.assertEqual(launches, [])
                    self.assertEqual(self._full_snapshot(), before)
                    self.assertEqual(
                        sorted(p.name for p in (self.worktree / "docs" / "evidence").iterdir()),
                        ["evidence.json", "new.json", "raw.bin"],
                    )
                    self.assertEqual(list(self.root.rglob("manifest.json")), [])

    def test_events_and_workers_of_the_checkout_are_judged_together(self) -> None:
        def other_card(path=None):
            def corrupt(state):
                state["queue"]["events"]["evt-9"] = {
                    "status": "started", "run_id": "run-9", "lease_owner": "run-9",
                    "intent": {"task_id": "OTHER", "metadata": {
                        "workspace_path": path or self._leased_paths(state),
                    }},
                }
                state["workers"]["run-9"] = {
                    "run_id": "run-9", "task_id": "OTHER", "status": "running",
                    "pid": os.getpid(),
                }
            return corrupt

        def unknown_status(state):
            state["queue"]["events"]["evt-9"] = {
                "status": "running", "intent": {
                    "task_id": self.task_id, "created_at": "2099-01-01T00:00:00Z",
                },
            }

        self._assert_planned_resumes((
            ("other card on this checkout", other_card(), []),
            ("same task unknown status", unknown_status, []),
            ("other card elsewhere", other_card("/nonexistent/elsewhere"), [1]),
        ))

    def test_clean_checkout_with_a_possible_writer_is_not_launched(self) -> None:
        def cleaned(extra=None):
            def corrupt(state):
                (self.worktree / "docs" / "evidence" / "new.json").unlink()
                (self.worktree / "docs" / "evidence" / "raw.bin").unlink()
                (self.worktree / "scoped_service.py").write_text(
                    self._git(self.worktree, "show", "HEAD:scoped_service.py") + "\n",
                    encoding="utf-8",
                )
                self._git(self.worktree, "add", "scoped_service.py")
                self.assertEqual(self._git(self.worktree, "status", "--porcelain"), "")
                if extra:
                    extra(state)
            return corrupt

        def worker(state):
            state["workers"]["run-9"] = {
                "run_id": "run-9", "task_id": "OTHER", "status": "running",
                "metadata": {"workspace_path": self._leased_paths(state)},
            }

        def event(state):
            state["queue"]["events"]["evt-9"] = {
                "status": "started", "intent": {
                    "task_id": "OTHER", "created_at": "2099-01-01T00:00:00Z",
                    "metadata": {"workspace_path": self._leased_paths(state)},
                },
            }

        for name, extra, expected in (
            ("quiet", None, [1]), ("worker path only", worker, []), ("event only", event, []),
        ):
            with self.subTest(name):
                launches, _, _ = self._planned_exit_resume(cleaned(extra))
                self.assertEqual(launches, expected)

    def test_bound_path_cannot_abandon_uncommitted_leased_work(self) -> None:
        config, task, state = self._exited_fixture()
        other = self.root / "other tree"
        self._git(self.repo, "worktree", "add", "-q", "-b", f"{self.source_branch}-v2", str(other))
        before = self._full_snapshot()
        lease = dict(state["worker_worktrees"]["leases"][self.task_id])
        self.worktree, original = other, self.worktree
        (ok, error), _ = self._prepare(config, task, "Claude2", state=state)
        self.worktree = original
        self.assertFalse(ok, error)
        self.assertIn("uncommitted work", error)
        self.assertEqual(self._full_snapshot(), before)
        self.assertEqual(state["worker_worktrees"]["leases"][self.task_id], lease)

    def test_request_workspace_task_id_contradiction_with_held_writer(self) -> None:
        import copy

        def new_event(state):
            events = state["queue"]["events"]
            return events[next(key for key in events if key != "evt-0")]

        def held_contradiction(mutate):
            def corrupt(state):
                self._hold_wip_writer()
                mutate(new_event(state))
            return corrupt

        seen_leases = {}

        def capture(corrupt):
            def wrapped(state):
                corrupt(state)
                seen_leases["before"] = copy.deepcopy(state["worker_worktrees"]["leases"])
            return wrapped

        cases = (
            ("intent metadata workspace_task_id",
             lambda ev: ev["intent"]["metadata"].update(workspace_task_id="OTHER")),
            ("intent workspace_task_id",
             lambda ev: ev["intent"].update(workspace_task_id="OTHER")),
            ("record task_id",
             lambda ev: ev.update(task_id="OTHER")),
            ("record workspace_task_id",
             lambda ev: ev.update(workspace_task_id="OTHER")),
        )
        for requeue in (False, True):
            for name, mutate in cases:
                with self.subTest(name, requeue=requeue):
                    launches, before, state = self._planned_exit_resume(
                        capture(held_contradiction(mutate)), requeue=requeue,
                    )
                    self.assertEqual(launches, [])
                    self.assertEqual(state["worker_worktrees"]["leases"], seen_leases["before"])
                    self.assertNotIn("OTHER", state["worker_worktrees"]["leases"])
                    self.assertEqual(self._full_snapshot(), before)
                    self.assertFalse((self.root / "worktrees").exists())
                    self.assertEqual(list(self.root.rglob("manifest.json")), [])
                    self.assertEqual(
                        list(self.root.rglob(".orchestrator/worker-runtime/task-context/*")), [],
                    )

    def test_cross_layer_identity_and_lease_occupancy_refuse(self) -> None:
        import copy

        seen_leases = {}

        def capture(corrupt=None):
            def wrapped(state):
                if corrupt:
                    corrupt(state)
                seen_leases["before"] = copy.deepcopy(state["worker_worktrees"]["leases"])
            return wrapped

        def live_worker(**fields):
            def corrupt(state):
                state["workers"]["run-9"] = {
                    "run_id": "run-9", "task_id": "OTHER", "status": "running",
                    "pid": os.getpid(), **fields,
                }
            return corrupt

        def started_event(intent, **outer):
            def corrupt(state):
                state["queue"]["events"]["evt-9"] = {
                    "status": "started", "run_id": "run-9", "lease_owner": "run-9",
                    "intent": intent, **outer,
                }
            return corrupt

        def prior_event(**fields):
            return lambda state: state["queue"]["events"]["evt-0"].update(fields)

        def prior_event_no_worker(**fields):
            def corrupt(state):
                state["queue"]["events"]["evt-0"].update(
                    status="completed",
                    lease_acquired_at="2026-12-28T00:00:00Z",
                    lease_released_at="2026-12-29T00:00:00Z",
                    **fields,
                )
                state["workers"].pop("run-0", None)
            return corrupt

        def prior_intent_meta(**fields):
            return lambda state: state["queue"]["events"]["evt-0"]["intent"].setdefault(
                "metadata", {},
            ).update(fields)

        def prior_worker(**fields):
            return lambda state: state["workers"].update({"run-0": self._worker(**fields)})

        def own_lease(**fields):
            return lambda state: state["worker_worktrees"]["leases"][self.task_id].update(fields)

        def foreign_lease(**fields):
            def corrupt(state):
                state["worker_worktrees"]["leases"]["OTHER"] = {
                    "task_id": "OTHER",
                    "workspace_task_id": self.task_id,
                    "path": "/nonexistent/different-path",
                    **fields,
                }
            return corrupt

        refusal_cases = (
            ("worker workspace_task_id", live_worker(workspace_task_id=self.task_id)),
            ("worker metadata workspace_task_id",
             live_worker(metadata={"workspace_task_id": self.task_id})),
            ("worker snapshot workspace_task_id",
             live_worker(request_snapshot={"workspace_task_id": self.task_id})),
            ("worker snapshot metadata workspace_task_id",
             live_worker(request_snapshot={"metadata": {"workspace_task_id": self.task_id}})),
            ("event intent workspace_task_id",
             started_event({"task_id": "OTHER", "workspace_task_id": self.task_id})),
            ("event intent metadata workspace_task_id",
             started_event({"task_id": "OTHER", "metadata": {"workspace_task_id": self.task_id}})),
            ("event outer workspace_task_id",
             started_event({"task_id": "OTHER"}, workspace_task_id=self.task_id)),
            ("prior evt outer task_id", prior_event(task_id="OTHER")),
            ("prior evt outer workspace_task_id", prior_event(workspace_task_id="OTHER")),
            ("prior evt released outer task_id", prior_event_no_worker(task_id="OTHER")),
            ("prior evt released outer workspace_task_id",
             prior_event_no_worker(workspace_task_id="OTHER")),
            ("prior evt intent metadata workspace_task_id",
             prior_intent_meta(workspace_task_id="OTHER")),
            ("prior worker workspace_task_id", prior_worker(workspace_task_id="OTHER")),
            ("prior worker metadata workspace_task_id",
             prior_worker(metadata={"workspace_task_id": "OTHER"})),
            ("prior worker snapshot workspace_task_id",
             prior_worker(request_snapshot={"workspace_task_id": "OTHER"})),
            ("own lease active", own_lease(active=True)),
            ("own lease released false", own_lease(released=False)),
            ("own lease status running", own_lease(status="running")),
            ("foreign active lease by workspace_task_id", foreign_lease(active=True)),
            ("foreign lease by workspace_task_id", foreign_lease()),
        )
        for requeue in (False, True):
            with self.subTest("legitimate control", requeue=requeue):
                launches, before, _ = self._planned_exit_resume(requeue=requeue)
                self.assertEqual(launches, [1])
                self.assertEqual(self._full_snapshot(), before)
                self.assertTrue((self.worktree / "docs" / "evidence" / "new.json").exists())
                self.assertEqual(
                    (self.worktree / "scoped_service.py").read_text(encoding="utf-8"),
                    "unstaged\n",
                )
            for name, corrupt in refusal_cases:
                with self.subTest(name, requeue=requeue):
                    launches, before, state = self._planned_exit_resume(
                        capture(corrupt), requeue=requeue,
                    )
                    self.assertEqual(launches, [])
                    self.assertEqual(state["worker_worktrees"]["leases"], seen_leases["before"])
                    self.assertEqual(self._full_snapshot(), before)
                    self.assertEqual(list(self.root.rglob("manifest.json")), [])
                    self.assertEqual(
                        list(self.root.rglob(".orchestrator/worker-runtime/task-context/*")), [],
                    )

    def test_different_path_lease_requires_version_and_commit_inheritance(self) -> None:
        import copy

        def tree_snapshot(path: Path) -> dict:
            return {
                "head": self._git(path, "rev-parse", "HEAD"),
                "branch": self._git(path, "branch", "--show-current"),
                "status": self._git(path, "status", "--porcelain", "--untracked-files=all"),
                "index": self._git(path, "ls-files", "--stage"),
                "staged": self._git(path, "diff", "--cached", "--binary"),
                "unstaged": self._git(path, "diff", "--binary"),
                "files": {
                    str(item.relative_to(path)): item.read_bytes()
                    for item in sorted(path.rglob("*"))
                    if item.name != ".git"
                    and ".git" not in item.relative_to(path).parts
                    and item.is_file()
                },
            }

        def setup(mode: str):
            holder: dict = {}

            def corrupt(state):
                # Commit current WIP on -v2 and sync the lease to -v2.
                old_branch = self.source_branch
                v2_branch = f"{old_branch}-v2"
                self._git(self.worktree, "switch", "-qc", v2_branch)
                self._git(self.worktree, "add", "-A")
                self._git(self.worktree, "commit", "-qm", "v2 committed wip")
                state["worker_worktrees"]["leases"][self.task_id]["branch"] = v2_branch
                other = self.root / "worktrees" / "candidate"
                other.parent.mkdir(parents=True, exist_ok=True)
                if mode == "behind_old":
                    self._git(self.repo, "worktree", "add", "-q", str(other), old_branch)
                elif mode == "diverged_old":
                    self._git(self.repo, "worktree", "add", "-q", str(other), old_branch)
                    (other / "scoped_service.py").write_text("diverged old\n", encoding="utf-8")
                    self._git(other, "commit", "-qam", "diverged old")
                elif mode == "diverged_v3":
                    self._git(
                        self.repo, "worktree", "add", "-q", "-b", f"{old_branch}-v3",
                        str(other), old_branch,
                    )
                    (other / "scoped_service.py").write_text("diverged v3\n", encoding="utf-8")
                    self._git(other, "commit", "-qam", "diverged v3")
                elif mode == "v3_at_v2":
                    self._git(
                        self.repo, "worktree", "add", "-q", "-b", f"{old_branch}-v3",
                        str(other), v2_branch,
                    )
                elif mode == "v3_ahead_of_v2":
                    self._git(
                        self.repo, "worktree", "add", "-q", "-b", f"{old_branch}-v3",
                        str(other), v2_branch,
                    )
                    (other / "scoped_service.py").write_text("v3 forward\n", encoding="utf-8")
                    self._git(other, "commit", "-qam", "v3 forward")
                else:
                    raise AssertionError(mode)
                for key, record in state["queue"]["events"].items():
                    if key != "evt-0":
                        record["intent"]["metadata"]["workspace_path"] = str(other)
                holder["other"] = other
                holder["original_before"] = tree_snapshot(self.worktree)
                holder["other_before"] = tree_snapshot(other)
                holder["leases_before"] = copy.deepcopy(state["worker_worktrees"]["leases"])

            return corrupt, holder

        cases = (
            ("behind_old", []),
            ("diverged_old", []),
            ("diverged_v3", []),
            ("v3_at_v2", [1]),
            ("v3_ahead_of_v2", [1]),
        )
        for requeue in (False, True):
            for mode, expected in cases:
                with self.subTest(mode, requeue=requeue):
                    corrupt, holder = setup(mode)
                    launches, _, state = self._planned_exit_resume(corrupt, requeue=requeue)
                    self.assertEqual(launches, expected)
                    if not expected:
                        self.assertEqual(state["worker_worktrees"]["leases"], holder["leases_before"])
                        self.assertEqual(tree_snapshot(self.worktree), holder["original_before"])
                        self.assertEqual(tree_snapshot(holder["other"]), holder["other_before"])
                        self.assertEqual(
                            list(self.root.rglob(".orchestrator/worker-runtime/task-context/*")),
                            [],
                        )
                    else:
                        lease = state["worker_worktrees"]["leases"][self.task_id]
                        self.assertEqual(lease["branch"], f"{self.source_branch}-v3")
                        self.assertEqual(Path(lease["path"]).resolve(), holder["other"].resolve())
                        self.assertEqual(tree_snapshot(self.worktree), holder["original_before"])

    def test_vanished_checkout_rebuild_preserves_recorded_v2_or_refuses(self) -> None:
        import copy

        def setup(mode: str):
            holder: dict = {}

            def corrupt(state):
                old_branch = self.source_branch
                v2_branch = f"{old_branch}-v2"
                renamed_branch = f"{old_branch}-v2-local-backup"
                remote_ref = f"refs/remotes/origin/{v2_branch}"
                self._git(self.worktree, "switch", "-qc", v2_branch)
                self._git(self.worktree, "add", "-A")
                self._git(self.worktree, "commit", "-qm", "v2 committed wip")
                v2_head = self._git(self.worktree, "rev-parse", "HEAD")
                state["worker_worktrees"]["leases"][self.task_id]["branch"] = v2_branch
                if mode in {"remote_trusted", "local_intact"}:
                    self._git(self.repo, "update-ref", remote_ref, v2_head)
                elif mode == "remote_symref":
                    self._git(self.repo, "symbolic-ref", remote_ref, "refs/remotes/origin/dev")
                elif mode == "remote_orphan":
                    # Create an unrelated root commit with no common ancestor with base_sha.
                    env = dict(
                        os.environ,
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
                    )
                    empty_tree = subprocess.run(
                        ["git", "hash-object", "-t", "tree", "--stdin"],
                        cwd=self.repo, input=b"", capture_output=True, check=True,
                    ).stdout.decode().strip()
                    orphan = subprocess.run(
                        ["git", "commit-tree", empty_tree, "-m", "orphan"],
                        cwd=self.repo, env=env, capture_output=True, text=True, check=True,
                    ).stdout.strip()
                    self._git(self.repo, "update-ref", remote_ref, orphan)
                elif mode != "missing_both":
                    raise AssertionError(mode)
                # Remove clean worktree; rename local -v2 away unless testing local_intact.
                self._git(self.repo, "worktree", "remove", str(self.worktree))
                if mode != "local_intact":
                    self._git(self.repo, "branch", "-m", v2_branch, renamed_branch)
                holder["v2_branch"] = v2_branch
                holder["v2_head"] = v2_head
                holder["remote_ref"] = remote_ref
                holder["leases_before"] = copy.deepcopy(state["worker_worktrees"]["leases"])

            return corrupt, holder

        cases = (
            ("local_intact", True),
            ("remote_trusted", True),
            ("missing_both", False),
            ("remote_symref", False),
            ("remote_orphan", False),
        )
        for requeue in (False, True):
            for mode, should_launch in cases:
                with self.subTest(mode, requeue=requeue):
                    corrupt, holder = setup(mode)
                    launches, _, state = self._planned_exit_resume(corrupt, requeue=requeue)
                    if should_launch:
                        self.assertEqual(launches, [1])
                        lease = state["worker_worktrees"]["leases"][self.task_id]
                        self.assertEqual(lease["branch"], holder["v2_branch"])
                        rebuilt = Path(lease["path"])
                        self.assertEqual(
                            self._git(rebuilt, "branch", "--show-current"), holder["v2_branch"],
                        )
                        self.assertEqual(
                            self._git(rebuilt, "rev-list", "--count", f"HEAD..{holder['remote_ref']}"),
                            "0",
                        )
                        self.assertEqual(
                            self._git(rebuilt, "rev-list", "--count", f"HEAD..{holder['v2_head']}"),
                            "0",
                        )
                    else:
                        self.assertEqual(launches, [])
                        self.assertEqual(state["worker_worktrees"]["leases"], holder["leases_before"])
                        self.assertEqual(
                            state["worker_worktrees"]["leases"][self.task_id]["branch"],
                            holder["v2_branch"],
                        )
                        self.assertFalse((self.root / "worktrees").exists())

    def test_rename_from_out_of_scope_to_scratch_is_refused_everywhere(self) -> None:
        import copy

        def tree_snapshot(path: Path) -> dict:
            return {
                "head": self._git(path, "rev-parse", "HEAD"),
                "branch": self._git(path, "branch", "--show-current"),
                "status": self._git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all"),
                "index": self._git(path, "ls-files", "--stage"),
                "staged": self._git(path, "diff", "--cached", "--binary"),
                "unstaged": self._git(path, "diff", "--binary"),
            }

        # Direct unit checks on _classify_worktree_dirt (text and NUL-delimited).
        self.assertEqual(
            worker_workspace._classify_worktree_dirt("R  unrelated.py -> .orchestrator/reviews/old.py"),
            ("real", []),
        )
        self.assertEqual(
            worker_workspace._classify_worktree_dirt(
                "R  .orchestrator/reviews/old.py\0unrelated.py\0"
            ),
            ("real", []),
        )
        self.assertEqual(
            worker_workspace._classify_worktree_dirt(
                "R  .orchestrator/reviews/b.md\0.orchestrator/reviews/a.md\0"
            ),
            ("scratch_only", [".orchestrator/reviews/a.md", ".orchestrator/reviews/b.md"]),
        )
        self.assertEqual(
            worker_workspace._classify_worktree_dirt(
                "C  .orchestrator/reviews/copy.md\0unrelated.py\0"
            ),
            ("real", []),
        )

        # Two-tree handoff refusal: git mv unrelated.py into .orchestrator/reviews/old.py
        # must behave identically to git mv unrelated.py into docs/old.py.
        for requeue in (False, True):
            for dest in (".orchestrator/reviews/old.py", "docs/old.py"):
                with self.subTest("different_path_rename", dest=dest, requeue=requeue):
                    holder: dict = {}

                    def corrupt(state, target=dest):
                        self._git(self.worktree, "add", "-A")
                        self._git(self.worktree, "commit", "-qm", "commit wip before mv")
                        other = self.root / "worktrees" / "candidate"
                        other.parent.mkdir(parents=True, exist_ok=True)
                        self._git(
                            self.repo, "worktree", "add", "-q", "-b",
                            f"{self.source_branch}-v2", str(other), "HEAD",
                        )
                        (self.worktree / target).parent.mkdir(parents=True, exist_ok=True)
                        self._git(self.worktree, "mv", "unrelated.py", target)
                        for key, record in state["queue"]["events"].items():
                            if key != "evt-0":
                                record["intent"]["metadata"]["workspace_path"] = str(other)
                        holder["other"] = other
                        holder["orig_before"] = tree_snapshot(self.worktree)
                        holder["other_before"] = tree_snapshot(other)
                        holder["leases_before"] = copy.deepcopy(state["worker_worktrees"]["leases"])

                    launches, _, state = self._planned_exit_resume(corrupt, requeue=requeue)
                    self.assertEqual(launches, [])
                    self.assertEqual(state["worker_worktrees"]["leases"], holder["leases_before"])
                    self.assertEqual(tree_snapshot(self.worktree), holder["orig_before"])
                    self.assertEqual(tree_snapshot(holder["other"]), holder["other_before"])
                    self.assertEqual(list(self.root.rglob("manifest.json")), [])
                    self.assertEqual(
                        list(self.root.rglob(".orchestrator/worker-runtime/task-context/*")), [],
                    )

        # Same-tree _refresh_reused_worker_worktree must refuse out-of-scope -> scratch rename,
        # while still cleaning a normal scratch-to-scratch rename.
        self.doCleanups()
        self.setUp()
        self._git(self.worktree, "reset", "-q", "--hard")
        self._git(self.worktree, "clean", "-qfd")
        (self.worktree / ".orchestrator" / "reviews").mkdir(parents=True, exist_ok=True)
        self._git(self.worktree, "mv", "unrelated.py", ".orchestrator/reviews/old.py")
        before_mv = tree_snapshot(self.worktree)
        ok, status = worker_workspace._refresh_reused_worker_worktree(self.worktree, self.source_head)
        self.assertFalse(ok)
        self.assertEqual(status, "skipped_dirty_worktree")
        self.assertEqual(tree_snapshot(self.worktree), before_mv)

        # Normal scratch-to-scratch rename is cleaned cleanly on reuse.
        self._git(self.worktree, "reset", "-q", "--hard")
        self._git(self.worktree, "clean", "-qfd")
        scratch_dir = self.worktree / ".orchestrator" / "reviews"
        scratch_dir.mkdir(parents=True, exist_ok=True)
        (scratch_dir / "a.md").write_text("scratch\n", encoding="utf-8")
        self._git(self.worktree, "add", ".orchestrator/reviews/a.md")
        self._git(self.worktree, "commit", "-qm", "track scratch")
        scratch_head = self._git(self.worktree, "rev-parse", "HEAD")
        self._git(self.worktree, "mv", ".orchestrator/reviews/a.md", ".orchestrator/reviews/b.md")
        ok, status = worker_workspace._refresh_reused_worker_worktree(self.worktree, scratch_head)
        self.assertTrue(ok, status)
        self.assertIn("scratch_restored", status)
        self.assertEqual(self._git(self.worktree, "status", "--porcelain"), "")
        self.assertTrue((scratch_dir / "a.md").exists())
        self.assertFalse((scratch_dir / "b.md").exists())

    def test_transient_prelaunch_retry_backoff_launches_once_and_rejects_cleared_or_unknown(self) -> None:
        import contextlib
        import copy

        def run_retry_cycle(*, requeue: bool, first_mode: str, tamper=None):
            self.doCleanups()
            self.setUp()
            sup, ts, config, task = self._real_flow_fixture()
            config["paths"]["evidence_dir"] = str(self.root / "evidence")
            config["worker_worktrees"] = {"root": str(self.root / "worktrees")}
            _, _, state = self._exited_fixture()
            del state["queue"]["events"]["evt-1"]
            if not requeue:
                del task["review_requeue_intent"]
            self._write_status(config, task)
            state = ts.with_healthy_delivery_health(config, state)
            before, launches, calls = self._full_snapshot(), [], []

            def start_stub(*args, **kwargs):
                calls.append(1)
                if len(calls) == 1:
                    if first_mode == "transient":
                        return False, "temporarily unavailable", {}
                    if first_mode == "auth_retry_after":
                        return False, "auth rate limit", {
                            "metadata": {"auth_probe": {
                                "source": "live", "ready": False,
                                "status": "auth_retry_after",
                                "retry_at": "2020-01-01T00:00:00Z",
                                "error": "rate limited",
                            }},
                        }
                    if first_mode == "started_then_cleared":
                        # Simulate a real launch that actually started and was later cleared.
                        return True, "run-1", {}
                launches.append(1)
                return True, f"run-ok-{len(launches)}", {}

            with contextlib.ExitStack() as stack:
                for patcher in self._flow_patches(sup, launches):
                    stack.enter_context(patcher)
                stack.enter_context(
                    mock.patch.object(sup, "start_worker_for_request", side_effect=start_stub)
                )
                plan = sup.build_dispatch_plan(
                    config, state, {"tasks": [task]}, [], live_total=0, activity_events=[]
                )
                self.assertTrue(sup.reserve_dispatch_plan(config, state, plan, activity_events=[]))
                new_id = next(key for key in state["queue"]["events"] if key != "evt-0")
                sup.process_queue(config, state)
                rec = state["queue"]["events"][new_id]
                if first_mode == "transient":
                    self.assertEqual(rec["status"], "retry_backoff")
                    self.assertTrue(rec.get("processed_at"))
                    self.assertFalse(rec.get("run_id"))
                    self.assertFalse(rec.get("lease_acquired_at"))
                    rec["next_retry_at"] = "2020-01-01T00:00:00Z"
                elif first_mode == "auth_retry_after":
                    self.assertEqual(rec["status"], "pending")
                    state.pop("delivery_health", None)
                    state = ts.with_healthy_delivery_health(config, state)
                elif first_mode == "started_then_cleared":
                    # Clear run/lease fields while leaving processed_at.
                    for field in ("run_id", "lease_owner", "lease_acquired_at", "lease_expires_at"):
                        rec.pop(field, None)
                    rec["status"] = "pending"
                if tamper:
                    tamper(state, new_id, sup)
                lease_before = copy.deepcopy(state["worker_worktrees"]["leases"][self.task_id])
                sup.process_queue(config, state)
                if launches:
                    # A third pass must not launch a second time.
                    sup.process_queue(config, state)
                return launches, before, state, new_id, lease_before

        for requeue in (False, True):
            with self.subTest("transient positive", requeue=requeue):
                launches, before, state, new_id, _ = run_retry_cycle(
                    requeue=requeue, first_mode="transient",
                )
                self.assertEqual(launches, [1], state["queue"]["events"][new_id])
                self.assertEqual(self._full_snapshot(), before)
                self.assertEqual(
                    len(list(self.root.rglob("manifest.json"))),
                    0 if requeue else 1,
                )

            with self.subTest("auth_retry_after control", requeue=requeue):
                launches, before, state, new_id, _ = run_retry_cycle(
                    requeue=requeue, first_mode="auth_retry_after",
                )
                self.assertEqual(launches, [1], state["queue"]["events"][new_id])
                self.assertEqual(self._full_snapshot(), before)

            negatives = (
                (
                    "started then cleared leaving processed_at",
                    "started_then_cleared",
                    None,
                ),
                (
                    "requeued_at set via reset helper",
                    "transient",
                    lambda st, eid, sup: sup._reset_queue_record_for_redispatch(
                        st["queue"]["events"][eid], reason="boot",
                    ),
                ),
                (
                    "worker row exists for retried event",
                    "transient",
                    lambda st, eid, _sup: st["workers"].update({
                        "run-ghost": self._worker(run="run-ghost", event=eid, status="failed"),
                    }),
                ),
                (
                    "missing prelaunch_admission",
                    "transient",
                    lambda st, _eid, _sup: st["worker_worktrees"]["leases"][self.task_id].pop(
                        "prelaunch_admission", None,
                    ),
                ),
                (
                    "mismatched prelaunch_admission event_id",
                    "transient",
                    lambda st, _eid, _sup: st["worker_worktrees"]["leases"][self.task_id][
                        "prelaunch_admission"
                    ].update(event_id="evt-other"),
                ),
                (
                    "tampered prior evt-0 loses exit proof",
                    "transient",
                    lambda st, _eid, _sup: st["queue"]["events"]["evt-0"].update(
                        status="started", lease_released_at=None,
                    ),
                ),
                (
                    "tampered prior evt-0 on auth_retry_after",
                    "auth_retry_after",
                    lambda st, _eid, _sup: st["queue"]["events"]["evt-0"].update(
                        status="started", lease_released_at=None,
                    ),
                ),
                (
                    "forged retry_backoff with mismatched retry_count",
                    "transient",
                    lambda st, eid, _sup: st["queue"]["events"][eid].update(retry_count=2),
                ),
                (
                    "live pid on retried event",
                    "transient",
                    lambda st, eid, _sup: st["queue"]["events"][eid].update(pid=os.getpid()),
                ),
            )
            for name, mode, tamper in negatives:
                with self.subTest(name, requeue=requeue):
                    launches, before, state, new_id, lease_before = run_retry_cycle(
                        requeue=requeue, first_mode=mode, tamper=tamper,
                    )
                    self.assertEqual(launches, [], state["queue"]["events"][new_id])
                    self.assertEqual(self._full_snapshot(), before)
                    self.assertEqual(
                        state["worker_worktrees"]["leases"][self.task_id], lease_before,
                    )
                    if name == "tampered prior evt-0 on auth_retry_after":
                        self.assertIn(
                            "skipped_dirty_worktree",
                            str(state["queue"]["events"][new_id].get("last_wait_reason") or ""),
                        )

    def test_consecutive_prelaunch_failures_and_pending_waits_launch_once(self) -> None:
        import contextlib

        def run_sequence(*, requeue: bool, sequence: tuple[str, ...]):
            self.doCleanups()
            self.setUp()
            sup, ts, config, task = self._real_flow_fixture()
            config["paths"]["evidence_dir"] = str(self.root / "evidence")
            config["worker_worktrees"] = {"root": str(self.root / "worktrees")}
            _, _, state = self._exited_fixture()
            del state["queue"]["events"]["evt-1"]
            if not requeue:
                del task["review_requeue_intent"]
            self._write_status(config, task)
            state = ts.with_healthy_delivery_health(config, state)
            before, launches, step_idx = self._full_snapshot(), [], [0]

            def start_stub(*args, **kwargs):
                idx = step_idx[0]
                step_idx[0] += 1
                if idx < len(sequence):
                    mode = sequence[idx]
                    if mode == "transient":
                        return False, "temporarily unavailable", {}
                    if mode == "auth_retry_after":
                        return False, "auth rate limit", {
                            "metadata": {"auth_probe": {
                                "source": "live", "ready": False,
                                "status": "auth_retry_after",
                                "retry_at": "2020-01-01T00:00:00Z",
                                "error": "rate limited",
                            }},
                        }
                    if mode == "real_start":
                        return True, "run-started", {}
                launches.append(1)
                return True, f"run-ok-{len(launches)}", {}

            with contextlib.ExitStack() as stack:
                for patcher in self._flow_patches(sup, launches):
                    stack.enter_context(patcher)
                stack.enter_context(
                    mock.patch.object(sup, "start_worker_for_request", side_effect=start_stub)
                )
                plan = sup.build_dispatch_plan(
                    config, state, {"tasks": [task]}, [], live_total=0, activity_events=[]
                )
                self.assertTrue(sup.reserve_dispatch_plan(config, state, plan, activity_events=[]))
                new_id = next(key for key in state["queue"]["events"] if key != "evt-0")
                for mode in sequence:
                    sup.process_queue(config, state)
                    rec = state["queue"]["events"][new_id]
                    if mode == "transient":
                        self.assertEqual(rec["status"], "retry_backoff")
                        rec["next_retry_at"] = "2020-01-01T00:00:00Z"
                    elif mode == "auth_retry_after":
                        self.assertEqual(rec["status"], "pending")
                        state.pop("delivery_health", None)
                        state = ts.with_healthy_delivery_health(config, state)
                    elif mode == "pending_wait_before_prepare":
                        # Not reached via start_stub; handled outside if requested.
                        pass
                    elif mode == "real_start":
                        for field in ("run_id", "lease_owner", "lease_acquired_at", "lease_expires_at"):
                            rec.pop(field, None)
                        rec["status"] = "pending"
                sup.process_queue(config, state)
                if launches:
                    # A subsequent pass must not launch a second time.
                    sup.process_queue(config, state)
                return launches, before, state, new_id

        for requeue in (False, True):
            with self.subTest("transient then auth_retry_after", requeue=requeue):
                launches, before, state, new_id = run_sequence(
                    requeue=requeue, sequence=("transient", "auth_retry_after"),
                )
                self.assertEqual(launches, [1], state["queue"]["events"][new_id])
                self.assertEqual(self._full_snapshot(), before)
                self.assertEqual(len(list(self.root.rglob("manifest.json"))), 0 if requeue else 1)

            with self.subTest("transient then transient", requeue=requeue):
                launches, before, state, new_id = run_sequence(
                    requeue=requeue, sequence=("transient", "transient"),
                )
                self.assertEqual(launches, [1], state["queue"]["events"][new_id])
                self.assertEqual(self._full_snapshot(), before)
                self.assertEqual(len(list(self.root.rglob("manifest.json"))), 0 if requeue else 1)

            with self.subTest("transient then health_refresh_required pending", requeue=requeue):
                self.doCleanups()
                self.setUp()
                sup, ts, config, task = self._real_flow_fixture()
                config["paths"]["evidence_dir"] = str(self.root / "evidence")
                config["worker_worktrees"] = {"root": str(self.root / "worktrees")}
                _, _, state = self._exited_fixture()
                del state["queue"]["events"]["evt-1"]
                if not requeue:
                    del task["review_requeue_intent"]
                self._write_status(config, task)
                state = ts.with_healthy_delivery_health(config, state)
                before, launches, calls = self._full_snapshot(), [], [0]

                def start_stub(*args, **kwargs):
                    calls[0] += 1
                    if calls[0] == 1:
                        return False, "temporarily unavailable", {}
                    launches.append(1)
                    return True, "run-ok-1", {}

                with contextlib.ExitStack() as stack:
                    for patcher in self._flow_patches(sup, launches):
                        stack.enter_context(patcher)
                    stack.enter_context(
                        mock.patch.object(sup, "start_worker_for_request", side_effect=start_stub)
                    )
                    plan = sup.build_dispatch_plan(
                        config, state, {"tasks": [task]}, [], live_total=0, activity_events=[]
                    )
                    self.assertTrue(sup.reserve_dispatch_plan(config, state, plan, activity_events=[]))
                    new_id = next(key for key in state["queue"]["events"] if key != "evt-0")
                    sup.process_queue(config, state)
                    rec = state["queue"]["events"][new_id]
                    self.assertEqual(rec["status"], "retry_backoff")
                    rec["next_retry_at"] = "2020-01-01T00:00:00Z"
                    # Simulate _set_pending_wait_reason before prepare updates prelaunch_admission.
                    sup._set_pending_wait_reason(rec, "health_refresh_required")
                    sup.process_queue(config, state)
                    sup.process_queue(config, state)
                self.assertEqual(launches, [1], state["queue"]["events"][new_id])
                self.assertEqual(self._full_snapshot(), before)

            with self.subTest("transient then real_start cleared is refused", requeue=requeue):
                launches, before, state, new_id = run_sequence(
                    requeue=requeue, sequence=("transient", "real_start"),
                )
                self.assertEqual(launches, [], state["queue"]["events"][new_id])
                self.assertEqual(self._full_snapshot(), before)

    def test_cleanup_protects_resumable_holders_and_vanished_versioned_lease(self) -> None:
        import contextlib
        import copy
        import shutil

        def move_to_managed_worktree(config, state):
            target = worker_workspace.worker_task_worktree_path(config, self.task_id)
            target.parent.mkdir(parents=True, exist_ok=True)
            self._git(self.repo, "worktree", "move", str(self.worktree), str(target))
            self.worktree = target
            state["worker_worktrees"]["leases"][self.task_id]["path"] = str(target)
            return target

        def seed_real_task_store(sup, config, task):
            store_dir = tempfile.TemporaryDirectory(prefix="pantheon-task-store-")
            self.addCleanup(store_dir.cleanup)
            event_log = Path(store_dir.name) / "tasks.jsonl"
            config["task_state_store"] = {
                "mode": "authoritative",
                "event_log": str(event_log),
            }
            status = {"tasks": [task], "blockers": [], "handoffs": []}
            sup.rewrite_task_state_store.append_state_commit(
                event_log, status, source="test-seed",
            )
            self._write_status(config, task)

        for requeue in (False, True):
            for mode in ("retry_backoff", "pending_auth"):
                with self.subTest("cleanup during prelaunch retry", requeue=requeue, mode=mode):
                    self.doCleanups()
                    self.setUp()
                    sup, ts, config, task = self._real_flow_fixture()
                    config["paths"]["evidence_dir"] = str(self.root / "evidence")
                    config["worker_worktrees"] = {"root": str(self.root / "worktrees")}
                    config["worker_worktree_cleanup"] = {
                        "enabled": True,
                        "cleanup_inactive_leases": True,
                        "archive_dirty_worktrees": True,
                        "force_remove_archived_dirty": True,
                        "archive_root": str(self.root / "disposal-archive"),
                    }
                    _, _, state = self._exited_fixture()
                    del state["queue"]["events"]["evt-1"]
                    if not requeue:
                        del task["review_requeue_intent"]
                    seed_real_task_store(sup, config, task)
                    target = move_to_managed_worktree(config, state)
                    state = ts.with_healthy_delivery_health(config, state)
                    before, launches, calls = self._full_snapshot(), [], [0]

                    def start_stub(*args, **kwargs):
                        calls[0] += 1
                        if calls[0] == 1:
                            if mode == "retry_backoff":
                                return False, "temporarily unavailable", {}
                            return False, "auth rate limit", {
                                "metadata": {"auth_probe": {
                                    "source": "live", "ready": False,
                                    "status": "auth_retry_after",
                                    "retry_at": "2020-01-01T00:00:00Z",
                                    "error": "rate limited",
                                }},
                            }
                        launches.append(1)
                        return True, "run-ok", {}

                    with contextlib.ExitStack() as stack:
                        for patcher in self._flow_patches(sup, launches):
                            stack.enter_context(patcher)
                        stack.enter_context(
                            mock.patch.object(sup, "start_worker_for_request", side_effect=start_stub)
                        )
                        plan = sup.build_dispatch_plan(
                            config, state, {"tasks": [task]}, [], live_total=0, activity_events=[]
                        )
                        self.assertTrue(sup.reserve_dispatch_plan(config, state, plan, activity_events=[]))
                        new_id = next(key for key in state["queue"]["events"] if key != "evt-0")
                        sup.process_queue(config, state)
                        rec = state["queue"]["events"][new_id]
                        worker_workspace.cleanup_inactive_worker_worktrees(config, state)
                        last_run = state["worker_worktree_cleanup"]["last_run"]
                        self.assertEqual(last_run["removed"], 0, last_run)
                        self.assertEqual(last_run["archived"], 0, last_run)
                        self.assertTrue(target.exists())
                        self.assertTrue((target / "docs/evidence/raw.bin").exists())
                        self.assertIn(self.task_id, state["worker_worktrees"]["leases"])
                        self.assertEqual(self._full_snapshot(), before)
                        if mode == "retry_backoff":
                            rec["next_retry_at"] = "2020-01-01T00:00:00Z"
                        else:
                            state.pop("delivery_health", None)
                            state = ts.with_healthy_delivery_health(config, state)
                        sup.process_queue(config, state)
                    self.assertEqual(launches, [1], state["queue"]["events"][new_id])
                    self.assertEqual(self._full_snapshot(), before)
                    self.assertTrue((target / "docs/evidence/raw.bin").exists())
                    archive_manifests = [
                        json.loads(p.read_text(encoding="utf-8"))
                        for p in (self.root / "disposal-archive").glob("*/manifest.json")
                    ] if (self.root / "disposal-archive").exists() else []
                    self.assertEqual(
                        [m["reason"] for m in archive_manifests],
                        [] if requeue else ["owner_wip_resume_preserve"],
                    )

        # Subprocess with cwd outside worktree holding scoped_service.py r+b via stdin.
        with self.subTest("cleanup refuses external stdin file holder"):
            self.doCleanups()
            self.setUp()
            sup, ts, config, task = self._real_flow_fixture()
            config["worker_worktrees"] = {"root": str(self.root / "worktrees")}
            config["worker_worktree_cleanup"] = {
                "enabled": True,
                "cleanup_inactive_leases": True,
                "archive_dirty_worktrees": True,
                "force_remove_archived_dirty": True,
                "archive_root": str(self.root / "disposal-archive"),
            }
            _, _, state = self._exited_fixture()
            del state["queue"]["events"]["evt-1"]
            del task["review_requeue_intent"]
            seed_real_task_store(sup, config, task)
            target = move_to_managed_worktree(config, state)
            holder = subprocess.Popen(
                [sys.executable, "-c",
                 "import sys; p = sys.stdin.readline().strip(); "
                 "f = open(p, 'r+b'); print('ready', flush=True); sys.stdin.read()"],
                cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            )
            try:
                holder.stdin.write(str(target / "scoped_service.py") + "\n")
                holder.stdin.flush()
                self.assertEqual(holder.stdout.readline().strip(), "ready")
                self.assertTrue(worker_workspace._worktree_has_live_process(target))
                worker_workspace.cleanup_inactive_worker_worktrees(config, state)
                last_run = state["worker_worktree_cleanup"]["last_run"]
                self.assertGreaterEqual(last_run["active"], 1, last_run)
                self.assertEqual(last_run["archived"], 0, last_run)
                self.assertEqual(last_run["removed"], 0, last_run)
                self.assertTrue(target.exists())
                self.assertIn(self.task_id, state["worker_worktrees"]["leases"])
            finally:
                holder.communicate(timeout=5)

        # Failed worker carrying only live child_pid protects checkout during cleanup.
        with self.subTest("cleanup refuses failed worker with live child_pid"):
            self.doCleanups()
            self.setUp()
            sup, ts, config, task = self._real_flow_fixture()
            config["worker_worktrees"] = {"root": str(self.root / "worktrees")}
            config["worker_worktree_cleanup"] = {
                "enabled": True,
                "cleanup_inactive_leases": True,
                "archive_dirty_worktrees": True,
                "force_remove_archived_dirty": True,
                "archive_root": str(self.root / "disposal-archive"),
            }
            _, _, state = self._exited_fixture()
            del state["queue"]["events"]["evt-1"]
            del task["review_requeue_intent"]
            seed_real_task_store(sup, config, task)
            target = move_to_managed_worktree(config, state)
            state["workers"]["run-0"] = self._worker(
                status="failed", pid=None, child_pid=os.getpid(),
                workspace_path=str(target),
            )
            worker_workspace.cleanup_inactive_worker_worktrees(config, state)
            last_run = state["worker_worktree_cleanup"]["last_run"]
            self.assertGreaterEqual(last_run["active"], 1, last_run)
            self.assertEqual(last_run["removed"], 0, last_run)
            self.assertTrue(target.exists())
            self.assertIn(self.task_id, state["worker_worktrees"]["leases"])

        # Vanished leased -v2 checkout keeps its lease across cleanup and rebuilds -v2.
        with self.subTest("cleanup preserves vanished v2 lease"):
            self.doCleanups()
            self.setUp()
            sup, ts, config, task = self._real_flow_fixture()
            config["worker_worktrees"] = {"root": str(self.root / "worktrees")}
            config["worker_worktree_cleanup"] = {
                "enabled": True,
                "cleanup_inactive_leases": True,
                "archive_dirty_worktrees": True,
                "force_remove_archived_dirty": True,
                "archive_root": str(self.root / "disposal-archive"),
            }
            _, _, state = self._exited_fixture()
            del state["queue"]["events"]["evt-1"]
            del task["review_requeue_intent"]
            seed_real_task_store(sup, config, task)
            target = move_to_managed_worktree(config, state)
            v2_branch = f"{self.source_branch}-v2"
            self._git(target, "add", "-A")
            self._git(target, "commit", "-qm", "base commit")
            self._git(target, "checkout", "-q", "-b", v2_branch)
            (target / "scoped_service.py").write_text("v2 commit\n", encoding="utf-8")
            self._git(target, "add", "scoped_service.py")
            self._git(target, "commit", "-qm", "v2 progress")
            v2_head = self._git(target, "rev-parse", "HEAD")
            state["worker_worktrees"]["leases"][self.task_id]["branch"] = v2_branch
            self._git(self.repo, "worktree", "remove", str(target))
            self.assertFalse(target.exists())
            lease_before = copy.deepcopy(state["worker_worktrees"]["leases"][self.task_id])
            worker_workspace.cleanup_inactive_worker_worktrees(config, state)
            self.assertEqual(state["worker_worktrees"]["leases"].get(self.task_id), lease_before)
            state = ts.with_healthy_delivery_health(config, state)
            launches = []
            with contextlib.ExitStack() as stack:
                for patcher in self._flow_patches(sup, launches):
                    stack.enter_context(patcher)
                plan = sup.build_dispatch_plan(
                    config, state, {"tasks": [task]}, [], live_total=0, activity_events=[]
                )
                self.assertTrue(sup.reserve_dispatch_plan(config, state, plan, activity_events=[]))
                sup.process_queue(config, state)
            self.assertEqual(launches, [1])
            rebuilt = Path(state["worker_worktrees"]["leases"][self.task_id]["path"])
            self.assertEqual(self._git(rebuilt, "branch", "--show-current"), v2_branch)
            self.assertEqual(self._git(rebuilt, "rev-list", "--count", f"HEAD..{v2_head}"), "0")

        # Positive control: terminal (done) task with no live holder or pending event IS cleaned.
        with self.subTest("terminal done task still cleaned"):
            self.doCleanups()
            self.setUp()
            sup, ts, config, task = self._real_flow_fixture()
            config["worker_worktrees"] = {"root": str(self.root / "worktrees")}
            config["worker_worktree_cleanup"] = {
                "enabled": True,
                "cleanup_inactive_leases": True,
                "archive_dirty_worktrees": True,
                "force_remove_archived_dirty": True,
                "archive_root": str(self.root / "disposal-archive"),
            }
            _, _, state = self._exited_fixture()
            del state["queue"]["events"]["evt-1"]
            del task["review_requeue_intent"]
            task["status"] = "done"
            seed_real_task_store(sup, config, task)
            target = move_to_managed_worktree(config, state)
            shutil.rmtree(self.root / "disposal-archive", ignore_errors=True)
            changed = worker_workspace.cleanup_inactive_worker_worktrees(config, state)
            self.assertTrue(changed)
            self.assertFalse(target.exists())
            self.assertNotIn(self.task_id, state["worker_worktrees"]["leases"])

    def test_in_scope_rename_resumes_and_restores_with_default_git_config(self) -> None:
        import copy

        for requeue in (False, True):
            for modify_after_mv in (False, True):
                with self.subTest("in_scope_mv", requeue=requeue, modify_after_mv=modify_after_mv):
                    holder: dict = {}

                    def corrupt(_state, mod=modify_after_mv):
                        self._git(self.worktree, "mv", "docs/evidence/evidence.json", "docs/evidence/moved.json")
                        if mod:
                            (self.worktree / "docs/evidence/moved.json").write_text("edited after mv\n", encoding="utf-8")
                        holder["snap"] = self._full_snapshot()

                    launches, _, state = self._planned_exit_resume(corrupt, requeue=requeue)
                    self.assertEqual(launches, [1])
                    self.assertEqual(self._full_snapshot(), holder["snap"])
                    if not requeue:
                        manifests = list(self.root.rglob("manifest.json"))
                        self.assertEqual(len(manifests), 1)
                        archive_dir = manifests[0].parent
                        manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
                        self.assertIn("docs/evidence/moved.json", manifest["file_checksums"])
                        self.assertIn("docs/evidence/evidence.json", manifest["deleted_files"])
                        # Restore staged & unstaged patches onto a clean HEAD checkout.
                        restore_dir = self.root / f"restore-{requeue}-{modify_after_mv}"
                        self._git(self.repo, "worktree", "add", "-q", "--detach", str(restore_dir), self.source_head)
                        staged_patch = archive_dir / "diff-staged.patch"
                        if staged_patch.read_bytes():
                            self._git(restore_dir, "apply", "--cached", "--whitespace=nowarn", str(staged_patch))
                        self.assertEqual(
                            self._git(restore_dir, "ls-files", "--stage", "-z"),
                            self._git(self.worktree, "ls-files", "--stage", "-z"),
                        )
                        if modify_after_mv:
                            self._git(restore_dir, "checkout-index", "-af")
                            work_patch = archive_dir / "diff.patch"
                            if work_patch.read_bytes():
                                self._git(restore_dir, "apply", "--whitespace=nowarn", str(work_patch))
                            self.assertEqual(
                                (restore_dir / "docs/evidence/moved.json").read_bytes(),
                                (self.worktree / "docs/evidence/moved.json").read_bytes(),
                            )

        # Out-of-scope source or destination renames must be refused untouched.
        for requeue in (False, True):
            for name, src, dst in (
                ("out_of_scope_source", "unrelated.py", "docs/evidence/moved.py"),
                ("out_of_scope_dest", "docs/evidence/evidence.json", "unrelated_moved.json"),
            ):
                with self.subTest(name, requeue=requeue):
                    holder = {}

                    def corrupt(state, s=src, d=dst):
                        self._git(self.worktree, "mv", s, d)
                        holder["snap"] = self._full_snapshot()
                        holder["leases"] = copy.deepcopy(state["worker_worktrees"]["leases"])

                    launches, _, state = self._planned_exit_resume(corrupt, requeue=requeue)
                    self.assertEqual(launches, [])
                    self.assertEqual(self._full_snapshot(), holder["snap"])
                    self.assertEqual(state["worker_worktrees"]["leases"], holder["leases"])
                    self.assertEqual(list(self.root.rglob("manifest.json")), [])
                    self.assertEqual(
                        list(self.root.rglob(".orchestrator/worker-runtime/task-context/*")), [],
                    )

    def test_worker_intent_lease_metadata_and_nested_live_worker_refuse(self) -> None:
        import copy

        seen: dict = {}

        def capture(corrupt):
            def wrapped(state):
                corrupt(state)
                seen["leases"] = copy.deepcopy(state["worker_worktrees"]["leases"])
            return wrapped

        negatives = (
            (
                "worker intent task_id conflict",
                lambda st: st["workers"].update({
                    "run-0": self._worker(intent={"task_id": "OTHER", "target_agent": "Codex"}),
                }),
            ),
            (
                "lease metadata workspace_task_id conflict",
                lambda st: st["worker_worktrees"]["leases"][self.task_id].update(
                    metadata={"workspace_task_id": "OTHER"},
                ),
            ),
            (
                "running worker nested queue_event_id live pid",
                lambda st: st["workers"].update({
                    "run-nested": {
                        "run_id": "run-nested",
                        "status": "running",
                        "pid": os.getpid(),
                        "request_snapshot": {"metadata": {"queue_event_id": "evt-0"}},
                    },
                }),
            ),
            (
                "running worker nested queue_event_id live child_pid",
                lambda st: st["workers"].update({
                    "run-nested": {
                        "run_id": "run-nested",
                        "status": "running",
                        "child_pid": os.getpid(),
                        "request_snapshot": {"metadata": {"queue_event_id": "evt-0"}},
                    },
                }),
            ),
        )
        for requeue in (False, True):
            for name, corrupt in negatives:
                with self.subTest(name, requeue=requeue):
                    launches, before, state = self._planned_exit_resume(
                        capture(corrupt), requeue=requeue,
                    )
                    self.assertEqual(launches, [])
                    self.assertEqual(state["worker_worktrees"]["leases"], seen["leases"])
                    self.assertEqual(self._full_snapshot(), before)
                    self.assertEqual(list(self.root.rglob("manifest.json")), [])
                    self.assertEqual(
                        list(self.root.rglob(".orchestrator/worker-runtime/task-context/*")), [],
                    )

            # Legitimate control with matching worker.intent and lease.metadata launches once.
            with self.subTest("matching worker intent and lease metadata", requeue=requeue):
                def matching(st):
                    st["workers"]["run-0"] = self._worker(
                        intent={"task_id": self.task_id, "target_agent": "Claude2"},
                    )
                    st["worker_worktrees"]["leases"][self.task_id]["metadata"] = {
                        "workspace_task_id": self.task_id,
                    }

                launches, before, _ = self._planned_exit_resume(matching, requeue=requeue)
                self.assertEqual(launches, [1])
                self.assertEqual(self._full_snapshot(), before)

    def test_prior_event_live_pid_without_worker_row_refuses_resume(self) -> None:
        import copy

        seen_leases = {}

        def capture(corrupt):
            def wrapped(state):
                corrupt(state)
                seen_leases["before"] = copy.deepcopy(state["worker_worktrees"]["leases"])
            return wrapped

        cases = (
            ("prior event outer pid", lambda st: st["queue"]["events"]["evt-0"].update(pid=os.getpid())),
            ("prior event child_pid", lambda st: st["queue"]["events"]["evt-0"].update(child_pid=os.getpid())),
            ("prior worker pid", lambda st: st["workers"].update({"run-0": self._worker(pid=os.getpid())})),
            ("own lease pid", lambda st: st["worker_worktrees"]["leases"][self.task_id].update(pid=os.getpid())),
        )
        for requeue in (False, True):
            for name, corrupt in cases:
                with self.subTest(name, requeue=requeue):
                    launches, before, state = self._planned_exit_resume(
                        capture(corrupt), requeue=requeue,
                    )
                    self.assertEqual(launches, [])
                    self.assertEqual(state["worker_worktrees"]["leases"], seen_leases["before"])
                    self.assertEqual(self._full_snapshot(), before)
                    self.assertEqual(list(self.root.rglob("manifest.json")), [])
                    self.assertEqual(
                        list(self.root.rglob(".orchestrator/worker-runtime/task-context/*")), [],
                    )

    # -- real planner -> reservation -> process_queue reopen regression ------

    def _real_flow_fixture(self, *, owner="Claude2", reviewer="Codex"):
        import test_supervisor as ts
        sup = worker_workspace._supervisor_module()
        config, task = self._resume_fixture(owner=owner, reviewer=reviewer)
        base = ts.config_fixture(self.root)
        for key in ("schema", "ready_dispatcher", "providers", "worker_reassignment"):
            config[key] = base[key]
        config["paths"].update(base["paths"])
        config["ready_dispatcher"] = {
            **base["ready_dispatcher"], "enabled": True,
            "max_concurrent_per_account": {"claude2_account": 2, "codex_account": 2},
        }
        config["agents"] = {
            "claude2": {"id": "claude2", "display_name": "Claude2", "provider": "claude2", "adapter": "codex", "max_parallel": 2},
            "codex": base["agents"]["codex"],
        }
        config["providers"] = {
            "claude2": {"delivery_mode": "codex", "account": "claude2-account"},
            "codex": base["providers"]["codex"],
        }
        config["worker_reassignment"] = {"enabled": False}
        config["worker_tree_guard"] = {"enabled": True, "mode": "block"}
        task = {**task, "depends_on": [], "last_update": "2026-11-12T14:00:00Z"}
        return sup, ts, config, task

    def _assert_wip_preserved(self, before):
        """Owner WIP bytes/head/index are unchanged; only the generated,
        untracked worker task-brief may appear beside them."""
        after = self._snapshot()
        self.assertEqual(after["head"], before["head"])
        self.assertEqual(after["files"], before["files"])
        generated = ".orchestrator/worker-runtime/task-context/"
        extra = [
            line for line in after["status"].splitlines()
            if line not in before["status"].splitlines()
        ]
        self.assertTrue(all(generated in line and line.startswith("??") for line in extra), extra)
        self.assertEqual(self._git(self.worktree, "diff", "--cached", "--name-only"), "")

    def _write_status(self, config, task):
        Path(config["paths"]["status_file"]).write_text(
            json.dumps({"tasks": [task]}), encoding="utf-8"
        )

    def _flow_patches(self, sup, launches, *, health_refresh=None):
        status_path = self.root / "ai-status.json"

        def read_status(*_a, **_k):
            return json.loads(status_path.read_text(encoding="utf-8"))

        return [
            mock.patch.object(sup, "load_status", side_effect=read_status),
            mock.patch.object(worker_workspace, "load_status", side_effect=read_status),
            mock.patch.object(sup, "write_activity_log"),
            mock.patch.object(sup, "sync_dispatched_task_status", create=True),
            mock.patch.object(sup, "command_runtime_dispatch_block_reason", return_value=None),
            mock.patch.object(worker_workspace, "_fetch_worker_base_ref", return_value=(True, None)),
            mock.patch.object(worker_workspace, "validate_task_repository_scope", return_value="pantheon"),
            mock.patch.object(sup, "prepare_worker_workspace", worker_workspace.prepare_worker_workspace),
            mock.patch.object(
                sup, "start_worker_for_request",
                side_effect=lambda *a, **k: launches.append(1) or (True, {}, {}),
            ),
        ]

    def test_shrinking_activity_reopen_wake_survives_real_plan_reserve_process(self) -> None:
        import contextlib
        sup, ts, config, task = self._real_flow_fixture()
        self._write_status(config, task)
        self._dirty_owned_wip()
        before = self._snapshot()
        reopen = {"ts": "2026-11-12T14:37:57Z", "agent": "Human/Ops", "type": "reopen", "task_id": self.task_id}
        state = ts.with_healthy_delivery_health(
            config, {"workers": {}, "queue": {"events": {}}, "worker_worktrees": {"leases": {}}}
        )
        launches: list[int] = []
        with contextlib.ExitStack() as stack:
            for patcher in self._flow_patches(sup, launches):
                stack.enter_context(patcher)
            status = {"tasks": [task]}
            # Plan sees two reopen history rows; the tail then rotates to one.
            plan = sup.build_dispatch_plan(
                config, state, status, [], live_total=0, activity_events=[reopen, reopen]
            )
            self.assertEqual(len(plan["events"]), 1, plan)
            planned = plan["events"][0]
            self.assertEqual(planned["reason"], worker_workspace.REASON_OWNED_IN_PROGRESS)
            self.assertEqual(planned["review_requeue_intent_id"], task["review_requeue_intent"]["intent_id"])
            self.assertNotIn("review_reopen_revision", planned)
            self.assertTrue(sup.reserve_dispatch_plan(config, state, plan, activity_events=[reopen]))
            events = sup.queue_events(state)
            self.assertEqual(len(events), 1)
            event_id = events[0]["event_id"]

            # Pending -> materialized acknowledgement keeps the same wake valid.
            acked = {**task, "review_requeue_intent": {
                **task["review_requeue_intent"], "status": "materialized",
                "queue_event_id": event_id, "event_key": planned["key"],
                "materialized_at": "2026-11-12T14:38:00Z",
            }}
            self._write_status(config, acked)
            task_map = {self.task_id: acked}
            self.assertIsNone(
                sup.stale_dispatch_skip_message(config, events[0], task_map, activity_events=[])
            )

            # Genuine health-refresh wait must leave the event pending.
            healthy = state["delivery_health"]
            state["delivery_health"] = {"version": 1, "endpoints": {}, "accounts": {}}
            demand: list[dict[str, str]] = []
            sup.process_queue(config, state, health_refresh_demand=demand)
            self.assertEqual(launches, [])
            self.assertEqual(state["queue"]["events"][event_id]["status"], "pending")
            self.assertNotEqual(state["queue"]["events"][event_id].get("skip_reason"), "stale_dispatch_event")
            self.assertEqual(self._snapshot(), before)

            # Health recovered: exactly one same-owner launch, WIP untouched.
            state["delivery_health"] = healthy
            sup.process_queue(config, state)
            self.assertEqual(launches, [1], state["queue"]["events"][event_id])
            self._assert_wip_preserved(before)
            self.assertEqual(self._git(self.worktree, "stash", "list"), "")

            # Duplicate/restart replay of the same plan launches nothing more.
            self.assertFalse(sup.reserve_dispatch_plan(config, state, plan, activity_events=[]))
            sup.process_queue(config, state)
            self.assertEqual(launches, [1])
            self._assert_wip_preserved(before)

    def test_real_flow_rejects_stale_identity_and_non_owner_without_launch(self) -> None:
        import contextlib
        sup, ts, config, task = self._real_flow_fixture()
        self._write_status(config, task)
        self._dirty_owned_wip()
        before = self._snapshot()
        state = ts.with_healthy_delivery_health(
            config, {"workers": {}, "queue": {"events": {}}, "worker_worktrees": {"leases": {}}}
        )
        launches: list[int] = []
        with contextlib.ExitStack() as stack:
            for patcher in self._flow_patches(sup, launches):
                stack.enter_context(patcher)
            plan = sup.build_dispatch_plan(
                config, state, {"tasks": [task]}, [], live_total=0, activity_events=[]
            )
            self.assertTrue(sup.reserve_dispatch_plan(config, state, plan, activity_events=[]))
            event = sup.queue_events(state)[0]
            event_id = event["event_id"]
            intent = task["review_requeue_intent"]
            variants = {
                "intent": {**task, "review_requeue_intent": {**intent, "intent_id": "review-requeue-" + "b" * 64}},
                "generation": {**task, "generation": 2, "review_requeue_intent": {**intent, "task_generation": 2}},
                "owner": {**task, "owner": "Codex", "review_requeue_intent": {**intent, "owner": "Codex"}},
                "reviewer": {**task, "reviewer": "Codex3", "review_requeue_intent": {**intent, "reviewer": "Codex3"}},
                "dependency": {**task, "depends_on": ["OTHER-TASK"]},
            }
            for name, variant in variants.items():
                self.assertIsNotNone(
                    sup.stale_dispatch_skip_message(
                        config, event, {self.task_id: variant}, activity_events=[]
                    ),
                    name,
                )
            # Stale in the real queue path: event is completed, never launched.
            self._write_status(config, variants["intent"])
            sup.process_queue(config, state)
            record = state["queue"]["events"][event_id]
            self.assertEqual(launches, [])
            self.assertEqual(record.get("skip_reason"), "stale_dispatch_event")
            self.assertEqual(self._snapshot(), before)

    def test_real_flow_unrelated_file_refuses_launch_and_keeps_pending(self) -> None:
        import contextlib
        sup, ts, config, task = self._real_flow_fixture()
        self._write_status(config, task)
        self._dirty_owned_wip()
        (self.worktree / "unrelated.py").write_text("# stray\n", encoding="utf-8")
        before = self._snapshot()
        state = ts.with_healthy_delivery_health(
            config, {"workers": {}, "queue": {"events": {}}, "worker_worktrees": {"leases": {}}}
        )
        launches: list[int] = []
        with contextlib.ExitStack() as stack:
            for patcher in self._flow_patches(sup, launches):
                stack.enter_context(patcher)
            plan = sup.build_dispatch_plan(
                config, state, {"tasks": [task]}, [], live_total=0, activity_events=[]
            )
            self.assertTrue(sup.reserve_dispatch_plan(config, state, plan, activity_events=[]))
            event_id = sup.queue_events(state)[0]["event_id"]
            sup.process_queue(config, state)
        self.assertEqual(launches, [])
        self.assertEqual(state["queue"]["events"][event_id]["status"], "pending")
        self.assertEqual(self._snapshot(), before)

    def test_real_flow_overlapping_ff_wip_not_stashed_or_conflicted(self) -> None:
        """Full planner/reserve/process_queue: dev advances over a file the
        owner has staged+unstaged WIP on, with merge.autoStash=true."""
        import contextlib
        sup, ts, config, task = self._real_flow_fixture()
        self._write_status(config, task)
        self._git(self.worktree, "config", "merge.autoStash", "true")
        self._git(self.worktree, "config", "rebase.autoStash", "true")
        # Advance dev as a true fast-forward of the task head that touches
        # the very file the owner is editing.
        tmp_wt = self.root / "upstream-wt"
        self._git(self.repo, "worktree", "add", "--detach", str(tmp_wt), self.source_head)
        (tmp_wt / "scoped_service.py").write_text("def run():\n    return 'upstream'\n", encoding="utf-8")
        self._git(tmp_wt, "commit", "-qam", "upstream edit")
        new_base = self._git(tmp_wt, "rev-parse", "HEAD")
        self._git(self.repo, "worktree", "remove", "--force", str(tmp_wt))
        self._git(self.repo, "update-ref", "refs/heads/dev", new_base)
        self._git(self.repo, "update-ref", "refs/remotes/origin/dev", new_base)

        self._dirty_owned_wip()
        self._git(self.worktree, "add", "scoped_service.py", "docs/evidence/new.json")
        (self.worktree / "scoped_service.py").write_text(
            "def run():\n    return 'wip-unstaged'\n", encoding="utf-8")
        before = self._snapshot()
        index_before = self._git(self.worktree, "ls-files", "-s")
        cached_before = self._git(self.worktree, "diff", "--cached")
        unstaged_before = self._git(self.worktree, "diff")
        self.assertIn("M", before["status"])
        state = ts.with_healthy_delivery_health(
            config, {"workers": {}, "queue": {"events": {}}, "worker_worktrees": {"leases": {}}}
        )
        launches: list[int] = []
        with contextlib.ExitStack() as stack:
            for patcher in self._flow_patches(sup, launches):
                stack.enter_context(patcher)
            plan = sup.build_dispatch_plan(
                config, state, {"tasks": [task]}, [], live_total=0, activity_events=[]
            )
            self.assertTrue(sup.reserve_dispatch_plan(config, state, plan, activity_events=[]))
            sup.process_queue(config, state)
        # Owner WIP is resumed at its own head: never stashed, never conflicted,
        # index/worktree/head/attribution byte-identical; no auto-commit.
        self.assertEqual(self._git(self.worktree, "stash", "list"), "")
        self.assertEqual(self._git(self.repo, "stash", "list"), "")
        self.assertEqual(self._git(self.worktree, "diff", "--name-only", "--diff-filter=U"), "")
        self.assertNotIn("<<<<<<<", (self.worktree / "scoped_service.py").read_text(encoding="utf-8"))
        self.assertEqual(self._git(self.worktree, "ls-files", "-s"), index_before)
        self.assertEqual(self._git(self.worktree, "diff", "--cached"), cached_before)
        self.assertEqual(self._git(self.worktree, "diff"), unstaged_before)
        self.assertEqual(self._git(self.repo, "rev-parse", self.source_branch), self.source_head)
        after = self._snapshot()
        self.assertEqual(after["head"], before["head"])
        self.assertEqual(after["files"], before["files"])
        self.assertEqual(
            [l for l in after["status"].splitlines() if "task-context/" not in l],
            before["status"].splitlines(),
        )
        self.assertEqual(launches, [1])

    def test_textconv_cannot_hollow_out_archived_patches(self) -> None:
        config, task, state = self._exited_fixture()
        attributes = Path(self._git(self.worktree, "rev-parse", "--git-path", "info/attributes"))
        attributes = self.worktree / attributes
        attributes.parent.mkdir(parents=True, exist_ok=True)
        attributes.write_text("scoped_service.py diff=preview\n", encoding="utf-8")
        self._git(self.worktree, "config", "diff.preview.textconv", "head -n 1")
        self._git(self.worktree, "config", "diff.noprefix", "true")
        self._git(self.worktree, "config", "diff.context", "0")
        # An archive written by the textconv-affected commands is not reused.
        hollow = (("diff.patch", ("diff", "--binary")),
                  ("diff-staged.patch", ("diff", "--cached", "--binary")))
        with mock.patch.object(worker_workspace, "_PATCH_COMMANDS", hollow):
            old = worker_workspace._archive_dirty_worktree(
                self.worktree, self.root / "archive",
                reason="owner_wip_resume_preserve", max_file_bytes=0,
            )
        self.assertEqual((old / "diff-staged.patch").read_bytes(), b"")
        self.assertFalse(worker_workspace._owner_archive_matches(config, old, self.worktree))
        launches, record = self._run_process_queue(config, task, "Claude2", state=state)
        self.assertEqual(launches, [1], record)
        archive = Path(state["worker_worktrees"]["leases"][self.task_id]["wip_resume"]["archive"])
        self.assertNotEqual(archive, old)
        restored = self.root / "restored"
        self._git(self.repo, "worktree", "add", "--detach", str(restored),
                  self._git(self.worktree, "rev-parse", "HEAD"))
        self._git(restored, "apply", "--index", str(archive / "diff-staged.patch"))
        self.assertEqual(
            self._git(restored, "ls-files", "--stage"),
            self._git(self.worktree, "ls-files", "--stage"),
        )

    def test_unrestorable_staged_patch_is_not_launched(self) -> None:
        config, task, state = self._exited_fixture()
        lossy = (("diff.patch", ("diff", "--binary")),
                 ("diff-staged.patch", ("diff", "--cached", "--stat")))
        with mock.patch.object(worker_workspace, "_PATCH_COMMANDS", lossy):
            self._assert_no_launch_untouched(config, task, state)

    def test_contradicting_delivery_identity_is_not_exit_evidence(self) -> None:
        config, task, state = self._exited_fixture()
        events, lease = state["queue"]["events"], state["worker_worktrees"]["leases"][self.task_id]
        finalized = events["evt-0"]
        matching = self._worker(
            task_generation=1, workspace_mode="isolated_worktree", workspace_base_ref="origin/dev",
            status_root=str(self.root), workspace_path=str(self.worktree),
        )
        other = str(self.root / "other")
        conflicts = [("worker", key, value) for key, value in (
            ("task_generation", 2), ("workspace_base_ref", "origin/other"),
            ("workspace_mode", "shared"), ("status_root", other),
            ("request_snapshot", {"metadata": {"workspace_path": other}}),
        )] + [("intent", "event_id", "evt-other"), ("lease", "status_root", other)]
        for released in (True, False):
            record = finalized if released else {
                **finalized, "status": "queued", "lease_released_at": None,
            }
            for where, key, value in conflicts:
                with self.subTest(released=released, where=where, key=key):
                    events["evt-0"] = {**record, "intent": dict(record["intent"])}
                    state["workers"] = {"run-0": dict(matching)}
                    target = {"worker": state["workers"]["run-0"], "lease": lease,
                              "intent": events["evt-0"]["intent"]}[where]
                    target[key] = value
                    self._assert_no_launch_untouched(config, task, state)
                    lease.pop("status_root", None)
        events["evt-0"] = finalized
        state["workers"] = {"run-0": matching}
        lease["status_root"] = str(self.root)
        launches, record = self._run_process_queue(config, task, "Claude2", state=state)
        self.assertEqual(launches, [1], record)

    def test_review_requeue_resume_refuses_conflicts_and_competing_writers(self) -> None:
        config, task, state = self._exited_fixture()
        task["review_requeue_intent"] = self._resume_fixture()[1]["review_requeue_intent"]
        events, leases = state["queue"]["events"], state["worker_worktrees"]["leases"]
        lease, intent = leases[self.task_id], events["evt-0"]["intent"]
        cases = {
            "other card holds the path": lambda: leases.update(OTHER={"path": str(self.worktree)}),
            "lease of another task": lambda: lease.update(task_id="OTHER"),
            "lease of another status root": lambda: lease.update(status_root=str(self.root / "x")),
            "earlier delivery still started": lambda: events.update(
                {"evt-0": {"status": "started", "intent": intent}}),
            "worker of another generation": lambda: state["workers"].update(
                {"run-0": self._worker(task_generation=2)}),
        }
        originals = dict(lease), dict(events["evt-0"])
        for name, corrupt in cases.items():
            with self.subTest(name):
                corrupt()
                launches, record = self._run_process_queue(config, task, "Claude2", state=state)
                self.assertEqual(launches, [], record)
                leases.pop("OTHER", None)
                lease.clear(), lease.update(originals[0])
                events["evt-0"], state["workers"] = dict(originals[1]), {}
                events.pop("evt-q", None)
        task["artifacts"] = [f"pantheon:{item}" for item in task["artifacts"]]
        launches, record = self._run_process_queue(config, task, "Claude2", state=state)
        self.assertEqual(launches, [1], record)

    def test_cleanup_refuses_hidden_index_submodule_and_probe_error(self) -> None:
        import test_supervisor as integration

        fix = integration.LostLeaseWorkspaceRecoveryTests()
        fix.setUp()
        self.addCleanup(fix.doCleanups)
        with tempfile.TemporaryDirectory(prefix="cleanup-hidden-") as d:
            root = Path(d)
            _repo, task, state, workspace = fix._started_workspace(root)
            fix.config["worker_worktree_cleanup"] = {
                "enabled": True,
                "cleanup_inactive_leases": True,
                "archive_dirty_worktrees": True,
                "force_remove_archived_dirty": True,
                "archive_root": str(root / "disposal-archive"),
            }
            sup_file = workspace / ".orchestrator/supervisor.py"
            orig_bytes = sup_file.read_bytes()
            for flag in ("--assume-unchanged", "--skip-worktree"):
                with self.subTest(flag=flag):
                    fix._git(workspace, "update-index", flag, ".orchestrator/supervisor.py")
                    sup_file.write_bytes(orig_bytes + b"# hidden cleanup wip\n")
                    try:
                        worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
                        last_run = state["worker_worktree_cleanup"]["last_run"]
                        self.assertEqual(last_run["removed"], 0, last_run)
                        self.assertEqual(last_run["archived"], 0, last_run)
                        self.assertTrue(workspace.exists())
                        self.assertIn(task["id"], state["worker_worktrees"]["leases"])
                        self.assertEqual(sup_file.read_bytes(), orig_bytes + b"# hidden cleanup wip\n")
                    finally:
                        fix._git(workspace, "update-index", f"--no-{flag.lstrip('-')}", ".orchestrator/supervisor.py")
                        sup_file.write_bytes(orig_bytes)

            # Git probe failure during cleanup must preserve tree and lease.
            real_run = subprocess.run

            def fail_ls_files(args, **kwargs):
                if args[:2] == ["git", "ls-files"]:
                    return subprocess.CompletedProcess(args, 128, b"", b"injected ls-files error")
                return real_run(args, **kwargs)

            with self.subTest("git_probe_error"), mock.patch.object(subprocess, "run", fail_ls_files):
                worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
                last_run = state["worker_worktree_cleanup"]["last_run"]
                self.assertEqual(last_run["removed"], 0, last_run)
                self.assertTrue(workspace.exists())
                self.assertIn(task["id"], state["worker_worktrees"]["leases"])

            # Dirty submodule must preserve tree and lease during cleanup.
            sub_origin = root / "sub-origin"
            sub_origin.mkdir()
            fix._git(sub_origin, "init", "-q", "-b", "main")
            fix._git(sub_origin, "config", "user.name", "Test")
            fix._git(sub_origin, "config", "user.email", "test@example.com")
            (sub_origin / "s.txt").write_text("base\n", encoding="utf-8")
            fix._git(sub_origin, "add", "s.txt")
            fix._git(sub_origin, "commit", "-qm", "init")
            fix._git(workspace, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_origin), "sub")
            fix._git(workspace, "commit", "-qm", "add sub")
            (workspace / "sub" / "s.txt").write_text("dirty sub wip\n", encoding="utf-8")
            with self.subTest("dirty_submodule"):
                worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
                last_run = state["worker_worktree_cleanup"]["last_run"]
                self.assertEqual(last_run["removed"], 0, last_run)
                self.assertEqual(last_run["archived"], 0, last_run)
                self.assertTrue(workspace.exists())
                self.assertIn(task["id"], state["worker_worktrees"]["leases"])
                self.assertEqual((workspace / "sub" / "s.txt").read_text(encoding="utf-8"), "dirty sub wip\n")

            # Positive control: clean up once task is marked done in real TaskStore.
            (workspace / "sub" / "s.txt").write_text("base\n", encoding="utf-8")
            sup_file.write_bytes(orig_bytes + b"# normal wip\n")
            done_task = dict(task, status="done")
            fix._seed_status(fix.config, done_task)
            changed = worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
            self.assertTrue(changed)
            last_run = state["worker_worktree_cleanup"]["last_run"]
            self.assertEqual(last_run["archived"], 1, last_run)
            self.assertEqual(last_run["removed"], 1, last_run)
            self.assertFalse(workspace.exists())
            self.assertNotIn(task["id"], state["worker_worktrees"]["leases"])

    def test_cleanup_protects_wip_on_status_error_and_branch_drift(self) -> None:
        import test_supervisor as integration

        # Subtest 1: transient load_status RuntimeError protects normal uncommitted WIP.
        with self.subTest("load_status_runtime_error"):
            fix = integration.LostLeaseWorkspaceRecoveryTests()
            fix.setUp()
            self.addCleanup(fix.doCleanups)
            with tempfile.TemporaryDirectory(prefix="cleanup-status-err-") as d:
                root = Path(d)
                _repo, task, state, workspace = fix._started_workspace(root)
                fix.config["worker_worktree_cleanup"] = {
                    "enabled": True,
                    "cleanup_inactive_leases": True,
                    "archive_dirty_worktrees": True,
                    "force_remove_archived_dirty": True,
                    "archive_root": str(root / "disposal-archive"),
                }
                wip_file = workspace / ".orchestrator/supervisor.py"
                wip_file.write_text("# uncommitted progress\n", encoding="utf-8")
                with mock.patch.object(worker_workspace, "load_status", side_effect=RuntimeError("store offline")):
                    worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
                last_run = state["worker_worktree_cleanup"]["last_run"]
                self.assertEqual(last_run["removed"], 0, last_run)
                self.assertEqual(last_run["archived"], 0, last_run)
                self.assertTrue(workspace.exists())
                self.assertIn(task["id"], state["worker_worktrees"]["leases"])
                self.assertEqual(wip_file.read_text(encoding="utf-8"), "# uncommitted progress\n")

                # Positive control: once task is done in real TaskStore, cleanup reclaims it.
                fix._seed_status(fix.config, dict(task, status="done"))
                changed = worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
                self.assertTrue(changed)
                self.assertFalse(workspace.exists())
                self.assertNotIn(task["id"], state["worker_worktrees"]["leases"])

        # Subtest 2: actual branch drifted to -v2 with commit while lease.branch still records base branch.
        with self.subTest("branch_drift_to_v2"):
            fix = integration.LostLeaseWorkspaceRecoveryTests()
            fix.setUp()
            self.addCleanup(fix.doCleanups)
            with tempfile.TemporaryDirectory(prefix="cleanup-branch-drift-") as d:
                root = Path(d)
                _repo, task, state, workspace = fix._started_workspace(root)
                fix.config["worker_worktree_cleanup"] = {
                    "enabled": True,
                    "cleanup_inactive_leases": True,
                    "archive_dirty_worktrees": True,
                    "force_remove_archived_dirty": True,
                    "archive_root": str(root / "disposal-archive"),
                }
                v2_branch = f"task/{task['id']}-v2"
                fix._git(workspace, "checkout", "-q", "-b", v2_branch)
                (workspace / "v2.txt").write_text("v2 commit\n", encoding="utf-8")
                fix._git(workspace, "add", "v2.txt")
                fix._git(workspace, "commit", "-qm", "v2 progress")
                v2_head = fix._git(workspace, "rev-parse", "HEAD")
                self.assertEqual(state["worker_worktrees"]["leases"][task["id"]]["branch"], f"task/{task['id']}")

                worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
                last_run = state["worker_worktree_cleanup"]["last_run"]
                self.assertEqual(last_run["removed"], 0, last_run)
                self.assertTrue(workspace.exists())
                self.assertIn(task["id"], state["worker_worktrees"]["leases"])

                # Next dispatch adopts v2 branch and preserves v2 commit.
                ok, error, req = fix._prepare(
                    fix.config, state, task, agent_id="codex",
                    reason=worker_workspace.REASON_OWNED_IN_PROGRESS,
                    queue_event_id="evt-resume-v2",
                )
                self.assertTrue(ok, error)
                self.assertEqual(req.metadata["workspace_branch"], v2_branch)
                self.assertEqual(fix._git(workspace, "rev-parse", "HEAD"), v2_head)

                # Positive control: once task is done in real TaskStore, cleanup reclaims it.
                fix._seed_status(fix.config, dict(task, status="done"))
                changed = worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
                self.assertTrue(changed)
                self.assertFalse(workspace.exists())
                self.assertNotIn(task["id"], state["worker_worktrees"]["leases"])

    def test_lease_layers_occupancy_attribution_and_bidirectional_links(self) -> None:
        import typing

        # Minor item: Sequence must be imported for get_type_hints.
        hints = typing.get_type_hints(worker_workspace._classify_worktree_entries)
        self.assertIn("entries", hints)

        def mutate_lease(**updates):
            return lambda state: state["worker_worktrees"]["leases"][self.task_id].update(updates)

        def busy_active_run(state):
            state["worker_worktrees"]["leases"][self.task_id]["active_run_id"] = "busy"
            state["workers"]["busy"] = {
                "run_id": "busy",
                "status": "running",
                "child_pid": os.getpid(),
            }

        def reverse_linked_foreign_event(state):
            state["workers"]["run-0"] = self._worker(status="completed")
            state["queue"]["events"]["evt-foreign-rev"] = {
                "status": "started",
                "run_id": "run-0",
                "child_pid": os.getpid(),
                "intent": {"task_id": "OTHER"},
            }

        cases = {
            "snapshot_metadata_occupied_all": mutate_lease(
                request_snapshot={"metadata": {"active": True, "released": False, "status": "running"}}
            ),
            "snapshot_metadata_active": mutate_lease(
                request_snapshot={"metadata": {"active": True}}
            ),
            "snapshot_metadata_unreleased": mutate_lease(
                request_snapshot={"metadata": {"released": False}}
            ),
            "snapshot_metadata_running": mutate_lease(
                request_snapshot={"metadata": {"status": "running"}}
            ),
            "lease_task_owner_mismatch": mutate_lease(
                task={"id": self.task_id, "owner": "Codex"}
            ),
            "lease_workspace_branch_mismatch": mutate_lease(
                workspace_branch="task/OTHER"
            ),
            "lease_workspace_path_mismatch": lambda state: state["worker_worktrees"]["leases"][
                self.task_id
            ].update(workspace_path=str(self.root / "other")),
            "lease_target_agent_mismatch": mutate_lease(
                target_agent="Codex"
            ),
            "lease_active_run_id_busy_worker_child_pid": busy_active_run,
            "reverse_link_foreign_event_same_run_id_live_child_pid": reverse_linked_foreign_event,
        }
        for requeue in (False, True):
            for name, corrupt in cases.items():
                with self.subTest(name=name, requeue=requeue):
                    launches, before, _ = self._planned_exit_resume(corrupt, requeue=requeue)
                    self.assertEqual(launches, [], (name, requeue))
                    self.assertEqual(self._full_snapshot(), before)
            with self.subTest(name="positive_control", requeue=requeue):
                launches, _, _ = self._planned_exit_resume(requeue=requeue)
                self.assertEqual(launches, [1], requeue)

    def test_cleanup_done_protects_hidden_index_ops_conflicts_and_late_mutation(self) -> None:
        import test_supervisor as integration

        def make_done_fixture(tmp_dir: Path):
            fix = integration.LostLeaseWorkspaceRecoveryTests()
            fix.setUp()
            self.addCleanup(fix.doCleanups)
            _repo, task, state, workspace = fix._started_workspace(tmp_dir)
            fix.config["worker_worktree_cleanup"] = {
                "enabled": True,
                "cleanup_inactive_leases": True,
                "archive_dirty_worktrees": True,
                "force_remove_archived_dirty": True,
                "archive_root": str(tmp_dir / "disposal-archive"),
            }
            done_task = dict(task, status="done")
            fix._seed_status(fix.config, done_task)
            return fix, done_task, state, workspace

        for flag in ("--assume-unchanged", "--skip-worktree"):
            with self.subTest(hidden_flag=flag), tempfile.TemporaryDirectory(prefix="cleanup-done-hide-") as d:
                fix, task, state, workspace = make_done_fixture(Path(d))
                sup_file = workspace / ".orchestrator/supervisor.py"
                orig = sup_file.read_bytes()
                fix._git(workspace, "update-index", flag, ".orchestrator/supervisor.py")
                sup_file.write_bytes(orig + b"# hidden done edit\n")
                (workspace / "visible.txt").write_text("visible\n", encoding="utf-8")
                worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
                last_run = state["worker_worktree_cleanup"]["last_run"]
                self.assertEqual(last_run["removed"], 0, last_run)
                self.assertEqual(last_run["archived"], 0, last_run)
                self.assertTrue(workspace.exists())
                self.assertIn(task["id"], state["worker_worktrees"]["leases"])
                self.assertEqual(sup_file.read_bytes(), orig + b"# hidden done edit\n")

        with self.subTest("nonempty_index_lock"), tempfile.TemporaryDirectory(prefix="cleanup-done-lock-") as d:
            fix, task, state, workspace = make_done_fixture(Path(d))
            (workspace / "visible.txt").write_text("visible\n", encoding="utf-8")
            gitdir = Path(fix._git(workspace, "rev-parse", "--absolute-git-dir"))
            (gitdir / "index.lock").write_bytes(b"live-lock")
            worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
            last_run = state["worker_worktree_cleanup"]["last_run"]
            self.assertEqual(last_run["removed"], 0, last_run)
            self.assertEqual(last_run["archived"], 0, last_run)
            self.assertTrue(workspace.exists())

        with self.subTest("merge_head"), tempfile.TemporaryDirectory(prefix="cleanup-done-merge-") as d:
            fix, task, state, workspace = make_done_fixture(Path(d))
            (workspace / "visible.txt").write_text("visible\n", encoding="utf-8")
            gitdir = Path(fix._git(workspace, "rev-parse", "--absolute-git-dir"))
            head = fix._git(workspace, "rev-parse", "HEAD")
            (gitdir / "MERGE_HEAD").write_text(head + "\n", encoding="utf-8")
            worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
            last_run = state["worker_worktree_cleanup"]["last_run"]
            self.assertEqual(last_run["removed"], 0, last_run)
            self.assertEqual(last_run["archived"], 0, last_run)
            self.assertTrue(workspace.exists())

        with self.subTest("unmerged_index"), tempfile.TemporaryDirectory(prefix="cleanup-done-unmerged-") as d:
            fix, task, state, workspace = make_done_fixture(Path(d))
            (workspace / "visible.txt").write_text("visible\n", encoding="utf-8")
            blob = subprocess.run(
                ["git", "-C", str(workspace), "hash-object", "-w", "--stdin"],
                input="conflicted\n", text=True, capture_output=True, check=True,
            ).stdout.strip()
            subprocess.run(
                ["git", "-C", str(workspace), "update-index", "--index-info"],
                input=f"100644 {blob} 2\tconflict.txt\n100644 {blob} 3\tconflict.txt\n",
                text=True, capture_output=True, check=True,
            )
            worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
            last_run = state["worker_worktree_cleanup"]["last_run"]
            self.assertEqual(last_run["removed"], 0, last_run)
            self.assertEqual(last_run["archived"], 0, last_run)
            self.assertTrue(workspace.exists())

        with self.subTest("late_edit_after_archive"), tempfile.TemporaryDirectory(prefix="cleanup-done-late-") as d:
            fix, task, state, workspace = make_done_fixture(Path(d))
            (workspace / "visible.txt").write_text("before\n", encoding="utf-8")
            real_archive = worker_workspace._archive_dirty_worktree

            def archive_then_edit(*args, **kwargs):
                res = real_archive(*args, **kwargs)
                (workspace / "visible.txt").write_text("after\n", encoding="utf-8")
                return res

            with mock.patch.object(worker_workspace, "_archive_dirty_worktree", side_effect=archive_then_edit):
                worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
            last_run = state["worker_worktree_cleanup"]["last_run"]
            self.assertEqual(last_run["removed"], 0, last_run)
            self.assertTrue(workspace.exists())
            self.assertEqual((workspace / "visible.txt").read_text(encoding="utf-8"), "after\n")

        with self.subTest("open_writer_after_archive"), tempfile.TemporaryDirectory(prefix="cleanup-done-writer-") as d:
            fix, task, state, workspace = make_done_fixture(Path(d))
            target = workspace / "visible.txt"
            target.write_text("before\n", encoding="utf-8")
            real_archive = worker_workspace._archive_dirty_worktree
            holder_box: list[subprocess.Popen] = []

            def archive_then_open(*args, **kwargs):
                res = real_archive(*args, **kwargs)
                proc = subprocess.Popen(
                    [sys.executable, "-c", "import sys; f=open(sys.argv[1],'r+b'); print('r',flush=True); sys.stdin.read()", str(target)],
                    cwd=str(Path(d)), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                )
                holder_box.append(proc)
                self.assertEqual(proc.stdout.readline().strip(), "r")
                return res

            try:
                with mock.patch.object(worker_workspace, "_archive_dirty_worktree", side_effect=archive_then_open):
                    worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
                last_run = state["worker_worktree_cleanup"]["last_run"]
                self.assertEqual(last_run["removed"], 0, last_run)
                self.assertTrue(workspace.exists())
            finally:
                for proc in holder_box:
                    proc.communicate(timeout=5)

        with self.subTest("ordinary_done_cleanup_control"), tempfile.TemporaryDirectory(prefix="cleanup-done-ok-") as d:
            fix, task, state, workspace = make_done_fixture(Path(d))
            (workspace / "visible.txt").write_text("done wip\n", encoding="utf-8")
            changed = worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
            self.assertTrue(changed)
            last_run = state["worker_worktree_cleanup"]["last_run"]
            self.assertEqual(last_run["archived"], 1, last_run)
            self.assertEqual(last_run["removed"], 1, last_run)
            self.assertFalse(workspace.exists())
            self.assertNotIn(task["id"], state["worker_worktrees"]["leases"])

    def test_unproven_owner_absent_or_malformed_leases_never_repairs_split(self) -> None:
        with self.subTest("lease_absent"):
            config, task, state = self._exited_fixture()
            self._only_index_behind()
            state["worker_worktrees"]["leases"].pop(self.task_id)
            before = self._full_snapshot()
            launches, record = self._run_process_queue(
                config, {**task, "artifacts": ["docs/evidence/"]}, "Claude2", state=state,
            )
            self.assertEqual(launches, [], record)
            self.assertEqual(self._full_snapshot(), before)
            self.assertFalse(list(self.root.rglob("manifest.json")))

        with self.subTest("leases_is_list"):
            config, task, state = self._exited_fixture()
            self._only_index_behind()
            state["worker_worktrees"]["leases"] = []
            before = self._full_snapshot()
            launches, record = self._run_process_queue(
                config, {**task, "artifacts": ["docs/evidence/"]}, "Claude2", state=state,
            )
            self.assertEqual(launches, [], record)
            self.assertEqual(self._full_snapshot(), before)
            self.assertIsInstance(state["worker_worktrees"]["leases"], list)
            self.assertFalse(list(self.root.rglob("manifest.json")))

        with self.subTest("valid_lease_control"):
            config, task, state = self._exited_fixture()
            self._only_index_behind()
            self._assert_no_launch_untouched(config, {**task, "artifacts": ["docs/evidence/"]}, state)

    def test_pre_write_guard_rechecks_binding_head_and_new_dirt_after_materialization(self) -> None:
        def make_clean():
            def corrupt(state):
                (self.worktree / "docs" / "evidence" / "new.json").unlink()
                (self.worktree / "docs" / "evidence" / "raw.bin").unlink()
                (self.worktree / "scoped_service.py").write_text(
                    self._git(self.worktree, "show", "HEAD:scoped_service.py") + "\n",
                    encoding="utf-8",
                )
                self._git(self.worktree, "add", "scoped_service.py")
            return corrupt

        real_mat = worker_workspace.materialize_worker_context_files

        def with_mat(action):
            def wrapped(*args, **kwargs):
                res = real_mat(*args, **kwargs)
                action()
                return res
            return wrapped

        def commit_head():
            (self.worktree / "late.txt").write_text("late\n", encoding="utf-8")
            self._git(self.worktree, "add", "late.txt")
            self._git(self.worktree, "commit", "-qm", "late commit")

        for name, action in (
            ("switch_branch", lambda: self._git(self.worktree, "switch", "-qc", "task/UNRELATED")),
            ("edit_unrelated", lambda: (self.worktree / "unrelated.py").write_text("late dirt\n", encoding="utf-8")),
            ("advance_head", commit_head),
        ):
            with self.subTest(name=name), mock.patch.object(
                worker_workspace, "materialize_worker_context_files", side_effect=with_mat(action)
            ):
                launches, _, _ = self._planned_exit_resume(make_clean())
                self.assertEqual(launches, [], name)

        with self.subTest("positive_control"):
            launches, _, _ = self._planned_exit_resume(make_clean())
            self.assertEqual(launches, [1])

    def test_linked_lease_occupancy_cross_layer_run_evidence_and_future_release_refuse(self) -> None:
        def sibling_linked_lease(state):
            state["worker_worktrees"]["leases"]["OTHER"] = {
                "task_id": "OTHER",
                "path": str(self.root / "sibling-other"),
                "last_queue_event_id": "evt-0",
                "active": True,
                "child_pid": os.getpid(),
            }

        def pending_intent_meta_busy(state):
            state["queue"]["events"]["evt-busy"] = {
                "status": "pending",
                "intent": {
                    "task_id": self.task_id,
                    "task_generation": 1,
                    "target_agent": "Claude2",
                    "reason": worker_workspace.REASON_OWNED_IN_PROGRESS,
                    "metadata": {
                        "lease_owner": "busy",
                        "lease_expires_at": "2099-01-01T00:00:00Z",
                    },
                },
            }

        def prior_snapshot_meta(fields):
            def corrupt(state):
                state["queue"]["events"]["evt-0"]["request_snapshot"] = {
                    "metadata": dict(fields)
                }
            return corrupt

        def future_release(state):
            state["queue"]["events"]["evt-0"]["lease_released_at"] = "2099-12-29T00:00:00Z"

        cases = {
            "sibling_lease_linked_to_evt0_active_child_pid": sibling_linked_lease,
            "pending_intent_metadata_lease_owner_unexpired": pending_intent_meta_busy,
            "prior_snapshot_metadata_conflicting_run_id": prior_snapshot_meta({"run_id": "other"}),
            "prior_snapshot_metadata_conflicting_lease_owner": prior_snapshot_meta({"lease_owner": "other"}),
            "prior_snapshot_metadata_released_false": prior_snapshot_meta({"released": False}),
            "prior_snapshot_metadata_status_running": prior_snapshot_meta({"status": "running"}),
            "future_lease_released_at": future_release,
        }
        for requeue in (False, True):
            for name, corrupt in cases.items():
                with self.subTest(name=name, requeue=requeue):
                    launches, before, _ = self._planned_exit_resume(corrupt, requeue=requeue)
                    self.assertEqual(launches, [], (name, requeue))
                    self.assertEqual(self._full_snapshot(), before)
            with self.subTest(name="positive_control", requeue=requeue):
                launches, _, _ = self._planned_exit_resume(requeue=requeue)
                self.assertEqual(launches, [1], requeue)

    def test_change_to_an_already_read_file_is_never_leased(self) -> None:
        earlier = lambda: self.worktree / "docs" / "evidence" / "new.json"
        held: list = []

        def hold_writer():
            handle = earlier().open("r+b")
            held.append(handle)
            self.addCleanup(handle.close)

        def lock():
            gitdir = Path(self._git(self.worktree, "rev-parse", "--absolute-git-dir"))
            (gitdir / "index.lock").write_bytes(b"x")

        for name, action in {
            "edit": lambda: earlier().write_text("late\n"),
            "out of scope": lambda: (self.worktree / "unrelated.txt").write_text("late\n"),
            "writer": hold_writer,
            "index lock": lock,
        }.items():
            real, real_snapshot = worker_workspace._bounded_file_digest, worker_workspace._owner_wip_snapshot
            snapshots, fired = [], []

            def snapshot(*args):
                snapshots.append(1)
                return real_snapshot(*args)

            def digest(path, limit, action=action):
                if len(snapshots) == 3 and path == self.worktree / "scoped_service.py" and not fired:
                    fired.append(1)
                    action()
                return real(path, limit)

            with self.subTest(name), \
                    mock.patch.object(worker_workspace, "_owner_wip_snapshot", snapshot), \
                    mock.patch.object(worker_workspace, "_bounded_file_digest", digest):
                launches, _, _ = self._planned_exit_resume()
                self.assertTrue(fired)
                self.assertEqual(launches, [])

    def test_duplicate_wake_does_not_hold_the_lease(self) -> None:
        def wake(run="run-0", worker=None):
            def corrupt(state):
                events = state["queue"]["events"]
                events["evt-dupe"] = {
                    "status": "completed", "skip_reason": "task_already_active",
                    "active_run_id": run, "processed_at": "2026-12-29T00:00:00Z",
                    "intent": dict(events["evt-0"]["intent"]),
                }
                if worker:
                    state["workers"]["run-0"] = self._worker(**worker)
            return corrupt

        for name, corrupt, expected in (
            ("holder record removed", wake(), [1]),
            ("holder retained", wake(worker={"status": "completed"}), [1]),
            ("holder alive", wake(worker={"status": "running"}), []),
            ("holder unknown", wake(run="run-unknown"), []),
        ):
            with self.subTest(name):
                launches, _, _ = self._planned_exit_resume(corrupt)
                self.assertEqual(launches, expected)

    def test_duplicate_wakes_cannot_vouch_for_each_other(self) -> None:
        def wakes(*names, worker=None):
            def corrupt(state):
                events = state["queue"]["events"]
                for name in names:
                    events[name] = {
                        "status": "completed", "skip_reason": "task_already_active",
                        "active_run_id": "run-unknown", "processed_at": "2026-12-29T00:00:00Z",
                        "intent": dict(events["evt-0"]["intent"]),
                    }
                if worker:
                    state["workers"]["run-unknown"] = self._worker(
                        run="run-unknown", status="completed", **worker,
                    )
            return corrupt

        for name, corrupt in {
            "two skips": wakes("evt-a", "evt-b"),
            "holder of another task": wakes("evt-a", worker={"task_id": "TASK-OTHER", "event": "evt-x"}),
        }.items():
            for requeue in (False, True):
                with self.subTest(name, requeue=requeue):
                    launches, _, _ = self._planned_exit_resume(corrupt, requeue=requeue)
                    self.assertEqual(launches, [])

    def test_lease_changed_during_handover_is_not_overwritten(self) -> None:
        changes = {
            "branch": {"branch": "task/OTHER"},
            "agent": {"last_target_agent": "Codex"},
            "owner": {"owner": "Codex"},
            "delivery": {"last_queue_event_id": "evt-other"},
        }
        real = worker_workspace.materialize_worker_context_files
        for name, change in changes.items():
            for requeue in (False, True):
                changed: list = []

                def materialize(*args, change=change, changed=changed):
                    result = real(*args)
                    if holder:
                        lease = holder[0]["worker_worktrees"]["leases"][self.task_id]
                        lease.update(change)
                        changed.append(dict(lease))
                    return result

                holder: list = []
                with self.subTest(name, requeue=requeue), mock.patch.object(
                    worker_workspace, "materialize_worker_context_files", materialize,
                ):
                    # Armed only for process_queue, after the reservation.
                    launches, _, state = self._planned_exit_resume(
                        holder.append, requeue=requeue, lease_kept=False,
                    )
                    self.assertTrue(changed)
                    self.assertEqual(launches, [])
                    self.assertEqual(
                        state["worker_worktrees"]["leases"][self.task_id], changed[-1],
                    )

    def test_activity_appearing_during_any_checkout_look_is_not_leased(self) -> None:
        real = worker_workspace._check_checkout_clean_state

        def worker(state):
            state["workers"]["run-9"] = self._worker("run-9", status="running")

        def delivery(state):
            state["queue"]["events"]["evt-9"] = {
                "status": "started", "intent": {"task_id": self.task_id},
            }

        def other_lease(state):
            leases = state["worker_worktrees"]["leases"]
            leases["OTHER"] = {"task_id": "OTHER", "path": leases[self.task_id]["path"]}

        for change in (worker, delivery, other_lease):
            call, reached = 0, True
            while reached:
                call += 1
                holder: list = []
                calls: list = []
                changed: list = []

                def check(path, change=change, call=call, holder=holder,
                          calls=calls, changed=changed, **kwargs):
                    if holder:
                        calls.append(1)
                        if len(calls) == call:
                            change(holder[0])
                            changed.append(dict(
                                holder[0]["worker_worktrees"]["leases"][self.task_id],
                            ))
                    return real(path, **kwargs)

                with mock.patch.object(worker_workspace, "_check_checkout_clean_state", check):
                    launches, _, state = self._planned_exit_resume(holder.append, lease_kept=False)
                reached = bool(changed)
                with self.subTest(change.__name__, call=call):
                    if reached:
                        self.assertEqual(launches, [])
                        self.assertEqual(
                            state["worker_worktrees"]["leases"][self.task_id], changed[0],
                        )
                        self.assertIn("evt-0", state["queue"]["events"])
                    else:
                        self.assertGreater(call, 2)

    def test_contradicting_run_identity_and_null_records_refuse(self) -> None:
        def lease(**fields):
            return lambda state: state["worker_worktrees"]["leases"][self.task_id].update(fields)

        def retried(**worker):
            def corrupt(state):
                state["queue"]["events"]["evt-0"].update(status="queued", lease_released_at=None)
                state["workers"]["run-0"] = self._worker(status="retry_queued", pid=None, **worker)
            return corrupt

        for name, corrupt in {
            "lease active run": lease(active_run_id="still-running"),
            "lease unreleased owner": lease(lease_owner="other", lease_acquired_at="2026-12-29T00:00:00Z"),
            "lease future release": lease(lease_released_at="2099-01-01T00:00:00Z"),
            "worker snapshot run": retried(request_snapshot={"metadata": {"run_id": "other"}}),
            "worker active run": retried(active_run_id="other"),
        }.items():
            with self.subTest(name):
                before_after: list = []

                def apply(state, corrupt=corrupt):
                    corrupt(state)
                    before_after.append(self._full_snapshot())

                launches, _, _ = self._planned_exit_resume(apply)
                self.assertEqual(launches, [])
                self.assertEqual(self._full_snapshot(), before_after[0])
        for runtime in (None, {"leases": None}):
            with self.subTest(null=runtime):
                self.doCleanups()
                self.setUp()
                config, task, state = self._exited_fixture()
                state["worker_worktrees"] = runtime
                before = self._full_snapshot()
                (ok, error), _ = self._prepare(config, task, "Claude2", state=state)
                self.assertFalse(ok, error)
                self.assertEqual(state["worker_worktrees"], runtime)
                self.assertEqual(self._full_snapshot(), before)
                self.assertEqual(
                    worker_workspace._conflicting_lease_refusal(state, task_id=self.task_id), "lease",
                )
                self.assertFalse(worker_workspace.cleanup_inactive_worker_worktrees(config, state))

    def test_unreadable_or_foreign_identity_never_redispatches(self) -> None:
        def wake(**worker):
            def corrupt(state):
                events = state["queue"]["events"]
                events["evt-dupe"] = {
                    "status": "completed", "skip_reason": "task_already_active",
                    "active_run_id": "run-2", "processed_at": "2026-12-29T00:00:00Z",
                    "intent": dict(events["evt-0"]["intent"]),
                }
                state["workers"]["run-2"] = self._worker(
                    **{"run": "run-2", "event": "evt-2", "status": "completed", **worker},
                )
            return corrupt

        def retried(**fields):
            def corrupt(state):
                state["queue"]["events"]["evt-0"].update(status="queued", lease_released_at=None)
                state["workers"]["run-0"] = self._worker(status="retry_queued", pid=None, **fields)
            return corrupt

        def lease(state):
            state["worker_worktrees"]["leases"][self.task_id].update(
                active_run_id="run-a", lease_owner="run-b",
                lease_released_at="2026-12-29T00:00:00Z",
            )

        def event_owner(state):
            state["queue"]["events"]["evt-0"]["intent"]["owner"] = "Codex"

        def worker_owner(state):
            state["workers"]["run-0"] = self._worker(owner="Codex")

        for name, corrupt, expected in (
            ("duplicate holder", wake(), [1]),
            ("holder record names another run", wake(run="run-3", event="evt-3"), []),
            ("holder record of another owner", wake(owner="Codex"), []),
            ("unreadable run name", retried(request_snapshot={"metadata": {"run_id": 123}}), []),
            ("lease names two runs", lease, []),
            ("delivery names another owner", event_owner, []),
            ("worker names another owner", worker_owner, []),
        ):
            with self.subTest(name):
                after: list = []

                def apply(state, corrupt=corrupt):
                    corrupt(state)
                    after.append(self._full_snapshot())

                launches, _, _ = self._planned_exit_resume(apply)
                self.assertEqual(launches, expected)
                self.assertEqual(self._full_snapshot(), after[0])

    def test_done_cleanup_keeps_tree_on_late_change_wrong_branch_or_lost_link(self) -> None:
        import test_supervisor as ts_mod

        def done_fixture(directory):
            fix = ts_mod.LostLeaseWorkspaceRecoveryTests()
            fix.setUp()
            self.addCleanup(fix.doCleanups)
            _repo, task, state, workspace = fix._started_workspace(directory)
            fix.config["worker_worktree_cleanup"] = {
                "enabled": True, "cleanup_inactive_leases": True,
                "archive_dirty_worktrees": True, "force_remove_archived_dirty": True,
                "archive_root": str(directory / "disposal-archive"),
            }
            fix._seed_status(fix.config, dict(task, status="done"))
            (workspace / "a.txt").write_text("a\n")
            (workspace / "b.txt").write_text("b\n")
            return fix, state, workspace

        def run(name, mutate=None, during_compare=None, after_archive=None):
            with self.subTest(name), tempfile.TemporaryDirectory(prefix="cleanup-r20-") as d:
                fix, state, workspace = done_fixture(Path(d))
                if mutate:
                    mutate(fix, state, workspace)
                real_digest = worker_workspace._bounded_file_digest
                real_compare = worker_workspace._disposal_archive_matches
                real_archive = worker_workspace._archive_dirty_worktree
                comparing: list = []

                def digest(path, limit):
                    if comparing and during_compare and path == workspace / "b.txt":
                        during_compare(fix, workspace)
                    return real_digest(path, limit)

                def compare(*args, **kwargs):
                    comparing.append(1)
                    return real_compare(*args, **kwargs)

                def archive(*args, **kwargs):
                    result = real_archive(*args, **kwargs)
                    if after_archive:
                        after_archive(args[0])
                    return result

                with mock.patch.object(worker_workspace, "_bounded_file_digest", digest), \
                        mock.patch.object(worker_workspace, "_disposal_archive_matches", compare), \
                        mock.patch.object(worker_workspace, "_archive_dirty_worktree", archive):
                    worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
                removed = state["worker_worktree_cleanup"]["last_run"]["removed"]
                control = not (mutate or during_compare or after_archive)
                self.assertEqual(removed, 1 if control else 0)
                self.assertEqual(workspace.exists(), not control)

        def hold(fix, workspace):
            handle = (workspace / "a.txt").open("r+b")
            self.addCleanup(handle.close)

        def lock(fix, workspace):
            gitdir = Path(fix._git(workspace, "rev-parse", "--absolute-git-dir"))
            (gitdir / "index.lock").write_bytes(b"x")

        run("control")
        run("edit earlier file", during_compare=lambda _f, w: (w / "a.txt").write_text("late\n"))
        run("writer on earlier file", during_compare=hold)
        run("index lock", during_compare=lock)
        run("other branch", mutate=lambda f, s, w: f._git(w, "switch", "-qc", "task/OTHER"))
        run("lease names another branch", mutate=lambda f, s, w: next(
            iter(s["worker_worktrees"]["leases"].values())).update(branch="task/OTHER"))

        git = self._git
        run("switched after archive",
            after_archive=lambda a: git(a, "switch", "-qc", "task/OTHER"))
        run("detached after archive",
            after_archive=lambda a: git(a, "switch", "-q", "--detach"))

        for name, force in (("forced", True), ("clean", False)):
            with self.subTest("late branch switch", tree=name), \
                    tempfile.TemporaryDirectory(prefix="cleanup-r22-") as d:
                fix, state, workspace = done_fixture(Path(d))
                if not force:
                    (workspace / "a.txt").unlink()
                    (workspace / "b.txt").unlink()
                real_check = worker_workspace._check_checkout_clean_state
                checks: list[int] = []

                def check(path, check_workspace=workspace, **kwargs):
                    real_check(path, **kwargs)
                    checks.append(1)
                    if len(checks) == 2:
                        fix._git(check_workspace, "switch", "-qc", "task/OTHER")

                with mock.patch.object(worker_workspace, "_check_checkout_clean_state", check):
                    worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
                self.assertEqual(state["worker_worktree_cleanup"]["last_run"]["removed"], 0)
                self.assertTrue(workspace.exists())

        # After the last slow check of either removal path: a new writer,
        # lease or git operation must still keep the tree.
        def add_worker(fix, state, workspace):
            state.setdefault("workers", {})["run-late"] = {
                "run_id": "run-late", "status": "running", "workspace_path": str(workspace),
                "task_id": "TASK-OTHER",
            }

        def add_lease(fix, state, workspace):
            state["worker_worktrees"]["leases"]["TASK-OTHER"] = {
                "task_id": "TASK-OTHER", "path": str(workspace), "status": "active",
            }

        late = {
            "running worker": add_worker,
            "other lease": add_lease,
            "index lock": lambda f, s, w: lock(f, w),
            "open writer": lambda f, s, w: hold(f, w),
        }
        for force, hooked in ((True, "_disposal_archive_matches"), (False, "_check_checkout_clean_state")):
            for name, action in late.items():
                with self.subTest("late", change=name, forced=force), \
                        tempfile.TemporaryDirectory(prefix="cleanup-r23-") as d:
                    fix, state, workspace = done_fixture(Path(d))
                    if not force:
                        (workspace / "a.txt").unlink()
                        (workspace / "b.txt").unlink()
                    target = workspace / "a.txt"
                    if name == "open writer" and not force:
                        target = next(p for p in workspace.iterdir() if p.is_file() and p.name != ".git")
                    real = getattr(worker_workspace, hooked)
                    calls: list[int] = []

                    def hook(*args, **kwargs):
                        result = real(*args, **kwargs)
                        calls.append(1)
                        if len(calls) == (1 if force else 2):
                            if name == "open writer":
                                handle = target.open("r+b")
                                self.addCleanup(handle.close)
                            else:
                                action(fix, state, workspace)
                        return result

                    with mock.patch.object(worker_workspace, hooked, hook):
                        worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
                    self.assertTrue(calls)
                    self.assertEqual(state["worker_worktree_cleanup"]["last_run"]["removed"], 0)
                    self.assertTrue(workspace.exists())

        with self.subTest("staged patch lost after verification"), \
                tempfile.TemporaryDirectory(prefix="cleanup-r22-") as d:
            fix, state, workspace = done_fixture(Path(d))
            fix._git(workspace, "add", "a.txt")
            (workspace / "a.txt").write_text("unstaged\n")
            real_verify = worker_workspace._verify_archive_payloads

            def verify(archive_dir, manifest):
                result = real_verify(archive_dir, manifest)
                (archive_dir / "diff-staged.patch").unlink(missing_ok=True)
                return result

            with mock.patch.object(worker_workspace, "_verify_archive_payloads", verify):
                worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
            self.assertEqual(state["worker_worktree_cleanup"]["last_run"]["removed"], 0)
            self.assertEqual(fix._git(workspace, "show", ":a.txt"), "a")

        def with_link(fix, state, workspace):
            os.symlink("a.txt", workspace / "link")

        with self.subTest("archived link lost"), tempfile.TemporaryDirectory(prefix="cleanup-r20-") as d:
            fix, state, workspace = done_fixture(Path(d))
            with_link(fix, state, workspace)
            real_archive = worker_workspace._archive_dirty_worktree

            def drop_link(*args, **kwargs):
                result = real_archive(*args, **kwargs)
                (result / "files" / "link").unlink()
                return result

            with mock.patch.object(worker_workspace, "_archive_dirty_worktree", drop_link):
                worker_workspace.cleanup_inactive_worker_worktrees(fix.config, state)
            self.assertEqual(state["worker_worktree_cleanup"]["last_run"]["removed"], 0)
            self.assertTrue((workspace / "link").is_symlink())

    def test_currentbase_keeps_ignored_file_and_rechecks_on_retry(self) -> None:
        def recover(existing=None):
            return worker_workspace.recover_currentbase_worktree(
                self.repo, self.worktree, task_id=self.task_id, base_sha=self.current_dev_sha,
                declared_paths=self.declared_paths, source_branch=self.source_branch,
                owner=self.owner, task_generation=self.task_generation, lease=self.lease,
                publish_provenance=self.publish_provenance, existing_provenance=existing,
            )

        added = self._git(
            self.repo, "diff", "--name-only", "--diff-filter=A",
            f"{self.source_branch}...{self.current_dev_sha}",
        ).splitlines()
        self.assertTrue(added)
        local = self.worktree / added[0]
        exclude = Path(self._git(self.worktree, "rev-parse", "--git-path", "info/exclude"))
        exclude = exclude if exclude.is_absolute() else self.worktree / exclude
        exclude.parent.mkdir(parents=True, exist_ok=True)
        original = exclude.read_bytes() if exclude.exists() else b""
        exclude.write_bytes(original + f"\n{added[0]}\n".encode())
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text("local draft\n")
        ok, status, _ = recover()
        self.assertFalse(ok, status)
        self.assertEqual(local.read_text(), "local draft\n")
        local.unlink()
        exclude.write_bytes(original)

        ok, status, prov = recover()
        self.assertTrue(ok, status)
        self.assertEqual(recover(prov)[:2], (True, "already_recovered"))
        with (self.worktree / "scoped_service.py").open("r+b"):
            self.assertFalse(recover(prov)[0])
        (self.worktree / "outside.txt").write_text("late\n")
        self.assertFalse(recover(prov)[0])

    def test_currentbase_lease_must_bind_this_idle_checkout(self) -> None:
        def recover(lease, existing=None, **overrides):
            return worker_workspace.recover_currentbase_worktree(
                self.repo, self.worktree, **{
                    "task_id": self.task_id, "base_sha": self.current_dev_sha,
                    "declared_paths": self.declared_paths, "source_branch": self.source_branch,
                    "owner": self.owner, "task_generation": self.task_generation,
                    "lease": lease, "publish_provenance": self.publish_provenance,
                    "existing_provenance": existing, **overrides,
                },
            )

        bad = {
            "branch": {"branch": "task/OTHER"},
            "path": {"path": str(self.root / "elsewhere")},
            "owner conflicts": {"owner": "Codex", "agent": self.owner},
            "active": {"active": True, "lease_owner": "run-9"},
            "nested owner": {"metadata": {"owner": "Codex"}},
        }
        for name, fields in bad.items():
            with self.subTest("initial", case=name):
                self.assertFalse(recover({**self.lease, **fields})[0])
        with self.subTest("changed during publication"):
            lease = dict(self.lease)
            ok, status, _ = recover(
                lease, publish_provenance=lambda _p: lease.update(branch="task/OTHER") or True,
            )
            self.assertFalse(ok, status)
        with self.subTest("another task's branch"):
            self._git(self.worktree, "switch", "-qc", "task/OTHER")
            self.assertFalse(recover(self.lease, source_branch="task/OTHER")[0])
            self._git(self.worktree, "switch", "-q", self.source_branch)
        self.assertFalse(self._git(self.repo, "for-each-ref", "refs/heads/*-v2"))

        good = {**self.lease, "branch": self.source_branch, "path": str(self.worktree)}
        ok, status, prov = recover(good)
        self.assertTrue(ok, status)
        self.assertEqual(recover(good, prov)[:2], (True, "already_recovered"))
        for name, fields in bad.items():
            with self.subTest("retry", case=name):
                self.assertFalse(recover({**good, **fields}, prov)[0])

    def test_recover_currentbase_refuses_open_writer_git_op_hidden_edit_and_callback_dirt(self) -> None:
        target = self.worktree / "scoped_service.py"

        with self.subTest("open_writer"):
            published = []
            with subprocess.Popen(
                [sys.executable, "-c", "import sys; f=open(sys.argv[1],'r+b'); print('r',flush=True); sys.stdin.read()", str(target)],
                cwd=str(self.root), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            ) as holder:
                try:
                    self.assertEqual(holder.stdout.readline().strip(), "r")
                    ok, status, _ = worker_workspace.recover_currentbase_worktree(
                        self.repo, self.worktree, task_id=self.task_id, base_sha=self.current_dev_sha,
                        declared_paths=self.declared_paths, source_branch=self.source_branch,
                        owner=self.owner, task_generation=self.task_generation, lease=self.lease,
                        publish_provenance=lambda prov: (published.append(prov) or True),
                    )
                finally:
                    holder.communicate(timeout=5)
            self.assertFalse(ok)
            self.assertEqual(published, [])
            self.assertEqual(self._git(self.worktree, "symbolic-ref", "--short", "HEAD"), self.source_branch)

        with self.subTest("merge_head"):
            published = []
            merge_head = self._gitdir() / "MERGE_HEAD"
            merge_head.write_text(self.current_dev_sha + "\n", encoding="utf-8")
            try:
                ok, status, _ = worker_workspace.recover_currentbase_worktree(
                    self.repo, self.worktree, task_id=self.task_id, base_sha=self.current_dev_sha,
                    declared_paths=self.declared_paths, source_branch=self.source_branch,
                    owner=self.owner, task_generation=self.task_generation, lease=self.lease,
                    publish_provenance=lambda prov: (published.append(prov) or True),
                )
            finally:
                merge_head.unlink()
            self.assertFalse(ok)
            self.assertEqual(published, [])
            self.assertEqual(self._git(self.worktree, "symbolic-ref", "--short", "HEAD"), self.source_branch)

        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(hidden=flag):
                published = []
                orig = target.read_bytes()
                self._git(self.worktree, "update-index", f"--{flag}", "scoped_service.py")
                target.write_bytes(orig + b"# hidden\n")
                try:
                    ok, status, _ = worker_workspace.recover_currentbase_worktree(
                        self.repo, self.worktree, task_id=self.task_id, base_sha=self.current_dev_sha,
                        declared_paths=self.declared_paths, source_branch=self.source_branch,
                        owner=self.owner, task_generation=self.task_generation, lease=self.lease,
                        publish_provenance=lambda prov: (published.append(prov) or True),
                    )
                finally:
                    self._git(self.worktree, "update-index", f"--no-{flag}", "scoped_service.py")
                    target.write_bytes(orig)
                self.assertFalse(ok)
                self.assertEqual(published, [])
                self.assertEqual(self._git(self.worktree, "symbolic-ref", "--short", "HEAD"), self.source_branch)

        with self.subTest("callback_adds_outside_txt"):
            outside = self.worktree / "outside.txt"
            ok, status, _ = worker_workspace.recover_currentbase_worktree(
                self.repo, self.worktree, task_id=self.task_id, base_sha=self.current_dev_sha,
                declared_paths=self.declared_paths, source_branch=self.source_branch,
                owner=self.owner, task_generation=self.task_generation, lease=self.lease,
                publish_provenance=lambda _prov: (outside.write_text("late\n", encoding="utf-8") and False) or True,
            )
            self.assertFalse(ok)
            self.assertEqual(self._git(self.worktree, "symbolic-ref", "--short", "HEAD"), self.source_branch)
            self.assertFalse(self._git(self.repo, "for-each-ref", f"refs/heads/{self.source_branch}-v2"))
            outside.unlink()

        with self.subTest("positive_control"):
            ok, status, _ = worker_workspace.recover_currentbase_worktree(
                self.repo, self.worktree, task_id=self.task_id, base_sha=self.current_dev_sha,
                declared_paths=self.declared_paths, source_branch=self.source_branch,
                owner=self.owner, task_generation=self.task_generation, lease=self.lease,
                publish_provenance=self.publish_provenance,
            )
            self.assertTrue(ok, status)
            self.assertEqual(self._git(self.worktree, "symbolic-ref", "--short", "HEAD"), f"{self.source_branch}-v2")

class MergedTaskBranchTests(unittest.TestCase):
    def test_checked_out_branches_are_listed_by_plain_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()

            def git(*args: str, cwd: Path = repo) -> None:
                subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, check=True)

            git("init", "-q", "-b", "dev")
            git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
                "commit", "-qm", "base", "--allow-empty")
            git("branch", "task/PLAIN")
            git("worktree", "add", "-qb", "task/LINKED", str(Path(tmp) / "linked"))
            git("worktree", "add", "-qb", "task/AHEAD", str(Path(tmp) / "ahead"))
            git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
                "commit", "-qm", "ahead", "--allow-empty", cwd=Path(tmp) / "ahead")
            git("switch", "-qc", "task/CURRENT")
            self.assertEqual(
                worker_workspace._merged_task_branches(repo, "dev"),
                {"task/PLAIN", "task/LINKED", "task/CURRENT"},
            )


class OwnerWipResumeAutostashTests(unittest.TestCase):
    """Real-Git regression: WIP resume must never autostash or conflict-mark."""

    def _git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
        ).stdout

    def _repo(self, root: Path) -> tuple[Path, str]:
        repo = root / "wt"
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "task")
        self._git(repo, "config", "user.email", "t@example.invalid")
        self._git(repo, "config", "user.name", "t")
        self._git(repo, "config", "merge.autoStash", "true")
        (repo / "scoped_service.py").write_text("a\nb\nc\n")
        (repo / "other.py").write_text("x\n")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-qm", "base")
        self._git(repo, "checkout", "-qb", "base")
        (repo / "scoped_service.py").write_text("a\nBASE\nc\n")
        self._git(repo, "commit", "-qam", "base edit")
        sha = self._git(repo, "rev-parse", "HEAD").strip()
        self._git(repo, "checkout", "-q", "task")
        return repo, sha

    def test_overlapping_wip_not_autostashed_or_conflicted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, sha = self._repo(Path(tmp))
            (repo / "scoped_service.py").write_text("a\nOWNER\nc\n")
            (repo / "other.py").write_text("y\n")
            self._git(repo, "add", "other.py")
            ok, status = worker_workspace._resume_owner_wip_worktree(repo, sha)
            self.assertTrue(ok, status)
            self.assertEqual(status, "owner_wip_resumed")
            self.assertEqual((repo / "scoped_service.py").read_text(), "a\nOWNER\nc\n")
            self.assertEqual((repo / "other.py").read_text(), "y\n")
            self.assertEqual(self._git(repo, "stash", "list"), "")
            self.assertNotIn("U", "".join(
                e["status"] for e in worker_workspace._git_dirty_entries(repo)))

    def test_non_overlapping_wip_fast_forwards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, sha = self._repo(Path(tmp))
            (repo / "other.py").write_text("y\n")
            ok, status = worker_workspace._resume_owner_wip_worktree(repo, sha)
            self.assertTrue(ok)
            self.assertEqual(status, "owner_wip_resumed+ff")
            self.assertEqual(self._git(repo, "stash", "list"), "")



if __name__ == "__main__":
    unittest.main()


class WorkerTempDirTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile as _t

        self._tmp = _t.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "root"
        self.root.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {
            worker_workspace.WORKER_TEMP_ROOT_ENV: str(self.root),
        }))
        self.outside = Path(self._tmp.name) / "outside"
        self.outside.mkdir()
        (self.outside / "keep.txt").write_text("x")

    def test_create_and_remove_stay_inside_root(self) -> None:
        d = worker_workspace.create_worker_temp_dir("run-1", 4242, self.root)
        self.assertEqual(d.parent, self.root)
        (d / "f").write_text("x")
        self.assertFalse(worker_workspace.remove_worker_temp_dir(self.outside, self.root))
        self.assertTrue(worker_workspace.remove_worker_temp_dir(d, self.root))
        self.assertFalse(d.exists())
        self.assertTrue((self.outside / "keep.txt").exists())

    def test_prune_removes_dead_keeps_live(self) -> None:
        dead = worker_workspace.create_worker_temp_dir("a", 111, self.root)
        live = worker_workspace.create_worker_temp_dir("b", 222, self.root)
        (self.root / "not-a-worker").mkdir()
        removed = worker_workspace.prune_orphan_worker_temp(
            self.root, is_alive=lambda pid, _r: pid == 222
        )
        self.assertEqual(removed, [dead.name])
        self.assertTrue(live.exists())
        self.assertTrue((self.root / "not-a-worker").exists())

    def test_creation_never_adopts_a_sibling_or_symlink(self) -> None:
        live = worker_workspace.create_worker_temp_dir("live", 222)
        (self.root / "111-own").symlink_to(live)
        with self.assertRaises(FileExistsError):
            worker_workspace.create_worker_temp_dir("own", 111)
        with self.assertRaises(FileExistsError):
            worker_workspace.create_worker_temp_dir("live", 222)
        alias = self.outside / "alias"
        alias.symlink_to(self.root)
        with self.assertRaises(RuntimeError):
            worker_workspace.create_worker_temp_dir("own", 333, alias)
        self.assertFalse(worker_workspace.remove_worker_temp_dir(alias / live.name, alias))
        self.assertEqual(worker_workspace.prune_orphan_worker_temp(alias, is_alive=lambda *_: False), [])
        self.assertTrue(live.is_dir())

    def test_host_reclaims_a_reaped_process_without_a_liveness_stub(self) -> None:
        with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
            dead = worker_workspace.create_worker_temp_dir("exited", child.pid)
            self.assertEqual(child.wait(timeout=10), 0)
        self.assertEqual(worker_workspace.prune_orphan_worker_temp(), [dead.name])
        self.assertFalse(dead.exists())

    def test_readonly_or_unknown_mount_never_consults_private_pids(self) -> None:
        live = worker_workspace.create_worker_temp_dir("live", 222)
        alive = mock.Mock(return_value=False)
        with mock.patch.object(os, "statvfs") as mount:
            mount.return_value.f_flag = os.ST_RDONLY
            self.assertEqual(worker_workspace.prune_orphan_worker_temp(is_alive=alive), [])
            mount.side_effect = OSError("unavailable")
            self.assertEqual(worker_workspace.prune_orphan_worker_temp(is_alive=alive), [])
        alive.assert_not_called()
        self.assertTrue(live.is_dir())

    def test_prune_never_follows_symlink_out_of_root(self) -> None:
        link = self.root / "333-evil"
        link.symlink_to(self.outside)
        worker_workspace.prune_orphan_worker_temp(self.root, is_alive=lambda *_: False)
        self.assertFalse(os.path.lexists(link))
        self.assertTrue((self.outside / "keep.txt").exists())

    def test_prune_missing_root_is_noop(self) -> None:
        self.assertEqual(worker_workspace.prune_orphan_worker_temp(self.root / "nope"), [])

    def _prune_worktrees(self, **kwargs: object) -> tuple[Path, Path]:
        dead = worker_workspace.create_worker_temp_dir("a", 111, self.root)
        live = worker_workspace.create_worker_temp_dir("b", 222, self.root)
        with (
            mock.patch.object(worker_workspace, "worker_temp_root", return_value=self.root),
            mock.patch.object(
                worker_workspace,
                "_worker_runner_alive",
                side_effect=lambda pid, _r: pid == 222,
            ),
            mock.patch.object(
                worker_workspace, "_cleanup_registered_worker_worktrees", return_value=False
            ),
        ):
            worker_workspace.prune_orphan_worktrees({}, {}, **kwargs)
        return dead, live

    def test_worktree_prune_does_not_sweep_worker_temp_by_default(self) -> None:
        dead, live = self._prune_worktrees()
        self.assertTrue(dead.exists())
        self.assertTrue(live.exists())

    def test_host_maintenance_sweeps_orphan_and_keeps_active(self) -> None:
        dead, live = self._prune_worktrees(sweep_worker_temp=True)
        self.assertFalse(dead.exists())
        self.assertTrue(live.exists())

    def test_host_storage_caps_apply_only_when_the_host_config_opts_in(self) -> None:
        base = Path(self._tmp.name)
        old = time.time() - 30 * 86400

        def stale(path: Path) -> Path:
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_bytes(b"x" * 64)
            for item in (path, path.parent):
                os.utime(item, (old, old))
            return path

        extra = stale(self.root / "venv-pool" / "pyvenv.cfg")
        archive = stale(base / "archive" / "task-20261101T000000Z-1" / "status.txt")
        agy2_home = base / "agy2-home"
        conversation = stale(agy2_home / ".gemini" / "antigravity-cli" / "conversations" / "old.db")
        token = stale(agy2_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token")
        config = {
            "worker_worktree_cleanup": {
                "worker_temp_root": str(self.root),
                "archive_root": str(base / "archive"),
            },
            "providers": {
                "antigravity2": {
                    "delivery_mode": "antigravity",
                    "antigravity": {"config_home": str(agy2_home)},
                },
                "claude": {"delivery_mode": "claude"},
            },
        }
        with mock.patch.object(worker_workspace, "write_activity_log") as activity:
            self.assertEqual(worker_workspace.sweep_host_storage(config, {}), {})
            for path in (extra, archive, conversation):
                self.assertTrue(path.exists(), path)
            config["worker_worktree_cleanup"].update(
                archive_retention_days=14,
                worker_temp_idle_hours=72,
                antigravity_cli_retention_days=14,
            )
            state: dict = {}
            summary = worker_workspace.sweep_host_storage(config, state)
        self.assertEqual(
            worker_workspace.antigravity_cli_roots(config),
            [agy2_home / ".gemini" / "antigravity-cli"],
        )
        self.assertFalse(extra.parent.exists())
        self.assertFalse(archive.parent.exists())
        self.assertFalse(conversation.exists())
        self.assertTrue(token.exists())
        self.assertEqual(summary["archives_removed"], 1)
        self.assertEqual(summary["worker_temp_removed"], ["venv-pool"])
        self.assertEqual(summary["antigravity_history_removed"], 1)
        self.assertEqual(state["worker_worktree_cleanup"]["host_storage_sweep"], summary)
        self.assertEqual(activity.call_args.args[1]["type"], "host_storage_swept")

    def test_host_temp_sweep_is_opt_in_and_keeps_supervisor_directories(self) -> None:
        shared = Path(self._tmp.name) / "shared-tmp"
        files = {
            name: shared / name / "f"
            for name in ("review-copy", "worktrees", "archive", "worker-temp", "coordination")
        }
        for path in files.values():
            path.parent.mkdir(parents=True)
            path.write_text("x", encoding="utf-8")
        config = {
            "paths": {"status_file": str(shared / "coordination" / "ai-status.json")},
            "worker_worktrees": {"root": str(shared / "worktrees")},
            "worker_worktree_cleanup": {
                "host_temp_root": str(shared),
                "archive_root": str(shared / "archive"),
                "archive_retention_days": 14,
            },
        }
        later = time.time() + 3 * 86400
        with (
            mock.patch.object(worker_workspace, "write_activity_log") as activity,
            mock.patch.object(worker_workspace.time, "time", return_value=later),
            mock.patch.dict(
                os.environ, {worker_workspace.WORKER_TEMP_ROOT_ENV: str(shared / "worker-temp")}
            ),
        ):
            self.assertEqual(worker_workspace.sweep_host_storage(config, {})["host_temp_removed"], 0)
            self.assertTrue(files["review-copy"].exists())
            activity.assert_not_called()
            config["worker_worktree_cleanup"]["host_temp_idle_hours"] = 48
            summary = worker_workspace.sweep_host_storage(config, {})
        self.assertEqual(summary["host_temp_removed_names"], ["review-copy"])
        self.assertEqual(summary["host_temp_failed"], [])
        self.assertEqual(sorted(path.name for path in shared.iterdir()), ["archive", "coordination", "worker-temp", "worktrees"])
        self.assertIn("1 idle host temp entr(ies)", activity.call_args.args[1]["message"])


class CodexWorkerCatalogCleanupTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile as _t

        self._tmp = _t.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.coord_root = self.base / "coord"
        self.status_dir = self.coord_root / ".orchestrator" / "worker-runtime" / "status"
        self.status_dir.mkdir(parents=True)
        self.shared_codex_home = self.base / "shared-codex"
        (self.shared_codex_home / "cache" / "remote_plugin_catalog").mkdir(parents=True)
        (self.shared_codex_home / "auth.json").write_text('{"shared":true}\n', encoding="utf-8")
        (
            self.shared_codex_home / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json"
        ).write_text('{"shared_catalog":true}\n', encoding="utf-8")
        self.worker_root = self.base / "codex-workers"
        self.worker_root.mkdir()
        self.outside = self.base / "outside"
        self.outside.mkdir()
        (self.outside / "secret.json").write_text('{"keep":"outside"}\n', encoding="utf-8")
        self.config: dict[str, Any] = {
            "paths": {
                "status_file": str(self.coord_root / "ai-status.json"),
                "state_file": str(self.coord_root / ".orchestrator" / "worker-runtime" / "state.json"),
            },
            "providers": {
                "codex1-1": {
                    "delivery_mode": "codex",
                    "codex": {
                        "cli": ".orchestrator/bin/codex",
                        "codex_home": str(self.shared_codex_home),
                    },
                }
            },
            "worker_worktree_cleanup": {
                "enabled": True,
                "cleanup_inactive_leases": True,
                "max_removals_per_tick": 25,
                "orphan_prune_interval_seconds": 600,
                "codex_worker_home_root": str(self.worker_root),
            },
        }

    def _make_codex_home(
        self,
        run_id: str,
        *,
        catalog_name: str | None = "dd0cb9761b51f38e.json",
        catalog_bytes: bytes = b'{"plugins":["synthetic"]}\n',
        extra_catalog_file: str | None = None,
    ) -> Path:
        norm = worker_workspace.normalize_codex_worker_run_id(run_id)
        home = self.worker_root / norm
        (home / "sessions").mkdir(parents=True)
        (home / "cache" / "codex_apps_tools").mkdir(parents=True)
        (home / "cache" / "codex_apps_server_info").mkdir(parents=True)
        (home / "cache" / "remote_plugin_catalog").mkdir(parents=True)
        (home / "auth.json").write_text('{"account":"worker"}\n', encoding="utf-8")
        (home / "config.toml").write_text('model = "test"\n', encoding="utf-8")
        (home / "models_cache.json").write_text('{"models":[]}\n', encoding="utf-8")
        (home / "sessions" / "session.jsonl").write_text('{"event":"ok"}\n', encoding="utf-8")
        (home / "state_5.sqlite").write_bytes(b"SQLite-synthetic")
        (home / "cache" / "codex_apps_tools" / "a8e9fdfd87f5e986.json").write_text("{}", encoding="utf-8")
        (home / "cache" / "codex_apps_server_info" / "a8e9fdfd87f5e986.json").write_text("{}", encoding="utf-8")
        if catalog_name is not None:
            (home / "cache" / "remote_plugin_catalog" / catalog_name).write_bytes(catalog_bytes)
        if extra_catalog_file is not None:
            (home / "cache" / "remote_plugin_catalog" / extra_catalog_file).write_text(
                "keep-non-catalog", encoding="utf-8"
            )
        return home

    def _write_receipt(
        self,
        run_id: str,
        *,
        status: str = "completed",
        finished_at: str | None = "2026-12-04T16:16:49Z",
        pid: int = 999991,
        child_pid: int = 999992,
        command: list[str] | None = None,
        receipt_run_id: str | None = None,
    ) -> Path:
        norm = worker_workspace.normalize_codex_worker_run_id(run_id)
        receipt_path = self.status_dir / f"{norm}.json"
        payload = {
            "run_id": receipt_run_id if receipt_run_id is not None else run_id,
            "agent": "Codex",
            "task_id": "TASK-1",
            "status": status,
            "pid": pid,
            "child_pid": child_pid,
            "command": command if command is not None else ["/opt/runtime/.orchestrator/bin/codex", "exec", "prompt"],
            "started_at": "2026-12-04T16:13:24Z",
            "finished_at": finished_at,
            "exit_code": 0 if status == "completed" else 1,
        }
        receipt_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return receipt_path

    def _worker_record(
        self,
        run_id: str,
        *,
        status: str = "completed",
        pid: int = 999991,
        child_pid: int = 999992,
        queue_event_id: str = "evt-1",
        provider: str = "codex1-1",
    ) -> dict[str, Any]:
        return {
            "run_id": run_id,
            "provider": provider,
            "mode": "codex",
            "status": status,
            "pid": pid,
            "child_pid": child_pid,
            "queue_event_id": queue_event_id,
            "command": ["/opt/runtime/.orchestrator/bin/codex", "exec", "prompt"],
        }

    def test_completed_run_reclaims_only_owned_catalog_and_is_idempotent(self) -> None:
        run_id = "codex-20261204T161324Z-aed26856"
        home = self._make_codex_home(
            run_id,
            catalog_name="dd0cb9761b51f38e.json",
            catalog_bytes=b"x" * 4096,
            extra_catalog_file="notes.txt",
        )
        receipt_path = self._write_receipt(run_id, status="completed")
        receipt_before = receipt_path.read_text(encoding="utf-8")
        worktree = self.base / "worktree"
        worktree.mkdir()
        (worktree / "work.py").write_text("print('ok')\n", encoding="utf-8")
        state = {
            "workers": {run_id: self._worker_record(run_id, status="completed", queue_event_id="evt-1")},
            "queue": {"events": {"evt-1": {"status": "completed", "lease_owner": run_id}}},
        }

        first = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            state,
            include_unregistered=False,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=lambda _root: set(),
        )
        self.assertEqual(first["reclaimed_homes"], 1)
        self.assertEqual(first["removed_files"], 1)
        self.assertEqual(first["reclaimed_bytes"], 4096)
        self.assertEqual(first["failed"], 0)
        self.assertFalse((home / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())
        # Preserved files inside run home, shared CLI home, receipt, and worktree.
        self.assertEqual((home / "auth.json").read_text(encoding="utf-8"), '{"account":"worker"}\n')
        self.assertEqual((home / "config.toml").read_text(encoding="utf-8"), 'model = "test"\n')
        self.assertEqual((home / "models_cache.json").read_text(encoding="utf-8"), '{"models":[]}\n')
        self.assertEqual((home / "sessions" / "session.jsonl").read_text(encoding="utf-8"), '{"event":"ok"}\n')
        self.assertEqual((home / "state_5.sqlite").read_bytes(), b"SQLite-synthetic")
        self.assertTrue((home / "cache" / "codex_apps_tools" / "a8e9fdfd87f5e986.json").exists())
        self.assertTrue((home / "cache" / "codex_apps_server_info" / "a8e9fdfd87f5e986.json").exists())
        self.assertEqual(
            (home / "cache" / "remote_plugin_catalog" / "notes.txt").read_text(encoding="utf-8"),
            "keep-non-catalog",
        )
        self.assertTrue(
            (self.shared_codex_home / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists()
        )
        self.assertEqual(receipt_path.read_text(encoding="utf-8"), receipt_before)
        self.assertEqual((worktree / "work.py").read_text(encoding="utf-8"), "print('ok')\n")

        # Repeated finalization is an idempotent no-op.
        second = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            state,
            include_unregistered=True,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=lambda _root: set(),
        )
        self.assertEqual(second["reclaimed_homes"], 0)
        self.assertEqual(second["removed_files"], 0)
        self.assertEqual(second["reclaimed_bytes"], 0)
        self.assertEqual(second["failed"], 0)

    def test_refuses_active_workers_live_pids_reservations_and_proc_references(self) -> None:
        cases = [
            ("codex-20261204T160001Z-00000001", "running"),
            ("codex-20261204T160002Z-00000002", "starting"),
            ("codex-20261204T160003Z-00000003", "waiting_approval"),
            ("codex-20261204T160004Z-00000004", "suspended_approval"),
            ("codex-20261204T160005Z-00000005", "stalled"),
            ("codex-20261204T160006Z-00000006", "recovery_pending"),
            ("codex-20261204T160007Z-00000007", "promotion_drained"),
        ]
        workers: dict[str, Any] = {}
        homes: list[Path] = []
        for run_id, st in cases:
            homes.append(self._make_codex_home(run_id))
            self._write_receipt(run_id, status="completed")
            workers[run_id] = self._worker_record(run_id, status=st)

        live_pid_run = "codex-20261204T160008Z-00000008"
        homes.append(self._make_codex_home(live_pid_run))
        self._write_receipt(live_pid_run, status="completed", pid=424242)
        workers[live_pid_run] = self._worker_record(live_pid_run, status="completed", pid=424242)

        proc_ref_run = "codex-20261204T160009Z-00000009"
        homes.append(self._make_codex_home(proc_ref_run))
        self._write_receipt(proc_ref_run, status="completed")
        workers[proc_ref_run] = self._worker_record(proc_ref_run, status="completed")

        reserved_run = "codex-20261204T160010Z-00000010"
        homes.append(self._make_codex_home(reserved_run))
        self._write_receipt(reserved_run, status="completed")

        state = {
            "workers": workers,
            "supervisor": {
                "runtime_phase_reservations": {
                    "process_queue": {"launch_receipt": {"worker": {"run_id": reserved_run}}}
                }
            },
        }
        result = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            state,
            include_unregistered=True,
            is_pid_alive=lambda pid: pid == 424242,
            live_home_scanner=lambda _root: {proc_ref_run},
        )
        self.assertEqual(result["reclaimed_homes"], 0)
        self.assertEqual(result["removed_files"], 0)
        for home in homes:
            self.assertTrue((home / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())

    def test_refuses_pending_same_home_retries_and_unsettled_queue_or_recovery(self) -> None:
        backoff_run = "codex-20261204T161001Z-00000001"
        queued_run = "codex-20261204T161002Z-00000002"
        queue_bound_run = "codex-20261204T161003Z-00000003"
        parent_retry_run = "codex-20261204T161004Z-00000004"
        colliding_a = "codex-20261204T161005Z-00000005"
        colliding_b = "codex--20261204T161005Z-00000005"
        recovery_pending_run = "codex-20261204T161006Z-00000006"

        homes = [
            self._make_codex_home(backoff_run),
            self._make_codex_home(queued_run),
            self._make_codex_home(queue_bound_run),
            self._make_codex_home(parent_retry_run),
            self._make_codex_home(colliding_a),
            self._make_codex_home(recovery_pending_run),
        ]
        for rid in (
            backoff_run,
            queued_run,
            queue_bound_run,
            parent_retry_run,
            colliding_a,
            recovery_pending_run,
        ):
            self._write_receipt(rid, status="failed")

        state = {
            "workers": {
                backoff_run: self._worker_record(backoff_run, status="retry_backoff"),
                queued_run: self._worker_record(queued_run, status="retry_queued"),
                queue_bound_run: self._worker_record(
                    queue_bound_run, status="failed", queue_event_id="evt-pending"
                ),
                colliding_a: self._worker_record(colliding_a, status="completed", queue_event_id="evt-done"),
                colliding_b: self._worker_record(colliding_b, status="retry_backoff", queue_event_id="evt-col"),
            },
            "queue": {
                "events": {
                    "evt-pending": {"status": "queued"},
                    "evt-parent": {"status": "queued", "retry_parent_run_id": parent_retry_run},
                    "evt-done": {"status": "completed"},
                    "evt-col": {"status": "retry_backoff"},
                }
            },
            "worker_recovery_receipts": {
                "rec-1": {"status": "pending", "worker_run_id": recovery_pending_run}
            },
        }
        result = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            state,
            include_unregistered=True,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=lambda _root: set(),
        )
        self.assertEqual(result["reclaimed_homes"], 0)
        for home in homes:
            self.assertTrue((home / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())

    def test_refuses_unverified_bindings_and_shared_home_overlap_allows_settled_recovery(self) -> None:
        missing_receipt_run = "codex-20261204T162001Z-00000001"
        malformed_run = "codex-20261204T162002Z-00000002"
        mismatch_run = "codex-20261204T162003Z-00000003"
        non_codex_run = "codex-20261204T162004Z-00000004"
        unsettled_running_run = "codex-20261204T162005Z-00000005"
        settled_sigkill_run = "codex-20261204T162006Z-00000006"

        h_missing = self._make_codex_home(missing_receipt_run)
        h_malformed = self._make_codex_home(malformed_run)
        (self.status_dir / f"{malformed_run}.json").write_text("{not-json", encoding="utf-8")
        h_mismatch = self._make_codex_home(mismatch_run)
        self._write_receipt(mismatch_run, receipt_run_id="codex-other-run")
        h_non_codex = self._make_codex_home(non_codex_run)
        self._write_receipt(non_codex_run, command=["/opt/runtime/.orchestrator/bin/agy", "run"])
        h_running = self._make_codex_home(unsettled_running_run)
        self._write_receipt(unsettled_running_run, status="running", finished_at=None)
        h_sigkill = self._make_codex_home(settled_sigkill_run)
        self._write_receipt(settled_sigkill_run, status="running", finished_at=None)

        state = {
            "workers": {
                settled_sigkill_run: self._worker_record(
                    settled_sigkill_run, status="superseded", queue_event_id="evt-sigkill"
                )
            },
            "queue": {"events": {"evt-sigkill": {"status": "completed"}}},
        }
        result = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            state,
            include_unregistered=True,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=lambda _root: set(),
        )
        self.assertEqual(result["reclaimed_homes"], 1)
        self.assertFalse((h_sigkill / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())
        for untouched in (h_missing, h_malformed, h_mismatch, h_non_codex, h_running):
            self.assertTrue((untouched / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())

        # Shared CLI home path misconfiguration must fail closed.
        shared_res = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            {},
            root=self.shared_codex_home,
            include_unregistered=True,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=lambda _root: set(),
        )
        self.assertEqual(shared_res["reclaimed_homes"], 0)
        self.assertTrue(
            (self.shared_codex_home / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists()
        )

    def test_refuses_symlinks_at_every_level_and_hardlinks(self) -> None:
        # 1. Symlink worker home
        sym_home_run = "codex-20261204T163001Z-00000001"
        outside_home = self.outside / "linked-home"
        (outside_home / "cache" / "remote_plugin_catalog").mkdir(parents=True)
        (outside_home / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").write_text("keep")
        (self.worker_root / sym_home_run).symlink_to(outside_home)
        self._write_receipt(sym_home_run)

        # 2. Symlink cache directory
        sym_cache_run = "codex-20261204T163002Z-00000002"
        outside_cache = self.outside / "linked-cache"
        (outside_cache / "remote_plugin_catalog").mkdir(parents=True)
        (outside_cache / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").write_text("keep")
        (self.worker_root / sym_cache_run).mkdir()
        (self.worker_root / sym_cache_run / "cache").symlink_to(outside_cache)
        self._write_receipt(sym_cache_run)

        # 3. Symlink remote_plugin_catalog directory
        sym_cat_run = "codex-20261204T163003Z-00000003"
        outside_cat = self.outside / "linked-cat"
        outside_cat.mkdir()
        (outside_cat / "dd0cb9761b51f38e.json").write_text("keep")
        (self.worker_root / sym_cat_run / "cache").mkdir(parents=True)
        (self.worker_root / sym_cat_run / "cache" / "remote_plugin_catalog").symlink_to(outside_cat)
        self._write_receipt(sym_cat_run)

        # 4. Symlink catalog file inside remote_plugin_catalog
        sym_file_run = "codex-20261204T163004Z-00000004"
        h_sym_file = self._make_codex_home(sym_file_run, catalog_name=None)
        sym_leaf = h_sym_file / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json"
        sym_leaf.symlink_to(self.outside / "secret.json")
        self._write_receipt(sym_file_run)

        # 5. Symlink runner receipt
        sym_receipt_run = "codex-20261204T163005Z-00000005"
        h_sym_receipt = self._make_codex_home(sym_receipt_run)
        external_receipt = self.outside / "external-receipt.json"
        external_receipt.write_text(
            json.dumps(
                {
                    "run_id": sym_receipt_run,
                    "status": "completed",
                    "finished_at": "2026-12-04T16:16:49Z",
                    "command": ["/opt/.orchestrator/bin/codex", "exec", "x"],
                }
            ),
            encoding="utf-8",
        )
        (self.status_dir / f"{sym_receipt_run}.json").symlink_to(external_receipt)

        # 6. Hardlinked catalog file
        hardlink_run = "codex-20261204T163006Z-00000006"
        h_hardlink = self._make_codex_home(hardlink_run, catalog_name=None)
        os.link(
            self.outside / "secret.json",
            h_hardlink / "cache" / "remote_plugin_catalog" / "c2f4073f6ccb49dc.json",
        )
        self._write_receipt(hardlink_run)

        result = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            {},
            include_unregistered=True,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=lambda _root: set(),
        )
        self.assertEqual(result["reclaimed_homes"], 0)
        self.assertEqual(result["removed_files"], 0)
        self.assertGreaterEqual(result["symlink_refused"], 5)
        self.assertTrue((outside_home / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())
        self.assertTrue((outside_cache / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())
        self.assertTrue((outside_cat / "dd0cb9761b51f38e.json").exists())
        self.assertTrue(os.path.lexists(sym_leaf))
        self.assertTrue((self.outside / "secret.json").exists())
        self.assertTrue((h_sym_receipt / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())
        self.assertTrue((h_hardlink / "cache" / "remote_plugin_catalog" / "c2f4073f6ccb49dc.json").exists())

        # 7. Symlink base_root
        sym_root = self.base / "sym-root"
        sym_root.symlink_to(self.worker_root)
        sym_root_res = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            {},
            root=sym_root,
            include_unregistered=True,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=lambda _root: set(),
        )
        self.assertEqual(sym_root_res["reclaimed_homes"], 0)

    def test_capped_sweep_of_already_terminal_homes_ignores_empty_and_respects_cap(self) -> None:
        # Two already-cleaned homes first so starvation would be exposed.
        for idx in range(2):
            rid = f"codex-20261204T15000{idx}Z-0000000{idx}"
            self._make_codex_home(rid, catalog_name=None)
            self._write_receipt(rid, status="completed")

        dirty_homes: list[Path] = []
        for idx in range(5):
            rid = f"codex-20261204T16000{idx}Z-0000000{idx}"
            dirty_homes.append(self._make_codex_home(rid))
            self._write_receipt(rid, status="failed" if idx % 2 else "completed")

        pass1 = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            {},
            include_unregistered=True,
            max_homes=2,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=lambda _root: set(),
        )
        self.assertEqual(pass1["reclaimed_homes"], 2)

        pass2 = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            {},
            include_unregistered=True,
            max_homes=2,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=lambda _root: set(),
        )
        self.assertEqual(pass2["reclaimed_homes"], 2)

        pass3 = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            {},
            include_unregistered=True,
            max_homes=2,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=lambda _root: set(),
        )
        self.assertEqual(pass3["reclaimed_homes"], 1)

        pass4 = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            {},
            include_unregistered=True,
            max_homes=2,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=lambda _root: set(),
        )
        self.assertEqual(pass4["reclaimed_homes"], 0)
        for home in dirty_homes:
            self.assertFalse((home / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())

    def test_cleanup_failure_preserves_terminal_receipt_and_worker_state(self) -> None:
        run_fail = "codex-20261204T164001Z-00000001"
        run_ok = "codex-20261204T164002Z-00000002"
        h_fail = self._make_codex_home(run_fail, catalog_name="aaaaaaaaaaaaaaaa.json")
        h_ok = self._make_codex_home(run_ok, catalog_name="bbbbbbbbbbbbbbbb.json")
        receipt_fail = self._write_receipt(run_fail, status="completed")
        receipt_fail_before = receipt_fail.read_text(encoding="utf-8")
        self._write_receipt(run_ok, status="completed")

        state = {
            "workers": {
                run_fail: self._worker_record(run_fail, status="completed"),
                run_ok: self._worker_record(run_ok, status="completed"),
            }
        }
        state_before = json.loads(json.dumps(state))
        real_unlink = os.unlink

        def flaky_unlink(path: Any, *, dir_fd: int | None = None) -> None:
            if str(path) == "aaaaaaaaaaaaaaaa.json":
                raise PermissionError("simulated cleanup failure")
            real_unlink(path, dir_fd=dir_fd)

        with mock.patch.object(worker_workspace.os, "unlink", side_effect=flaky_unlink):
            res = worker_workspace.reclaim_codex_worker_catalogs(
                self.config,
                state,
                include_unregistered=False,
                is_pid_alive=lambda _pid: False,
                live_home_scanner=lambda _root: set(),
            )
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["reclaimed_homes"], 1)
        self.assertEqual(state, state_before)
        self.assertEqual(receipt_fail.read_text(encoding="utf-8"), receipt_fail_before)
        self.assertTrue((h_fail / "cache" / "remote_plugin_catalog" / "aaaaaaaaaaaaaaaa.json").exists())
        self.assertFalse((h_ok / "cache" / "remote_plugin_catalog" / "bbbbbbbbbbbbbbbb.json").exists())

        # Retrying once the transient OS error clears succeeds cleanly.
        retry_res = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            state,
            include_unregistered=False,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=lambda _root: set(),
        )
        self.assertEqual(retry_res["failed"], 0)
        self.assertEqual(retry_res["reclaimed_homes"], 1)
        self.assertFalse((h_fail / "cache" / "remote_plugin_catalog" / "aaaaaaaaaaaaaaaa.json").exists())

    def test_lifecycle_entry_points_opt_in_only_and_reuse_existing_cadence(self) -> None:
        reg_run = "codex-20261204T165001Z-00000001"
        hist_run = "codex-20261204T165002Z-00000002"
        h_reg = self._make_codex_home(reg_run)
        h_hist = self._make_codex_home(hist_run)
        self._write_receipt(reg_run, status="completed")
        self._write_receipt(hist_run, status="completed")
        state: dict[str, Any] = {
            "workers": {reg_run: self._worker_record(reg_run, status="completed")},
        }

        with (
            mock.patch.object(worker_workspace, "_cleanup_registered_worker_worktrees", return_value=False),
            mock.patch.object(worker_workspace, "pid_is_alive", return_value=False),
            mock.patch.object(worker_workspace, "_scan_live_codex_worker_homes", return_value=set()),
        ):
            # Default calls (isolated-PID tests) must not sweep Codex homes.
            worker_workspace.cleanup_inactive_worker_worktrees(self.config, state)
            worker_workspace.prune_orphan_worktrees(self.config, state)
            self.assertTrue((h_reg / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())
            self.assertTrue((h_hist / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())

            # Registered lifecycle call reclaims settled worker in state, leaves historical for orphan cadence.
            worker_workspace.cleanup_inactive_worker_worktrees(
                self.config, state, reclaim_codex_catalog=True
            )
            self.assertFalse((h_reg / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())
            self.assertTrue((h_hist / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())

            # Orphan prune respects existing orphan_prune_interval_seconds cadence before sweeping historical.
            worker_workspace.prune_orphan_worktrees(
                self.config, state, reclaim_codex_catalog=True
            )
            self.assertTrue((h_hist / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())

            state["worker_worktree_cleanup"]["last_orphan_prune_at"] = "2026-12-04T15:00:00Z"
            worker_workspace.prune_orphan_worktrees(
                self.config, state, reclaim_codex_catalog=True
            )
            self.assertFalse((h_hist / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())

    def test_refuses_ancestor_symlink_or_directory_swap_for_root_and_status_dir(self) -> None:
        # A. Root ancestor is already a symlink before call.
        outside_parent = self.outside / "alt-parent"
        outside_root = outside_parent / "codex-workers"
        run_pre = "codex-20261204T170001Z-00000001"
        outside_cat = outside_root / run_pre / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json"
        outside_cat.parent.mkdir(parents=True)
        outside_cat.write_text("keep-outside-pre", encoding="utf-8")
        self._write_receipt(run_pre)
        sym_parent = self.base / "sym-parent"
        sym_parent.symlink_to(outside_parent)
        pre_res = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            {},
            root=sym_parent / "codex-workers",
            include_unregistered=True,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=lambda _root: set(),
        )
        self.assertEqual(pre_res["removed_files"], 0)
        self.assertGreaterEqual(pre_res["symlink_refused"], 1)
        self.assertTrue(outside_cat.exists())

        # B. Root ancestor replaced with a symlink to outside between inspection and unlink.
        swap_parent = self.base / "swap-parent"
        swap_root = swap_parent / "codex-workers"
        run_swap = "codex-20261204T170002Z-00000002"
        orig_cat = swap_root / run_swap / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json"
        orig_cat.parent.mkdir(parents=True)
        orig_cat.write_text("keep-orig", encoding="utf-8")
        decoy_parent = self.outside / "decoy-parent"
        decoy_cat = decoy_parent / "codex-workers" / run_swap / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json"
        decoy_cat.parent.mkdir(parents=True)
        decoy_cat.write_text("keep-decoy", encoding="utf-8")
        self._write_receipt(run_swap)
        parked_parent = self.base / "parked-swap-parent"

        def swap_ancestor_to_symlink(_root: Path) -> set[str]:
            os.rename(swap_parent, parked_parent)
            swap_parent.symlink_to(decoy_parent)
            return set()

        swap_res = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            {},
            root=swap_root,
            include_unregistered=True,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=swap_ancestor_to_symlink,
        )
        self.assertEqual(swap_res["removed_files"], 0)
        self.assertGreaterEqual(swap_res["symlink_refused"], 1)
        self.assertTrue(decoy_cat.exists())
        self.assertTrue(
            (parked_parent / "codex-workers" / run_swap / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists()
        )

        # C. Root ancestor swapped with a different real directory (inode change) before unlink.
        dir_parent = self.base / "dir-swap-parent"
        dir_root = dir_parent / "codex-workers"
        run_dir_swap = "codex-20261204T170003Z-00000003"
        dir_orig_cat = dir_root / run_dir_swap / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json"
        dir_orig_cat.parent.mkdir(parents=True)
        dir_orig_cat.write_text("keep-dir-orig", encoding="utf-8")
        alt_real_parent = self.outside / "alt-real-parent"
        alt_real_cat = alt_real_parent / "codex-workers" / run_dir_swap / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json"
        alt_real_cat.parent.mkdir(parents=True)
        alt_real_cat.write_text("keep-alt-real", encoding="utf-8")
        self._write_receipt(run_dir_swap)
        parked_dir_parent = self.base / "parked-dir-parent"

        def swap_ancestor_to_real_dir(_root: Path) -> set[str]:
            os.rename(dir_parent, parked_dir_parent)
            os.rename(alt_real_parent, dir_parent)
            return set()

        dir_swap_res = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            {},
            root=dir_root,
            include_unregistered=True,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=swap_ancestor_to_real_dir,
        )
        self.assertEqual(dir_swap_res["removed_files"], 0)
        self.assertTrue(
            any(d.get("disposition") == "path_changed" for d in dir_swap_res["details"])
        )
        self.assertTrue(dir_orig_cat.exists())
        self.assertTrue(
            (parked_dir_parent / "codex-workers" / run_dir_swap / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists()
        )

        # D. Status-dir ancestor replaced with a symlink before receipt read.
        run_status_swap = "codex-20261204T170004Z-00000004"
        h_status = self._make_codex_home(run_status_swap)
        alt_coord = self.outside / "alt-coord"
        alt_status_dir = alt_coord / ".orchestrator" / "worker-runtime" / "status"
        alt_status_dir.mkdir(parents=True)
        forged_receipt = alt_status_dir / f"{run_status_swap}.json"
        forged_receipt.write_text(
            json.dumps(
                {
                    "run_id": run_status_swap,
                    "status": "completed",
                    "finished_at": "2026-12-04T17:00:00Z",
                    "command": ["/opt/.orchestrator/bin/codex", "exec", "x"],
                }
            ),
            encoding="utf-8",
        )
        status_coord = self.base / "status-coord"
        real_status_dir = status_coord / ".orchestrator" / "worker-runtime" / "status"
        real_status_dir.mkdir(parents=True)
        cfg_status = json.loads(json.dumps(self.config))
        cfg_status["paths"]["state_file"] = str(
            status_coord / ".orchestrator" / "worker-runtime" / "state.json"
        )
        parked_status_coord = self.base / "parked-status-coord"
        swapped_once = {"done": False}

        def swap_status_ancestor(_pid: int | None) -> bool:
            if not swapped_once["done"]:
                swapped_once["done"] = True
                os.rename(status_coord, parked_status_coord)
                status_coord.symlink_to(alt_coord)
            return False

        status_swap_res = worker_workspace.reclaim_codex_worker_catalogs(
            cfg_status,
            {"workers": {run_status_swap: self._worker_record(run_status_swap, status="completed")}},
            include_unregistered=False,
            is_pid_alive=swap_status_ancestor,
            live_home_scanner=lambda _root: set(),
        )
        self.assertEqual(status_swap_res["removed_files"], 0)
        self.assertGreaterEqual(status_swap_res["symlink_refused"], 1)
        self.assertTrue((h_status / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())

    def test_refuses_renamed_catalog_dir_and_swapped_catalog_file(self) -> None:
        # 1. Catalog dir renamed outside managed home during live_home_scanner.
        run_move = "codex-20261204T170501Z-00000001"
        h_move = self._make_codex_home(run_move)
        self._write_receipt(run_move)
        moved_cat = self.outside / "moved-catalog"

        def rename_catalog_outside(_root: Path) -> set[str]:
            os.rename(h_move / "cache" / "remote_plugin_catalog", moved_cat)
            return set()

        res_move = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            {"workers": {run_move: self._worker_record(run_move, status="completed")}},
            include_unregistered=False,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=rename_catalog_outside,
        )
        self.assertEqual(res_move["removed_files"], 0)
        self.assertTrue(any(d.get("disposition") == "path_changed" for d in res_move["details"]))
        self.assertTrue((moved_cat / "dd0cb9761b51f38e.json").exists())

        # 2. Catalog dir renamed outside AND replaced with a new dir containing a same-named file.
        run_replace_dir = "codex-20261204T170502Z-00000002"
        h_replace_dir = self._make_codex_home(run_replace_dir)
        self._write_receipt(run_replace_dir)
        moved_cat2 = self.outside / "moved-catalog-2"

        def replace_catalog_dir(_root: Path) -> set[str]:
            cat_path = h_replace_dir / "cache" / "remote_plugin_catalog"
            os.rename(cat_path, moved_cat2)
            cat_path.mkdir()
            (cat_path / "dd0cb9761b51f38e.json").write_text("new-dir-file", encoding="utf-8")
            return set()

        res_replace_dir = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            {"workers": {run_replace_dir: self._worker_record(run_replace_dir, status="completed")}},
            include_unregistered=False,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=replace_catalog_dir,
        )
        self.assertEqual(res_replace_dir["removed_files"], 0)
        self.assertTrue(any(d.get("disposition") == "path_changed" for d in res_replace_dir["details"]))
        self.assertTrue((moved_cat2 / "dd0cb9761b51f38e.json").exists())
        self.assertTrue((h_replace_dir / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())

        # 3. Catalog file swapped in place with a different regular file (new inode) before unlink.
        run_swap_file = "codex-20261204T170503Z-00000003"
        h_swap_file = self._make_codex_home(run_swap_file)
        self._write_receipt(run_swap_file)
        replacement_src = self.outside / "replacement-catalog.json"
        replacement_src.write_text("keep-swapped-file", encoding="utf-8")

        def swap_catalog_file(_root: Path) -> set[str]:
            target = h_swap_file / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json"
            os.replace(replacement_src, target)
            return set()

        res_swap_file = worker_workspace.reclaim_codex_worker_catalogs(
            self.config,
            {"workers": {run_swap_file: self._worker_record(run_swap_file, status="completed")}},
            include_unregistered=False,
            is_pid_alive=lambda _pid: False,
            live_home_scanner=swap_catalog_file,
        )
        self.assertEqual(res_swap_file["removed_files"], 0)
        self.assertTrue(any(d.get("disposition") == "path_changed" for d in res_swap_file["details"]))
        self.assertEqual(
            (h_swap_file / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").read_text(encoding="utf-8"),
            "keep-swapped-file",
        )

    def test_fifo_and_nonregular_receipt_fail_closed_without_blocking(self) -> None:
        import signal

        fifo_run = "codex-20261204T171001Z-00000001"
        dir_run = "codex-20261204T171002Z-00000002"
        ok_run = "codex-20261204T171003Z-00000003"
        h_fifo = self._make_codex_home(fifo_run)
        h_dir = self._make_codex_home(dir_run)
        h_ok = self._make_codex_home(ok_run)
        os.mkfifo(self.status_dir / f"{fifo_run}.json")
        (self.status_dir / f"{dir_run}.json").mkdir()
        self._write_receipt(ok_run, status="completed")

        state = {
            "workers": {
                fifo_run: self._worker_record(fifo_run, status="completed"),
                dir_run: self._worker_record(dir_run, status="completed"),
                ok_run: self._worker_record(ok_run, status="completed"),
            }
        }
        state_before = json.loads(json.dumps(state))

        def _on_alarm(_signum: int, _frame: Any) -> None:
            raise TimeoutError("reclaim_codex_worker_catalogs blocked on FIFO receipt")

        prev_handler = signal.signal(signal.SIGALRM, _on_alarm)
        signal.alarm(2)
        try:
            res = worker_workspace.reclaim_codex_worker_catalogs(
                self.config,
                state,
                include_unregistered=True,
                is_pid_alive=lambda _pid: False,
                live_home_scanner=lambda _root: set(),
            )
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, prev_handler)

        self.assertEqual(res["reclaimed_homes"], 1)
        self.assertEqual(res["removed_files"], 1)
        self.assertEqual(res["failed"], 0)
        self.assertEqual(state, state_before)
        dispositions = {d["home"]: d["disposition"] for d in res["details"]}
        self.assertEqual(dispositions.get(fifo_run), "receipt_not_regular_file")
        self.assertEqual(dispositions.get(dir_run), "receipt_not_regular_file")
        self.assertEqual(dispositions.get(ok_run), "reclaimed")
        self.assertTrue((h_fifo / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())
        self.assertTrue((h_dir / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())
        self.assertFalse((h_ok / "cache" / "remote_plugin_catalog" / "dd0cb9761b51f38e.json").exists())
