#!/usr/bin/env python3
"""Job-summary and pass/fail gate for the Dev Taiwan Market Daily Refresh run.

Three refresh steps (TAIFEX, FinMind broker, FinMind fundamentals) use
continue-on-error so later steps and the steady restore still run. That also
hides their failures. This script runs last, reads every step outcome plus every
outcome file the run uploads, writes one table to the job summary and exits 1
when anything failed or is unknown. Summary evaluation reads only local files; refresh lease admission
(`--acquire-refresh-lease`, with `--acquire-broker-lease` retained for
dedicated broker callers) reads this repository's `nonprod-deploy.yml` run
state and delegates zero-wait acquire to the pinned lease CLI for both
dedicated broker windows and non-broker refresh slots. No SSH, no hosted VM
change, no persistent writer.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

# Step outcomes that are not failures. "skipped" covers schedule-gated steps.
OK_STEP_OUTCOMES = frozenset({"success", "skipped"})

# Connector outcome statuses that are not failures. Written by
# scripts/deploy_nonprod_vm.sh write_bounded_refresh_outcome():
#   completed         - "completed"/"refreshed" after a verified readback
#   noop              - preflight says already fresh (check_taiwan_refresh_preflight)
#   skipped           - preflight skip (weekend/holiday/session_not_closed), no active
#                       symbols, or FinMind missing_credential (also written by the
#                       workflow's own missing_credential branches)
#   not_yet_published - provider has not yet published the session (readback path)
OK_CONNECTOR_STATUSES = frozenset({"completed", "noop", "skipped", "not_yet_published"})

# Deliberately NOT ok: "not_run" is written by scripts/deploy_nonprod_vm.sh for a profile that was
# not started because a Taiwan trading day was about to open (00:55Z): the steady posture was restored
# first and the run ends failed through this summary.

# steady_restore_check status written by execute_steady_posture_check(); the workflow
# step itself exits 1 on anything but healthy, so "restored" stays failing here.
OK_STEADY_STATUSES = frozenset({"healthy"})

# step id -> (label, outcome files the step writes, relative to the outcomes dir)
STEP_PROFILES: dict[str, tuple[str, list[tuple[str, str]]]] = {
    "taifex_refresh": ("Execute bounded TAIFEX contract refresh", [("tw-taifex-futures-options-chip", "taifex-ssf-refresh-outcome.json")]),
    "finmind_refresh": ("Execute bounded FinMind broker branch refresh", [("tw-finmind-broker-daily-report", "finmind-broker-refresh-outcome.json")]),
    "refresh": ("Execute bounded Taiwan market refresh", [("tw-twse-tpex-official-market", "tw-refresh-outcome.json")]),
    "chip_refresh": ("Execute bounded Taiwan chip refresh", [
        (c, f"{c}-refresh-outcome.json") for c in (
            "tw-official-twse-margin-balances", "tw-official-tpex-margin-balances",
            "tw-official-tpex-institutional-flow",
            "tw-official-twse-industry-classification", "tw-official-tpex-industry-classification",
            "tw-taifex-institutional-positions",
            "tw-taifex-put-call", "tw-taifex-tx-daily")]),
    "finmind_fundamentals_refresh": ("Execute bounded FinMind fundamentals refresh", [
        (c, f"{c}-refresh-outcome.json") for c in (
            "tw-finmind-monthly-revenue", "tw-finmind-quarterly-statements", "tw-finmind-valuation")]),
}


# Hosts each profile needs (egress allowlist) and the profiles each schedule runs. The one bounded runtime of
# a run allows exactly the union of the hosts of the profiles of that run, and carries the FinMind token
# only when a FinMind profile is in it. Keep in step with dev-tw-market-refresh.yml (tests compare them).
TAIFEX_HOSTS = "openapi.taifex.com.tw,www.taifex.com.tw"
OFFICIAL_HOSTS = "openapi.twse.com.tw,www.tpex.org.tw"
FINMIND_BROKER_HOSTS = "api.finmindtrade.com,storage.googleapis.com"
FINMIND_HOSTS = "api.finmindtrade.com"
PROFILE_HOSTS: dict[str, str] = {
    "tw-taifex-futures-options-chip": TAIFEX_HOSTS,
    "tw-finmind-broker-daily-report": FINMIND_BROKER_HOSTS,
    "tw-twse-tpex-official-market": OFFICIAL_HOSTS,
    "tw-official-twse-margin-balances": OFFICIAL_HOSTS,
    "tw-official-tpex-margin-balances": OFFICIAL_HOSTS,
    "tw-official-tpex-institutional-flow": OFFICIAL_HOSTS,
    "tw-official-twse-industry-classification": OFFICIAL_HOSTS,
    "tw-official-tpex-industry-classification": OFFICIAL_HOSTS,
    "tw-taifex-institutional-positions": TAIFEX_HOSTS,
    "tw-taifex-put-call": TAIFEX_HOSTS,
    "tw-taifex-tx-daily": TAIFEX_HOSTS,
    "tw-finmind-monthly-revenue": FINMIND_HOSTS,
    "tw-finmind-quarterly-statements": FINMIND_HOSTS,
    "tw-finmind-valuation": FINMIND_HOSTS,
}
MORNING_SCHEDULES = frozenset({"0 7 * * 1-5", "0 8 * * 1-5"})
AFTERNOON_SCHEDULES = frozenset({"30 10 * * 1-5", "30 12 * * 1-5"})
BROKER_WINDOW_SLOT = "broker_window"
BROKER_RESUME_SCHEDULES = frozenset({BROKER_WINDOW_SLOT})
FINMIND_PROFILES = frozenset(c for c in PROFILE_HOSTS if c.startswith("tw-finmind-"))
DEFAULT_RUN_MAX_RECORDS = 500
# Dedicated broker pre-lease admission reserves profile + restore + orchestration + lease TTL headroom.
DEDICATED_BROKER_LEASE_BUDGET_SECONDS = 3900
# Dedicated broker wait ceiling when a dev deploy or another holder blocks admission:
# 3600s wait + 3900s admission + 120s preflight = 7620s (< 12600s / 210m job timeout) and keeps the
# 11:30Z slot clear of the 13:30Z slot while still clamping strictly inside the 23:25Z quiet cutoff.
DEDICATED_BROKER_LEASE_MAX_WAIT_SECONDS = 3600
DEDICATED_BROKER_LEASE_MIN_POLL_SECONDS = 60
DEDICATED_BROKER_LEASE_POLL_SECONDS = 60
# Non-broker slots (ordinary workflow_dispatch and morning/afternoon crons) share one bounded
# contention wait budget: 1800s wait fits inside the 210m job timeout with 30m restore/overhead headroom
# and matches nonprod-deploy acceptance wait, while polling at >= 60s bounds GITHUB_TOKEN (<= 31 reads/run) and lease CLI calls.
NON_BROKER_LEASE_MAX_WAIT_SECONDS = 1800
NON_BROKER_LEASE_MIN_POLL_SECONDS = 60
NON_BROKER_LEASE_POLL_SECONDS = 60
DEFAULT_LEASE_POLL_SECONDS = 5
DEV_DEPLOY_WORKFLOW_FILE = "nonprod-deploy.yml"
ACTIVE_DEPLOY_RUN_STATUSES = frozenset({"queued", "waiting", "in_progress", "requested", "pending"})
TERMINAL_DEPLOY_RUN_STATUSES = frozenset({"completed"})
_DEPLOY_STATUS_PRIORITY: dict[str, int] = {
    "in_progress": 0,
    "waiting": 1,
    "queued": 2,
    "requested": 3,
    "pending": 4,
}
DEFAULT_GITHUB_API_URL = "https://api.github.com"
DEFAULT_GITHUB_SERVER_URL = "https://github.com"
DEPLOY_RUN_READ_TIMEOUT_SECONDS = 30
QUIET_WINDOW_START_MINUTE_UTC = 23 * 60 + 25
# Post-lease dedicated broker step re-check preserves the 600s restore margin; per-request loop checks reserve + 600s.
DEDICATED_BROKER_STEP_WINDOW_BUDGET_SECONDS = 600
# Manual workflow_dispatch short broker leg reserves its 15-minute step (900s) plus 10-minute restore (600s).
MANUAL_BROKER_WINDOW_BUDGET_SECONDS = 900 + 600
BROKER_WINDOW_CLOSED_REASON = "broker window closed: quiet or market window"
_LEASE_BUSY_RE = re.compile(r"dev environment is leased by\s+(\S+)\s+\(([^)]+)\)\s+until\s+(\S+)")


def _current_utc_time(now: datetime | None = None) -> datetime:
    if now is not None:
        return now.astimezone(timezone.utc)
    return datetime.now(timezone.utc)


def _broker_collection_window_open(stamp: datetime, budget_seconds: float) -> bool:
    repo_root = str(Path(__file__).resolve().parents[1])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from services.source_ingestion.finmind_broker_backfill import broker_collection_window_open

    return broker_collection_window_open(stamp, budget_seconds)


def broker_window_open_for_schedule(
    schedule: str,
    *,
    now: datetime | None = None,
    phase: str = "step",
) -> bool:
    """Return whether the broker leg for ``schedule`` is eligible in the current collection window.

    ``phase="lease"`` applies the full 3900s pre-lease admission budget for the dedicated broker slot.
    ``phase="step"`` applies the post-lease restore margin for the dedicated broker slot and the 1500s
    short-step+restore budget for ordinary workflow_dispatch (empty slot). Non-broker schedules
    never run the broker leg.
    """
    schedule = (schedule or "").strip()
    if schedule in BROKER_RESUME_SCHEDULES:
        budget = (
            DEDICATED_BROKER_LEASE_BUDGET_SECONDS
            if phase == "lease"
            else DEDICATED_BROKER_STEP_WINDOW_BUDGET_SECONDS
        )
    elif schedule == "":
        budget = MANUAL_BROKER_WINDOW_BUDGET_SECONDS
    else:
        return False
    return _broker_collection_window_open(_current_utc_time(now), budget)


def broker_lease_wait_seconds(
    schedule: str,
    *,
    now: datetime | None = None,
    max_wait_seconds: int | None = None,
    poll_seconds: int | None = None,
) -> tuple[int, int] | None:
    """Return ``(wait_seconds, poll_seconds)`` for lease acquisition, or ``None`` if refused.

    Non-broker slots share one bounded contention wait budget (default ``wait_seconds=1800``,
    ``poll_seconds=60``). Dedicated broker windows enforce the existing 3900s pre-lease admission
    budget and wait only while the full window plus restore can still finish before the 23:25Z
    quiet cutoff at a fixed poll interval of at least 60 s (reserving one poll interval before
    the 22:20:00Z cutoff).
    """
    slot = (schedule or "").strip()
    if slot not in BROKER_RESUME_SCHEDULES:
        requested_wait = NON_BROKER_LEASE_MAX_WAIT_SECONDS if max_wait_seconds is None else int(max_wait_seconds)
        requested_poll = NON_BROKER_LEASE_POLL_SECONDS if poll_seconds is None else int(poll_seconds)
        safe_poll = max(NON_BROKER_LEASE_MIN_POLL_SECONDS, requested_poll)
        safe_wait = max(0, min(NON_BROKER_LEASE_MAX_WAIT_SECONDS, requested_wait))
        return safe_wait, safe_poll
    requested_wait = DEDICATED_BROKER_LEASE_MAX_WAIT_SECONDS if max_wait_seconds is None else int(max_wait_seconds)
    requested_poll = DEDICATED_BROKER_LEASE_POLL_SECONDS if poll_seconds is None else int(poll_seconds)
    stamp = _current_utc_time(now)
    if not _broker_collection_window_open(stamp, DEDICATED_BROKER_LEASE_BUDGET_SECONDS):
        return None
    quiet_start = stamp.replace(
        hour=QUIET_WINDOW_START_MINUTE_UTC // 60,
        minute=QUIET_WINDOW_START_MINUTE_UTC % 60,
        second=0,
        microsecond=0,
    )
    cutoff_exclusive = quiet_start - timedelta(seconds=DEDICATED_BROKER_LEASE_BUDGET_SECONDS)
    # Subtract 1s so stamp + remaining stays strictly before 22:20:00Z (<= 22:19:59Z).
    remaining = math.floor((cutoff_exclusive - stamp).total_seconds()) - 1
    safe_poll = max(DEDICATED_BROKER_LEASE_MIN_POLL_SECONDS, requested_poll)
    capped_requested = min(DEDICATED_BROKER_LEASE_MAX_WAIT_SECONDS, requested_wait)
    safe_wait = max(0, min(capped_requested, remaining - safe_poll))
    while safe_wait > 0 and not _broker_collection_window_open(
        stamp + timedelta(seconds=safe_wait + safe_poll),
        DEDICATED_BROKER_LEASE_BUDGET_SECONDS,
    ):
        safe_wait -= 1
    return safe_wait, safe_poll


class DeployRunReadError(RuntimeError):
    """Raised when the dev deploy workflow run state cannot be reliably read."""


def parse_active_dev_deploy_run(
    payload: object,
    *,
    repository: str,
    server_url: str = DEFAULT_GITHUB_SERVER_URL,
) -> dict[str, str] | None:
    """Return the primary active dev deploy workflow run, or ``None`` if all runs are completed."""
    if not isinstance(payload, dict):
        raise DeployRunReadError("malformed deploy run-state reply: expected JSON object")
    runs = payload.get("workflow_runs")
    if not isinstance(runs, list):
        raise DeployRunReadError("malformed deploy run-state reply: missing workflow_runs list")
    active: list[dict[str, str]] = []
    for entry in runs:
        if not isinstance(entry, dict):
            raise DeployRunReadError("malformed deploy run-state reply: workflow run entry is not an object")
        raw_status = entry.get("status")
        if not isinstance(raw_status, str) or not raw_status.strip():
            raise DeployRunReadError("malformed deploy run-state reply: workflow run missing status")
        status = raw_status.strip().lower()
        if status in ACTIVE_DEPLOY_RUN_STATUSES:
            run_id = str(entry.get("id") or "").strip()
            html_url = str(entry.get("html_url") or "").strip()
            if not html_url and run_id:
                html_url = f"{server_url.rstrip('/')}/{repository}/actions/runs/{run_id}"
            if not html_url:
                raise DeployRunReadError("malformed deploy run-state reply: active run missing html_url and id")
            active.append({"id": run_id, "status": status, "html_url": html_url})
        elif status not in TERMINAL_DEPLOY_RUN_STATUSES:
            raise DeployRunReadError(f"malformed deploy run-state reply: unrecognized status {status!r}")
    if not active:
        return None
    return min(active, key=lambda item: _DEPLOY_STATUS_PRIORITY.get(item["status"], 99))


def fetch_active_dev_deploy_run(
    *,
    repository: str,
    workflow_file: str = DEV_DEPLOY_WORKFLOW_FILE,
    token: str,
    api_url: str = DEFAULT_GITHUB_API_URL,
    server_url: str = DEFAULT_GITHUB_SERVER_URL,
    timeout_seconds: float = DEPLOY_RUN_READ_TIMEOUT_SECONDS,
    opener: Callable[..., Any] | None = None,
) -> dict[str, str] | None:
    """Read this repository's ``nonprod-deploy.yml`` runs once via GitHub Actions REST API."""
    repo = (repository or "").strip()
    wf = (workflow_file or "").strip()
    auth_token = (token or "").strip()
    if not repo or "/" not in repo:
        raise DeployRunReadError(f"invalid deploy repository {repo!r}")
    if not wf:
        raise DeployRunReadError("missing deploy workflow filename")
    if not auth_token:
        raise DeployRunReadError("missing GITHUB_TOKEN for deploy run-state read")
    url = f"{api_url.rstrip('/')}/repos/{repo}/actions/workflows/{urllib.parse.quote(wf, safe='')}/runs?per_page=100"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {auth_token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "pantheon-tw-refresh-broker-window-gate",
        },
        method="GET",
    )
    do_open = opener or urllib.request.urlopen
    try:
        with do_open(req, timeout=timeout_seconds) as resp:
            status_code = getattr(resp, "status", None) or resp.getcode()
            raw_body = resp.read()
    except urllib.error.HTTPError as exc:
        body_text = ""
        try:
            body_text = exc.read(512).decode("utf-8", errors="replace").strip()
        except Exception:
            body_text = ""
        headers = exc.headers or {}
        remaining = str(headers.get("X-RateLimit-Remaining", "")).strip()
        retry_after = str(headers.get("Retry-After", "")).strip()
        is_rate_limit = exc.code == 429 or (
            exc.code == 403 and (remaining == "0" or "rate limit" in body_text.lower())
        )
        if is_rate_limit:
            extra = f" retry-after={retry_after}s" if retry_after else ""
            raise DeployRunReadError(f"HTTP {exc.code} rate limit reading {wf} runs{extra}") from exc
        detail = ""
        if body_text:
            try:
                msg = json.loads(body_text).get("message")
                if isinstance(msg, str) and msg.strip():
                    detail = f": {msg.strip()[:120]}"
            except Exception:
                detail = f": {' '.join(body_text.split())[:120]}"
        raise DeployRunReadError(f"HTTP {exc.code} reading {wf} runs{detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise DeployRunReadError(f"network error reading {wf} runs: {exc}") from exc
    if status_code != 200:
        raise DeployRunReadError(f"unexpected HTTP {status_code} reading {wf} runs")
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DeployRunReadError(f"malformed JSON reading {wf} runs") from exc
    return parse_active_dev_deploy_run(parsed, repository=repo, server_url=server_url)


def format_deploy_blocked_summary(
    run: dict[str, str],
    *,
    wait_seconds: int = 0,
    schedule: str = BROKER_WINDOW_SLOT,
) -> str:
    """Format a concise step-summary line naming the blocking dev deploy run on exit 75."""
    run_url = str(run.get("html_url") or run.get("id") or "unknown").strip()
    run_status = str(run.get("status") or "active").strip()
    if (schedule or "").strip() in BROKER_RESUME_SCHEDULES:
        return (
            f"Broker collection lease not acquired (exit 75, waited up to {int(wait_seconds)}s): "
            f"blocked by active dev deploy run {run_url} ({run_status}); "
            "next window resumes from durable cursor."
        )
    return (
        f"Shared dev environment lease not acquired (exit 75, waited up to {int(wait_seconds)}s): "
        f"blocked by active dev deploy run {run_url} ({run_status}); "
        "no data written, source freshness unverified, next scheduled/dispatched slot will retry."
    )


def format_deploy_read_failure_summary(
    error_detail: str,
    *,
    schedule: str = BROKER_WINDOW_SLOT,
) -> str:
    """Format a concise step-summary line naming a deploy run-state read failure on exit 75."""
    detail = " ".join(str(error_detail or "deploy run-state read failed").split())[:240]
    if (schedule or "").strip() in BROKER_RESUME_SCHEDULES:
        return (
            f"Broker collection lease not acquired (exit 75): "
            f"deploy run-state read failed ({detail}); "
            "next window resumes from durable cursor."
        )
    return (
        f"Shared dev environment lease not acquired (exit 75): "
        f"deploy run-state read failed ({detail}); "
        "no data written, source freshness unverified, next scheduled/dispatched slot will retry."
    )


def acquire_refresh_lease(
    *,
    schedule: str,
    lease_cli: Path,
    lease_repository: str,
    lease_branch: str,
    lease_path: str,
    lease_resource: str,
    lease_mode: str,
    lease_owner: str,
    lease_ttl_seconds: int,
    lease_state_file: Path,
    lease_run_url: str,
    deploy_repository: str,
    deploy_workflow: str = DEV_DEPLOY_WORKFLOW_FILE,
    github_token: str = "",
    github_api_url: str = DEFAULT_GITHUB_API_URL,
    github_server_url: str = DEFAULT_GITHUB_SERVER_URL,
    max_wait_seconds: int | None = None,
    poll_seconds: int | None = None,
    now_fn: Callable[[], datetime] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    check_deploy_fn: Callable[[], dict[str, str] | None] | None = None,
    acquire_cli_fn: Callable[[list[str]], tuple[int, str]] | None = None,
) -> tuple[int, str]:
    """Poll deploy run state and try zero-wait pinned lease acquire inside the slot wait budget.

    Never acquires while any ``nonprod-deploy.yml`` run is queued/waiting/in_progress, fails
    closed with exit 75 if deploy run state cannot be read, and polls at one fixed interval
    of at least 60 s inside the wait budget from ``broker_lease_wait_seconds``.
    """
    slot = (schedule or "").strip()
    dedicated = slot in BROKER_RESUME_SCHEDULES
    get_now = now_fn or _current_utc_time
    get_mono = monotonic_fn or time.monotonic
    do_sleep = sleep_fn or time.sleep

    wait_plan = broker_lease_wait_seconds(
        slot,
        now=get_now(),
        max_wait_seconds=max_wait_seconds,
        poll_seconds=poll_seconds,
    )
    if wait_plan is None:
        return 75, "Broker collection lease not acquired: quiet or market window"
    wait_seconds, effective_poll = wait_plan

    cli_cmd = [
        sys.executable,
        str(lease_cli),
        "acquire",
        "--repository", lease_repository,
        "--branch", lease_branch,
        "--path", lease_path,
        "--resource", lease_resource,
        "--mode", lease_mode,
        "--owner", lease_owner,
        "--ttl-seconds", str(int(lease_ttl_seconds)),
        "--wait-seconds", "0",
        "--poll-seconds", str(DEFAULT_LEASE_POLL_SECONDS),
        "--state-file", str(lease_state_file),
        "--run-url", lease_run_url,
    ]

    if check_deploy_fn is None:
        def check_deploy() -> dict[str, str] | None:
            return fetch_active_dev_deploy_run(
                repository=deploy_repository,
                workflow_file=deploy_workflow,
                token=github_token,
                api_url=github_api_url,
                server_url=github_server_url,
            )
    else:
        check_deploy = check_deploy_fn

    if acquire_cli_fn is None:
        def run_acquire(cmd: list[str]) -> tuple[int, str]:
            child_env = dict(os.environ)
            child_env.pop("GITHUB_TOKEN", None)
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False, env=child_env)
            if proc.stdout:
                sys.stdout.write(proc.stdout)
            if proc.stderr:
                sys.stderr.write(proc.stderr)
            return proc.returncode, proc.stderr
    else:
        run_acquire = acquire_cli_fn

    start_mono = float(get_mono())
    deadline_mono = start_mono + float(wait_seconds)
    last_blocker_kind = ""
    last_deploy_run: dict[str, str] | None = None
    last_lease_stderr = ""
    wait_budget_exceeded = False

    while True:
        if dedicated and not _broker_collection_window_open(get_now(), DEDICATED_BROKER_LEASE_BUDGET_SECONDS):
            break
        if wait_seconds > 0 and float(get_mono()) > deadline_mono:
            wait_budget_exceeded = True
            break
        try:
            active_deploy = check_deploy()
        except DeployRunReadError as exc:
            return 75, format_deploy_read_failure_summary(str(exc), schedule=slot)
        if active_deploy is not None:
            last_blocker_kind = "deploy_run"
            last_deploy_run = active_deploy
            elapsed = max(0, int(float(get_mono()) - start_mono))
            prefix = "Broker lease waiting" if dedicated else "Taiwan refresh lease waiting"
            print(
                f"{prefix}: active dev deploy run {active_deploy['html_url']} "
                f"({active_deploy['status']}) (elapsed {elapsed}s/{wait_seconds}s)",
                file=sys.stderr,
            )
        else:
            if dedicated and not _broker_collection_window_open(get_now(), DEDICATED_BROKER_LEASE_BUDGET_SECONDS):
                break
            if wait_seconds > 0 and float(get_mono()) > deadline_mono:
                wait_budget_exceeded = True
                break
            rc, stderr_text = run_acquire(cli_cmd)
            if rc == 0:
                return 0, ""
            if rc != 75:
                return rc, ""
            last_blocker_kind = "lease_busy"
            last_lease_stderr = stderr_text
        now_mono = float(get_mono())
        if wait_seconds <= 0 or (now_mono + float(effective_poll)) > deadline_mono:
            break
        if dedicated and not _broker_collection_window_open(
            get_now() + timedelta(seconds=effective_poll),
            DEDICATED_BROKER_LEASE_BUDGET_SECONDS,
        ):
            break
        do_sleep(float(effective_poll))

    if last_blocker_kind == "deploy_run" and last_deploy_run is not None:
        return 75, format_deploy_blocked_summary(last_deploy_run, wait_seconds=wait_seconds, schedule=slot)
    if last_blocker_kind == "lease_busy":
        return 75, format_lease_busy_summary(
            last_lease_stderr,
            schedule=slot,
            wait_seconds=wait_seconds,
        )
    if wait_budget_exceeded:
        return 75, format_lease_busy_summary(
            "wait budget exceeded before lease acquire",
            schedule=slot,
            wait_seconds=wait_seconds,
        )
    if dedicated:
        return 75, "Broker collection lease not acquired: quiet or market window"
    return 75, format_lease_busy_summary("", schedule=slot, wait_seconds=wait_seconds)


def acquire_dedicated_broker_lease(
    *,
    schedule: str,
    lease_cli: Path,
    lease_repository: str,
    lease_branch: str,
    lease_path: str,
    lease_resource: str,
    lease_mode: str,
    lease_owner: str,
    lease_ttl_seconds: int,
    lease_state_file: Path,
    lease_run_url: str,
    deploy_repository: str,
    deploy_workflow: str = DEV_DEPLOY_WORKFLOW_FILE,
    github_token: str = "",
    github_api_url: str = DEFAULT_GITHUB_API_URL,
    github_server_url: str = DEFAULT_GITHUB_SERVER_URL,
    max_wait_seconds: int = DEDICATED_BROKER_LEASE_MAX_WAIT_SECONDS,
    poll_seconds: int = DEDICATED_BROKER_LEASE_POLL_SECONDS,
    now_fn: Callable[[], datetime] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    check_deploy_fn: Callable[[], dict[str, str] | None] | None = None,
    acquire_cli_fn: Callable[[list[str]], tuple[int, str]] | None = None,
) -> tuple[int, str]:
    """Dedicated broker-window wrapper around ``acquire_refresh_lease``."""
    slot = (schedule or "").strip()
    if slot not in BROKER_RESUME_SCHEDULES:
        raise ValueError(f"acquire_dedicated_broker_lease requires dedicated slot, got {slot!r}")
    return acquire_refresh_lease(
        schedule=slot,
        lease_cli=lease_cli,
        lease_repository=lease_repository,
        lease_branch=lease_branch,
        lease_path=lease_path,
        lease_resource=lease_resource,
        lease_mode=lease_mode,
        lease_owner=lease_owner,
        lease_ttl_seconds=lease_ttl_seconds,
        lease_state_file=lease_state_file,
        lease_run_url=lease_run_url,
        deploy_repository=deploy_repository,
        deploy_workflow=deploy_workflow,
        github_token=github_token,
        github_api_url=github_api_url,
        github_server_url=github_server_url,
        max_wait_seconds=max_wait_seconds,
        poll_seconds=poll_seconds,
        now_fn=now_fn,
        monotonic_fn=monotonic_fn,
        sleep_fn=sleep_fn,
        check_deploy_fn=check_deploy_fn,
        acquire_cli_fn=acquire_cli_fn,
    )


def format_lease_busy_summary(
    stderr_text: str,
    *,
    schedule: str = "",
    wait_seconds: int = 0,
) -> str:
    """Format a concise step-summary line naming the active lease holder on exit 75."""
    slot = (schedule or "").strip()
    dedicated = slot in BROKER_RESUME_SCHEDULES
    match = _LEASE_BUSY_RE.search(stderr_text or "")
    if match:
        holder, mode, expires_at = match.group(1), match.group(2).strip(), match.group(3)
        if dedicated:
            return (
                f"Broker collection lease not acquired (exit 75, waited up to {int(wait_seconds)}s): "
                f"held by {holder} ({mode}) until {expires_at}; next window resumes from durable cursor."
            )
        return (
            f"Shared dev environment lease not acquired (exit 75, waited up to {int(wait_seconds)}s): "
            f"held by {holder} ({mode}) until {expires_at}; "
            "no data written, source freshness unverified, next scheduled/dispatched slot will retry."
        )
    lines = [line.strip() for line in (stderr_text or "").splitlines() if line.strip()]
    detail = (lines[-1] if lines else "environment lease busy").replace("\r", " ")[:240]
    if dedicated:
        return (
            f"Broker collection lease not acquired (exit 75, waited up to {int(wait_seconds)}s): "
            f"{detail}; next window resumes from durable cursor."
        )
    return (
        f"Shared dev environment lease not acquired (exit 75, waited up to {int(wait_seconds)}s): "
        f"{detail}; no data written, source freshness unverified, next scheduled/dispatched slot will retry."
    )


def _profile_max_records(connector: str) -> int:
    """Per-job record budget of a profile, read from the connector definitions (never a constant here)."""
    repo_root = str(Path(__file__).resolve().parents[1])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from services.source_ingestion.connector_definitions import TW_CHIP_REFRESH_PROFILES

    profile = TW_CHIP_REFRESH_PROFILES.get(connector) or {}
    return int(profile.get("max_records", DEFAULT_RUN_MAX_RECORDS))


def plan_run(
    schedule: str,
    finmind_token_present: bool,
    *,
    now: datetime | None = None,
) -> dict[str, object]:
    """Profiles, egress union and FinMind token flag of one run of the given cron schedule.

    Morning crons skip the FinMind steps, afternoon crons run fundamentals only, dedicated broker
    crons run only the broker profile, and a manual dispatch (empty schedule) runs all eligible
    profiles while suppressing the broker profile outside its allowed collection window. FinMind
    profiles without the secret are skipped by their steps (missing_credential) and so do not count.
    """
    schedule = (schedule or "").strip()
    broker_window_open = broker_window_open_for_schedule(schedule, now=now, phase="step")
    profiles = [
        c for c in PROFILE_HOSTS
        if not (schedule in BROKER_RESUME_SCHEDULES and c != "tw-finmind-broker-daily-report")
        and not (schedule in MORNING_SCHEDULES and c in FINMIND_PROFILES)
        and not (schedule in AFTERNOON_SCHEDULES and (c not in FINMIND_PROFILES or c == "tw-finmind-broker-daily-report"))
        and not (c == "tw-finmind-broker-daily-report" and not broker_window_open)
        and not (c in FINMIND_PROFILES and not finmind_token_present)
    ]
    hosts: list[str] = []
    for connector in profiles:
        for host in PROFILE_HOSTS[connector].split(","):
            if host not in hosts:
                hosts.append(host)
    # Preserve the existing afternoon allowlist contract; only API requests are made by fundamentals.
    if schedule in AFTERNOON_SCHEDULES and finmind_token_present and "storage.googleapis.com" not in hosts:
        hosts.append("storage.googleapis.com")
    return {
        "profiles": profiles,
        "hosts": ",".join(hosts),
        "finmind": any(c in FINMIND_PROFILES for c in profiles),
        "broker_window_open": broker_window_open,
        "max_records": max([DEFAULT_RUN_MAX_RECORDS] + [_profile_max_records(c) for c in profiles]),
    }


def _read_json(path: Path) -> dict | None:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


# SOURCE-BROKER-WHOLE-MARKET-DAILY-20261127: the whole-market broker run receipt. Only a complete session
# passes as fresh. Per-symbol collection stays visible as progress until its deadline; overdue
# partial/refused sessions fail. Legacy bulk refusals retain their failing semantics.
OK_WHOLE_MARKET_STATUSES = frozenset({"complete", "already_complete"})


def _whole_market_row(wm: dict, *, now: datetime | None = None) -> tuple[str, str, bool]:
    status = str(wm.get("status") or "unknown").strip().lower()
    parts = [f"trade_date={wm.get('trade_date')}", f"symbols={wm.get('stored_symbol_count')}",
             f"rows={wm.get('rows')}", f"requests={wm.get('requests_made')}",
             f"bytes_gz={wm.get('bytes_compressed')}"]
    cov = wm.get("coverage") if isinstance(wm.get("coverage"), dict) else {}
    if cov:
        parts.append(f"missing={cov.get('missing_count')}/{cov.get('expected_symbols')}")
    if wm.get("collection_mode") == "per_symbol":
        parts.append(f"progress={wm.get('symbols_done')}/{wm.get('symbols_total')}")
        parts.append(f"due={wm.get('completion_due_at')}")
        if wm.get("transient_failures"):
            parts.append(f"transient_failures={wm.get('transient_failures')}")
        if wm.get("symbols_pending") is not None:
            parts.append(f"pending={wm.get('symbols_pending')}")
    if wm.get("fallback_required"):
        parts.append("per-symbol fallback")
    if wm.get("reason"):
        parts.append(str(wm["reason"]))
    ok = status in OK_WHOLE_MARKET_STATUSES
    if wm.get("collection_mode") == "per_symbol" and status in {"partial", "provider_refused", "credential_unavailable"}:
        try:
            due = datetime.fromisoformat(str(wm["completion_due_at"]).replace("Z", "+00:00"))
            ok = due.tzinfo is not None and _current_utc_time(now) < due
        except (KeyError, ValueError, TypeError):
            ok = False
    return status, "; ".join(parts), ok


BROKER_PREFLIGHT_PROOF_FILENAME = "broker-preflight-proof.json"


def _verified_broker_preflight_proof(proof: object) -> tuple[bool, str]:
    """Validate an explicit read-only ``verify_whole_market_session()`` completion proof."""
    if not isinstance(proof, dict):
        return False, ""
    if proof.get("passed") is not True:
        return False, ""
    if str(proof.get("status") or "").strip().lower() != "pass":
        return False, ""
    if proof.get("read_only") is not True:
        return False, ""
    trade_date_raw = str(proof.get("trade_date") or "").strip()
    try:
        date.fromisoformat(trade_date_raw)
    except ValueError:
        return False, ""
    if str(proof.get("collection_mode") or "").strip() != "per_symbol":
        return False, ""
    receipt = proof.get("receipt")
    if not isinstance(receipt, dict):
        return False, ""
    if str(receipt.get("status") or "").strip().lower() not in OK_WHOLE_MARKET_STATUSES:
        return False, ""
    if str(receipt.get("collection_mode") or "").strip() != "per_symbol":
        return False, ""
    coverage = proof.get("coverage")
    if not isinstance(coverage, dict):
        return False, ""
    if coverage.get("partition_verified") is not True:
        return False, ""
    expected_symbols = coverage.get("expected_symbols")
    if not (isinstance(expected_symbols, int) and not isinstance(expected_symbols, bool) and expected_symbols > 0):
        return False, ""
    return True, f"broker completion verified read-only for trade_date={trade_date_raw} ({expected_symbols} expected symbols)"


def evaluate(
    step_outcomes: dict[str, str],
    outcomes_dir: Path,
    *,
    step_reasons: dict[str, str] | None = None,
    broker_preflight_proof: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> tuple[list[dict[str, str]], list[str]]:
    """Return (rows, failures). Each row: kind, name, status, reason, ok."""
    rows: list[dict[str, str]] = []
    failures: list[str] = []
    reasons = step_reasons or {}

    def add(kind: str, name: str, status: str, reason: str, ok: bool) -> None:
        rows.append({"kind": kind, "name": name, "status": status, "reason": reason, "ok": "yes" if ok else "no"})
        if not ok:
            failures.append(f"{kind} {name} ({status}{': ' + reason if reason else ''})")

    proof_payload: dict[str, Any] | None
    if broker_preflight_proof is not None:
        proof_payload = broker_preflight_proof
    else:
        default_proof_path = outcomes_dir / BROKER_PREFLIGHT_PROOF_FILENAME
        proof_payload = _read_json(default_proof_path) if default_proof_path.is_file() else None
    proof_ok, proof_summary = _verified_broker_preflight_proof(proof_payload)
    broker_preflight_outcome = (step_outcomes.get("broker_preflight") or "").strip().lower()
    lease_outcome = (step_outcomes.get("lease") or "").strip().lower()
    verified_preflight_skip = (
        "lease" in step_outcomes
        and lease_outcome == "skipped"
        and broker_preflight_outcome == "success"
        and proof_ok
    )

    if "broker_preflight" in step_outcomes:
        bp_ok = broker_preflight_outcome in OK_STEP_OUTCOMES
        bp_reason = (
            proof_summary
            if (broker_preflight_outcome == "success" and proof_ok)
            else (reasons.get("broker_preflight", "") if bp_ok else "step outcome is not success/skipped")
        )
        add("step", "Check broker completion before acquiring lease", broker_preflight_outcome or "unknown", bp_reason, bp_ok)

    if "lease" in step_outcomes:
        lease_reason = reasons.get("lease", "").strip()
        lease_ok = lease_outcome == "success" or verified_preflight_skip
        if verified_preflight_skip:
            lease_reason = f"{lease_reason}; {proof_summary}" if lease_reason else proof_summary
        elif not lease_ok:
            if lease_outcome == "skipped":
                suffix = "broker completion proof missing or invalid; no data written and source freshness unverified"
                lease_reason = (
                    f"{lease_reason}; {suffix}"
                    if lease_reason
                    else "lease skipped without verified broker completion proof; no data written and source freshness unverified"
                )
            elif not lease_reason:
                lease_reason = "lease not acquired; no data written and source freshness unverified"
        add("step", "Acquire shared dev environment lease", lease_outcome or "unknown", lease_reason, lease_ok)

    for step_id, (label, files) in STEP_PROFILES.items():
        outcome = (step_outcomes.get(step_id) or "").strip().lower()
        if step_id not in step_outcomes:
            continue
        ok = outcome in OK_STEP_OUTCOMES
        step_reason = reasons.get(step_id, "") if ok else "step outcome is not success/skipped"
        add("step", label, outcome or "unknown", step_reason, ok)
        if outcome == "skipped":
            continue  # step did not run: its outcome files are not expected or read
        for connector, filename in files:
            path = outcomes_dir / filename
            if not path.is_file():
                add("connector", connector, "missing", f"outcome file {filename} not found", False)
                continue
            data = _read_json(path)
            if data is None:
                add("connector", connector, "unreadable", f"outcome file {filename} is not a JSON object", False)
                continue
            status = str(data.get("status") or "").strip().lower() or "unknown"
            reason = str(data.get("reason") or "")
            wm = data.get("broker_whole_market")
            collecting_ok = (connector == "tw-finmind-broker-daily-report" and status == "collecting"
                             and isinstance(wm, dict) and _whole_market_row(wm, now=now)[2])
            add("connector", connector, status, reason, status in OK_CONNECTOR_STATUSES or collecting_ok)
            if isinstance(wm, dict):
                add("check", "tw_broker_top whole market", *_whole_market_row(wm, now=now))

    steady_outcome = (step_outcomes.get("steady_check") or "").strip().lower()
    if "steady_check" in step_outcomes:
        ok = steady_outcome in OK_STEP_OUTCOMES
        steady_reason = reasons.get("steady_check", "") if ok else "step outcome is not success/skipped"
        add("step", "Verify and restore steady source-ingest posture", steady_outcome or "unknown", steady_reason, ok)
    steady = None
    for filename, key in (("tw-refresh-outcome.json", "steady_restore_check"), ("steady-restore-check.json", None)):
        data = _read_json(outcomes_dir / filename)
        if data is not None:
            steady = data.get(key) if key else data
            if isinstance(steady, dict):
                break
            steady = None
    if steady is None:
        if steady_outcome != "skipped":
            add("check", "steady_restore_check", "missing", "no steady_restore_check status in outcome files", False)
    else:
        status = str(steady.get("status") or "").strip().lower() or "unknown"
        add("check", "steady_restore_check", status, str(steady.get("reason") or ""), status in OK_STEADY_STATUSES)

    profile_outcomes = [
        (step_outcomes.get(step_id) or "").strip().lower()
        for step_id in STEP_PROFILES
        if step_id in step_outcomes
    ]
    if (
        profile_outcomes
        and all(o == "skipped" for o in profile_outcomes)
        and steady_outcome == "skipped"
        and not verified_preflight_skip
    ):
        add(
            "check",
            "refresh_execution",
            "not_run",
            "all refresh steps and steady check were skipped; source freshness unverified",
            False,
        )
    return rows, failures


def render(rows: list[dict[str, str]], failures: list[str]) -> str:
    def cell(text: str) -> str:
        return text.replace("|", "\\|").replace("\n", " ")[:300]

    lines = ["## Taiwan market refresh outcome", "", "| Step / connector | Kind | Status | Reason | OK |", "| --- | --- | --- | --- | --- |"]
    for r in rows:
        lines.append(f"| {cell(r['name'])} | {r['kind']} | {cell(r['status'])} | {cell(r['reason'])} | {r['ok']} |")
    lines.append("")
    lines.append(f"**Result: FAILED** - {len(failures)} failing: " + "; ".join(failures) if failures else "**Result: all statuses passing**")
    return "\n".join(lines) + "\n"


CALENDAR_COVERAGE_NOTICE_DAYS = 45


def calendar_coverage_notice(run_date: date | None = None) -> str | None:
    """Non-failing notice when the governed TWSE calendar ends fewer than 45 days after the run date."""
    try:
        from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_last_date

        last = date.fromisoformat(governed_taiwan_calendar_last_date())
    except Exception:  # the notice must never change the run result
        return None
    today = run_date or datetime.now(timezone.utc).date()
    if (last - today).days >= CALENDAR_COVERAGE_NOTICE_DAYS:
        return None
    return (
        f"::notice::Governed TWSE calendar coverage ends {last.isoformat()}, "
        f"{(last - today).days} days after {today.isoformat()} (< {CALENDAR_COVERAGE_NOTICE_DAYS}): "
        "add the next official year before it ends"
    )


def broker_prelease_python() -> str:
    """Read-only probe runs in the hosted image, without a token or network access.

    Use that image's governed calendar, oldest pending session and verified keyed readback.
    An older image lacking these functions cannot prove completion and must not skip work.
    """
    return """import json, os
from datetime import datetime, timezone
from pathlib import Path
from services.source_ingestion.connectors.finmind_taiwan import latest_published_broker_session
from services.source_ingestion.connectors.taiwan_official import governed_taiwan_calendar_evidence
from services.source_ingestion.finmind_broker_backfill import oldest_pending_broker_session, verify_whole_market_session

def session_day(day):
    evidence = governed_taiwan_calendar_evidence(venue="TWSE", trade_date=day.isoformat())
    return not evidence or day.isoformat() not in (evidence.get("holidays") or {})
root = Path(os.environ.get("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT") or
            str(Path(os.environ.get("SOURCE_INGEST_DATA_DIR") or "/data/source-ingest") / "market_data_store"))
latest = latest_published_broker_session(datetime.now(timezone.utc), is_session_day=session_day).isoformat()
trade_date = oldest_pending_broker_session(root, latest)
proof = verify_whole_market_session(root, trade_date)
print(json.dumps(proof, sort_keys=True))
raise SystemExit(0 if proof["passed"] else 1)
"""


def main(argv: list[str] | None = None, *, run_date: date | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--broker-prelease-python", action="store_true")
    parser.add_argument("--broker-lease-window", metavar="SCHEDULE", default=None)
    parser.add_argument("--print-wait-seconds", action="store_true")
    parser.add_argument("--lease-busy-summary", type=Path, default=None, metavar="STDERR_FILE")
    parser.add_argument("--schedule", default="")
    parser.add_argument("--wait-seconds", type=int, default=None)
    parser.add_argument("--poll-seconds", type=int, default=None)
    parser.add_argument("--acquire-refresh-lease", action="store_true")
    parser.add_argument("--acquire-broker-lease", action="store_true")
    parser.add_argument("--lease-cli", type=Path, default=None)
    parser.add_argument("--lease-repository", default="ajoe734/execute-plans")
    parser.add_argument("--lease-branch", default="environment-coordination")
    parser.add_argument("--lease-path", default=".pantheon/environment-leases/pantheon-dev-environment.json")
    parser.add_argument("--lease-resource", default="pantheon-dev-environment")
    parser.add_argument("--lease-mode", default="deployment")
    parser.add_argument("--lease-owner", default="")
    parser.add_argument("--lease-ttl-seconds", type=int, default=300)
    parser.add_argument("--lease-state-file", type=Path, default=None)
    parser.add_argument("--lease-run-url", default="")
    parser.add_argument("--deploy-repository", default="")
    parser.add_argument("--deploy-workflow", default=DEV_DEPLOY_WORKFLOW_FILE)
    parser.add_argument("--summary-out", type=Path, default=None)
    parser.add_argument("--broker-step-window", metavar="SCHEDULE", default=None)
    parser.add_argument("--plan", metavar="SCHEDULE", default=None, help="print the bounded runtime plan (GITHUB_OUTPUT lines) for this cron schedule and exit")
    parser.add_argument("--finmind-token-present", action="store_true")
    parser.add_argument("--outcomes-dir", type=Path, default=None)
    parser.add_argument("--broker-preflight-proof", type=Path, default=None)
    parser.add_argument("--summary-file", type=Path, default=None, help="job summary file (GITHUB_STEP_SUMMARY)")
    parser.add_argument("--step", action="append", default=[], metavar="ID=OUTCOME")
    parser.add_argument("--step-reason", action="append", default=[], metavar="ID=REASON")
    args = parser.parse_args(argv)
    if args.broker_prelease_python:
        print(broker_prelease_python())
        return 0
    if args.acquire_refresh_lease or args.acquire_broker_lease:
        if args.lease_cli is None or args.lease_state_file is None:
            parser.error("--lease-cli and --lease-state-file are required with --acquire-refresh-lease/--acquire-broker-lease")
        acquire_fn = (
            acquire_dedicated_broker_lease
            if args.acquire_broker_lease and not args.acquire_refresh_lease
            else acquire_refresh_lease
        )
        rc, summary_line = acquire_fn(
            schedule=args.schedule,
            lease_cli=args.lease_cli,
            lease_repository=args.lease_repository,
            lease_branch=args.lease_branch,
            lease_path=args.lease_path,
            lease_resource=args.lease_resource,
            lease_mode=args.lease_mode,
            lease_owner=args.lease_owner,
            lease_ttl_seconds=args.lease_ttl_seconds,
            lease_state_file=args.lease_state_file,
            lease_run_url=args.lease_run_url,
            deploy_repository=args.deploy_repository or os.environ.get("GITHUB_REPOSITORY", ""),
            deploy_workflow=args.deploy_workflow,
            github_token=os.environ.get("GITHUB_TOKEN", ""),
            github_api_url=os.environ.get("GITHUB_API_URL") or DEFAULT_GITHUB_API_URL,
            github_server_url=os.environ.get("GITHUB_SERVER_URL") or DEFAULT_GITHUB_SERVER_URL,
            max_wait_seconds=args.wait_seconds,
            poll_seconds=args.poll_seconds,
        )
        if summary_line:
            if args.summary_out is not None:
                args.summary_out.write_text(summary_line + "\n", encoding="utf-8")
            else:
                print(summary_line)
        return rc
    if args.lease_busy_summary is not None:
        try:
            stderr_text = args.lease_busy_summary.read_text(encoding="utf-8", errors="replace")
        except OSError:
            stderr_text = ""
        print(format_lease_busy_summary(stderr_text, schedule=args.schedule, wait_seconds=args.wait_seconds or 0))
        return 0
    if args.broker_lease_window is not None:
        wait_plan = broker_lease_wait_seconds(args.broker_lease_window)
        if wait_plan is None:
            print("Broker collection lease not acquired: quiet or market window")
            return 75
        if args.print_wait_seconds:
            wait_seconds, poll_seconds = wait_plan
            print(f"wait_seconds={wait_seconds}")
            print(f"poll_seconds={poll_seconds}")
        return 0
    if args.broker_step_window is not None:
        if not broker_window_open_for_schedule(args.broker_step_window, phase="step"):
            print(f"FinMind broker refresh skipped: {BROKER_WINDOW_CLOSED_REASON}")
            return 75
        return 0
    if args.plan is not None:
        plan = plan_run(args.plan, args.finmind_token_present)
        print(f"hosts={plan['hosts']}")
        print(f"finmind={'true' if plan['finmind'] else 'false'}")
        print(f"broker_window_open={'true' if plan['broker_window_open'] else 'false'}")
        print(f"max_records={plan['max_records']}")
        return 0
    if args.outcomes_dir is None:
        parser.error("--outcomes-dir is required")
    step_outcomes: dict[str, str] = {}
    for item in args.step:
        key, _, value = item.partition("=")
        step_outcomes[key] = value
    step_reasons: dict[str, str] = {}
    for item in args.step_reason:
        key, _, value = item.partition("=")
        if key:
            step_reasons[key] = value
    proof_arg: dict[str, Any] | None = None
    if args.broker_preflight_proof is not None:
        proof_arg = _read_json(args.broker_preflight_proof) or {}
    rows, failures = evaluate(
        step_outcomes,
        args.outcomes_dir,
        step_reasons=step_reasons,
        broker_preflight_proof=proof_arg,
    )
    text = render(rows, failures)
    if args.summary_file:
        with args.summary_file.open("a", encoding="utf-8") as fh:
            fh.write(text)
    else:
        sys.stdout.write(text)
    for row in rows:
        if row["kind"] == "connector" and row["status"] == "not_yet_published":
            print(f"::notice::Taiwan refresh {row['name']}: not_yet_published (within provider publication tolerance)")
    coverage_notice = calendar_coverage_notice(run_date)
    if coverage_notice:
        print(coverage_notice)
    if failures:
        print("::error::Taiwan refresh failed: " + "; ".join(failures))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
