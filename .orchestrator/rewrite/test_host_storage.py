from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rewrite import host_storage

DAY = 86400.0


class HostStorageTestCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="host storage ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = time.time()

    def make(self, path: Path, *, age_days: float, payload: bytes = b"x") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        self.age(path, age_days)
        return path

    def age(self, path: Path, age_days: float) -> None:
        stamp = self.now - age_days * DAY
        os.utime(path, (stamp, stamp), follow_symlinks=False)


class SettingsTests(HostStorageTestCase):
    def test_every_cap_is_disabled_unless_the_host_config_opts_in(self) -> None:
        settings = host_storage.host_storage_settings({})
        for key in (
            "min_free_gb",
            "archive_retention_days",
            "archive_max_total_gb",
            "worker_temp_idle_hours",
            "antigravity_cli_retention_days",
            "host_temp_idle_hours",
        ):
            self.assertEqual(settings[key], 0.0, key)

    def test_repo_config_enables_the_caps_and_dispatch_floor(self) -> None:
        config = json.loads((Path(__file__).resolve().parents[1] / "config.json").read_text())
        settings = host_storage.host_storage_settings(config)
        self.assertEqual(settings["min_free_gb"], 30)
        self.assertEqual(settings["archive_retention_days"], 14)
        self.assertEqual(settings["archive_max_total_gb"], 20)
        self.assertEqual(settings["worker_temp_idle_hours"], 72)
        self.assertEqual(settings["host_temp_idle_hours"], 48)
        self.assertEqual(settings["antigravity_cli_retention_days"], 14)

    def test_low_state_has_a_recovery_margin(self) -> None:
        gib = host_storage.GIB
        self.assertTrue(host_storage.next_low_state(was_low=False, free=29 * gib, min_free_gb=30))
        self.assertFalse(host_storage.next_low_state(was_low=False, free=30 * gib, min_free_gb=30))
        self.assertTrue(host_storage.next_low_state(was_low=True, free=int(30.5 * gib), min_free_gb=30))
        self.assertFalse(host_storage.next_low_state(was_low=True, free=32 * gib, min_free_gb=30))
        self.assertFalse(host_storage.next_low_state(was_low=True, free=0, min_free_gb=0))

    def test_free_bytes_reads_the_nearest_existing_parent(self) -> None:
        measured = host_storage.free_bytes([self.root / "not" / "created" / "yet"])
        self.assertIsNotNone(measured)
        self.assertGreater(measured[0], 0)
        self.assertEqual(measured[1], str(self.root))


class ArchiveRetentionTests(HostStorageTestCase):
    def archive(self, name: str, *, age_days: float, size: int, reason: str | None) -> Path:
        path = self.root / "archive" / name
        self.make(path / "files" / "payload.bin", age_days=age_days, payload=b"x" * size)
        if reason is not None:
            self.make(path / "manifest.json", age_days=age_days, payload=json.dumps({"reason": reason}).encode())
        self.age(path, age_days)
        return path

    def test_expired_and_over_cap_disposal_archives_go_oldest_first(self) -> None:
        expired = self.archive("expired", age_days=20, size=10, reason="worker_lifecycle")
        partial = self.archive("crashed-no-manifest", age_days=20, size=10, reason=None)
        older = self.archive("older", age_days=5, size=600, reason="worker_worktree_cleanup")
        newer = self.archive("newer", age_days=2, size=600, reason="worker_lifecycle")
        recovery = self.archive(
            "recovery", age_days=90, size=600, reason="recovery_uncommitted_wip_quarantine"
        )
        summary = host_storage.sweep_worktree_archives(
            self.root / "archive", retention_seconds=14 * DAY, max_total_bytes=1000, now=self.now,
        )
        self.assertEqual(sorted(summary["removed"]), ["crashed-no-manifest", "expired", "older"])
        for path in (expired, partial, older):
            self.assertFalse(path.exists(), path)
        self.assertTrue(newer.exists())
        # A recovery quarantine archive backs a canonical receipt: never expired.
        self.assertTrue(recovery.exists())
        self.assertEqual(summary["kept_bytes"], host_storage.tree_bytes(newer))

    def test_archive_being_written_is_kept_even_over_the_cap(self) -> None:
        fresh = self.archive("fresh", age_days=0, size=5000, reason=None)
        summary = host_storage.sweep_worktree_archives(
            self.root / "archive", retention_seconds=14 * DAY, max_total_bytes=1000, now=self.now,
        )
        self.assertEqual(summary["removed"], [])
        self.assertTrue(fresh.exists())

    def test_symlinked_archive_root_is_not_followed(self) -> None:
        target = self.archive("target", age_days=30, size=10, reason="worker_lifecycle").parent
        link = self.root / "linked-archive"
        link.symlink_to(target)
        summary = host_storage.sweep_worktree_archives(
            link, retention_seconds=DAY, max_total_bytes=0, now=self.now,
        )
        self.assertEqual(summary["removed"], [])
        self.assertTrue((target / "target").exists())


class IdleEntryTests(HostStorageTestCase):
    def test_only_idle_unreferenced_entries_are_removed(self) -> None:
        temp = self.root / "worker-temp"
        idle_dir = temp / "research-venv-pool"
        self.make(idle_dir / "bin" / "python", age_days=10)
        self.age(idle_dir / "bin", 10)
        self.age(idle_dir, 10)
        idle_file = self.make(temp / "git-index-OLD-TASK", age_days=10)
        recent_inside = temp / "pgdata"
        self.make(recent_inside / "base" / "old", age_days=10)
        self.make(recent_inside / "base" / "new", age_days=0)
        self.age(recent_inside / "base", 10)
        self.age(recent_inside, 10)
        in_use = temp / "npmcache"
        self.make(in_use / "index", age_days=10)
        self.age(in_use, 10)
        run_dir = temp / "4242-run-1"
        self.make(run_dir / "f", age_days=10)
        self.age(run_dir, 10)
        outside = self.make(self.root / "outside" / "keep.txt", age_days=10)
        link = temp / "link-out"
        link.symlink_to(outside.parent)
        self.age(link, 10)

        summary = host_storage.sweep_idle_entries(
            temp,
            idle_seconds=3 * DAY,
            references={in_use / "index"},
            now=self.now,
            skip_name=lambda name: name == "4242-run-1",
        )

        self.assertEqual(sorted(summary["removed"]), ["git-index-OLD-TASK", "link-out", "research-venv-pool"])
        self.assertFalse(idle_dir.exists())
        self.assertFalse(idle_file.exists())
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(outside.exists(), "a symlink is unlinked, never followed")
        self.assertTrue(recent_inside.exists(), "a recent file deep inside keeps the entry")
        self.assertTrue(in_use.exists(), "an entry a live process uses is kept")
        self.assertTrue(run_dir.exists(), "per-run dirs belong to the runner sweep")

    def test_deletions_per_pass_are_bounded(self) -> None:
        temp = self.root / "worker-temp"
        for index in range(5):
            self.make(temp / f"old-{index}", age_days=10)
        summary = host_storage.sweep_idle_entries(
            temp, idle_seconds=DAY, references=set(), now=self.now, max_deletions=2,
        )
        self.assertEqual(len(summary["removed"]), 2)
        self.assertEqual(len(list(temp.iterdir())), 3)


class HostTempTests(HostStorageTestCase):
    """The change time cannot be set, so idle entries are made by moving ``now``."""

    def setUp(self) -> None:
        super().setUp()
        self.temp = self.root / "tmp"
        self.temp.mkdir()
        self.later = self.now + 3 * DAY

    def sweep(self, **overrides: object) -> dict:
        options = {"idle_seconds": 2 * DAY, "references": set(), "now": self.later, **overrides}
        return host_storage.sweep_host_temp(self.temp, **options)

    def test_idle_one_off_entries_are_removed_and_owned_ones_kept(self) -> None:
        review_copy = self.make(self.temp / "rc3-review.AbC" / "repo" / "readonly" / "f", age_days=0)
        review_copy.parent.chmod(0o555)
        self.make(self.temp / "rc3-review.AbC" / "repo" / ".git" / "HEAD", age_days=0)
        self.make(self.temp / "git-index-task-OLD", age_days=0)
        outside = self.make(self.root / "outside" / "keep.txt", age_days=0)
        (self.temp / "link-out").symlink_to(outside.parent)
        kept = [
            self.make(self.temp / f"claude-{os.getuid()}" / "s" / "scratchpad" / "note", age_days=0),
            self.make(self.temp / "tmux-1000" / "default", age_days=0),
            self.make(self.temp / "oauth-refresh.lock", age_days=0),
            self.make(self.temp / "pantheon-worker-worktrees" / "pantheon" / "task" / "f", age_days=0),
            self.make(self.temp / "mounted-by-container" / "store" / "f", age_days=0),
            self.make(self.temp / "review-worktree" / ".git", age_days=0),
            self.make(self.temp / "review-pair" / "base" / ".git", age_days=0),
        ]
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(self.temp / "ide"))

        summary = self.sweep(
            protected=[self.temp / "pantheon-worker-worktrees" / "pantheon"],
            references={self.temp / "mounted-by-container" / "store"},
        )

        self.assertEqual(sorted(summary["removed"]), ["git-index-task-OLD", "link-out", "rc3-review.AbC"])
        self.assertEqual(summary["failed"], [])
        self.assertEqual(sorted(summary["linked_worktrees"]), ["review-pair", "review-worktree"])
        self.assertGreater(summary["freed_bytes"], 0)
        self.assertTrue(outside.exists(), "a symlink is unlinked, never followed")
        for path in (*kept, self.temp / "ide"):
            self.assertTrue(path.exists(), path)

    def test_a_fresh_copy_with_old_mtimes_is_not_idle(self) -> None:
        unpacked = self.make(self.temp / "venv" / "lib" / "mod.py", age_days=400)
        for path in (unpacked.parent, unpacked.parent.parent):
            self.age(path, 400)
        self.assertEqual(self.sweep(now=self.now)["removed"], [])
        self.assertTrue(unpacked.exists())
        self.assertEqual(self.sweep()["removed"], ["venv"])

    def test_other_users_entries_and_a_symlinked_root_are_left_alone(self) -> None:
        mine = self.make(self.temp / "copy" / "f", age_days=0)
        with mock.patch.object(host_storage.os, "getuid", return_value=os.getuid() + 1):
            self.assertEqual(self.sweep()["removed"], [])
        link = self.root / "tmp-link"
        link.symlink_to(self.temp)
        summary = host_storage.sweep_host_temp(link, idle_seconds=DAY, references=set(), now=self.later)
        self.assertEqual(summary["removed"], [])
        self.assertTrue(mine.exists())

    def test_a_pass_is_bounded_by_count_and_time(self) -> None:
        for index in range(4):
            self.make(self.temp / f"old-{index}" / "f", age_days=0)
        self.assertEqual(self.sweep(max_seconds=0)["removed"], [])
        self.assertEqual(len(self.sweep(max_deletions=3)["removed"]), 3)
        self.assertEqual(len(self.sweep()["removed"]), 1)

    def test_files_of_another_uid_are_reported_and_the_rest_is_freed(self) -> None:
        stuck = self.make(self.temp / "container-out" / "root-owned", age_days=0)
        mine = self.make(self.temp / "container-out" / "z" / "mine", age_days=0, payload=b"x" * 100)
        real_unlink = os.unlink

        def unlink(path: object, *args: object, **kwargs: object) -> None:
            if os.path.basename(os.fspath(path)) == "root-owned":
                raise PermissionError(1, "Operation not permitted")
            real_unlink(path, *args, **kwargs)

        with mock.patch.object(host_storage.os, "unlink", side_effect=unlink):
            summary = self.sweep()
        self.assertEqual((summary["removed"], summary["failed"]), ([], ["container-out"]))
        self.assertEqual(summary["freed_bytes"], 100)
        self.assertTrue(stuck.exists())
        self.assertFalse(mine.exists())


class AntigravityHistoryTests(HostStorageTestCase):
    def test_only_old_history_is_removed(self) -> None:
        cli = self.root / ".gemini" / "antigravity-cli"
        old_conversation = self.make(cli / "conversations" / "old.db", age_days=20)
        new_conversation = self.make(cli / "conversations" / "new.db", age_days=1)
        open_conversation = self.make(cli / "conversations" / "open.db", age_days=20)
        old_brain = cli / "brain" / "old"
        self.make(old_brain / "plan.md", age_days=20)
        self.age(old_brain, 20)
        old_log = self.make(cli / "log" / "cli-20261101.log", age_days=20)
        token = self.make(cli / "antigravity-oauth-token", age_days=200)
        settings = self.make(cli / "builtin" / "settings.json", age_days=200)

        summary = host_storage.sweep_antigravity_cli_history(
            cli,
            retention_seconds=14 * DAY,
            references={open_conversation},
            now=self.now,
        )

        self.assertEqual(summary["removed"], 3)
        for path in (old_conversation, old_brain, old_log):
            self.assertFalse(path.exists(), path)
        for path in (new_conversation, open_conversation, token, settings):
            self.assertTrue(path.exists(), path)

    def test_zero_retention_is_disabled(self) -> None:
        cli = self.root / "antigravity-cli"
        old = self.make(cli / "conversations" / "old.db", age_days=400)
        summary = host_storage.sweep_antigravity_cli_history(
            cli, retention_seconds=0, references=set(), now=self.now,
        )
        self.assertEqual(summary["removed"], 0)
        self.assertTrue(old.exists())


class LiveReferenceTests(HostStorageTestCase):
    def fake_process(self, pid: int, *, cmdline: bytes = b"", environ: bytes = b"", cwd: Path | None = None, fds: tuple[Path, ...] = ()) -> None:
        process = self.root / "proc" / str(pid)
        (process / "fd").mkdir(parents=True)
        (process / "cmdline").write_bytes(cmdline)
        (process / "environ").write_bytes(environ)
        (process / "cwd").symlink_to(cwd or self.root)
        for index, target in enumerate(fds):
            (process / "fd" / str(index)).symlink_to(target)

    def test_argv_environment_cwd_and_open_files_pin_paths_under_a_root(self) -> None:
        temp = self.root / "worker-temp"
        self.fake_process(10, cmdline=b"python\0" + str(temp / "venv-a/bin/python").encode() + b"\0-m\0x")
        self.fake_process(11, environ=b"PATH=/usr/bin:" + str(temp / "venv-b/bin").encode() + b"\0HOME=/home/u")
        self.fake_process(12, cwd=temp / "pgdata")
        self.fake_process(13, fds=(temp / "cache/index.lock",))
        # A running container shows a bind mount only in its mountinfo.
        self.fake_process(15)
        (self.root / "proc" / "15" / "mountinfo").write_text(
            f"812 790 8:1 {str(temp).replace(' ', chr(92) + '040')}/ignored /x rw - ext4 /dev/root rw\n"
            f"813 790 8:1 {temp}/store /app/store rw - ext4 /dev/root rw\n"
        )
        # Exporting the root itself pins nothing under it.
        self.fake_process(14, environ=b"PANTHEON_WORKER_TEMP_ROOT=" + str(temp).encode())

        references = host_storage.live_path_references([temp], proc_root=self.root / "proc")

        self.assertEqual(
            references,
            {
                temp / "venv-a/bin/python",
                temp / "venv-b/bin",
                temp / "pgdata",
                temp / "cache/index.lock",
                temp / "store",
            },
        )
        self.assertTrue(host_storage.path_in_use(temp / "venv-a", references))
        self.assertTrue(host_storage.path_in_use(temp / "cache", references))
        self.assertFalse(host_storage.path_in_use(temp / "venv-c", references))


if __name__ == "__main__":
    unittest.main()
