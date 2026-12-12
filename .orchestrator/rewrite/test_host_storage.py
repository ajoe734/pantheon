from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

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
        ):
            self.assertEqual(settings[key], 0.0, key)

    def test_repo_config_enables_the_caps_and_dispatch_floor(self) -> None:
        config = json.loads((Path(__file__).resolve().parents[1] / "config.json").read_text())
        settings = host_storage.host_storage_settings(config)
        self.assertEqual(settings["min_free_gb"], 30)
        self.assertEqual(settings["archive_retention_days"], 14)
        self.assertEqual(settings["archive_max_total_gb"], 20)
        self.assertEqual(settings["worker_temp_idle_hours"], 72)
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
            },
        )
        self.assertTrue(host_storage.path_in_use(temp / "venv-a", references))
        self.assertTrue(host_storage.path_in_use(temp / "cache", references))
        self.assertFalse(host_storage.path_in_use(temp / "venv-c", references))


if __name__ == "__main__":
    unittest.main()
