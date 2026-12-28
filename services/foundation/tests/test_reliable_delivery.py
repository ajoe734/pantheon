"""Atomic state-file helper: deterministic temp, cleanup, owner-scoped sweep."""

from __future__ import annotations

import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from services.foundation.reliable_delivery import (
    ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
    atomic_temp_path,
    atomic_write_guard,
    atomic_write_text,
    build_record_store,
    classify_json_object_file,
    extract_stale_temp_target,
    files_byte_identical,
    inspect_json_object_file,
    json_values_equal,
    sweep_locked_stale_temp_siblings,
    sweep_stale_temp_siblings,
    verify_json_object_entries,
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

    def test_atomic_write_guard_excludes_threads_and_processes_without_extra_files(self):
        import inspect
        import subprocess
        import sys
        import threading
        import services.foundation.reliable_delivery as rd_mod

        rd_file = os.path.abspath(rd_mod.__file__)

        def _func_line(fn, needle: str) -> int:
            lines, start = inspect.getsourcelines(fn)
            for offset, text in enumerate(lines):
                if needle in text:
                    return start + offset
            raise AssertionError(f"line {needle!r} not found in {fn.__name__}")

        l_replace = _func_line(atomic_write_text, "os.replace(temporary, target)")
        l_unlink = _func_line(atomic_write_text, "temporary.unlink(missing_ok=True)")

        # Cross-thread exclusion across os.replace and finally unlink
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "state.json"
            replace_paused = threading.Event()
            replace_resume = threading.Event()
            unlink_paused = threading.Event()
            unlink_resume = threading.Event()
            errors: list[BaseException] = []
            seen = {"replace": False, "unlink": False}

            def _trace(frame, event, _arg):
                if (
                    event == "line"
                    and os.path.abspath(frame.f_code.co_filename) == rd_file
                ):
                    if frame.f_lineno == l_replace and not seen["replace"]:
                        seen["replace"] = True
                        replace_paused.set()
                        replace_resume.wait(timeout=10.0)
                    elif frame.f_lineno == l_unlink and not seen["unlink"]:
                        seen["unlink"] = True
                        unlink_paused.set()
                        unlink_resume.wait(timeout=10.0)
                return _trace

            def _writer() -> None:
                sys.settrace(_trace)
                try:
                    atomic_write_text(target, "v1")
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)
                finally:
                    sys.settrace(None)

            t = threading.Thread(target=_writer)
            t.start()
            try:
                self.assertTrue(replace_paused.wait(timeout=10.0))
                with atomic_write_guard(target, blocking=False) as acquired:
                    self.assertFalse(acquired)
                replace_resume.set()

                self.assertTrue(unlink_paused.wait(timeout=10.0))
                with atomic_write_guard(target, blocking=False) as acquired:
                    self.assertFalse(acquired)
                unlink_resume.set()
            finally:
                replace_resume.set()
                unlink_resume.set()
                t.join(timeout=15.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(errors, [])
            self.assertTrue(seen["replace"] and seen["unlink"])
            with atomic_write_guard(target, blocking=False) as acquired:
                self.assertTrue(acquired)
            self.assertEqual(target.read_text(encoding="utf-8"), "v1")
            self.assertEqual(sorted(p.name for p in Path(d).iterdir()), ["state.json"])

        # Cross-process exclusion via real child subprocess
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "proc.json"
            holder_code = (
                "import sys\n"
                "from services.foundation.reliable_delivery import atomic_write_guard\n"
                f"with atomic_write_guard({str(target)!r}, blocking=True) as ok:\n"
                "    assert ok\n"
                "    sys.stdout.write('LOCKED\\n')\n"
                "    sys.stdout.flush()\n"
                "    sys.stdin.readline()\n"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", holder_code],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stdout is not None and proc.stdin is not None
                line = proc.stdout.readline().strip()
                self.assertEqual(line, "LOCKED")
                with atomic_write_guard(target, blocking=False) as acquired:
                    self.assertFalse(acquired)
                proc.stdin.write("\n")
                proc.stdin.flush()
                rc = proc.wait(timeout=10.0)
                self.assertEqual(rc, 0, proc.stderr.read() if proc.stderr else "")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)
            with atomic_write_guard(target, blocking=False) as acquired:
                self.assertTrue(acquired)
            self.assertEqual(list(Path(d).iterdir()), [])

        # Missing parent directory fails closed without creating it
        with tempfile.TemporaryDirectory() as d:
            missing_dir = Path(d) / "does-not-exist"
            with atomic_write_guard(missing_dir / "x.json", blocking=False) as acquired:
                self.assertFalse(acquired)
            self.assertFalse(missing_dir.exists())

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


class StreamingJsonAndReclaimTest(unittest.TestCase):
    def test_inspect_json_object_file_edge_cases(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            cases = {
                "empty.json": b"",
                "whitespace.json": b"  \t\r\n  ",
                "truncated_obj.json": b'{"a": {"b": 1}',
                "truncated_str.json": b'{"a": "hello',
                "truncated_esc.json": b'{"a": "hello\\',
                "bad_esc.json": b'{"a": "\\x20"}',
                "bad_unicode.json": b'{"a": "\\u12zz"}',
                "ctrl_char.json": b'{"a": "line\nbreak"}',
                "trailing_comma_obj.json": b'{"a": 1,}',
                "trailing_comma_arr.json": b'{"a": [1,]}',
                "leading_zero.json": b'{"a": 01}',
                "nan_val.json": b'{"a": NaN}',
                "inf_val.json": b'{"a": Infinity}',
                "trailing_token.json": b'{"a": 1} extra',
                "bad_utf8.json": b'{"a": "\xff\xfe"}',
                "array_root.json": b'[1, 2, 3]',
            }
            for fname, content in cases.items():
                p = root / fname
                p.write_bytes(content)
                self.assertEqual(classify_json_object_file(p), "invalid", fname)

            # Valid object split across multiple 64 KiB chunks including escape & number boundaries
            big_val = "x" * 65530 + '\\"\\u0041' + "y" * 65540
            chunked = root / "chunked.json"
            chunked.write_text(
                f'{{"k1":{{"v":"{big_val}","n":-12.34e+5,"ok":true,"f":false,"z":null}},"k2":{{}}}}',
                encoding="utf-8",
            )
            info = inspect_json_object_file(
                chunked,
                collect_top_level_keys=True,
                require_object_values=True,
            )
            self.assertEqual(info["status"], "valid")
            self.assertEqual(info["keys"], ["k1", "k2"])
            self.assertFalse(info["has_duplicate_keys"])
            self.assertTrue(info["all_values_objects"])

            # Non-object top-level value flagged
            mixed = root / "mixed.json"
            mixed.write_text('{"a": {}, "b": [1]}', encoding="utf-8")
            mixed_info = inspect_json_object_file(
                mixed, collect_top_level_keys=True, require_object_values=True
            )
            self.assertEqual(mixed_info["status"], "valid")
            self.assertFalse(mixed_info["all_values_objects"])

            # Duplicate top-level key flagged
            dup = root / "dup.json"
            dup.write_text('{"a": {}, "a": {}}', encoding="utf-8")
            dup_info = inspect_json_object_file(
                dup, collect_top_level_keys=True, require_object_values=True
            )
            self.assertEqual(dup_info["status"], "valid")
            self.assertTrue(dup_info["has_duplicate_keys"])

            # Depth cap fails closed as unreadable
            deep = root / "deep.json"
            deep.write_text('{"a":' + "[" * 300 + "]" * 300 + "}", encoding="utf-8")
            self.assertEqual(classify_json_object_file(deep), "unreadable")

            # Symlink refused as unreadable
            link = root / "link.json"
            link.symlink_to(chunked)
            self.assertEqual(classify_json_object_file(link), "unreadable")
            self.assertFalse(files_byte_identical(link, chunked))
            self.assertTrue(files_byte_identical(chunked, chunked))

            # Outbox inspection: empty vs non-empty pending vs duplicate pending
            ob_empty = root / "ob_empty.json"
            ob_empty.write_text(
                '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                '"chains":{"c1":{"data":"' + ("z" * 200_000) + '"}},"pending":[]}',
                encoding="utf-8",
            )
            ob_info = inspect_json_object_file(ob_empty, inspect_outbox_pending=True)
            self.assertEqual(ob_info["status"], "valid")
            self.assertEqual(ob_info["schema_version"], "paper_lifecycle_telemetry_outbox.v1")
            self.assertTrue(ob_info["pending_empty"])
            self.assertFalse(ob_info["has_duplicate_keys"])

            ob_nonempty = root / "ob_nonempty.json"
            ob_nonempty.write_text(
                '{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":[{"id":"e1"}]}',
                encoding="utf-8",
            )
            ne_info = inspect_json_object_file(ob_nonempty, inspect_outbox_pending=True)
            self.assertEqual(ne_info["status"], "valid")
            self.assertFalse(ne_info["pending_empty"])

            ob_dup = root / "ob_dup.json"
            ob_dup.write_text(
                '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                '"pending":[{"id":"e1"}],"pending":[]}',
                encoding="utf-8",
            )
            dup_ob_info = inspect_json_object_file(ob_dup, inspect_outbox_pending=True)
            self.assertTrue(dup_ob_info["has_duplicate_keys"])
            self.assertFalse(dup_ob_info["pending_empty"])

            # Duplicate non-schema/non-pending top-level keys (both orders + escaped + other field)
            for fname, payload in (
                (
                    "ob_dup_chains_before.json",
                    '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                    '"chains":{"j1":{"event_id":"e1"}},"chains":{},"pending":[]}',
                ),
                (
                    "ob_dup_chains_after.json",
                    '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                    '"pending":[],"chains":{"j1":{"event_id":"e1"}},"chains":{}}',
                ),
                (
                    "ob_dup_chains_escaped.json",
                    '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                    '"chains":{"j1":{"event_id":"e1"}},"ch\\u0061ins":{},"pending":[]}',
                ),
                (
                    "ob_dup_next_admission.json",
                    '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                    '"next_admission_no":5,"next_admission_no":1,"pending":[]}',
                ),
            ):
                p = root / fname
                p.write_text(payload, encoding="utf-8")
                info_dup = inspect_json_object_file(p, inspect_outbox_pending=True)
                self.assertEqual(info_dup["status"], "valid", fname)
                self.assertTrue(info_dup["has_duplicate_keys"], fname)
                self.assertFalse(info_dup["pending_empty"], fname)

            # Bounded top-level key tracking fails closed as unreadable in inspect_outbox_pending mode
            ob_many_keys = root / "ob_many_keys.json"
            extra = ",".join(f'"k{i}":0' for i in range(1030))
            ob_many_keys.write_text(
                f'{{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":[],{extra}}}',
                encoding="utf-8",
            )
            many_info = inspect_json_object_file(ob_many_keys, inspect_outbox_pending=True)
            self.assertEqual(many_info["status"], "unreadable")
            self.assertFalse(many_info["pending_empty"])

            ob_small_cap = root / "ob_small_cap.json"
            ob_small_cap.write_text(
                '{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":[],'
                '"a":1,"b":2,"c":3,"d":4}',
                encoding="utf-8",
            )
            small_cap_info = inspect_json_object_file(
                ob_small_cap, inspect_outbox_pending=True, max_keys=5
            )
            self.assertEqual(small_cap_info["status"], "unreadable")
            self.assertFalse(small_cap_info["pending_empty"])

            ob_long_key = root / "ob_long_key.json"
            ob_long_key.write_text(
                f'{{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":[],"{("x" * 4100)}":1}}',
                encoding="utf-8",
            )
            long_key_info = inspect_json_object_file(ob_long_key, inspect_outbox_pending=True)
            self.assertEqual(long_key_info["status"], "unreadable")
            self.assertFalse(long_key_info["pending_empty"])

            ob_key_bytes = root / "ob_key_bytes.json"
            big_keys = ",".join(f'"k{i:03d}_{"z" * 2000}":0' for i in range(40))
            ob_key_bytes.write_text(
                f'{{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":[],{big_keys}}}',
                encoding="utf-8",
            )
            key_bytes_info = inspect_json_object_file(ob_key_bytes, inspect_outbox_pending=True)
            self.assertEqual(key_bytes_info["status"], "unreadable")
            self.assertFalse(key_bytes_info["pending_empty"])

            # Combined collect_top_level_keys + inspect_outbox_pending on unique & duplicate outboxes
            combo_clean = inspect_json_object_file(
                ob_empty, collect_top_level_keys=True, inspect_outbox_pending=True
            )
            self.assertEqual(combo_clean["status"], "valid")
            self.assertEqual(combo_clean["keys"], ["schema_version", "chains", "pending"])
            self.assertFalse(combo_clean["has_duplicate_keys"])
            self.assertTrue(combo_clean["pending_empty"])

            combo_dup = inspect_json_object_file(
                root / "ob_dup_chains_after.json",
                collect_top_level_keys=True,
                inspect_outbox_pending=True,
            )
            self.assertEqual(combo_dup["status"], "valid")
            self.assertTrue(combo_dup["has_duplicate_keys"])
            self.assertFalse(combo_dup["pending_empty"])
            self.assertEqual(combo_dup["keys"], ["schema_version", "pending", "chains"])

    def test_extract_stale_temp_target(self):
        import re

        pat = re.compile(
            r"^[A-Za-z0-9._-]+-[0-9a-f]{12}\.json(?:\.lifecycle-outbox\.json(?:\.member-books\.json)?)?$"
        )
        base = "rb-f1a24f4787b54d8285ebd7426e6c2f71-b3128d498c84.json.lifecycle-outbox.json"
        self.assertEqual(extract_stale_temp_target(f"{base}.{uuid.uuid4().hex}.tmp", pat), base)
        self.assertEqual(extract_stale_temp_target(f".{base}.4242.{uuid.uuid4().hex}.tmp", pat), base)
        self.assertEqual(extract_stale_temp_target(f".{base}.ab12_c34.tmp", pat), base)
        self.assertEqual(extract_stale_temp_target(f"{base}.tmp", pat), base)
        self.assertIsNone(extract_stale_temp_target(f"paper-account-{'a'*64}.json.tmp", pat))
        self.assertIsNone(extract_stale_temp_target("foreign.json.tmp", pat))
        self.assertIsNone(extract_stale_temp_target(f"{base}.bak", pat))

    def test_sweep_reclaim_corrupt_and_identical_respects_age_and_valid_diff(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            now_ns = 1_800_000_000 * 10**9
            day_ns = int(ORPHAN_STALE_TEMP_MIN_AGE_SECONDS) * 10**9
            target = root / "state.json"
            target.write_text('{"k": {"v": 1}}', encoding="utf-8")
            os.utime(target, ns=(now_ns - 3 * day_ns, now_ns - 3 * day_ns))

            corrupt_old = root / f".state.json.{uuid.uuid4().hex}.tmp"
            corrupt_old.write_text('{"k": {"v": 1', encoding="utf-8")
            os.utime(corrupt_old, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

            identical_old = root / f".state.json.{uuid.uuid4().hex}.tmp"
            identical_old.write_text('{"k": {"v": 1}}', encoding="utf-8")
            os.utime(identical_old, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

            corrupt_recent = root / f".state.json.{uuid.uuid4().hex}.tmp"
            corrupt_recent.write_text('{"k": ', encoding="utf-8")
            os.utime(corrupt_recent, ns=(now_ns - day_ns // 2, now_ns - day_ns // 2))

            valid_diff_old = root / f".state.json.{uuid.uuid4().hex}.tmp"
            valid_diff_old.write_text('{"k": {"v": 2}}', encoding="utf-8")
            os.utime(valid_diff_old, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

            link_target = root / "outside"
            link_target.write_text("keep")
            link = root / f".state.json.{uuid.uuid4().hex}.tmp"
            link.symlink_to(link_target)

            kept: list[Path] = []
            removed = sweep_stale_temp_siblings(
                target,
                keep_newer=True,
                kept=kept,
                reclaim_corrupt_older_than_seconds=ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
                now_ns=now_ns,
            )
            self.assertEqual(set(removed), {corrupt_old, identical_old})
            self.assertEqual(set(kept), {corrupt_recent, valid_diff_old})
            self.assertTrue(target.exists())
            self.assertTrue(link.is_symlink() and link_target.read_text() == "keep")

            # Absent real target: >24h corrupt removed, valid differing kept.
            absent_target = root / "absent.json"
            absent_corrupt = root / f"absent.json.{uuid.uuid4().hex}.tmp"
            absent_corrupt.write_text('{"half":', encoding="utf-8")
            os.utime(absent_corrupt, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))
            absent_valid = root / f"absent.json.{uuid.uuid4().hex}.tmp"
            absent_valid.write_text('{"saved": {"a": 1}}', encoding="utf-8")
            os.utime(absent_valid, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))
            kept2: list[Path] = []
            removed2 = sweep_stale_temp_siblings(
                absent_target,
                keep_newer=True,
                kept=kept2,
                reclaim_corrupt_older_than_seconds=ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
                now_ns=now_ns,
            )
            self.assertEqual(removed2, [absent_corrupt])
            self.assertEqual(kept2, [absent_valid])


class PaperPerformanceRetiredTempSweepTest(unittest.TestCase):
    def test_retired_outbox_orphan_and_empty_pending_sweep_preserves_protected(self):
        from services.paper_fleet_reconciler.paper_fleet_reconciler import (
            PaperFleetReconciler,
            _binding_state_filename,
            paper_account_state_filename,
        )

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            now_ns = 1_800_000_000 * 10**9
            day_ns = int(ORPHAN_STALE_TEMP_MIN_AGE_SECONDS) * 10**9
            reconciler = PaperFleetReconciler(
                performance_state_root=str(root),
                poll_interval_seconds=999,
            )

            # 1. Retired binding with real file present and >24h newer corrupt temp
            r1 = "rb-11111111111141118111111111111111-aabbccddeeff.json.lifecycle-outbox.json"
            r1_real = root / r1
            r1_real.write_text('{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":[]}')
            os.utime(r1_real, ns=(now_ns - 3 * day_ns, now_ns - 3 * day_ns))
            r1_corrupt = root / f"{r1}.{uuid.uuid4().hex}.tmp"
            r1_corrupt.write_text('{"schema_version":"paper_lifecycle_telemetry_outbox.v1","chains":{"a":')
            os.utime(r1_corrupt, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

            # 2. Retired binding with ABSENT real file and >24h valid empty-pending temp
            r2 = "rb-22222222222242228222222222222222-112233445566.json.lifecycle-outbox.json"
            r2_empty = root / f"{r2}.{uuid.uuid4().hex}.tmp"
            r2_empty.write_text(
                '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                '"chains":{"j1":{"event_id":"1"}},"pending":[]}'
            )
            os.utime(r2_empty, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

            # 3. Retired binding with ABSENT real file and >24h corrupt temp
            r3 = "rb-33333333333343338333333333333333-665544332211.json.lifecycle-outbox.json"
            r3_corrupt = root / f"{r3}.{uuid.uuid4().hex}.tmp"
            r3_corrupt.write_text("{truncated")
            os.utime(r3_corrupt, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

            # 4. Retired binding with >24h valid NON-EMPTY pending -> MUST KEEP
            r4 = "rb-44444444444444448444444444444444-deadbeef0000.json.lifecycle-outbox.json"
            r4_pending = root / f"{r4}.{uuid.uuid4().hex}.tmp"
            r4_pending.write_text(
                '{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":[{"event_id":"e1"}]}'
            )
            os.utime(r4_pending, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

            # 5. Retired binding with recent (<=24h) corrupt temp -> MUST KEEP
            r5 = "rb-55555555555545558555555555555555-cafebabe0000.json.lifecycle-outbox.json"
            r5_recent = root / f"{r5}.{uuid.uuid4().hex}.tmp"
            r5_recent.write_text("{partial")
            os.utime(r5_recent, ns=(now_ns - day_ns // 2, now_ns - day_ns // 2))

            # 6. Active, desired, paused (protected_ids), paper-account-*, foreign, symlink -> MUST KEEP
            active_binding = {
                "binding_id": "rb-active",
                "tenant_id": "default",
                "deployment_mode": "paper",
                "capital_pool_id": "pool-1",
                "persona_capital_binding_id": "pcb-1",
                "runtime_id": "rt-1",
                "artifact_id": "art-1",
                "artifact_version": "1",
                "plan_id": "plan-1",
            }
            active_tmp = root / f"{_binding_state_filename('rb-active')}.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            active_tmp.write_text("{corrupt")
            os.utime(active_tmp, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

            paused_tmp = root / f"{_binding_state_filename('rb-paused')}.lifecycle-outbox.json.{uuid.uuid4().hex}.tmp"
            paused_tmp.write_text("{corrupt")
            os.utime(paused_tmp, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

            acct_tmp = root / f"{paper_account_state_filename(active_binding)}.{uuid.uuid4().hex}.tmp"
            acct_tmp.write_text("{corrupt")
            os.utime(acct_tmp, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

            foreign_tmp = root / f"other.json.{uuid.uuid4().hex}.tmp"
            foreign_tmp.write_text("{corrupt")
            os.utime(foreign_tmp, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

            link = root / f"{r1}.{'a' * 32}.tmp"
            link.symlink_to(r1_real)

            # 7. Newer empty real outbox + 1h / 48h pending=1 temp -> BOTH MUST KEEP
            r7 = "rb-77777777777747778777777777777777-1234567890ab.json.lifecycle-outbox.json"
            r7_real = root / r7
            r7_real.write_text('{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":[]}')
            os.utime(r7_real, ns=(now_ns, now_ns))
            r7_recent_pending = root / f"{r7}.{uuid.uuid4().hex}.tmp"
            r7_recent_pending.write_text(
                '{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":[{"event_id":"e1"}]}'
            )
            os.utime(r7_recent_pending, ns=(now_ns - 3600 * 10**9, now_ns - 3600 * 10**9))
            r7_old_pending = root / f"{r7}.{uuid.uuid4().hex}.tmp"
            r7_old_pending.write_text(
                '{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":[{"event_id":"e2"}]}'
            )
            os.utime(r7_old_pending, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

            # 8. 48h unknown-schema outbox temp and 1h empty-pending outbox temp -> BOTH MUST KEEP
            r8 = "rb-88888888888848888888888888888888-abcdef012345.json.lifecycle-outbox.json"
            r8_unknown = root / f"{r8}.{uuid.uuid4().hex}.tmp"
            r8_unknown.write_text('{"foo":"bar"}')
            os.utime(r8_unknown, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))
            r8_recent_empty = root / f"{r8}.{uuid.uuid4().hex}.tmp"
            r8_recent_empty.write_text(
                '{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":[]}'
            )
            os.utime(r8_recent_empty, ns=(now_ns - 3600 * 10**9, now_ns - 3600 * 10**9))

            removed = reconciler._sweep_inactive_binding_stale_temps(
                desired_bindings={"rb-active": active_binding},
                active_ids={"rb-active"},
                protected_ids={"rb-paused"},
                now_ns=now_ns,
            )
            self.assertEqual(set(removed), {r1_corrupt, r2_empty, r3_corrupt})
            self.assertTrue(r1_real.exists())
            self.assertTrue(r4_pending.exists())
            self.assertTrue(r5_recent.exists())
            self.assertTrue(r7_real.exists())
            self.assertTrue(r7_recent_pending.exists())
            self.assertTrue(r7_old_pending.exists())
            self.assertTrue(r8_unknown.exists())
            self.assertTrue(r8_recent_empty.exists())
            self.assertTrue(active_tmp.exists())
            self.assertTrue(paused_tmp.exists())
            self.assertTrue(acct_tmp.exists())
            self.assertTrue(foreign_tmp.exists())
            self.assertTrue(link.is_symlink())


class JsonValueEqualityAndBatchVerifyTest(unittest.TestCase):
    def test_json_values_equal(self):
        self.assertTrue(json_values_equal({"a": 1, "b": [2.0, {"c": True}]}, {"a": 1.0, "b": [2, {"c": True}]}))
        self.assertFalse(json_values_equal(True, 1))
        self.assertFalse(json_values_equal(False, 0))
        self.assertFalse(json_values_equal({"a": True}, {"a": 1}))
        self.assertFalse(json_values_equal([1, 2], [1, 2, 3]))
        self.assertFalse(json_values_equal({"a": 1}, {"a": 2}))

    def test_verify_json_object_entries_cases(self):
        import json

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)

            # Multi-batch verified
            multi = root / "multi.json"
            data = {f"k{i}": {"i": i, "ok": True} for i in range(5)}
            multi.write_text(json.dumps(data), encoding="utf-8")
            seen_batches: list[int] = []

            def _ok(batch):
                seen_batches.append(len(batch))
                return all(data[k] == v for k, v in batch)

            st = os.stat(multi)
            self.assertEqual(
                verify_json_object_entries(multi, _ok, expected_stat=st, batch_size=2),
                ("verified", 5),
            )
            self.assertEqual(seen_batches, [2, 2, 1])

            # Mismatch short-circuit
            self.assertEqual(
                verify_json_object_entries(
                    multi, lambda batch: batch[0][0] == "k0", batch_size=2
                ),
                ("mismatch", 2),
            )

            # Duplicate top-level key
            dup_top = root / "dup_top.json"
            dup_top.write_text('{"a":{"x":1},"a":{"x":1}}', encoding="utf-8")
            self.assertEqual(
                verify_json_object_entries(dup_top, lambda _b: True),
                ("duplicate_key", 0),
            )

            # Duplicate nested key
            dup_nested = root / "dup_nested.json"
            dup_nested.write_text('{"a":{"x":1,"x":2}}', encoding="utf-8")
            self.assertEqual(
                verify_json_object_entries(dup_nested, lambda _b: True),
                ("duplicate_key", 0),
            )

            # NaN rejected
            nan_file = root / "nan.json"
            nan_file.write_text('{"a":{"x":NaN}}', encoding="utf-8")
            self.assertEqual(
                verify_json_object_entries(nan_file, lambda _b: True),
                ("invalid", 0),
            )

            # max_record_bytes cap
            self.assertEqual(
                verify_json_object_entries(multi, lambda _b: True, max_record_bytes=5),
                ("limit_exceeded", 0),
            )

            # max_keys cap
            self.assertEqual(
                verify_json_object_entries(multi, lambda _b: True, max_keys=3),
                ("limit_exceeded", 0),
            )

            # expected_stat changed detection
            other = root / "other.json"
            other.write_text('{"a":{"x":1}}', encoding="utf-8")
            self.assertEqual(
                verify_json_object_entries(multi, lambda _b: True, expected_stat=os.stat(other)),
                ("changed", 0),
            )

            # Symlink refused
            link = root / "link.json"
            link.symlink_to(multi)
            self.assertEqual(
                verify_json_object_entries(link, lambda _b: True),
                ("unreadable", 0),
            )

    def test_inspect_and_classify_concatenated_objects(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for fname, payload in (
                (
                    "newline.json",
                    '{"e1":{"evaluation_id":"e1","status":"stale"}}\n'
                    '{"e2":{"evaluation_id":"e2"},"e1":{"evaluation_id":"e1","status":"fresh"}}',
                ),
                (
                    "whitespace.json",
                    '{"e1":{"evaluation_id":"e1"}} \t\r\n {"e2":{"evaluation_id":"e2"}}',
                ),
                (
                    "adjacent.json",
                    '{"e1":{"evaluation_id":"e1"}}{"e2":{"evaluation_id":"e2"}}',
                ),
            ):
                p = root / fname
                p.write_text(payload, encoding="utf-8")
                self.assertEqual(classify_json_object_file(p), "invalid", fname)
                self.assertEqual(
                    classify_json_object_file(p, allow_concatenated_objects=True),
                    "valid",
                    fname,
                )
                info = inspect_json_object_file(
                    p,
                    collect_top_level_keys=True,
                    require_object_values=True,
                    allow_concatenated_objects=True,
                )
                self.assertEqual(info["status"], "valid", fname)
                self.assertEqual(info["document_count"], 2, fname)
                self.assertTrue(info["all_values_objects"], fname)
                self.assertFalse(info["has_duplicate_keys"], fname)
                self.assertEqual(info["keys"], ["e1", "e2"], fname)

            # Truly truncated / malformed multi-doc inputs remain invalid
            for fname, payload in (
                ("truncated_single.json", '{"e1":{"evaluation_id":"e1"'),
                ("truncated_second_token.json", '{"e1":{}}\n{"e2":{"a":1'),
                ("truncated_second_inner_brace.json", '{"e1":{}}\n{"e2":{"a":1}'),
                ("trailing_garbage.json", '{"e1":{}}\ngarbage'),
                ("comma_between_docs.json", '{"e1":{}},{"e2":{}}'),
                ("array_second_doc.json", '{"e1":{}}\n[1,2]'),
            ):
                p = root / fname
                p.write_text(payload, encoding="utf-8")
                self.assertEqual(
                    classify_json_object_file(p, allow_concatenated_objects=True),
                    "invalid",
                    fname,
                )

            # Non-object value in second doc flagged
            non_obj = root / "non_obj.json"
            non_obj.write_text('{"e1":{}}\n{"e2":"bad"}', encoding="utf-8")
            non_obj_info = inspect_json_object_file(
                non_obj,
                require_object_values=True,
                allow_concatenated_objects=True,
            )
            self.assertEqual(non_obj_info["status"], "valid")
            self.assertFalse(non_obj_info["all_values_objects"])
            self.assertEqual(non_obj_info["document_count"], 2)

            # Outbox single-doc metadata cleared on multi-doc
            multi_ob = root / "multi_ob.json"
            multi_ob.write_text(
                '{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":[]}\n'
                '{"schema_version":"other","pending":[1]}',
                encoding="utf-8",
            )
            ob_info = inspect_json_object_file(
                multi_ob,
                inspect_outbox_pending=True,
                allow_concatenated_objects=True,
            )
            self.assertEqual(ob_info["status"], "valid")
            self.assertEqual(ob_info["document_count"], 2)
            self.assertIsNone(ob_info["schema_version"])
            self.assertFalse(ob_info["pending_empty"])

    def test_verify_json_object_entries_concatenated_last_wins(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)

            def _make_verifier(expected: dict[str, dict]):
                def _check(batch):
                    return all(
                        k in expected and json_values_equal(v, expected[k])
                        for k, v in batch
                    )
                return _check

            # Cross-doc duplicate ID: last document wins
            concat = root / "concat.json"
            concat.write_text(
                '{"e1":{"evaluation_id":"e1","status":"stale"}}\n'
                '{"e2":{"evaluation_id":"e2"},"e1":{"evaluation_id":"e1","status":"fresh"}}',
                encoding="utf-8",
            )
            self.assertEqual(
                verify_json_object_entries(
                    concat,
                    _make_verifier({"e1": {"evaluation_id": "e1", "status": "fresh"}, "e2": {"evaluation_id": "e2"}}),
                    allow_concatenated_objects=True,
                    batch_size=1,
                ),
                ("verified", 2),
            )
            # Rejects stale earlier value or missing key
            self.assertEqual(
                verify_json_object_entries(
                    concat,
                    _make_verifier({"e1": {"evaluation_id": "e1", "status": "stale"}, "e2": {"evaluation_id": "e2"}}),
                    allow_concatenated_objects=True,
                )[0],
                "mismatch",
            )
            self.assertEqual(
                verify_json_object_entries(
                    concat,
                    _make_verifier({"e1": {"evaluation_id": "e1", "status": "fresh"}}),
                    allow_concatenated_objects=True,
                )[0],
                "mismatch",
            )

            # Reverse order: fresh then stale -> stale wins
            rev = root / "rev.json"
            rev.write_text(
                '{"e1":{"evaluation_id":"e1","status":"fresh"}}\n'
                '{"e1":{"evaluation_id":"e1","status":"stale"}}',
                encoding="utf-8",
            )
            self.assertEqual(
                verify_json_object_entries(
                    rev,
                    _make_verifier({"e1": {"evaluation_id": "e1", "status": "fresh"}}),
                    allow_concatenated_objects=True,
                )[0],
                "mismatch",
            )
            self.assertEqual(
                verify_json_object_entries(
                    rev,
                    _make_verifier({"e1": {"evaluation_id": "e1", "status": "stale"}}),
                    allow_concatenated_objects=True,
                ),
                ("verified", 1),
            )

            # Adjacent }{ without whitespace
            adj = root / "adj.json"
            adj.write_text('{"e1":{"v":1}}{"e2":{"v":2}}', encoding="utf-8")
            self.assertEqual(
                verify_json_object_entries(
                    adj,
                    _make_verifier({"e1": {"v": 1}, "e2": {"v": 2}}),
                    allow_concatenated_objects=True,
                ),
                ("verified", 2),
            )

            # Intra-doc duplicate key in doc 0 or doc 1 fails closed
            dup0 = root / "dup0.json"
            dup0.write_text('{"e1":{"v":1},"e1":{"v":2}}\n{"e2":{"v":3}}', encoding="utf-8")
            self.assertEqual(
                verify_json_object_entries(dup0, lambda _b: True, allow_concatenated_objects=True),
                ("duplicate_key", 0),
            )
            dup1 = root / "dup1.json"
            dup1.write_text('{"e1":{"v":1}}\n{"e2":{"v":2},"e2":{"v":3}}', encoding="utf-8")
            self.assertEqual(
                verify_json_object_entries(dup1, lambda _b: True, allow_concatenated_objects=True),
                ("duplicate_key", 0),
            )

            # Overridden doc 0 entry with duplicate nested key or NaN still fails closed
            nested_dup = root / "nested_dup.json"
            nested_dup.write_text('{"e1":{"x":1,"x":2}}\n{"e1":{"x":3}}', encoding="utf-8")
            self.assertEqual(
                verify_json_object_entries(nested_dup, lambda _b: True, allow_concatenated_objects=True),
                ("duplicate_key", 0),
            )
            nan_doc0 = root / "nan_doc0.json"
            nan_doc0.write_text('{"e1":{"x":NaN}}\n{"e1":{"x":1}}', encoding="utf-8")
            self.assertEqual(
                verify_json_object_entries(nan_doc0, lambda _b: True, allow_concatenated_objects=True),
                ("invalid", 0),
            )

            # max_key_index_bytes cap enforced
            self.assertEqual(
                verify_json_object_entries(
                    concat,
                    lambda _b: True,
                    allow_concatenated_objects=True,
                    max_key_index_bytes=3,
                ),
                ("limit_exceeded", 0),
            )

    def test_sweep_preserves_concatenated_maps_when_allowed(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            now_ns = 1_800_000_000 * 10**9
            day_ns = int(ORPHAN_STALE_TEMP_MIN_AGE_SECONDS) * 10**9
            payload = (
                '{"e1":{"evaluation_id":"e1","status":"stale"}}\n'
                '{"e2":{"evaluation_id":"e2"},"e1":{"evaluation_id":"e1","status":"fresh"}}'
            )

            for case_name, create_older_target in (("absent_target", False), ("older_target", True)):
                case_dir = root / case_name
                case_dir.mkdir()
                target = case_dir / "drift_evaluations.json"
                if create_older_target:
                    target.write_text("{}", encoding="utf-8")
                    os.utime(target, ns=(now_ns - 3 * day_ns, now_ns - 3 * day_ns))
                concat_tmp = case_dir / ".drift_evaluations.json.abcdef12.tmp"
                concat_tmp.write_text(payload, encoding="utf-8")
                os.utime(concat_tmp, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))
                trunc_single = case_dir / ".drift_evaluations.json.11111111.tmp"
                trunc_single.write_text('{"e1":{"evaluation_id":"e1"', encoding="utf-8")
                os.utime(trunc_single, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))
                trunc_second = case_dir / ".drift_evaluations.json.22222222.tmp"
                trunc_second.write_text('{"e1":{}}\n{"e2":{"a":1', encoding="utf-8")
                os.utime(trunc_second, ns=(now_ns - 2 * day_ns, now_ns - 2 * day_ns))

                kept: list[Path] = []
                removed = sweep_stale_temp_siblings(
                    target,
                    keep_newer=True,
                    kept=kept,
                    reclaim_corrupt_older_than_seconds=ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
                    allow_concatenated_objects=True,
                    now_ns=now_ns,
                )
                self.assertEqual(set(removed), {trunc_single, trunc_second}, case_name)
                self.assertEqual(kept, [concat_tmp], case_name)
                self.assertTrue(concat_tmp.exists(), case_name)
                if create_older_target:
                    self.assertEqual(target.read_text(encoding="utf-8"), "{}", case_name)

    def test_sweep_reclaim_enforces_age_and_content_regardless_of_mtime_order(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            now_ns = 1_800_000_000 * 10**9
            hour_ns = 3600 * 10**9
            day_ns = int(ORPHAN_STALE_TEMP_MIN_AGE_SECONDS) * 10**9
            concat_payload = (
                '{"e1":{"evaluation_id":"e1","status":"stale"}}\n'
                '{"e2":{"evaluation_id":"e2"},"e1":{"evaluation_id":"e1","status":"fresh"}}'
            )

            # Opt-in age/content mode: equal-mtime and newer targets never bypass gate.
            for case_name, target_age_ns in (
                ("equal_1h", hour_ns),
                ("newer_0h", 0),
                ("equal_48h", 48 * hour_ns),
                ("newer_1h_vs_48h", hour_ns),
            ):
                case_dir = root / case_name
                case_dir.mkdir()
                target = case_dir / "drift_evaluations.json"
                real_text = '{"e1":{"evaluation_id":"e1"}}'
                target.write_text(real_text, encoding="utf-8")
                os.utime(target, ns=(now_ns - target_age_ns, now_ns - target_age_ns))

                temp_age_ns = 48 * hour_ns if "48h" in case_name else hour_ns
                valid_diff = case_dir / ".drift_evaluations.json.11111111.tmp"
                valid_diff.write_text('{"e1":{"evaluation_id":"e1"},"e2":{"evaluation_id":"e2"}}', encoding="utf-8")
                os.utime(valid_diff, ns=(now_ns - temp_age_ns, now_ns - temp_age_ns))

                concat_tmp = case_dir / ".drift_evaluations.json.22222222.tmp"
                concat_tmp.write_text(concat_payload, encoding="utf-8")
                os.utime(concat_tmp, ns=(now_ns - temp_age_ns, now_ns - temp_age_ns))

                identical = case_dir / ".drift_evaluations.json.33333333.tmp"
                identical.write_text(real_text, encoding="utf-8")
                os.utime(identical, ns=(now_ns - temp_age_ns, now_ns - temp_age_ns))

                trunc_single = case_dir / ".drift_evaluations.json.44444444.tmp"
                trunc_single.write_text('{"e1":{"evaluation_id":"e1"', encoding="utf-8")
                os.utime(trunc_single, ns=(now_ns - temp_age_ns, now_ns - temp_age_ns))

                trunc_second = case_dir / ".drift_evaluations.json.55555555.tmp"
                trunc_second.write_text('{"e1":{}}\n{"e2":{"a":1', encoding="utf-8")
                os.utime(trunc_second, ns=(now_ns - temp_age_ns, now_ns - temp_age_ns))

                kept: list[Path] = []
                removed = sweep_stale_temp_siblings(
                    target,
                    keep_newer=True,
                    kept=kept,
                    reclaim_corrupt_older_than_seconds=ORPHAN_STALE_TEMP_MIN_AGE_SECONDS,
                    allow_concatenated_objects=True,
                    now_ns=now_ns,
                )
                if temp_age_ns <= day_ns:
                    self.assertEqual(removed, [], case_name)
                    self.assertEqual(
                        set(kept),
                        {valid_diff, concat_tmp, identical, trunc_single, trunc_second},
                        case_name,
                    )
                else:
                    self.assertEqual(
                        set(removed),
                        {identical, trunc_single, trunc_second},
                        case_name,
                    )
                    self.assertEqual(set(kept), {valid_diff, concat_tmp}, case_name)
                self.assertEqual(target.read_text(encoding="utf-8"), real_text, case_name)

            # Default mode (reclaim_corrupt_older_than_seconds=None): equal-mtime and older temps still removed immediately.
            default_dir = root / "default_mode"
            default_dir.mkdir()
            d_target = default_dir / "state.json"
            d_target.write_text('{"e1":{}}', encoding="utf-8")
            os.utime(d_target, ns=(now_ns - hour_ns, now_ns - hour_ns))
            d_equal = default_dir / ".state.json.aaaaaaaa.tmp"
            d_equal.write_text('{"e1":{},"e2":{}}', encoding="utf-8")
            os.utime(d_equal, ns=(now_ns - hour_ns, now_ns - hour_ns))
            d_older = default_dir / ".state.json.bbbbbbbb.tmp"
            d_older.write_text('{"e1":{},"e3":{}}', encoding="utf-8")
            os.utime(d_older, ns=(now_ns - 2 * hour_ns, now_ns - 2 * hour_ns))
            d_newer = default_dir / ".state.json.cccccccc.tmp"
            d_newer.write_text('{"e1":{},"e4":{}}', encoding="utf-8")
            os.utime(d_newer, ns=(now_ns, now_ns))

            removed_default = sweep_stale_temp_siblings(d_target, keep_newer=True)
            self.assertEqual(set(removed_default), {d_equal, d_older})
            self.assertTrue(d_newer.exists())
            self.assertTrue(d_target.exists())

    def test_surrogate_pairs_and_lone_surrogates_in_json_helpers(self):
        import json

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)

            # 1. Valid surrogate pair key (json.dumps escapes rocket emoji as \ud83d\ude80)
            pair_ob = root / "pair_ob.json"
            pair_ob.write_text(
                json.dumps(
                    {
                        "schema_version": "unknown",
                        "pending": [{"id": "p1"}],
                        "🚀": 1,
                    },
                    ensure_ascii=True,
                ),
                encoding="utf-8",
            )
            info = inspect_json_object_file(
                pair_ob, collect_top_level_keys=True, inspect_outbox_pending=True
            )
            self.assertEqual(info["status"], "valid")
            self.assertEqual(info["schema_version"], "unknown")
            self.assertFalse(info["pending_empty"])
            self.assertFalse(info["has_duplicate_keys"])
            self.assertEqual(info["keys"], ["schema_version", "pending", "🚀"])

            # 2. Surrogate pair straddling a 4096-byte chunk boundary
            chunk_ob = root / "chunk_ob.json"
            prefix = '{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":[],"pad":"'
            # Place the opening backslash of \ud83d\ude80 right before byte 4096.
            pad_len = 4096 - len(prefix) - 4 - 8
            chunk_ob.write_text(
                f'{prefix}{"a" * pad_len}","\\ud83d\\ude80":1}}',
                encoding="utf-8",
            )
            cinfo = inspect_json_object_file(
                chunk_ob,
                collect_top_level_keys=True,
                inspect_outbox_pending=True,
                chunk_size=4096,
            )
            self.assertEqual(cinfo["status"], "valid")
            self.assertTrue(cinfo["pending_empty"])
            self.assertIn("🚀", cinfo["keys"])

            # 3. Duplicate key across literal and escaped surrogate pair (both orders)
            for fname, text in (
                (
                    "dup_lit_esc.json",
                    '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                    '"pending":[],"🚀":1,"\\ud83d\\ude80":2}',
                ),
                (
                    "dup_esc_lit.json",
                    '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                    '"pending":[],"\\ud83d\\ude80":1,"🚀":2}',
                ),
            ):
                p = root / fname
                p.write_text(text, encoding="utf-8")
                dinfo = inspect_json_object_file(
                    p, collect_top_level_keys=True, inspect_outbox_pending=True
                )
                self.assertEqual(dinfo["status"], "valid", fname)
                self.assertTrue(dinfo["has_duplicate_keys"], fname)
                self.assertFalse(dinfo["pending_empty"], fname)

            # 4. Complete JSON with lone high/low surrogates fails closed as unreadable
            for fname, text in (
                (
                    "lone_high_key.json",
                    '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                    '"pending":[],"\\ud83d":1}',
                ),
                (
                    "lone_low_key.json",
                    '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                    '"pending":[],"\\ude80":1}',
                ),
                (
                    "lone_high_before_pair.json",
                    '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                    '"pending":[],"\\ud83d\\ud83d\\ude80":1}',
                ),
                (
                    "lone_high_val.json",
                    '{"schema_version":"paper_lifecycle_telemetry_outbox.v1",'
                    '"pending":[],"note":"\\ud83d"}',
                ),
            ):
                p = root / fname
                p.write_text(text, encoding="utf-8")
                linfo = inspect_json_object_file(
                    p, collect_top_level_keys=True, inspect_outbox_pending=True
                )
                self.assertEqual(linfo["status"], "unreadable", fname)
                self.assertFalse(linfo["pending_empty"], fname)

            # 5. Truncated or invalid \uZZZZ after high surrogate remains invalid
            for fname, text in (
                ("trunc_after_high.json", '{"\\ud83d": 1'),
                ("bad_hex_after_high.json", '{"\\ud83d\\uZZZZ": 1}'),
            ):
                p = root / fname
                p.write_text(text, encoding="utf-8")
                self.assertEqual(
                    inspect_json_object_file(
                        p, collect_top_level_keys=True, inspect_outbox_pending=True
                    )["status"],
                    "invalid",
                    fname,
                )

            # 6. verify_json_object_entries: valid pair, dup lit/esc, concat last-wins, lone, bad hex
            v_pair = root / "v_pair.json"
            v_pair.write_text('{"\\ud83d\\ude80":{"id":"🚀"}}', encoding="utf-8")
            self.assertEqual(
                verify_json_object_entries(
                    v_pair,
                    lambda batch: batch == [("🚀", {"id": "🚀"})],
                ),
                ("verified", 1),
            )

            v_dup = root / "v_dup.json"
            v_dup.write_text('{"🚀":{"v":1},"\\ud83d\\ude80":{"v":2}}', encoding="utf-8")
            self.assertEqual(
                verify_json_object_entries(v_dup, lambda _b: True),
                ("duplicate_key", 0),
            )

            v_concat = root / "v_concat.json"
            v_concat.write_text('{"🚀":{"v":1}}\n{"\\ud83d\\ude80":{"v":2}}', encoding="utf-8")
            self.assertEqual(
                verify_json_object_entries(
                    v_concat,
                    lambda batch: batch == [("🚀", {"v": 2})],
                    allow_concatenated_objects=True,
                ),
                ("verified", 1),
            )

            for fname, text, expected in (
                ("v_lone_high.json", '{"\\ud83d":{"v":1}}', ("unreadable", 0)),
                ("v_lone_low.json", '{"\\ude80":{"v":1}}', ("unreadable", 0)),
                ("v_lone_high_pair.json", '{"\\ud83d\\ud83d\\ude80":{"v":1}}', ("unreadable", 0)),
                ("v_bad_hex.json", '{"\\ud83d\\uZZZZ":{"v":1}}', ("invalid", 0)),
            ):
                p = root / fname
                p.write_text(text, encoding="utf-8")
                self.assertEqual(
                    verify_json_object_entries(p, lambda _b: True),
                    expected,
                    fname,
                )

    def test_streaming_helpers_and_sweep_do_not_block_on_fifo(self) -> None:
        import subprocess
        import sys
        import time
        from services.foundation.reliable_delivery import (
            classify_json_object_file,
            files_byte_identical,
            inspect_json_object_file,
            sweep_locked_stale_temp_siblings,
            sweep_stale_temp_siblings,
            verify_json_object_entries,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now_ns = time.time_ns()
            hour_ns = 3600 * 10**9

            fifo_target = root / "alert_handoffs.json"
            os.mkfifo(fifo_target)
            fifo_tmp = root / "alert_handoffs.json.tmp"
            fifo_tmp.write_text('{"active":{}}', encoding="utf-8")
            os.utime(fifo_tmp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))

            other_target = root / "other.json"
            other_target.write_text('{"ok":true}', encoding="utf-8")
            other_tmp = root / "other.json.tmp"
            other_tmp.write_text('{"ok":', encoding="utf-8")
            os.utime(other_target, ns=(now_ns - hour_ns, now_ns - hour_ns))
            os.utime(other_tmp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))

            fifo_lock = root / ".locked.json.lock"
            os.mkfifo(fifo_lock)
            locked_target = root / "locked.json"
            locked_target.write_text('{"a":1}', encoding="utf-8")
            locked_tmp = root / "locked.json.tmp"
            locked_tmp.write_text('{"a":', encoding="utf-8")
            os.utime(locked_target, ns=(now_ns - hour_ns, now_ns - hour_ns))
            os.utime(locked_tmp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))

            script = (
                "import sys\n"
                "from pathlib import Path\n"
                "from services.foundation.reliable_delivery import (\n"
                "    classify_json_object_file,\n"
                "    files_byte_identical,\n"
                "    inspect_json_object_file,\n"
                "    sweep_locked_stale_temp_siblings,\n"
                "    sweep_stale_temp_siblings,\n"
                "    verify_json_object_entries,\n"
                ")\n"
                "root = Path(sys.argv[1])\n"
                "now_ns = int(sys.argv[2])\n"
                "fifo_target = root / 'alert_handoffs.json'\n"
                "fifo_tmp = root / 'alert_handoffs.json.tmp'\n"
                "other_target = root / 'other.json'\n"
                "other_tmp = root / 'other.json.tmp'\n"
                "fifo_lock = root / '.locked.json.lock'\n"
                "locked_target = root / 'locked.json'\n"
                "assert files_byte_identical(fifo_tmp, fifo_target) is False\n"
                "assert files_byte_identical(fifo_target, fifo_tmp) is False\n"
                "assert inspect_json_object_file(fifo_target)['status'] == 'unreadable'\n"
                "assert classify_json_object_file(fifo_target) == 'unreadable'\n"
                "assert verify_json_object_entries(fifo_target, lambda _b: True) == ('unreadable', 0)\n"
                "assert sweep_stale_temp_siblings(\n"
                "    fifo_target, keep_newer=True,\n"
                "    reclaim_corrupt_older_than_seconds=86400.0, now_ns=now_ns,\n"
                ") == []\n"
                "assert sweep_stale_temp_siblings(\n"
                "    other_target, keep_newer=True,\n"
                "    reclaim_corrupt_older_than_seconds=86400.0, now_ns=now_ns,\n"
                ") == [other_tmp]\n"
                "assert sweep_locked_stale_temp_siblings(\n"
                "    locked_target, lock_path=fifo_lock, keep_newer=True,\n"
                "    reclaim_corrupt_older_than_seconds=86400.0, now_ns=now_ns,\n"
                ") == []\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", script, str(root), str(now_ns)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, (proc.returncode, proc.stdout, proc.stderr))
            self.assertTrue(fifo_tmp.exists())
            self.assertEqual(fifo_tmp.read_text(encoding="utf-8"), '{"active":{}}')
            self.assertFalse(other_tmp.exists())
            self.assertTrue(locked_tmp.exists())
            self.assertEqual(locked_tmp.read_text(encoding="utf-8"), '{"a":')

            # Sanity check direct helper calls return identical non-blocking results.
            self.assertFalse(files_byte_identical(fifo_tmp, fifo_target))
            self.assertEqual(inspect_json_object_file(fifo_target)["status"], "unreadable")
            self.assertEqual(classify_json_object_file(fifo_target), "unreadable")
            self.assertEqual(
                verify_json_object_entries(fifo_target, lambda _b: True),
                ("unreadable", 0),
            )

    def test_short_reads_premature_eof_oserror_and_mutation_fail_closed(self) -> None:
        import json
        import time
        from unittest import mock

        real_read = os.read

        def _inode_key(path: Path) -> tuple[int, int]:
            st = path.lstat()
            return (st.st_dev, st.st_ino)

        def _target_id(fd: int) -> tuple[int, int] | None:
            try:
                st = os.fstat(fd)
                return (st.st_dev, st.st_ino)
            except OSError:
                return None

        def _make_read_hook(hooks: dict[tuple[int, int], object]):
            def _hook(fd: int, n: int) -> bytes:
                key = _target_id(fd)
                fn = hooks.get(key) if key is not None else None
                if fn is not None:
                    return fn(fd, n)
                return real_read(fd, n)

            return _hook

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Small valid JSON (<= 4096 B) with first os.read capped to 128 B
            small = root / "small.json"
            small.write_text(json.dumps({"e1": {"body": "x" * 200}}), encoding="utf-8")
            seen_first = False

            def _first_128(fd: int, n: int) -> bytes:
                nonlocal seen_first
                if not seen_first:
                    seen_first = True
                    return real_read(fd, min(n, 128))
                return real_read(fd, n)

            with mock.patch("os.read", side_effect=_make_read_hook({_inode_key(small): _first_128})):
                self.assertEqual(inspect_json_object_file(small)["status"], "valid")

            # Large valid JSON (> 4096 B) with tail os.read capped to 128 B
            large = root / "large.json"
            large_obj = {"e1": {"body": "a" * 5000, "note": "🚀ok"}}
            large.write_text(json.dumps(large_obj, ensure_ascii=False), encoding="utf-8")
            self.assertGreater(large.stat().st_size, 4096)
            call_idx = 0

            def _tail_128(fd: int, n: int) -> bytes:
                nonlocal call_idx
                call_idx += 1
                if call_idx == 2:
                    return real_read(fd, min(n, 128))
                return real_read(fd, n)

            with mock.patch("os.read", side_effect=_make_read_hook({_inode_key(large): _tail_128})):
                self.assertEqual(inspect_json_object_file(large)["status"], "valid")

            # Repeated short reads (128 B and 7 B splitting 4-byte UTF-8) on inspect & verify
            concat = root / "concat.json"
            concat.write_text(
                json.dumps({"e1": {"v": "🚀a"}}, ensure_ascii=False)
                + "\n"
                + json.dumps({"e2": {"v": "漢b"}, "e1": {"v": "🚀c"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            for chunk_cap in (128, 7):
                cap_fn = lambda fd, n, cap=chunk_cap: real_read(fd, min(n, cap))
                with mock.patch(
                    "os.read",
                    side_effect=_make_read_hook(
                        {_inode_key(large): cap_fn, _inode_key(concat): cap_fn}
                    ),
                ):
                    self.assertEqual(inspect_json_object_file(large)["status"], "valid")
                    self.assertEqual(
                        verify_json_object_entries(large, lambda _b: True),
                        ("verified", 1),
                    )
                    self.assertEqual(
                        inspect_json_object_file(
                            concat, allow_concatenated_objects=True
                        )["status"],
                        "valid",
                    )
                    seen_concat: dict[str, dict] = {}

                    def _collect(batch):
                        for k, v in batch:
                            seen_concat[k] = v
                        return True

                    self.assertEqual(
                        verify_json_object_entries(
                            concat, _collect, allow_concatenated_objects=True
                        ),
                        ("verified", 2),
                    )
                    self.assertEqual(seen_concat["e1"], {"v": "🚀c"})

            # Premature EOF during head, >4096 B tail, streaming body (mid-UTF-8), and verify Pass 1/2
            def _eof_on_call(target_call: int):
                count = 0

                def _fn(fd: int, n: int) -> bytes:
                    nonlocal count
                    count += 1
                    if count == target_call:
                        return b""
                    return real_read(fd, n)

                return _fn

            with mock.patch("os.read", side_effect=_make_read_hook({_inode_key(small): _eof_on_call(1)})):
                self.assertEqual(inspect_json_object_file(small)["status"], "unreadable")
            with mock.patch("os.read", side_effect=_make_read_hook({_inode_key(large): _eof_on_call(2)})):
                self.assertEqual(inspect_json_object_file(large)["status"], "unreadable")

            # Mid-UTF-8 premature EOF during streaming body must return unreadable, never invalid
            utf8_doc = root / "utf8.json"
            utf8_doc.write_text(json.dumps({"k": "🚀" * 10}, ensure_ascii=False), encoding="utf-8")
            emoji_pos = utf8_doc.read_bytes().index("🚀".encode("utf-8"))
            utf8_calls = 0

            def _mid_utf8_eof(fd: int, n: int) -> bytes:
                nonlocal utf8_calls
                utf8_calls += 1
                if utf8_calls == 2:
                    return real_read(fd, emoji_pos + 1)
                if utf8_calls == 3:
                    return b""
                return real_read(fd, n)

            with mock.patch(
                "os.read",
                side_effect=_make_read_hook({_inode_key(utf8_doc): _mid_utf8_eof}),
            ):
                self.assertEqual(inspect_json_object_file(utf8_doc)["status"], "unreadable")
            self.assertGreaterEqual(utf8_calls, 3)

            # verify_json_object_entries premature EOF in Pass 1 and Pass 2
            p1_calls = 0

            def _verify_pass1_eof(fd: int, n: int) -> bytes:
                nonlocal p1_calls
                p1_calls += 1
                if p1_calls == 1:
                    return real_read(fd, 10)
                if p1_calls == 2:
                    return b""
                return real_read(fd, n)

            with mock.patch("os.read", side_effect=_make_read_hook({_inode_key(concat): _verify_pass1_eof})):
                self.assertEqual(
                    verify_json_object_entries(
                        concat, lambda _b: True, allow_concatenated_objects=True
                    ),
                    ("unreadable", 0),
                )
            self.assertGreaterEqual(p1_calls, 2)

            p2_calls = 0

            def _verify_pass2_eof(fd: int, n: int) -> bytes:
                nonlocal p2_calls
                p2_calls += 1
                if p2_calls == 3:
                    return real_read(fd, 10)
                if p2_calls == 4:
                    return b""
                return real_read(fd, n)

            with mock.patch("os.read", side_effect=_make_read_hook({_inode_key(concat): _verify_pass2_eof})):
                self.assertEqual(
                    verify_json_object_entries(
                        concat, lambda _b: True, allow_concatenated_objects=True
                    ),
                    ("unreadable", 0),
                )
            self.assertGreaterEqual(p2_calls, 4)

            # Premature EOF must preserve aged temp during sweep_stale_temp_siblings
            now_ns = time.time_ns()
            old_ns = now_ns - 48 * 3600 * 10**9
            swept_target = root / "swept.json"
            swept_target.write_text('{"e0":{}}', encoding="utf-8")
            swept_tmp = root / "swept.json.tmp"
            swept_tmp.write_bytes(small.read_bytes())
            os.utime(swept_tmp, ns=(old_ns, old_ns))
            with mock.patch(
                "os.read",
                side_effect=_make_read_hook({_inode_key(swept_tmp): _eof_on_call(1)}),
            ):
                removed = sweep_stale_temp_siblings(
                    swept_target,
                    keep_newer=True,
                    reclaim_corrupt_older_than_seconds=86400.0,
                    now_ns=now_ns,
                )
            self.assertEqual(removed, [])
            self.assertTrue(swept_tmp.exists())

            # OSError / BlockingIOError during head, tail, and streaming body -> unreadable
            def _raise_on_call(target_call: int, exc: OSError):
                count = 0

                def _fn(fd: int, n: int) -> bytes:
                    nonlocal count
                    count += 1
                    if count == target_call:
                        raise exc
                    return real_read(fd, n)

                return _fn

            for target_call, exc in (
                (1, BlockingIOError("EAGAIN")),
                (2, OSError("EIO")),
                (3, OSError("EIO")),
            ):
                with mock.patch(
                    "os.read",
                    side_effect=_make_read_hook({_inode_key(large): _raise_on_call(target_call, exc)}),
                ):
                    self.assertEqual(inspect_json_object_file(large)["status"], "unreadable")

            # Concurrent mutation (file grows/changes during read) -> unreadable / changed
            mut_file = root / "mut.json"
            orig_bytes = b'{"e1":{"body":"' + (b"y" * 200) + b'"}}'
            mut_file.write_bytes(orig_bytes)
            mut_calls = 0

            def _mutate_during_inspect(fd: int, n: int) -> bytes:
                nonlocal mut_calls
                mut_calls += 1
                chunk = real_read(fd, min(n, 16) if mut_calls == 1 else n)
                if mut_calls == 1:
                    mut_file.write_bytes(b'{"truncated')
                return chunk

            with mock.patch(
                "os.read",
                side_effect=_make_read_hook({_inode_key(mut_file): _mutate_during_inspect}),
            ):
                self.assertEqual(inspect_json_object_file(mut_file)["status"], "unreadable")

            mut_file.write_bytes(orig_bytes)
            mut_calls = 0

            def _mutate_during_verify(fd: int, n: int) -> bytes:
                nonlocal mut_calls
                mut_calls += 1
                if mut_calls == 1:
                    mut_file.write_bytes(orig_bytes + b" ")
                    return b""
                return real_read(fd, n)

            with mock.patch(
                "os.read",
                side_effect=_make_read_hook({_inode_key(mut_file): _mutate_during_verify}),
            ):
                self.assertEqual(
                    verify_json_object_entries(mut_file, lambda _b: True),
                    ("changed", 0),
                )

            # files_byte_identical: asymmetric short reads succeed on small & >64 KiB files;
            # premature EOF, OSError, and concurrent mutation return False.
            big_a = root / "big_a.bin"
            big_b = root / "big_b.bin"
            big_payload = (b"0123456789abcdef" * 5000) + b"TAIL"
            big_a.write_bytes(big_payload)
            big_b.write_bytes(big_payload)
            self.assertGreater(len(big_payload), 65536)

            asym_hooks = {
                _inode_key(big_a): lambda fd, n: real_read(fd, min(n, 128)),
                _inode_key(big_b): lambda fd, n: real_read(fd, min(n, 77)),
            }
            with mock.patch("os.read", side_effect=_make_read_hook(asym_hooks)):
                self.assertTrue(files_byte_identical(big_a, big_b))

            for eof_key in (_inode_key(big_a), _inode_key(big_b)):
                hooks = {eof_key: _eof_on_call(2)}
                with mock.patch("os.read", side_effect=_make_read_hook(hooks)):
                    self.assertFalse(files_byte_identical(big_a, big_b))

            with mock.patch(
                "os.read",
                side_effect=_make_read_hook({_inode_key(big_a): _eof_on_call(1), _inode_key(big_b): _eof_on_call(1)}),
            ):
                self.assertFalse(files_byte_identical(big_a, big_b))

            with mock.patch(
                "os.read",
                side_effect=_make_read_hook({_inode_key(big_a): _raise_on_call(1, OSError("EIO"))}),
            ):
                self.assertFalse(files_byte_identical(big_a, big_b))

            mut_b = root / "mut_b.bin"
            mut_a = root / "mut_a.bin"
            mut_a.write_bytes(b"same-size-123456")
            mut_b.write_bytes(b"same-size-123456")

            def _grow_after_read(fd: int, n: int) -> bytes:
                chunk = real_read(fd, n)
                if chunk:
                    mut_a.write_bytes(b"same-size-123456-grew")
                return chunk

            with mock.patch(
                "os.read",
                side_effect=_make_read_hook({_inode_key(mut_a): _grow_after_read}),
            ):
                self.assertFalse(files_byte_identical(mut_a, mut_b))

            # Genuinely truncated small and >4096 B files remain invalid & reclaimable even under short reads
            trunc_small = root / "trunc_small.json"
            trunc_small.write_bytes(b'{"e1":{"body":"' + b"z" * 200)
            trunc_large = root / "trunc_large.json"
            trunc_large.write_bytes(b'{"e1":{"body":"' + b"z" * 5000)
            short_all = lambda fd, n: real_read(fd, min(n, 128))
            with mock.patch(
                "os.read",
                side_effect=_make_read_hook(
                    {
                        _inode_key(trunc_small): short_all,
                        _inode_key(trunc_large): short_all,
                    }
                ),
            ):
                self.assertEqual(inspect_json_object_file(trunc_small)["status"], "invalid")
                self.assertEqual(inspect_json_object_file(trunc_large)["status"], "invalid")


if __name__ == "__main__":
    unittest.main()
