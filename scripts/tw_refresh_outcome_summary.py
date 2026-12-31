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
import http.client
import json
import math
import os
import re
import subprocess
import sys
import tempfile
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
DEFAULT_DEPLOY_REPOSITORY = "ajoe734/pantheon"
DEFAULT_LEASE_REPOSITORY = "ajoe734/execute-plans"
DEFAULT_TRUSTED_LEASE_REPOSITORIES = frozenset({
    DEFAULT_DEPLOY_REPOSITORY,
    DEFAULT_LEASE_REPOSITORY,
})
DEPLOY_RUN_READ_TIMEOUT_SECONDS = 30
QUIET_WINDOW_START_MINUTE_UTC = 23 * 60 + 25
# Post-lease dedicated broker step re-check preserves the 600s restore margin; per-request loop checks reserve + 600s.
DEDICATED_BROKER_STEP_WINDOW_BUDGET_SECONDS = 600
# Manual workflow_dispatch short broker leg reserves its 15-minute step (900s) plus 10-minute restore (600s).
MANUAL_BROKER_WINDOW_BUDGET_SECONDS = 900 + 600
BROKER_WINDOW_CLOSED_REASON = "broker window closed: quiet or market window"
LEASE_OUTCOME_SCHEMA_VERSION = "tw_refresh_lease_outcome.v1"
LEASE_OUTCOME_KIND = "lease_admission"
LEASE_OUTCOME_MAX_BYTES = 4096
LEASE_NOT_RUN_REASONS = frozenset({
    "lease_blocked_by_active_deploy",
    "lease_busy",
    "lease_wait_budget_exceeded",
    "broker_window_closed",
})
LEASE_FAILED_REASONS = frozenset({
    "deploy_run_state_read_failed",
    "lease_cli_error",
})
LEASE_OUTCOME_REASONS = LEASE_NOT_RUN_REASONS | LEASE_FAILED_REASONS
DEPLOY_READ_ERROR_KINDS = frozenset({
    "invalid_config",
    "missing_token",
    "http_rate_limit",
    "http_status",
    "network_error",
    "malformed_response",
    "read_failed",
})
DEPLOY_READ_DETAIL_CODES = frozenset({
    "malformed_json",
    "missing_workflow_runs",
    "invalid_deploy_identity",
})
VALID_LEASE_MODES = frozenset({"qualification", "deployment"})
KNOWN_LEASE_OWNER_REPOS = frozenset({"pantheon", "execute-plans"})
KNOWN_LEASE_OWNER_RE = re.compile(
    r"^(pantheon|execute-plans):([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+):([1-9]\d{0,19}):([1-9]\d{0,5})"
    r"(?::(rollback|restore|restore-final|verify))?$"
)
_LEASE_REASON_TO_BLOCKER_KIND: dict[str, str] = {
    "lease_blocked_by_active_deploy": "active_deploy",
    "lease_busy": "lease_holder",
    "lease_wait_budget_exceeded": "wait_budget_exceeded",
    "broker_window_closed": "broker_window_closed",
    "deploy_run_state_read_failed": "deploy_run_state_read_error",
    "lease_cli_error": "lease_cli_error",
}
_LEASE_BUSY_RE = re.compile(r"dev environment is leased by\s+(\S+)\s+\(([^)]+)\)\s+until\s+(\S+)")
_LEASE_CAS_OWNER_RE = re.compile(r"dev environment lease CAS remained contended(?:;\s*last owner=(\S+))?")
LEASE_CLI_RATE_LIMIT_EXIT_CODE = 79
_LEASE_ACQUIRE_RATE_LIMIT_RE = re.compile(
    r"^environment lease rate_limited_rollback_pending:\s+"
    r"rate_limited_rollback_pending:\s+"
    r"GitHub API rate limit reset \((?P<reset_desc>[^,()]+),\s*wait (?P<wait_seconds>\d+(?:\.\d+)?)s\)\s+"
    r"exceeds remaining lease budget \((?P<remaining_budget>\d+(?:\.\d+)?)s\)\s+"
    r"during acquire for (?P<owner>\S+):\s+"
    r"GitHub API (?P<http_status>403|429):(?:\s|$)"
)
_RATE_LIMIT_DURATION_RE = re.compile(r"^(?P<seconds>\d+(?:\.\d+)?)s$")
_RATE_LIMIT_RESET_UTC_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_SAFE_RUN_ID_RE = re.compile(r"^[1-9]\d{0,19}$")
_SAFE_ATTEMPT_RE = re.compile(r"^[1-9]\d{0,5}$")
_SAFE_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SAFE_WORKFLOW_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_SAFE_SCHEDULE_RE = re.compile(r"^(?:|broker_window|[0-9*,/-]+(?: [0-9*,/-]+){4})$")
_SAFE_SERVER_ORIGIN_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(?::\d+)?$")
_RUN_URL_PARTS_RE = re.compile(
    r"^(https?://[A-Za-z0-9.-]+(?::\d+)?)/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/actions/runs/([1-9]\d{0,19})$"
)
_HTTP_STATUS_TEXT_RE = re.compile(r"\bHTTP\s+(\d{3})\b", re.IGNORECASE)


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


def _classify_deploy_read_error_text(message: str) -> tuple[str, int | None, str | None]:
    """Map an error message to closed-schema (error_kind, http_status, detail_code)."""
    text = str(message or "")
    lower = text.lower()
    http_match = _HTTP_STATUS_TEXT_RE.search(text)
    http_status: int | None = None
    if http_match:
        code = int(http_match.group(1))
        if 100 <= code <= 599:
            http_status = code
    if http_status is not None:
        if "rate limit" in lower or http_status == 429:
            return "http_rate_limit", http_status, None
        return "http_status", http_status, None
    if "missing github_token" in lower:
        return "missing_token", None, None
    if "invalid deploy repository" in lower or "missing deploy workflow" in lower:
        return "invalid_config", None, None
    if "network error" in lower:
        return "network_error", None, None
    if "malformed json" in lower:
        return "malformed_response", None, "malformed_json"
    if "missing workflow_runs" in lower:
        return "malformed_response", None, "missing_workflow_runs"
    if "invalid deploy run identity" in lower or "contradictory run id" in lower:
        return "malformed_response", None, "invalid_deploy_identity"
    if "malformed deploy run-state reply" in lower or "malformed" in lower:
        return "malformed_response", None, None
    return "read_failed", None, None


class DeployRunReadError(RuntimeError):
    """Raised when the dev deploy workflow run state cannot be reliably read."""

    def __init__(
        self,
        message: str,
        *,
        error_kind: str | None = None,
        http_status: int | None = None,
        detail_code: str | None = None,
    ) -> None:
        super().__init__(message)
        inferred_kind, inferred_status, inferred_detail = _classify_deploy_read_error_text(message)
        if error_kind is None:
            self.error_kind = inferred_kind
        else:
            self.error_kind = error_kind if error_kind in DEPLOY_READ_ERROR_KINDS else "read_failed"
        resolved_status = http_status if http_status is not None else inferred_status
        self.http_status = (
            int(resolved_status)
            if isinstance(resolved_status, int) and not isinstance(resolved_status, bool) and 100 <= resolved_status <= 599
            else None
        )
        resolved_detail = detail_code if detail_code is not None else inferred_detail
        self.detail_code = resolved_detail if resolved_detail in DEPLOY_READ_DETAIL_CODES else None


def _normalize_server_origin(server_url: str | None) -> str:
    candidate = str(server_url or DEFAULT_GITHUB_SERVER_URL).strip().rstrip("/")
    if _SAFE_SERVER_ORIGIN_RE.fullmatch(candidate):
        return candidate
    return ""


def _trusted_lease_repositories(*repositories: str) -> frozenset[str]:
    trusted: set[str] = set()
    for raw in repositories:
        repo = str(raw or "").strip()
        if not _SAFE_REPO_RE.fullmatch(repo):
            continue
        owner_org, repo_name = repo.split("/", 1)
        trusted.add(repo.lower())
        if repo_name.lower() in KNOWN_LEASE_OWNER_REPOS:
            for known_name in KNOWN_LEASE_OWNER_REPOS:
                trusted.add(f"{owner_org.lower()}/{known_name}")
    if not trusted:
        return frozenset(r.lower() for r in DEFAULT_TRUSTED_LEASE_REPOSITORIES)
    return frozenset(trusted)


def _normalize_allowed_repositories(
    allowed_repositories: set[str] | frozenset[str] | None,
) -> frozenset[str]:
    if allowed_repositories is None:
        return frozenset(r.lower() for r in DEFAULT_TRUSTED_LEASE_REPOSITORIES)
    return frozenset(
        str(r or "").strip().lower()
        for r in allowed_repositories
        if _SAFE_REPO_RE.fullmatch(str(r or "").strip())
    )


def _verify_run_url_parts(
    *,
    raw_url: object,
    raw_id: object = "",
    expected_repository: str = "",
    allowed_repositories: set[str] | frozenset[str] | None = None,
    server_url: str = DEFAULT_GITHUB_SERVER_URL,
) -> tuple[str, str, str | None]:
    """Validate run id/url against trusted origin and repository allowlist; return canonical URL."""
    origin = _normalize_server_origin(server_url)
    allowed_lower = _normalize_allowed_repositories(allowed_repositories)
    if not origin or not allowed_lower:
        return "", "", "malformed deploy run-state reply: invalid deploy run identity"
    repo = str(expected_repository or "").strip()
    if repo and (not _SAFE_REPO_RE.fullmatch(repo) or repo.lower() not in allowed_lower):
        return "", "", "malformed deploy run-state reply: invalid deploy run identity"
    if isinstance(raw_id, bool):
        return "", "", "malformed deploy run-state reply: invalid deploy run identity"
    run_id = "" if raw_id is None else str(raw_id).strip()
    html_url = "" if raw_url is None else str(raw_url).strip()
    if run_id and not _SAFE_RUN_ID_RE.fullmatch(run_id):
        return "", "", "malformed deploy run-state reply: invalid deploy run identity"
    if not run_id and not html_url:
        return "", "", "malformed deploy run-state reply: active run missing html_url and id"
    if html_url:
        match = _RUN_URL_PARTS_RE.fullmatch(html_url)
        if not match:
            return "", "", "malformed deploy run-state reply: invalid deploy run identity"
        url_origin, url_repo, url_run_id = match.groups()
        if url_origin.lower() != origin.lower() or url_repo.lower() not in allowed_lower:
            return "", "", "malformed deploy run-state reply: invalid deploy run identity"
        if repo and url_repo.lower() != repo.lower():
            return "", "", "malformed deploy run-state reply: invalid deploy run identity"
        if run_id and run_id != url_run_id:
            return "", "", "malformed deploy run-state reply: contradictory run id and html_url"
        canonical_repo = repo or url_repo
        return url_run_id, f"{origin}/{canonical_repo}/actions/runs/{url_run_id}", None
    canonical_url = f"{origin}/{repo}/actions/runs/{run_id}" if repo else ""
    return run_id, canonical_url, None


def _resolve_verified_run_identity(
    *,
    raw_id: object,
    raw_url: object,
    expected_repository: str,
    server_url: str = DEFAULT_GITHUB_SERVER_URL,
) -> tuple[str, str]:
    """Validate run id/url consistency against trusted repo/origin and rebuild canonical URL."""
    repo = str(expected_repository or "").strip()
    if not _SAFE_REPO_RE.fullmatch(repo):
        raise DeployRunReadError(
            "malformed deploy run-state reply: invalid deploy run identity",
            error_kind="malformed_response",
            detail_code="invalid_deploy_identity",
        )
    run_id, canonical_url, err = _verify_run_url_parts(
        raw_url=raw_url,
        raw_id=raw_id,
        expected_repository=repo,
        allowed_repositories=_trusted_lease_repositories(repo),
        server_url=server_url,
    )
    if err is not None:
        raise DeployRunReadError(
            err,
            error_kind="malformed_response",
            detail_code="invalid_deploy_identity",
        )
    return run_id, canonical_url


def parse_active_dev_deploy_run(
    payload: object,
    *,
    repository: str,
    server_url: str = DEFAULT_GITHUB_SERVER_URL,
) -> dict[str, str] | None:
    """Return the primary active dev deploy workflow run, or ``None`` if all runs are completed."""
    if not isinstance(payload, dict):
        raise DeployRunReadError("malformed deploy run-state reply: expected JSON object", error_kind="malformed_response")
    runs = payload.get("workflow_runs")
    if not isinstance(runs, list):
        raise DeployRunReadError(
            "malformed deploy run-state reply: missing workflow_runs list",
            error_kind="malformed_response",
            detail_code="missing_workflow_runs",
        )
    active: list[dict[str, str]] = []
    for entry in runs:
        if not isinstance(entry, dict):
            raise DeployRunReadError("malformed deploy run-state reply: workflow run entry is not an object", error_kind="malformed_response")
        raw_status = entry.get("status")
        if not isinstance(raw_status, str) or not raw_status.strip():
            raise DeployRunReadError("malformed deploy run-state reply: workflow run missing status", error_kind="malformed_response")
        status = raw_status.strip().lower()
        if status in ACTIVE_DEPLOY_RUN_STATUSES:
            run_id, canonical_url = _resolve_verified_run_identity(
                raw_id=entry.get("id"),
                raw_url=entry.get("html_url"),
                expected_repository=repository,
                server_url=server_url,
            )
            active.append({"id": run_id, "status": status, "html_url": canonical_url})
        elif status not in TERMINAL_DEPLOY_RUN_STATUSES:
            raise DeployRunReadError(
                "malformed deploy run-state reply: unrecognized status",
                error_kind="malformed_response",
            )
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
    safe_wf = wf if _SAFE_WORKFLOW_RE.fullmatch(wf) else "deploy_workflow"
    if not repo or not _SAFE_REPO_RE.fullmatch(repo):
        raise DeployRunReadError("invalid deploy repository", error_kind="invalid_config")
    if not wf or not _SAFE_WORKFLOW_RE.fullmatch(wf):
        raise DeployRunReadError("missing deploy workflow filename", error_kind="invalid_config")
    if not auth_token:
        raise DeployRunReadError("missing GITHUB_TOKEN for deploy run-state read", error_kind="missing_token")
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
        is_rate_limit = exc.code == 429 or (
            exc.code == 403 and (remaining == "0" or "rate limit" in body_text.lower())
        )
        if is_rate_limit:
            raise DeployRunReadError(
                f"HTTP {exc.code} rate limit reading {safe_wf} runs",
                error_kind="http_rate_limit",
                http_status=exc.code,
            ) from exc
        raise DeployRunReadError(
            f"HTTP {exc.code} reading {safe_wf} runs",
            error_kind="http_status",
            http_status=exc.code,
        ) from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise DeployRunReadError(
            f"network error reading {safe_wf} runs",
            error_kind="network_error",
        ) from exc
    if status_code != 200:
        raise DeployRunReadError(
            f"unexpected HTTP {status_code} reading {safe_wf} runs",
            error_kind="http_status",
            http_status=int(status_code) if isinstance(status_code, int) and not isinstance(status_code, bool) else None,
        )
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DeployRunReadError(
            f"malformed JSON reading {safe_wf} runs",
            error_kind="malformed_response",
            detail_code="malformed_json",
        ) from exc
    return parse_active_dev_deploy_run(parsed, repository=repo, server_url=server_url)


def _sanitize_utc_iso(raw: str) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        parsed_utc = parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    return parsed_utc.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sanitize_run_url(
    raw_url: str,
    *,
    repository: str = "",
    run_id: str = "",
    allowed_repositories: set[str] | frozenset[str] | None = None,
    server_url: str = DEFAULT_GITHUB_SERVER_URL,
) -> str | None:
    if not str(raw_url or "").strip() and not (str(repository or "").strip() and str(run_id or "").strip()):
        return None
    _rid, canonical_url, err = _verify_run_url_parts(
        raw_url=raw_url,
        raw_id=run_id,
        expected_repository=repository,
        allowed_repositories=allowed_repositories,
        server_url=server_url,
    )
    if err is not None or not canonical_url:
        return None
    return canonical_url


def _parse_known_lease_owner(
    owner: str,
    *,
    allowed_repositories: set[str] | frozenset[str] | None = None,
) -> dict[str, str] | None:
    text = str(owner or "").strip()
    match = KNOWN_LEASE_OWNER_RE.fullmatch(text)
    if not match:
        return None
    prefix, repo, run_id, run_attempt, operation = match.groups()
    repo_name = repo.split("/", 1)[1].lower()
    if repo_name not in KNOWN_LEASE_OWNER_REPOS or prefix.lower() != repo_name:
        return None
    allowed_lower = _normalize_allowed_repositories(allowed_repositories)
    if repo.lower() not in allowed_lower:
        return None
    parsed: dict[str, str] = {
        "repository": repo,
        "run_id": run_id,
        "run_attempt": run_attempt,
    }
    if operation:
        parsed["operation"] = operation
    return parsed


def _owner_prefixed_fields(parsed_owner: dict[str, str], prefix: str) -> dict[str, str]:
    fields = {
        f"{prefix}_repository": parsed_owner["repository"],
        f"{prefix}_run_id": parsed_owner["run_id"],
        f"{prefix}_run_attempt": parsed_owner["run_attempt"],
    }
    if "operation" in parsed_owner:
        fields[f"{prefix}_operation"] = parsed_owner["operation"]
    return fields


def _parse_lease_busy_holder(
    stderr_text: str,
    *,
    allowed_repositories: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    text = str(stderr_text or "")
    match = _LEASE_BUSY_RE.search(text)
    if match:
        owner, mode, expires_raw = match.group(1).strip(), match.group(2).strip(), match.group(3).strip()
        expires_at = _sanitize_utc_iso(expires_raw)
        parsed_owner = _parse_known_lease_owner(owner, allowed_repositories=allowed_repositories)
        if parsed_owner is not None and mode in VALID_LEASE_MODES and expires_at is not None:
            holder: dict[str, Any] = {
                "kind": "lease_holder",
                "holder_owner": owner,
                "holder_mode": mode,
                "holder_expires_at": expires_at,
                "holder_verified": True,
            }
            holder.update(_owner_prefixed_fields(parsed_owner, "holder"))
            return holder
        return {"kind": "lease_holder", "holder_verified": False}
    cas_match = _LEASE_CAS_OWNER_RE.search(text)
    if cas_match:
        owner = str(cas_match.group(1) or "").strip()
        parsed_owner = _parse_known_lease_owner(owner, allowed_repositories=allowed_repositories)
        if owner and parsed_owner is not None:
            holder = {
                "kind": "lease_holder",
                "cas_contended": True,
                "holder_owner": owner,
                "holder_verified": True,
            }
            holder.update(_owner_prefixed_fields(parsed_owner, "holder"))
            return holder
        return {"kind": "lease_holder", "cas_contended": True, "holder_verified": False}
    return {"kind": "lease_holder", "holder_verified": False}


def _lease_state_file_is_absent(path: str | Path | None) -> bool:
    """Return True only when ``path`` is confirmed absent (ENOENT) via ``os.lstat``."""
    if path is None:
        return False
    try:
        raw = os.fspath(path)
    except TypeError:
        return False
    if isinstance(raw, bytes):
        if not raw.strip():
            return False
    elif not str(raw).strip():
        return False
    try:
        os.lstat(raw)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return False


def _parse_pinned_acquire_rate_limit(
    stderr_text: str,
    *,
    expected_owner: str,
    now_utc: datetime,
) -> dict[str, Any] | None:
    """Strictly parse pinned zero-wait ``dev_environment_lease.py acquire`` exit-79 rate-limit stderr.

    Returns closed-schema wait metadata only when the output is a single unambiguous diagnostic line
    identifying a recoverable HTTP 403/429 rate limit during ``acquire`` for ``expected_owner`` with
    a ``0.0s`` inner budget. Never echoes or scans untrusted trailing text.
    """
    owner_expected = str(expected_owner or "").strip()
    if not owner_expected:
        return None
    lines = [line.strip() for line in str(stderr_text or "").splitlines() if line.strip()]
    if len(lines) != 1:
        return None
    match = _LEASE_ACQUIRE_RATE_LIMIT_RE.match(lines[0])
    if not match:
        return None
    if match.group("owner").strip() != owner_expected:
        return None
    try:
        remaining_budget = float(match.group("remaining_budget"))
        reported_wait = float(match.group("wait_seconds"))
        http_status = int(match.group("http_status"))
    except ValueError:
        return None
    if not math.isfinite(remaining_budget) or remaining_budget != 0.0:
        return None
    if not math.isfinite(reported_wait) or reported_wait < 0.0:
        return None
    try:
        now_utc_aware = (
            now_utc.replace(tzinfo=timezone.utc)
            if now_utc.tzinfo is None
            else now_utc.astimezone(timezone.utc)
        )
    except (ValueError, OverflowError):
        return None
    reset_desc = match.group("reset_desc").strip()
    reset_at: datetime | None = None
    if _RATE_LIMIT_RESET_UTC_ISO_RE.fullmatch(reset_desc):
        try:
            reset_at = datetime.fromisoformat(f"{reset_desc[:-1]}+00:00")
            reset_delta = (reset_at - now_utc_aware).total_seconds()
        except (ValueError, OverflowError):
            return None
        if not math.isfinite(reset_delta) or reset_delta < -300.0 or (reset_delta - reported_wait) > 300.0:
            return None
        required_wait = max(reported_wait, max(0.0, reset_delta))
    else:
        dur_match = _RATE_LIMIT_DURATION_RE.fullmatch(reset_desc)
        if not dur_match:
            return None
        try:
            desc_seconds = float(dur_match.group("seconds"))
        except ValueError:
            return None
        if not math.isfinite(desc_seconds) or abs(desc_seconds - reported_wait) > 0.11:
            return None
        required_wait = max(reported_wait, desc_seconds)
    return {
        "http_status": http_status,
        "reported_wait_seconds": reported_wait,
        "required_wait_seconds": required_wait,
        "reset_at": reset_at,
    }


def _build_active_deploy_blocker(
    run: dict[str, str],
    *,
    repository: str,
    workflow: str,
    server_url: str = DEFAULT_GITHUB_SERVER_URL,
) -> dict[str, Any]:
    if not isinstance(run, dict):
        raise DeployRunReadError(
            "malformed deploy run-state reply: invalid deploy run identity",
            error_kind="malformed_response",
            detail_code="invalid_deploy_identity",
        )
    status = str(run.get("status") or "").strip().lower()
    if status not in ACTIVE_DEPLOY_RUN_STATUSES:
        raise DeployRunReadError(
            "malformed deploy run-state reply: invalid deploy run identity",
            error_kind="malformed_response",
            detail_code="invalid_deploy_identity",
        )
    run_id, canonical_url = _resolve_verified_run_identity(
        raw_id=run.get("id"),
        raw_url=run.get("html_url"),
        expected_repository=repository,
        server_url=server_url,
    )
    blocker: dict[str, Any] = {
        "kind": "active_deploy",
        "deploy_run_status": status,
        "deploy_run_id": run_id,
        "deploy_run_url": canonical_url,
    }
    wf = str(workflow or "").strip()
    if _SAFE_WORKFLOW_RE.fullmatch(wf):
        blocker["deploy_workflow"] = wf
    return blocker


def _build_current_run_identity(
    *,
    repository: str = "",
    run_id: str = "",
    run_attempt: str = "",
    run_url: str = "",
    lease_owner: str = "",
    allowed_repositories: set[str] | frozenset[str] | None = None,
    server_url: str = DEFAULT_GITHUB_SERVER_URL,
) -> dict[str, str]:
    raw_repo = str(repository or "").strip()
    allowed_lower = (
        _normalize_allowed_repositories(allowed_repositories)
        if allowed_repositories is not None
        else (
            _trusted_lease_repositories(raw_repo)
            if _SAFE_REPO_RE.fullmatch(raw_repo)
            else _normalize_allowed_repositories(None)
        )
    )
    owner = str(lease_owner or "").strip()
    parsed_owner = _parse_known_lease_owner(owner, allowed_repositories=allowed_lower) if owner else None
    raw_rid = str(run_id or "").strip()
    raw_attempt = str(run_attempt or "").strip()
    safe_repo = raw_repo if _SAFE_REPO_RE.fullmatch(raw_repo) and raw_repo.lower() in allowed_lower else ""
    safe_rid = raw_rid if _SAFE_RUN_ID_RE.fullmatch(raw_rid) else ""
    safe_attempt = raw_attempt if _SAFE_ATTEMPT_RE.fullmatch(raw_attempt) else ""
    owner_valid = parsed_owner is not None
    if parsed_owner is not None:
        if safe_repo and safe_repo.lower() != parsed_owner["repository"].lower():
            owner_valid = False
        if safe_rid and safe_rid != parsed_owner["run_id"]:
            owner_valid = False
        if safe_attempt and safe_attempt != parsed_owner["run_attempt"]:
            owner_valid = False
    if owner_valid and parsed_owner is not None:
        safe_repo = safe_repo or parsed_owner["repository"]
        safe_rid = safe_rid or parsed_owner["run_id"]
        safe_attempt = safe_attempt or parsed_owner["run_attempt"]
    identity: dict[str, str] = {}
    if safe_repo:
        identity["repository"] = safe_repo
    if safe_rid:
        identity["run_id"] = safe_rid
    if safe_attempt:
        identity["run_attempt"] = safe_attempt
    if owner_valid:
        identity["lease_owner"] = owner
    safe_url = _sanitize_run_url(
        run_url,
        repository=safe_repo,
        run_id=safe_rid,
        allowed_repositories=allowed_lower,
        server_url=server_url,
    )
    if safe_url is not None:
        identity["run_url"] = safe_url
    return identity


def build_lease_outcome_payload(
    *,
    status: str,
    reason: str,
    exit_code: int,
    recorded_at: datetime,
    schedule: str,
    wait_seconds_budget: int,
    poll_seconds: int,
    elapsed_wait_seconds: int,
    poll_count: int,
    sleep_count: int,
    acquire_attempts: int,
    current_run: dict[str, str],
    blocker: dict[str, Any],
) -> dict[str, Any]:
    """Build a closed-schema, bounded receipt for a non-acquired lease step."""
    norm_status = str(status or "").strip()
    norm_reason = str(reason or "").strip()
    if norm_status == "not_run":
        if norm_reason not in LEASE_NOT_RUN_REASONS:
            raise ValueError(f"invalid not_run lease outcome reason: {norm_reason!r}")
    elif norm_status == "failed":
        if norm_reason not in LEASE_FAILED_REASONS:
            raise ValueError(f"invalid failed lease outcome reason: {norm_reason!r}")
    else:
        raise ValueError(f"invalid lease outcome status: {norm_status!r}")
    if recorded_at.tzinfo is None:
        raise ValueError("recorded_at must be timezone-aware")
    raw_schedule = str(schedule or "").strip()
    safe_schedule = raw_schedule if _SAFE_SCHEDULE_RE.fullmatch(raw_schedule) else "invalid"
    return {
        "schema_version": LEASE_OUTCOME_SCHEMA_VERSION,
        "outcome_kind": LEASE_OUTCOME_KIND,
        "status": norm_status,
        "reason": norm_reason,
        "exit_code": int(exit_code),
        "lease_acquired": False,
        "data_written": False,
        "source_freshness_verified": False,
        "recorded_at": recorded_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "schedule_slot": safe_schedule,
        "wait_seconds_budget": max(0, int(wait_seconds_budget)),
        "poll_seconds": max(0, int(poll_seconds)),
        "elapsed_wait_seconds": max(0, int(elapsed_wait_seconds)),
        "poll_count": max(0, int(poll_count)),
        "sleep_count": max(0, int(sleep_count)),
        "acquire_attempts": max(0, int(acquire_attempts)),
        "current_run": dict(current_run),
        "blocker": dict(blocker),
    }


def write_lease_outcome(path: Path, payload: dict[str, Any]) -> int:
    """Atomically write a size-bounded lease outcome JSON receipt."""
    encoded = (json.dumps(payload, sort_keys=True, ensure_ascii=True) + "\n").encode("utf-8")
    if len(encoded) > LEASE_OUTCOME_MAX_BYTES:
        raise ValueError("lease_outcome_exceeds_max_bytes")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(encoded)
            fh.flush()
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return len(encoded)


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_lease_outcome_payload(
    data: object,
    *,
    allowed_repositories: set[str] | frozenset[str] | None = None,
    server_url: str = DEFAULT_GITHUB_SERVER_URL,
) -> dict[str, Any] | None:
    """Validate and return a sanitized copy of a lease outcome receipt, or ``None``."""
    if not isinstance(data, dict):
        return None
    if data.get("schema_version") != LEASE_OUTCOME_SCHEMA_VERSION:
        return None
    if data.get("outcome_kind") != LEASE_OUTCOME_KIND:
        return None
    if data.get("lease_acquired") is not False:
        return None
    if data.get("data_written") is not False:
        return None
    if data.get("source_freshness_verified") is not False:
        return None
    status = str(data.get("status") or "").strip()
    reason = str(data.get("reason") or "").strip()
    if status == "not_run" and reason not in LEASE_NOT_RUN_REASONS:
        return None
    if status == "failed" and reason not in LEASE_FAILED_REASONS:
        return None
    if status not in ("not_run", "failed"):
        return None
    exit_code = data.get("exit_code")
    if not _is_strict_int(exit_code) or exit_code == 0:
        return None
    recorded_at = _sanitize_utc_iso(str(data.get("recorded_at") or ""))
    if recorded_at is None:
        return None
    raw_schedule = str(data.get("schedule_slot") or "").strip()
    if raw_schedule != "invalid" and not _SAFE_SCHEDULE_RE.fullmatch(raw_schedule):
        return None
    for key in (
        "wait_seconds_budget",
        "poll_seconds",
        "elapsed_wait_seconds",
        "poll_count",
        "sleep_count",
        "acquire_attempts",
    ):
        val = data.get(key)
        if not _is_strict_int(val) or val < 0:
            return None
    allowed_lower = _normalize_allowed_repositories(allowed_repositories)
    raw_run = data.get("current_run")
    if not isinstance(raw_run, dict):
        return None
    raw_run_repo = str(raw_run.get("repository") or "").strip()
    raw_run_id = str(raw_run.get("run_id") or "").strip()
    raw_run_attempt = str(raw_run.get("run_attempt") or "").strip()
    raw_run_url = str(raw_run.get("run_url") or "").strip()
    raw_run_owner = str(raw_run.get("lease_owner") or "").strip()
    if raw_run_repo and (not _SAFE_REPO_RE.fullmatch(raw_run_repo) or raw_run_repo.lower() not in allowed_lower):
        return None
    if raw_run_id and not _SAFE_RUN_ID_RE.fullmatch(raw_run_id):
        return None
    if raw_run_attempt and not _SAFE_ATTEMPT_RE.fullmatch(raw_run_attempt):
        return None
    safe_run: dict[str, str] = {}
    if raw_run_owner:
        parsed_run_owner = _parse_known_lease_owner(raw_run_owner, allowed_repositories=allowed_lower)
        if parsed_run_owner is None:
            return None
        if raw_run_repo and raw_run_repo.lower() != parsed_run_owner["repository"].lower():
            return None
        if raw_run_id and raw_run_id != parsed_run_owner["run_id"]:
            return None
        if raw_run_attempt and raw_run_attempt != parsed_run_owner["run_attempt"]:
            return None
        raw_run_repo = raw_run_repo or parsed_run_owner["repository"]
        raw_run_id = raw_run_id or parsed_run_owner["run_id"]
        raw_run_attempt = raw_run_attempt or parsed_run_owner["run_attempt"]
        safe_run["lease_owner"] = raw_run_owner
    if raw_run_repo:
        safe_run["repository"] = raw_run_repo
    if raw_run_id:
        safe_run["run_id"] = raw_run_id
    if raw_run_attempt:
        safe_run["run_attempt"] = raw_run_attempt
    if raw_run_url:
        u_rid, canonical_run_url, run_url_err = _verify_run_url_parts(
            raw_url=raw_run_url,
            raw_id=raw_run_id,
            expected_repository=raw_run_repo,
            allowed_repositories=allowed_lower,
            server_url=server_url,
        )
        if run_url_err is not None or not canonical_run_url:
            return None
        safe_run["run_id"] = raw_run_id or u_rid
        safe_run["run_url"] = canonical_run_url
    elif raw_run_repo and raw_run_id and _normalize_server_origin(server_url):
        _u_rid, canonical_run_url, run_url_err = _verify_run_url_parts(
            raw_url="",
            raw_id=raw_run_id,
            expected_repository=raw_run_repo,
            allowed_repositories=allowed_lower,
            server_url=server_url,
        )
        if run_url_err is not None:
            return None
        if canonical_run_url:
            safe_run["run_url"] = canonical_run_url
    raw_blocker = data.get("blocker")
    if not isinstance(raw_blocker, dict):
        return None
    kind = str(raw_blocker.get("kind") or "").strip()
    if kind != _LEASE_REASON_TO_BLOCKER_KIND[reason]:
        return None
    safe_blocker: dict[str, Any] = {"kind": kind}
    if kind == "active_deploy":
        wf = str(raw_blocker.get("deploy_workflow") or "").strip()
        if wf:
            if not _SAFE_WORKFLOW_RE.fullmatch(wf):
                return None
            safe_blocker["deploy_workflow"] = wf
        d_status = str(raw_blocker.get("deploy_run_status") or "").strip().lower()
        if d_status not in ACTIVE_DEPLOY_RUN_STATUSES:
            return None
        safe_blocker["deploy_run_status"] = d_status
        d_id = str(raw_blocker.get("deploy_run_id") or "").strip()
        d_url_raw = str(raw_blocker.get("deploy_run_url") or "").strip()
        expected_deploy_repo = safe_run.get("repository", "")
        verified_d_id, canonical_deploy_url, deploy_err = _verify_run_url_parts(
            raw_url=d_url_raw,
            raw_id=d_id,
            expected_repository=expected_deploy_repo,
            allowed_repositories=allowed_lower,
            server_url=server_url,
        )
        if deploy_err is not None:
            return None
        safe_blocker["deploy_run_id"] = verified_d_id
        if canonical_deploy_url:
            safe_blocker["deploy_run_url"] = canonical_deploy_url
    elif kind == "lease_holder":
        verified = raw_blocker.get("holder_verified") is True
        if raw_blocker.get("cas_contended") is True:
            safe_blocker["cas_contended"] = True
        if verified:
            owner = str(raw_blocker.get("holder_owner") or "").strip()
            parsed_holder = _parse_known_lease_owner(owner, allowed_repositories=allowed_lower)
            if parsed_holder is None:
                return None
            for field_key, parsed_key in (
                ("holder_repository", "repository"),
                ("holder_run_id", "run_id"),
                ("holder_run_attempt", "run_attempt"),
                ("holder_operation", "operation"),
            ):
                supplied = str(raw_blocker.get(field_key) or "").strip()
                if supplied and supplied.lower() != parsed_holder.get(parsed_key, "").lower():
                    return None
            if safe_blocker.get("cas_contended") is True:
                safe_blocker["holder_owner"] = owner
                safe_blocker.update(_owner_prefixed_fields(parsed_holder, "holder"))
                safe_blocker["holder_verified"] = True
            else:
                mode = str(raw_blocker.get("holder_mode") or "").strip()
                expires_at = _sanitize_utc_iso(str(raw_blocker.get("holder_expires_at") or ""))
                if mode not in VALID_LEASE_MODES or expires_at is None:
                    return None
                safe_blocker["holder_owner"] = owner
                safe_blocker["holder_mode"] = mode
                safe_blocker["holder_expires_at"] = expires_at
                safe_blocker.update(_owner_prefixed_fields(parsed_holder, "holder"))
                safe_blocker["holder_verified"] = True
        else:
            safe_blocker["holder_verified"] = False
    elif kind == "deploy_run_state_read_error":
        err_kind = str(raw_blocker.get("error_kind") or "").strip()
        if err_kind not in DEPLOY_READ_ERROR_KINDS:
            return None
        safe_blocker["error_kind"] = err_kind
        http_status = raw_blocker.get("http_status")
        if http_status is not None:
            if not _is_strict_int(http_status) or not (100 <= http_status <= 599):
                return None
            safe_blocker["http_status"] = http_status
        detail_code = raw_blocker.get("detail_code")
        if detail_code is not None:
            norm_detail = str(detail_code).strip()
            if norm_detail not in DEPLOY_READ_DETAIL_CODES:
                return None
            safe_blocker["detail_code"] = norm_detail
        wf = str(raw_blocker.get("deploy_workflow") or "").strip()
        if wf:
            if not _SAFE_WORKFLOW_RE.fullmatch(wf):
                return None
            safe_blocker["deploy_workflow"] = wf
    elif kind == "lease_cli_error":
        cli_rc = raw_blocker.get("cli_exit_code")
        if not _is_strict_int(cli_rc) or cli_rc == 0:
            return None
        safe_blocker["cli_exit_code"] = cli_rc
    return {
        "schema_version": LEASE_OUTCOME_SCHEMA_VERSION,
        "outcome_kind": LEASE_OUTCOME_KIND,
        "status": status,
        "reason": reason,
        "exit_code": exit_code,
        "lease_acquired": False,
        "data_written": False,
        "source_freshness_verified": False,
        "recorded_at": recorded_at,
        "schedule_slot": raw_schedule,
        "wait_seconds_budget": data["wait_seconds_budget"],
        "poll_seconds": data["poll_seconds"],
        "elapsed_wait_seconds": data["elapsed_wait_seconds"],
        "poll_count": data["poll_count"],
        "sleep_count": data["sleep_count"],
        "acquire_attempts": data["acquire_attempts"],
        "current_run": safe_run,
        "blocker": safe_blocker,
    }


def _format_lease_outcome_summary_reason(receipt: dict[str, Any]) -> str:
    reason = str(receipt["reason"])
    blocker = receipt["blocker"]
    current_run = receipt["current_run"]
    parts: list[str] = []
    if reason == "lease_blocked_by_active_deploy":
        deploy_id = blocker.get("deploy_run_id") or blocker.get("deploy_run_url") or "unknown"
        deploy_status = blocker.get("deploy_run_status") or "active"
        parts.append(f"deploy_run={deploy_id} ({deploy_status})")
    elif reason == "lease_busy":
        if blocker.get("holder_verified"):
            holder = blocker.get("holder_owner", "unknown")
            if blocker.get("cas_contended"):
                parts.append(f"holder={holder} (cas_contended)")
            else:
                mode = blocker.get("holder_mode", "unknown")
                expires_at = blocker.get("holder_expires_at", "unknown")
                parts.append(f"holder={holder} ({mode}, until {expires_at})")
        elif blocker.get("cas_contended"):
            parts.append("holder=unverified (cas_contended)")
        else:
            parts.append("holder=unverified")
    elif reason == "deploy_run_state_read_failed":
        parts.append(f"error_kind={blocker.get('error_kind', 'read_failed')}")
        if "http_status" in blocker:
            parts.append(f"http_status={blocker['http_status']}")
        if "detail_code" in blocker:
            parts.append(f"detail_code={blocker['detail_code']}")
    elif reason == "lease_cli_error":
        parts.append(f"cli_exit_code={blocker.get('cli_exit_code', receipt['exit_code'])}")
    run_id = current_run.get("run_id")
    run_attempt = current_run.get("run_attempt")
    if run_id:
        parts.append(f"run={run_id}/{run_attempt}" if run_attempt else f"run={run_id}")
    detail = " ".join(parts)
    prefix = f"{reason}: {detail}" if detail else reason
    return f"{prefix}; no data written, source freshness unverified"


def _deploy_read_error_summary_label(blocker: dict[str, Any]) -> str:
    err_kind = str(blocker.get("error_kind") or "read_failed")
    http_status = blocker.get("http_status")
    detail_code = str(blocker.get("detail_code") or "")
    if err_kind == "http_rate_limit":
        return f"HTTP {http_status} rate limit" if isinstance(http_status, int) else "HTTP rate limit"
    if err_kind == "http_status":
        return f"HTTP {http_status}" if isinstance(http_status, int) else "HTTP error"
    if err_kind == "missing_token":
        return "missing GITHUB_TOKEN"
    if err_kind == "invalid_config":
        return "invalid deploy run-state config"
    if err_kind == "network_error":
        return "network error"
    if err_kind == "malformed_response":
        if detail_code == "malformed_json":
            return "malformed JSON"
        if detail_code == "missing_workflow_runs":
            return "missing workflow_runs"
        if detail_code == "invalid_deploy_identity":
            return "invalid deploy run identity"
        return "malformed response"
    return "read_failed"


def _build_deploy_read_error_blocker(
    exc: DeployRunReadError,
    *,
    workflow: str = "",
) -> dict[str, Any]:
    blocker: dict[str, Any] = {
        "kind": "deploy_run_state_read_error",
        "error_kind": exc.error_kind if exc.error_kind in DEPLOY_READ_ERROR_KINDS else "read_failed",
    }
    if exc.http_status is not None:
        blocker["http_status"] = exc.http_status
    if exc.detail_code is not None and exc.detail_code in DEPLOY_READ_DETAIL_CODES:
        blocker["detail_code"] = exc.detail_code
    wf = str(workflow or "").strip()
    if _SAFE_WORKFLOW_RE.fullmatch(wf):
        blocker["deploy_workflow"] = wf
    return blocker


def _format_deploy_blocker_target(
    blocker: dict[str, Any],
    *,
    allowed_repositories: set[str] | frozenset[str] | None = None,
    server_url: str = DEFAULT_GITHUB_SERVER_URL,
) -> tuple[str, str]:
    raw_url = str(blocker.get("deploy_run_url") or blocker.get("html_url") or "").strip()
    raw_id = str(blocker.get("deploy_run_id") or blocker.get("id") or "").strip()
    raw_status = str(blocker.get("deploy_run_status") or blocker.get("status") or "").strip().lower()
    safe_status = raw_status if raw_status in ACTIVE_DEPLOY_RUN_STATUSES else "active"
    if not raw_url and not raw_id:
        return "unknown", safe_status
    verified_id, canonical_url, err = _verify_run_url_parts(
        raw_url=raw_url,
        raw_id=raw_id,
        allowed_repositories=allowed_repositories,
        server_url=server_url,
    )
    if err is not None:
        return "unverified", safe_status
    return canonical_url or verified_id, safe_status


def format_lease_outcome_step_summary(
    receipt: dict[str, Any],
    *,
    allowed_repositories: set[str] | frozenset[str] | None = None,
    server_url: str = DEFAULT_GITHUB_SERVER_URL,
) -> str:
    """Format the Step 1 summary line directly from one validated lease outcome receipt."""
    reason = str(receipt["reason"])
    schedule = str(receipt.get("schedule_slot") or "")
    wait_seconds = int(receipt.get("wait_seconds_budget") or 0)
    blocker = receipt["blocker"]
    if reason == "broker_window_closed":
        return "Broker collection lease not acquired: quiet or market window"
    if reason == "lease_blocked_by_active_deploy":
        return format_deploy_blocked_summary(
            blocker,
            wait_seconds=wait_seconds,
            schedule=schedule,
            allowed_repositories=allowed_repositories,
            server_url=server_url,
        )
    if reason == "deploy_run_state_read_failed":
        return format_deploy_read_failure_summary(blocker, schedule=schedule)
    if reason == "lease_cli_error":
        return format_lease_cli_error_summary(blocker, schedule=schedule)
    return format_lease_busy_summary(blocker, schedule=schedule, wait_seconds=wait_seconds)


def format_deploy_blocked_summary(
    run: dict[str, Any],
    *,
    wait_seconds: int = 0,
    schedule: str = BROKER_WINDOW_SLOT,
    allowed_repositories: set[str] | frozenset[str] | None = None,
    server_url: str = DEFAULT_GITHUB_SERVER_URL,
) -> str:
    """Format a concise step-summary line from closed-schema active deploy fields on exit 75."""
    run_target, run_status = _format_deploy_blocker_target(
        run if isinstance(run, dict) else {},
        allowed_repositories=allowed_repositories,
        server_url=server_url,
    )
    if (schedule or "").strip() in BROKER_RESUME_SCHEDULES:
        return (
            f"Broker collection lease not acquired (exit 75, waited up to {int(wait_seconds)}s): "
            f"blocked by active dev deploy run {run_target} ({run_status}); "
            "next window resumes from durable cursor."
        )
    return (
        f"Shared dev environment lease not acquired (exit 75, waited up to {int(wait_seconds)}s): "
        f"blocked by active dev deploy run {run_target} ({run_status}); "
        "no data written, source freshness unverified, next scheduled/dispatched slot will retry."
    )


def format_deploy_read_failure_summary(
    error_detail: str | dict[str, Any],
    *,
    schedule: str = BROKER_WINDOW_SLOT,
) -> str:
    """Format a concise step-summary line from closed-schema deploy read-failure fields on exit 75."""
    if isinstance(error_detail, dict):
        blocker = error_detail
    else:
        err_kind, http_status, detail_code = _classify_deploy_read_error_text(str(error_detail or ""))
        blocker = {"kind": "deploy_run_state_read_error", "error_kind": err_kind}
        if http_status is not None:
            blocker["http_status"] = http_status
        if detail_code is not None:
            blocker["detail_code"] = detail_code
    detail = _deploy_read_error_summary_label(blocker)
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


def format_lease_cli_error_summary(
    blocker: dict[str, Any],
    *,
    schedule: str = "",
) -> str:
    """Format a concise step-summary line from closed-schema non-75 lease CLI error fields."""
    cli_rc = blocker.get("cli_exit_code")
    safe_rc = int(cli_rc) if _is_strict_int(cli_rc) and cli_rc != 0 else -1
    if (schedule or "").strip() in BROKER_RESUME_SCHEDULES:
        return (
            f"Broker collection lease not acquired (exit {safe_rc}): "
            f"lease CLI failed (cli_exit_code={safe_rc}); "
            "next window resumes from durable cursor."
        )
    return (
        f"Shared dev environment lease not acquired (exit {safe_rc}): "
        f"lease CLI failed (cli_exit_code={safe_rc}); "
        "no data written, source freshness unverified."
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
    outcome_out: Path | None = None,
    run_id: str = "",
    run_attempt: str = "",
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
    allowed_repos = _trusted_lease_repositories(deploy_repository, lease_repository)
    current_run = _build_current_run_identity(
        repository=deploy_repository,
        run_id=run_id,
        run_attempt=run_attempt,
        run_url=lease_run_url,
        lease_owner=lease_owner,
        allowed_repositories=allowed_repos,
        server_url=github_server_url,
    )
    poll_count = 0
    sleep_count = 0
    acquire_attempts = 0
    start_mono = float(get_mono())

    def _finalize_non_acquisition(
        *,
        status: str,
        reason: str,
        exit_code: int,
        wait_seconds_budget: int,
        eff_poll_seconds: int,
        blocker: dict[str, Any],
    ) -> tuple[int, str]:
        payload = build_lease_outcome_payload(
            status=status,
            reason=reason,
            exit_code=exit_code,
            recorded_at=get_now(),
            schedule=slot,
            wait_seconds_budget=wait_seconds_budget,
            poll_seconds=eff_poll_seconds,
            elapsed_wait_seconds=max(0, int(float(get_mono()) - start_mono)),
            poll_count=poll_count,
            sleep_count=sleep_count,
            acquire_attempts=acquire_attempts,
            current_run=current_run,
            blocker=blocker,
        )
        receipt = validate_lease_outcome_payload(
            payload,
            allowed_repositories=allowed_repos,
            server_url=github_server_url,
        )
        if receipt is None:
            raise ValueError(f"invalid generated lease outcome receipt for reason={reason!r}")
        if outcome_out is not None:
            write_lease_outcome(outcome_out, receipt)
        return receipt["exit_code"], format_lease_outcome_step_summary(
            receipt,
            allowed_repositories=allowed_repos,
            server_url=github_server_url,
        )

    wait_plan = broker_lease_wait_seconds(
        slot,
        now=get_now(),
        max_wait_seconds=max_wait_seconds,
        poll_seconds=poll_seconds,
    )
    if wait_plan is None:
        return _finalize_non_acquisition(
            status="not_run",
            reason="broker_window_closed",
            exit_code=75,
            wait_seconds_budget=0,
            eff_poll_seconds=DEDICATED_BROKER_LEASE_POLL_SECONDS,
            blocker={"kind": "broker_window_closed"},
        )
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
            return proc.returncode, proc.stderr
    else:
        run_acquire = acquire_cli_fn

    start_mono = float(get_mono())
    deadline_mono = start_mono + float(wait_seconds)
    last_blocker_kind = ""
    last_deploy_blocker: dict[str, Any] | None = None
    last_holder_blocker: dict[str, Any] | None = None
    wait_budget_exceeded = False
    pending_rate_limit_retry = False
    log_prefix = "Broker lease waiting" if dedicated else "Taiwan refresh lease waiting"

    def _finalize_lease_cli_error(exit_code: int) -> tuple[int, str]:
        code = int(exit_code)
        print(f"{log_prefix}: lease CLI failed (exit {code})", file=sys.stderr)
        return _finalize_non_acquisition(
            status="failed",
            reason="lease_cli_error",
            exit_code=code,
            wait_seconds_budget=wait_seconds,
            eff_poll_seconds=effective_poll,
            blocker={"kind": "lease_cli_error", "cli_exit_code": code},
        )

    while True:
        next_sleep_seconds = float(effective_poll)
        if pending_rate_limit_retry and not _lease_state_file_is_absent(lease_state_file):
            return _finalize_lease_cli_error(LEASE_CLI_RATE_LIMIT_EXIT_CODE)
        if dedicated and not _broker_collection_window_open(get_now(), DEDICATED_BROKER_LEASE_BUDGET_SECONDS):
            break
        if wait_seconds > 0 and float(get_mono()) > deadline_mono:
            wait_budget_exceeded = True
            break
        poll_count += 1
        deploy_blocker: dict[str, Any] | None = None
        try:
            active_deploy = check_deploy()
            if active_deploy is not None:
                deploy_blocker = _build_active_deploy_blocker(
                    active_deploy,
                    repository=deploy_repository,
                    workflow=deploy_workflow,
                    server_url=github_server_url,
                )
        except (DeployRunReadError, urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            read_exc = (
                exc
                if isinstance(exc, DeployRunReadError)
                else DeployRunReadError("network error reading deploy runs", error_kind="network_error")
            )
            blocker = _build_deploy_read_error_blocker(read_exc, workflow=deploy_workflow)
            print(
                f"{log_prefix}: deploy run-state read failed ({_deploy_read_error_summary_label(blocker)})",
                file=sys.stderr,
            )
            return _finalize_non_acquisition(
                status="failed",
                reason="deploy_run_state_read_failed",
                exit_code=75,
                wait_seconds_budget=wait_seconds,
                eff_poll_seconds=effective_poll,
                blocker=blocker,
            )
        if deploy_blocker is not None:
            last_blocker_kind = "deploy_run"
            last_deploy_blocker = deploy_blocker
            elapsed = max(0, int(float(get_mono()) - start_mono))
            print(
                f"{log_prefix}: active dev deploy run {deploy_blocker['deploy_run_url']} "
                f"({deploy_blocker['deploy_run_status']}) (elapsed {elapsed}s/{wait_seconds}s)",
                file=sys.stderr,
            )
        else:
            if pending_rate_limit_retry and not _lease_state_file_is_absent(lease_state_file):
                return _finalize_lease_cli_error(LEASE_CLI_RATE_LIMIT_EXIT_CODE)
            if dedicated and not _broker_collection_window_open(get_now(), DEDICATED_BROKER_LEASE_BUDGET_SECONDS):
                break
            if wait_seconds > 0 and float(get_mono()) > deadline_mono:
                wait_budget_exceeded = True
                break
            acquire_attempts += 1
            rc, stderr_text = run_acquire(cli_cmd)
            if rc == 0:
                return 0, ""
            if rc == LEASE_CLI_RATE_LIMIT_EXIT_CODE:
                if not _lease_state_file_is_absent(lease_state_file):
                    rate_limit_info = None
                else:
                    rate_limit_info = _parse_pinned_acquire_rate_limit(
                        stderr_text,
                        expected_owner=lease_owner,
                        now_utc=get_now(),
                    )
                if rate_limit_info is None:
                    return _finalize_lease_cli_error(rc)
                pending_rate_limit_retry = True
                next_sleep_seconds = max(float(effective_poll), float(rate_limit_info["required_wait_seconds"]))
                last_blocker_kind = "lease_cli_rate_limit"
                elapsed = max(0, int(float(get_mono()) - start_mono))
                print(
                    f"{log_prefix}: lease CLI rate-limited (HTTP {rate_limit_info['http_status']}, "
                    f"reset wait {rate_limit_info['required_wait_seconds']:.1f}s, "
                    f"next poll {next_sleep_seconds:.1f}s; elapsed {elapsed}s/{wait_seconds}s)",
                    file=sys.stderr,
                )
            elif rc != 75:
                return _finalize_lease_cli_error(rc)
            else:
                pending_rate_limit_retry = False
                last_blocker_kind = "lease_busy"
                last_holder_blocker = _parse_lease_busy_holder(
                    stderr_text,
                    allowed_repositories=allowed_repos,
                )
                elapsed = max(0, int(float(get_mono()) - start_mono))
                if last_holder_blocker.get("holder_verified"):
                    holder_desc = str(last_holder_blocker["holder_owner"])
                    if last_holder_blocker.get("cas_contended"):
                        holder_desc = f"{holder_desc} (cas_contended)"
                    else:
                        holder_desc = (
                            f"{holder_desc} ({last_holder_blocker['holder_mode']}) "
                            f"until {last_holder_blocker['holder_expires_at']}"
                        )
                elif last_holder_blocker.get("cas_contended"):
                    holder_desc = "holder unverified (cas_contended)"
                else:
                    holder_desc = "holder unverified"
                print(
                    f"{log_prefix}: environment lease busy ({holder_desc}) (elapsed {elapsed}s/{wait_seconds}s)",
                    file=sys.stderr,
                )
        now_mono = float(get_mono())
        if wait_seconds <= 0 or (now_mono + next_sleep_seconds) > deadline_mono:
            break
        if dedicated and not _broker_collection_window_open(
            get_now() + timedelta(seconds=next_sleep_seconds),
            DEDICATED_BROKER_LEASE_BUDGET_SECONDS,
        ):
            break
        sleep_count += 1
        do_sleep(next_sleep_seconds)

    if pending_rate_limit_retry and not _lease_state_file_is_absent(lease_state_file):
        return _finalize_lease_cli_error(LEASE_CLI_RATE_LIMIT_EXIT_CODE)
    if last_blocker_kind == "lease_cli_rate_limit":
        return _finalize_lease_cli_error(LEASE_CLI_RATE_LIMIT_EXIT_CODE)
    if last_blocker_kind == "deploy_run" and last_deploy_blocker is not None:
        return _finalize_non_acquisition(
            status="not_run",
            reason="lease_blocked_by_active_deploy",
            exit_code=75,
            wait_seconds_budget=wait_seconds,
            eff_poll_seconds=effective_poll,
            blocker=last_deploy_blocker,
        )
    if last_blocker_kind == "lease_busy" and last_holder_blocker is not None:
        return _finalize_non_acquisition(
            status="not_run",
            reason="lease_busy",
            exit_code=75,
            wait_seconds_budget=wait_seconds,
            eff_poll_seconds=effective_poll,
            blocker=last_holder_blocker,
        )
    if wait_budget_exceeded:
        return _finalize_non_acquisition(
            status="not_run",
            reason="lease_wait_budget_exceeded",
            exit_code=75,
            wait_seconds_budget=wait_seconds,
            eff_poll_seconds=effective_poll,
            blocker={"kind": "wait_budget_exceeded"},
        )
    if dedicated:
        return _finalize_non_acquisition(
            status="not_run",
            reason="broker_window_closed",
            exit_code=75,
            wait_seconds_budget=wait_seconds,
            eff_poll_seconds=effective_poll,
            blocker={"kind": "broker_window_closed"},
        )
    return _finalize_non_acquisition(
        status="not_run",
        reason="lease_wait_budget_exceeded",
        exit_code=75,
        wait_seconds_budget=wait_seconds,
        eff_poll_seconds=effective_poll,
        blocker={"kind": "wait_budget_exceeded"},
    )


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
    outcome_out: Path | None = None,
    run_id: str = "",
    run_attempt: str = "",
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
        outcome_out=outcome_out,
        run_id=run_id,
        run_attempt=run_attempt,
    )


def format_lease_busy_summary(
    stderr_text: str | dict[str, Any],
    *,
    schedule: str = "",
    wait_seconds: int = 0,
) -> str:
    """Format a concise step-summary line from closed-schema holder/wait fields on exit 75."""
    slot = (schedule or "").strip()
    dedicated = slot in BROKER_RESUME_SCHEDULES
    if isinstance(stderr_text, dict):
        blocker = stderr_text
    else:
        raw = str(stderr_text or "")
        if raw.strip() == "wait budget exceeded before lease acquire":
            blocker = {"kind": "wait_budget_exceeded"}
        else:
            blocker = _parse_lease_busy_holder(raw)
    if blocker.get("kind") == "wait_budget_exceeded":
        detail = "wait budget exceeded before lease acquire"
    elif blocker.get("holder_verified"):
        holder = str(blocker.get("holder_owner") or "")
        if blocker.get("cas_contended"):
            detail = f"held by {holder} (cas_contended)"
        else:
            mode = str(blocker.get("holder_mode") or "")
            expires_at = str(blocker.get("holder_expires_at") or "")
            detail = f"held by {holder} ({mode}) until {expires_at}"
    elif blocker.get("cas_contended"):
        detail = "environment lease busy (holder unverified, cas_contended)"
    else:
        detail = "environment lease busy (holder unverified)"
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
    allowed_repositories: set[str] | frozenset[str] | None = None,
    server_url: str = DEFAULT_GITHUB_SERVER_URL,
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
    steady_outcome = (step_outcomes.get("steady_check") or "").strip().lower()
    profile_outcomes = [
        (step_outcomes.get(step_id) or "").strip().lower()
        for step_id in STEP_PROFILES
        if step_id in step_outcomes
    ]
    verified_preflight_skip = (
        "lease" in step_outcomes
        and lease_outcome == "skipped"
        and broker_preflight_outcome == "success"
        and proof_ok
    )
    emit_refresh_execution_check = bool(
        profile_outcomes
        and all(o == "skipped" for o in profile_outcomes)
        and steady_outcome == "skipped"
        and not verified_preflight_skip
    )

    if "broker_preflight" in step_outcomes:
        bp_ok = broker_preflight_outcome in OK_STEP_OUTCOMES
        bp_reason = (
            proof_summary
            if (broker_preflight_outcome == "success" and proof_ok)
            else (reasons.get("broker_preflight", "") if bp_ok else "step outcome is not success/skipped")
        )
        add("step", "Check broker completion before acquiring lease", broker_preflight_outcome or "unknown", bp_reason, bp_ok)

    lease_receipt: dict[str, Any] | None = None
    lease_summary_reason = ""
    if "lease" in step_outcomes:
        lease_reason = reasons.get("lease", "").strip()
        lease_ok = lease_outcome == "success" or verified_preflight_skip
        if not lease_ok:
            lease_receipt = validate_lease_outcome_payload(
                _read_json(outcomes_dir / "tw-refresh-outcome.json"),
                allowed_repositories=allowed_repositories,
                server_url=server_url,
            )
            if lease_receipt is not None:
                lease_summary_reason = _format_lease_outcome_summary_reason(lease_receipt)
        if verified_preflight_skip:
            lease_reason = f"{lease_reason}; {proof_summary}" if lease_reason else proof_summary
        elif not lease_ok:
            if lease_outcome == "skipped":
                if lease_receipt is not None:
                    step_note = (
                        f"lease skipped (exit {lease_receipt['exit_code']})"
                        if emit_refresh_execution_check
                        else lease_summary_reason
                    )
                    lease_reason = f"{lease_reason}; {step_note}" if lease_reason else step_note
                else:
                    suffix = "broker completion proof missing or invalid; no data written and source freshness unverified"
                    lease_reason = (
                        f"{lease_reason}; {suffix}"
                        if lease_reason
                        else "lease skipped without verified broker completion proof; no data written and source freshness unverified"
                    )
            elif not lease_reason:
                if lease_receipt is not None:
                    lease_reason = (
                        f"lease not acquired (exit {lease_receipt['exit_code']})"
                        if emit_refresh_execution_check
                        else lease_summary_reason
                    )
                else:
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

    if emit_refresh_execution_check:
        if lease_receipt is not None:
            add(
                "check",
                "refresh_execution",
                lease_receipt["status"],
                lease_summary_reason,
                False,
            )
        else:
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
from services.source_ingestion.chip_publication_schedule import governed_chip_session_day as session_day
from services.source_ingestion.connectors.finmind_taiwan import latest_published_broker_session
from services.source_ingestion.finmind_broker_backfill import oldest_pending_broker_session, verify_whole_market_session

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
    parser.add_argument("--outcome-out", type=Path, default=None)
    parser.add_argument("--run-id", default="")
    parser.add_argument("--run-attempt", default="")
    parser.add_argument("--repository", default="")
    parser.add_argument("--run-url", default="")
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
            outcome_out=args.outcome_out,
            run_id=args.run_id or os.environ.get("GITHUB_RUN_ID", ""),
            run_attempt=args.run_attempt or os.environ.get("GITHUB_RUN_ATTEMPT", ""),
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
            server_url = os.environ.get("GITHUB_SERVER_URL") or DEFAULT_GITHUB_SERVER_URL
            repo = args.repository or os.environ.get("GITHUB_REPOSITORY", "")
            allowed_repos = _trusted_lease_repositories(repo, args.lease_repository)
            current_run = _build_current_run_identity(
                repository=repo,
                run_id=args.run_id or os.environ.get("GITHUB_RUN_ID", ""),
                run_attempt=args.run_attempt or os.environ.get("GITHUB_RUN_ATTEMPT", ""),
                run_url=args.run_url or args.lease_run_url,
                lease_owner=args.lease_owner,
                allowed_repositories=allowed_repos,
                server_url=server_url,
            )
            payload = build_lease_outcome_payload(
                status="not_run",
                reason="broker_window_closed",
                exit_code=75,
                recorded_at=_current_utc_time(),
                schedule=args.broker_lease_window,
                wait_seconds_budget=0,
                poll_seconds=DEDICATED_BROKER_LEASE_POLL_SECONDS,
                elapsed_wait_seconds=0,
                poll_count=0,
                sleep_count=0,
                acquire_attempts=0,
                current_run=current_run,
                blocker={"kind": "broker_window_closed"},
            )
            receipt = validate_lease_outcome_payload(
                payload,
                allowed_repositories=allowed_repos,
                server_url=server_url,
            )
            if receipt is None:
                raise ValueError("invalid generated lease outcome receipt for broker_window_closed")
            if args.outcome_out is not None:
                write_lease_outcome(args.outcome_out, receipt)
            print(format_lease_outcome_step_summary(receipt, allowed_repositories=allowed_repos, server_url=server_url))
            return receipt["exit_code"]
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
        allowed_repositories=_trusted_lease_repositories(os.environ.get("GITHUB_REPOSITORY", "")),
        server_url=os.environ.get("GITHUB_SERVER_URL") or DEFAULT_GITHUB_SERVER_URL,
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
