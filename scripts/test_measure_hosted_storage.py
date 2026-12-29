"""Focused tests for scripts/measure_hosted_storage.py (RC3 WP3.3): replay of the 2026-11-17 audit."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import measure_hosted_storage as mhs  # noqa: E402

GB, MB = 1000 ** 3, 1000 ** 2
NOW = 1_794_000_000
OLD = NOW - 30 * 86400


def audit_raw(extra_files=()):
    files = [
        ("bff", 1030 * MB, NOW - 60, "/data/bff/downstream_health.sqlite3"),
        ("source-ingest", 502 * MB, NOW - 60, "/data/source-ingest/latest_market_snapshots.jsonl"),
        ("source-ingest", 614 * MB, OLD, "/data/source-ingest/latest_market_snapshots.jsonl.pre-compact.bak"),
        ("source-ingest", 374 * MB, OLD, "/data/source-ingest/latest_market_snapshots.jsonl.pre-compact2.bak"),
    ]
    # 563 orphan temp files, 4.85 GB, in runtime-data paper-performance (older than a day)
    files += [("runtime", 4_850 * MB // 563, OLD, f"/data/runtime/paper-performance/run{i}.json.tmp") for i in range(563)]
    files += list(extra_files)
    out = ["@@time", str(NOW), "@@disk", "Filesystem 1B-blocks Used Available Mounted on",
           f"/dev/sda1 {193 * GB} {140 * GB} {53 * GB} /", "@@free",
           f"Mem: {31 * GB} {20 * GB} 0 0 0 {9 * GB}", "@@docker_df",
           json.dumps({"Type": "Build Cache", "Size": "49.8GB", "Reclaimable": "40GB"}),
           "@@docker_stats", json.dumps({"Name": "search-svc", "MemUsage": "10.4GiB / 31GiB"}),
           json.dumps({"Name": "postgres", "MemUsage": "1.2GiB / 31GiB"}), "@@files"]
    out += [f"{c}\t{s}\t{m}.0\t{p}" for c, s, m, p in files]
    out += ["@@lines", "/data/source-ingest/latest_market_snapshots.jsonl\t1200", "@@tables",
            f"public.telemetry_events|{29 * GB}|13700000",
            f"trade_journey_projection.event_receipts|{4400 * MB}|13700000",
            f"reconciliation_drift.work_claims|{198 * MB}|600000", "@@end"]
    return "\n".join(out)


class StorageAttribution(unittest.TestCase):
    def probe(self, script, root):
        proc = subprocess.run(
            [sys.executable, "-B", "-", str(root)], cwd=mhs.REPO_ROOT,
            input=script, capture_output=True, text=True, timeout=30, check=True,
        )
        self.assertNotIn("private-text", proc.stdout)
        return json.loads(proc.stdout)

    def test_queue_floor_includes_protected_expired_and_packed_bytes_without_sidecars(self):
        from services.source_ingestion.distillation_worker import DistillationJobQueue

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            path = root / "distill_job_queue.jsonl"
            queue = DistillationJobQueue(path)
            with queue._connect() as conn:
                for i, (status, processed_at, pruned_at) in enumerate([
                    ("skipped", 4e9, None), ("done", 4e9, None), ("failed", 1, None),
                    ("leased", None, None), ("done", 1, 2), ("retry_wait", None, None),
                ]):
                    conn.execute("INSERT INTO distillation_source_versions VALUES (?, 'd','v',?,1)",
                                 (str(i), '{"_pruned":true}' if pruned_at else '{"x":"private-text"}'))
                    conn.execute(
                        """INSERT INTO distillation_outbox
                           (job_id,event_id,source_id,source_digest,event_version,idempotency_key,
                            status,enqueued_at,processed_at,available_at,max_attempts,updated_at,
                            pruned_at,source_type,skip_reason)
                           VALUES (?,?,?,'d','v',?,?,1,?,1,3,1,?,'market','source_type=market')""",
                        (i, i, i, i, status, processed_at, pruned_at),
                    )
                for i, resolved in enumerate((None, 1, 4e9)):
                    conn.execute(
                        """INSERT INTO distillation_dead_letters
                           (job_id,event_id,source_id,source_digest,payload_json,attempts,reason,created_at,resolved_at)
                           VALUES (?,'e','s','d','{}',1,'r',1,?)""", (i, resolved),
                    )
            before = path.read_bytes()
            result = self.probe(mhs.QUEUE_PROBE, path)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(list(root.iterdir()), [path])
            self.assertEqual(result["file_bytes"], len(before))
            self.assertEqual(result["pruned_rows"], 1)
            self.assertEqual(result["source_payload_bytes"], {
                "protected": 40, "pruned": 16, "unknown": 0, "expired_unpruned": 20,
                "unexpired_market_skip": 20, "unexpired_other": 20,
            })
            for kind in ("unresolved", "resolved_expired", "resolved_unexpired"):
                self.assertEqual(result["dead_letters"][kind], {"count": 1, "bytes": 2})
            if result["allocation"] is not None:
                self.assertGreater(result["allocation"]["indexes"]["bytes"], 0)
            with queue._connect() as conn:
                conn.execute("UPDATE distillation_compaction SET batches=2")
                self.assertEqual(self.probe(mhs.QUEUE_PROBE, path), {"status": "journal_present"})

    def test_stale_paper_metadata_only_no_mutations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            pending = '{"schema_version":"paper_lifecycle_telemetry_outbox.v1","pending":["private-text"]}'
            cases = [
                (pending, pending.replace("private", "another"), "protected_differing_pending"),
                (pending, None, "protected_pending_absent_target"),
                (pending, pending, "candidate_identical"),
                (pending.replace('"private-text"', ''), pending, "candidate_empty_pending"),
                (pending.replace("v1", "v9"), None, "protected_unverifiable_outbox"),
                (pending.replace('["private-text"]', '{}'), None, "protected_unverifiable_outbox"),
                (pending.replace('{', '{"pending": [],'), None, "protected_unverifiable_outbox"),
                ("{", None, "candidate_corrupt"),
            ]
            for i, (body, real, _) in enumerate(cases):
                name = f"rb-{i}-0123456789ab.json.lifecycle-outbox.json"
                if real:
                    (root / name).write_text(real)
                temp = root / (name + ".abcdef123456.tmp")
                temp.write_text(body)
                os.utime(temp, (1, 1))
            (root / "recent.tmp").write_text(pending)
            (root / "symlink.tmp").symlink_to(temp)
            def snapshot():
                return {p.name: (p.lstat().st_mtime_ns, p.read_bytes()) for p in root.iterdir()}
            before = snapshot()
            result = self.probe(mhs.PAPER_PROBE, root)
            self.assertEqual(before, snapshot())
            self.assertFalse(result["binding_state_checked"])
            self.assertCountEqual([f["classification"] for f in result["files"]], [c[2] for c in cases])

    def test_attribution_never_suppresses_red_or_implies_zero_on_failure(self):
        manifest = json.loads(mhs.MANIFEST_PATH.read_text())
        raw = audit_raw([("worker", 529 * MB, OLD, "/data/source-ingest/distill_job_queue.jsonl")])
        original = mhs.build_report(raw, manifest)
        self.assertEqual(original["storage_attribution"]["distill_queue"]["status"], "not_collected")
        report = mhs.build_report(raw + '\n@@distill_queue\n{"status":"changed_during_read"}'
                                  '\n@@paper_temps\n{"status":"ok","files":[{"classification":'
                                  '"protected_differing_pending"}]}\n@@end', manifest)
        self.assertEqual(report["findings"], original["findings"])
        self.assertEqual(report["red_count"], original["red_count"])
        self.assertEqual(report["storage_attribution"]["paper_temps"]["files"][0]["classification"],
                         "protected_differing_pending")
        self.assertEqual(report["storage_attribution"]["distill_queue"]["status"], "changed_during_read")
        self.assertEqual(mhs._probe_result(["{"]), {"status": "invalid_result"})


class AuditReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        manifest = json.loads(mhs.MANIFEST_PATH.read_text())
        cls.report = mhs.build_report(audit_raw(), manifest)

    def ids(self, kind):
        return {f.get("entry_id") for f in self.report["findings"] if f["finding"] == kind}

    def test_flags_audit_entries(self):
        sized = self.ids("exceeded_size")
        self.assertIn("schema_table:public.telemetry_events", sized)
        self.assertIn("table:trade_journey_projection.event_receipts", sized)
        self.assertIn("sqlite:downstream_health.sqlite3", sized)
        self.assertEqual(self.report["status"], "red")

    def test_orphan_temp_files_flagged(self):
        orphans = [f for f in self.report["findings"] if f["finding"] == "orphan_temp_files"]
        self.assertEqual(orphans[0]["count"], 563)
        self.assertEqual(orphans[0]["directory"], "/data/runtime/paper-performance")

    def test_unknown_backups_reported_with_owner_fields_on_entries(self):
        unknown = [f for f in self.report["findings"] if f["finding"] == "unknown_state_file"]
        self.assertTrue(any(f["count"] == 2 and f["bytes"] == 988 * MB for f in unknown))
        e = next(f for f in self.report["findings"] if f.get("entry_id") == "sqlite:downstream_health.sqlite3")
        self.assertEqual((e["owner"], e["register_class"]), ("control-plane", "RC3"))

    def test_headline_numbers(self):
        h = self.report["headline"]
        self.assertEqual(h["disk"][0]["free"], 53 * GB)
        self.assertEqual(h["top_containers_by_memory"][0]["name"], "search-svc")
        self.assertEqual(h["docker_df"][0]["type"], "Build Cache")
        self.assertEqual(h["memory"]["available"], 9 * GB)

    def test_line_counts(self):
        m = self.report["measurements"]["compose_path:/data/source-ingest/latest_market_snapshots.jsonl"]
        self.assertEqual(m["lines"], 1200)

    def test_telemetry_events_physical_relation_counted_once_in_audit_replay(self):
        sized = [f for f in self.report["findings"] if f["finding"] == "exceeded_size"]
        te = [f for f in sized if f.get("physical_relation") == "public.telemetry_events"]
        self.assertEqual(len(te), 1)
        self.assertEqual(te[0]["entry_id"], "schema_table:public.telemetry_events")
        self.assertEqual(te[0]["alias_entry_ids"], ["table:telemetry_events"])
        self.assertNotIn("table:telemetry_events", self.report["measurements"])
        self.assertIn("schema_table:reconciliation_drift.work_claims", {f["entry_id"] for f in sized})
        self.assertIn("table:trade_journey_projection.event_receipts", {f["entry_id"] for f in sized})


class GrowthAndGreen(unittest.TestCase):
    def test_growth_vs_previous_run(self):
        manifest = json.loads(mhs.MANIFEST_PATH.read_text())
        first = mhs.build_report(audit_raw(), manifest)
        second_raw = audit_raw().replace(f"public.telemetry_events|{29 * GB}", f"public.telemetry_events|{29 * GB + 750 * MB}")
        second_raw = second_raw.replace(f"@@time\n{NOW}", f"@@time\n{NOW + 86400}")
        second = mhs.build_report(second_raw, manifest, first)
        m = second["measurements"]["schema_table:public.telemetry_events"]
        self.assertAlmostEqual(m["growth_per_day"], 750 * MB, delta=1000)
        self.assertIn("exceeded_growth", {f["finding"] for f in second["findings"]})

    def test_green_when_within_bounds(self):
        manifest = {"entries": [{"kind": "sqlite", "name": "x.sqlite3", "owner": "o", "bound_status": "bounded"}]}
        raw = "@@time\n%d\n@@files\nc\t10\t%d.0\t/data/x.sqlite3\n@@end" % (NOW, NOW)
        report = mhs.build_report(raw, manifest)
        self.assertEqual((report["status"], report["findings"]), ("green", []))

    def test_unbounded_without_budget_is_warning_only(self):
        manifest = {"entries": [{"kind": "sqlite", "name": "x.sqlite3", "owner": "o", "bound_status": "unbounded",
                                 "register_class": "RC3", "task": "T"}]}
        raw = "@@time\n%d\n@@files\nc\t10\t%d.0\t/data/x.sqlite3\n@@end" % (NOW, NOW)
        report = mhs.build_report(raw, manifest)
        self.assertEqual(report["status"], "green")
        self.assertEqual(report["findings"][0]["finding"], "unbounded")

    def test_remote_script_is_read_only(self):
        s = mhs.REMOTE_SCRIPT
        for forbidden in ("rm ", "mv ", "cp ", "INSERT", "UPDATE", "DELETE", "DROP", "docker run", "docker rm",
                          "docker restart", "cat ", "wc ", ">>", "printenv", " env"):
            self.assertNotIn(forbidden, s)
        self.assertIn("default_transaction_read_only=on", s)


MIB = 1024 ** 2


def mem_raw(*lines):
    return "\n".join(["@@time", str(NOW), "@@memory", *lines, "@@end"])


def mem_report(lines, previous_lines=None):
    manifest = {"entries": []}
    prev = mhs.build_report(mem_raw(*previous_lines), manifest) if previous_lines else None
    return mhs.build_report(mem_raw(*lines), manifest, prev)


def kinds(report):
    return {(f["finding"], f.get("service")): f for f in report["findings"] if "service" in f}


class MemoryBudget(unittest.TestCase):
    def test_oom_kill_is_red(self):
        r = mem_report([f"c1|adapter|0|{3072 * MIB}|{3000 * MIB}|54|54"])
        f = kinds(r)[("container_oom_killed", "adapter")]
        self.assertEqual((r["status"], f["oom_kill"], f["register_class"]), ("red", 54, "RC3"))

    def test_restart_growth_is_red(self):
        r = mem_report(["c1|svc|5|268435456|1000|0|0"], ["c1|svc|3|268435456|1000|0|0"])
        f = kinds(r)[("container_restarts_grew", "svc")]
        self.assertEqual((r["status"], f["restarts"], f["previous_restarts"]), ("red", 5, 3))

    def test_cache_bound_container_at_limit_is_warning_only(self):
        lim = 8 * 1024 ** 3
        r = mem_report([f"c1|postgres|0|{lim}|{lim}|1000000|0"], [f"c1|postgres|0|{lim}|{lim}|10|0"])
        k = kinds(r)
        self.assertEqual(r["status"], "green")
        self.assertEqual(k[("memory_limit_reached", "postgres")]["severity"], "warning")
        self.assertEqual(k[("memory_peak_near_limit", "postgres")]["percent"], 100.0)

    def test_counter_reset_is_not_a_finding(self):
        r = mem_report(["c1|svc|0|268435456|1000|0|0"], ["c1|svc|4|268435456|1000|7|0"])
        self.assertEqual(r["findings"], [])
        self.assertEqual(r["status"], "green")

    def test_container_without_limit(self):
        r = mem_report(["c1|minio|0|max|5000|-|-"])
        row = r["memory_table"][0]
        self.assertIsNone(row["limit"])
        self.assertIsNone(row["percent"])
        self.assertEqual(r["status"], "green")
        self.assertIn(("memory_limit_missing", "minio"), kinds(r))

    def test_table_present(self):
        r = mem_report([f"c1|a|0|{100 * MIB}|{50 * MIB}|0|0"])
        self.assertEqual(r["memory_table"][0]["percent"], 50.0)
        self.assertEqual(r["findings"], [])

    def test_restarted_service_reported_without_previous_report(self):
        # replay of 2026-11-18 05:40Z: incidents restarts 1, oom_kill 0, no previous report
        r = mem_report([f"c1|incidents|1|1073741824|541327360|0|0|2026-11-18T04:46:20Z"])
        f = kinds(r)[("container_restarted_since_creation", "incidents")]
        self.assertEqual((f["restarts"], f["created"], f["oom_kill"]), (1, "2026-11-18T04:46:20Z", 0))
        self.assertIn("not evidence", f["note"])
        self.assertEqual(r["status"], "green")

    def test_restarted_service_reported_when_count_did_not_grow(self):
        line = "c1|incidents|1|1073741824|541327360|0|0|2026-11-18T04:46:20Z"
        r = mem_report([line], [line])
        self.assertIn(("container_restarted_since_creation", "incidents"), kinds(r))
        self.assertNotIn(("container_restarts_grew", "incidents"), kinds(r))

    def test_no_restart_finding_at_zero_and_one_per_service(self):
        r = mem_report(["c1|a|0|268435456|1000|0|0|2026-11-18T04:46:20Z", "c2|b|2|268435456|1000|0|0"])
        found = [f for f in r["findings"] if f["finding"] == "container_restarted_since_creation"]
        self.assertEqual([f["service"] for f in found], ["b"])
        self.assertIsNone(found[0]["created"])

    def test_remote_script_is_read_only(self):
        self.assertIn("memory.peak", mhs.REMOTE_SCRIPT)
        for bad in (" > ", " rm ", "docker restart", "docker exec -u root"):
            self.assertNotIn(bad, mhs.REMOTE_SCRIPT.split("@@memory")[1].split("@@files")[0])


def _write_fake_docker(bin_dir: Path, config_path: Path) -> None:
    """Create a read-only mock `docker` CLI that maps container /data mounts to temp dirs."""
    state_path = bin_dir / "docker_state.json"
    script = f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path

cfg = json.loads(open({str(config_path)!r}).read())
state_file = Path({str(state_path)!r})
state = json.loads(state_file.read_text()) if state_file.exists() else {{}}
args = sys.argv[1:]
if not args:
    sys.exit(0)
cmd = args[0]
if cmd == "system":
    sys.exit(int(cfg.get("system_df_exit", 0)))
if cmd == "ps":
    if "--filter" in args:
        if cfg.get("postgres_tables"):
            print("pantheon-postgres-1")
        sys.exit(0)
    if cfg.get("ps_fail_exit") is not None:
        sys.exit(int(cfg["ps_fail_exit"]))
    for c in cfg["containers"]:
        print(c["id"])
    sys.exit(0)
if cmd == "inspect":
    fmt = args[2]
    cid = args[3]
    c = next((x for x in cfg["containers"] if x["id"] == cid or x["name"] == cid), None)
    if c is None:
        sys.exit(1)
    if ".Mounts" in fmt:
        if c.get("inspect_fail_exit") is not None:
            fail_times = c.get("inspect_fail_times")
            if fail_times is None:
                sys.exit(int(c["inspect_fail_exit"]))
            seen = int(state.get(cid, 0))
            state[cid] = seen + 1
            state_file.write_text(json.dumps(state))
            if seen < int(fail_times):
                sys.exit(int(c["inspect_fail_exit"]))
        for m in c.get("mounts", []):
            print(f"/{{c['name']}}|{{c['service']}}|{{m['type']}}|{{m.get('name', '')}}|{{m.get('source', '')}}|{{m['destination']}}|{{'true' if m.get('rw') else 'false'}}")
    elif ".RestartCount" in fmt:
        print(f"/{{c['name']}}|{{c['service']}}|0")
    elif ".Created" in fmt:
        print("2026-12-04T00:00:00Z")
    sys.exit(0)
if cmd == "exec":
    idx = 1
    while idx < len(args) and args[idx].startswith("-"):
        if args[idx] == "-e":
            idx += 2
        else:
            idx += 1
    cname = args[idx]
    if cname == "pantheon-postgres-1" and cfg.get("postgres_tables"):
        for row in cfg["postgres_tables"]:
            print(row)
        sys.exit(0)
    c = next((x for x in cfg["containers"] if x["name"] == cname), None)
    if c is None:
        sys.exit(1)
    # args: ["exec", cname, "sh", "-c", body, "sh", dst, ...]
    body = args[idx + 3]
    dst = args[idx + 5]
    extra = args[idx + 6:]
    m = next((x for x in c.get("mounts", []) if x["destination"].rstrip("/") == dst.rstrip("/")), None)
    if m is None:
        sys.exit(2)
    if m.get("fail_exit") is not None:
        sys.exit(int(m["fail_exit"]))
    if "stat -f" in body:
        # Canned capacity so results never depend on the test machine's free space.
        if m.get("capacity_exit") is not None:
            sys.exit(int(m["capacity_exit"]))
        print(m.get("capacity", "2049 abc123 4096 10000000 20000000"))
        sys.exit(0)
    real_dir = m["host_dir"]
    env = dict(os.environ)
    path_parts = []
    if c.get("busybox_find"):
        path_parts.append(c["busybox_bin"])
    if cfg.get("exec_bin_dir"):
        path_parts.append(cfg["exec_bin_dir"])
    if path_parts:
        env["PATH"] = ":".join(path_parts) + ":" + env.get("PATH", "")
    if m.get("stat_only"):
        env["PATH"] = m["stat_only"]
    if m.get("scan_exit"):
        print(f"{{cname}}\\t7\\t1\\t{{dst}}/partial.sqlite3")
        sys.exit(int(m["scan_exit"]))
    # Run the real shell body against real_dir, then rewrite real_dir prefix back to container dst.
    proc = subprocess.run(["/bin/sh", "-c", body, "sh", real_dir, *extra], capture_output=True, text=True, env=env)
    out = proc.stdout.replace(real_dir, dst)
    sys.stdout.write(out)
    sys.exit(proc.returncode)
sys.exit(0)
"""
    docker_bin = bin_dir / "docker"
    docker_bin.write_text(script, encoding="utf-8")
    docker_bin.chmod(0o755)


def _install_content_reader_tripwires(exec_bin_dir: Path, tripwire_log: Path) -> None:
    """Install tripwire binaries inside container PATH that fail loudly if any file-body reader runs."""
    exec_bin_dir.mkdir(parents=True, exist_ok=True)
    for tool in ("wc", "cat", "head", "tail", "awk", "sed", "grep"):
        p = exec_bin_dir / tool
        p.write_text(
            f"#!/bin/sh\n"
            f'printf "%s %s\\n" {tool!r} "$*" >> {str(tripwire_log)!r}\n'
            f"exit 99\n",
            encoding="utf-8",
        )
        p.chmod(0o755)


class MountCoverageAndDeduplication(unittest.TestCase):
    def test_remote_script_discovers_child_mounts_deduplicates_overlaps_and_isolates_unrelated(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            busybox_bin = root / "busybox-bin"
            busybox_bin.mkdir()
            # Wrapper for `find` that rejects `-printf` to exercise the Alpine/BusyBox `-exec stat` fallback.
            fake_find = busybox_bin / "find"
            fake_find.write_text(
                "#!/bin/sh\n"
                'for a in "$@"; do\n'
                '  if [ "$a" = "-printf" ] || [ "$a" = "-ignore_readdir_race" ]; then exit 1; fi\n'
                "done\n"
                'exec /usr/bin/find "$@"\n',
                encoding="utf-8",
            )
            fake_find.chmod(0o755)

            # Real files in mounted Dev data volumes:
            vol_ingest = root / "vol_source_ingest"
            vol_ingest.mkdir()
            ctrl = vol_ingest / "controller_state.json"
            ctrl.write_text('{"ok": true}\n', encoding="utf-8")
            snap = vol_ingest / "latest_market_snapshots.jsonl"
            snap.write_text('{"a":1}\n{"a":2}\n{"a":3}\n', encoding="utf-8")
            sub = vol_ingest / "nested"
            sub.mkdir()
            nested_file = sub / "partition.json"
            nested_file.write_text('{"p":1}\n', encoding="utf-8")

            vol_nats = root / "vol_nats"
            vol_nats.mkdir()
            nats_blk = vol_nats / "stream.blk"
            nats_blk.write_bytes(b"0" * 128)

            # Writable-layer file (NOT in any mount) and unrelated secret mount (outside /data):
            writable_layer = root / "writable_data"
            writable_layer.mkdir()
            (writable_layer / "writable-layer-only.json").write_text("SECRET_WRITABLE", encoding="utf-8")
            secrets_dir = root / "secrets"
            secrets_dir.mkdir()
            (secrets_dir / "api_token").write_text("SUPER_SECRET_TOKEN", encoding="utf-8")

            cfg = {
                "containers": [
                    {
                        "id": "cid-sched",
                        "name": "pantheon-source-ingest-scheduler-1",
                        "service": "source-ingest-scheduler",
                        "mounts": [
                            {
                                "type": "volume",
                                "name": "pantheon_source-ingest-data",
                                "source": "/var/lib/docker/volumes/pantheon_source-ingest-data/_data",
                                "destination": "/data/source-ingest",
                                "rw": True,
                                "host_dir": str(vol_ingest),
                            },
                            {
                                "type": "bind",
                                "source": str(secrets_dir),
                                "destination": "/run/secrets",
                                "rw": False,
                                "host_dir": str(secrets_dir),
                            },
                        ],
                    },
                    {
                        "id": "cid-search",
                        "name": "pantheon-search-svc-1",
                        "service": "search-svc",
                        "mounts": [
                            {
                                "type": "volume",
                                "name": "pantheon_source-ingest-data",
                                "source": "/var/lib/docker/volumes/pantheon_source-ingest-data/_data",
                                "destination": "/data/source-ingest",
                                "rw": False,
                                "host_dir": str(vol_ingest),
                            },
                        ],
                    },
                    {
                        "id": "cid-overlap-bind",
                        "name": "pantheon-overlap-reader-1",
                        "service": "overlap-reader",
                        "mounts": [
                            {
                                # Different Source path pointing at nested subdirectory of vol_ingest:
                                # forces a second scan whose files share identical (dev, ino) and must be deduped.
                                "type": "bind",
                                "source": str(sub),
                                "destination": "/data/overlap-nested",
                                "rw": False,
                                "host_dir": str(sub),
                            },
                        ],
                    },
                    {
                        "id": "cid-nats",
                        "name": "pantheon-nats-1",
                        "service": "nats",
                        "busybox_find": True,
                        "busybox_bin": str(busybox_bin),
                        "mounts": [
                            {
                                "type": "volume",
                                "name": "pantheon_nats-data",
                                "source": "/var/lib/docker/volumes/pantheon_nats-data/_data",
                                "destination": "/data/jetstream",
                                "rw": True,
                                "host_dir": str(vol_nats),
                            },
                        ],
                    },
                ]
            }
            cfg_path = root / "docker_cfg.json"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            _write_fake_docker(bin_dir, cfg_path)

            env = dict(os.environ)
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            proc = subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            raw = proc.stdout

            # Never leaks secret paths, secret contents, writable layer files, or raw host mount sources.
            for forbidden in ("/run/secrets", "api_token", "SUPER_SECRET_TOKEN", "writable-layer-only.json",
                              "SECRET_WRITABLE", "/var/lib/docker/volumes", str(sub)):
                self.assertNotIn(forbidden, raw)

            parsed = mhs.parse_collection(raw)
            paths = sorted(f["path"] for f in parsed["files"])
            self.assertEqual(paths, [
                "/data/jetstream/stream.blk",
                "/data/source-ingest/controller_state.json",
                "/data/source-ingest/latest_market_snapshots.jsonl",
                "/data/source-ingest/nested/partition.json",
            ])
            # Line counts are intentionally omitted (metadata-only scan; never reads file bodies).
            self.assertEqual(parsed["line_counts"], {})

            manifest = json.loads(mhs.MANIFEST_PATH.read_text(encoding="utf-8"))
            report = mhs.build_report(raw, manifest)
            self.assertEqual(report["status"], "green")
            self.assertEqual(report["coverage"]["files_seen"], 4)
            self.assertEqual(report["coverage"]["mounts_discovered"], 3)
            self.assertEqual(report["coverage"]["mounts_scanned"], 3)
            self.assertEqual(report["coverage"]["mounts_unreadable"], 0)
            self.assertEqual(report["coverage"]["mount_discovery_errors"], 0)
            self.assertEqual(report["coverage"]["mount_views_discovered"], 4)
            self.assertEqual(report["coverage"]["mount_views_deduplicated"], 1)
            self.assertEqual(report["coverage"]["line_counts_status"], "unavailable_metadata_only")
            self.assertIn("/data/source-ingest", report["coverage"]["scanned_destinations"])
            self.assertIn("/data/jetstream", report["coverage"]["scanned_destinations"])
            snap_m = report["measurements"]["compose_path:/data/source-ingest/latest_market_snapshots.jsonl"]
            self.assertEqual(snap_m["files"], 1)
            self.assertEqual(snap_m["bytes"], snap.stat().st_size)
            self.assertIsNone(snap_m["lines"])

    def test_minimal_minio_and_shared_scan_timeout_do_not_starve_peers(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            minimal = root / "minimal"
            minimal.mkdir()
            (minimal / "stat").symlink_to(shutil.which("stat"))
            containers = []
            for name in ("source-ingest", "source-ingest", "telemetry", "training-session", "minio"):
                directory = root / name
                directory.mkdir(exist_ok=True)
                m = {"type": "volume", "name": name, "rw": True, "host_dir": str(directory),
                     "destination": "/data/" + name}
                if name == "minio":
                    m.update(destination="/data", stat_only=str(minimal))
                    (directory / ".hidden").mkdir()
                    (directory / ".hidden/object").write_bytes(b"abc")
                    (directory / "link").symlink_to(root)
                elif name == "source-ingest" and not containers:
                    m["scan_exit"] = 124
                else:
                    (directory / "ok").touch()
                cid = f"c{len(containers)}"
                containers.append(dict(id=cid, name=cid, service=name, mounts=[m]))
            cfg = root / "cfg"
            _write_fake_docker(root, cfg)

            def collect():
                cfg.write_text(json.dumps({"containers": containers}))
                return subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True,
                                      capture_output=True, timeout=20, check=True,
                                      env=dict(os.environ, PATH=f"{root}:{os.environ['PATH']}")).stdout

            raw = collect()
            self.assertEqual(raw.count("partial.sqlite3"), 1)
            self.assertEqual(raw.count("@@scan_end"), 4)
            report = mhs.build_report(raw, {"entries": []})
            self.assertEqual(report["coverage"]["unreadable_destinations"], ["/data/source-ingest"])
            files = mhs.parse_collection(raw)["files"]
            self.assertEqual(sorted(f["size"] for f in files), [0, 0, 3])
            self.assertIn("/data/.hidden/object", [f["path"] for f in files])
            (minimal / "stat").unlink()
            for c in containers[2:4]:
                c["mounts"][0]["scan_exit"] = 124
            report = mhs.build_report(collect(), {"entries": []})
            failures = {f["mount_key"]: f["exit_codes"] for f in report["findings"]
                        if f["finding"] == "unreadable_data_mount"}
            self.assertEqual(failures, {"volume:minio": [127], "volume:source-ingest": [124],
                                        "volume:telemetry": [124], "volume:training-session": [124]})
            self.assertEqual(report["measurements"], {})
            self.assertEqual(report["status"], "red")

    def test_only_verified_binding_names_are_legacy_ledgers(self):
        sample = "/data/runtime/paper-performance/rb-d16978f8faaa402090d9f8d3fb04936d-05e2ae7da5a3.json"
        raw = audit_raw([("runtime", 11, OLD, sample), ("runtime", 19, OLD, sample.replace("05e2", "ffff"))])
        manifest = json.loads(mhs.MANIFEST_PATH.read_text())
        report = mhs.build_report(raw, manifest)
        self.assertEqual(report["measurements"]["runtime_budget:Legacy paper binding ledgers"]["bytes"], 11)
        self.assertTrue(any(f["finding"] == "unknown_state_file" and f["bytes"] == 19 for f in report["findings"]))

    def test_unreadable_declared_mount_is_explicit_red_coverage_failure(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            vol_ok = root / "vol_ok"
            vol_ok.mkdir()
            (vol_ok / "controller_state.json").write_text("{}", encoding="utf-8")
            vol_bad = root / "vol_bad"
            vol_bad.mkdir()
            vol_bad_subdir = root / "vol_bad_subdir"
            vol_bad_subdir.mkdir()
            (vol_bad_subdir / "ok.json").write_text("{}", encoding="utf-8")
            locked_sub = vol_bad_subdir / "locked"
            locked_sub.mkdir()
            (locked_sub / "hidden.json").write_text("{}", encoding="utf-8")

            use_real_chmod = os.geteuid() != 0
            if use_real_chmod:
                vol_bad.chmod(0o000)
                locked_sub.chmod(0o000)
            try:
                cfg = {
                    "containers": [
                        {
                            "id": "cid-ok",
                            "name": "pantheon-source-ingest-1",
                            "service": "source-ingest",
                            "mounts": [{
                                "type": "volume",
                                "name": "pantheon_source-ingest-data",
                                "source": "/var/lib/docker/volumes/pantheon_source-ingest-data/_data",
                                "destination": "/data/source-ingest",
                                "rw": True,
                                "host_dir": str(vol_ok),
                            }],
                        },
                        {
                            "id": "cid-bad",
                            "name": "pantheon-runtime-1",
                            "service": "runtime-manager",
                            "mounts": [{
                                "type": "volume",
                                "name": "pantheon_runtime-data",
                                "source": "/var/lib/docker/volumes/pantheon_runtime-data/_data",
                                "destination": "/data/runtime",
                                "rw": True,
                                "host_dir": str(vol_bad),
                                **({} if use_real_chmod else {"fail_exit": 13}),
                            }],
                        },
                        {
                            "id": "cid-bad-sub",
                            "name": "pantheon-bff-1",
                            "service": "operator-bff",
                            "mounts": [{
                                "type": "volume",
                                "name": "pantheon_bff-data",
                                "source": "/var/lib/docker/volumes/pantheon_bff-data/_data",
                                "destination": "/data/bff",
                                "rw": True,
                                "host_dir": str(vol_bad_subdir),
                                **({} if use_real_chmod else {"fail_exit": 1}),
                            }],
                        },
                    ]
                }
                cfg_path = root / "docker_cfg.json"
                cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
                _write_fake_docker(bin_dir, cfg_path)

                env = dict(os.environ)
                env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
                proc = subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True, env=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            finally:
                if use_real_chmod:
                    vol_bad.chmod(0o700)
                    locked_sub.chmod(0o700)

            report = mhs.build_report(proc.stdout, {"entries": []})
            self.assertEqual(report["status"], "red")
            self.assertEqual(report["red_count"], 2)
            self.assertEqual(report["coverage"]["mounts_discovered"], 3)
            self.assertEqual(report["coverage"]["mounts_scanned"], 1)
            self.assertEqual(report["coverage"]["mounts_unreadable"], 2)
            self.assertEqual(report["coverage"]["unreadable_destinations"], ["/data/bff", "/data/runtime"])
            by_key = {f["mount_key"]: f for f in report["findings"] if f["finding"] == "unreadable_data_mount"}
            self.assertEqual(sorted(by_key), ["volume:pantheon_bff-data", "volume:pantheon_runtime-data"])
            self.assertEqual(by_key["volume:pantheon_runtime-data"]["exit_codes"], [13])
            self.assertEqual(by_key["volume:pantheon_bff-data"]["exit_codes"], [1])
            self.assertEqual(by_key["volume:pantheon_runtime-data"]["severity"], "red")
            self.assertEqual(by_key["volume:pantheon_runtime-data"]["register_class"], "RC3")

    def test_overlapping_inode_views_deduplicated_and_distinct_inodes_preserved(self):
        manifest = {"entries": [{"kind": "sqlite", "name": "state.sqlite3", "owner": "o", "bound_status": "bounded"}]}
        raw = "\n".join([
            "@@time", str(NOW),
            "@@files",
            # Same physical file (dev=2049, ino=777) mounted at two different paths across two containers -> counted once
            f"c1\t400\t{NOW}.0\t/data/source-ingest/state.sqlite3\t2049\t777",
            f"c2\t400\t{NOW}.0\t/data/ro-view/state.sqlite3\t2049\t777",
            # Different physical file (dev=2049, ino=888) even at the same path -> counted separately
            f"c3\t250\t{NOW}.0\t/data/source-ingest/state.sqlite3\t2049\t888",
            # Unrelated / traversal paths outside /data -> rejected defensively
            f"c4\t9999\t{NOW}.0\t/run/secrets/state.sqlite3\t2049\t999",
            f"c4\t9999\t{NOW}.0\t/data/../etc/state.sqlite3\t2049\t1000",
            "@@end",
        ])
        report = mhs.build_report(raw, manifest)
        self.assertEqual(report["coverage"]["files_seen"], 2)
        m = report["measurements"]["sqlite:state.sqlite3"]
        self.assertEqual((m["files"], m["bytes"]), (2, 650))

    def test_unreadable_view_with_healthy_fallback_is_warning_only(self):
        raw = "\n".join([
            "@@time", str(NOW),
            "@@mounts",
            "c1|svc1|volume|volume:shared|/data/shared|true|unreadable|13",
            "c2|svc2|volume|volume:shared|/data/shared|false|scanned|0",
            "@@end",
        ])
        report = mhs.build_report(raw, {"entries": []})
        self.assertEqual(report["status"], "green")
        self.assertEqual(report["coverage"]["mounts_scanned"], 1)
        self.assertEqual(report["coverage"]["mounts_unreadable"], 0)
        self.assertEqual(report["findings"][0]["finding"], "data_mount_view_unreadable")
        self.assertEqual(report["findings"][0]["severity"], "warning")

    def test_remote_script_syntax_and_no_bare_data_xdev(self):
        proc = subprocess.run(["bash", "-n"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("find /data -xdev", mhs.REMOTE_SCRIPT)
        self.assertIn("{{range .Mounts}}", mhs.REMOTE_SCRIPT)

    def test_mount_alias_dedup_preserves_canonical_cap_and_history(self):
        manifest = json.loads(mhs.MANIFEST_PATH.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            vol_ingest = root / "vol_source_ingest"
            vol_ingest.mkdir()
            queue_file = vol_ingest / "distill_job_queue.jsonl"
            # Sparse 101 MB file: real st_size=101_000_000 without writing 101 MB of blocks.
            with queue_file.open("wb") as fh:
                fh.truncate(101_000_000)

            # Same RW backing volume mounted at /data (sorts first!) AND at /data/source-ingest (deduplicated).
            cfg = {
                "containers": [
                    {
                        "id": "cid-root-alias",
                        "name": "pantheon-worker-a-1",
                        "service": "worker-a",
                        "mounts": [{
                            "type": "volume",
                            "name": "pantheon_source-ingest-data",
                            "source": "/var/lib/docker/volumes/pantheon_source-ingest-data/_data",
                            "destination": "/data",
                            "rw": True,
                            "host_dir": str(vol_ingest),
                        }],
                    },
                    {
                        "id": "cid-ingest",
                        "name": "pantheon-source-ingest-1",
                        "service": "source-ingest",
                        "mounts": [{
                            "type": "volume",
                            "name": "pantheon_source-ingest-data",
                            "source": "/var/lib/docker/volumes/pantheon_source-ingest-data/_data",
                            "destination": "/data/source-ingest",
                            "rw": True,
                            "host_dir": str(vol_ingest),
                        }],
                    },
                ]
            }
            cfg_path = root / "docker_cfg.json"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            _write_fake_docker(bin_dir, cfg_path)

            env = dict(os.environ)
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            proc = subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            raw = proc.stdout

            report = mhs.build_report(raw, manifest)
            self.assertEqual(report["status"], "red")
            self.assertEqual(report["coverage"]["files_seen"], 1)
            self.assertEqual(report["coverage"]["mounts_discovered"], 1)
            self.assertEqual(report["coverage"]["mounts_scanned"], 1)
            self.assertEqual(report["coverage"]["mount_views_discovered"], 2)
            self.assertEqual(report["coverage"]["mount_views_deduplicated"], 1)
            self.assertEqual(report["coverage"]["scanned_destinations"], ["/data", "/data/source-ingest"])

            eid = "compose_path:/data/source-ingest/distill_job_queue.jsonl"
            self.assertEqual(list(report["measurements"].keys()), [eid])
            m = report["measurements"][eid]
            self.assertEqual((m["files"], m["bytes"], m["lines"]), (1, 101_000_000, None))
            sized = [f for f in report["findings"] if f["finding"] == "exceeded_size"]
            self.assertEqual(len(sized), 1)
            self.assertEqual(sized[0]["entry_id"], eid)
            self.assertEqual(sized[0]["bytes"], 101_000_000)
            self.assertEqual(sized[0]["limit"], 100_000_000)

            # Consecutive run retains continuous growth_per_day on the canonical key.
            with queue_file.open("r+b") as fh:
                fh.truncate(160_000_000)
            proc2 = subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True, env=env)
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            raw2 = re.sub(r"@@time\n\d+", f"@@time\n{report['collected_at'] + 86400}", proc2.stdout, count=1)
            report2 = mhs.build_report(raw2, manifest, report)
            self.assertAlmostEqual(report2["measurements"][eid]["growth_per_day"], 59_000_000, delta=1000)
            self.assertIn("exceeded_growth", {f["finding"] for f in report2["findings"]})

            # Also verify cross-mount_key (dev, ino) overlap when non-manifest /data/aaa-other sorts first.
            cfg["containers"][0]["mounts"][0] = {
                "type": "bind",
                "source": str(vol_ingest),
                "destination": "/data/aaa-other",
                "rw": True,
                "host_dir": str(vol_ingest),
            }
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            proc3 = subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True, env=env)
            self.assertEqual(proc3.returncode, 0, proc3.stderr)
            report3 = mhs.build_report(proc3.stdout, manifest)
            self.assertEqual(report3["status"], "red")
            self.assertEqual(report3["coverage"]["files_seen"], 1)
            self.assertEqual(report3["measurements"][eid]["files"], 1)
            self.assertEqual(report3["measurements"][eid]["bytes"], 160_000_000)

    def test_no_file_body_opens_with_tripwires_and_unreadable_jsonl_body(self):
        manifest = json.loads(mhs.MANIFEST_PATH.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            exec_bin_dir = root / "exec-tripwire-bin"
            tripwire_log = root / "tripwire.log"
            _install_content_reader_tripwires(exec_bin_dir, tripwire_log)

            vol_ingest = root / "vol_source_ingest"
            vol_ingest.mkdir()
            snap = vol_ingest / "latest_market_snapshots.jsonl"
            snap.write_text('{"secret_payload":"DO_NOT_READ"}\n{"row":2}\n', encoding="utf-8")
            queue_file = vol_ingest / "distill_job_queue.jsonl"
            queue_file.write_text('{"job":"secret"}\n', encoding="utf-8")

            use_real_chmod = os.geteuid() != 0
            if use_real_chmod:
                # 0o000 regular files inside 0o755 dir: stat/find metadata succeeds, open(O_RDONLY) fails EACCES.
                snap.chmod(0o000)
                queue_file.chmod(0o000)
            try:
                cfg = {
                    "exec_bin_dir": str(exec_bin_dir),
                    "containers": [{
                        "id": "cid-ingest",
                        "name": "pantheon-source-ingest-1",
                        "service": "source-ingest",
                        "mounts": [{
                            "type": "volume",
                            "name": "pantheon_source-ingest-data",
                            "source": "/var/lib/docker/volumes/pantheon_source-ingest-data/_data",
                            "destination": "/data/source-ingest",
                            "rw": True,
                            "host_dir": str(vol_ingest),
                        }],
                    }],
                }
                cfg_path = root / "docker_cfg.json"
                cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
                _write_fake_docker(bin_dir, cfg_path)

                env = dict(os.environ)
                env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
                proc = subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True, env=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            finally:
                if use_real_chmod:
                    snap.chmod(0o644)
                    queue_file.chmod(0o644)

            self.assertFalse(tripwire_log.exists(), f"unexpected file-body reader invoked: {tripwire_log}")
            self.assertNotIn("DO_NOT_READ", proc.stdout)
            report = mhs.build_report(proc.stdout, manifest)
            self.assertEqual(report["status"], "green")
            self.assertEqual(report["coverage"]["files_seen"], 2)
            self.assertEqual(report["coverage"]["line_counts_status"], "unavailable_metadata_only")
            snap_m = report["measurements"]["compose_path:/data/source-ingest/latest_market_snapshots.jsonl"]
            self.assertEqual(snap_m["bytes"], snap.stat().st_size)
            self.assertIsNone(snap_m["lines"])

    def test_mount_discovery_errors_fail_closed_red(self):
        manifest = json.loads(mhs.MANIFEST_PATH.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            vol_ok = root / "vol_ok"
            vol_ok.mkdir()
            (vol_ok / "controller_state.json").write_text("{}", encoding="utf-8")

            # Case 1: Persistent docker inspect exit 1 alongside valid PostgreSQL table -> RED (never green).
            cfg_fail = {
                "postgres_tables": ["public.telemetry_heartbeat_hourly_summaries|204800|500"],
                "containers": [{
                    "id": "cid-source-race",
                    "name": "fixture-source-ingest",
                    "service": "source-ingest",
                    "inspect_fail_exit": 1,
                    "mounts": [{
                        "type": "volume",
                        "name": "fixture-ingest",
                        "source": "/var/lib/docker/volumes/fixture-ingest/_data",
                        "destination": "/data/source-ingest",
                        "rw": True,
                        "host_dir": str(vol_ok),
                    }],
                }],
            }
            cfg_path = root / "docker_cfg.json"
            cfg_path.write_text(json.dumps(cfg_fail), encoding="utf-8")
            _write_fake_docker(bin_dir, cfg_path)

            env = dict(os.environ)
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            proc = subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = mhs.build_report(proc.stdout, manifest)
            self.assertEqual(report["status"], "red")
            # Discovery failure also leaves the source capacity unproven.
            self.assertEqual(report["red_count"], 2)
            self.assertEqual(report["source_capacity"]["status"], "unknown")
            self.assertEqual(report["source_capacity"]["unknown_reason"], "mount_not_discovered")
            self.assertEqual(report["coverage"]["tables_seen"], 1)
            self.assertEqual(report["coverage"]["mounts_discovered"], 0)
            self.assertEqual(report["coverage"]["mount_discovery_errors"], 1)
            disc_f = [f for f in report["findings"] if f["finding"] == "mount_discovery_failed"]
            self.assertEqual(len(disc_f), 1)
            self.assertEqual(disc_f[0]["stage"], "docker_inspect")
            self.assertEqual(disc_f[0]["container_id"], "cid-source-race")
            self.assertEqual(disc_f[0]["exit_code"], 1)
            self.assertEqual(disc_f[0]["severity"], "red")
            self.assertEqual(disc_f[0]["register_class"], "RC3")

            # Case 2: Transient docker inspect exit 1 once -> bounded retry succeeds -> green and mounts scanned.
            cfg_retry = dict(cfg_fail)
            cfg_retry["containers"] = [dict(cfg_fail["containers"][0], inspect_fail_times=1)]
            (bin_dir / "docker_state.json").unlink(missing_ok=True)
            cfg_path.write_text(json.dumps(cfg_retry), encoding="utf-8")
            proc2 = subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True, env=env)
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            report2 = mhs.build_report(proc2.stdout, manifest)
            self.assertEqual(report2["status"], "green")
            self.assertEqual(report2["coverage"]["mount_discovery_errors"], 0)
            self.assertEqual(report2["coverage"]["mounts_scanned"], 1)
            self.assertEqual(report2["coverage"]["files_seen"], 1)

            # Case 3: Persistent docker ps failure -> RED mount_discovery_failed (stage=docker_ps).
            cfg_ps_fail = {"ps_fail_exit": 1, "postgres_tables": cfg_fail["postgres_tables"], "containers": []}
            cfg_path.write_text(json.dumps(cfg_ps_fail), encoding="utf-8")
            proc3 = subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True, env=env)
            self.assertEqual(proc3.returncode, 0, proc3.stderr)
            report3 = mhs.build_report(proc3.stdout, manifest)
            self.assertEqual(report3["status"], "red")
            self.assertEqual(report3["coverage"]["mount_discovery_errors"], 1)
            self.assertEqual(report3["findings"][0]["finding"], "mount_discovery_failed")
            self.assertEqual(report3["findings"][0]["stage"], "docker_ps")
            self.assertIsNone(report3["findings"][0]["container_id"])
            self.assertEqual(report3["findings"][0]["exit_code"], 1)


FRAGMENT = 4096
FLOOR = 20 * 1024 ** 3
INCIDENT_FREE = 17_179_348_992


def _capacity_line(device, available, fsid="abc123"):
    return f"{device} {fsid} {FRAGMENT} {available // FRAGMENT} {60_000_000}"


def _write_fake_host_stat(bin_dir: Path, host_stat: dict) -> None:
    """Pin `stat` for the two host probe paths so results never depend on the test machine."""
    cases = "".join(
        f'  {path}) if [ "$1" = "-f" ]; then echo "{line.partition(" ")[2]}"; '
        f'else echo {line.partition(" ")[0]}; fi; exit 0 ;;\n'
        for path, line in host_stat.items())
    stat = bin_dir / "stat"
    stat.write_text(f'#!/bin/sh\nfor last; do :; done\ncase "$last" in\n{cases}esac\n'
                    f'exec {shutil.which("stat")} "$@"\n', encoding="utf-8")
    stat.chmod(0o755)


def _volume(name, destination, host_dir, **extra):
    return {"type": "volume", "name": name, "source": f"/var/lib/docker/volumes/{name}/_data",
            "destination": destination, "rw": True, "host_dir": str(host_dir), **extra}


class SourceMountCapacity(unittest.TestCase):
    """Formal entry points: `collect` through a local transport, then `report`."""

    def run_formal(self, source_extra, host_stat=None, **cfg_extra):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            data = root / "data"
            data.mkdir()
            source = root / "source"
            source.mkdir()
            cfg = {"containers": [
                {"id": "c1", "name": "source-ingest-1", "service": "source-ingest",
                 "mounts": [_volume("ingest", "/data/source-ingest", source, **source_extra)]},
                # Second view of the same volume: an alias, not more space.
                {"id": "c2", "name": "search-1", "service": "search-svc",
                 "mounts": [_volume("ingest", "/data/source-ingest", source, **source_extra)]},
                # Parent mount on a different device with plenty of room.
                {"id": "c3", "name": "bff-1", "service": "operator-bff",
                 "mounts": [_volume("bff", "/data", data, capacity=_capacity_line(777, 90 * 10 ** 9, "def"))]},
            ], **cfg_extra}
            cfg_path = root / "docker_cfg.json"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            _write_fake_docker(bin_dir, cfg_path)
            host = _capacity_line(2049, FLOOR)
            _write_fake_host_stat(bin_dir, host_stat or {"/": host, "/var/lib/docker": host})
            transport = root / "transport.sh"
            transport.write_text(f'#!/bin/sh\nPATH="{bin_dir}:$PATH" exec bash -s\n', encoding="utf-8")
            transport.chmod(0o755)
            raw, out = root / "raw.txt", root / "report.json"
            self.assertEqual(mhs.main(["collect", "--output", str(raw), "--transport", str(transport)]), 0)
            rc = mhs.main(["report", "--raw", str(raw), "--output", str(out)])
            return rc, json.loads(out.read_text()), raw.read_text()

    def source_guard_refuses(self, free):
        from types import SimpleNamespace
        from services.source_ingestion.intraday_store import DiskBudgetExhausted, IntradayStore
        store = IntradayStore(Path("/tmp"), usage_fn=lambda _: SimpleNamespace(free=free))
        try:
            store.check_disk_budget(0)
        except DiskBudgetExhausted:
            return True
        return False

    def test_floor_matches_source_guard(self):
        from services.source_ingestion import intraday_store
        self.assertEqual(mhs.SOURCE_DISK_FLOOR_BYTES, intraday_store.DISK_FLOOR_BYTES)

    def test_below_equal_and_above_floor_through_collect_and_report(self):
        for free, refused in ((0, True), (INCIDENT_FREE, True), (FLOOR, False), (FLOOR + FRAGMENT, False)):
            with self.subTest(free=free):
                rc, report, _ = self.run_formal({"capacity": _capacity_line(2049, free)})
                source = report["source_capacity"]
                self.assertEqual(self.source_guard_refuses(free), refused)
                self.assertEqual(source["status"], "below_floor" if refused else "meets_floor")
                self.assertEqual([f["available_bytes"] for f in source["filesystems"]], [free])
                found = [f for f in report["findings"] if f["finding"] == "source_disk_below_floor"]
                self.assertEqual([f["available_bytes"] for f in found], [free] if refused else [])
                self.assertEqual(rc, 1 if refused else 0)

    def test_child_mount_device_and_aliases(self):
        _, report, _ = self.run_formal({"capacity": _capacity_line(2049, INCIDENT_FREE)})
        by_dev = {f["device"]: f for f in report["filesystems"]}
        # One row per device; the larger parent filesystem never stands in for the source child mount.
        self.assertEqual(len(by_dev), len(report["filesystems"]))
        self.assertEqual(by_dev[2049]["destinations"], ["/data/source-ingest"])
        self.assertEqual(by_dev[2049]["mount_keys"], ["volume:ingest"])
        self.assertEqual(by_dev[2049]["available_bytes"], INCIDENT_FREE)
        self.assertEqual(by_dev[777]["destinations"], ["/data"])
        self.assertEqual(report["source_capacity"]["filesystems"][0]["filesystem_id"], "abc123")

    def test_contradicting_identity_is_unknown_and_never_mixed(self):
        for host_line in (_capacity_line(2049, 90 * 10 ** 9, "dbed72740520224c"),  # same st_dev, other id
                          _capacity_line(64, 90 * 10 ** 9)):  # other st_dev, same id
            with self.subTest(host_line=host_line):
                _, report, _ = self.run_formal({"capacity": _capacity_line(2049, INCIDENT_FREE)},
                                               host_stat={"/": host_line, "/var/lib/docker": host_line})
                (view,) = report["source_capacity"]["filesystems"]  # both aliases, one identity
                self.assertIsNone(view["shares_filesystem_with_host_root"])
                self.assertIsNone(view["shares_filesystem_with_docker_storage"])
                host = mhs.parse_capacity([f"host|-|-|/|0|{host_line}"])[0]
                rows = {(f["device"], f["filesystem_id"]): f for f in report["filesystems"]}
                source_row = rows[(2049, "abc123")]
                self.assertEqual((source_row["host_paths"], source_row["available_bytes"], source_row["total_bytes"]),
                                 ([], INCIDENT_FREE, view["total_bytes"]))
                host_row = rows[(host["device"], host["filesystem_id"])]
                self.assertEqual((host_row["destinations"], host_row["available_bytes"], host_row["total_bytes"]),
                                 ([], host["available_bytes"], host["total_bytes"]))

    def test_matching_identity_is_shared_and_deduplicated(self):
        _, report, _ = self.run_formal({"capacity": _capacity_line(2049, FLOOR)})
        (view,) = report["source_capacity"]["filesystems"]
        self.assertIs(view["shares_filesystem_with_host_root"], True)
        self.assertIs(view["shares_filesystem_with_docker_storage"], True)
        (row,) = [f for f in report["filesystems"] if f["device"] == 2049]
        self.assertEqual((row["host_paths"], row["destinations"]), (["/", "/var/lib/docker"], ["/data/source-ingest"]))

    def test_timeout_and_invalid_output_are_unknown_never_zero(self):
        for extra, codes in (({"capacity_exit": 124}, [124]), ({"capacity_exit": 1}, [1]),
                             ({"capacity": "garbage"}, []), ({"capacity": "2049 abc 0 1 1"}, []), ({"capacity": ""}, []),
                             ({"capacity": "2049 abc 4096 5242880 1"}, []), ({"capacity": "2049 abc 4096 0 0"}, [])):
            with self.subTest(extra=extra):
                rc, report, _ = self.run_formal(extra)
                source = report["source_capacity"]
                self.assertEqual((source["status"], source["unknown_reason"]), ("unknown", "probe_failed"))
                self.assertEqual(source["filesystems"], [])
                self.assertEqual(source["probe_exit_codes"], codes)
                self.assertEqual(rc, 1)
                self.assertIn("source_capacity_unknown", {f["finding"] for f in report["findings"]})
                self.assertNotIn("source_disk_below_floor", {f["finding"] for f in report["findings"]})

    def test_docker_system_df_timeout_keeps_capacity(self):
        _, report, raw = self.run_formal({"capacity": _capacity_line(2049, FLOOR)}, system_df_exit=124)
        self.assertEqual(report["diagnostics"][0]["stage"], "docker_system_df")
        self.assertEqual(report["diagnostics"][0]["status"], "timeout")
        self.assertEqual(report["source_capacity"]["status"], "meets_floor")
        # Capacity is emitted before the file scans, so a capture truncated during a scan keeps it.
        truncated = raw[:raw.index("@@files")] + "@@transport\nexit|124\n@@end\n"
        partial = mhs.build_report(truncated, {"entries": []})
        self.assertEqual(partial["source_capacity"]["filesystems"][0]["available_bytes"], FLOOR)

    def test_missing_source_mount_is_unknown_even_with_roomy_host(self):
        raw = f"@@time\n{NOW}\n@@capacity\nhost|-|-|/|0|2049 aa 4096 99999999 99999999\n@@mounts\n@@end"
        report = mhs.build_report(raw, {"entries": []})
        self.assertEqual(report["source_capacity"]["unknown_reason"], "mount_not_discovered")
        self.assertEqual(report["source_capacity"]["filesystems"], [])
        self.assertEqual(report["status"], "red")

    def test_legacy_capture_stays_replayable(self):
        report = mhs.build_report(f"@@time\n{NOW}\n@@end", {"entries": []})
        self.assertEqual(report["source_capacity"]["unknown_reason"], "not_collected")
        self.assertEqual(report["status"], "green")

    def test_host_and_docker_storage_comparison(self):
        def raw(docker):
            return "\n".join(["@@time", str(NOW), "@@capacity",
                              "host|-|-|/|0|2049 aa 4096 1000 2000", f"host|-|-|/var/lib/docker|{docker}",
                              "mount|volume:ingest|c1|/data/source-ingest|0|2049 aa 4096 1000 2000", "@@mounts",
                              "c1|source-ingest|volume|volume:ingest|/data/source-ingest|true|scanned|0", "@@end"])
        report = mhs.build_report(raw("0|2064 bb 4096 5 9"), {"entries": []})
        view = report["source_capacity"]["filesystems"][0]
        self.assertIs(view["shares_filesystem_with_host_root"], True)
        self.assertIs(view["shares_filesystem_with_docker_storage"], False)
        self.assertEqual([f["host_paths"] for f in report["filesystems"]], [["/"], ["/var/lib/docker"]])
        view = mhs.build_report(raw("1|"), {"entries": []})["source_capacity"]["filesystems"][0]
        self.assertIsNone(view["shares_filesystem_with_docker_storage"])

    def test_probe_runs_on_gnu_and_busybox_stat(self):
        probe = re.search(r"^capacity_probe='(.*)'$", mhs.REMOTE_SCRIPT, re.M).group(1)
        shells = [["sh"]] + ([["busybox", "sh"]] if shutil.which("busybox") else [])
        for shell in shells:
            with self.subTest(shell=shell):
                proc = subprocess.run([*shell, "-c", probe, "sh", "/"], text=True, capture_output=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                row = mhs.parse_capacity([f"host|-|-|/|0|{proc.stdout.strip()}"])[0]
                self.assertEqual(row["device"], os.stat("/").st_dev)
                self.assertEqual(row["total_bytes"], shutil.disk_usage("/").total)


class PostgresRelationDeduplication(unittest.TestCase):
    def test_dec_03_04_official_replay_counts_telemetry_events_once_and_preserves_history(self):
        manifest = json.loads(mhs.MANIFEST_PATH.read_text(encoding="utf-8"))
        # Previous report mirrors the exact Dec 3/4 official artifact shape (including the legacy duplicate key).
        previous = {
            "schema_version": mhs.SCHEMA_VERSION,
            "collected_at": NOW - 86400,
            "measurements": {
                "schema_table:public.telemetry_events": {"bytes": 5_839_953_920, "files": 0, "lines": 0, "rows": 425_470},
                "table:telemetry_events": {"bytes": 5_839_953_920, "files": 0, "lines": 0, "rows": 425_470},
                "schema_table:reconciliation_drift.work_claims": {"bytes": 68_591_616, "files": 0, "lines": 0, "rows": 34_935},
            },
        }
        raw = "\n".join([
            "@@time", str(NOW),
            "@@tables",
            f"public.telemetry_events|{5_839_953_920 + 110 * MB}|430000",
            "reconciliation_drift.work_claims|68591616|34583",
            "public.telemetry_heartbeat_hourly_summaries|204800|500",
            "@@end",
        ])
        report = mhs.build_report(raw, manifest, previous)
        self.assertEqual(report["status"], "red")

        exceeded_size = [f for f in report["findings"] if f["finding"] == "exceeded_size"]
        exceeded_growth = [f for f in report["findings"] if f["finding"] == "exceeded_growth"]
        self.assertEqual([f["entry_id"] for f in exceeded_size], [
            "schema_table:public.telemetry_events",
            "schema_table:reconciliation_drift.work_claims",
        ])
        self.assertEqual([f["entry_id"] for f in exceeded_growth], ["schema_table:public.telemetry_events"])
        self.assertEqual(report["red_count"], 3)  # 2 exceeded_size + 1 exceeded_growth (no duplicate telemetry_events)
        self.assertNotIn("table:telemetry_events", report["measurements"])
        self.assertNotIn("table:telemetry_heartbeat_hourly_summaries", report["measurements"])

        te_m = report["measurements"]["schema_table:public.telemetry_events"]
        self.assertEqual(te_m["physical_relation"], "public.telemetry_events")
        self.assertEqual(te_m["alias_entry_ids"], ["table:telemetry_events"])
        self.assertAlmostEqual(te_m["growth_per_day"], 110 * MB, delta=1000)

    def test_same_basename_in_different_schemas_are_not_merged(self):
        manifest = {
            "entries": [
                {"kind": "schema_table", "name": "capital.audit_events", "owner": "schema:capital",
                 "bound_status": "unbounded", "register_class": "RC3"},
                {"kind": "schema_table", "name": "governance.audit_events", "owner": "schema:governance",
                 "bound_status": "unbounded", "register_class": "RC3"},
                # Ambiguous legacy unqualified row must not merge or falsely attach when 2 schemas share the basename.
                {"kind": "table", "name": "audit_events", "owner": "legacy", "bound_status": "unbounded",
                 "register_class": "RC3"},
            ]
        }
        raw = "\n".join([
            "@@time", str(NOW),
            "@@tables",
            f"capital.audit_events|{12 * MB}|1000",
            f"governance.audit_events|{34 * MB}|2500",
            "@@end",
        ])
        report = mhs.build_report(raw, manifest)
        self.assertEqual(sorted(report["measurements"]), [
            "schema_table:capital.audit_events",
            "schema_table:governance.audit_events",
        ])
        self.assertEqual(report["measurements"]["schema_table:capital.audit_events"]["bytes"], 12 * MB)
        self.assertEqual(report["measurements"]["schema_table:governance.audit_events"]["bytes"], 34 * MB)
        unbounded = [f for f in report["findings"] if f["finding"] == "unbounded"]
        self.assertEqual([f["entry_id"] for f in unbounded], [
            "schema_table:capital.audit_events",
            "schema_table:governance.audit_events",
        ])

    def test_legacy_unqualified_table_retained_and_history_fallback_preserved(self):
        # 1) Legacy unqualified manifest entry alone still matches and triggers BUDGETS red cap.
        legacy_only = {
            "entries": [{"kind": "table", "name": "telemetry_events", "owner": "telemetry",
                         "bound_status": "bounded", "register_class": "RC3"}]
        }
        raw = f"@@time\n{NOW}\n@@tables\npublic.telemetry_events|{6 * GB}|100\n@@end"
        r1 = mhs.build_report(raw, legacy_only)
        self.assertEqual(r1["status"], "red")
        self.assertEqual([f["entry_id"] for f in r1["findings"]], ["table:telemetry_events"])

        # 2) Transitioning from legacy-only previous report to both qualified + legacy preserves growth_per_day.
        both = {
            "entries": [
                {"kind": "table", "name": "telemetry_events", "owner": "telemetry",
                 "bound_status": "bounded", "register_class": "RC3"},
                {"kind": "schema_table", "name": "public.telemetry_events", "owner": "schema:public",
                 "bound_status": "bounded", "register_class": "RC3"},
            ]
        }
        raw2 = f"@@time\n{NOW + 86400}\n@@tables\npublic.telemetry_events|{6 * GB + 200 * MB}|200\n@@end"
        r2 = mhs.build_report(raw2, both, r1)
        m = r2["measurements"]["schema_table:public.telemetry_events"]
        self.assertAlmostEqual(m["growth_per_day"], 200 * MB, delta=1000)
        self.assertEqual(sorted(f["finding"] for f in r2["findings"]), ["exceeded_growth", "exceeded_size"])
        self.assertEqual(r2["red_count"], 2)


class StageBoundTests(unittest.TestCase):
    def _manifest(self):
        return json.loads(mhs.MANIFEST_PATH.read_text(encoding="utf-8"))

    def test_remote_script_bounds_expensive_stages(self):
        s = mhs.REMOTE_SCRIPT
        self.assertIn("timeout -k 2 25 docker system df", s)
        self.assertIn("timeout -k 2 15 docker stats", s)
        self.assertIn('timeout -k 2 "$budget" docker exec', s)
        self.assertIn('remaining=$((360 - (SECONDS - scan_start)))', s)
        self.assertIn('budget=240', s)
        self.assertIn("@@diagnostics", s)

    def test_stalled_headline_does_not_suppress_report(self):
        raw = audit_raw().replace("@@mounts", "@@mounts")
        raw += "\n"
        raw = raw.replace("@@lines", "@@diagnostics\ndocker_system_df|timeout|124|25\n@@lines", 1)
        rep = mhs.build_report(raw, self._manifest())
        diag = [f for f in rep["findings"] if f["finding"] == "collection_stage_incomplete"]
        self.assertEqual(diag[0]["stage"], "docker_system_df")
        self.assertEqual(diag[0]["severity"], "warning")
        self.assertEqual(rep["diagnostics"][0]["status"], "timeout")

    def test_partial_transport_capture_builds_red_report(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            t = d / "transport.sh"
            t.write_text("#!/bin/bash\ncat >/dev/null\nprintf '@@time\\n%s\\n@@disk\\n' 1794000000\nexit 255\n")
            t.chmod(0o755)
            out = d / "raw.txt"
            mhs.collect(out, t)
            raw = out.read_text()
            self.assertIn("@@transport", raw)
            rep = mhs.build_report(raw, self._manifest())
            self.assertEqual(rep["status"], "red")
            self.assertTrue(any(f["finding"] == "collection_transport_failed" for f in rep["findings"]))

    def test_no_output_transport_failure_still_raises(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            t = d / "transport.sh"
            t.write_text("#!/bin/bash\ncat >/dev/null\nexit 255\n")
            t.chmod(0o755)
            with self.assertRaises(SystemExit):
                mhs.collect(d / "raw.txt", t)


def cpu_raw(*lines, now=NOW):
    return "\n".join(["@@time", str(now), "@@host", "cpus|12", "loadavg|7.10 9.00 12.50", "@@cpu", *lines, "@@end"])


def iso(epoch):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")


class ContainerCpu(unittest.TestCase):
    manifest = {"entries": []}
    START = NOW - 10000

    def row(self, name, cid, usec, started=None, reason="-"):
        return f"{name}|{name}|{cid}|{iso(started or self.START)}|{usec if usec is not None else '-'}|{reason}"

    def test_since_start_and_interval(self):
        prev = mhs.build_report(cpu_raw(self.row("a", "id1", 5_000_000_000), now=NOW - 86400), self.manifest)
        cur = mhs.build_report(cpu_raw(self.row("a", "id1", 5_000_000_000 + 86400 * 2_000_000)), self.manifest, prev)
        r = cur["cpu_table"][0]
        self.assertAlmostEqual(r["cores_since_start"], round((5_000_000_000 + 86400 * 2_000_000) / 1e6 / 10000, 3))
        self.assertEqual(r["cores_interval"], 2.0)
        self.assertIsNone(r["interval_null_reason"])

    def test_recreated_container_is_reset_never_negative(self):
        prev = mhs.build_report(cpu_raw(self.row("a", "id1", 9_000_000_000), now=NOW - 86400), self.manifest)
        for cid, started, usec in (("id2", NOW - 100, 1_000_000), ("id1", self.START, 1_000)):
            cur = mhs.build_report(cpu_raw(self.row("a", cid, usec, started)), self.manifest, prev)
            r = cur["cpu_table"][0]
            self.assertIsNone(r["cores_interval"])
            self.assertEqual(r["interval_null_reason"], "reset")

    def test_missing_cpu_stat_is_null_with_reason(self):
        cur = mhs.build_report(cpu_raw(self.row("a", "id1", None, reason="cpu_stat_unreadable"),
                                       self.row("b", "id2", None, reason="-")), self.manifest)
        for r in cur["cpu_table"]:
            self.assertIsNone(r["cores_since_start"])
            self.assertEqual(r["since_start_null_reason"], "cpu_stat_unreadable")
        self.assertEqual(cur["headline"]["top_containers_by_cpu"], [])

    def test_top_ten_ranking_and_headline(self):
        rows = [self.row(f"c{i:02d}", f"id{i}", (i + 1) * 100_000_000) for i in range(12)]
        cur = mhs.build_report(cpu_raw(*rows), self.manifest)
        top = cur["headline"]["top_containers_by_cpu"]
        self.assertEqual([t["name"] for t in top], [f"c{i:02d}" for i in range(11, 1, -1)])
        self.assertEqual(cur["headline"]["host_cpus"], 12)
        self.assertEqual(cur["headline"]["loadavg"], [7.1, 9.0, 12.5])

    def test_cpu_never_creates_finding_or_red(self):
        cur = mhs.build_report(cpu_raw(self.row("a", "id1", 10 ** 15), self.row("b", "id2", None, reason="cpu_stat_unreadable")),
                               self.manifest)
        self.assertEqual(cur["findings"], [])
        self.assertEqual(cur["status"], "green")

    def test_probe_never_reads_env(self):
        self.assertNotIn("Config.Env", mhs.REMOTE_SCRIPT)


class MarketDataStoreTreeScan(unittest.TestCase):
    def test_market_data_store_metadata_only_tree_scan_with_tripwires_and_orphan(self):
        manifest = json.loads(mhs.MANIFEST_PATH.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            exec_bin_dir = root / "exec-tripwire-bin"
            tripwire_log = root / "tripwire.log"
            _install_content_reader_tripwires(exec_bin_dir, tripwire_log)

            vol_ingest = root / "vol_source_ingest"
            vol_ingest.mkdir()
            snap = vol_ingest / "latest_market_snapshots.jsonl"
            snap.write_bytes(b"s" * 120)
            norm = vol_ingest / "normalized"
            norm.mkdir()
            tiny = norm / "tiny.json"
            tiny.write_bytes(b"{}")

            mds = vol_ingest / "market_data_store"
            mds.mkdir()
            expected_files = 0
            expected_bytes = 0
            for ds in ("tw_price_daily", "tw_broker"):
                for day_idx in range(10):
                    part = mds / "raw" / ds / f"date=2026-12-{day_idx + 1:02d}"
                    part.mkdir(parents=True)
                    for i in range(50):
                        fp = part / f"part-{i}.json"
                        fp.write_bytes(b"x" * 100)
                        expected_files += 1
                        expected_bytes += 100
            outside = root / "outside_secret"
            outside.mkdir()
            (outside / "do_not_count.bin").write_bytes(b"z" * 9999)
            (mds / "ext_link").symlink_to(outside)

            use_real_chmod = os.geteuid() != 0
            sample_body = mds / "raw" / "tw_price_daily" / "date=2026-12-01" / "part-0.json"
            if use_real_chmod:
                sample_body.chmod(0o000)
            try:
                cfg = {
                    "exec_bin_dir": str(exec_bin_dir),
                    "containers": [{
                        "id": "cid-ingest",
                        "name": "pantheon-source-ingest-1",
                        "service": "source-ingest",
                        "mounts": [{
                            "type": "volume",
                            "name": "pantheon_source-ingest-data",
                            "source": "/var/lib/docker/volumes/pantheon_source-ingest-data/_data",
                            "destination": "/data/source-ingest",
                            "rw": True,
                            "host_dir": str(vol_ingest),
                        }],
                    }],
                }
                cfg_path = root / "docker_cfg.json"
                cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
                _write_fake_docker(bin_dir, cfg_path)
                env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
                proc = subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True, env=env, timeout=30)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            finally:
                if use_real_chmod:
                    sample_body.chmod(0o644)

            self.assertFalse(tripwire_log.exists(), f"file-body reader invoked: {tripwire_log}")
            self.assertIn("@tree\t", proc.stdout)
            self.assertNotIn("part-49.json", proc.stdout)
            self.assertNotIn("do_not_count.bin", proc.stdout)

            report = mhs.build_report(proc.stdout, manifest)
            self.assertEqual(report["status"], "green")
            self.assertEqual(report["coverage"]["unreadable_destinations"], [])
            self.assertEqual(report["coverage"]["files_seen"], expected_files + 2)
            mds_m = report["measurements"]["runtime_budget:Source-ingest market_data_store tree"]
            self.assertEqual((mds_m["files"], mds_m["bytes"]), (expected_files, expected_bytes))
            mount_row = report["mounts"][0]
            self.assertEqual(mount_row["files"], expected_files + 2)
            self.assertEqual(mount_row["bytes"], expected_bytes + 122)

            # An orphan temp older than 24h inside market_data_store stays red without double-counting.
            orphan = mds / "raw" / "tw_price_daily" / "date=2026-12-01" / "stale.json.tmp"
            orphan.write_bytes(b"o" * 333)
            old_ts = 1_600_000_000
            os.utime(orphan, (old_ts, old_ts))
            proc2 = subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True, env=env, timeout=30)
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            report2 = mhs.build_report(proc2.stdout, manifest)
            self.assertEqual(report2["status"], "red")
            orphans = [f for f in report2["findings"] if f["finding"] == "orphan_temp_files"]
            self.assertEqual(len(orphans), 1)
            self.assertEqual((orphans[0]["count"], orphans[0]["bytes"]), (1, 333))
            mds_m2 = report2["measurements"]["runtime_budget:Source-ingest market_data_store tree"]
            self.assertEqual((mds_m2["files"], mds_m2["bytes"]), (expected_files, expected_bytes))
            self.assertEqual(report2["mounts"][0]["files"], expected_files + 3)
            self.assertEqual(report2["mounts"][0]["bytes"], expected_bytes + 122 + 333)

    def test_million_file_tree_summary_dedup_and_growth(self):
        manifest = json.loads(mhs.MANIFEST_PATH.read_text(encoding="utf-8"))
        raw = "\n".join([
            "@@time", str(NOW),
            "@@files",
            "@@scan",
            f"@tree\tc1\t2500000\t18500000000\t{NOW - 60}.0\t/data/source-ingest/market_data_store\t2049\t5555",
            f"@tree\tc2\t2500000\t18500000000\t{NOW - 60}.0\t/data/ro-ingest/market_data_store\t2049\t5555",
            "@@scan_end 0",
            "@@mounts",
            "c1|source-ingest|volume|volume:pantheon_source-ingest-data|/data/source-ingest|true|scanned|0",
            "c2|reader|volume|volume:pantheon_source-ingest-data|/data/ro-ingest|false|deduplicated|0",
            "@@end",
        ])
        r1 = mhs.build_report(raw, manifest)
        self.assertEqual(r1["status"], "green")
        self.assertEqual(r1["coverage"]["files_seen"], 2_500_000)
        eid = "runtime_budget:Source-ingest market_data_store tree"
        self.assertEqual((r1["measurements"][eid]["files"], r1["measurements"][eid]["bytes"]), (2_500_000, 18_500_000_000))
        self.assertEqual((r1["mounts"][0]["files"], r1["mounts"][0]["bytes"]), (2_500_000, 18_500_000_000))

        raw2 = raw.replace(f"@@time\n{NOW}", f"@@time\n{NOW + 86400}").replace("18500000000", "18550000000")
        r2 = mhs.build_report(raw2, manifest, r1)
        self.assertAlmostEqual(r2["measurements"][eid]["growth_per_day"], 50_000_000, delta=1000)

    def test_unreadable_market_data_store_stays_red(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            vol_ingest = root / "vol_source_ingest"
            vol_ingest.mkdir()
            mds = vol_ingest / "market_data_store"
            locked = mds / "raw" / "locked"
            locked.mkdir(parents=True)
            (locked / "a.json").write_text("{}")

            use_real_chmod = os.geteuid() != 0
            if use_real_chmod:
                locked.chmod(0o000)
            try:
                cfg = {
                    "containers": [{
                        "id": "cid-ingest",
                        "name": "pantheon-source-ingest-1",
                        "service": "source-ingest",
                        "mounts": [{
                            "type": "volume",
                            "name": "pantheon_source-ingest-data",
                            "source": "/var/lib/docker/volumes/pantheon_source-ingest-data/_data",
                            "destination": "/data/source-ingest",
                            "rw": True,
                            "host_dir": str(vol_ingest),
                            **({} if use_real_chmod else {"scan_exit": 124}),
                        }],
                    }],
                }
                cfg_path = root / "docker_cfg.json"
                cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
                _write_fake_docker(bin_dir, cfg_path)
                env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
                proc = subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True, env=env, timeout=30)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            finally:
                if use_real_chmod:
                    locked.chmod(0o700)

            report = mhs.build_report(proc.stdout, {"entries": []})
            self.assertEqual(report["status"], "red")
            self.assertEqual(report["coverage"]["unreadable_destinations"], ["/data/source-ingest"])
            self.assertIsNone(report["mounts"][0]["files"])
            self.assertIsNone(report["mounts"][0]["bytes"])
            self.assertEqual(report["tree_summaries"], [])
            unreadable = [f for f in report["findings"] if f["finding"] == "unreadable_data_mount"]
            self.assertEqual(len(unreadable), 1)
            self.assertEqual(unreadable[0]["exit_codes"], [13 if use_real_chmod else 124])

    def test_cross_subtree_hardlink_dedup_and_dir_tmp_prefilter(self):
        manifest = json.loads(mhs.MANIFEST_PATH.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            vol_ingest = root / "vol_source_ingest"
            vol_ingest.mkdir()
            mds = vol_ingest / "market_data_store"

            # Create 4 depth-3 subtrees so work spreads across forked workers.
            dirs = [
                mds / "raw" / "ds_a" / "date=2026-12-01",
                mds / "raw" / "ds_b" / "date=2026-12-02",
                mds / "raw" / "ds_c" / "date=2026-12-03",
                mds / "raw" / "ds_d" / "date=2026-12-04",
            ]
            for d in dirs:
                d.mkdir(parents=True)

            # Regular hardlinked file spanning two distinct depth-3 subtrees -> counted once.
            hl_a = dirs[0] / "shared.json"
            hl_a.write_bytes(b"h" * 200)
            os.link(hl_a, dirs[1] / "shared_link.json")

            # Orphan temp hardlinked across two distinct depth-3 subtrees -> emitted once.
            old_ts = 1_600_000_000
            orphan_hl = dirs[2] / "stale_shared.json.tmp"
            orphan_hl.write_bytes(b"t" * 150)
            os.utime(orphan_hl, (old_ts, old_ts))
            os.link(orphan_hl, dirs[3] / "stale_shared_link.json.tmp")

            # Regular file without "tmp" in basename inside a directory whose name contains ".tmp.".
            tmp_dir = dirs[0] / "stage.tmp.work"
            tmp_dir.mkdir()
            dir_matched = tmp_dir / "payload.json"
            dir_matched.write_bytes(b"d" * 75)
            os.utime(dir_matched, (old_ts, old_ts))

            cfg = {
                "containers": [{
                    "id": "cid-ingest",
                    "name": "pantheon-source-ingest-1",
                    "service": "source-ingest",
                    "mounts": [{
                        "type": "volume",
                        "name": "pantheon_source-ingest-data",
                        "source": "/var/lib/docker/volumes/pantheon_source-ingest-data/_data",
                        "destination": "/data/source-ingest",
                        "rw": True,
                        "host_dir": str(vol_ingest),
                    }],
                }],
            }
            cfg_path = root / "docker_cfg.json"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            _write_fake_docker(bin_dir, cfg_path)
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
            proc = subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True, env=env, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)

            report = mhs.build_report(proc.stdout, manifest)
            self.assertEqual(report["status"], "red")
            mds_m = report["measurements"]["runtime_budget:Source-ingest market_data_store tree"]
            self.assertEqual((mds_m["files"], mds_m["bytes"]), (1, 200))
            orphans = [f for f in report["findings"] if f["finding"] == "orphan_temp_files"]
            self.assertEqual(sum(f["count"] for f in orphans), 2)
            self.assertEqual(sum(f["bytes"] for f in orphans), 225)
            self.assertEqual(report["mounts"][0]["files"], 3)
            self.assertEqual(report["mounts"][0]["bytes"], 425)

    def test_worker_permission_error_in_deep_subtree_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            vol_ingest = root / "vol_source_ingest"
            vol_ingest.mkdir()
            mds = vol_ingest / "market_data_store"

            for i in range(4):
                p = mds / "raw" / f"ds_{i}" / "date=2026-12-01"
                p.mkdir(parents=True)
                (p / "ok.json").write_bytes(b"{}")

            # Depth > 3 locked dir inside one worker's subtree.
            deep_locked = mds / "raw" / "ds_2" / "date=2026-12-01" / "locked_deep"
            deep_locked.mkdir()
            (deep_locked / "hidden.json").write_bytes(b"secret")

            use_real_chmod = os.geteuid() != 0
            if use_real_chmod:
                deep_locked.chmod(0o000)
            try:
                cfg = {
                    "containers": [{
                        "id": "cid-ingest",
                        "name": "pantheon-source-ingest-1",
                        "service": "source-ingest",
                        "mounts": [{
                            "type": "volume",
                            "name": "pantheon_source-ingest-data",
                            "source": "/var/lib/docker/volumes/pantheon_source-ingest-data/_data",
                            "destination": "/data/source-ingest",
                            "rw": True,
                            "host_dir": str(vol_ingest),
                            **({} if use_real_chmod else {"scan_exit": 13}),
                        }],
                    }],
                }
                cfg_path = root / "docker_cfg.json"
                cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
                _write_fake_docker(bin_dir, cfg_path)
                env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
                proc = subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True, env=env, timeout=30)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            finally:
                if use_real_chmod:
                    deep_locked.chmod(0o700)

            report = mhs.build_report(proc.stdout, {"entries": []})
            self.assertEqual(report["status"], "red")
            self.assertEqual(report["coverage"]["unreadable_destinations"], ["/data/source-ingest"])
            self.assertIsNone(report["mounts"][0]["files"])
            self.assertIsNone(report["mounts"][0]["bytes"])
            self.assertEqual(report["tree_summaries"], [])
            unreadable = [f for f in report["findings"] if f["finding"] == "unreadable_data_mount"]
            self.assertEqual(len(unreadable), 1)
            self.assertEqual(unreadable[0]["exit_codes"], [13])


class OpenClawSessions(unittest.TestCase):
    UUID = "0b0f6a2e-1c3d-4e5f-8a9b-0c1d2e3f4a5b"

    def _collect(self, root, mounts, exec_bin_dir=None):
        """Run the real remote script against a fake docker; one container per mount."""
        containers = [{"id": f"c{i}", "name": f"oc-{i}", "service": "openclaw-gateway", "mounts": [m]}
                      for i, m in enumerate(mounts)]
        cfg = root / "cfg.json"
        cfg.write_text(json.dumps({"containers": containers, "exec_bin_dir": exec_bin_dir}))
        _write_fake_docker(root, cfg)
        return subprocess.run(["bash", "-s"], input=mhs.REMOTE_SCRIPT, text=True, capture_output=True,
                              timeout=20, check=True,
                              env=dict(os.environ, PATH=f"{root}:{os.environ['PATH']}")).stdout

    @staticmethod
    def _mount(host_dir, **extra):
        return {"type": "volume", "name": "pantheon_openclaw-data", "rw": True,
                "destination": "/home/node/.openclaw", "host_dir": str(host_dir), **extra}

    def _assert_unavailable(self, raw, reason):
        report = mhs.build_report(raw, {"entries": []})
        sessions = report["openclaw_sessions"]
        self.assertEqual((sessions["status"], sessions["unavailable_reason"]), ("unavailable", reason))
        self.assertIsNone(sessions["agents"])
        self.assertIsNone(sessions["totals"])
        found = [f for f in report["findings"] if f["finding"] == "openclaw_sessions_unavailable"]
        self.assertEqual([(f["reason"], f["severity"]) for f in found], [(reason, "warning")])
        self.assertNotIn("exceeded_size", {f["finding"] for f in report["findings"]})

    def test_per_agent_totals_with_real_filename_shapes_without_reading_contents(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = root / "state"
            u = self.UUID
            sizes = {
                f"structured-extraction/sessions/{u}.jsonl": 11,
                f"structured-extraction/sessions/{u}.trajectory.jsonl": 13,
                f"structured-extraction/sessions/{u}.trajectory-path.json": 17,
                "structured-extraction/sessions/sessions.json": 19,
                f"structured-extraction/sessions/{u}.jsonl.deleted.2026-12-22T17-35-00.123Z": 23,
                "main/sessions/sessions.json": 29,
                # Outside agents/<agent>/sessions: never counted.
                "main/agent/auth-profiles.json": 31,
            }
            for rel, size in sizes.items():
                path = state / "agents" / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x" * size)
            (state / "agents/memory-index/sessions").mkdir(parents=True)
            (state / "agents/main/sessions/link.jsonl").symlink_to(state / "agents/main/agent/auth-profiles.json")
            tripwires, log = root / "tripwires", root / "tripwire.log"
            _install_content_reader_tripwires(tripwires, log)

            # Gateway and adapter share the volume: one measurement, not two.
            raw = self._collect(root, [self._mount(state), self._mount(state)], str(tripwires))

            self.assertFalse(log.exists())
            self.assertNotIn(u, raw)
            report = mhs.build_report(raw, {"entries": []})
            self.assertNotIn("openclaw_sessions_unavailable", {f["finding"] for f in report["findings"]})
            sessions = report["openclaw_sessions"]
            self.assertEqual(sessions["status"], "available")
            keys = ("agent", "files", "bytes", "archived_files", "archived_bytes")
            self.assertEqual([tuple(a[k] for k in keys) for a in sessions["agents"]], [
                ("main", 1, 29, 0, 0),
                ("memory-index", 0, 0, 0, 0),
                ("structured-extraction", 5, 83, 1, 23),
            ])
            self.assertEqual(sessions["totals"], {"files": 6, "bytes": 112, "archived_files": 1,
                                                  "archived_bytes": 23})
            # The /data coverage is untouched by this volume.
            self.assertEqual(report["coverage"]["mounts_discovered"], 0)
            self.assertEqual(report["measurements"], {})

    def test_sessions_directory_over_manifest_limit_is_red_per_agent(self):
        limit = 768 * 1024 ** 2
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Sparse files: only the metadata size is large.
            for agent, size in (("main", limit + 1), ("structured-extraction", limit),
                                ("memory-index", 10), ("p1", limit + 2), ("p1-research-child", limit + 3)):
                path = root / "state/agents" / agent / "sessions/a.trajectory.jsonl"
                path.parent.mkdir(parents=True)
                with path.open("wb") as fh:
                    fh.truncate(size)
            report = mhs.build_report(self._collect(root, [self._mount(root / "state")]), {"entries": []})
        red = {f["agent"]: f for f in report["findings"] if f["finding"] == "exceeded_size"}
        self.assertEqual({a: f["bytes"] - f["limit"] for a, f in red.items()},
                         {"main": 1, "p1": 2, "p1-research-child": 3})
        self.assertEqual({f["limit"] for f in red.values()}, {limit})
        self.assertEqual(red["p1"]["entry"], mhs.OPENCLAW_PERSONA_ENTRY)
        self.assertEqual(red["p1-research-child"]["entry"], mhs.OPENCLAW_RESEARCH_CHILD_ENTRY)
        self.assertEqual({f["severity"] for f in red.values()}, {"red"})
        self.assertEqual(report["status"], "red")

    def test_session_limits_are_the_registered_manifest_entries_and_configured_budget(self):
        manifest = json.loads(mhs.MANIFEST_PATH.read_text())
        entries = {e["name"]: e for e in manifest["runtime_budgets"]
                   if e.get("kind") == "gateway_session_directory"}
        names = {*mhs.OPENCLAW_SESSION_ENTRIES.values(), mhs.OPENCLAW_RESEARCH_CHILD_ENTRY,
                 mhs.OPENCLAW_PERSONA_ENTRY}
        self.assertEqual(names, set(entries))
        for name in names:
            self.assertIn("maxDiskBytes=768mb", entries[name]["cap"])
        script = (mhs.REPO_ROOT / "scripts/openclaw-configure-shared-model-pool.sh").read_text()
        self.assertIn('"maxDiskBytes":"768mb"', script)
        self.assertEqual(mhs.OPENCLAW_SESSIONS_MAX_BYTES, 768 * 1024 ** 2)

    def test_missing_or_unreadable_is_unavailable_with_reason_never_zero(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty = root / "empty"
            empty.mkdir()
            self._assert_unavailable(self._collect(root, []), "mount_not_found")
            self._assert_unavailable(self._collect(root, [self._mount(root / "gone")]), "mount_path_missing")
            self._assert_unavailable(self._collect(root, [self._mount(empty)]), "agents_directory_missing")
            for code, reason in ((13, "unreadable"), (124, "scan_timeout"), (1, "scan_failed")):
                self._assert_unavailable(self._collect(root, [self._mount(empty, fail_exit=code)]), reason)
            self._assert_unavailable(
                self._collect(root, [self._mount(empty), self._mount(empty, name="other")]), "multiple_volumes")

    def test_partial_listing_is_discarded(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "state/agents/main/sessions").mkdir(parents=True)
            broken = root / "broken"
            broken.mkdir()
            find = broken / "find"
            find.write_text("#!/bin/sh\nprintf 'f\\t7\\tmain/sessions/a.jsonl\\n'\nexit 1\n")
            find.chmod(0o755)
            raw = self._collect(root, [self._mount(root / "state")], str(broken))
            self.assertNotIn("agent\tmain", raw)
            self._assert_unavailable(raw, "scan_failed")

    def test_truncated_and_legacy_captures(self):
        self._assert_unavailable("@@time\n%d\n@@openclaw_sessions\n@@end" % NOW, "collection_incomplete")
        legacy = mhs.build_report("@@time\n%d\n@@end" % NOW, {"entries": []})
        self.assertEqual(legacy["openclaw_sessions"]["unavailable_reason"], "not_collected")
        self.assertEqual(legacy["findings"], [])


class SweepLocalTempDriftSafeguards(unittest.TestCase):
    def test_all_four_drift_slots_enforce_content_and_existing_gates(self):
        import fcntl
        import time

        now_ns = time.time_ns()
        hour_ns = 3600 * 10**9
        real_bytes = b'{"e0":{"evaluation_id":"e0"},"e5":{"evaluation_id":"e5"}}\n'
        diff_single = b'{"e0":{"evaluation_id":"e0"},"e3":{"evaluation_id":"e3"}}\n'
        diff_concat = b'{"e0":{"evaluation_id":"e0"}}\n{"e4":{"evaluation_id":"e4"}}\n'
        lone_surrogate = b'{"e0":{"v":"\\ud800"}}'
        deep_nested = ('{"e0":' + ("[" * 260) + ("]" * 260) + "}").encode("utf-8")
        corrupt = b'{"e0":{"evaluation_id":"e0"'

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for store_name in sorted(mhs._RECONCILIATION_DRIFT_STORES):
                slots = (
                    f"{store_name}.tmp",
                    f".{store_name}.tmp",
                    f"{store_name}.fallback.tmp",
                    f"{store_name}.fallbk02.tmp",
                )
                for idx, name in enumerate(slots):
                    drift_dir = root / store_name.replace(".", "_") / f"case_{idx}" / "reconciliation-drift"
                    drift_dir.mkdir(parents=True)
                    target = drift_dir / store_name
                    lock_path = drift_dir / f".{store_name}.lock"
                    temp = drift_dir / name
                    target.write_bytes(real_bytes)
                    lock_path.touch()

                    def age(temp_h: int, real_h: int = 1) -> None:
                        os.utime(target, ns=(now_ns - real_h * hour_ns, now_ns - real_h * hour_ns))
                        os.utime(temp, ns=(now_ns - temp_h * hour_ns, now_ns - temp_h * hour_ns))

                    for protected in (diff_single, diff_concat, lone_surrogate, deep_nested):
                        temp.write_bytes(protected)
                        age(48)
                        self.assertEqual(mhs.sweep_local_temp(target, name, apply=False), "possible_recovery")
                        self.assertEqual(mhs.sweep_local_temp(target, name, apply=True), "possible_recovery")
                        self.assertEqual(temp.read_bytes(), protected)

                    temp.write_bytes(corrupt)
                    age(1, real_h=0)
                    self.assertEqual(mhs.sweep_local_temp(target, name, apply=False), "recent")
                    age(48, real_h=72)
                    self.assertEqual(mhs.sweep_local_temp(target, name, apply=False), "possible_recovery")
                    age(48, real_h=1)
                    with lock_path.open("r+b") as lock_fh:
                        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        self.assertEqual(mhs.sweep_local_temp(target, name, apply=False), "busy_or_unavailable")
                    self.assertEqual(mhs.main(["sweep-local", str(target), name]), 0)
                    self.assertTrue(temp.exists())
                    self.assertEqual(mhs.main(["sweep-local", str(target), name, "--apply"]), 0)
                    self.assertFalse(temp.exists())

                    temp.write_bytes(real_bytes)
                    age(48, real_h=1)
                    self.assertEqual(mhs.sweep_local_temp(target, name, apply=False), "eligible")
                    self.assertEqual(mhs.sweep_local_temp(target, name, apply=True), "removed")
                    self.assertFalse(temp.exists())

                    temp.symlink_to(target)
                    self.assertEqual(mhs.sweep_local_temp(target, name, apply=False), "unsafe_identity")
                    self.assertTrue(temp.is_symlink())

            # Non-store dotless fallback and arbitrary dotless 8-char suffix remain rejected.
            neg_dir = root / "negative" / "reconciliation-drift"
            neg_dir.mkdir(parents=True)
            for target_name, bad_sibling in (
                ("consumer-worker-state.json", "consumer-worker-state.json.fallback.tmp"),
                ("drift_evaluations.json", "drift_evaluations.json.ab12_c34.tmp"),
            ):
                neg_target = neg_dir / target_name
                neg_target.write_bytes(real_bytes)
                (neg_dir / f".{target_name}.lock").touch()
                neg_temp = neg_dir / bad_sibling
                neg_temp.write_bytes(corrupt)
                os.utime(neg_target, ns=(now_ns - hour_ns, now_ns - hour_ns))
                os.utime(neg_temp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))
                self.assertEqual(mhs.sweep_local_temp(neg_target, bad_sibling, apply=False), "unknown_sibling")
                self.assertEqual(mhs.sweep_local_temp(neg_target, bad_sibling, apply=True), "unknown_sibling")
                self.assertEqual(neg_temp.read_bytes(), corrupt)

    def test_drift_short_reads_and_premature_eof_preserve_temp(self):
        import time
        from unittest.mock import patch

        now_ns = time.time_ns()
        hour_ns = 3600 * 10**9
        real_read = os.read

        def _id(path: Path) -> tuple[int, int]:
            st = path.lstat()
            return (st.st_dev, st.st_ino)

        def _make_hook(mode_by_id: dict[tuple[int, int], str]):
            counts: dict[tuple[int, int], int] = {}

            def _hook(fd: int, n: int) -> bytes:
                try:
                    st = os.fstat(fd)
                    key = (st.st_dev, st.st_ino)
                except OSError:
                    key = None
                mode = mode_by_id.get(key) if key is not None else None
                if mode is None:
                    return real_read(fd, n)
                cnt = counts.get(key, 0) + 1
                counts[key] = cnt
                if mode == "first_128" and cnt == 1:
                    return real_read(fd, min(n, 128))
                if mode == "tail_128" and cnt == 2:
                    return real_read(fd, min(n, 128))
                if mode == "eof_first" and cnt == 1:
                    return b""
                return real_read(fd, n)

            return _hook

        with tempfile.TemporaryDirectory() as td:
            drift_dir = Path(td) / "reconciliation-drift"
            drift_dir.mkdir(parents=True)
            target = drift_dir / "drift_evaluations.json"
            lock_path = drift_dir / ".drift_evaluations.json.lock"
            real_bytes = b'{"e1":{"evaluation_id":"e1"}}\n'
            small_diff = json.dumps({"e2": {"body": "x" * 200}}).encode("utf-8")
            large_diff = json.dumps({"e2": {"body": "x" * 5000}}).encode("utf-8")
            corrupt = b'{"e2":{"body":"' + b"z" * 200

            target.write_bytes(real_bytes)
            lock_path.touch()
            os.utime(target, ns=(now_ns - hour_ns, now_ns - hour_ns))

            for temp_name in (
                "drift_evaluations.json.tmp",
                "drift_evaluations.json.fallback.tmp",
                "drift_evaluations.json.fallbk02.tmp",
            ):
                temp = drift_dir / temp_name
                for payload, mode in (
                    (small_diff, "first_128"),
                    (large_diff, "tail_128"),
                    (small_diff, "eof_first"),
                ):
                    temp.write_bytes(payload)
                    os.utime(temp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))
                    with patch("os.read", side_effect=_make_hook({_id(temp): mode})):
                        self.assertEqual(
                            mhs.sweep_local_temp(target, temp.name, apply=False),
                            "possible_recovery",
                        )
                    with patch("os.read", side_effect=_make_hook({_id(temp): mode})):
                        self.assertEqual(
                            mhs.sweep_local_temp(target, temp.name, apply=True),
                            "possible_recovery",
                        )
                    self.assertEqual(temp.read_bytes(), payload)

                # Premature EOF on byte-identical pair must not remove
                temp.write_bytes(real_bytes)
                os.utime(temp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))
                with patch("os.read", side_effect=_make_hook({_id(temp): "eof_first"})):
                    self.assertEqual(
                        mhs.sweep_local_temp(target, temp.name, apply=False),
                        "possible_recovery",
                    )
                with patch("os.read", side_effect=_make_hook({_id(temp): "eof_first"})):
                    self.assertEqual(
                        mhs.sweep_local_temp(target, temp.name, apply=True),
                        "possible_recovery",
                    )
                self.assertTrue(temp.exists())

                # Genuinely truncated temp remains eligible/removed even with first-read 128 B cap
                temp.write_bytes(corrupt)
                os.utime(temp, ns=(now_ns - 48 * hour_ns, now_ns - 48 * hour_ns))
                with patch("os.read", side_effect=_make_hook({_id(temp): "first_128"})):
                    self.assertEqual(
                        mhs.sweep_local_temp(target, temp.name, apply=False),
                        "eligible",
                    )
                with patch("os.read", side_effect=_make_hook({_id(temp): "first_128"})):
                    self.assertEqual(
                        mhs.sweep_local_temp(target, temp.name, apply=True),
                        "removed",
                    )
                self.assertFalse(temp.exists())


if __name__ == "__main__":
    unittest.main()
