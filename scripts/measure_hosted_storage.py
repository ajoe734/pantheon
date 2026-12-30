#!/usr/bin/env python3
"""Daily read-only measurement of hosted storage against docs/operations/storage-manifest.json.

RC3 WP3.3 of docs/operations/remediation-plan-20261117.md.

Two read-only measurement modes:

  collect   Runs on the CI runner. Sends ONE fixed read-only script to the hosted VM through
            scripts/dev_vm_ssh.sh (``bash -s`` on stdin) and writes the raw output to a file.
            The remote script inspects running containers for declared mounts at /data or /data/*,
            lists file names, sizes, mtimes and (dev, ino) metadata inside each unique backing data
            mount (never exporting file contents, never container environment, never writable layers, never
            unrelated mounts outside /data), attributes queue space and stale paper temp contents
            with read-only probes, records mount scan coverage, stats the free space and filesystem
            identity of each unique data mount from inside a container that mounts it, runs SELECT-only SQL
            on catalog views through ``docker exec psql`` (default_transaction_read_only=on) and
            prints disk, docker and memory headline numbers, and per container memory limit,
            cgroup memory.peak, memory.events max and oom_kill and docker restart count. It writes nothing on hosted.
  report    Pure function of (raw collection, manifest, previous report). Exit 1 when a declared
            bound is exceeded, an orphan temp file exists, mount discovery fails, a declared
            /data mount cannot be read, or /data/source-ingest free space is below the source
            guard floor or unmeasured; 0 otherwise.

The openclaw-data volume mounted at /home/node/.openclaw is measured separately: per agent bytes and
file counts of agents/<agent>/sessions, with archived transcripts broken out. Metadata only, and only
per agent totals leave the VM. An agent whose sessions directory exceeds the byte limit of its manifest
entry is red; an unavailable measurement is a warning, never zero.

Separate local maintenance: sweep-local checks one named temporary sibling under the owner lock.
Only explicit --apply removes an eligible file. This command has no SSH or collection path.

Growth of the measurement itself: one JSON report per day, kept by workflow artifact retention.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import posixpath
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = REPO_ROOT / "docs" / "operations" / "storage-manifest.json"
SCHEMA_VERSION = "hosted_storage_report.v1"
UNKNOWN_AGE_SECONDS = 7 * 86400
ORPHAN_TEMP_AGE_SECONDS = 86400
# Same store path and free-space floor as the source guard (services/source_ingestion/intraday_store.py
# DISK_FLOOR_BYTES: refuse when free < floor); the test suite holds the two equal.
SOURCE_STORE_PATH = "/data/source-ingest"
SOURCE_DISK_FLOOR_BYTES = 20 * 1024 ** 3
OPENCLAW_STATE_PATH = "/home/node/.openclaw"
OPENCLAW_SCAN_REASONS = {2: "mount_path_missing", 3: "agents_directory_missing", 13: "unreadable",
                         124: "scan_timeout", 137: "scan_timeout"}
GB = 1000 ** 3
MB = 1000 ** 2
# session.maintenance maxDiskBytes ("768mb" is binary in OpenClaw), applied to each agent sessions
# directory on its own; scripts/openclaw-configure-shared-model-pool.sh sets it.
OPENCLAW_SESSIONS_MAX_BYTES = 768 * 1024 ** 2
# The manifest runtime_budgets entry of each session directory family.
OPENCLAW_SESSION_ENTRIES = {
    agent: f"OpenClaw {agent} session directory (/home/node/.openclaw/agents/{agent}/sessions)"
    for agent in ("main", "structured-extraction", "memory-index")
}
OPENCLAW_RESEARCH_CHILD_ENTRY = ("OpenClaw research-child session directories "
                                 "(/home/node/.openclaw/agents/<persona>-research-child/sessions)")
OPENCLAW_PERSONA_ENTRY = ("OpenClaw persona and consultation agent session directory "
                          "(/home/node/.openclaw/agents/<persona or consultation agent>/sessions)")

# Numeric budgets for manifest entries, keyed by manifest name. The manifest `cap` text is prose;
# these are the numbers the daily run enforces. max_bytes is a hosted-scale ceiling,
# max_growth_per_day is bytes/day compared with the change since the previous run.
# An unbounded entry with no budget here is reported as "unbounded", not exceeded.
BUDGETS: dict[str, dict[str, int]] = {
    "public.telemetry_events": {"max_bytes": 5 * GB, "max_growth_per_day": 100 * MB},
    "telemetry_events": {"max_bytes": 5 * GB, "max_growth_per_day": 100 * MB},
    "trade_journey_projection.event_receipts": {"max_bytes": 500 * MB, "max_growth_per_day": 50 * MB},
    "reconciliation_drift.work_claims": {"max_bytes": 50 * MB, "max_growth_per_day": 5 * MB},
    "downstream_health.sqlite3": {"max_bytes": 100 * MB, "max_growth_per_day": 10 * MB},
    "latest_market_snapshots.jsonl": {"max_bytes": 100 * MB, "max_growth_per_day": 10 * MB},
    "/data/source-ingest/latest_market_snapshots.jsonl": {"max_bytes": 100 * MB, "max_growth_per_day": 10 * MB},
    "distillation_job_queue.sqlite3": {"max_bytes": 500 * MB, "max_growth_per_day": 100 * MB},
    "job_queue.sqlite3": {"max_bytes": 500 * MB, "max_growth_per_day": 100 * MB},
    "/data/source-ingest/distill_job_queue.jsonl": {"max_bytes": 100 * MB, "max_growth_per_day": 50 * MB},
    **{name: {"max_bytes": OPENCLAW_SESSIONS_MAX_BYTES} for name in (
        *OPENCLAW_SESSION_ENTRIES.values(), OPENCLAW_RESEARCH_CHILD_ENTRY, OPENCLAW_PERSONA_ENTRY)},
}

TEMP_RE = re.compile(r"(\.tmp($|[.\-_])|\.tmp[0-9a-z_]*$|\.part(ial)?$|\.new$|(^|/)\.?tmp[0-9a-z_]{4,}[^/]*$)", re.I)
SIDECAR_RE = re.compile(r"-(wal|shm|journal)$")

# ---------------------------------------------------------------------------- remote (read only)

# Restricted to the two writer containers and their inspected data mounts.
# Return aggregate sizes and classification metadata only. No payload leaves
# the container. Bound the process itself even if docker exec disconnects.
QUEUE_PROBE = r'''
import json, signal, sqlite3, stat, sys, time
from contextlib import closing
from pathlib import Path

signal.alarm(50)
path = Path(sys.argv[1])
def signature(p):
    info = p.lstat()
    if not stat.S_ISREG(info.st_mode) or p.resolve() != p:
        raise ValueError("not a regular store")
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size

def snapshot():
    main = signature(path)
    for suffix in ("-wal", "-journal"):
        try:
            side = signature(Path(str(path) + suffix))
        except FileNotFoundError:
            continue
        if side[-1]:
            return None
    return main

def measure():
    # mode=ro alone may create WAL/SHM files. immutable never creates them
    # but ignores WAL, so reject nonempty journals and any change mid-read.
    before = snapshot()
    if before is None:
        return {"status": "journal_present"}
    now = time.time()
    until = time.monotonic() + 45
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=1)) as c:
        c.execute("PRAGMA query_only = ON")
        c.execute("PRAGMA temp_store = MEMORY")
        c.set_progress_handler(lambda: int(time.monotonic() >= until), 10000)
        c.execute("BEGIN")
        out = {key: c.execute("PRAGMA " + key).fetchone()[0]
               for key in ("page_size", "page_count", "freelist_count")}
        out.update(status="ok", file_bytes=before[-1], wal_bytes=0, observed_at=int(now))
        out["status_counts"] = dict(c.execute("SELECT status,count(*) FROM distillation_outbox GROUP BY status"))
        out["pruned_rows"] = c.execute("SELECT count(*) FROM distillation_outbox WHERE pruned_at IS NOT NULL").fetchone()[0]
        # Aggregate a single scan without sorting payloads into a temp B-tree.
        buckets = ("protected", "pruned", "unknown", "expired_unpruned",
                   "unexpired_market_skip", "unexpired_other")
        sums = ",".join(f"coalesce(sum(n) FILTER (WHERE bucket={i}),0)" for i in range(len(buckets)))
        totals = c.execute(f"""
            SELECT {sums} FROM (
                SELECT CASE WHEN o.status IN ('pending','leased','retry_wait','dead_letter') THEN 0
                            WHEN o.pruned_at IS NOT NULL THEN 1
                            WHEN o.processed_at IS NULL THEN 2
                            WHEN o.processed_at < ? THEN 3
                            WHEN o.status='skipped' AND o.source_type='market' AND o.skip_code='market_source'
                                 THEN 4 ELSE 5 END AS bucket,
                       length(CAST(s.payload_json AS BLOB)) AS n
                FROM distillation_outbox o JOIN distillation_source_versions s USING(source_id,source_digest)
                LIMIT -1 OFFSET 0
            )""", (now - 7*86400,)).fetchone()
        out["source_payload_bytes"] = dict(zip(buckets, totals))
        out["dead_letters"] = {k: {"count": n, "bytes": size} for k,n,size in c.execute("""
            SELECT bucket,count(*),sum(n) FROM (
                SELECT CASE WHEN resolved_at IS NULL THEN 'unresolved'
                            WHEN resolved_at < ? THEN 'resolved_expired' ELSE 'resolved_unexpired' END AS bucket,
                       length(CAST(payload_json AS BLOB)) AS n
                FROM distillation_dead_letters LIMIT -1 OFFSET 0
            ) GROUP BY bucket""", (now - 30*86400,))}
        out["compaction"] = dict(zip(("pruned_bytes","batches","last_packed_bytes"), c.execute(
            "SELECT pruned_bytes,batches,packed_bytes FROM distillation_compaction WHERE singleton=1").fetchone()))
        out["allocation"] = None
        if c.execute("SELECT sqlite_compileoption_used('ENABLE_DBSTAT_VTAB')").fetchone()[0]:
            out["allocation"] = {k: {"bytes": size, "payload_bytes": used} for k,size,used in c.execute("""
                SELECT CASE WHEN type='index' THEN 'indexes' WHEN name='distillation_outbox' THEN 'outbox'
                            WHEN name='distillation_source_versions' THEN 'versions' ELSE 'other' END AS bucket,
                       sum(pgsize),sum(payload) FROM dbstat JOIN sqlite_master USING(name)
                 WHERE aggregate=1 GROUP BY bucket""")}
    return out if before == snapshot() else {"status": "changed_during_read"}

print(json.dumps(measure()))
'''

PAPER_PROBE = r'''
import json, os, signal, stat, sys, time
from pathlib import Path
from services.foundation.reliable_delivery import (
    extract_stale_temp_target, files_byte_identical, inspect_json_object_file,
)
from services.paper_fleet_reconciler.paper_fleet_reconciler import (
    PaperFleetReconciler as Fleet, _RETIRED_BINDING_STORE_RE,
)

signal.alarm(30)
root = Path(sys.argv[1])
if not stat.S_ISDIR(root.lstat().st_mode) or root.resolve() != root:
    raise ValueError("not the performance store")

def classify(path, info, row):
    name = extract_stale_temp_target(path.name, _RETIRED_BINDING_STORE_RE)
    if not name or name.startswith((".", "paper-account-")):
        return "unrecognized_or_account"
    target = root / name
    state, sig = Fleet._lstat_file_state(target)
    row.update(target_state=state, target_bytes=sig[-1] if sig else None)
    if state == "unverifiable":
        return "protected_unverifiable_target"
    outbox = name.endswith(".lifecycle-outbox.json")
    check = inspect_json_object_file(path, inspect_outbox_pending=outbox)
    row.update(outbox=outbox, inspection=check["status"])
    if check["status"] == "invalid":
        return "candidate_corrupt"
    if check["status"] != "valid":
        return "protected_unreadable"
    if outbox:
        row.update(schema_v1=check["schema_version"] == "paper_lifecycle_telemetry_outbox.v1",
                   duplicate_keys=check["has_duplicate_keys"], pending_empty=check["pending_empty"])
        if (not row["schema_v1"] or row["duplicate_keys"] or
                not Fleet._outbox_has_list_pending(path, expected_sig=Fleet._stat_identity_sig(info))):
            return "protected_unverifiable_outbox"
    same = bool(sig and files_byte_identical(path, target))
    if (state, sig) != Fleet._lstat_file_state(target):
        return "protected_changed_target"
    row["byte_identical"] = same
    if outbox and check["pending_empty"]:
        return "candidate_empty_pending"
    if same:
        return "candidate_identical"
    if outbox:
        return "protected_differing_pending" if sig else "protected_pending_absent_target"
    return "protected_different_or_absent"

# Candidate describes content only. The leader alone can check live, paused,
# desired, lock and fence state. Never infer deletion authority from age.
rows = []
now = time.time()
truncated = False
with os.scandir(root) as entries:
    for entry in entries:
        if not entry.name.endswith(".tmp"):
            continue
        path = Path(entry.path)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or now - info.st_mtime <= 86400:
            continue
        if len(rows) == 16:
            truncated = True
            break
        row = {"bytes": info.st_size, "age_seconds": int(now - info.st_mtime)}
        row["classification"] = classify(path, info, row)
        if Fleet._lstat_file_state(path) != ("regular", Fleet._stat_identity_sig(info)):
            row = {"classification": "protected_changed_temp"}
        rows.append(row)
print(json.dumps({"status": "ok", "binding_state_checked": False, "truncated": truncated, "files": rows}))
'''


REMOTE_SCRIPT = r"""#!/bin/bash
# Read-only hosted storage probe. Prints names, sizes, mtimes and counters. Writes nothing.
set -u
export LC_ALL=C
echo "@@time"; date -u +%s
echo "@@disk"; df -B1 --output=source,size,used,avail,target / /var/lib/docker 2>/dev/null
echo "@@free"; free -b 2>/dev/null
# Every expensive stage is time-bounded; a stalled stage is recorded under @@diagnostics
# (stage|status|exit_code|seconds) and never suppresses the rest of the report.
diagnostics=""
t0=$SECONDS
echo "@@docker_df"
timeout -k 2 25 docker system df --format '{{json .}}' 2>/dev/null
rc=$?
[ "$rc" -eq 0 ] || diagnostics="${diagnostics}docker_system_df|$([ "$rc" -eq 124 ] && echo timeout || echo failed)|${rc}|$((SECONDS - t0))"$'\n'
t0=$SECONDS
echo "@@docker_stats"
timeout -k 2 15 docker stats --no-stream --format '{{json .}}' 2>/dev/null
rc=$?
[ "$rc" -eq 0 ] || diagnostics="${diagnostics}docker_stats|$([ "$rc" -eq 124 ] && echo timeout || echo failed)|${rc}|$((SECONDS - t0))"$'\n'
echo "@@memory"
# One line per running container: name|service|restarts|limit|peak|max|oom_kill|created.
# Reads docker inspect and world-readable cgroup files only; "-" when a value is unavailable.
for id in $(docker ps -q --no-trunc 2>/dev/null); do
  meta="$(docker inspect -f '{{.Name}}|{{index .Config.Labels "com.docker.compose.service"}}|{{.RestartCount}}' "$id" 2>/dev/null)" || continue
  d="/sys/fs/cgroup/system.slice/docker-$id.scope"
  lim=-; peak=-
  read -r lim < "$d/memory.max" 2>/dev/null || lim=-
  read -r peak < "$d/memory.peak" 2>/dev/null || peak=-
  mx="$(awk '$1=="max"{print $2}' "$d/memory.events" 2>/dev/null)"
  oom="$(awk '$1=="oom_kill"{print $2}' "$d/memory.events" 2>/dev/null)"
  created="$(docker inspect -f '{{.Created}}' "$id" 2>/dev/null)"
  printf '%s|%s|%s|%s|%s|%s\n' "$meta" "$lim" "$peak" "${mx:--}" "${oom:--}" "${created:--}" | sed 's/^\///'
done
echo "@@host"
# Host CPU count and load averages (read only).
printf 'cpus|%s\n' "$(nproc 2>/dev/null || echo -)"
printf 'loadavg|%s\n' "$(cut -d' ' -f1-3 /proc/loadavg 2>/dev/null || echo -)"
echo "@@cpu"
# One line per running container: name|service|id|started_at|usage_usec|reason. Cumulative CPU time comes from
# the world-readable cgroup cpu.stat; the format strings read no container settings or secrets.
for id in $(docker ps -q --no-trunc 2>/dev/null); do
  meta="$(docker inspect -f '{{.Name}}|{{index .Config.Labels "com.docker.compose.service"}}|{{.Id}}|{{.State.StartedAt}}' "$id" 2>/dev/null)" || continue
  f="/sys/fs/cgroup/system.slice/docker-$id.scope/cpu.stat"
  if [ -r "$f" ]; then
    usec="$(awk '$1=="usage_usec"{print $2}' "$f" 2>/dev/null)"
    if [ -n "$usec" ]; then reason=-; else usec=-; reason=usage_usec_missing; fi
  else
    usec=-; reason=cpu_stat_unreadable
  fi
  printf '%s|%s|%s\n' "$meta" "$usec" "$reason" | sed 's/^\///'
done
# Discover declared /data mounts across running containers (read-only metadata only).
# Starts find at each discovered mount root so child mounts below /data (e.g. /data/source-ingest)
# are traversed with -xdev while never scanning writable layers or unrelated mounts outside /data.
# Never suppress docker ps / docker inspect failures: any persistent error is emitted under
# @@mount_errors so reporting fails closed rather than certifying green coverage.
mount_candidates=""
mount_errors=""
openclaw_candidates=""
ps_out="$(docker ps -q --no-trunc 2>/dev/null)"
ps_rc=$?
if [ "$ps_rc" -ne 0 ]; then
  ps_out="$(docker ps -q --no-trunc 2>/dev/null)"
  ps_rc=$?
fi
if [ "$ps_rc" -ne 0 ]; then
  mount_errors="${mount_errors}docker_ps|-|${ps_rc}"$'\n'
else
  for id in $ps_out; do
    rows="$(docker inspect -f '{{$name := .Name}}{{$svc := index .Config.Labels "com.docker.compose.service"}}{{range .Mounts}}{{$name}}|{{$svc}}|{{.Type}}|{{.Name}}|{{.Source}}|{{.Destination}}|{{.RW}}{{"\n"}}{{end}}' "$id" 2>/dev/null)"
    ins_rc=$?
    if [ "$ins_rc" -ne 0 ]; then
      rows="$(docker inspect -f '{{$name := .Name}}{{$svc := index .Config.Labels "com.docker.compose.service"}}{{range .Mounts}}{{$name}}|{{$svc}}|{{.Type}}|{{.Name}}|{{.Source}}|{{.Destination}}|{{.RW}}{{"\n"}}{{end}}' "$id" 2>/dev/null)"
      ins_rc=$?
    fi
    if [ "$ins_rc" -ne 0 ]; then
      mount_errors="${mount_errors}docker_inspect|${id}|${ins_rc}"$'\n'
      continue
    fi
    while IFS='|' read -r raw_name svc mtype mname msrc mdst mrw; do
      [ -n "$mdst" ] || continue
      c="${raw_name#/}"
      svc="${svc:-$c}"
      dst="$mdst"
      while [ "$dst" != "/" ] && [ "${dst%/}" != "$dst" ]; do
        dst="${dst%/}"
      done
      if [ "$dst" = /home/node/.openclaw ]; then
        okey="$(printf '%s|%s|%s' "$mtype" "$mname" "$msrc" | sha256sum | cut -c1-16)"
        openclaw_candidates="${openclaw_candidates}${okey}|${c}"$'\n'
      fi
      case "$dst" in
        /data|/data/*) ;;
        *) continue ;;
      esac
      if [ "$mtype" = "volume" ] && [ -n "$mname" ]; then
        mkey="volume:${mname}"
      elif [ -n "$msrc" ]; then
        shash="$(printf '%s' "$msrc" | sha256sum | cut -c1-16)"
        mkey="${mtype}:${shash}"
      else
        mkey="${mtype}:${c}:${dst}"
      fi
      rw_rank=1
      [ "$mrw" = "true" ] && rw_rank=0
      mount_candidates="${mount_candidates}${rw_rank}|${dst}|${c}|${svc}|${mtype}|${mkey}|${mrw}"$'\n'
    done <<EOF_MOUNTS
$rows
EOF_MOUNTS
  done
fi

# Capacity of each unique backing mount, statted from inside a container that mounts it (statvfs of
# that mount, the same numbers the source disk guard reads). Runs before the file scans so that a
# slow scan or docker system df never costs the capacity result. Line:
# scope|mount_key|container|path|exit_code|dev fsid fragment_size avail_blocks total_blocks
capacity_probe='d="$(stat -c %d "$1")" || exit 1; f="$(stat -f -c "%i %S %a %b" "$1")" || exit 1; echo "$d $f"'
echo "@@capacity"
for p in / /var/lib/docker; do
  out="$(timeout -k 2 5 sh -c "$capacity_probe" sh "$p" 2>/dev/null)"
  printf 'host|-|-|%s|%s|%s\n' "$p" "$?" "$out"
done
declare -A capacity_done=()
capacity_start=$SECONDS
# The source store is probed first so that stalled mounts elsewhere cannot starve it.
ordered_mounts="$(printf '%s' "$mount_candidates" | LC_ALL=C sort -t'|' -k1,1 -k2,2 -k3,3)"
while IFS='|' read -r rw_rank dst c svc mtype mkey mrw; do
  [ -n "$dst" ] || continue
  [ -z "${capacity_done["$mkey|$dst"]:-}" ] || continue
  if [ $((SECONDS - capacity_start)) -ge 60 ]; then
    out=""; rc=124
  else
    out="$(timeout -k 2 5 docker exec "$c" sh -c "$capacity_probe" sh "$dst" 2>/dev/null)"
    rc=$?
  fi
  [ "$rc" -ne 0 ] || capacity_done["$mkey|$dst"]=1
  printf 'mount|%s|%s|%s|%s|%s\n' "$mkey" "$c" "$dst" "$rc" "$out"
done <<EOF_CAPACITY
$(printf '%s\n' "$ordered_mounts" | grep -F '|/data/source-ingest|'; printf '%s\n' "$ordered_mounts" | grep -vF '|/data/source-ingest|')
EOF_CAPACITY

echo "@@files"
declare -A mount_scanned=() timed_out=()
mount_report=""
scan_start=$SECONDS
if [ -n "$mount_candidates" ]; then
  # Keep writable views canonical. Within each group, scan the large source last.
  sorted_mounts="$(printf '%s\n' "$ordered_mounts" | awk -F'|' '
    { print $1, ($2 == "/data/source-ingest" ? 1 : 0), NR, $0 }
  ' | sort -k1,1n -k2,2n -k3,3n | cut -d" " -f4-)"
  while IFS='|' read -r rw_rank dst c svc mtype mkey mrw; do
    [ -n "$dst" ] || continue
    if [ -n "${mount_scanned["$mkey"]:-}" ]; then
      mount_report="${mount_report}${c}|${svc}|${mtype}|${mkey}|${dst}|${mrw}|deduplicated|0"$'\n'
      continue
    fi
    # Never restart a timed-out tree through every container sharing it.
    remaining=$((360 - (SECONDS - scan_start)))
    if [ "$remaining" -le 0 ] || [ -n "${timed_out["$mkey"]:-}" ]; then
      mount_report="${mount_report}${c}|${svc}|${mtype}|${mkey}|${dst}|${mrw}|unreadable|124"$'\n'
      continue
    fi
    budget=60
    [ "$dst" != /data/source-ingest ] || budget=240
    [ "$remaining" -ge "$budget" ] || budget=$remaining
    # Stream large listings. Only a matching success marker commits their metadata.
    echo "@@scan"
    timeout -k 2 "$budget" docker exec "$c" sh -c '
      m="$1"; c="$2"
      [ "$m" = "/" ] || m="${m%/}"
      [ -e "$m" ] && [ ! -L "$m" ] || exit 2
      if [ -d "$m" ]; then
        [ -r "$m" ] && [ -x "$m" ] || exit 13
      fi
      mds="$m/market_data_store"
      tab="$(printf "\t")"
      fmt="${c}${tab}%s${tab}%Y${tab}%n${tab}%d${tab}%i"
      has_mds=0
      if [ -d "$mds" ] && [ ! -L "$mds" ] && command -v python3 >/dev/null 2>&1; then
        has_mds=1
      fi
      find "$m" -maxdepth 0 -ignore_readdir_race -printf "" >/dev/null 2>&1
      find_rc=$?
      if [ "$has_mds" -eq 1 ]; then
        if [ "$find_rc" -eq 0 ]; then
          find "$m" -xdev -ignore_readdir_race \( -path "$mds" -prune \) -o -type f -printf "${c}\t%s\t%T@\t%p\t%D\t%i\n" || exit $?
        elif [ "$find_rc" -ne 127 ] && command -v find >/dev/null && command -v stat >/dev/null; then
          find "$m" -xdev \( -path "$mds" -prune \) -o -type f -exec stat -c "$fmt" {} + || exit $?
        else
          command -v stat >/dev/null || exit 127
          device="$(stat -c %d "$m")" || exit 1
          walk_skip() {
            [ "$1" != "$mds" ] || return 0
            [ ! -L "$1" ] || return 0
            dev="$(stat -c %d "$1")" || exit 1
            [ "$dev" = "$device" ] || return 0
            if [ -f "$1" ]; then
              stat -c "$fmt" "$1" || exit 1
            elif [ -d "$1" ]; then
              [ -r "$1" ] && [ -x "$1" ] || exit 13
              for item in "$1"/* "$1"/.[!.]* "$1"/..?*; do
                [ -e "$item" ] || continue
                walk_skip "$item"
              done
            fi
            return 0
          }
          walk_skip "$m"
        fi
        python3 - "$m" "$mds" "$c" <<\EOF_PY
import json
import os
import re
import selectors
import stat
import sys
import time

root_path, mds_path, container = sys.argv[1], sys.argv[2], sys.argv[3]
max_workers = int(sys.argv[4]) if len(sys.argv) > 4 else 4
now = time.time()
orphan_age = 86400
temp_re = re.compile(r"(\.tmp($|[.\-_])|\.tmp[0-9a-z_]*$|\.part(ial)?$|\.new$|(^|/)\.?tmp[0-9a-z_]{4,}[^/]*$)", re.I)

try:
    root_st = os.lstat(root_path)
    mds_st = os.lstat(mds_path)
except PermissionError:
    sys.exit(13)
except FileNotFoundError:
    sys.exit(0)
except OSError:
    sys.exit(1)

if not stat.S_ISDIR(mds_st.st_mode) or mds_st.st_dev != root_st.st_dev:
    sys.exit(0)

root_dev = root_st.st_dev
is_dir = stat.S_ISDIR
is_reg = stat.S_ISREG
re_search = temp_re.search

def walk_subtrees(start_dirs):
    files = 0
    total_bytes = 0
    max_mtime = 0.0
    orphans = []
    hardlinks = []
    stack = list(start_dirs)
    while stack:
        current = stack.pop()
        dir_has_tmp = "tmp" in current.lower()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    mode = st.st_mode
                    if is_dir(mode):
                        if st.st_dev == root_dev:
                            stack.append(entry.path)
                    elif is_reg(mode):
                        if st.st_nlink > 1:
                            hardlinks.append((st.st_dev, st.st_ino, st.st_size, st.st_mtime, entry.path))
                            continue
                        if dir_has_tmp:
                            is_temp = re_search(entry.path) is not None
                        else:
                            nl = entry.name.lower()
                            is_temp = (
                                ("tmp" in nl or nl.endswith((".part", ".partial", ".new")))
                                and re_search(entry.path) is not None
                            )
                        if is_temp and (now - st.st_mtime) > orphan_age:
                            orphans.append((st.st_size, st.st_mtime, entry.path, st.st_dev, st.st_ino))
                        else:
                            files += 1
                            total_bytes += st.st_size
                            if st.st_mtime > max_mtime:
                                max_mtime = st.st_mtime
        except FileNotFoundError:
            continue
    return files, total_bytes, max_mtime, orphans, hardlinks

top_files = 0
top_bytes = 0
top_max_mtime = mds_st.st_mtime
top_orphans = []
top_hardlinks = []
subtrees = []
frontier = [(mds_path, 0)]
split_depth = 3

try:
    while frontier:
        current, depth = frontier.pop()
        if depth >= split_depth:
            subtrees.append(current)
            continue
        dir_has_tmp = "tmp" in current.lower()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    mode = st.st_mode
                    if is_dir(mode):
                        if st.st_dev == root_dev:
                            frontier.append((entry.path, depth + 1))
                    elif is_reg(mode):
                        if st.st_nlink > 1:
                            top_hardlinks.append((st.st_dev, st.st_ino, st.st_size, st.st_mtime, entry.path))
                            continue
                        if dir_has_tmp:
                            is_temp = re_search(entry.path) is not None
                        else:
                            nl = entry.name.lower()
                            is_temp = (
                                ("tmp" in nl or nl.endswith((".part", ".partial", ".new")))
                                and re_search(entry.path) is not None
                            )
                        if is_temp and (now - st.st_mtime) > orphan_age:
                            top_orphans.append((st.st_size, st.st_mtime, entry.path, st.st_dev, st.st_ino))
                        else:
                            top_files += 1
                            top_bytes += st.st_size
                            if st.st_mtime > top_max_mtime:
                                top_max_mtime = st.st_mtime
        except FileNotFoundError:
            continue

    if subtrees:
        subtrees.sort()
        workers = min(max(1, max_workers), max(1, os.cpu_count() or 1), len(subtrees))
        fallback_subtrees = []
        if workers > 1 and hasattr(os, "fork"):
            sys.stdout.flush()
            chunks = [subtrees[i::workers] for i in range(workers)]
            children = {}
            sel = selectors.DefaultSelector()
            try:
                for chunk in chunks:
                    if not chunk:
                        continue
                    rfd, wfd = os.pipe()
                    try:
                        pid = os.fork()
                    except OSError:
                        os.close(rfd)
                        os.close(wfd)
                        fallback_subtrees.extend(chunk)
                        continue
                    if pid == 0:
                        os.close(rfd)
                        try:
                            res = walk_subtrees(chunk)
                            payload = json.dumps(res, separators=(",", ":")).encode("utf-8")
                            view = memoryview(payload)
                            sent = 0
                            while sent < len(view):
                                sent += os.write(wfd, view[sent:])
                            os.close(wfd)
                            os._exit(0)
                        except PermissionError:
                            try:
                                os.close(wfd)
                            except OSError:
                                pass
                            os._exit(13)
                        except BaseException:
                            try:
                                os.close(wfd)
                            except OSError:
                                pass
                            os._exit(1)
                    os.close(wfd)
                    os.set_blocking(rfd, False)
                    buf = bytearray()
                    children[pid] = (rfd, buf)
                    sel.register(rfd, selectors.EVENT_READ, data=buf)

                if fallback_subtrees:
                    fc, fb, fm, orphans, hls = walk_subtrees(fallback_subtrees)
                    top_files += fc
                    top_bytes += fb
                    if fm > top_max_mtime:
                        top_max_mtime = fm
                    if orphans:
                        top_orphans.extend(orphans)
                    if hls:
                        top_hardlinks.extend(hls)

                while sel.get_map():
                    for key, _ in sel.select():
                        buf = key.data
                        try:
                            chunk_bytes = os.read(key.fd, 65536)
                        except BlockingIOError:
                            continue
                        if chunk_bytes:
                            buf.extend(chunk_bytes)
                        else:
                            sel.unregister(key.fd)
                            os.close(key.fd)
            finally:
                for fd in list(sel.get_map()):
                    try:
                        sel.unregister(fd)
                        os.close(fd)
                    except OSError:
                        pass
                sel.close()

            exit_error = 0
            for pid, (_, buf) in children.items():
                _, status = os.waitpid(pid, 0)
                if not os.WIFEXITED(status):
                    exit_error = exit_error or 1
                else:
                    code = os.WEXITSTATUS(status)
                    if code == 13:
                        exit_error = 13
                    elif code != 0 and exit_error != 13:
                        exit_error = 1
            if exit_error:
                sys.exit(exit_error)
            for _, buf in children.values():
                fc, fb, fm, orphans, hls = json.loads(buf.decode("utf-8"))
                top_files += fc
                top_bytes += fb
                if fm > top_max_mtime:
                    top_max_mtime = fm
                if orphans:
                    top_orphans.extend(orphans)
                if hls:
                    top_hardlinks.extend(hls)
        else:
            fc, fb, fm, orphans, hls = walk_subtrees(subtrees)
            top_files += fc
            top_bytes += fb
            if fm > top_max_mtime:
                top_max_mtime = fm
            if orphans:
                top_orphans.extend(orphans)
            if hls:
                top_hardlinks.extend(hls)
except PermissionError:
    sys.exit(13)
except OSError:
    sys.exit(1)

if top_hardlinks:
    seen_hardlinks = set()
    for dev, ino, size, mtime, path in top_hardlinks:
        hkey = (dev, ino)
        if hkey in seen_hardlinks:
            continue
        seen_hardlinks.add(hkey)
        if re_search(path) is not None and (now - mtime) > orphan_age:
            top_orphans.append((size, mtime, path, dev, ino))
        else:
            top_files += 1
            top_bytes += size
            if mtime > top_max_mtime:
                top_max_mtime = mtime

for size, mtime, path, dev, ino in top_orphans:
    sys.stdout.write(f"{container}\t{size}\t{mtime}\t{path}\t{dev}\t{ino}\n")
sys.stdout.write(f"@tree\t{container}\t{top_files}\t{top_bytes}\t{top_max_mtime}\t{mds_path}\t{mds_st.st_dev}\t{mds_st.st_ino}\n")
EOF_PY
        exit $?
      fi
      if [ "$find_rc" -eq 0 ]; then
        exec find "$m" -xdev -ignore_readdir_race -type f -printf "${c}\t%s\t%T@\t%p\t%D\t%i\n"
      fi
      command -v stat >/dev/null || exit 127
      if [ "$find_rc" -ne 127 ] && command -v find >/dev/null; then
        exec find "$m" -xdev -type f -exec stat -c "$fmt" {} +
      fi
      # Minimal MinIO images may have sh and stat but no find. Include dotfiles,
      # stay on the mount device and never follow links or open file bodies.
      device="$(stat -c %d "$m")" || exit 1
      walk() {
        [ ! -L "$1" ] || return 0
        dev="$(stat -c %d "$1")" || exit 1
        [ "$dev" = "$device" ] || return 0
        if [ -f "$1" ]; then
          stat -c "$fmt" "$1" || exit 1
        elif [ -d "$1" ]; then
          [ -r "$1" ] && [ -x "$1" ] || exit 13
          for item in "$1"/* "$1"/.[!.]* "$1"/..?*; do
            [ -e "$item" ] || continue
            walk "$item"
          done
        fi
        return 0
      }
      walk "$m"
    ' sh "$dst" "$c" 2>/dev/null
    rc=$?
    printf '\n@@scan_end %s\n' "$rc"
    [ "$rc" -ne 124 ] || timed_out["$mkey"]=1
    if [ "$rc" -eq 0 ]; then
      mount_scanned["$mkey"]=1
      mount_report="${mount_report}${c}|${svc}|${mtype}|${mkey}|${dst}|${mrw}|scanned|0"$'\n'
    else
      mount_report="${mount_report}${c}|${svc}|${mtype}|${mkey}|${dst}|${mrw}|unreadable|${rc}"$'\n'
    fi
  done <<EOF_SORTED
$sorted_mounts
EOF_SORTED
fi
echo "@@mounts"
[ -n "$mount_report" ] && printf '%s' "$mount_report"
echo "@@mount_errors"
[ -n "$mount_errors" ] && printf '%s' "$mount_errors"
echo "@@diagnostics"
[ -n "$diagnostics" ] && printf '%s' "$diagnostics"
echo "@@lines"
# Intentionally omitted: counting lines reads raw file bodies; this probe stays strictly metadata-only.
echo "@@tables"
pg="$(docker ps --filter label=com.docker.compose.service=postgres --format '{{.Names}}' 2>/dev/null | head -n 1)"
if [ -n "$pg" ]; then
  timeout -k 2 45 docker exec -i -e PGOPTIONS='-c default_transaction_read_only=on -c statement_timeout=30000' "$pg" \
    sh -c 'psql -X -At -F "|" -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-pantheon}"' <<'SQL' 2>/dev/null
SELECT n.nspname || '.' || c.relname, pg_total_relation_size(c.oid), GREATEST(c.reltuples, 0)::bigint
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast');
SQL
fi
# OpenClaw session directories, last so they never cost the results above. find reads metadata only;
# only per agent totals are printed, and only after a complete listing.
echo "@@openclaw_sessions"
oc_status=mount_not_found
oc_rc=-
[ -z "$mount_errors" ] || oc_status=mount_discovery_failed
if [ -n "$openclaw_candidates" ]; then
  if [ "$(printf '%s' "$openclaw_candidates" | cut -d'|' -f1 | sort -u | grep -c .)" -gt 1 ]; then
    oc_status=multiple_volumes
  else
    while IFS='|' read -r okey c; do
      [ -n "$c" ] || continue
      out="$(set -o pipefail; timeout -k 2 60 docker exec "$c" sh -c '
        m="$1"
        [ -d "$m" ] || exit 2
        [ -r "$m" ] && [ -x "$m" ] || exit 13
        [ -d "$m/agents" ] && [ ! -L "$m/agents" ] || exit 3
        [ -r "$m/agents" ] && [ -x "$m/agents" ] || exit 13
        exec find "$m/agents" -xdev -ignore_readdir_race -mindepth 2 -printf "%y\t%s\t%P\n"
      ' sh /home/node/.openclaw 2>/dev/null | awk -F'\t' '
        {
          n = split($3, p, "/")
          if (n < 2 || p[2] != "sessions") next
          if (n == 2) { if ($1 == "d") seen[p[1]] = 1; next }
          if ($1 != "f") next
          seen[p[1]] = 1; files[p[1]]++; bytes[p[1]] += $2
          if (p[n] ~ /\.jsonl\.(deleted|reset|bak)\./) { afiles[p[1]]++; abytes[p[1]] += $2 }
        }
        END { for (a in seen) printf "agent\t%s\t%.0f\t%.0f\t%.0f\t%.0f\n", a, files[a], bytes[a], afiles[a], abytes[a] }
      ')"
      oc_rc=$?
      if [ "$oc_rc" -eq 0 ]; then
        oc_status=ok
        [ -z "$out" ] || printf '%s\n' "$out"
        break
      fi
      oc_status=scan_failed
      # A second view of the same volume would only repeat a timeout.
      [ "$oc_rc" -ne 124 ] || break
    done <<EOF_OPENCLAW
$openclaw_candidates
EOF_OPENCLAW
  fi
fi
printf 'status|%s|%s\n' "$oc_status" "$oc_rc"
# Only use a unique matching service with the declared data mount.
probe_store() {
  local c result
  echo "@@$1"
  c="$(printf '%s' "$mount_candidates" | awk -F'|' -v svc="$2" -v dst="$3" '$4==svc && $2==dst {print $3}')"
  if [ -z "$c" ] || [[ "$c" == *$'\n'* ]]; then
    echo '{"status":"mount_unavailable"}'
    return
  fi
  if result="$(timeout -k 2 "$4" docker exec -i "$c" python3 -B - "$5" 2>/dev/null)"; then
    printf '%s\n' "$result"
  else
    printf '{"status":"unavailable","exit_code":%s}\n' "$?"
  fi
}
probe_store distill_queue strategy-distillation-worker /data/source-ingest 55 /data/source-ingest/distill_job_queue.jsonl <<'QUEUE_PY'
""" + QUEUE_PROBE + r"""
QUEUE_PY
probe_store paper_temps paper-fleet-reconciler /data/runtime 35 /data/runtime/paper-performance <<'PAPER_PY'
""" + PAPER_PROBE + r"""
PAPER_PY
echo "@@end"
"""


def collect(output: Path, transport: Path) -> None:
    """Run the probe; keep whatever the transport delivered so a late failure still yields a report."""
    stdout, stderr, rc = "", "", 0
    try:
        proc = subprocess.run(
            [str(transport), "exec", "bash -s"], input=REMOTE_SCRIPT, text=True,
            capture_output=True, timeout=600, check=False,
        )
        stdout, stderr, rc = proc.stdout or "", proc.stderr or "", proc.returncode
    except subprocess.TimeoutExpired as exc:
        def _t(v):
            return v.decode("utf-8", "replace") if isinstance(v, bytes) else (v or "")
        stdout, stderr, rc = _t(exc.stdout), _t(exc.stderr), 124
    if rc != 0:
        sys.stderr.write(stderr[-2000:])
        if "@@time" not in stdout:
            raise SystemExit(f"hosted collection failed with exit {rc}")
        # Partial capture: append an explicit transport diagnostic so the report is built and stays red.
        stdout = stdout.rstrip("\n") + f"\n@@transport\nexit|{rc}\n@@end\n"
    output.write_text(stdout, encoding="utf-8")


# ---------------------------------------------------------------------------- parsing

def _sections(raw: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    cur: list[str] | None = None
    pending = None
    for line in raw.splitlines():
        if line == "@@scan":
            pending = []
            cur = pending
        elif line.startswith("@@scan_end "):
            if pending is not None and line == "@@scan_end 0":
                out.setdefault("files", []).extend(pending)
            pending = cur = None
        elif line.startswith("@@"):
            cur = out.setdefault(line[2:].strip(), [])
        elif cur is not None and line.strip():
            cur.append(line)
    return out


_UNITS = {"b": 1, "kb": 1000, "mb": 1000 ** 2, "gb": 1000 ** 3, "tb": 1000 ** 4,
          "kib": 1024, "mib": 1024 ** 2, "gib": 1024 ** 3, "tib": 1024 ** 4}


def parse_size(text: str) -> int:
    m = re.match(r"\s*([0-9.]+)\s*([A-Za-z]*)", text or "")
    if not m:
        return 0
    return int(float(m.group(1)) * _UNITS.get(m.group(2).lower() or "b", 1))


def _int_or_none(text: str) -> int | None:
    text = text.strip()
    return int(text) if text.isdigit() else None  # "max" (no limit) and "-" (unreadable) become None


def parse_memory(lines: list[str]) -> list[dict]:
    """Lines: name|service|restarts|limit|peak|max|oom_kill[|created]."""
    out = []
    for line in lines:
        p = line.split("|")
        if len(p) not in (7, 8):
            continue
        out.append({"name": p[0], "service": p[1] or p[0], "restarts": _int_or_none(p[2]),
                    "limit": _int_or_none(p[3]), "peak": _int_or_none(p[4]),
                    "max_events": _int_or_none(p[5]), "oom_kill": _int_or_none(p[6]),
                    "created": p[7].strip() if len(p) == 8 and p[7].strip() not in ("", "-") else None})
    return out


def _parse_started(text: str) -> int | None:
    m = re.match(r"(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})", (text or "").strip())
    if not m:
        return None
    try:
        return int(datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}+00:00").timestamp())
    except ValueError:
        return None


def parse_cpu(lines: list[str]) -> list[dict]:
    """Lines: name|service|id|started_at|usage_usec|reason."""
    out = []
    for line in lines:
        p = line.split("|")
        if len(p) != 6:
            continue
        usec = _int_or_none(p[4])
        reason = p[5].strip()
        if usec is None and reason in ("", "-"):
            reason = "cpu_stat_unreadable"
        out.append({"name": p[0], "service": p[1] or p[0], "id": p[2].strip(),
                    "started_at": p[3].strip(), "started_epoch": _parse_started(p[3]),
                    "usage_usec": usec, "null_reason": None if usec is not None else reason})
    return out


def parse_host(lines: list[str]) -> dict:
    host: dict = {"cpus": None, "loadavg": None}
    for line in lines:
        k, _, v = line.partition("|")
        if k == "cpus":
            host["cpus"] = _int_or_none(v)
        elif k == "loadavg":
            try:
                host["loadavg"] = [float(x) for x in v.split()][:3] or None
            except ValueError:
                host["loadavg"] = None
    return host


def cpu_rows(rows: list[dict], now: int, previous: dict | None) -> list[dict]:
    """Measurement only: average cores since start and, for the same container id and start time as in the
    previous report, over the interval between the two reports. Never negative, never a finding."""
    prev_cpu = (previous or {}).get("container_cpu") or {}
    prev_t = (previous or {}).get("collected_at")
    table = []
    for r in sorted(rows, key=lambda r: r["name"]):
        since, since_reason = None, r["null_reason"]
        if r["usage_usec"] is not None:
            uptime = now - r["started_epoch"] if r["started_epoch"] else None
            if uptime and uptime > 0:
                since, since_reason = round(r["usage_usec"] / 1e6 / uptime, 3), None
            else:
                since_reason = "uptime_unknown"
        interval, interval_reason = None, None
        old = prev_cpu.get(r["id"])
        if r["usage_usec"] is None:
            interval_reason = r["null_reason"]
        elif not previous or not prev_t:
            interval_reason = "no_previous_report"
        elif old is None or old.get("started_at") != r["started_at"]:
            had_name = any(o.get("name") == r["name"] for o in prev_cpu.values())
            interval_reason = "reset" if had_name else "not_in_previous_report"
        elif old.get("usage_usec") is None:
            interval_reason = "previous_usage_unavailable"
        elif now <= prev_t:
            interval_reason = "no_elapsed_time"
        elif r["usage_usec"] < old["usage_usec"]:
            interval_reason = "reset"
        else:
            interval = round((r["usage_usec"] - old["usage_usec"]) / 1e6 / (now - prev_t), 3)
        table.append({"name": r["name"], "service": r["service"], "id": r["id"], "started_at": r["started_at"],
                      "usage_usec": r["usage_usec"], "cores_since_start": since,
                      "since_start_null_reason": since_reason, "cores_interval": interval,
                      "interval_null_reason": interval_reason})
    return table


def top_cpu(table: list[dict], n: int = 10) -> list[dict]:
    ranked = [r for r in table if r["cores_since_start"] is not None]
    ranked.sort(key=lambda r: (-r["cores_since_start"], r["name"]))
    return [{"name": r["name"], "service": r["service"], "cores_since_start": r["cores_since_start"],
             "cores_interval": r["cores_interval"]} for r in ranked[:n]]


def memory_findings(rows: list[dict], previous: dict | None) -> tuple[list[dict], list[dict]]:
    """Return (table, findings). A counter lower than the previous one means the container was
    recreated (cgroup counters reset): that is not growth and produces no finding."""
    prev = (previous or {}).get("container_memory") or {}
    table, findings = [], []
    for r in sorted(rows, key=lambda r: r["name"]):
        old = prev.get(r["name"]) or {}
        pct = round(100 * r["peak"] / r["limit"], 1) if r["limit"] and r["peak"] is not None else None
        table.append(dict(r, percent=pct))
        base = {"register_class": "RC3", "service": r["service"], "container": r["name"]}
        if r["oom_kill"]:
            findings.append({**base, "finding": "container_oom_killed", "oom_kill": r["oom_kill"],
                             "limit": r["limit"], "peak": r["peak"], "severity": "red"})
        old_restarts = old.get("restarts")
        if r["restarts"] is not None and old_restarts is not None and r["restarts"] > old_restarts:
            findings.append({**base, "finding": "container_restarts_grew", "restarts": r["restarts"],
                             "previous_restarts": old_restarts, "severity": "red"})
        # A restart resets cgroup memory.peak and oom_kill, so oom_kill 0 next to restarts > 0 does not
        # prove that no kill happened. Reported on every report, with or without a previous report.
        if r["restarts"]:
            findings.append({**base, "finding": "container_restarted_since_creation", "restarts": r["restarts"],
                             "created": r.get("created"), "oom_kill": r["oom_kill"], "severity": "warning",
                             "note": "cgroup oom_kill and peak are reset by a restart; oom_kill 0 with restarts above 0 "
                                     "is not evidence that no kill happened"})
        old_max = old.get("max_events")
        if r["max_events"] is not None and old_max is not None and r["max_events"] > old_max:
            findings.append({**base, "finding": "memory_limit_reached", "max_events": r["max_events"],
                             "previous_max_events": old_max, "limit": r["limit"], "peak": r["peak"],
                             "severity": "warning"})
        if pct is not None and pct >= 90:
            findings.append({**base, "finding": "memory_peak_near_limit", "percent": pct,
                             "limit": r["limit"], "peak": r["peak"], "severity": "warning"})
        if r["limit"] is None:
            findings.append({**base, "finding": "memory_limit_missing", "peak": r["peak"],
                             "severity": "warning"})
    return table, findings


def parse_openclaw_sessions(lines: list[str] | None) -> dict:
    """Lines: agent<TAB>name<TAB>files<TAB>bytes<TAB>archived_files<TAB>archived_bytes, then status|state|exit_code.

    files and bytes include the archived ones. Anything short of a complete successful listing keeps
    agents and totals None: unknown is never zero."""
    keys = ("files", "bytes", "archived_files", "archived_bytes")
    agents, state, rc, malformed = [], None, None, False
    for line in lines or []:
        p = line.split("\t")
        if p[0] == "agent":
            values = [_int_or_none(v) for v in p[2:]]
            if len(values) != len(keys) or None in values:
                malformed = True
                continue
            agents.append({"agent": p[1], **dict(zip(keys, values))})
        elif line.startswith("status|") and len(line.split("|")) == 3:
            _, state, code = line.split("|")
            rc = _int_or_none(code)
    reason = None
    if lines is None:
        reason = "not_collected"
    elif state is None:
        reason = "collection_incomplete"
    elif state == "scan_failed":
        reason = OPENCLAW_SCAN_REASONS.get(rc, "scan_failed")
    elif state != "ok":
        reason = state
    elif malformed:
        reason = "malformed_output"
    agents.sort(key=lambda a: a["agent"])
    return {"mount_path": OPENCLAW_STATE_PATH,
            "status": "unavailable" if reason else "available",
            "unavailable_reason": reason, "exit_code": rc,
            "agents": None if reason else agents,
            "totals": None if reason else {k: sum(a[k] for a in agents) for k in keys}}


def _is_data_path(path: str) -> bool:
    return path == "/data" or path.startswith("/data/")


def parse_mounts(lines: list[str]) -> list[dict]:
    """Lines: container|service|mount_type|mount_key|destination|rw|status|exit_code."""
    out = []
    for line in lines:
        p = line.split("|")
        if len(p) != 8:
            continue
        raw_dst = p[4].strip()
        if not raw_dst:
            continue
        dst = posixpath.normpath(raw_dst)
        if not _is_data_path(dst):
            continue
        container = p[0].strip()
        out.append({
            "container": container,
            "service": p[1].strip() or container,
            "mount_type": p[2].strip(),
            "mount_key": p[3].strip(),
            "destination": dst,
            "rw": p[5].strip().lower() == "true",
            "status": p[6].strip(),
            "exit_code": _int_or_none(p[7]),
        })
    return out


def parse_mount_errors(lines: list[str]) -> list[dict]:
    """Lines: stage|container_id|exit_code."""
    out = []
    for line in lines:
        p = line.split("|")
        if len(p) != 3:
            continue
        stage = p[0].strip()
        if not stage:
            continue
        cid = p[1].strip()
        out.append({
            "stage": stage,
            "container_id": None if cid in ("", "-") else cid,
            "exit_code": _int_or_none(p[2]),
        })
    return out


def mount_findings(
    mounts: list[dict],
    mount_errors: list[dict] | None = None,
    mount_usage: dict[str, tuple[int, int]] | None = None,
) -> tuple[list[dict], dict, list[dict]]:
    """Summarize discovered /data mounts and emit red findings for unreadable mounts or discovery errors."""
    by_key: dict[str, list[dict]] = {}
    for m in mounts:
        by_key.setdefault(m["mount_key"], []).append(m)

    table, findings = [], []
    scanned_count = 0
    unreadable_count = 0
    scanned_destinations: set[str] = set()
    unreadable_destinations: set[str] = set()

    for mkey in sorted(by_key):
        views = by_key[mkey]
        scanned_views = [v for v in views if v["status"] == "scanned" and v["exit_code"] == 0]
        dedup_views = [v for v in views if v["status"] == "deduplicated" and v["exit_code"] == 0]
        failed_views = [
            v for v in views
            if not (v["status"] in ("scanned", "deduplicated") and v["exit_code"] == 0)
        ]
        destinations = sorted({v["destination"] for v in views})
        containers = sorted({v["container"] for v in views})
        services = sorted({v["service"] for v in views})
        exit_codes = sorted({v["exit_code"] for v in failed_views if v["exit_code"] is not None})

        if scanned_views:
            status = "scanned"
            scanned_count += 1
            scanned_destinations.update(v["destination"] for v in (*scanned_views, *dedup_views))
            if failed_views:
                findings.append({
                    "finding": "data_mount_view_unreadable",
                    "mount_key": mkey,
                    "destinations": sorted({v["destination"] for v in failed_views}),
                    "containers": sorted({v["container"] for v in failed_views}),
                    "services": sorted({v["service"] for v in failed_views}),
                    "scanned_by": scanned_views[0]["container"],
                    "exit_codes": exit_codes,
                    "register_class": "RC3",
                    "severity": "warning",
                })
        else:
            status = "unreadable"
            unreadable_count += 1
            unreadable_destinations.update(destinations)
            findings.append({
                "finding": "unreadable_data_mount",
                "mount_key": mkey,
                "destinations": destinations,
                "containers": containers,
                "services": services,
                "exit_codes": exit_codes,
                "register_class": "RC3",
                "severity": "red",
            })

        row = {
            "mount_key": mkey,
            "mount_type": views[0]["mount_type"],
            "status": status,
            "destinations": destinations,
            "containers": containers,
            "scanned_by": scanned_views[0]["container"] if scanned_views else None,
            "views": len(views),
            "deduplicated_views": len(dedup_views),
            "unreadable_views": len(failed_views),
        }
        if mount_usage is not None:
            if status == "scanned":
                row["files"], row["bytes"] = mount_usage.get(mkey, (0, 0))
            else:
                row["files"], row["bytes"] = None, None
        table.append(row)

    errors = list(mount_errors or [])
    for err in errors:
        findings.append({
            "finding": "mount_discovery_failed",
            "stage": err["stage"],
            "container_id": err["container_id"],
            "exit_code": err["exit_code"],
            "register_class": "RC3",
            "severity": "red",
        })

    summary = {
        "mounts_discovered": len(table),
        "mounts_scanned": scanned_count,
        "mounts_unreadable": unreadable_count,
        "mount_discovery_errors": len(errors),
        "mount_views_discovered": len(mounts),
        "mount_views_deduplicated": sum(r["deduplicated_views"] for r in table),
        "scanned_destinations": sorted(scanned_destinations),
        "unreadable_destinations": sorted(unreadable_destinations),
    }
    return table, summary, findings


def parse_capacity(lines: list[str]) -> list[dict]:
    """Lines: scope|mount_key|container|path|exit_code|dev fsid fragment_size avail_blocks total_blocks.

    A failed, timed out, malformed or implausible (no blocks, or more available than total) probe keeps
    every number None: unknown is never zero."""
    out = []
    for line in lines:
        p = line.split("|")
        if len(p) != 6 or p[0] not in ("host", "mount"):
            continue
        row = {"scope": p[0], "mount_key": p[1], "container": p[2], "path": posixpath.normpath(p[3]),
               "exit_code": _int_or_none(p[4]), "device": None, "filesystem_id": None,
               "available_bytes": None, "total_bytes": None}
        m = re.fullmatch(r"(\d+) ([0-9a-fA-F]+) ([1-9]\d*) (\d+) (\d+)", p[5].strip())
        if row["exit_code"] == 0 and m and int(m.group(5)) > 0 and int(m.group(4)) <= int(m.group(5)):
            frag = int(m.group(3))
            row.update(device=int(m.group(1)), filesystem_id=m.group(2).lower(),
                       available_bytes=frag * int(m.group(4)), total_bytes=frag * int(m.group(5)))
        out.append(row)
    return out


def _filesystem_identity(row: dict | None) -> tuple[int, str] | None:
    return None if not row or row["device"] is None else (row["device"], row["filesystem_id"])


def _shares_filesystem(a: tuple[int, str] | None, b: tuple[int, str] | None) -> bool | None:
    """True when st_dev and filesystem id both match, False when both differ, else unknown (None)."""
    if a is None or b is None or (a[0] == b[0]) != (a[1] == b[1]):
        return None
    return a == b


def capacity_report(rows: list[dict] | None, mounts: list[dict]) -> tuple[list[dict], dict, list[dict]]:
    """Return (filesystems, source_capacity, findings).

    One row per filesystem identity (st_dev, filesystem id), so aliases and shared volumes are never counted
    or summed twice. Probes that agree on only one of the two stay separate rows with sharing unknown.
    The source store is judged only from a probe taken at SOURCE_STORE_PATH through the same backing
    mount; host df and docker system df never stand in for it."""
    host = {r["path"]: r for r in rows or [] if r["scope"] == "host"}
    root_id = _filesystem_identity(host.get("/"))
    docker_id = _filesystem_identity(host.get("/var/lib/docker"))
    probes = [r for r in rows or [] if r["scope"] == "mount"]
    by_identity: dict[tuple[int, str], dict] = {}
    for r in [*host.values(), *probes]:
        if r["device"] is None:
            continue
        fs = by_identity.setdefault(_filesystem_identity(r), {
            "device": r["device"], "filesystem_id": r["filesystem_id"], "available_bytes": r["available_bytes"],
            "total_bytes": r["total_bytes"], "host_paths": set(), "destinations": set(), "mount_keys": set()})
        if r["available_bytes"] < fs["available_bytes"]:
            # Keep available and total from the same probe.
            fs.update(available_bytes=r["available_bytes"], total_bytes=r["total_bytes"])
        if r["scope"] == "host":
            fs["host_paths"].add(r["path"])
        else:
            fs["mount_keys"].add(r["mount_key"])
            fs["destinations"].add(r["path"])
            fs["destinations"].update(m["destination"] for m in mounts if m["mount_key"] == r["mount_key"])
    filesystems = [dict(fs, **{k: sorted(fs[k]) for k in ("host_paths", "destinations", "mount_keys")})
                   for _, fs in sorted(by_identity.items())]

    # Probe rows name their own path, so a capture truncated before @@mounts still identifies the source.
    at_source = [r for r in probes if r["path"] == SOURCE_STORE_PATH]
    keys = {r["mount_key"] for r in at_source} | {
        m["mount_key"] for m in mounts if m["destination"] == SOURCE_STORE_PATH}
    found: dict[tuple[int, str], dict] = {}
    for r in at_source:
        key = _filesystem_identity(r)
        if key is None:
            continue
        old = found.get(key)
        if old is None or r["available_bytes"] < old["available_bytes"]:
            found[key] = r
    sources = [{
        "device": key[0], "filesystem_id": key[1], "available_bytes": r["available_bytes"],
        "total_bytes": r["total_bytes"],
        "shares_filesystem_with_host_root": _shares_filesystem(key, root_id),
        "shares_filesystem_with_docker_storage": _shares_filesystem(key, docker_id),
    } for key, r in sorted(found.items())]

    reason = None
    if rows is None:
        reason = "not_collected"
    elif not keys:
        reason = "mount_not_discovered"
    elif keys - {r["mount_key"] for r in at_source if r["device"] is not None}:
        reason = "probe_failed"
    if any(s["available_bytes"] < SOURCE_DISK_FLOOR_BYTES for s in sources):
        status = "below_floor"
    else:
        status = "unknown" if reason else "meets_floor"
    source = {"path": SOURCE_STORE_PATH, "status": status, "unknown_reason": reason,
              "floor_bytes": SOURCE_DISK_FLOOR_BYTES, "filesystems": sources,
              "probe_exit_codes": sorted({r["exit_code"] for r in at_source if r["exit_code"] not in (0, None)}),
              "note": "floor only; the source guard also requires 10x projected remaining bytes, not evaluated here"}

    findings = []
    base = {"register_class": "RC3", "path": SOURCE_STORE_PATH, "floor_bytes": SOURCE_DISK_FLOOR_BYTES}
    for s in sources:
        if s["available_bytes"] < SOURCE_DISK_FLOOR_BYTES:
            findings.append({**base, "finding": "source_disk_below_floor", "device": s["device"],
                             "available_bytes": s["available_bytes"], "severity": "red"})
    # Legacy captures without a capacity section stay replayable; a current capture must prove capacity.
    if reason and rows is not None:
        findings.append({**base, "finding": "source_capacity_unknown", "reason": reason, "severity": "red"})
    return filesystems, source, findings


def _expand_mount_aliases(
    container: str,
    path: str,
    mounts_by_container: dict[str, list[tuple[str, str]]],
    destinations_by_mkey: dict[str, set[str]],
) -> list[str]:
    """Expand a scanned file path to all /data destination aliases sharing the same backing mount."""
    aliases = {path}
    for mount_dst, mkey in mounts_by_container.get(container, ()):
        if path == mount_dst or path.startswith(mount_dst + "/"):
            rel = "" if path == mount_dst else path[len(mount_dst) + 1:]
            for alias_dst in destinations_by_mkey.get(mkey, ()):
                cand = posixpath.normpath(alias_dst if not rel else f"{alias_dst}/{rel}")
                if _is_data_path(cand):
                    aliases.add(cand)
            break
    return sorted(aliases)


def _probe_result(lines: list[str] | None) -> dict:
    if lines is None:
        return {"status": "not_collected"}
    if len(lines) == 1:
        try:
            result = json.loads(lines[0])
            if isinstance(result, dict) and isinstance(result.get("status"), str):
                return result
        except ValueError:
            pass
    return {"status": "invalid_result"}


def parse_collection(raw: str) -> dict:
    sec = _sections(raw)
    now = int(float((sec.get("time") or ["0"])[0]))
    mounts = parse_mounts(sec.get("mounts", []))
    mount_errors = parse_mount_errors(sec.get("mount_errors", []))
    if "@@scan\n" in raw and "@@mounts" not in raw:
        mount_errors.append({"stage": "scan_incomplete", "container_id": "-", "exit_code": None})
    diagnostics = []
    for line in sec.get("diagnostics", []):
        p = line.split("|")
        if len(p) == 4 and p[0].strip():
            diagnostics.append({"stage": p[0].strip(), "status": p[1].strip(),
                                "exit_code": _int_or_none(p[2]), "seconds": _int_or_none(p[3])})
    transport_exit = None
    for line in sec.get("transport", []):
        p = line.split("|")
        if len(p) == 2 and p[0] == "exit":
            transport_exit = _int_or_none(p[1])

    destinations_by_mkey: dict[str, set[str]] = {}
    mounts_by_container: dict[str, list[tuple[str, str]]] = {}
    for m in mounts:
        destinations_by_mkey.setdefault(m["mount_key"], set()).add(m["destination"])
        mounts_by_container.setdefault(m["container"], []).append((m["destination"], m["mount_key"]))
    for entries_list in mounts_by_container.values():
        entries_list.sort(key=lambda item: (-len(item[0]), item[0]))

    files: list[dict] = []
    by_inode: dict[tuple[int, int], dict] = {}
    by_path: dict[str, dict] = {}
    tree_summaries: list[dict] = []
    tree_by_inode: dict[tuple[int, int], dict] = {}
    tree_by_path: dict[str, dict] = {}
    for line in sec.get("files", []):
        parts = line.split("\t")
        if parts[0] == "@tree" and len(parts) == 8:
            t_path = posixpath.normpath(parts[5])
            if not _is_data_path(t_path):
                continue
            t_container = parts[1]
            t_files = _int_or_none(parts[2])
            t_bytes = _int_or_none(parts[3])
            t_dev = _int_or_none(parts[6])
            t_ino = _int_or_none(parts[7])
            if None in (t_files, t_bytes, t_dev, t_ino):
                continue
            try:
                t_mtime = int(float(parts[4]))
            except ValueError:
                continue
            t_aliases = _expand_mount_aliases(t_container, t_path, mounts_by_container, destinations_by_mkey)
            t_key = (t_dev, t_ino)
            existing_tree = tree_by_inode.get(t_key)
            if existing_tree is not None:
                existing_tree["paths"] = sorted(set(existing_tree["paths"]).union(t_aliases))
                for p in existing_tree["paths"]:
                    tree_by_path.setdefault(p, existing_tree)
                continue
            tree_rec = {
                "container": t_container,
                "files": t_files,
                "bytes": t_bytes,
                "mtime": t_mtime,
                "path": t_path,
                "paths": t_aliases,
                "dev": t_dev,
                "ino": t_ino,
            }
            tree_by_inode[t_key] = tree_rec
            for p in t_aliases:
                tree_by_path.setdefault(p, tree_rec)
            tree_summaries.append(tree_rec)
            continue
        if len(parts) not in (4, 6):
            continue
        path = posixpath.normpath(parts[3])
        if not _is_data_path(path):
            continue
        container = parts[0]
        aliases = _expand_mount_aliases(container, path, mounts_by_container, destinations_by_mkey)
        if len(parts) == 6:
            dev = _int_or_none(parts[4])
            ino = _int_or_none(parts[5])
            if dev is None or ino is None:
                continue
            inode_key = (dev, ino)
            existing = by_inode.get(inode_key)
            if existing is not None:
                # Overlapping container mount view of the same physical file: retain all alias paths, count once.
                existing["paths"] = sorted(set(existing["paths"]).union(aliases))
                for p in existing["paths"]:
                    by_path.setdefault(p, existing)
                continue
            rec = {
                "container": container,
                "size": int(parts[1]),
                "mtime": int(float(parts[2])),
                "path": path,
                "paths": aliases,
                "dev": dev,
                "ino": ino,
            }
            by_inode[inode_key] = rec
            for p in aliases:
                by_path.setdefault(p, rec)
            files.append(rec)
        else:
            existing = next((by_path[p] for p in aliases if p in by_path), None)
            if existing is not None:
                existing["paths"] = sorted(set(existing["paths"]).union(aliases))
                for p in existing["paths"]:
                    by_path.setdefault(p, existing)
                continue
            rec = {
                "container": container,
                "size": int(parts[1]),
                "mtime": int(float(parts[2])),
                "path": path,
                "paths": aliases,
            }
            for p in aliases:
                by_path[p] = rec
            files.append(rec)
    lines = {}
    for line in sec.get("lines", []):
        parts = line.split("\t")
        if len(parts) == 2 and parts[1].strip().isdigit():
            lpath = posixpath.normpath(parts[0])
            if _is_data_path(lpath):
                lines[lpath] = int(parts[1])
    tables = {}
    for line in sec.get("tables", []):
        parts = line.split("|")
        if len(parts) == 3:
            tables[parts[0]] = {"bytes": int(parts[1]), "rows": int(parts[2])}
    disk = []
    for line in sec.get("disk", [])[1:]:
        p = line.split()
        if len(p) >= 5:
            disk.append({"source": p[0], "size": int(p[1]), "used": int(p[2]), "free": int(p[3]), "mount": p[4]})
    docker_df = []
    for line in sec.get("docker_df", []):
        try:
            d = json.loads(line)
            docker_df.append({"type": d.get("Type"), "size": d.get("Size"), "reclaimable": d.get("Reclaimable")})
        except ValueError:
            pass
    containers = []
    for line in sec.get("docker_stats", []):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        containers.append({"name": d.get("Name"), "memory_bytes": parse_size(str(d.get("MemUsage", "")).split("/")[0])})
    containers.sort(key=lambda c: c["memory_bytes"], reverse=True)
    mem = {}
    for line in sec.get("free", []):
        p = line.split()
        if p and p[0] == "Mem:" and len(p) >= 7:
            mem = {"total": int(p[1]), "used": int(p[2]), "available": int(p[6])}
    return {"collected_at": now, "container_memory": parse_memory(sec.get("memory", [])),
            "container_cpu": parse_cpu(sec.get("cpu", [])), "host": parse_host(sec.get("host", [])),
            "capacity": parse_capacity(sec["capacity"]) if "capacity" in sec else None,
            "storage_attribution": {k: _probe_result(sec.get(k)) for k in ("distill_queue", "paper_temps")},
            "openclaw_sessions": parse_openclaw_sessions(sec.get("openclaw_sessions")),
            "mounts": mounts, "mount_errors": mount_errors, "diagnostics": diagnostics,
            "transport_exit": transport_exit, "files": files, "tree_summaries": tree_summaries,
            "line_counts": lines, "tables": tables,
            "disk": disk, "docker_df": docker_df, "top_containers_by_memory": containers[:10], "memory": mem}


# ---------------------------------------------------------------------------- analysis

def entry_id(entry: dict) -> str:
    return f"{entry['kind']}:{entry.get('name') or entry.get('pattern')}"


def _legacy_paper_state(path: str) -> bool:
    """Verify the fleet reconciler's per-binding slug and digest, never a wildcard directory."""
    match = re.fullmatch(r"/data/runtime/paper-performance/(rb-[0-9a-f]{32})-([0-9a-f]{12})\.json", path)
    return bool(match and hashlib.sha256(match[1].encode()).hexdigest()[:12] == match[2])


def _finding(kind: str, entry: dict | None, **extra) -> dict:
    base = {"finding": kind}
    if entry is not None:
        base.update({"entry_id": entry_id(entry), "owner": entry.get("owner"),
                     "register_class": entry.get("register_class"), "task": entry.get("task")})
    base.update(extra)
    return base


def _file_entry_rank(entry: dict) -> tuple[int, int, str]:
    """Prefer compose_path over named and budgeted entries over unbudgeted when a physical file has aliases."""
    name = entry.get("name") or ""
    return (0 if entry.get("kind") == "compose_path" else 1, 0 if name in BUDGETS else 1, entry_id(entry))


def _table_entry_rank(entry: dict) -> tuple[int, int, str]:
    """Prefer schema-qualified entries (and schema_table over table) when deduplicating a physical relation."""
    name = entry.get("name") or ""
    return (0 if "." in name else 1, 0 if entry.get("kind") == "schema_table" else 1, entry_id(entry))


def _effective_budget(entries: list[dict]) -> dict[str, int]:
    """Return the strictest numeric budget across a canonical entry and any deduplicated aliases."""
    out: dict[str, int] = {}
    for entry in entries:
        b = BUDGETS.get(entry.get("name") or "") or {}
        for k in ("max_bytes", "max_growth_per_day"):
            v = b.get(k)
            if v is not None and (k not in out or v < out[k]):
                out[k] = v
    return out


def _mount_usage(
    mounts: list[dict],
    files: list[dict],
    tree_summaries: list[dict],
) -> dict[str, tuple[int, int]]:
    """Attribute each deduplicated file and tree summary to one backing mount_key."""
    mounts_by_container: dict[str, list[tuple[str, str]]] = {}
    all_mounts: list[tuple[str, str]] = []
    for m in mounts:
        mounts_by_container.setdefault(m["container"], []).append((m["destination"], m["mount_key"]))
        all_mounts.append((m["destination"], m["mount_key"]))
    for entries_list in mounts_by_container.values():
        entries_list.sort(key=lambda item: (-len(item[0]), item[0]))
    all_mounts.sort(key=lambda item: (-len(item[0]), item[0]))

    def owner_key(item: dict) -> str | None:
        container = item.get("container") or ""
        path = item["path"]
        for mount_dst, mkey in mounts_by_container.get(container, ()):
            if path == mount_dst or path.startswith(mount_dst + "/"):
                return mkey
        for p in item.get("paths") or [path]:
            for mount_dst, mkey in all_mounts:
                if p == mount_dst or p.startswith(mount_dst + "/"):
                    return mkey
        return None

    totals: dict[str, list[int]] = {}
    for f in files:
        mkey = owner_key(f)
        if mkey is not None:
            bucket = totals.setdefault(mkey, [0, 0])
            bucket[0] += 1
            bucket[1] += f["size"]
    for t in tree_summaries:
        mkey = owner_key(t)
        if mkey is not None:
            bucket = totals.setdefault(mkey, [0, 0])
            bucket[0] += t["files"]
            bucket[1] += t["bytes"]
    return {k: (v[0], v[1]) for k, v in totals.items()}


def build_report(raw: str, manifest: dict, previous: dict | None = None) -> dict:
    data = parse_collection(raw)
    now = data["collected_at"]
    entries = manifest["entries"]
    prev_m = (previous or {}).get("measurements", {})
    prev_t = (previous or {}).get("collected_at")
    elapsed_days = max((now - prev_t) / 86400, 1 / 24) if prev_t else None

    # Attribute every physical file across all its discovered mount destination aliases
    # (compose path first, then basename), counting each physical file once while retaining
    # canonical cap and historical-comparison attribution.
    sums: dict[str, dict] = {}
    unmatched, orphans = [], []
    # Index exact names once instead of comparing every source file with the entire manifest.
    exact = {}
    patterns = []
    for entry in entries:
        if entry["kind"] in ("compose_path", "jsonl", "sqlite"):
            full = entry["kind"] == "compose_path"
            if "pattern" in entry:
                patterns.append((full, re.compile(entry["pattern"]), entry))
            else:
                exact.setdefault((full, entry["name"]), []).append(entry)
    legacy = next((e for e in manifest.get("runtime_budgets", [])
                   if e.get("name") == "Legacy paper binding ledgers"), None)
    tree_budget_by_path: dict[str, dict] = {
        posixpath.normpath(e["path"]): e
        for e in manifest.get("runtime_budgets", [])
        if isinstance(e.get("path"), str) and e["path"].strip()
    }
    for f in data["files"]:
        paths = f.get("paths") or [f["path"]]
        if any(TEMP_RE.search(p) for p in paths) and now - f["mtime"] > ORPHAN_TEMP_AGE_SECONDS:
            orphans.append(f)
            continue
        matched_by_id: dict[str, dict] = {}
        for p in paths:
            base_path = SIDECAR_RE.sub("", p)
            base_name = posixpath.basename(base_path)
            for key in ((True, base_path), (False, base_name)):
                for e in exact.get(key, ()):
                    matched_by_id.setdefault(entry_id(e), e)
            for full, pattern, e in patterns:
                if pattern.fullmatch(base_path if full else base_name):
                    matched_by_id.setdefault(entry_id(e), e)
            if legacy and _legacy_paper_state(p):
                matched_by_id.setdefault(entry_id(legacy), legacy)
        if not matched_by_id:
            if now - f["mtime"] > UNKNOWN_AGE_SECONDS:
                unmatched.append(f)
            continue
        ordered = sorted(matched_by_id.values(), key=_file_entry_rank)
        owner = ordered[0]
        file_aliases = ordered[1:]
        eid = entry_id(owner)
        m = sums.setdefault(eid, {"entry": owner, "aliases": [], "alias_ids": set(),
                                  "bytes": 0, "files": 0, "lines": None})
        for alias in file_aliases:
            aid = entry_id(alias)
            if aid != eid and aid not in m["alias_ids"]:
                m["alias_ids"].add(aid)
                m["aliases"].append(alias)
        m["bytes"] += f["size"]
        m["files"] += 1
        file_lines = next((data["line_counts"][p] for p in paths if p in data["line_counts"]), None)
        if file_lines is not None:
            m["lines"] = (m["lines"] or 0) + file_lines

    tree_summaries = data.get("tree_summaries") or []
    for t in tree_summaries:
        t_paths = t.get("paths") or [t["path"]]
        matched_by_id = {}
        for p in t_paths:
            base_path = posixpath.normpath(p)
            base_name = posixpath.basename(base_path)
            for key in ((True, base_path), (False, base_name)):
                for e in exact.get(key, ()):
                    matched_by_id.setdefault(entry_id(e), e)
            for full, pattern, e in patterns:
                if pattern.fullmatch(base_path if full else base_name):
                    matched_by_id.setdefault(entry_id(e), e)
            if base_path in tree_budget_by_path:
                tb = tree_budget_by_path[base_path]
                matched_by_id.setdefault(entry_id(tb), tb)
        if not matched_by_id:
            if now - t["mtime"] > UNKNOWN_AGE_SECONDS:
                unmatched.append({"path": t["path"], "size": t["bytes"], "count": t["files"]})
            continue
        ordered = sorted(matched_by_id.values(), key=_file_entry_rank)
        owner = ordered[0]
        tree_aliases = ordered[1:]
        eid = entry_id(owner)
        m = sums.setdefault(eid, {"entry": owner, "aliases": [], "alias_ids": set(),
                                  "bytes": 0, "files": 0, "lines": None})
        for alias in tree_aliases:
            aid = entry_id(alias)
            if aid != eid and aid not in m["alias_ids"]:
                m["alias_ids"].add(aid)
                m["aliases"].append(alias)
        m["bytes"] += t["bytes"]
        m["files"] += t["files"]

    # Resolve each manifest table/schema_table entry to its physical PostgreSQL relation
    # ("schema.relname") and count each physical relation once. Distinct schemas sharing a basename
    # have distinct physical_rel keys and are never merged.
    rel_counts: dict[str, int] = {}
    rel_by_base: dict[str, str] = {}
    for t in data["tables"]:
        base = t.split(".", 1)[1] if "." in t else t
        rel_counts[base] = rel_counts.get(base, 0) + 1
        rel_by_base[base] = t

    table_groups: dict[str, list[dict]] = {}
    for e in entries:
        if e["kind"] not in ("table", "schema_table"):
            continue
        key = e.get("name") or ""
        physical_rel: str | None = None
        if key in data["tables"]:
            physical_rel = key
        elif "." not in key and rel_counts.get(key) == 1:
            physical_rel = rel_by_base[key]
        if physical_rel is not None:
            table_groups.setdefault(physical_rel, []).append(e)

    for physical_rel, matched_entries in sorted(table_groups.items()):
        ordered = sorted(matched_entries, key=_table_entry_rank)
        canonical = ordered[0]
        aliases = ordered[1:]
        table = data["tables"][physical_rel]
        sums[entry_id(canonical)] = {
            "entry": canonical,
            "aliases": aliases,
            "physical_relation": physical_rel,
            "bytes": table["bytes"],
            "files": 0,
            "lines": 0,
            "rows": table["rows"],
        }

    measurements, findings = {}, []
    for eid, m in sums.items():
        e = m["entry"]
        aliases = m.get("aliases") or []
        all_entries = [e, *aliases]
        row = {"bytes": m["bytes"], "files": m["files"], "lines": m["lines"], "rows": m.get("rows")}
        if m.get("physical_relation"):
            row["physical_relation"] = m["physical_relation"]
        if aliases:
            row["alias_entry_ids"] = [entry_id(a) for a in aliases]
        old = prev_m.get(eid)
        if old is None:
            for a in aliases:
                old = prev_m.get(entry_id(a))
                if old is not None:
                    break
        if old is not None and elapsed_days:
            row["growth_per_day"] = int((m["bytes"] - old["bytes"]) / elapsed_days)
        measurements[eid] = row
        budget = _effective_budget(all_entries)
        extra_meta = {}
        if m.get("physical_relation"):
            extra_meta["physical_relation"] = m["physical_relation"]
        if aliases:
            extra_meta["alias_entry_ids"] = [entry_id(a) for a in aliases]
        if budget.get("max_bytes") is not None and m["bytes"] > budget["max_bytes"]:
            findings.append(_finding("exceeded_size", e, bytes=m["bytes"], limit=budget["max_bytes"],
                                     severity="red", **extra_meta))
        grow = row.get("growth_per_day")
        if budget.get("max_growth_per_day") is not None and grow is not None and grow > budget["max_growth_per_day"]:
            findings.append(_finding("exceeded_growth", e, growth_per_day=grow,
                                     limit=budget["max_growth_per_day"], severity="red", **extra_meta))
        if not budget and (
            e.get("bound_status") == "unbounded"
            or (e.get("bound_status") != "bounded" and any(a.get("bound_status") == "unbounded" for a in aliases))
        ):
            findings.append(_finding("unbounded", e, bytes=m["bytes"], severity="warning", **extra_meta))

    if orphans:
        by_dir: dict[str, dict] = {}
        for f in orphans:
            d = by_dir.setdefault(posixpath.dirname(f["path"]), {"count": 0, "bytes": 0})
            d["count"] += 1
            d["bytes"] += f["size"]
        for d, v in sorted(by_dir.items(), key=lambda kv: -kv[1]["bytes"]):
            findings.append({"finding": "orphan_temp_files", "directory": d, "count": v["count"],
                             "bytes": v["bytes"], "older_than_seconds": ORPHAN_TEMP_AGE_SECONDS,
                             "register_class": "RC3", "severity": "red"})
    unknown_by_dir: dict[str, dict] = {}
    for f in unmatched:
        dir_key = f["path"] if "count" in f else posixpath.dirname(f["path"])
        d = unknown_by_dir.setdefault(dir_key, {"count": 0, "bytes": 0, "example": f["path"]})
        d["count"] += int(f.get("count", 1))
        d["bytes"] += f["size"]
    for d, v in sorted(unknown_by_dir.items(), key=lambda kv: -kv[1]["bytes"])[:50]:
        findings.append({"finding": "unknown_state_file", "directory": d, "count": v["count"], "bytes": v["bytes"],
                         "example": v["example"], "older_than_seconds": UNKNOWN_AGE_SECONDS,
                         "register_class": "RC3", "severity": "warning"})

    usage = _mount_usage(data["mounts"], data["files"], tree_summaries)
    mount_table, mount_cov, mount_f = mount_findings(data["mounts"], data["mount_errors"], usage)
    findings += mount_f
    filesystems, source_capacity, capacity_f = capacity_report(data["capacity"], data["mounts"])
    findings += capacity_f
    sessions = data["openclaw_sessions"]
    # Legacy captures without the section stay replayable.
    if sessions["unavailable_reason"] not in (None, "not_collected"):
        findings.append({"finding": "openclaw_sessions_unavailable", "path": OPENCLAW_STATE_PATH,
                         "reason": sessions["unavailable_reason"], "exit_code": sessions["exit_code"],
                         "register_class": "RC3", "severity": "warning"})
    for a in sessions["agents"] or []:
        name = OPENCLAW_SESSION_ENTRIES.get(a["agent"]) or (
            OPENCLAW_RESEARCH_CHILD_ENTRY if a["agent"].endswith("-research-child") else OPENCLAW_PERSONA_ENTRY)
        limit = BUDGETS[name]["max_bytes"]
        if a["bytes"] > limit:
            findings.append({"finding": "exceeded_size", "entry": name, "agent": a["agent"],
                             "path": f"{OPENCLAW_STATE_PATH}/agents/{a['agent']}/sessions",
                             "bytes": a["bytes"], "limit": limit, "register_class": "RC3", "severity": "red"})

    for d in data["diagnostics"]:
        findings.append({"finding": "collection_stage_incomplete", "stage": d["stage"], "status": d["status"],
                         "exit_code": d["exit_code"], "seconds": d["seconds"],
                         "register_class": "RC3", "severity": "warning"})
    if data["transport_exit"] is not None:
        # Truncated capture: coverage is unproven, so this stays red.
        findings.append({"finding": "collection_transport_failed", "exit_code": data["transport_exit"],
                         "register_class": "RC3", "severity": "red"})

    mem_table, mem_findings = memory_findings(data["container_memory"], previous)
    findings += mem_findings
    # CPU is measurement only: no finding is ever created from it.
    cpu_table = cpu_rows(data["container_cpu"], now, previous)

    red = [f for f in findings if f.get("severity") == "red"]
    return {
        "schema_version": SCHEMA_VERSION,
        "collected_at": now,
        "collected_at_iso": datetime.fromtimestamp(now, timezone.utc).isoformat() if now else None,
        "status": "red" if red else "green",
        "red_count": len(red),
        "findings": findings,
        "measurements": measurements,
        "mounts": mount_table,
        "tree_summaries": [
            {"path": t["path"], "files": t["files"], "bytes": t["bytes"], "mtime": t["mtime"]}
            for t in tree_summaries
        ],
        "filesystems": filesystems,
        "source_capacity": source_capacity,
        "openclaw_sessions": sessions,
        "container_memory": {r["name"]: r for r in mem_table},
        "container_cpu": {r["id"]: r for r in cpu_table},
        "cpu_table": cpu_table,
        "memory_table": [{k: r[k] for k in ("service", "limit", "peak", "percent", "max_events", "oom_kill", "restarts")}
                         for r in mem_table],
        "coverage": {
            "manifest_entries": len(entries),
            "measured": len(measurements),
            "files_seen": len(data["files"]) + sum(t["files"] for t in tree_summaries),
            "tables_seen": len(data["tables"]),
            "line_counts_status": "provided_in_raw" if data["line_counts"] else "unavailable_metadata_only",
            **mount_cov,
        },
        "headline": {**{k: data[k] for k in ("disk", "memory", "docker_df", "top_containers_by_memory")},
                     "host_cpus": data["host"]["cpus"], "loadavg": data["host"]["loadavg"],
                     "top_containers_by_cpu": top_cpu(cpu_table)},
        "diagnostics": data["diagnostics"],
        "storage_attribution": data["storage_attribution"],
        "previous_collected_at": prev_t,
    }


# The operator reviews one exact sibling locally. Neither daily command calls
# this path. Never infer ownership from the broad TEMP_RE used for reporting.
_STORE_LOCKS = {
    "incidents": {"incidents.json", "delivered_suggestions.json", "downstream_pending_work.json"},
    "reconciliation-drift": {"drift_evaluations.json", "alert_handoffs.json", "reconciliation_records.json",
                             "drift_reports.json", "work_claims.json", "worker_states.json",
                             "consumer-worker-state.json", "incident-listener-state.json"},
    "evolution": {"decisions.json", "proposal_delivery_inbox.json", "programs.json"},
    "governance": {"freeze_orders.json", "rollbacks.json", "human_gate_decisions.json",
                   "consultation_handoffs.json"},
}

_RECONCILIATION_DRIFT_STORES = frozenset({
    "drift_evaluations.json",
    "alert_handoffs.json",
    "reconciliation_records.json",
    "drift_reports.json",
    "work_claims.json",
    "worker_states.json",
})


def _stat_identity(info) -> tuple[int, ...]:
    """Compare durable file identity and timestamps while ignoring read-induced atime."""
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_nlink,
        info.st_uid,
        info.st_gid,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _is_safe_drift_local_temp(
    candidate: Path,
    target: Path,
    *,
    allow_concatenated_objects: bool,
) -> bool:
    """Return True only when a drift temp sibling is corrupt/truncated or byte-identical."""
    repo_root = str(REPO_ROOT)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from services.foundation.reliable_delivery import (
        classify_json_object_file,
        files_byte_identical,
    )

    json_status = classify_json_object_file(
        candidate,
        allow_concatenated_objects=allow_concatenated_objects,
    )
    if json_status == "invalid":
        return True
    return json_status == "valid" and bool(files_byte_identical(candidate, target))


def _writer_lock(target: Path) -> str | None:
    directory, name = target.parent.name, target.name
    # MemberVirtualBooks.observe uses a trailing lock. The ledger and lifecycle
    # outbox have no such fence: only the fleet may sweep them on retirement.
    if directory == "paper-performance":
        suffix = ".lifecycle-outbox.json.member-books.json"
        if name.endswith(suffix) and _legacy_paper_state("/data/runtime/paper-performance/" + name[:-len(suffix)]):
            return name + ".lock"
    if name in _STORE_LOCKS.get(directory, ()):
        suffix = "flock" if directory == "governance" or name == "programs.json" else "lock"
        return f".{name}.{suffix}"
    return None


def sweep_local_temp(target: Path, sibling: str, *, apply: bool = False) -> str:
    """Check one local candidate under the writer's existing exclusive lock."""
    import fcntl
    import os
    import stat
    import time

    lock = _writer_lock(target)
    if not lock or target.parent.absolute() != target.parent.resolve():
        return "unknown_owner"
    name = re.escape(target.name)
    if target.name in {"decisions.json", "proposal_delivery_inbox.json"}:
        pattern = rf"\.{name}\.[a-z0-9_]{{8}}\.tmp"  # NamedTemporaryFile
    else:
        pattern = rf"\.?{name}(?:\.[0-9a-f]{{32}})?\.tmp"
    if target.parent.name == "reconciliation-drift":
        # Releases before the deterministic name used Python's 8-character suffix.
        pattern += rf"|\.{name}\.[a-z0-9_]{{8}}\.tmp"
        if target.name in _RECONCILIATION_DRIFT_STORES:
            # Bounded dotless fallback slots from ReconciliationDriftStore._FALLBACK_TEMP_SLOTS.
            pattern += rf"|{name}\.(?:fallback|fallbk02)\.tmp"
    if not re.fullmatch(pattern, sibling):
        return "unknown_sibling"
    candidate = target.with_name(sibling)
    lock_path = target.with_name(lock)
    is_drift = target.parent.name == "reconciliation-drift"
    allow_concat = target.name in _RECONCILIATION_DRIFT_STORES
    try:
        with os.fdopen(os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            owner, real, temp = os.fstat(guard.fileno()), target.lstat(), candidate.lstat()
            if (not all(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 for s in (owner, real, temp))
                    or real.st_size == 0 or len({owner.st_uid, real.st_uid, temp.st_uid}) != 1):
                return "unsafe_identity"
            if time.time_ns() - temp.st_mtime_ns <= ORPHAN_TEMP_AGE_SECONDS * 10**9:
                return "recent"
            if temp.st_mtime_ns >= real.st_mtime_ns:
                return "possible_recovery"
            temp_id = _stat_identity(temp)
            snapshots = (
                (lock_path, _stat_identity(owner)),
                (target, _stat_identity(real)),
                (candidate, temp_id),
            )
            if not apply:
                if is_drift:
                    if not _is_safe_drift_local_temp(
                        candidate,
                        target,
                        allow_concatenated_objects=allow_concat,
                    ):
                        return "possible_recovery"
                    if any(_stat_identity(path.lstat()) != snap for path, snap in snapshots):
                        return "changed"
                return "eligible"
            with os.fdopen(os.open(candidate, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if _stat_identity(os.fstat(handle.fileno())) != temp_id or any(
                    _stat_identity(path.lstat()) != snap for path, snap in snapshots
                ):
                    return "changed"
                if is_drift:
                    if not _is_safe_drift_local_temp(
                        candidate,
                        target,
                        allow_concatenated_objects=allow_concat,
                    ):
                        return "possible_recovery"
                    if _stat_identity(os.fstat(handle.fileno())) != temp_id or any(
                        _stat_identity(path.lstat()) != snap for path, snap in snapshots
                    ):
                        return "changed"
                candidate.unlink()
            return "removed"
    except OSError:
        return "busy_or_unavailable"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--output", required=True, type=Path)
    c.add_argument("--transport", type=Path, default=REPO_ROOT / "scripts" / "dev_vm_ssh.sh")
    r = sub.add_parser("report")
    r.add_argument("--raw", required=True, type=Path)
    r.add_argument("--output", required=True, type=Path)
    r.add_argument("--manifest", type=Path, default=MANIFEST_PATH)
    r.add_argument("--previous", type=Path)
    local = sub.add_parser("sweep-local", help="check one local sibling, never connect to hosted")
    local.add_argument("target", type=Path)
    local.add_argument("sibling", help="exact basename of the temporary sibling")
    local.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    if args.cmd == "sweep-local":
        outcome = sweep_local_temp(args.target, args.sibling, apply=args.apply)
        print(outcome)
        return 0 if outcome in {"eligible", "removed"} else 1
    if args.cmd == "collect":
        collect(args.output, args.transport)
        return 0
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    previous = None
    if args.previous and args.previous.is_file():
        try:
            previous = json.loads(args.previous.read_text(encoding="utf-8"))
        except ValueError:
            previous = None
    report = build_report(args.raw.read_text(encoding="utf-8"), manifest, previous)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(f"hosted storage: {report['status']} ({report['red_count']} red findings, "
          f"{report['coverage']['measured']} entries measured)")
    return 1 if report["status"] == "red" else 0


if __name__ == "__main__":
    sys.exit(main())
