#!/usr/bin/env python3
"""Read-only continuity observation of the steady source-ingest across one TW refresh.

Task TW-REFRESH-KEEP-STEADY-SOURCE-INGEST-SERVING-20261225-DEV-2, serving the hosted
acceptance of TW-REFRESH-KEEP-STEADY-SOURCE-INGEST-SERVING-20261225. Two one-shot modes:

``observe`` runs on the dev VM host and ends at its deadline. Start it BEFORE the refresh
run starts and keep its stdout (JSON lines, one per sample)::

    scripts/dev_vm_ssh.sh exec 'python3 - observe --duration-seconds 14400' \\
        < acceptance/tw_refresh_continuity.py > observation.jsonl

It may be interrupted once a sample after the restore has been printed.

``evaluate`` runs anywhere on that output, with the refresh start and the restore
completion taken from the run (first refresh step start, steady check step end)::

    python3 acceptance/tw_refresh_continuity.py evaluate \\
        --refresh-started-at 2026-12-28T07:00:40Z \\
        --restore-completed-at 2026-12-28T07:31:05Z < observation.jsonl

Exit 0 passed, 1 failed, 2 wrong usage. Every sample between the last one completed
before the refresh start and the first one started after the restore must succeed with
the same container ID and StartedAt, with no sample missing. A healthy first and last
sample alone never pass. The run's ``bounded_runtime`` recreate counters do not see a
refused or slow read in the middle, so they do not replace this.

Each sample reads the container ID (printed only as a hash prefix), ``StartedAt`` and
status, and GETs discovery-summary inside that container with a 120 s reader token
minted there (the deploy script's coverage readback does the same). No environment,
credential or response content is printed, and nothing is written.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional, Sequence

INTERVAL_SECONDS = 15
REQUEST_TIMEOUT_SECONDS = 3  # the BFF gives this GET 3 s
DOCKER_TIMEOUT_SECONDS = 3  # each of `docker ps` and `docker inspect`
EXEC_TIMEOUT_SECONDS = 8  # `docker exec` including interpreter start and the GET
# Worst sample: 3 + 3 + 8 = 14 s, inside the interval.
MAX_DURATION_SECONDS = 14400  # the refresh job ceiling is 210 min
MAX_SAMPLES = MAX_DURATION_SECONDS // INTERVAL_SECONDS + 1
# Two sample starts further apart than this mean at least one sample is missing.
MAX_GAP_SECONDS = INTERVAL_SECONDS * 1.5

SECTIONS = ("collected_text_records", "closed_text_records", "llm_calls", "hypothesis_cards", "data_needs")
READ_RESULTS = ("ok", "connection_refused", "timeout", "invalid_response", "observation_error")

# Runs inside the source-ingest container. Prints one JSON object with no content.
CONTAINER_PROBE = r"""
import signal
signal.alarm(7)  # never outlive the host's exec timeout
import json, os, sys, time, urllib.error, urllib.request

def done(result, **extra):
    print(json.dumps(dict(extra, result=result)))
    sys.exit(0)

class Deadline(BaseException):
    pass

def expired(*_):
    raise Deadline()

try:
    from services.runtime_auth_inbound import encode_jwt_hs256
    secret = os.environ.get("PANTHEON_RUNTIME_JWT_SECRET", "").strip()
    tenant = (os.environ.get("SOURCE_INGEST_DEFAULT_TENANT_ID") or os.environ.get("PANTHEON_TENANT_ID") or "").strip()
    if not secret or not tenant:
        done("observation_error")
    now = int(time.time())
    claims = {"sub": "tw-refresh-continuity-readback", "roles": ["source_ingest_reader"], "tenant_id": tenant, "iat": now, "exp": now + 120}
    for claim, name in (("iss", "PANTHEON_RUNTIME_JWT_ISSUER"), ("aud", "PANTHEON_RUNTIME_JWT_AUDIENCE")):
        if os.environ.get(name, "").strip():
            claims[claim] = os.environ[name].strip()
    request = urllib.request.Request(
        "http://127.0.0.1:%s/api/source-ingest/management/discovery-summary" % os.environ.get("PORT", "8097"),
        headers={"Accept": "application/json", "Authorization": "Bearer " + encode_jwt_hs256(claims, secret=secret), "X-Tenant-Id": tenant},
    )
except Exception:
    done("observation_error")

signal.signal(signal.SIGALRM, expired)
signal.setitimer(signal.ITIMER_REAL, float(sys.argv[1]))
try:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=float(sys.argv[1])) as response:
        status, body = response.status, response.read(1 << 20)
except Deadline:
    done("timeout")
except urllib.error.HTTPError as exc:
    done("invalid_response", http_status=exc.code)
except Exception as exc:
    cause = getattr(exc, "reason", exc)
    if isinstance(cause, ConnectionRefusedError):
        done("connection_refused")
    if isinstance(cause, TimeoutError) or "timed out" in str(cause):
        done("timeout")
    done("invalid_response")
signal.setitimer(signal.ITIMER_REAL, 0)

try:
    payload = json.loads(body)
    sections = [payload[key] for key in sys.argv[2].split(",")]
    valid = status == 200 and payload["tenant_id"] == tenant and all("status" in s for s in sections)
    reasons = [s.get("reason") for s in sections if s["status"] != "ok"]
except Exception:
    valid, reasons = False, []
if not valid:
    done("invalid_response", http_status=status)
if "read_time_budget_exceeded" in reasons:
    done("timeout", http_status=status)
done("ok", http_status=status, degraded_sections=len(reasons))
"""

Run = Callable[[Sequence[str], float, Optional[str]], str]


def _run(command: Sequence[str], timeout: float, stdin: Optional[str] = None) -> str:
    return subprocess.run(
        list(command), input=stdin, capture_output=True, text=True, check=True, timeout=timeout
    ).stdout


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _epoch(text: str) -> float:
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp needs a timezone")
    return parsed.timestamp()


def take_sample(run: Run) -> dict[str, Any]:
    """One observation: container identity, then the GET inside that same container."""
    sample: dict[str, Any] = {"container": None, "container_started_at": None, "result": "observation_error"}
    try:
        ids = run(
            ["docker", "ps", "--no-trunc", "--filter", "label=com.docker.compose.project=pantheon",
             "--filter", "label=com.docker.compose.service=source-ingest", "--format", "{{.ID}}"],
            DOCKER_TIMEOUT_SECONDS, None,
        ).split()
        if not ids:
            return dict(sample, result="container_missing")
        if len(ids) > 1:
            return sample
        status, started_at = run(
            ["docker", "inspect", "--format", "{{.State.Status}} {{.State.StartedAt}}", ids[0]],
            DOCKER_TIMEOUT_SECONDS, None,
        ).split()
        sample.update(container=hashlib.sha256(ids[0].encode()).hexdigest()[:12], container_started_at=started_at)
        if status != "running":
            return dict(sample, result="container_missing")
        answer = json.loads(run(
            ["docker", "exec", "-i", "-e", "PYTHONDONTWRITEBYTECODE=1", ids[0], "python3", "-",
             str(REQUEST_TIMEOUT_SECONDS), ",".join(SECTIONS)],
            EXEC_TIMEOUT_SECONDS, CONTAINER_PROBE,
        ))
        if answer["result"] not in READ_RESULTS:
            return sample
        for key in ("result", "http_status", "degraded_sections"):
            if key in answer:
                sample[key] = answer[key]
    except subprocess.TimeoutExpired:
        sample["result"] = "timeout"
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError):
        pass  # the exception text may quote commands or output: keep only the typed result
    return sample


def observe(
    duration: int,
    emit: Callable[[dict[str, Any]], None],
    *,
    run: Run = _run,
    wall: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Sample on a fixed grid until the deadline. A slot that is overrun is skipped, not made up."""
    start = monotonic()
    slot = 0
    while slot * INTERVAL_SECONDS <= duration and slot < MAX_SAMPLES:
        wait = start + slot * INTERVAL_SECONDS - monotonic()
        if wait > 0:
            sleep(wait)
        began = wall()
        sample = take_sample(run)
        emit(dict(sample, at=_iso(began), done_at=_iso(wall())))
        slot = max(slot + 1, math.ceil((monotonic() - start) / INTERVAL_SECONDS))


def parse_samples(lines: Iterable[str]) -> list[dict[str, Any]]:
    """Well-formed sample lines in time order. A lost or cut line shows up as a gap."""
    samples = []
    for line in lines:
        try:
            item = json.loads(line)
            began, ended = _epoch(item["at"]), _epoch(item["done_at"])
            result = str(item["result"])
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        samples.append(dict(item, result=result, began=began, ended=ended))
    return sorted(samples, key=lambda s: s["began"])


def evaluate(samples: list[dict[str, Any]], refresh_started_at: float, restore_completed_at: float) -> dict[str, Any]:
    """Verdict over the span from the last sample before the refresh to the first after the restore."""
    before = [i for i, s in enumerate(samples) if s["ended"] <= refresh_started_at]
    after = [i for i, s in enumerate(samples) if s["began"] >= restore_completed_at]
    first = before[-1] if before else 0
    last = after[0] if after else len(samples) - 1
    span = samples[first:last + 1]

    reasons = []
    if not samples:
        reasons.append("no_samples")
    if not before:
        reasons.append("no_sample_before_refresh_start")
    if not after:
        reasons.append("no_sample_after_restore")

    missing = 0
    for previous, current in zip(span, span[1:]):
        gap = current["began"] - previous["began"]
        if gap > MAX_GAP_SECONDS:
            missing += max(1, round(gap / INTERVAL_SECONDS) - 1)
    if missing:
        reasons.append("missing_samples")

    failures: list[dict[str, str]] = []
    identity: Optional[tuple[str, str]] = None
    successes = 0
    for sample in span:
        kinds = []
        container, started = sample.get("container"), sample.get("container_started_at")
        if container and started:
            if identity and container != identity[0]:
                kinds.append("container_replaced")
            elif identity and started != identity[1]:
                kinds.append("container_restarted")
            identity = (container, started)
        if sample["result"] != "ok":
            kinds.append(sample["result"])
        elif not (container and started):
            kinds.append("observation_error")
        else:
            successes += 1
        failures.extend({"at": sample["at"], "kind": kind} for kind in kinds)
    reasons.extend(sorted({f["kind"] for f in failures}))

    return {
        "status": "failed" if reasons else "passed",
        "reasons": reasons,
        "refresh_started_at": _iso(refresh_started_at),
        "restore_completed_at": _iso(restore_completed_at),
        "window_first_sample_at": span[0]["at"] if span else None,
        "window_last_sample_at": span[-1]["at"] if span else None,
        "interval_seconds": INTERVAL_SECONDS,
        "request_timeout_seconds": REQUEST_TIMEOUT_SECONDS,
        "max_samples": MAX_SAMPLES,
        "observed_samples": len(samples),
        "window_expected_samples": len(span) + missing,
        "window_samples": len(span),
        "window_successful_reads": successes,
        "window_missing_samples": missing,
        "window_degraded_section_samples": sum(1 for s in span if s.get("degraded_sections")),
        "failures": failures,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Steady source-ingest continuity across one TW refresh")
    modes = parser.add_subparsers(dest="mode", required=True)
    watch = modes.add_parser("observe")
    watch.add_argument("--duration-seconds", type=int, default=MAX_DURATION_SECONDS)
    judge = modes.add_parser("evaluate")
    judge.add_argument("--refresh-started-at", required=True, type=_epoch)
    judge.add_argument("--restore-completed-at", required=True, type=_epoch)
    args = parser.parse_args(argv)

    if args.mode == "observe":
        if not 0 < args.duration_seconds <= MAX_DURATION_SECONDS:
            parser.error(f"--duration-seconds must be 1..{MAX_DURATION_SECONDS}")
        try:
            observe(args.duration_seconds, lambda sample: print(json.dumps(sample, sort_keys=True), flush=True))
        except (KeyboardInterrupt, BrokenPipeError):
            return 1
        return 0
    if args.restore_completed_at <= args.refresh_started_at:
        parser.error("--restore-completed-at must be after --refresh-started-at")
    verdict = evaluate(parse_samples(sys.stdin), args.refresh_started_at, args.restore_completed_at)
    print(json.dumps(verdict, sort_keys=True))
    return 0 if verdict["status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
