#!/usr/bin/env python3
"""Read-only acceptance of a post-merge dev Taiwan refresh (requires authenticated gh).

Usage: python3 scripts/probe_tw_refresh_restore.py --run-id RUN --merged-commit SHA
No refresh, deployment, remote restore or state mutation is performed.
Exit codes: 0 passed, 1 failed, 2 not_exercised (read the next executing refresh).
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess

REPO = "ajoe734/pantheon"


def gh(*args: str, raw: bool = False):
    value = subprocess.check_output(["gh", *args], text=True, timeout=60)
    return value if raw else json.loads(value)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--merged-commit", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}", args.merged_commit):
        parser.error("--merged-commit requires the full reviewed merge SHA")
    run = gh("api", f"repos/{REPO}/actions/runs/{args.run_id}")
    failures = []
    if run["head_branch"] != "dev" or run["path"] != ".github/workflows/dev-tw-market-refresh.yml":
        failures.append("run is not the dev Taiwan refresh workflow")
    if run["status"] != "completed":
        failures.append("refresh has not finished")
    comparison = gh("api", f"repos/{REPO}/compare/{args.merged_commit}...{run['head_sha']}")
    if comparison["status"] not in ("ahead", "identical"):
        failures.append("refresh head does not contain the supplied merge")
    jobs = gh("api", f"repos/{REPO}/actions/runs/{args.run_id}/jobs?per_page=100")["jobs"]
    refresh_jobs = [job for job in jobs if job["name"] == "Taiwan Market Daily Refresh"]
    retired = []
    recreates = []
    if len(refresh_jobs) != 1:
        failures.append("expected exactly one refresh job")
    else:
        job = refresh_jobs[0]
        logs = gh("api", f"repos/{REPO}/actions/jobs/{job['id']}/logs", raw=True)
        # Anchor records after the optional Actions timestamp. Echoed workflow source,
        # including literal counters/receipts in print or echo statements, is not evidence.
        prefix = r"^(?:\d{4}-\d{2}-\d{2}T[\d:.]+Z[ \t]+)?"
        if re.search(prefix + r"\[remote-deploy\][^\r\n]*(?:bounded_runtime_stale_restore_failed|record [^\r\n]* kept: restore failed)", logs, re.MULTILINE):
            failures.append("refresh encountered stale-record/restore failure")
        checks = [step for step in job["steps"] if step["name"] == "Verify and restore steady source-ingest posture"]
        if len(checks) != 1 or checks[0]["conclusion"] != "success":
            failures.append("hosted steady restore step did not pass")
        healthy = re.search(prefix + r"\[remote-deploy\] steady posture check: status=(healthy|restored) reason=([^\r\n]*)", logs, re.MULTILINE)
        if not healthy:
            failures.append("missing emitted healthy/restored steady posture outcome")
        retired = re.findall(prefix + r"\[remote-deploy\] bounded runtime record retired: [^\r\n]*\breason=restored_in_place(?:[ \t]|$)[^\r\n]*", logs, re.MULTILINE)
        recreates = [
            {"enter": int(entered), "restore": int(restored)}
            for entered, restored in re.findall(
                prefix + r"bounded runtime: recreates=(\d+)\+(\d+)(?:[ \t]|$)", logs, re.MULTILINE
            )
        ]
    exercised = bool(retired) or any(count["enter"] >= 1 and count["restore"] >= 1 for count in recreates)
    status = "failed" if failures else "passed" if exercised else "not_exercised"
    # This read-only probe observes run logs, not the host filesystem. Do not infer
    # record deletion from a healthy steady check, especially on an all-noop run.
    disposition = "unproven"
    if status == "passed":
        disposition = "restored_in_place retirement receipt observed" if retired else "bounded entry and restore recreates observed with healthy/restored steady posture"
    print(json.dumps({
        "passed": status == "passed",
        "status": status,
        "run_id": args.run_id,
        "head_sha": run["head_sha"],
        "merged_commit": args.merged_commit,
        "restored_in_place_receipts": len(retired),
        "bounded_runtime_recreates": recreates,
        "record_disposition": disposition,
        "failures": failures,
    }, indent=2))
    return {"passed": 0, "failed": 1, "not_exercised": 2}[status]


if __name__ == "__main__":
    raise SystemExit(main())
