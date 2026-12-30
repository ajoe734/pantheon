"""Read-only verdict on one hosted refresh of the three FinMind fundamentals schedules.

FINMIND-GATE-SCHEDULE-UNDER-CALLER-TIMEOUT-20261225. From a checkout of latest dev::

    python3 -m acceptance.finmind_schedule --run-id RUN [--attempt N] \\
        [--container-log LOG] [--container-inspect INSPECT] [--receipt RECEIPT] \\
        [--plan PLAN] [--watermark WM --watermark WM] [--harness REPORT]

The run record and its ``tw-refresh-outcome`` artifact are read with ``gh`` (GET only). The
other files are originals the coordinator reads on the deploy host. A bounded refresh keeps the
serving source-ingest container (runtime posture, 3ceeea5b94), so LOG and INSPECT can be taken
after the run, until a later deployment replaces the container::

    docker logs -t <source-ingest container> > LOG
    docker inspect <source-ingest container> > INSPECT
    cat ~/pantheon-ci-deploy/deployment-receipts/dev/root/backend-components-receipt.json > RECEIPT
    POST /api/source-ingest/active-universe/plan    > PLAN   (computed at read time)
    GET  /api/source-ingest/watermarks/{connector}  > WM     (monthly, quarterly)
    docker compose -p pantheon exec -T source-ingest python -B - \\
        < scripts/measure_active_universe_schedule.py > REPORT  (offline timing, actual headroom)

Exit 1 ``fail`` (a violation was observed) or 2 ``undeterminable``. The only timing any existing
output records is the handler ``total_ms``; the client wall time of the schedule call is not
observed, so the complete-call bound cannot be judged and this entry does not report ``pass``.
``handler_checks`` says how everything that is observable came out. Nothing is triggered and
nothing is written.
"""
from __future__ import annotations

import argparse
import io
import json
import math
import re
import subprocess
import zipfile
from datetime import datetime, timezone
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
SCHEDULE_URL_ARGUMENT = 'f"{api_url}/api/source-ingest/active-universe/schedule",'
CALLER_TIMEOUT_SECONDS = 30.0
SCHEDULE_CALL_SITES = 2  # official cash pending binding and bounded dataset preparation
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
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def _finite(value: Any) -> Any:
    return None if isinstance(value, float) and not math.isfinite(value) else value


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


def _call_text(script: str, open_paren: int) -> str:
    depth = 0
    for index in range(open_paren, len(script)):
        depth += {"(": 1, ")": -1}.get(script[index], 0)
        if depth == 0:
            return script[open_paren : index + 1]
    return script[open_paren:]


def caller_timeouts(script: str) -> tuple[list[str], list[str]]:
    """(violations, unrecognised) for the default and every schedule call site of the caller."""
    violations: list[str] = []
    unrecognised: list[str] = []
    if CALLER_SIGNATURE not in script:
        violations.append("the request_json default timeout differs from 30.0 seconds")
    sites = [match.start() for match in re.finditer(re.escape(SCHEDULE_URL_ARGUMENT), script)]
    if len(sites) != SCHEDULE_CALL_SITES:
        unrecognised.append(f"{len(sites)} schedule call sites found, expected {SCHEDULE_CALL_SITES}")
    for site in sites:
        helper = script.rfind("request_json(", 0, site)
        direct = script.rfind("urllib.request.Request(", 0, site)
        line = script.count("\n", 0, site) + 1
        if helper > direct:
            # no override means the 30.0 default checked above
            found = re.search(r"\btimeout\s*=\s*([^,)\n]+)", _call_text(script, script.index("(", helper)))
            value = found.group(1).strip() if found else str(CALLER_TIMEOUT_SECONDS)
        else:
            found = re.compile(r"urlopen\(req\b(?:,\s*timeout=([^)\n]+))?\)").search(script, site)
            value = (found.group(1) or "(none)").strip() if found else "(none)"
        if value not in ("30", "30.0"):
            violations.append(f"schedule call at {CALLER_SCRIPT}:{line} uses timeout={value}")
    return violations, unrecognised


def harness_headroom(harness: Any) -> list[float] | None:
    """cgroup headroom samples of the measurement report; None when any sample is unusable."""
    report = _mapping(harness)
    snapshots = [report.get("memory_start"), report.get("memory_end")]
    snapshots += [_mapping(item).get("memory") for item in report.get("profile_calls") or []]
    samples = []
    for snapshot in map(_mapping, snapshots):
        values = [snapshot.get(f"cgroup_memory_{name}_mb") for name in ("headroom", "max", "current")]
        if not all(map(_number, values)) or abs(values[1] - values[2] - values[0]) > 0.02:
            return None
        samples.append(values[0])
    return samples


def evaluate(
    *,
    run: Mapping[str, Any],
    files: Mapping[str, Any],
    contains_fix: Callable[[str], bool | None],
    script_at: Callable[[str], str | None],
    log: str | None = None,
    inspect: Any = None,
    receipt: Any = None,
    plan: Any = None,
    watermarks: Sequence[Any] = (),
    harness: Any = None,
) -> dict[str, Any]:
    failures: list[str] = []
    missing: list[str] = []
    warnings: list[str] = []
    run_id = run.get("id")
    start = _time(run.get("run_started_at"))
    end = _time(run.get("updated_at"))
    head = str(run.get("head_sha") or "")
    if run.get("path") != WORKFLOW or run.get("status") != "completed":
        missing.append("run is not a completed dev-tw-market-refresh run")
    attempt = run.get("run_attempt")
    if not (run_id and _number(attempt) and attempt >= 1) or start is None or end is None or not head:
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
    else:
        violations, unrecognised = caller_timeouts(script)
        failures.extend(violations)
        missing.extend(unrecognised)

    def same_run(name: str, what: str, connector: str | None = None) -> tuple[Mapping[str, Any], datetime | None]:
        """The outcome body and the start of the call that wrote it, when both bind to this attempt."""
        body = _mapping(files.get(name))
        if not body:
            missing.append(f"{what}: outcome file {name} is absent or empty")
            return {}, None
        stamp = re.fullmatch(rf"{run_id}-(\d{{9,11}})-\d+-\d+", str(body.get("call_id") or ""))
        called = datetime.fromtimestamp(int(stamp.group(1)), timezone.utc) if stamp else None
        if not within(called):
            missing.append(f"{what}: call_id does not belong to run {run_id} attempt {attempt}")
            return {}, None
        if connector and body.get("connector_id") != connector:
            missing.append(f"{what}: outcome connector_id is {body.get('connector_id')}")
            return {}, None
        return body, called

    container = _mapping(inspect[0] if isinstance(inspect, list) and len(inspect) == 1 else inspect)
    config = _mapping(container.get("Config"))
    labels = _mapping(config.get("Labels"))
    revision = str(labels.get("org.opencontainers.image.revision") or "")
    created = _time(container.get("Created"))
    image = str(container.get("Image") or "")
    record = _mapping(receipt)
    service = _mapping(_mapping(record.get("services")).get("source-ingest"))
    if not container:
        missing.append("source-ingest docker inspect (actual service image)")
    else:
        if created is None or not image.startswith("sha256:"):
            missing.append("source-ingest image id or container creation time")
        if (
            labels.get("com.docker.compose.project") != "pantheon"
            or labels.get("com.docker.compose.service") != "source-ingest"
            or "PANTHEON_ENV=dev" not in (config.get("Env") or [])
        ):
            missing.append("inspected container is not the dev pantheon source-ingest service")
        if revision:  # only some images carry the label
            require_fix("source-ingest image revision", revision)
    if not record:
        missing.append("backend-components-receipt.json of the deployment that built the service")
    else:
        if record.get("status") != "passed" or record.get("deployment_environment") != "dev":
            missing.append("component receipt is not a passed dev deployment")
        require_fix("component receipt deploy_source_sha", str(record.get("deploy_source_sha") or ""))
        if not image or service.get("image_id") != image:
            missing.append("component receipt source-ingest image_id differs from the inspected image")
        if service.get("matches_expected_image") is not True:
            missing.append("component receipt does not record matches_expected_image for source-ingest")
        if revision and service.get("image_revision") not in (None, revision):
            missing.append("component receipt image_revision differs from the inspected label")

    events = schedule_events(log or "")
    if log is None:
        missing.append("source-ingest timestamped log (online call timing)")

    profiles: dict[str, Any] = {}
    for cid in PROFILES:
        outcome, called = same_run(f"{cid}-refresh-outcome.json", cid, cid)
        status = outcome.get("status")
        if status == "failed":
            failures.append(f"{cid}: refresh failed reason={outcome.get('reason')}")
        elif outcome and status != "completed":
            missing.append(f"{cid}: refresh status={status} reason={outcome.get('reason')}")
        if SCHEDULE_FAILURE.search(f"{outcome.get('reason')}\n{outcome.get('log')}"):
            failures.append(f"{cid}: the refresh outcome records a schedule timeout or failure")

        calls = []
        for at, event in events:
            if event.get("connectors") != [cid] or event.get("enqueue") is not True:
                continue
            if not (called and within(at) and at >= called):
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
            if cid in GATE_PROFILES and not _number(event.get("gate_ranking_fingerprint_ms")):
                missing.append(f"{cid}: gate_ranking_fingerprint_ms is not a number")
            if not event.get("enqueued_count"):
                missing.append(f"{cid}: schedule call enqueued nothing")
            if created and at < created:
                missing.append(f"{cid}: schedule call predates the inspected container")
            calls.append(
                {
                    "at": at.isoformat(),
                    "outcome": event.get("outcome"),
                    **{name: _finite(event.get(name)) for name in (*PHASES, "gate_ranking_fingerprint_ms")},
                }
            )
        if not calls:
            missing.append(f"{cid}: no online schedule call observed inside the run window")
        profiles[cid] = {"refresh_status": status, "reason": outcome.get("reason"), "calls": calls}

    restore, _ = same_run("steady-restore-check.json", "memory")
    memory = _mapping(restore.get("bounded_runtime"))
    peak, limit = memory.get("memory_peak_bytes"), memory.get("memory_limit_bytes")
    if memory.get("oom_killed") is True:
        failures.append("source-ingest was killed for memory")
    if not (_number(peak) and _number(limit) and memory.get("oom_killed") is False):
        missing.append("bounded runtime memory peak, limit or oom_killed of this run")
    at_limit = _number(peak) and _number(limit) and peak >= limit
    if at_limit and memory.get("oom_killed") is False:
        # memory.peak counts reclaimable page cache, so reaching the limit is not itself a failure
        warnings.append(f"peak_at_limit: memory.peak {peak} reached the limit {limit} without an OOM kill")
    samples = None
    if harness is not None:
        samples = harness_headroom(harness)
        measured = _time(_mapping(harness).get("measured_at"))
        if samples is None or not (measured and start and measured >= start):
            samples = None
            missing.append("measurement report has no usable cgroup headroom taken since this run")
    if at_limit and not (samples and min(samples) > 0):
        missing.append("actual cgroup_memory_headroom_mb (--harness) while memory.peak is at the limit")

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

    handler_checks = "fail" if failures else "undeterminable" if missing else "pass"
    # No existing output records it; handler total_ms alone never proves the complete call.
    missing.append("client wall time of the schedule calls (only handler total_ms is recorded)")

    return {
        "schema_version": "finmind_schedule_verdict.v1",
        "verdict": "fail" if failures else "undeterminable",
        "handler_checks": handler_checks,
        "timing_basis": "handler_total_ms_only",
        "client_wall_time_observed": False,
        "failures": failures,
        "warnings": warnings,
        "missing": missing,
        "run": {
            "id": run_id,
            "attempt": run.get("run_attempt"),
            "workflow_head_sha": head,
            "started_at": run.get("run_started_at"),
            "updated_at": run.get("updated_at"),
        },
        "source_ingest": {
            "image": container.get("Image"),
            "revision": revision or None,
            "deploy_source_sha": record.get("deploy_source_sha"),
        },
        "memory": {
            "peak_bytes": _finite(peak),
            "limit_bytes": _finite(limit),
            "peak_headroom_bytes": limit - peak if _number(peak) and _number(limit) else None,
            "measured_headroom_mb_min": min(samples) if samples else None,
        },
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
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--watermark", type=Path, action="append", default=[])
    parser.add_argument("--harness", type=Path)
    args = parser.parse_args(argv)

    def reject(token: str) -> None:
        raise ValueError(f"non-finite JSON constant {token}")

    def load(path: Path | None) -> Any:
        return json.loads(path.read_text(encoding="utf-8"), parse_constant=reject) if path else None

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
            receipt=load(args.receipt),
            plan=load(args.plan),
            watermarks=[load(path) for path in args.watermark],
            harness=load(args.harness),
        )
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        report = {"verdict": "undeterminable", "missing": [f"read failed: {type(exc).__name__}: {exc}"]}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 1 if report["verdict"] == "fail" else 2


if __name__ == "__main__":
    raise SystemExit(main())
