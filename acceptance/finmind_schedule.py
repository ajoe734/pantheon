"""Read-only verdict on one hosted refresh of the three FinMind fundamentals schedules.

FINMIND-GATE-SCHEDULE-UNDER-CALLER-TIMEOUT-20261225. From a checkout of latest dev::

    python3 -m acceptance.finmind_schedule --run-id RUN [--attempt N] \\
        [--container-log LOG] [--container-inspect INSPECT] [--plan PLAN] \\
        [--watermark WM --watermark WM] [--harness REPORT]

The run record and its ``tw-refresh-outcome`` artifact are read with ``gh`` (GET only). The
other files are originals the coordinator reads on the host of that same run. The workflow keeps
neither the schedule response nor the source-ingest log, and the steady restore recreates the
container, so follow LOG and take INSPECT while the refresh is still running::

    docker logs -f -t <bounded source-ingest container> > LOG
    docker inspect <source-ingest container>        > INSPECT
    POST /api/source-ingest/active-universe/plan    > PLAN   (computed at read time)
    GET  /api/source-ingest/watermarks/{connector}  > WM     (monthly, quarterly)
    scripts/measure_active_universe_schedule.py     > REPORT (measurement only)

Exit 0 ``pass``, 1 ``fail`` (a violation was observed), 2 ``undeterminable`` (evidence is
missing or belongs to another run or version). Nothing is triggered and nothing is written.
"""
from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

FIX_COMMIT = "9721fff70d9df07ea7d6091510b38d584038a08c"
WORKFLOW = ".github/workflows/dev-tw-market-refresh.yml"
CALLER_SCRIPT = "scripts/deploy_nonprod_vm.sh"
CALLER_SIGNATURE = (
    'def request_json(url: str, *, method: str = "GET", payload: dict | None = None, '
    "timeout: float = 30.0) -> dict:"
)
PROFILES = (
    "tw-finmind-monthly-revenue",
    "tw-finmind-quarterly-statements",
    "tw-finmind-valuation",
)
GATE_PROFILES = PROFILES[:2]  # valuation has no gate coverage and no rotation cursor
BUDGET_SECONDS = 20.0
PHASES = (
    "watermarks_ms",
    "fanout_ms",
    "gate_ranking_ms",
    "plan_ms",
    "lock_wait_ms",
    "authoritative_reconcile_lock_wait_ms",
    "source_execution_lock_wait_ms",
    "enqueue_ms",
    "total_ms",
)
SCHEDULE_FAILURE = re.compile(
    r"active-universe/schedule[^\n]*(?:timed out|failed)|active_universe_schedule_lock_timeout"
)
TIMING_SCOPE = {
    "call_total_ms": "handler total_ms of the online active_universe_schedule event",
    "inside_total_ms": "watermarks, fanout, lock wait, connector config reads and "
    "enqueue_frontier replay (the last two within enqueue_ms)",
    "not_observed": "client wall time, threadpool queueing, request parsing and response "
    "serialization; no existing output records them",
    "harness": "times fanout only; connector config reads and enqueue_frontier are outside it",
}


def _time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def schedule_events(log: str) -> list[tuple[datetime, dict[str, Any]]]:
    """``docker logs -t`` lines; a line without its container timestamp cannot be bound."""
    events = []
    for line in log.splitlines():
        stamp, _, body = line.partition(" ")
        at = _time(stamp)
        if at is None or not body.startswith("{"):
            continue
        try:
            event = json.loads(body)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("event") == "active_universe_schedule":
            events.append((at, event))
    return events


def evaluate(
    *,
    run: Mapping[str, Any],
    files: Mapping[str, Any],
    contains_fix: Callable[[str], bool | None],
    script_at: Callable[[str], str | None],
    log: str | None = None,
    inspect: Any = None,
    plan: Any = None,
    watermarks: Sequence[Any] = (),
    harness: Any = None,
) -> dict[str, Any]:
    failures: list[str] = []
    missing: list[str] = []
    run_id = run.get("id")
    start = _time(run.get("run_started_at"))
    end = _time(run.get("updated_at"))
    head = str(run.get("head_sha") or "")
    if run.get("path") != WORKFLOW or run.get("status") != "completed":
        missing.append("run is not a completed dev-tw-market-refresh run")
    if not run_id or start is None or end is None or not head:
        missing.append("run id, attempt window or head_sha is absent")

    def within(value: Any) -> bool:
        at = value if isinstance(value, datetime) else _time(value)
        return bool(at and start and end and start <= at <= end)

    def require_fix(label: str, sha: str) -> None:
        if not sha or contains_fix(sha) is not True:
            missing.append(f"{label} {sha or '(absent)'} is not shown to contain the fix")

    require_fix("workflow head_sha", head)
    script = script_at(head) if head else None
    if script is None:
        missing.append("caller script at the workflow head_sha is unreadable")
    elif CALLER_SIGNATURE not in script:
        failures.append("the schedule caller timeout differs from 30.0 seconds")

    def same_run(name: str, what: str) -> Mapping[str, Any]:
        body = _mapping(files.get(name))
        if not body:
            missing.append(f"{what}: outcome file {name} is absent or empty")
        elif not str(body.get("call_id") or "").startswith(f"{run_id}-"):
            missing.append(f"{what}: call_id does not belong to run {run_id}")
            return {}
        return body

    container = _mapping(inspect[0] if isinstance(inspect, list) and len(inspect) == 1 else inspect)
    labels = _mapping(_mapping(container.get("Config")).get("Labels"))
    revision = str(labels.get("org.opencontainers.image.revision") or "")
    created = _time(container.get("Created"))
    if not container:
        missing.append("source-ingest docker inspect (actual service image)")
    else:
        require_fix("source-ingest image revision", revision)
        if created is None or not str(container.get("Image") or "").startswith("sha256:"):
            missing.append("source-ingest image id or container creation time")

    events = schedule_events(log or "")
    if log is None:
        missing.append("source-ingest timestamped log (online call timing)")

    profiles: dict[str, Any] = {}
    for cid in PROFILES:
        outcome = same_run(f"{cid}-refresh-outcome.json", cid)
        status = outcome.get("status")
        if outcome and status != "completed":
            missing.append(f"{cid}: refresh status={status} reason={outcome.get('reason')}")
        if SCHEDULE_FAILURE.search(f"{outcome.get('reason')}\n{outcome.get('log')}"):
            failures.append(f"{cid}: the refresh outcome records a schedule timeout or failure")

        calls = []
        for at, event in events:
            if event.get("connectors") != [cid] or not within(at):
                continue
            total = event.get("total_ms")
            if event.get("outcome") != "ok" or event.get("lock_timed_out") is not False:
                failures.append(f"{cid}: schedule call outcome={event.get('outcome')} at {at.isoformat()}")
            if _number(total) and total > BUDGET_SECONDS * 1000:
                failures.append(f"{cid}: schedule call took {total} ms")
            absent = [name for name in PHASES if not _number(event.get(name))]
            if absent:
                missing.append(f"{cid}: phase timing absent: {', '.join(absent)}")
            if event.get("budget_seconds") != BUDGET_SECONDS:
                missing.append(f"{cid}: handler budget_seconds is not {BUDGET_SECONDS}")
            if event.get("enqueue") is not True or not event.get("enqueued_count"):
                missing.append(f"{cid}: schedule call enqueued nothing")
            if created and at < created:
                missing.append(f"{cid}: schedule call predates the inspected container")
            calls.append(
                {
                    "at": at.isoformat(),
                    "outcome": event.get("outcome"),
                    **{name: event.get(name) for name in (*PHASES, "gate_ranking_fingerprint_ms")},
                }
            )
        if not calls:
            missing.append(f"{cid}: no online schedule call observed inside the run window")
        profiles[cid] = {"refresh_status": status, "reason": outcome.get("reason"), "calls": calls}

    memory = _mapping(same_run("steady-restore-check.json", "memory").get("bounded_runtime"))
    peak, limit = memory.get("memory_peak_bytes"), memory.get("memory_limit_bytes")
    if memory.get("oom_killed") is True:
        failures.append("source-ingest was killed for memory")
    if not (_number(peak) and _number(limit) and memory.get("oom_killed") is False):
        missing.append("bounded runtime memory peak, limit or oom_killed of this run")
    headroom = limit - peak if _number(peak) and _number(limit) else None
    if headroom is not None and headroom <= 0:
        failures.append("source-ingest reached its memory limit")

    updates = _mapping(plan).get("connector_updates") or []
    cursors = {
        body.get("connector_id"): body
        for body in (_mapping(_mapping(item).get("watermark")) for item in watermarks)
    }
    for cid in GATE_PROFILES:
        coverage = next(
            (
                _mapping(item.get("gate_coverage"))
                for item in updates
                if _mapping(item).get("connector_id") == cid and item.get("gate_coverage")
            ),
            {},
        )
        if coverage.get("status") != "ok":
            missing.append(f"{cid}: gate_coverage status={coverage.get('status')}")
        cursor = _mapping(cursors.get(cid))
        if not cursor.get("value") or not within(cursor.get("updated_at")):
            missing.append(f"{cid}: no rotation cursor written inside the run window")
        profiles[cid]["gate_coverage_at_read_time"] = dict(coverage) or None
        profiles[cid]["rotation_cursor"] = dict(cursor) or None

    return {
        "schema_version": "finmind_schedule_verdict.v1",
        "verdict": "fail" if failures else "undeterminable" if missing else "pass",
        "failures": failures,
        "missing": missing,
        "run": {
            "id": run_id,
            "attempt": run.get("run_attempt"),
            "workflow_head_sha": head,
            "started_at": run.get("run_started_at"),
            "updated_at": run.get("updated_at"),
        },
        "source_ingest": {"image": container.get("Image"), "revision": revision or None},
        "memory": {"peak_bytes": peak, "limit_bytes": limit, "headroom_bytes": headroom},
        "profiles": profiles,
        "timing_scope": TIMING_SCOPE,
        "measurement_not_call_timing": harness,
    }


def _gh(path: str) -> bytes:
    return subprocess.run(
        ["gh", "api", "--method", "GET", path], check=True, capture_output=True, timeout=120
    ).stdout


def fetch_run(repo: str, run_id: int, attempt: int | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run attempt record plus the JSON outcome files that attempt uploaded (read in memory)."""
    base = f"repos/{repo}/actions/runs/{run_id}"
    run = json.loads(_gh(f"{base}/attempts/{attempt}" if attempt else base))
    start, end = _time(run.get("run_started_at")), _time(run.get("updated_at"))
    files: dict[str, Any] = {}
    for artifact in json.loads(_gh(f"{base}/artifacts?per_page=100"))["artifacts"]:
        created = _time(artifact.get("created_at"))
        if artifact.get("name") != "tw-refresh-outcome" or artifact.get("expired"):
            continue
        if not (created and start and end and start <= created <= end):
            continue  # another attempt's artifact
        with zipfile.ZipFile(io.BytesIO(_gh(f"repos/{repo}/actions/artifacts/{artifact['id']}/zip"))) as bundle:
            for info in bundle.infolist():
                if info.filename.endswith(".json") and info.file_size <= 2_000_000:
                    files[info.filename] = json.loads(bundle.read(info))
    return run, files


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    root = Path(__file__).resolve().parents[1]
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=60)


def contains_fix(sha: str) -> bool | None:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        return None
    code = _git("merge-base", "--is-ancestor", FIX_COMMIT, sha).returncode
    return {0: True, 1: False}.get(code)


def script_at(sha: str) -> str | None:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        return None
    shown = _git("show", f"{sha}:{CALLER_SCRIPT}")
    return shown.stdout if shown.returncode == 0 else None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int)
    parser.add_argument("--repo", default="ajoe734/pantheon")
    parser.add_argument("--container-log", type=Path)
    parser.add_argument("--container-inspect", type=Path)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--watermark", type=Path, action="append", default=[])
    parser.add_argument("--harness", type=Path)
    args = parser.parse_args(argv)

    def load(path: Path | None) -> Any:
        return json.loads(path.read_text(encoding="utf-8")) if path else None

    try:
        run, files = fetch_run(args.repo, args.run_id, args.attempt)
        report = evaluate(
            run=run,
            files=files,
            contains_fix=contains_fix,
            script_at=script_at,
            log=args.container_log.read_text(encoding="utf-8", errors="replace")
            if args.container_log
            else None,
            inspect=load(args.container_inspect),
            plan=load(args.plan),
            watermarks=[load(path) for path in args.watermark],
            harness=load(args.harness),
        )
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        report = {"verdict": "undeterminable", "missing": [f"read failed: {type(exc).__name__}: {exc}"]}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return {"pass": 0, "fail": 1}.get(report["verdict"], 2)


if __name__ == "__main__":
    raise SystemExit(main())
