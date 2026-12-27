#!/usr/bin/env python3
"""Read-only estimator and inventory of local GitHub API usage.

Analyzes local Pantheon host logs and state files over a bounded window of at
least one hour without creating persistent files or logging credentials.

Sources analyzed (read-only):
  - ``<status_root>/.orchestrator/logs/auto-integrator-cron.log``
  - ``<status_root>/ai-activity-log.jsonl``
  - ``<dev_supervisor_state>/history.jsonl``
  - ``<status_root>/.orchestrator/logs/YYYYMMDDTHHMMSS*.log`` (executed commands only)
  - ``<rollout_state>/status.json`` and ``last-verified.json``
  - optional live ``gh api rate_limit`` snapshot (``--include-rate-limit``)

Never reads ``~/.config/gh/hosts.yml``, ``.env``, or credential files.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

MIN_WINDOW_SECONDS = 3600.0
DEFAULT_STATUS_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DEV_SUPERVISOR_STATE = Path.home() / ".local" / "state" / "development-supervisor"
DEFAULT_ROLLOUT_STATE = Path.home() / ".local" / "state" / "pantheon-native-rollout"
AUTO_INTEGRATOR_CRON_SECONDS = 300.0

SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"(?i)\bBearer\s+(?:'[^']+'|\"[^\"]+\"|[A-Za-z0-9._\-+/=]{12,})"),
    re.compile(
        r"(?i)(authorization\s*[:=]\s*)(?:token|bearer|basic)?\s*"
        r"(?:'[^']*'|\"[^\"]*\"|[^\s\"',;}]+)"
    ),
    re.compile(
        r"(?i)\b((?:GH_TOKEN|GITHUB_TOKEN|GITHUB_PAT|ACCESS_TOKEN|AUTH_TOKEN|API_TOKEN|TOKEN)\s*=\s*)"
        r"(?:'[^']*'|\"[^\"]*\"|[^\s\"';&|]+)"
    ),
)

_SAFE_ERROR_CATEGORIES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rate_limit", re.compile(r"rate.?limit|429|secondary|budget|quota", re.IGNORECASE)),
    ("timeout", re.compile(r"time.?out|timed\s+out|deadline", re.IGNORECASE)),
    ("unavailable", re.compile(r"unavailable|502|503|504|bad.?gateway|connection", re.IGNORECASE)),
    ("auth_error", re.compile(r"unauth|401|403|forbidden|credential|token", re.IGNORECASE)),
    ("not_found", re.compile(r"not.?found|404", re.IGNORECASE)),
    ("http_error", re.compile(r"\bhttp\b|\b5\d\d\b|\b4\d\d\b", re.IGNORECASE)),
)


def _classify_dev_supervisor_error(key: Any, value: Any) -> str:
    """Map raw history.github.errors entries strictly to safe enum categories."""
    combined = f"{key} {value}"
    for category, pattern in _SAFE_ERROR_CATEGORIES:
        if pattern.search(combined):
            return category
    return "other_error"

# Matches `gh <subcommand>` only at shell command start positions (including
# chained commands via &&, ||, ;, |, newline, $(, or backtick) and optional
# leading env assignments / env / timeout wrappers.
_GH_SUBCOMMANDS = (
    "api|pr|run|workflow|issue|repo|auth|status|release|cache|search|label"
)
_GH_CMD_RE = re.compile(
    r"(?:^|[;&|\n`]|\$\()\s*"
    r"(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S+)\s+)*"
    r"(?:(?:env|command|timeout(?:\s+-?\w+)*|nice(?:\s+-n\s*\d+)?)\s+)*"
    r"(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S+)\s+)*"
    r"(?:/[^\s;&|]*/)?gh\s+"
    rf"({_GH_SUBCOMMANDS})\b"
    r"(?:\s+([A-Za-z0-9_.:/\-]+))?"
)

_WORKER_LOG_RE = re.compile(
    r"^(\d{8}T\d{6})(?:\d+)?Z-([A-Za-z0-9_]+)-.+\.log$"
)
_EMBEDDED_UTC_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:Z| UTC)?")
_ISO_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}")
_RATE_LIMIT_RE = re.compile(r"API rate limit exceeded", re.IGNORECASE)

# Code-path model constants derived from current `origin/dev` (4ae1b11f63)
# auto_integrator.py / github_review_bridge.py / ai_status.py / followup.py.
# These are explicitly labeled as modeled estimates, not raw HTTP counters.
AUTO_INTEGRATOR_MODEL = {
    "pr_list_graphql": 1,
    "pr_view_graphql": 1,
    "enrich_is_required_graphql": 1,
    "gate_proof_tags_rest": 3,
    "gate_workflow_list_rest": 1,
    "gate_workflow_runs_rest": 1,
    "gate_dispatch_rest": 1,
    "merge_put_rest": 1,
}

AI_STATUS_EVENT_MODEL: dict[str, tuple[int, int]] = {
    # event_type: (estimated_rest_calls, estimated_graphql_calls)
    "handoff": (2, 2),
    "review_approved": (5, 2),
    "reopen": (4, 1),
    "done": (0, 1),
    "operator_accepted": (4, 1),
}

POLLING_SOURCES_AND_FOLLOWUP_PROPOSALS: list[dict[str, str]] = [
    {
        "source": "scripts/git/auto_integrator.py (cron */5)",
        "cadence": "every 5 min (12 runs/hr)",
        "api_type": "GraphQL + REST",
        "current_behavior": (
            "On 4ae1b11 each candidate calls gh pr list + gh pr view + GraphQL "
            "isRequired (when missing) every run; canonical gate wait re-reads "
            "3 proof tags + workflows list + workflow runs; merge path re-reads PR."
        ),
        "scope_status": "in_scope_this_task",
        "proposal": (
            "Keep gh pr list --json number (1 GraphQL pt) + gh pr view --json "
            "PR_DETAIL_FIELDS (1 GraphQL pt, paginated >100 contexts) on cache miss "
            "instead of 10-pt gh pr list --json PR_DETAIL_FIELDS; add targeted "
            "diagnostic-only isRequired enrichment (1 GraphQL pt only when needed), "
            "bounded ETag (304 Not Modified) cache for waiting PRs (0 GraphQL pts on "
            "hit), 6h workflow_id cache, approve-first proof-tag check, and uncached "
            "revalidate_before_merge."
        ),
    },
    {
        "source": "~/.local/share/development-supervisor/active/{followup.py,evidence.py,tooling_review.py,recovery_evidence.py}",
        "cadence": "every ~8-10 min (6-8 runs/hr, systemd dev-supervisor.service)",
        "api_type": "GraphQL + REST",
        "current_behavior": (
            "followup.read_pr runs gh pr view for each tracked PR (sometimes "
            "duplicates same PR in one cycle); evidence.py queries workflow runs, "
            "jobs, and artifacts; tooling_review.py queries commits/<sha>/pulls "
            "and reviews; recovery_evidence.py queries up to 8 linked PRs."
        ),
        "scope_status": "out_of_scope_followup",
        "proposal": (
            "Open a development-supervisor card to deduplicate PR reads per cycle, "
            "cache immutable completed workflow run/job results by (run_id, run_attempt), "
            "and use conditional REST GETs (If-None-Match) for open PR/run polling."
        ),
    },
    {
        "source": "Auto-workers (antigravity, antigravity2, codex, claude, claude2)",
        "cadence": "event-driven per dispatched task (~15-35 worker runs/hr under load)",
        "api_type": "GraphQL + REST",
        "current_behavior": (
            "Workers run ad-hoc gh pr view / gh pr checks / gh run list / gh api "
            "loops while polling CI and checking PR state."
        ),
        "scope_status": "out_of_scope_followup",
        "proposal": (
            "Open a worker-skills/guidance card to forbid tight gh polling loops, "
            "prefer single batched gh pr view --json calls, and expose cached CI/PR "
            "status from supervisor snapshots when workers wake up."
        ),
    },
    {
        "source": "scripts/git/github_review_bridge.py",
        "cadence": "event-driven on approve/reopen/auto-integrator self-heal",
        "api_type": "REST",
        "current_behavior": (
            "_canonical_review_gate_workflow_id fetches /actions/workflows?per_page=100 "
            "on every call; tag/review/workflow dispatch calls run uncached."
        ),
        "scope_status": "out_of_scope_followup",
        "proposal": (
            "Open a focused card (after PR #9399 lands) to cache workflow IDs and "
            "share tag/run lookup state across bridge and auto_integrator calls."
        ),
    },
    {
        "source": "GitHub Actions workflows sharing user PAT (dev_environment_lease.py, cross_repo_release_controller.py, auto_deploy_dev_pair.py)",
        "cadence": "heartbeat ~31s during deploys/refreshes; deploy/cut polling",
        "api_type": "REST",
        "current_behavior": (
            "Uses the same GitHub user ID 169176954 5,000/hr quota as local tools "
            "and peer project hosts; lease heartbeats abort running deploys on 403."
        ),
        "scope_status": "out_of_scope_followup",
        "proposal": (
            "Separate credentials via a dedicated GitHub App installation token "
            "for CI workflows/deploys (isolated quota pool) and switch release "
            "controller dispatch discovery to return_run_details instead of "
            "polling per_page=100 run listings."
        ),
    },
    {
        "source": "~/.local/share/pantheon-native-rollout/current/rollout.py (timer every 3 min)",
        "cadence": "every 3 min (20 timer ticks/hr; API calls only on new dev dispatch commits)",
        "api_type": "GraphQL + REST",
        "current_behavior": (
            "Calls gh pr view + branch protection required_status_checks only "
            "when dev advances with dispatch-affecting commits."
        ),
        "scope_status": "out_of_scope_followup",
        "proposal": (
            "Cache branch protection required_status_checks with a short TTL "
            "(e.g. 30-60 min) instead of refetching on every candidate commit."
        ),
    },
    {
        "source": "Peer project hosts sharing user ID 169176954 (drts, travel, longhao, oday)",
        "cadence": "unobservable from Pantheon host (cross-host read-only rule)",
        "api_type": "REST + GraphQL (shared account quota)",
        "current_behavior": (
            "GitHub user rate-limit endpoint exposes only aggregate account usage, "
            "not per-host or per-token attribution."
        ),
        "scope_status": "out_of_scope_followup",
        "proposal": (
            "Coordinate via each project's own board to isolate tokens per project "
            "(GitHub App installations or fine-grained service accounts) and run "
            "equivalent local measurements on each host."
        ),
    },
]


def redact_secrets(text: str) -> str:
    """Remove token/credential patterns from any string before emission."""
    result = text
    for pattern in SECRET_PATTERNS:
        if pattern.groups >= 1:
            result = pattern.sub(r"\1[REDACTED]", result)
        else:
            result = pattern.sub("[REDACTED]", result)
    return result


def parse_iso_utc(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime."""
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_window(
    *,
    window_hours: float = 1.0,
    start_ts: str | None = None,
    end_ts: str | None = None,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """Validate and return an explicit ``(start_utc, end_utc)`` window >= 1 hour."""
    if start_ts and end_ts:
        start_dt = parse_iso_utc(start_ts)
        end_dt = parse_iso_utc(end_ts)
    elif start_ts:
        if window_hours < 1.0:
            raise ValueError(
                f"window_hours must be >= 1.0 (got {window_hours}); AC1 requires >= 1 hour"
            )
        start_dt = parse_iso_utc(start_ts)
        end_dt = start_dt + timedelta(hours=window_hours)
    else:
        if window_hours < 1.0:
            raise ValueError(
                f"window_hours must be >= 1.0 (got {window_hours}); AC1 requires >= 1 hour"
            )
        end_dt = parse_iso_utc(end_ts) if end_ts else (now or datetime.now(timezone.utc))
        start_dt = end_dt - timedelta(hours=window_hours)

    duration = (end_dt - start_dt).total_seconds()
    if duration < MIN_WINDOW_SECONDS:
        raise ValueError(
            f"measurement window must be at least {int(MIN_WINDOW_SECONDS)} seconds "
            f"(got {duration:.1f}s); AC1 requires >= 1 hour"
        )
    return start_dt.astimezone(timezone.utc), end_dt.astimezone(timezone.utc)


def _is_graphql_command(subcommand: str, arg1: str, snippet: str) -> bool:
    if subcommand in {"pr", "issue", "repo"}:
        return True
    if subcommand == "api" and (arg1 == "graphql" or re.search(r"\bapi\s+graphql\b", snippet)):
        return True
    return False


def extract_gh_commands_from_shell(command_text: str) -> list[tuple[str, str]]:
    """Extract ``(subcommand, api_class)`` tuples from executed shell text.

    ``api_class`` is ``"graphql"`` or ``"rest"``.
    """
    if not command_text or "gh" not in command_text:
        return []
    found: list[tuple[str, str]] = []
    for match in _GH_CMD_RE.finditer(command_text):
        sub = match.group(1)
        arg1 = (match.group(2) or "").strip()
        snippet = command_text[match.start() : match.end() + 24]
        api_class = "graphql" if _is_graphql_command(sub, arg1, snippet) else "rest"
        if sub == "pr" and arg1 == "view":
            label = "pr view"
        elif sub == "pr" and arg1 == "list":
            label = "pr list"
        elif sub == "pr" and arg1:
            label = f"pr {arg1}"
        elif sub == "api" and arg1 == "graphql":
            label = "api graphql"
        elif sub == "api":
            label = "api rest"
        elif arg1 and not arg1.startswith("-"):
            label = f"{sub} {arg1}"
        else:
            label = sub
        found.append((redact_secrets(label), api_class))
    return found


def _parse_worker_log_start_ts(filename: str) -> tuple[datetime, str] | None:
    match = _WORKER_LOG_RE.match(filename)
    if not match:
        return None
    raw_ts, agent = match.group(1), match.group(2).lower()
    try:
        dt = datetime.strptime(raw_ts, "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return dt, agent


def _try_parse_event_ts(raw: Any) -> datetime | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            return datetime.fromtimestamp(float(raw), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(raw, str) and _ISO_PREFIX_RE.match(raw.strip()):
        try:
            return parse_iso_utc(raw)
        except ValueError:
            return None
    return None


def _extract_executed_commands_from_worker_log(
    path: Path, agent: str
) -> list[tuple[str, datetime | None]]:
    """Return ``(command_text, event_ts_or_none)`` ONLY for executed shell commands."""
    commands: list[tuple[str, datetime | None]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return commands

    if agent in {"antigravity", "antigravity2"}:
        for line in lines:
            if '"run_command"' not in line or '"DONE"' not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            su = obj.get("step_update")
            if not isinstance(su, Mapping):
                continue
            if su.get("state") != "DONE" or su.get("tool_name") != "run_command":
                continue
            params = (su.get("tool_info") or {}).get("parameters")
            if isinstance(params, Mapping):
                cmd = params.get("CommandLine")
                if isinstance(cmd, str) and cmd.strip():
                    ev_ts = (
                        _try_parse_event_ts(obj.get("timestamp"))
                        or _try_parse_event_ts(obj.get("ts"))
                        or _try_parse_event_ts(su.get("timestamp"))
                        or _try_parse_event_ts(su.get("ts"))
                    )
                    commands.append((cmd, ev_ts))
        return commands

    if agent in {"claude", "claude2"}:
        for line in lines:
            if '"tool_use"' not in line or '"Bash"' not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            msg = obj.get("message")
            if not isinstance(msg, Mapping):
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            ev_ts = (
                _try_parse_event_ts(obj.get("timestamp"))
                or _try_parse_event_ts(obj.get("ts"))
                or _try_parse_event_ts(obj.get("written_at"))
            )
            for item in content:
                if (
                    isinstance(item, Mapping)
                    and item.get("type") == "tool_use"
                    and item.get("name") == "Bash"
                ):
                    cmd = (item.get("input") or {}).get("command")
                    if isinstance(cmd, str) and cmd.strip():
                        commands.append((cmd, ev_ts))
        return commands

    # Codex and fallback plain-text runner logs: only take the command line
    # immediately following an exact `exec` marker.
    expect_exec_cmd = False
    pending_ts: datetime | None = None
    for line in lines:
        ts_match = _EMBEDDED_UTC_RE.match(line.strip())
        if ts_match:
            pending_ts = _try_parse_event_ts(
                f"{ts_match.group(1)}T{ts_match.group(2)}Z"
            )
        if line == "exec":
            expect_exec_cmd = True
            continue
        if expect_exec_cmd:
            expect_exec_cmd = False
            ev_ts = pending_ts
            pending_ts = None
            if line.startswith("/usr/bin/bash -lc ") or line.startswith("/bin/bash -lc "):
                cmd = line.split("-lc ", 1)[1].strip()
                if len(cmd) >= 2 and cmd[0] == cmd[-1] and cmd[0] in {'"', "'"}:
                    cmd = cmd[1:-1]
                commands.append((cmd, ev_ts))
            elif line.strip():
                commands.append((line, ev_ts))
    return commands


def analyze_worker_logs(
    status_root: Path,
    window_start: datetime,
    window_end: datetime,
) -> dict[str, Any]:
    logs_dir = status_root / ".orchestrator" / "logs"
    empty_unlocatable = {
        "runs": 0,
        "rest": 0,
        "graphql": 0,
        "total": 0,
        "by_agent": {},
        "by_command": {},
    }
    if not logs_dir.is_dir():
        return {
            "observed_events": 0,
            "estimated_rest_calls": 0,
            "estimated_graphql_calls": 0,
            "estimated_total_calls": 0,
            "attribution_method": "parsed_executed_shell_commands_with_event_time_filter",
            "note": f"logs directory not found: {logs_dir}",
            "worker_runs_in_window": 0,
            "worker_runs_fully_in_window": 0,
            "worker_runs_boundary_straddling": 0,
            "excluded_out_of_window_events": 0,
            "by_agent": {},
            "by_command": {},
            "unlocatable_boundary_calls": empty_unlocatable,
        }

    runs_in_window = 0
    runs_fully_in_window = 0
    runs_boundary_straddling = 0
    excluded_out_of_window = 0
    rest_calls = 0
    graphql_calls = 0
    by_agent: dict[str, dict[str, int]] = {}
    by_command: Counter[str] = Counter()

    unloc_rest = 0
    unloc_gql = 0
    unloc_by_agent: dict[str, dict[str, int]] = {}
    unloc_by_command: Counter[str] = Counter()

    for path in sorted(logs_dir.iterdir()):
        if not path.is_file() or "-native-" in path.name:
            continue
        parsed = _parse_worker_log_start_ts(path.name)
        if parsed is None:
            continue
        start_dt, agent = parsed
        try:
            mtime_dt = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if mtime_dt < window_start or start_dt > window_end:
            continue
        file_fully_inside = start_dt >= window_start and mtime_dt <= window_end
        runs_in_window += 1
        if file_fully_inside:
            runs_fully_in_window += 1
        else:
            runs_boundary_straddling += 1
        file_has_confirmed = False
        file_has_unlocatable = False
        for cmd_text, event_ts in _extract_executed_commands_from_worker_log(path, agent):
            extracted = extract_gh_commands_from_shell(cmd_text)
            if not extracted:
                continue
            if event_ts is not None:
                if not (window_start <= event_ts <= window_end):
                    excluded_out_of_window += len(extracted)
                    continue
                target = "confirmed"
            elif file_fully_inside:
                target = "confirmed"
            else:
                target = "unlocatable"
            if target == "confirmed":
                file_has_confirmed = True
                agent_bucket = by_agent.setdefault(
                    agent, {"runs": 0, "rest": 0, "graphql": 0, "total": 0}
                )
                for label, api_class in extracted:
                    by_command[label] += 1
                    agent_bucket[api_class] += 1
                    agent_bucket["total"] += 1
                    if api_class == "graphql":
                        graphql_calls += 1
                    else:
                        rest_calls += 1
            else:
                file_has_unlocatable = True
                unloc_bucket = unloc_by_agent.setdefault(
                    agent, {"runs": 0, "rest": 0, "graphql": 0, "total": 0}
                )
                for label, api_class in extracted:
                    unloc_by_command[label] += 1
                    unloc_bucket[api_class] += 1
                    unloc_bucket["total"] += 1
                    if api_class == "graphql":
                        unloc_gql += 1
                    else:
                        unloc_rest += 1
        if file_has_confirmed or file_fully_inside:
            by_agent.setdefault(
                agent, {"runs": 0, "rest": 0, "graphql": 0, "total": 0}
            )["runs"] += 1
        if file_has_unlocatable:
            unloc_by_agent.setdefault(
                agent, {"runs": 0, "rest": 0, "graphql": 0, "total": 0}
            )["runs"] += 1

    total = rest_calls + graphql_calls
    unloc_total = unloc_rest + unloc_gql
    return {
        "observed_events": runs_in_window,
        "estimated_rest_calls": rest_calls,
        "estimated_graphql_calls": graphql_calls,
        "estimated_total_calls": total,
        "attribution_method": "parsed_executed_shell_commands_with_event_time_filter",
        "note": (
            "Counts only executed shell commands (Antigravity run_command DONE, "
            "Claude Bash tool_use, Codex exec command lines). Ignores prose and "
            "tool output. Commands with event timestamps (e.g. Claude JSONL) are "
            "filtered precisely to [window_start, window_end]; untimestamped "
            "commands in files fully inside the window are confirmed; untimestamped "
            "commands in boundary-straddling files are excluded from confirmed totals "
            "and reported separately under unlocatable_boundary_calls."
        ),
        "worker_runs_in_window": runs_in_window,
        "worker_runs_fully_in_window": runs_fully_in_window,
        "worker_runs_boundary_straddling": runs_boundary_straddling,
        "excluded_out_of_window_events": excluded_out_of_window,
        "by_agent": dict(sorted(by_agent.items())),
        "by_command": dict(by_command.most_common(20)),
        "unlocatable_boundary_calls": {
            "runs": sum(v["runs"] for v in unloc_by_agent.values()),
            "rest": unloc_rest,
            "graphql": unloc_gql,
            "total": unloc_total,
            "by_agent": dict(sorted(unloc_by_agent.items())),
            "by_command": dict(unloc_by_command.most_common(20)),
        },
    }


def _parse_auto_integrator_runs(lines: Sequence[str]) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for line in lines:
        if line.startswith("auto-integrator dry_run=") or line.startswith(
            "auto-integrator skipped"
        ):
            if cur is not None:
                runs.append(cur)
            cur = {
                "header": line,
                "items": [],
                "errors": [],
                "embedded_ts": [],
            }
        elif cur is not None:
            if line.startswith("- "):
                cur["items"].append(line)
            elif line.strip():
                cur["errors"].append(line)
            m = _EMBEDDED_UTC_RE.search(line)
            if m:
                try:
                    dt = datetime.strptime(
                        f"{m.group(1)}T{m.group(2)}", "%Y-%m-%dT%H:%M:%S"
                    ).replace(tzinfo=timezone.utc)
                    cur["embedded_ts"].append(dt)
                except ValueError:
                    pass
    if cur is not None:
        runs.append(cur)
    return runs


def _assign_auto_integrator_timestamps(
    runs: list[dict[str, Any]],
    log_mtime: datetime,
) -> list[tuple[datetime, str, dict[str, Any]]]:
    """Assign each run an explicit or cron-interpolated UTC timestamp.

    Runs carrying an embedded UTC timestamp (e.g. GitHub rate-limit error lines
    or ISO timestamps in detail lines) act as anchors. Other runs interpolate at
    the 5-minute cron cadence backward from the log mtime (and between anchors).
    """
    if not runs:
        return []
    anchors: list[tuple[int, datetime]] = []
    for idx, run in enumerate(runs):
        if run["embedded_ts"]:
            anchors.append((idx, max(run["embedded_ts"])))
    last_idx = len(runs) - 1
    if not anchors or anchors[-1][0] != last_idx:
        anchors.append((last_idx, log_mtime))

    assigned: list[tuple[datetime, str, dict[str, Any]]] = []
    for idx, run in enumerate(runs):
        if run["embedded_ts"]:
            assigned.append((max(run["embedded_ts"]), "embedded_ts", run))
            continue
        # Find nearest following anchor (always exists since last_idx is anchored).
        next_idx, next_ts = next(a for a in anchors if a[0] >= idx)
        delta_runs = next_idx - idx
        est_ts = next_ts - timedelta(seconds=delta_runs * AUTO_INTEGRATOR_CRON_SECONDS)
        assigned.append((est_ts, "cron_5m_interpolated", run))
    return assigned


def analyze_auto_integrator(
    status_root: Path,
    window_start: datetime,
    window_end: datetime,
) -> dict[str, Any]:
    log_path = status_root / ".orchestrator" / "logs" / "auto-integrator-cron.log"
    if not log_path.is_file():
        return {
            "observed_events": 0,
            "estimated_rest_calls": 0,
            "estimated_graphql_calls": 0,
            "estimated_total_calls": 0,
            "attribution_method": "schedule_counts_observed_plus_code_path_api_model",
            "note": f"log not found: {log_path}",
            "schedule_counts": {},
        }
    try:
        log_mtime = datetime.fromtimestamp(log_path.stat().st_mtime, tz=timezone.utc)
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return {
            "observed_events": 0,
            "estimated_rest_calls": 0,
            "estimated_graphql_calls": 0,
            "estimated_total_calls": 0,
            "attribution_method": "schedule_counts_observed_plus_code_path_api_model",
            "note": f"read error: {redact_secrets(str(exc))}",
            "schedule_counts": {},
        }

    runs = _parse_auto_integrator_runs(lines)
    timestamped = _assign_auto_integrator_timestamps(runs, log_mtime)
    selected = [
        (ts, kind, run)
        for ts, kind, run in timestamped
        if window_start <= ts <= window_end
    ]

    counts = Counter()
    rate_limit_error_lines = 0
    rest_calls = 0
    graphql_calls = 0
    ts_methods = Counter()
    boundary_interpolated_runs = 0

    for _ts, kind, run in selected:
        ts_methods[kind] += 1
        if kind == "cron_5m_interpolated":
            if (
                abs((_ts - window_start).total_seconds()) <= AUTO_INTEGRATOR_CRON_SECONDS
                or abs((_ts - window_end).total_seconds()) <= AUTO_INTEGRATOR_CRON_SECONDS
            ):
                boundary_interpolated_runs += 1
        counts["runs"] += 1
        if run["header"].startswith("auto-integrator skipped"):
            counts["skipped_lock_held"] += 1
            continue
        for err in run["errors"]:
            if _RATE_LIMIT_RE.search(err):
                rate_limit_error_lines += 1
        for item in run["items"]:
            counts["candidate_evaluations"] += 1
            # Baseline per-candidate fetch on 4ae1b11: pr list + pr view + isRequired graphql
            graphql_calls += (
                AUTO_INTEGRATOR_MODEL["pr_list_graphql"]
                + AUTO_INTEGRATOR_MODEL["pr_view_graphql"]
                + AUTO_INTEGRATOR_MODEL["enrich_is_required_graphql"]
            )
            if ": waiting " in item:
                if "canonical review gate check is not green" in item:
                    counts["waiting_canonical_review_gate"] += 1
                    rest_calls += (
                        AUTO_INTEGRATOR_MODEL["gate_proof_tags_rest"]
                        + AUTO_INTEGRATOR_MODEL["gate_workflow_list_rest"]
                        + AUTO_INTEGRATOR_MODEL["gate_workflow_runs_rest"]
                    )
                    if "re-dispatched workflow" in item or "published approve proof" in item:
                        rest_calls += AUTO_INTEGRATOR_MODEL["gate_dispatch_rest"]
                else:
                    counts["waiting_checks_pending"] += 1
            elif ": merged " in item:
                counts["merged"] += 1
                # revalidate_before_merge re-fetches PR + enrich + PUT merge
                graphql_calls += (
                    AUTO_INTEGRATOR_MODEL["pr_list_graphql"]
                    + AUTO_INTEGRATOR_MODEL["pr_view_graphql"]
                    + AUTO_INTEGRATOR_MODEL["enrich_is_required_graphql"]
                )
                rest_calls += AUTO_INTEGRATOR_MODEL["merge_put_rest"]
            elif ": already_merged " in item:
                counts["already_merged"] += 1
                graphql_calls += (
                    AUTO_INTEGRATOR_MODEL["pr_list_graphql"]
                    + AUTO_INTEGRATOR_MODEL["pr_view_graphql"]
                    + AUTO_INTEGRATOR_MODEL["enrich_is_required_graphql"]
                )
            elif ": blocked " in item:
                counts["blocked"] += 1
            elif ": not_ready " in item:
                counts["not_ready"] += 1
            else:
                counts["other"] += 1

    counts["rate_limit_error_lines"] = rate_limit_error_lines
    total = rest_calls + graphql_calls
    return {
        "observed_events": counts["runs"],
        "estimated_rest_calls": rest_calls,
        "estimated_graphql_calls": graphql_calls,
        "estimated_total_calls": total,
        "attribution_method": "schedule_counts_observed_plus_code_path_api_model",
        "note": (
            "Schedule counts (runs, candidate_evaluations, actions) are directly "
            "observed from auto-integrator-cron.log; API call counts are modeled "
            "from origin/dev 4ae1b11 code paths (not raw HTTP wire logs). "
            "Runs without embedded timestamps are interpolated at 5-min cron cadence."
        ),
        "timestamp_sources": dict(ts_methods),
        "boundary_interpolated_runs": boundary_interpolated_runs,
        "schedule_counts": dict(counts),
        "model_assumptions": dict(AUTO_INTEGRATOR_MODEL),
    }


def analyze_activity_log(
    status_root: Path,
    window_start: datetime,
    window_end: datetime,
) -> dict[str, Any]:
    act_path = status_root / "ai-activity-log.jsonl"
    if not act_path.is_file():
        return {
            "ai_status": {
                "observed_events": 0,
                "estimated_rest_calls": 0,
                "estimated_graphql_calls": 0,
                "estimated_total_calls": 0,
                "attribution_method": "activity_log_events_plus_code_path_model",
                "note": f"activity log not found: {act_path}",
                "by_event_type": {},
            },
            "watchdog_probes": 0,
        }

    start_iso = format_utc(window_start)
    end_iso = format_utc(window_end)
    counts: Counter[str] = Counter()
    rest_calls = 0
    graphql_calls = 0
    watchdog_probes = 0

    try:
        with act_path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"ts"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                raw_ts = str(row.get("ts") or "")
                if not _ISO_PREFIX_RE.match(raw_ts):
                    continue
                # Fast lexical pre-filter before full parse for Z timestamps.
                if raw_ts.endswith("Z") and (
                    raw_ts[:19] < start_iso[:19] or raw_ts[:19] > end_iso[:19]
                ):
                    continue
                try:
                    dt = parse_iso_utc(raw_ts)
                except ValueError:
                    continue
                if dt < window_start or dt > window_end:
                    continue
                etype = str(row.get("type") or "")
                if etype == "watchdog_probe":
                    watchdog_probes += 1
                if etype in AI_STATUS_EVENT_MODEL:
                    counts[etype] += 1
                    r_est, g_est = AI_STATUS_EVENT_MODEL[etype]
                    rest_calls += r_est
                    graphql_calls += g_est
    except OSError as exc:
        return {
            "ai_status": {
                "observed_events": 0,
                "estimated_rest_calls": 0,
                "estimated_graphql_calls": 0,
                "estimated_total_calls": 0,
                "attribution_method": "activity_log_events_plus_code_path_model",
                "note": f"read error: {redact_secrets(str(exc))}",
                "by_event_type": {},
            },
            "watchdog_probes": 0,
        }

    total_events = sum(counts.values())
    return {
        "ai_status": {
            "observed_events": total_events,
            "estimated_rest_calls": rest_calls,
            "estimated_graphql_calls": graphql_calls,
            "estimated_total_calls": rest_calls + graphql_calls,
            "attribution_method": "activity_log_events_plus_code_path_model",
            "note": (
                "Event counts directly observed from ai-activity-log.jsonl; "
                "REST/GraphQL calls modeled per transition (handoff, approve, reopen, done)."
            ),
            "by_event_type": dict(counts),
            "model_assumptions": {
                k: {"rest": v[0], "graphql": v[1]}
                for k, v in AI_STATUS_EVENT_MODEL.items()
            },
        },
        "watchdog_probes": watchdog_probes,
    }


def analyze_dev_supervisor(
    state_dir: Path,
    window_start: datetime,
    window_end: datetime,
) -> dict[str, Any]:
    hist_path = state_dir / "history.jsonl"
    if not hist_path.is_file():
        return {
            "observed_events": 0,
            "estimated_rest_calls": 0,
            "estimated_graphql_calls": 0,
            "estimated_total_calls": 0,
            "attribution_method": "history_jsonl_github_telemetry_plus_code_path_model",
            "note": f"history.jsonl not found: {hist_path}",
            "runs": 0,
        }

    start_epoch = window_start.timestamp()
    end_epoch = window_end.timestamp()
    runs = 0
    unique_prs_sum = 0
    revision_reads = 0
    duplicate_pr_reads = 0
    acceptance_entries = 0
    errors: Counter[str] = Counter()

    try:
        with hist_path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = row.get("ts")
                if not isinstance(ts, (int, float)) or isinstance(ts, bool):
                    continue
                if ts < start_epoch or ts > end_epoch:
                    continue
                runs += 1
                gh_info = row.get("github")
                if not isinstance(gh_info, Mapping):
                    continue
                prs = gh_info.get("prs") or []
                revisions = gh_info.get("revisions") or []
                unique_prs: set[Any] = set()
                if isinstance(prs, list):
                    unique_prs = {
                        json.dumps(p, sort_keys=True) if isinstance(p, (dict, list)) else p
                        for p in prs
                    }
                    unique_prs_sum += len(unique_prs)
                if isinstance(revisions, list):
                    revision_reads += len(revisions)
                    if isinstance(prs, list) and len(revisions) > len(unique_prs):
                        duplicate_pr_reads += len(revisions) - len(unique_prs)
                acc = gh_info.get("acceptance")
                if isinstance(acc, Mapping):
                    for items in acc.values():
                        if isinstance(items, list):
                            acceptance_entries += len(items)
                errs = gh_info.get("errors")
                if isinstance(errs, Mapping):
                    for k, v in errs.items():
                        cat = _classify_dev_supervisor_error(k, v)
                        inc = (
                            v
                            if isinstance(v, int) and not isinstance(v, bool) and v > 0
                            else 1
                        )
                        errors[cat] += inc
    except OSError as exc:
        return {
            "observed_events": 0,
            "estimated_rest_calls": 0,
            "estimated_graphql_calls": 0,
            "estimated_total_calls": 0,
            "attribution_method": "history_jsonl_github_telemetry_plus_code_path_model",
            "note": f"read error: {redact_secrets(str(exc))}",
            "runs": 0,
        }

    # Each PR revision read calls `gh pr view` (1 GraphQL).
    # Each acceptance run entry checks runs/jobs/artifacts (~2 REST conservatively).
    graphql_calls = revision_reads
    rest_calls = acceptance_entries * 2
    return {
        "observed_events": runs,
        "estimated_rest_calls": rest_calls,
        "estimated_graphql_calls": graphql_calls,
        "estimated_total_calls": rest_calls + graphql_calls,
        "attribution_method": "history_jsonl_github_telemetry_plus_code_path_model",
        "note": (
            "Run, PR revision, duplicate PR read, and acceptance entry counts are "
            "directly observed from history.jsonl; API calls modeled as 1 GraphQL "
            "per PR revision read and 2 REST per acceptance entry."
        ),
        "runs": runs,
        "unique_prs_sum": unique_prs_sum,
        "revision_reads": revision_reads,
        "duplicate_pr_reads_in_cycle": duplicate_pr_reads,
        "acceptance_entries": acceptance_entries,
        "error_categories": dict(errors),
        "errors": dict(errors),
    }


def analyze_native_rollout(
    rollout_dir: Path,
    window_start: datetime,
    window_end: datetime,
) -> dict[str, Any]:
    checked_files: list[str] = []
    verifications_in_window = 0
    for name in ("status.json", "last-verified.json"):
        path = rollout_dir / name
        if not path.is_file():
            continue
        checked_files.append(name)
        try:
            payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, Mapping):
            continue
        for key in ("checked_at", "verified_at", "ts", "updated_at"):
            val = payload.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                try:
                    dt = datetime.fromtimestamp(val, tz=timezone.utc)
                except (OSError, OverflowError, ValueError):
                    continue
            elif isinstance(val, str) and _ISO_PREFIX_RE.match(val):
                try:
                    dt = parse_iso_utc(val)
                except ValueError:
                    continue
            else:
                continue
            if window_start <= dt <= window_end:
                verifications_in_window += 1
                break

    # rollout.py runs 1 GraphQL (gh pr view) + 1 REST (branch protection) per verification.
    graphql_calls = verifications_in_window
    rest_calls = verifications_in_window
    return {
        "observed_events": verifications_in_window,
        "estimated_rest_calls": rest_calls,
        "estimated_graphql_calls": graphql_calls,
        "estimated_total_calls": rest_calls + graphql_calls,
        "attribution_method": "rollout_state_timestamps_plus_code_path_model",
        "note": (
            "Reads status.json/last-verified.json only; rollout timer ticks every "
            "3 min but calls GitHub API only when dev advances with dispatch changes."
        ),
        "state_files_checked": checked_files,
        "verifications_in_window": verifications_in_window,
    }


def fetch_rate_limit_snapshot() -> dict[str, Any] | None:
    """Run read-only `gh api rate_limit` without logging credentials."""
    try:
        proc = subprocess.run(
            ["gh", "api", "rate_limit"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    resources = payload.get("resources")
    if not isinstance(resources, Mapping):
        return None
    now_epoch = datetime.now(timezone.utc).timestamp()

    def _section(name: str) -> dict[str, Any]:
        raw = resources.get(name) if isinstance(resources.get(name), Mapping) else {}
        limit = int(raw.get("limit") or 0)
        used = int(raw.get("used") or 0)
        remaining = int(raw.get("remaining") or 0)
        reset_epoch = int(raw.get("reset") or 0)
        reset_utc = (
            format_utc(datetime.fromtimestamp(reset_epoch, tz=timezone.utc))
            if reset_epoch > 0
            else ""
        )
        elapsed_s = max(60.0, 3600.0 - max(0.0, reset_epoch - now_epoch)) if reset_epoch > 0 else 3600.0
        projected_hourly = round(used * (3600.0 / elapsed_s), 1)
        return {
            "limit": limit,
            "used": used,
            "remaining": remaining,
            "reset_utc": reset_utc,
            "reset_window_elapsed_seconds": round(elapsed_s, 1),
            "projected_account_hourly": projected_hourly,
        }

    return {
        "captured_at_utc": format_utc(datetime.now(timezone.utc)),
        "core": _section("core"),
        "graphql": _section("graphql"),
        "search": _section("search"),
    }


def _pct(part: float, whole: float) -> float:
    if whole <= 0:
        return 0.0
    return round((part / whole) * 100.0, 2)


def build_report(
    *,
    status_root: Path,
    dev_supervisor_state: Path,
    rollout_state: Path,
    window_start: datetime,
    window_end: datetime,
    include_rate_limit: bool = False,
    rate_limit_snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    duration_seconds = (window_end - window_start).total_seconds()
    duration_hours = duration_seconds / 3600.0

    auto_int = analyze_auto_integrator(status_root, window_start, window_end)
    activity = analyze_activity_log(status_root, window_start, window_end)
    workers = analyze_worker_logs(status_root, window_start, window_end)
    dev_sup = analyze_dev_supervisor(dev_supervisor_state, window_start, window_end)
    rollout = analyze_native_rollout(rollout_state, window_start, window_end)
    supervisor_watchdog = {
        "observed_events": activity["watchdog_probes"],
        "estimated_rest_calls": 0,
        "estimated_graphql_calls": 0,
        "estimated_total_calls": 0,
        "attribution_method": "activity_log_watchdog_probes",
        "note": (
            "Supervisor/watchdog probes are local checks; occasional direct gh calls "
            "from auto_commit_archive or task_contract are not logged separately and "
            "are noted under unattributable sources."
        ),
    }

    tools: dict[str, dict[str, Any]] = {
        "auto_integrator": auto_int,
        "ai_status_and_review_bridge": activity["ai_status"],
        "dev_supervisor": dev_sup,
        "auto_workers": workers,
        "pantheon_native_rollout": rollout,
        "supervisor_watchdog": supervisor_watchdog,
    }

    total_rest = sum(int(t["estimated_rest_calls"]) for t in tools.values())
    total_graphql = sum(int(t["estimated_graphql_calls"]) for t in tools.values())
    total_all = total_rest + total_graphql

    for tool in tools.values():
        tool["share_of_local_rest_pct"] = _pct(tool["estimated_rest_calls"], total_rest)
        tool["share_of_local_graphql_pct"] = _pct(
            tool["estimated_graphql_calls"], total_graphql
        )
        tool["share_of_local_total_pct"] = _pct(tool["estimated_total_calls"], total_all)

    local_rest_per_hr = round(total_rest / duration_hours, 1)
    local_graphql_per_hr = round(total_graphql / duration_hours, 1)
    local_total_per_hr = round(total_all / duration_hours, 1)

    rl = (
        dict(rate_limit_snapshot)
        if rate_limit_snapshot is not None
        else (fetch_rate_limit_snapshot() if include_rate_limit else None)
    )

    unattributable: dict[str, Any] = {
        "comparison_basis": "single_partial_hour_snapshot_extrapolation_vs_local_window_model",
        "is_actual_attribution_share": False,
        "graphql_unit_mismatch": True,
        "graphql_unit_note": (
            "Local modeling counts GraphQL calls whereas GitHub rate_limit.graphql.used "
            "bills GraphQL points (rateLimit.cost by nodeCount, e.g. 1 pt vs 10 pts); "
            "modeled local GraphQL calls cannot be subtracted directly from "
            "rate_limit.graphql.used points."
        ),
        "caveat": (
            "Single rate_limit snapshot extrapolates the current partial 1h reset "
            "window and differs in time window from the >=1h local model; gap "
            "values are indicative projected-rate differences only and cannot be "
            "treated as an actual attribution share. For GraphQL, snapshot values "
            "are billed points/h while local estimates are calls/h, so the two "
            "quantities are unit-mismatched and cannot be subtracted directly."
        ),
        "sources": [
            (
                "Peer project hosts sharing GitHub user ID 169176954 "
                "(drts, travel, longhao, oday): GitHub's user rate_limit endpoint "
                "does not attribute calls by host, repository, or token."
            ),
            (
                "GitHub Actions workflows authenticating with the same user PAT "
                "(dev_environment_lease.py heartbeats, cross_repo_release_controller.py, "
                "auto_deploy_dev_pair.py)."
            ),
            (
                "Interactive operator/chatbox sessions outside "
                ".orchestrator/logs/YYYYMMDDTHHMMSS*.log."
            ),
            (
                "Internal gh CLI multi-call expansion, pagination, and unlogged "
                "direct calls from supervisor auto_commit_archive / task_contract."
            ),
        ],
    }
    if rl is not None:
        proj_rest = float(rl["core"]["projected_account_hourly"])
        proj_gql = float(rl["graphql"]["projected_account_hourly"])
        unattr_rest = round(max(0.0, proj_rest - local_rest_per_hr), 1)
        unattr_gql = round(max(0.0, proj_gql - local_graphql_per_hr), 1)
        unattributable["projected_account_hourly_rest"] = proj_rest
        unattributable["estimated_local_hourly_rest"] = local_rest_per_hr
        unattributable["indicative_hourly_rest_gap"] = unattr_rest
        unattributable["indicative_rest_gap_pct_of_snapshot_projection"] = _pct(
            unattr_rest, proj_rest
        )
        unattributable["projected_account_hourly_graphql"] = proj_gql
        unattributable["estimated_local_hourly_graphql"] = local_graphql_per_hr
        unattributable["indicative_hourly_graphql_gap"] = unattr_gql
        unattributable["indicative_graphql_gap_pct_of_snapshot_projection"] = _pct(
            unattr_gql, proj_gql
        )

    methodology_caveats = {
        "worker_boundary_unlocatable": (
            f"Untimestamped commands in {workers.get('worker_runs_boundary_straddling', 0)} "
            "boundary-straddling worker log(s) are excluded from confirmed totals and "
            "listed separately under tools.auto_workers.unlocatable_boundary_calls "
            f"(rest={workers['unlocatable_boundary_calls']['rest']}, "
            f"graphql={workers['unlocatable_boundary_calls']['graphql']}, "
            f"total={workers['unlocatable_boundary_calls']['total']})."
        ),
        "auto_integrator_cron_interpolation": (
            "Runs without embedded UTC timestamps are interpolated backward from log "
            "mtime at 300s cron steps; re-measuring the same window later can shift "
            f"boundary runs by +/-1-2 ticks (boundary_interpolated_runs="
            f"{auto_int.get('boundary_interpolated_runs', 0)})."
        ),
        "incomplete_cycles_at_window_end": (
            "In-flight dev_supervisor cycles emit history.jsonl on completion and "
            "active workers keep appending after window_end; prefer windows ending "
            "at least 10 minutes in the past for repeatable totals."
        ),
        "rate_limit_snapshot_window_mismatch": (
            "gh api rate_limit reflects only the current partial 1h reset window "
            "extrapolated linearly to 1h, not the >=1h local modeled window; any "
            "gap against local estimates is indicative only, never an actual attribution share."
        ),
        "graphql_points_vs_calls_mismatch": (
            "GitHub's rate_limit.graphql.used tracks GraphQL points (rateLimit.cost "
            "scaled by nodeCount, e.g. 1 pt for gh pr list --json number or gh pr view "
            "vs 10 pts for gh pr list --json PR_DETAIL_FIELDS --limit 10), whereas the "
            "local model counts GraphQL calls; modeled GraphQL call counts cannot be "
            "directly subtracted from rate_limit.graphql.used points."
        ),
    }

    return {
        "schema": "pantheon-github-api-usage-report/v1",
        "window": {
            "start_utc": format_utc(window_start),
            "end_utc": format_utc(window_end),
            "duration_seconds": round(duration_seconds, 1),
            "duration_hours": round(duration_hours, 3),
        },
        "tools": tools,
        "local_totals": {
            "estimated_rest_calls": total_rest,
            "estimated_graphql_calls": total_graphql,
            "estimated_total_calls": total_all,
            "estimated_rest_per_hour": local_rest_per_hr,
            "estimated_graphql_per_hour": local_graphql_per_hr,
            "estimated_total_per_hour": local_total_per_hr,
        },
        "rate_limit_snapshot": rl,
        "unattributable": unattributable,
        "methodology_caveats": methodology_caveats,
        "polling_sources_and_followup_proposals": POLLING_SOURCES_AND_FOLLOWUP_PROPOSALS,
        "credentials_logged": False,
        "persistent_writes": 0,
    }


def render_text_report(report: Mapping[str, Any]) -> str:
    win = report["window"]
    lines = [
        f"# GitHub API Usage Report ({win['start_utc']} .. {win['end_utc']}, {win['duration_hours']}h)",
        "",
        "| Tool | Observed | REST (est.) | GraphQL (est.) | Total (est.) | Share of local |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name, data in report["tools"].items():
        lines.append(
            f"| {name} | {data['observed_events']} | {data['estimated_rest_calls']} "
            f"| {data['estimated_graphql_calls']} | {data['estimated_total_calls']} "
            f"| {data['share_of_local_total_pct']:.2f}% |"
        )
    totals = report["local_totals"]
    lines.append(
        f"| **LOCAL TOTAL** | - | **{totals['estimated_rest_calls']}** "
        f"({totals['estimated_rest_per_hour']}/h) | **{totals['estimated_graphql_calls']}** "
        f"({totals['estimated_graphql_per_hour']}/h) | **{totals['estimated_total_calls']}** "
        f"({totals['estimated_total_per_hour']}/h) | 100.00% |"
    )
    rl = report.get("rate_limit_snapshot")
    if isinstance(rl, Mapping):
        lines.extend(
            [
                "",
                f"Account rate_limit snapshot ({rl['captured_at_utc']}):",
                (
                    f"- core (REST): used={rl['core']['used']}/{rl['core']['limit']} "
                    f"remaining={rl['core']['remaining']} "
                    f"projected={rl['core']['projected_account_hourly']}/h "
                    f"reset={rl['core']['reset_utc']}"
                ),
                (
                    f"- graphql: used={rl['graphql']['used']}/{rl['graphql']['limit']} "
                    f"remaining={rl['graphql']['remaining']} "
                    f"projected={rl['graphql']['projected_account_hourly']}/h "
                    f"reset={rl['graphql']['reset_utc']}"
                ),
            ]
        )
    unattr = report["unattributable"]
    if "indicative_hourly_rest_gap" in unattr:
        lines.extend(
            [
                "",
                "Indicative projected-rate gap (single partial-hour snapshot vs >=1h local model; NOT an actual attribution share):",
                (
                    f"- REST gap (indicative): {unattr['indicative_hourly_rest_gap']}/h "
                    f"({unattr['indicative_rest_gap_pct_of_snapshot_projection']:.2f}% of snapshot projection)"
                ),
                (
                    f"- GraphQL gap (indicative): {unattr['indicative_hourly_graphql_gap']}/h "
                    f"({unattr['indicative_graphql_gap_pct_of_snapshot_projection']:.2f}% of snapshot projection) "
                    "[unit-mismatched: snapshot=points/h vs local=calls/h; cannot be directly subtracted]"
                ),
            ]
        )
    workers_unloc = report["tools"]["auto_workers"].get("unlocatable_boundary_calls") or {}
    if workers_unloc.get("total", 0) > 0:
        lines.append(
            f"- Worker boundary-straddling unlocatable calls (excluded from confirmed totals): "
            f"{workers_unloc['total']} (rest={workers_unloc['rest']}, graphql={workers_unloc['graphql']})"
        )
    lines.extend(["", "Unattributable sources:"])
    for src in unattr["sources"]:
        lines.append(f"- {src}")
    lines.extend(
        [
            "",
            f"credentials_logged={report['credentials_logged']} persistent_writes={report['persistent_writes']}",
        ]
    )
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only estimator of local Pantheon GitHub API usage (>= 1h window)."
    )
    parser.add_argument(
        "--window-hours",
        type=float,
        default=1.0,
        help="Measurement window length in hours (must be >= 1.0).",
    )
    parser.add_argument("--start-ts", help="Optional ISO-8601 UTC start timestamp.")
    parser.add_argument("--end-ts", help="Optional ISO-8601 UTC end timestamp.")
    parser.add_argument(
        "--status-root",
        type=Path,
        default=None,
        help="Canonical status root (defaults to $PANTHEON_STATUS_ROOT or repo root).",
    )
    parser.add_argument(
        "--dev-supervisor-state",
        type=Path,
        default=DEFAULT_DEV_SUPERVISOR_STATE,
        help="Path to development-supervisor state directory.",
    )
    parser.add_argument(
        "--rollout-state",
        type=Path,
        default=DEFAULT_ROLLOUT_STATE,
        help="Path to pantheon-native-rollout state directory.",
    )
    parser.add_argument(
        "--include-rate-limit",
        action="store_true",
        help="Query read-only `gh api rate_limit` to estimate unattributable gap.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON report to stdout.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        window_start, window_end = resolve_window(
            window_hours=args.window_hours,
            start_ts=args.start_ts,
            end_ts=args.end_ts,
        )
    except ValueError as exc:
        parser.error(str(exc))

    env_root = str(os.environ.get("PANTHEON_STATUS_ROOT") or "").strip()
    status_root = (
        args.status_root.expanduser().resolve()
        if args.status_root is not None
        else (Path(env_root).expanduser().resolve() if env_root else DEFAULT_STATUS_ROOT)
    )
    report = build_report(
        status_root=status_root,
        dev_supervisor_state=args.dev_supervisor_state.expanduser(),
        rollout_state=args.rollout_state.expanduser(),
        window_start=window_start,
        window_end=window_end,
        include_rate_limit=args.include_rate_limit,
    )
    output = (
        json.dumps(report, indent=2, sort_keys=True) + "\n"
        if args.json
        else render_text_report(report)
    )
    sys.stdout.write(redact_secrets(output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
