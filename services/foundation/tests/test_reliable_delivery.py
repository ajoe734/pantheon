"""Atomic state-file helper: deterministic temp, cleanup, owner-scoped sweep."""

from __future__ import annotations

import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from services.foundation.reliable_delivery import (
    atomic_temp_path,
    atomic_write_text,
    build_record_store,
    sweep_locked_stale_temp_siblings,
    sweep_stale_temp_siblings,
)


class AtomicStateFileTest(unittest.TestCase):
    def test_write_leaves_no_temp_and_is_deterministic(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "state.json"
            for i in range(3):
                atomic_write_text(target, str(i))
            self.assertEqual(target.read_text(), "2")
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()), ["state.json"])

    def test_failed_write_cleans_temp_on_every_exit_path(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "state.json"
            atomic_write_text(target, "old")
            with mock.patch("os.replace", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    atomic_write_text(target, "new")
            self.assertEqual(target.read_text(), "old")
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()), ["state.json"])

    def test_kill_leaves_one_temp_per_target_and_sweep_removes_only_own(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "b-1.json"
            other = root / "b-2.json"
            target.write_text("T")
            other.write_text("O")
            atomic_temp_path(target).write_text("partial")  # killed mid-write
            legacy = [
                root / f"b-1.json.{uuid.uuid4().hex}.tmp",
                root / f".b-1.json.{uuid.uuid4().hex}.tmp",
                root / f".b-1.json.4242.{uuid.uuid4().hex}.tmp",
            ]
            for p in legacy:
                p.write_text("x")
            keep = [
                root / f"b-2.json.{uuid.uuid4().hex}.tmp",
                root / "b-1.json.lifecycle-outbox.json.tmp",
                root / "b-1.json.lifecycle-outbox.json",
            ]
            for p in keep:
                p.write_text("k")
            removed = sweep_stale_temp_siblings(target)
            self.assertEqual(len(removed), 4)
            self.assertEqual(target.read_text(), "T")
            self.assertEqual(other.read_text(), "O")
            for p in keep:
                self.assertTrue(p.exists(), p)

    def test_sweep_matches_named_temp_and_pid_hex_and_logs_removed_and_kept(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "decisions.json"
            target.write_text("{}")
            base = target.stat().st_mtime_ns
            named_old = root / ".decisions.json.58ihahrj.tmp"
            named_old.write_text("old-named")
            os.utime(named_old, ns=(base - 2 * 10**9, base - 2 * 10**9))
            underscore_old = root / ".decisions.json.g_lev0lp.tmp"
            underscore_old.write_text("old-under")
            os.utime(underscore_old, ns=(base - 10**9, base - 10**9))
            pid_hex_old = root / f".decisions.json.1.{uuid.uuid4().hex}.tmp"
            pid_hex_old.write_text("old-pid")
            os.utime(pid_hex_old, ns=(base, base))
            newer = root / ".decisions.json.gdh71twj.tmp"
            newer.write_text("new-data!")
            os.utime(newer, ns=(base + 2 * 10**9, base + 2 * 10**9))
            foreign = root / ".other.json.58ihahrj.tmp"
            foreign.write_text("foreign")
            link_target = root / "outside"
            link_target.write_text("safe")
            link = root / ".decisions.json.abcd1234.tmp"
            link.symlink_to(link_target)
            folder = root / ".decisions.json.efgh5678.tmp"
            folder.mkdir()

            kept: list[Path] = []
            with self.assertLogs("services.foundation.reliable_delivery", level="WARNING") as logs:
                removed = sweep_stale_temp_siblings(target, keep_newer=True, kept=kept)

            self.assertEqual(set(removed), {named_old, underscore_old, pid_hex_old})
            self.assertEqual(kept, [newer])
            self.assertTrue(target.exists() and target.read_text() == "{}")
            self.assertTrue(newer.exists())
            self.assertTrue(foreign.exists())
            self.assertTrue(link.is_symlink() and link_target.read_text() == "safe")
            self.assertTrue(folder.is_dir())
            joined = "\n".join(logs.output)
            self.assertIn(str(named_old), joined)
            self.assertIn(f"({len('old-named')} bytes)", joined)
            self.assertIn(str(newer), joined)
            self.assertIn(f"({len('new-data!')} bytes)", joined)

    def test_locked_sweep_skips_lock_when_clean_and_respects_nonblocking(self):
        import fcntl

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "state.json"
            target.write_text("{}")
            lock_path = root / ".state.json.lock"
            self.assertEqual(
                sweep_locked_stale_temp_siblings(target, lock_path=lock_path, keep_newer=True),
                [],
            )
            self.assertFalse(lock_path.exists())

            temp = root / ".state.json.58ihahrj.tmp"
            temp.write_text("partial")
            base = target.stat().st_mtime_ns
            os.utime(temp, ns=(base - 10**9, base - 10**9))
            with lock_path.open("a+") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                self.assertEqual(
                    sweep_locked_stale_temp_siblings(
                        target,
                        lock_path=lock_path,
                        keep_newer=True,
                        nonblocking=True,
                    ),
                    [],
                )
                self.assertTrue(temp.exists())
            removed = sweep_locked_stale_temp_siblings(
                target, lock_path=lock_path, keep_newer=True, nonblocking=True
            )
            self.assertEqual(removed, [temp])
            self.assertFalse(temp.exists())
            self.assertTrue(target.exists())

    def test_build_record_store_postgres_sweeps_legacy_json_stale_temps(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            json_path = root / "incidents_outbox.json"
            json_path.write_text("{}")
            base = json_path.stat().st_mtime_ns
            old_tmp = root / ".incidents_outbox.json.58ihahrj.tmp"
            old_tmp.write_text("old")
            os.utime(old_tmp, ns=(base - 10**9, base - 10**9))
            newer_tmp = root / ".incidents_outbox.json.abcd1234.tmp"
            newer_tmp.write_text("new")
            os.utime(newer_tmp, ns=(base + 10**9, base + 10**9))
            fake_pg = object()
            with mock.patch(
                "services.foundation.reliable_delivery.PostgresJsonOwnerStore",
                return_value=fake_pg,
            ):
                result = build_record_store(
                    backend="postgres",
                    dsn="postgresql://unused",
                    table_name="incident.incidents_outbox",
                    json_path=json_path,
                    owner_service="incident-svc",
                )
            self.assertIs(result, fake_pg)
            self.assertFalse(old_tmp.exists())
            self.assertTrue(newer_tmp.exists())
            self.assertTrue(json_path.exists())

    def test_removal_log_visible_at_default_unconfigured_log_level(self):
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "state.json"
            target.write_text("{}")
            base = target.stat().st_mtime_ns
            stale = root / ".state.json.58ihahrj.tmp"
            payload = "stale-payload-bytes"
            stale.write_text(payload)
            os.utime(stale, ns=(base - 10**9, base - 10**9))

            code = (
                "import logging\n"
                "from services.foundation.reliable_delivery import sweep_stale_temp_siblings\n"
                "assert logging.getLogger().handlers == []\n"
                "assert logging.getLogger().getEffectiveLevel() == logging.WARNING\n"
                f"removed = sweep_stale_temp_siblings({str(target)!r}, keep_newer=True)\n"
                f"assert [str(p) for p in removed] == [{str(stale)!r}]\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", code],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(stale.exists())
            self.assertIn(str(stale), proc.stderr)
            self.assertIn(f"({len(payload)} bytes)", proc.stderr)


if __name__ == "__main__":
    unittest.main()
