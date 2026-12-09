#!/usr/bin/env python3
"""Reconcile the two protected dev tips through the existing release workflow."""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

if __package__:
    from .cross_repo_release_controller import ControllerError, GitHubClient, fetch_url_json
else:
    from cross_repo_release_controller import ControllerError, GitHubClient, fetch_url_json

BACKEND = "ajoe734/pantheon"
FRONTEND = "ajoe734/execute-plans"
DEPLOY = "nonprod-deploy.yml"
DEPLOY_WORKFLOW_PATH = ".github/workflows/nonprod-deploy.yml"
COMPENSATE_SCRIPT_PATH = "scripts/compensate_cross_repo_release.sh"
LEASE_CONTROLLER_CHECKOUT_STEP = "Checkout pinned lease controller"
WORKFLOW_LEASE_CONTROLLER_ENV = "DEV_LEASE_CONTROLLER_SHA"
_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_YAML_BLOCK_SCALAR = re.compile(r":\s*[|>][+-]?\d*(?:\s+#.*)?$")
_WORKFLOW_ENV_EXPR = re.compile(r"^\$\{\{\s*env\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}$")
_COMPENSATE_PIN = re.compile(r"^\s*(?:export\s+)?PINNED_LEASE_CONTROLLER_SHA\s*=\s*(.+?)\s*$")
# Frontend only (DEV-PAIR-FE-CANDIDATE-GATE-GREEN-20261130): a frontend commit also needs its
# newest dev push run of this workflow to be completed/success, read as GitHub reports it (the
# latest attempt). Job and step names are never read: the gate's hosted BFF identity stability
# check is part of that conclusion, so a gate run that overlapped a deploy is skipped and a
# rerun of that gate run makes the commit eligible again.
FRONTEND_GATE = "pantheon-integration-gate.yml"
ACTIVE = ("in_progress", "queued", "waiting", "pending", "requested")
FAILED = ("failure", "timed_out")
LEASE_STEP = "Acquire shared dev environment lease"
# Runs after the candidate stack is up (post-switch), so its failure is compensated like
# any other post-switch failure and is deliberately not a pre-mutation step.
MARKET_REFRESH_STEP = "Refresh Taiwan market session under lease after candidate stack deploy"
PRE_MUTATION_STEPS = frozenset({LEASE_STEP})
CLOSEOUT_REPORT_PATHS = frozenset({
    "docs/deployment/latest-dev-six-area-closure.md",
    "docs/deployment/evidence/DEV-SIX-AREA-HOSTED-CLOSEOUT-20261002/evidence.json",
    "docs/deployment/evidence/DEV-SIX-AREA-HOSTED-CLOSEOUT-20261002/source-delivery-ledger.json",
})
# CI-READER-GUARD-ADVISORY-FAIL-OPEN-20261202: the build-input reader guard step runs
# advisory (continue-on-error: true) in Smoke acceptance. GitHub Actions reports a
# continue-on-error step's conclusion as "success" in /actions/runs/{id}/jobs even when
# it exits non-zero; the real outcome is carried by the Smoke acceptance check-run
# annotations (annotation_level == "failure"). GitHub caps job annotations at 50, so a
# response at or above that cap may be truncated and fails open (no skip).
READER_GUARD_JOB = "Smoke acceptance"
READER_GUARD_STEP = "Build-input reader inventory guard"
MAX_CHECK_RUN_ANNOTATIONS = 50
SKIP_BASIS_AUDIT_FREE = "audit_free_tooling_or_operations_markdown"
SKIP_BASIS_AUDIT_MATCHED = "reader_audit_matched"


# The one rule for "this path is not a release build input". Conservative on purpose:
# every Dockerfile does `COPY . ...` (build context is the repo root), so a path only
# qualifies when it is in .dockerignore or when no runtime code, compose file or deploy
# script reads it. The inventoried test/evidence exceptions below retain real readers.
# docs/ as a whole does NOT qualify: services read docs/contracts,
# docs/deployment/loop-catalog.registry.json, docs/deployment/evidence/**, docs/04,
# docs/research/notes and more. See docs/deployment/evidence/DEV-DEPLOY-SKIP-NON-RUNTIME-CHANGES-20261117.
NON_BUILD_INPUT_PREFIXES = (".orchestrator/", "ai-task-archive/")  # both in .dockerignore
NON_BUILD_INPUT_MARKDOWN_PREFIXES = ("docs/operations/", "docs/reviews/")  # referenced as strings only

# Actual reader coverage, inventoried before adding the test/evidence exclusions:
# docs/deployment/evidence/DEV-DEPLOY-SKIP-TEST-EVIDENCE-ONLY-20261201/build-input-inventory.json.
# A trailing slash is a package/evidence prefix; other entries are exact files.
# Source Ingest hashes its Python test files at runtime. Registry's smoke utility
# imports a Governance test. Keep both, plus runtime/configuration-named evidence.
RETAINED_BUILD_INPUTS = (
    "services/source_ingestion/",
    "services/governance/test_approval_authority.py",
    "docs/deployment/evidence/ep5-broker-tw-002/",
    "docs/deployment/evidence/RANKING-PNL-NORMALISATION-20261112/",
    "docs/deployment/evidence/lifecycle-projector/LIFECYCLE-PROJ-CAPACITY-001/managed-runs/",
    "docs/deployment/evidence/ep5-human-gate-input/",
    "docs/deployment/evidence/execution-sandbox-canary-activation-ready/",
    "docs/deployment/evidence/PAPER-DRAWDOWN-CURRENT0040-CONFIG-20261021/",
    "docs/deployment/evidence/H12-DRAWDOWN-POLICY-CONFIG-20261025/",
    "docs/deployment/evidence/H12-4923-DRAWDOWN-POLICY-CONFIG-20261101/",
    "docs/deployment/evidence/PAPER-PERSONA-BASELINES-20261105/",
    "docs/deployment/evidence/PAPER-DRAWDOWN-REBASELINE-INSTRUMENT-CLASS-20261107/",
    "docs/deployment/evidence/PAPER-SUCCESSOR-BASELINES-20261108/",
    "docs/deployment/evidence/mgmt-ops-003-gap/gap-002/",
)


def is_non_build_input(path):
    if (not isinstance(path, str) or not path or path.startswith("/") or "\\" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))):
        return False
    if any(path.startswith(item) if item.endswith("/") else path == item
           for item in RETAINED_BUILD_INPUTS):
        return False
    if path in CLOSEOUT_REPORT_PATHS or path.startswith(NON_BUILD_INPUT_PREFIXES):
        return True
    if path.endswith(".md") and ("/" not in path or path.startswith(NON_BUILD_INPUT_MARKDOWN_PREFIXES)):
        return True
    parts = path.split("/")
    if path.startswith("docs/deployment/evidence/"):
        return True
    if len(parts) == 2 and parts[0] == "acceptance" and parts[-1].startswith("test_") and path.endswith(".py"):
        return True
    if parts[0] == "services" and len(parts) > 1 and (
        "tests" in parts[1:-1] or parts[-1] == "conftest.py"
        or (parts[-1].startswith("test_") and path.endswith(".py"))
    ):
        return True
    return False


def is_audit_free_input(path):
    """Non-build input whose skip does not need the reader audit: ignored tooling state
    (.dockerignore) or operations/reviews Markdown referenced only as strings. Root
    Markdown, docs/deployment and the retained inputs never qualify."""
    if not is_non_build_input(path):
        return False
    if path.startswith(NON_BUILD_INPUT_PREFIXES):
        return True
    return path.endswith(".md") and path.startswith(NON_BUILD_INPUT_MARKDOWN_PREFIXES)


def non_runtime_change_count(backend, base_sha, head_sha):
    summary = non_runtime_change_summary(backend, base_sha, head_sha)
    return None if summary is None else summary[0]


def non_runtime_change_summary(backend, base_sha, head_sha):
    """(changed file count, every path audit-free) or None; see non_runtime_change_count."""
    return _non_runtime_change_summary(backend, base_sha, head_sha)


def _non_runtime_change_summary(backend, base_sha, head_sha):
    """Number of changed files when every one is outside the release build inputs, else None
    (fail open: any doubt returns None so the release is dispatched as before)."""
    if not base_sha or not head_sha or base_sha == head_sha:
        return None
    try:
        comparison = backend.request("GET", f"/repos/{backend.repository}/compare/{base_sha}...{head_sha}")
    except Exception:
        return None
    if not isinstance(comparison, dict) or comparison.get("truncated"):
        return None
    if comparison.get("status") != "ahead" or comparison.get("behind_by", 0) != 0:
        return None
    ahead_by = comparison.get("ahead_by", comparison.get("total_commits"))
    total_commits = comparison.get("total_commits", ahead_by)
    if (type(ahead_by) is not int or type(total_commits) is not int
            or ahead_by <= 0 or total_commits != ahead_by):
        return None
    commits = comparison.get("commits")
    if commits is not None and (not isinstance(commits, list) or len(commits) != total_commits):
        return None
    files = comparison.get("files")
    if not isinstance(files, list) or not (1 <= len(files) < 300):
        return None
    if comparison.get("total_files") not in (None, len(files)):
        return None
    audit_free = True
    for item in files:
        if not isinstance(item, dict) or item.get("truncated"):
            return None
        status = item.get("status")
        if status not in {"added", "modified", "removed", "renamed"}:
            return None
        filename = item.get("filename")
        previous = item.get("previous_filename")
        if not is_non_build_input(filename):
            return None
        if status == "renamed" and not previous:
            return None
        if previous is not None and not is_non_build_input(previous):
            return None
        if not is_audit_free_input(filename) or (previous is not None and not is_audit_free_input(previous)):
            audit_free = False
    return len(files), audit_free


def closeout_reports_only(backend, base_sha, head_sha):
    return non_runtime_change_count(backend, base_sha, head_sha) is not None


# ---- quiet windows (DEV-DEPLOY-QUIET-WINDOWS-20261118) ----
# No release is dispatched while a window is open, nor when any part of the Root that can
# recreate, restart or rebuild hosted dev services or switch the served FE/BFF would land in one.
# A running release is never cancelled (busy() wins).
# The protected span runs from dispatch to the end of the Root's last such step
# (DEV-DEPLOY-QUIET-WINDOW-HOLD-COVERS-ROOT-SPAN-20261127). On 11/27 containers were recreated
# 42-62 min after dispatch (runner queue up to 21 min) and Admit/acceptance ran until about
# 2h45m, so the old 17-minute switch lead only covered the start. Those steps sit in all three
# Root jobs (deploy-dev, coordinate-dev-release, dev-acceptance-stage: its qualification lease
# is the last possible mutation), so a completed Root's created_at -> updated_at (queue time
# included) bounds the span from above; see the task evidence for the step list.
BACKEND_SWITCH_LEAD_MINUTES = 17  # legacy default lead for direct quiet_window_hold() callers
ROOT_SPAN_RECORDS = 10  # N: slowest of the last N completed dev Roots
# No record: 2h45m observed on 11/27 rounded up to 3h; the job timeouts (6h + 6h + 2h) would
# leave no weekday dispatch slot at all, so they are not used as the fallback.
ROOT_SPAN_FALLBACK_MINUTES = 180
DEFAULT_QUIET_WINDOWS = "mon-fri 00:30-05:30; daily 09:05-10:45"  # UTC: Taiwan session; persona daily cycle
QUIET_WINDOWS_VARIABLE = "DEV_DEPLOY_QUIET_WINDOWS"
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _parse_days(text):
    days = set()
    for part in text.split(","):
        part = part.strip().lower()
        if part == "daily":
            days.update(range(7))
        elif "-" in part:
            first, _, last = part.partition("-")
            if first not in _DAYS or last not in _DAYS or _DAYS.index(first) > _DAYS.index(last):
                raise ValueError(f"bad day range {part!r}")
            days.update(range(_DAYS.index(first), _DAYS.index(last) + 1))
        elif part in _DAYS:
            days.add(_DAYS.index(part))
        else:
            raise ValueError(f"bad day {part!r}")
    return frozenset(days)


def _parse_minute(text):
    match = _TIME.match(text.strip())
    if not match:
        raise ValueError(f"bad time {text!r}")
    return int(match.group(1)) * 60 + int(match.group(2))


def parse_quiet_windows(text):
    """'<days> HH:MM-HH:MM; ...' in UTC, days = daily | mon-fri | mon,wed. Raises ValueError.
    Returns [(days, start_minute, end_minute, label)]; a window never crosses midnight."""
    windows = []
    for entry in text.split(";"):
        entry = entry.strip()
        if not entry:
            continue
        days_text, _, span = entry.rpartition(" ")
        start_text, _, end_text = span.partition("-")
        if not days_text or not end_text:
            raise ValueError(f"bad window {entry!r}")
        start, end = _parse_minute(start_text), _parse_minute(end_text)
        if start >= end:
            raise ValueError(f"window {entry!r} must end after it starts (UTC, no midnight crossing)")
        windows.append((_parse_days(days_text), start, end, entry))
    if not windows:
        raise ValueError("no windows")
    return windows


def load_quiet_windows(value):
    """(windows, source). Unset or blank -> defaults; malformed -> defaults, flagged (fail closed)."""
    if value is None or not value.strip():
        return parse_quiet_windows(DEFAULT_QUIET_WINDOWS), "default"
    try:
        return parse_quiet_windows(value), "variable"
    except ValueError as exc:
        return parse_quiet_windows(DEFAULT_QUIET_WINDOWS), f"malformed_defaults_used: {exc}"


def _open_window(windows, instant):
    minute = instant.hour * 60 + instant.minute
    for days, start, end, label in windows:
        if instant.weekday() in days and start <= minute < end:
            return label, instant.replace(hour=end // 60, minute=end % 60, second=0, microsecond=0)
    return None


def _parse_instant(text):
    if not isinstance(text, str) or not text:
        raise ValueError("missing timestamp")
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def root_span(backend, records=ROOT_SPAN_RECORDS, fallback=ROOT_SPAN_FALLBACK_MINUTES):
    """(minutes, source) of the slowest of the last `records` completed first-attempt dev Roots,
    measured dispatch (created_at, so runner queue time counts) to completion (updated_at).
    One GitHub read. No completed record -> fallback. Records whose timestamps cannot be read
    are skipped and counted in the source; when none is readable, or the list itself is
    unreadable, -> (None, 'unavailable: ...'), which holds fail-closed."""
    try:
        listed = runs(backend, DEPLOY, event="workflow_dispatch")
        if not isinstance(listed, list):
            raise ValueError("workflow_runs is not a list")
    except Exception as exc:
        return None, f"unavailable: {exc}"
    roots = [run for run in listed if isinstance(run, dict)
             and str(run.get("display_title", "")).startswith("Dev release ")
             and run.get("status") == "completed" and run.get("run_attempt", 1) == 1
             and type(run.get("id")) is int]
    roots = sorted(roots, key=lambda run: run["id"], reverse=True)[:records]
    if not roots:
        return fallback, f"fallback: no completed dev Root record ({fallback} min)"
    spans, unreadable = [], 0
    for run in roots:
        try:
            minutes = (_parse_instant(run.get("updated_at")) - _parse_instant(run.get("created_at"))).total_seconds() / 60
            if minutes < 0:
                raise ValueError("negative span")
            spans.append((-(-int(minutes * 60) // 60), run["id"]))
        except (ValueError, TypeError, OverflowError):
            unreadable += 1
    if not spans:
        return None, f"unavailable: none of the last {len(roots)} completed dev Roots has readable timestamps"
    minutes, run_id = max(spans, key=lambda item: item[0])
    note = f"; {unreadable} record(s) with unreadable timestamps skipped" if unreadable else ""
    return minutes, f"recorded: slowest of last {len(roots)} completed dev Roots (run {run_id}){note}"


def quiet_window_hold(windows, now, lead_minutes=BACKEND_SWITCH_LEAD_MINUTES, span_source=None):
    """None when a dispatch at `now` is allowed; else why it is held and the first allowed minute.
    Every minute from dispatch to dispatch + lead_minutes must be outside windows. With
    span_source (the Root span from root_span()) the decision names the span and its source;
    a span of None holds fail-closed."""
    now = now.astimezone(timezone.utc).replace(second=0, microsecond=0) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    if lead_minutes is None:
        return {"reason": "root_span_unavailable", "window": None, "window_ends_at": None,
                "dispatch_allowed_from": None, "root_span_minutes": None, "root_span_source": span_source}

    def blocking(at):
        for offset in range(lead_minutes + 1):
            hit = _open_window(windows, at + timedelta(minutes=offset))
            if hit:
                return offset, hit
        return None

    first = blocking(now)
    if not first:
        return None
    offset, (label, ends) = first
    # Every dispatch before the end of a window the span hits still reaches into that window
    # (it starts before the end, and its span ends no earlier than the hit minute), so the next
    # candidate is that end. Each jump passes one window instance; 8 days bounds the search.
    resume, hit, limit = now, first, now + timedelta(days=8)
    while hit and resume <= limit:
        resume = hit[1][1]
        hit = blocking(resume)
    if offset == 0:
        reason = "dispatch_inside_window"
    else:
        reason = "backend_switch_inside_window" if span_source is None else "root_span_inside_window"
    decision = {
        "reason": reason, "window": label, "window_ends_at": ends.strftime("%Y-%m-%dT%H:%MZ"),
        "dispatch_allowed_from": None if hit else resume.strftime("%Y-%m-%dT%H:%MZ"),
    }
    if span_source is None:
        decision["backend_switch_lead_minutes"] = lead_minutes
    else:
        decision.update(root_span_minutes=lead_minutes, root_span_source=span_source)
    return decision


def pair_title(backend_sha, frontend_sha):
    # Mirrors the dev run-name in nonprod-deploy.yml; both SHAs identify the pair.
    return f"Dev release {backend_sha} + {frontend_sha}"


def drill_title(backend_sha, frontend_sha):
    # Mirrors the compensation drill run-name; it must never equal pair_title so a
    # failed drill is not counted as a failed attempt of the pair.
    return f"Dev compensation drill {backend_sha} + {frontend_sha}"


def runs(client, workflow, **filters):
    query = urlencode({"branch": "dev", "per_page": 100, **filters})
    return client.request("GET", f"/repos/{client.repository}/actions/workflows/{workflow}/runs?{query}")["workflow_runs"]


def busy(backend, frontend):
    for client, workflow in ((backend, DEPLOY), (frontend, "pantheon-dev-fe-deploy.yml")):
        for status in ACTIVE:
            active = runs(client, workflow, status=status)
            if active:
                return active[0]["html_url"]
    return None


def ci_passed(client, sha):
    candidates = runs(client, "branch-ci.yml", event="push", head_sha=sha)
    # Only the latest attempt for this exact protected-branch commit counts.
    if not candidates:
        return False
    run = max(candidates, key=lambda item: item["id"])
    return _green(run, sha)


def _green(run, sha=None):
    return (run.get("head_branch") == "dev" and run.get("event") == "push"
            and run.get("status") == "completed" and run.get("conclusion") == "success"
            and bool(run.get("head_sha")) and (sha is None or run.get("head_sha") == sha))


def _compare_status(client, base, head):
    try:
        payload = client.request("GET", f"/repos/{client.repository}/compare/{base}...{head}")
    except Exception:
        return None
    return payload.get("status") if isinstance(payload, dict) else None


def on_dev(client, sha, tip):
    """sha is the tip or an ancestor of it (never a commit that is not on dev)."""
    return sha == tip or _compare_status(client, sha, tip) in {"identical", "ahead"}


MAX_CANDIDATES = 30


def newest_by_sha(run_list):
    """{sha: newest (highest id) dev push run} for one workflow's run list."""
    newest = {}
    for run in run_list:
        if (not isinstance(run, dict) or run.get("head_branch") != "dev" or run.get("event") != "push"
                or not run.get("head_sha") or type(run.get("id")) is not int):
            continue
        if run["head_sha"] not in newest or run["id"] > newest[run["head_sha"]]["id"]:
            newest[run["head_sha"]] = run
    return newest


def newest_gate_runs(client, workflow):
    """{sha: newest dev push run of workflow} from one list read. A rerun keeps its run id and
    GitHub reports the latest attempt's status/conclusion on it, so a rerun decides."""
    return newest_by_sha(runs(client, workflow, event="push"))


def gate_skip(sha, gate_run):
    """None when the commit's newest dev push gate run succeeded; else the skip record."""
    if gate_run is None:
        return {"frontend_sha": sha, "gate_run_id": None, "gate_status": "missing", "gate_conclusion": None}
    if gate_run.get("status") == "completed" and gate_run.get("conclusion") == "success":
        return None
    return {"frontend_sha": sha, "gate_run_id": gate_run.get("id"),
            "gate_status": gate_run.get("status"), "gate_conclusion": gate_run.get("conclusion"),
            "gate_run_url": gate_run.get("html_url")}


def newest_green_candidate(client, tip, served, gate=None, skips=None):
    """Newest commit with a successful dev push Branch CI run that is on dev and ahead of served.

    With gate (the frontend only) the commit also needs its newest dev push run of that
    workflow completed with conclusion success; otherwise it is skipped, appended to skips,
    and the search continues with the next older commit. One extra list read per call.
    With gate the commit's newest dev push Branch CI run must itself be green: an older
    successful run of the same commit does not outvote a newer failed one. The backend
    (gate=None) keeps reading any successful Branch CI run as before.
    Returns None when no such commit exists (including when served is already the newest).
    """
    ci_runs = runs(client, "branch-ci.yml", event="push")
    if gate:
        ci_runs = list(newest_by_sha(ci_runs).values())
    green = [run for run in ci_runs if _green(run)]
    gate_runs = None
    seen = set()
    for run in sorted(green, key=lambda item: item["id"], reverse=True)[:MAX_CANDIDATES]:
        sha = run["head_sha"]
        if sha in seen:
            continue
        seen.add(sha)
        if sha == served:
            return None  # everything older than the served commit is not ahead of it
        if not on_dev(client, sha, tip):
            continue
        if sha != tip and served and _compare_status(client, served, sha) != "ahead":
            continue
        if gate:
            if gate_runs is None:
                gate_runs = newest_gate_runs(client, gate)
            skip = gate_skip(sha, gate_runs.get(sha))
            if skip:
                if skips is not None:
                    skips.append(skip)
                continue
        return sha
    return None


def lost_lease_race(backend, run_id):
    # Without the lease, or when the market session cannot be proven before mutation,
    # no later step touches the VM, so the pair was never tried.
    jobs = backend.request("GET", f"/repos/{backend.repository}/actions/runs/{run_id}/jobs?per_page=100")["jobs"]
    return any(step.get("name") in PRE_MUTATION_STEPS and step.get("conclusion") == "failure"
               for job in jobs for step in job.get("steps") or [])


def candidate_reader_audit(backend, sha):
    """Verify the build-input reader guard matched on `sha`'s dev push Branch CI run.

    Fail open: returns {"matched": True, ...} only when the exact candidate's newest
    dev push Branch CI run is completed/success, its Smoke acceptance job ran on that
    exact head_sha with the guard step completed/success, and the job's check-run
    annotations contain no failure annotation (GitHub reports continue-on-error step
    conclusions as "success", while failure annotations carry the real outcome).
    Any missing, failed, ambiguous, truncated, or unreadable result returns
    {"matched": False, ...} so the selector does not skip the release.
    """
    record = {
        "matched": False,
        "reason": "unknown",
        "commit_sha": sha,
        "run_id": None,
        "job_id": None,
        "detail": None,
    }
    if not isinstance(sha, str) or not sha:
        return {**record, "reason": "invalid_commit_sha"}
    try:
        listed = runs(backend, "branch-ci.yml", event="push", head_sha=sha)
    except Exception as exc:
        return {**record, "reason": "unreadable_runs", "detail": str(exc)}
    if not isinstance(listed, list):
        return {**record, "reason": "unreadable_runs", "detail": "workflow_runs is not a list"}
    matching = [
        run for run in listed
        if isinstance(run, dict)
        and run.get("head_branch") == "dev"
        and run.get("event") == "push"
        and run.get("head_sha") == sha
        and type(run.get("id")) is int
    ]
    if not matching:
        return {**record, "reason": "branch_ci_run_missing"}
    latest = max(matching, key=lambda item: item["id"])
    record["run_id"] = latest["id"]
    if not _green(latest, sha):
        return {
            **record,
            "reason": "branch_ci_run_not_green",
            "detail": f"{latest.get('status')}/{latest.get('conclusion')}",
        }
    try:
        jobs_payload = backend.request(
            "GET", f"/repos/{backend.repository}/actions/runs/{latest['id']}/jobs?per_page=100"
        )
    except Exception as exc:
        return {**record, "reason": "unreadable_jobs", "detail": str(exc)}
    if not isinstance(jobs_payload, dict) or not isinstance(jobs_payload.get("jobs"), list):
        return {**record, "reason": "unreadable_jobs", "detail": "jobs response malformed"}
    jobs = jobs_payload["jobs"]
    total_count = jobs_payload.get("total_count")
    if (type(total_count) is int and total_count > len(jobs)) or len(jobs) >= 100:
        return {**record, "reason": "jobs_list_truncated", "detail": f"returned {len(jobs)} of {total_count}"}
    smoke_jobs = [job for job in jobs if isinstance(job, dict) and job.get("name") == READER_GUARD_JOB]
    if len(smoke_jobs) != 1:
        return {
            **record,
            "reason": "smoke_job_missing" if not smoke_jobs else "multiple_smoke_jobs",
            "detail": f"found {len(smoke_jobs)} {READER_GUARD_JOB!r} job(s)",
        }
    smoke = smoke_jobs[0]
    job_id = smoke.get("id")
    if type(job_id) is not int:
        return {**record, "reason": "smoke_job_missing_id"}
    record["job_id"] = job_id
    if smoke.get("head_sha") != sha:
        return {
            **record,
            "reason": "smoke_job_commit_mismatch",
            "detail": f"job head_sha={smoke.get('head_sha')!r} != {sha!r}",
        }
    if smoke.get("run_id") not in (None, latest["id"]):
        return {
            **record,
            "reason": "smoke_job_run_mismatch",
            "detail": f"job run_id={smoke.get('run_id')!r} != {latest['id']!r}",
        }
    if smoke.get("head_branch") not in (None, "dev"):
        return {
            **record,
            "reason": "smoke_job_branch_mismatch",
            "detail": f"job head_branch={smoke.get('head_branch')!r}",
        }
    if smoke.get("status") != "completed" or smoke.get("conclusion") != "success":
        return {
            **record,
            "reason": "smoke_job_not_success",
            "detail": f"{smoke.get('status')}/{smoke.get('conclusion')}",
        }
    steps = smoke.get("steps")
    if not isinstance(steps, list):
        return {**record, "reason": "smoke_job_steps_missing"}
    guard_steps = [step for step in steps if isinstance(step, dict) and step.get("name") == READER_GUARD_STEP]
    if len(guard_steps) != 1:
        return {
            **record,
            "reason": "guard_step_missing" if not guard_steps else "multiple_guard_steps",
            "detail": f"found {len(guard_steps)} {READER_GUARD_STEP!r} step(s)",
        }
    guard = guard_steps[0]
    if guard.get("status") != "completed" or guard.get("conclusion") != "success":
        return {
            **record,
            "reason": "guard_step_not_success",
            "detail": f"{guard.get('status')}/{guard.get('conclusion')}",
        }
    try:
        annotations = backend.request(
            "GET", f"/repos/{backend.repository}/check-runs/{job_id}/annotations?per_page=100"
        )
    except Exception as exc:
        return {**record, "reason": "unreadable_annotations", "detail": str(exc)}
    if not isinstance(annotations, list):
        return {**record, "reason": "unreadable_annotations", "detail": "annotations response is not a list"}
    if len(annotations) >= MAX_CHECK_RUN_ANNOTATIONS:
        return {
            **record,
            "reason": "annotations_possibly_truncated",
            "detail": f"returned {len(annotations)} annotations (cap {MAX_CHECK_RUN_ANNOTATIONS})",
        }
    for ann in annotations:
        if not isinstance(ann, dict):
            return {**record, "reason": "unreadable_annotations", "detail": "malformed annotation entry"}
        if ann.get("annotation_level") == "failure":
            title = str(ann.get("title") or "")
            message = str(ann.get("message") or "")
            if title == READER_GUARD_STEP or READER_GUARD_STEP in message:
                return {**record, "reason": "guard_failed", "detail": message or title}
    for ann in annotations:
        if ann.get("annotation_level") == "failure":
            title = str(ann.get("title") or "")
            message = str(ann.get("message") or "")
            detail = f"{title}: {message}" if title and message else (message or title or "failure annotation")
            return {**record, "reason": "smoke_job_failure_annotation", "detail": detail}
    return {**record, "matched": True, "reason": "matched"}


def failed_pair_run(backend, backend_sha, frontend_sha):
    attempts = [run for run in runs(backend, DEPLOY, event="workflow_dispatch")
                if run.get("display_title") == pair_title(backend_sha, frontend_sha)
                and run.get("status") == "completed"]
    if not attempts:
        return None
    # Only the latest attempt counts: a cancelled, lease-starved or later
    # successful attempt leaves the pair eligible, and a new merge on either
    # dev tip is a new pair.
    latest = max(attempts, key=lambda item: item["id"])
    if latest.get("conclusion") not in FAILED or lost_lease_race(backend, latest["id"]):
        return None
    return latest["html_url"]


def inspect_pair(backend, frontend, *, fe_url, bff_url, fetch=fetch_url_json):
    active_url = busy(backend, frontend)
    if active_url:
        return {"state": "deployment_in_progress", "run_url": active_url}
    backend_sha, frontend_sha = backend.get_ref("dev"), frontend.get_ref("dev")
    result = {"backend_sha": backend_sha, "frontend_sha": frontend_sha}
    # backend_sha/frontend_sha are replaced by the selected candidates below.
    manifest = fetch(f"{fe_url.rstrip('/')}/deployment.json")
    version = fetch(f"{bff_url.rstrip('/')}/bff/version")
    if (manifest.get("app") != "execute-plans"
            or manifest.get("repository") != FRONTEND
            or manifest.get("sourceBranch") != "dev"
            or manifest.get("deploymentState") not in {"accepted", "functional-accepted"}
            or not manifest.get("releaseAdmission")):
        raise ControllerError("hosted baseline is not an accepted exact pair; inspect/restore it before automatic deployment")
    profile = manifest.get("deploymentProfile") or manifest.get("profile")
    if profile not in {"read-only", "operator-live"}:
        return {**result, "state": "waiting_for_persistent_profile"}
    # Preserve the existing accepted dev profile, never enable a proof window.
    result["frontend_profile"] = profile
    mode = manifest.get("buildMode", {})
    posture = version.get("config_posture", {})
    if (mode.get("VITE_BFF_MODE") != "live" or mode.get("VITE_BFF_FALLBACK") != "strict"
            or mode.get("VITE_BFF_REAL_WRITES") != ("true" if profile == "operator-live" else "false")
            or mode.get("VITE_BFF_ALLOW_DEV_STUB_WRITES") != "false"
            or mode.get("VITE_BFF_EMBEDDED_BEARER_TOKEN") != "false"
            or posture.get("auth_mode") != "strict" or posture.get("auth_stub") is not False):
        raise ControllerError("hosted profile/auth posture is inconsistent; automatic deployment cannot authorize new write modes")
    served_backend = manifest.get("bffCommit")
    served_frontend = manifest.get("frontendSha")
    coherent_served = (
        isinstance(served_backend, str) and bool(served_backend)
        and isinstance(served_frontend, str) and bool(served_frontend)
        and version.get("source_commit_sha") == served_backend
        and (manifest["releaseAdmission"].get("backend") or {}).get("commitSha") == served_backend
        and (manifest["releaseAdmission"].get("frontend") or {}).get("commitSha") == served_frontend
    )
    gate_skips = []
    candidates = select_pair(backend, frontend, backend_sha, frontend_sha,
                             served_backend if coherent_served else None,
                             served_frontend if coherent_served else None,
                             frontend_gate_skips=gate_skips)
    candidate_backend, candidate_frontend = candidates
    if gate_skips:
        result["frontend_gate_skips"] = gate_skips
    result["tip_backend_sha"], result["tip_frontend_sha"] = backend_sha, frontend_sha
    pending = [client.repository for client, cand in ((backend, candidate_backend), (frontend, candidate_frontend))
               if not cand]
    if pending:
        return {**result, "state": "waiting_for_ci", "repositories": pending}
    result["backend_sha"], result["frontend_sha"] = candidate_backend, candidate_frontend
    result["served_backend"] = served_backend if coherent_served else None
    result["served_frontend"] = served_frontend if coherent_served else None
    if coherent_served and served_frontend == candidate_frontend and served_backend == candidate_backend:
        if candidate_backend == backend_sha and candidate_frontend == frontend_sha:
            return {**result, "state": "up_to_date"}
        # Nothing green is newer than what is served; the tips are still being tested.
        return {**result, "state": "waiting_for_ci", "repositories": [
            client.repository for client, cand, tip in (
                (backend, candidate_backend, backend_sha), (frontend, candidate_frontend, frontend_sha))
            if cand != tip]}
    if (coherent_served and served_frontend == candidate_frontend
            and (summary := non_runtime_change_summary(backend, served_backend, candidate_backend)) is not None):
        skipped, audit_free = summary
        if audit_free:
            return {
                **result,
                "served_backend_sha": served_backend,
                "changed_file_count": skipped,
                "skip_basis": SKIP_BASIS_AUDIT_FREE,
                "state": "report_only_no_deploy",
            }
        audit = candidate_reader_audit(backend, candidate_backend)
        result["reader_audit"] = audit
        if audit["matched"]:
            return {
                **result,
                "served_backend_sha": served_backend,
                "changed_file_count": skipped,
                "skip_basis": SKIP_BASIS_AUDIT_MATCHED,
                "state": "report_only_no_deploy",
            }
        result["non_build_input_changed_file_count"] = skipped
    failed_url = failed_pair_run(backend, candidate_backend, candidate_frontend)
    if failed_url:
        return {**result, "state": "failed_pair_not_retried", "run_url": failed_url}
    return {**result, "state": "ready"}


def select_pair(backend, frontend, backend_tip, frontend_tip, served_backend, served_frontend,
                frontend_gate_skips=None):
    """Per repository: the newest green commit ahead of served, else the served commit itself
    while it is still on dev (so the other repository can move alone), else None. A frontend
    commit is green only when its dev push integration gate is green too; the backend never
    reads the gate. Frontend commits skipped for their gate are appended to frontend_gate_skips
    with the frontend commit selected instead."""
    picked = []
    skips = []
    for client, tip, served, gate in ((backend, backend_tip, served_backend, None),
                                      (frontend, frontend_tip, served_frontend, FRONTEND_GATE)):
        cand = newest_green_candidate(client, tip, served, gate=gate, skips=skips if gate else None)
        if cand is None and served and on_dev(client, served, tip) and served != tip:
            cand = served
        if cand is None and served == tip and served:
            cand = served
        picked.append(cand)
    if frontend_gate_skips is not None:
        for skip in skips:
            frontend_gate_skips.append({**skip, "selected_instead": picked[1],
                                        "selected_instead_is_served": bool(picked[1]) and picked[1] == served_frontend})
    return tuple(picked)


def merge_gate_skips(result, reselect_skips):
    """Keep every frontend gate skip either selection observed. A commit skipped again by the
    pre-dispatch re-selection carries that fresher record (gate state and selected_instead);
    those records are marked selection=pre_dispatch."""
    if not reselect_skips:
        return result
    fresh = {skip["frontend_sha"]: {**skip, "selection": "pre_dispatch"} for skip in reselect_skips}
    merged = [fresh.pop(skip["frontend_sha"], skip) for skip in result.get("frontend_gate_skips") or []]
    return {**result, "frontend_gate_skips": merged + list(fresh.values())}


def _unquote_scalar(raw):
    text = raw.strip()
    if not text:
        return ""
    if text[0] in {"'", '"'}:
        quote = text[0]
        end = text.find(quote, 1)
        if end == -1:
            raise ValueError(f"unterminated quote in {raw!r}")
        trailing = text[end + 1:].strip()
        if trailing and not trailing.startswith("#"):
            raise ValueError(f"unexpected trailing characters in {raw!r}")
        return text[1:end].strip()
    if "#" in text:
        text = text.split("#", 1)[0].strip()
    return text


def parse_workflow_top_level_env(text):
    """Extract top-level `env:` key/value mappings from a GitHub Actions workflow using stdlib only.
    Raises ValueError if the top-level `env:` section defines duplicate keys or invalid quotes."""
    if not isinstance(text, str) or not text:
        raise ValueError("workflow content is empty")
    lines = text.splitlines()
    env = {}
    i = 0
    block_indent = None
    in_env = False
    env_item_indent = None
    while i < len(lines):
        line = lines[i]
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if block_indent is not None:
            if stripped and indent <= block_indent:
                block_indent = None
            else:
                i += 1
                continue
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if in_env:
            if indent == 0:
                in_env = False
                env_item_indent = None
            else:
                if env_item_indent is None:
                    env_item_indent = indent
                if indent == env_item_indent:
                    kv = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$", line)
                    if kv:
                        key, raw_val = kv.group(1), kv.group(2)
                        if key in env:
                            raise ValueError(f"duplicate top-level env key {key!r}")
                        env[key] = _unquote_scalar(raw_val)
                if _YAML_BLOCK_SCALAR.search(line):
                    block_indent = indent
                i += 1
                continue
        if indent == 0 and re.match(r"^env:\s*(?:#.*)?$", line):
            in_env = True
            env_item_indent = None
            i += 1
            continue
        if _YAML_BLOCK_SCALAR.search(line):
            block_indent = indent
        i += 1
    return env


def parse_workflow_lease_controller_pins(text):
    """Extract every resolved 40-hex `with.ref` from every `Checkout pinned lease controller` step.
    Resolves `${{ env.DEV_LEASE_CONTROLLER_SHA }}` against the workflow's single top-level `env:`
    definition (and still accepts literal 40-hex refs for legacy workflows). Raises ValueError if
    none are found, the top-level pin is invalid, or any matching step lacks a single valid 40-hex ref."""
    top_env = parse_workflow_top_level_env(text)
    single_pin = top_env.get(WORKFLOW_LEASE_CONTROLLER_ENV)
    if single_pin is not None and not _SHA40.match(single_pin):
        raise ValueError(
            f"workflow top-level env {WORKFLOW_LEASE_CONTROLLER_ENV} is not a 40-hex SHA: {single_pin!r}"
        )
    lines = text.splitlines()
    pins = []
    i = 0
    block_indent = None
    while i < len(lines):
        line = lines[i]
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if block_indent is not None:
            if stripped and indent <= block_indent:
                block_indent = None
            else:
                i += 1
                continue
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        match = re.match(r"^(\s*)-\s+name:\s*(.*)$", line)
        if match:
            try:
                step_name = _unquote_scalar(match.group(2))
            except ValueError:
                step_name = ""
            if step_name == LEASE_CONTROLLER_CHECKOUT_STEP:
                step_indent = len(match.group(1))
                i += 1
                in_with = False
                with_indent = None
                step_refs = []
                while i < len(lines):
                    sub = lines[i]
                    sub_stripped = sub.lstrip(" ")
                    sub_indent = len(sub) - len(sub_stripped)
                    if not sub_stripped or sub_stripped.startswith("#"):
                        i += 1
                        continue
                    if sub_indent <= step_indent:
                        break
                    if in_with:
                        if sub_indent <= with_indent:
                            in_with = False
                        else:
                            ref_match = re.match(r"^\s*ref:\s*(.*)$", sub)
                            if ref_match:
                                raw_ref = _unquote_scalar(ref_match.group(1))
                                expr_match = _WORKFLOW_ENV_EXPR.match(raw_ref)
                                if expr_match:
                                    env_key = expr_match.group(1)
                                    if env_key != WORKFLOW_LEASE_CONTROLLER_ENV or single_pin is None:
                                        raise ValueError(
                                            f"{LEASE_CONTROLLER_CHECKOUT_STEP!r} step references "
                                            f"unresolved env {env_key!r}"
                                        )
                                    step_refs.append(single_pin)
                                else:
                                    step_refs.append(raw_ref)
                    if not in_with and re.match(r"^\s*with:\s*(?:#.*)?$", sub):
                        in_with = True
                        with_indent = sub_indent
                    i += 1
                if len(step_refs) != 1 or not _SHA40.match(step_refs[0]):
                    raise ValueError(
                        f"{LEASE_CONTROLLER_CHECKOUT_STEP!r} step has invalid ref(s): {step_refs!r}"
                    )
                pins.append(step_refs[0])
                continue
        if _YAML_BLOCK_SCALAR.search(line):
            block_indent = indent
        i += 1
    if not pins:
        raise ValueError(f"no {LEASE_CONTROLLER_CHECKOUT_STEP!r} step found")
    return pins


def parse_compensate_lease_controller_pin(text):
    """Extract the optional legacy 40-hex PINNED_LEASE_CONTROLLER_SHA assignment from
    scripts/compensate_cross_repo_release.sh. Returns None when the payload carries no own
    pin (modern single-source workflow-supplied pin). Raises ValueError if empty, duplicated,
    or not a 40-hex SHA."""
    if not isinstance(text, str) or not text:
        raise ValueError("compensate script content is empty")
    found = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _COMPENSATE_PIN.match(line)
        if match:
            found.append(_unquote_scalar(match.group(1)))
    if not found:
        return None
    if len(found) != 1 or not _SHA40.match(found[0]):
        raise ValueError(f"invalid PINNED_LEASE_CONTROLLER_SHA assignment(s): {found!r}")
    return found[0]


def _read_repo_file(client, path, ref):
    if not isinstance(ref, str) or not ref:
        raise ValueError(f"missing ref for {path}")
    query = urlencode({"ref": ref})
    payload = client.request("GET", f"/repos/{client.repository}/contents/{path}?{query}")
    if not isinstance(payload, dict) or payload.get("type") != "file":
        raise ValueError(f"{path}@{ref} contents response is not a file")
    if payload.get("encoding") != "base64":
        raise ValueError(f"{path}@{ref} contents encoding is {payload.get('encoding')!r}, expected 'base64'")
    encoded = payload.get("content")
    if not isinstance(encoded, str) or not encoded.strip():
        raise ValueError(f"{path}@{ref} contents payload is empty")
    try:
        raw = base64.b64decode("".join(encoded.split()), validate=True)
        return raw.decode("utf-8")
    except Exception as exc:
        raise ValueError(f"{path}@{ref} contents base64 decode failed: {exc}") from exc


def lease_controller_pin_hold(backend, candidate_sha, dev_tip_sha):
    """None when the workflow's Checkout pinned lease controller steps resolve to one 40-hex
    SHA and the candidate payload either carries no own PINNED_LEASE_CONTROLLER_SHA (modern
    single-source payload) or carries the same legacy pin; else the hold record (fail closed on
    legacy mismatch, disagreeing workflow refs, or unreadable/malformed pin).
    Makes two GitHub contents reads per dispatch tick (workflow at dev_tip_sha and compensate
    script at candidate_sha)."""
    errors = []
    workflow_pins = []
    workflow_pin = None
    try:
        workflow_pins = parse_workflow_lease_controller_pins(
            _read_repo_file(backend, DEPLOY_WORKFLOW_PATH, dev_tip_sha)
        )
        unique_workflow_pins = list(dict.fromkeys(workflow_pins))
        if len(unique_workflow_pins) == 1:
            workflow_pin = unique_workflow_pins[0]
        else:
            errors.append(
                f"{DEPLOY_WORKFLOW_PATH}@{dev_tip_sha} Checkout pinned lease controller refs disagree: "
                + ", ".join(unique_workflow_pins)
            )
    except Exception as exc:
        errors.append(f"workflow pin unreadable at {dev_tip_sha}: {exc}")

    candidate_pin = None
    candidate_pin_unreadable = False
    try:
        candidate_pin = parse_compensate_lease_controller_pin(
            _read_repo_file(backend, COMPENSATE_SCRIPT_PATH, candidate_sha)
        )
    except Exception as exc:
        candidate_pin_unreadable = True
        errors.append(f"candidate compensate pin unreadable at {candidate_sha}: {exc}")

    if not errors and workflow_pin is not None and not candidate_pin_unreadable:
        # Modern payloads carry no own pin and verify the workflow-supplied pin at runtime.
        if candidate_pin is None or candidate_pin == workflow_pin:
            return None

    if len(set(workflow_pins)) > 1:
        reason = "disagreeing_workflow_refs"
    elif workflow_pin is None or candidate_pin_unreadable:
        reason = "unreadable_lease_controller_pin"
    else:
        reason = "candidate_workflow_pin_mismatch"

    hold = {
        "reason": reason,
        "candidate_pin": candidate_pin,
        "workflow_pin": workflow_pin,
        "workflow_pins": workflow_pins,
        "dev_tip_sha": dev_tip_sha,
    }
    if errors:
        hold["pin_check_error"] = "; ".join(errors)
    return hold


def reconcile(backend, frontend, *, fe_url, bff_url, apply=False, fetch=fetch_url_json, sleep=time.sleep,
              quiet_windows=None, now=None):
    result = inspect_pair(backend, frontend, fe_url=fe_url, bff_url=bff_url, fetch=fetch)
    if result["state"] != "ready" or not apply:
        return result
    if quiet_windows:
        # The one extra GitHub read for the hold: the recorded Root span.
        span, span_source = root_span(backend)
        result.update(root_span_minutes=span, root_span_source=span_source)
        hold = quiet_window_hold(quiet_windows, now or datetime.now(timezone.utc),
                                 lead_minutes=span, span_source=span_source)
        if hold:
            # Nothing is queued: the next trigger or the fallback cron re-selects the newest green pair.
            return {**result, "state": "held_quiet_window", **hold}
    # A fresh read catches merges during CI/host checks. Admission in the child
    # checks again before any mutation; later merges belong to the next tick.
    # Re-select against the current tips: only a different (newer) selected pair, or a
    # candidate that is no longer on dev, supersedes; a tip moving past an unchanged
    # candidate does not.
    now_backend, now_frontend = backend.get_ref("dev"), frontend.get_ref("dev")
    reselect_skips = []
    reselected = select_pair(backend, frontend, now_backend, now_frontend,
                             result.get("served_backend"), result.get("served_frontend"),
                             frontend_gate_skips=reselect_skips)
    result = merge_gate_skips(result, reselect_skips)
    if reselected != (result["backend_sha"], result["frontend_sha"]):
        return {**result, "state": "superseded_before_dispatch"}
    active_url = busy(backend, frontend)
    if active_url:
        return {**result, "state": "deployment_in_progress", "run_url": active_url}
    pin_hold = lease_controller_pin_hold(backend, result["backend_sha"], now_backend)
    if pin_hold:
        return {**result, "state": "held_lease_controller_pin_mismatch", **pin_hold}
    previous_ids = {run["id"] for run in runs(backend, DEPLOY, event="workflow_dispatch")}
    backend.dispatch(DEPLOY, {
        "environment": "dev", "component": "root", "ref": result["backend_sha"],
        "frontend_sha": result["frontend_sha"], "frontend_ref": "dev",
        "frontend_profile": result["frontend_profile"], "dev_auth_profile": "strict",
        "allow_dirty": "false",
    }, ref="dev")
    expected_title = pair_title(result["backend_sha"], result["frontend_sha"])
    for _ in range(20):
        for run in runs(backend, DEPLOY, event="workflow_dispatch"):
            # workflow_dispatch head_sha is the dev tip at dispatch time, not the selected
            # backend, so the full-pair title and an unseen run id identify this dispatch.
            if run["id"] not in previous_ids and run.get("display_title") == expected_title:
                return {**result, "state": "dispatched", "run_url": run["html_url"]}
        sleep(3)
    raise ControllerError("dispatch sent but run could not be correlated; inspect Nonprod Deploy before retrying")


def summary_lines(result):
    """Deployed and acceptance are reported separately; acceptance is the verdict of the run's
    dev-acceptance-stage job, and a release is 'accepted' only when that verdict is 'passed'.
    Frontend commits skipped for their integration gate are listed first, whatever the state."""
    return frontend_gate_skip_lines(result) + reader_audit_lines(result) + _state_lines(result)


def reader_audit_lines(result):
    audit = result.get("reader_audit")
    if not isinstance(audit, dict) or audit.get("matched") is True:
        return ""
    where = []
    if audit.get("run_id") is not None:
        where.append(f"Branch CI run {audit['run_id']}")
    if audit.get("job_id") is not None:
        where.append(f"job {audit['job_id']}")
    location = f", {' '.join(where)}" if where else ""
    detail = f": {audit['detail']}" if audit.get("detail") else ""
    count = result.get("non_build_input_changed_file_count")
    files = f", {count} non-build-input file(s)" if count is not None else ""
    return (f"- reader audit did not match for backend {audit.get('commit_sha')} "
            f"({audit.get('reason')}{location}{detail}); "
            f"non-build-input skip disabled (fail open{files})\n")


def frontend_gate_skip_lines(result):
    lines = []
    for skip in result.get("frontend_gate_skips") or []:
        if skip.get("gate_run_id") is None:
            gate = f"no dev push `{FRONTEND_GATE}` run"
        else:
            gate = (f"`{FRONTEND_GATE}` run {skip.get('gate_run_id')} "
                    f"{skip.get('gate_status')}/{skip.get('gate_conclusion')}")
        instead = skip.get("selected_instead")
        if not instead:
            used = "no frontend commit selected"
        elif skip.get("selected_instead_is_served"):
            used = f"served frontend {instead} used"
        else:
            used = f"older frontend {instead} used"
        if skip.get("selection") == "pre_dispatch":
            used += " at pre-dispatch re-selection"
        lines.append(f"- frontend gate skip: frontend {skip.get('frontend_sha')} held back ({gate}); "
                     f"{used}; rerun that gate run to make the commit eligible\n")
    return "".join(lines)


def _state_lines(result):
    if result.get("state") == "report_only_no_deploy":
        audit = result.get("reader_audit")
        if isinstance(audit, dict) and audit.get("matched") is True:
            where = []
            if audit.get("run_id") is not None:
                where.append(f"Branch CI run {audit['run_id']}")
            if audit.get("job_id") is not None:
                where.append(f"job {audit['job_id']}")
            audit_note = f"; reader audit matched ({' '.join(where)})" if where else "; reader audit matched"
        else:
            audit_note = ""
        if result.get("skip_basis") == SKIP_BASIS_AUDIT_FREE:
            audit_note = f"; basis {SKIP_BASIS_AUDIT_FREE} (reader audit not consulted)"
        elif result.get("skip_basis"):
            audit_note += f"; basis {result['skip_basis']}"
        return (f"- skipped: no release build input changed ({result.get('changed_file_count')} file(s) between "
                f"served {result.get('served_backend_sha')} and {result.get('backend_sha')}{audit_note}); "
                "the commits stay merged and ride the next release that changes a build input\n")
    if result.get("state") == "held_quiet_window" and result.get("reason") == "root_span_unavailable":
        return (f"- held: Root span unknown ({result.get('root_span_source')}); no release dispatched (fail closed); "
                "the next trigger or hourly fallback retries; this is not a broken trigger\n")
    if result.get("state") == "held_quiet_window" and "root_span_minutes" in result:
        return (f"- held: quiet window `{result.get('window')}` ({result.get('reason')}); no release dispatched, "
                f"window ends {result.get('window_ends_at')}, dispatch allowed from {result.get('dispatch_allowed_from')} "
                f"(Root span {result.get('root_span_minutes')} min, {result.get('root_span_source')}); "
                "the next trigger or hourly fallback dispatches the newest green commit; this is not a broken trigger\n")
    if result.get("state") == "held_quiet_window":
        return (f"- held: quiet window `{result.get('window')}` ({result.get('reason')}); no release dispatched, "
                f"window ends {result.get('window_ends_at')}, dispatch allowed from {result.get('dispatch_allowed_from')} "
                f"(backend switch lead {result.get('backend_switch_lead_minutes')} min); "
                "the next trigger or hourly fallback dispatches the newest green commit; this is not a broken trigger\n")
    if result.get("state") == "held_lease_controller_pin_mismatch":
        workflow_pin = result.get("workflow_pin")
        if not workflow_pin and result.get("workflow_pins"):
            workflow_desc = f"disagreeing ({', '.join(result['workflow_pins'])})"
        else:
            workflow_desc = workflow_pin or "unreadable"
        candidate_pin = result.get("candidate_pin")
        if candidate_pin:
            candidate_desc = candidate_pin
        elif "candidate compensate pin unreadable" in str(result.get("pin_check_error") or ""):
            candidate_desc = "unreadable"
        else:
            candidate_desc = "none (workflow-supplied)"
        extra = ""
        if result.get("pin_check_error"):
            extra = f" ({result.get('pin_check_error')})"
        return (
            f"- held: lease controller pin mismatch ({result.get('reason')}): "
            f"candidate {result.get('backend_sha')} pins {candidate_desc}, "
            f"workflow at dev tip {result.get('dev_tip_sha')} pins {workflow_desc}{extra}; "
            "release is held until a green backend carries the workflow pin; "
            "the next trigger or hourly fallback retries; this is not a broken trigger\n"
        )
    if result.get("state") != "dispatched":
        return ""
    return ("- deployed: pending (follow run_url)\n"
            "- acceptance: pending (verdict of the run's `dev-acceptance-stage` job; "
            "never rolls back, never fails the run)\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fe-url", required=True)
    parser.add_argument("--bff-url", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        parser.error("GH_TOKEN is required")
    clients = [GitHubClient(api_url="https://api.github.com", token=token, repository=repo)
               for repo in (BACKEND, FRONTEND)]
    windows, windows_source = load_quiet_windows(os.environ.get(QUIET_WINDOWS_VARIABLE))
    try:
        result = reconcile(*clients, fe_url=args.fe_url, bff_url=args.bff_url, apply=args.apply,
                           quiet_windows=windows)
    except Exception as exc:
        result = {"state": "inspection_or_dispatch_failed", "reason": str(exc)}
    result["quiet_windows_source"] = windows_source
    print(json.dumps(result, indent=2))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as handle:
            handle.write("\n## Automatic dev pair check\n\n```json\n" + json.dumps(result, indent=2) + "\n```\n")
            handle.write(f"- state: {result['state']}\n")
            if windows_source.startswith("malformed"):
                handle.write(f"- WARNING: {QUIET_WINDOWS_VARIABLE} is malformed; default windows "
                             f"({DEFAULT_QUIET_WINDOWS}) are in force ({windows_source})\n")
            handle.write(summary_lines(result))
    return 1 if result["state"] == "inspection_or_dispatch_failed" else 0


if __name__ == "__main__":
    sys.exit(main())
