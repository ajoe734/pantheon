#!/usr/bin/env python3
"""Job-summary and pass/fail gate for the Dev Taiwan Market Daily Refresh run.

Three refresh steps (TAIFEX, FinMind broker, FinMind fundamentals) use
continue-on-error so later steps and the steady restore still run. That also
hides their failures. This script runs last, reads every step outcome plus every
outcome file the run uploads, writes one table to the job summary and exits 1
when anything failed or is unknown. It only reads local files: no SSH, no
hosted change, no persistent writer.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from datetime import datetime, timedelta, timezone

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
            "tw-official-tpex-institutional-flow", "tw-taifex-institutional-positions",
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
# Dedicated broker wait ceiling when another holder (e.g. a Root) holds the shared lease:
# 3600s wait + 3900s admission + 120s preflight = 7620s (< 9000s / 150m job timeout) and keeps the
# 11:30Z slot clear of the 13:30Z slot while still clamping strictly inside the 23:25Z quiet cutoff.
DEDICATED_BROKER_LEASE_MAX_WAIT_SECONDS = 3600
DEDICATED_BROKER_LEASE_POLL_SECONDS = 30
DEFAULT_LEASE_POLL_SECONDS = 5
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
    max_wait_seconds: int = DEDICATED_BROKER_LEASE_MAX_WAIT_SECONDS,
    poll_seconds: int = DEDICATED_BROKER_LEASE_POLL_SECONDS,
) -> tuple[int, int] | None:
    """Return ``(wait_seconds, poll_seconds)`` for lease acquisition, or ``None`` if refused.

    Non-dedicated slots keep ``wait_seconds=0, poll_seconds=5``. Dedicated broker windows enforce
    the existing 3900s pre-lease admission budget and wait only while the full window plus restore
    can still finish before the 23:25Z quiet cutoff (reserving one poll interval for the pinned
    lease CLI's sleep-before-recheck loop).
    """
    slot = (schedule or "").strip()
    if slot not in BROKER_RESUME_SCHEDULES:
        return 0, DEFAULT_LEASE_POLL_SECONDS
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
    safe_poll = max(1, min(int(poll_seconds), 60))
    safe_wait = max(0, min(int(max_wait_seconds), remaining - safe_poll))
    while safe_wait > 0 and not _broker_collection_window_open(
        stamp + timedelta(seconds=safe_wait + safe_poll),
        DEDICATED_BROKER_LEASE_BUDGET_SECONDS,
    ):
        safe_wait -= 1
    effective_poll = safe_poll if safe_wait > 0 else DEFAULT_LEASE_POLL_SECONDS
    return safe_wait, effective_poll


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
        return f"Shared dev environment lease not acquired (exit 75): held by {holder} ({mode}) until {expires_at}."
    lines = [line.strip() for line in (stderr_text or "").splitlines() if line.strip()]
    detail = (lines[-1] if lines else "environment lease busy").replace("\r", " ")[:240]
    if dedicated:
        return (
            f"Broker collection lease not acquired (exit 75, waited up to {int(wait_seconds)}s): "
            f"{detail}; next window resumes from durable cursor."
        )
    return f"Shared dev environment lease not acquired (exit 75): {detail}."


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


def _whole_market_row(wm: dict) -> tuple[str, str, bool]:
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
    if wm.get("fallback_required"):
        parts.append("per-symbol fallback")
    if wm.get("reason"):
        parts.append(str(wm["reason"]))
    ok = status in OK_WHOLE_MARKET_STATUSES
    if wm.get("collection_mode") == "per_symbol" and status in {"partial", "provider_refused", "credential_unavailable"}:
        try:
            due = datetime.fromisoformat(str(wm["completion_due_at"]).replace("Z", "+00:00"))
            ok = due.tzinfo is not None and datetime.now(timezone.utc) < due
        except (KeyError, ValueError, TypeError):
            ok = False
    return status, "; ".join(parts), ok


def evaluate(
    step_outcomes: dict[str, str],
    outcomes_dir: Path,
    *,
    step_reasons: dict[str, str] | None = None,
) -> tuple[list[dict[str, str]], list[str]]:
    """Return (rows, failures). Each row: kind, name, status, reason, ok."""
    rows: list[dict[str, str]] = []
    failures: list[str] = []
    reasons = step_reasons or {}

    def add(kind: str, name: str, status: str, reason: str, ok: bool) -> None:
        rows.append({"kind": kind, "name": name, "status": status, "reason": reason, "ok": "yes" if ok else "no"})
        if not ok:
            failures.append(f"{kind} {name} ({status}{': ' + reason if reason else ''})")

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
                             and isinstance(wm, dict) and _whole_market_row(wm)[2])
            add("connector", connector, status, reason, status in OK_CONNECTOR_STATUSES or collecting_ok)
            if isinstance(wm, dict):
                add("check", "tw_broker_top whole market", *_whole_market_row(wm))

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--broker-prelease-python", action="store_true")
    parser.add_argument("--broker-lease-window", metavar="SCHEDULE", default=None)
    parser.add_argument("--print-wait-seconds", action="store_true")
    parser.add_argument("--lease-busy-summary", type=Path, default=None, metavar="STDERR_FILE")
    parser.add_argument("--schedule", default="")
    parser.add_argument("--wait-seconds", type=int, default=0)
    parser.add_argument("--broker-step-window", metavar="SCHEDULE", default=None)
    parser.add_argument("--plan", metavar="SCHEDULE", default=None, help="print the bounded runtime plan (GITHUB_OUTPUT lines) for this cron schedule and exit")
    parser.add_argument("--finmind-token-present", action="store_true")
    parser.add_argument("--outcomes-dir", type=Path, default=None)
    parser.add_argument("--summary-file", type=Path, default=None, help="job summary file (GITHUB_STEP_SUMMARY)")
    parser.add_argument("--step", action="append", default=[], metavar="ID=OUTCOME")
    parser.add_argument("--step-reason", action="append", default=[], metavar="ID=REASON")
    args = parser.parse_args(argv)
    if args.broker_prelease_python:
        print(broker_prelease_python())
        return 0
    if args.lease_busy_summary is not None:
        try:
            stderr_text = args.lease_busy_summary.read_text(encoding="utf-8", errors="replace")
        except OSError:
            stderr_text = ""
        print(format_lease_busy_summary(stderr_text, schedule=args.schedule, wait_seconds=args.wait_seconds))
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
    rows, failures = evaluate(step_outcomes, args.outcomes_dir, step_reasons=step_reasons)
    text = render(rows, failures)
    if args.summary_file:
        with args.summary_file.open("a", encoding="utf-8") as fh:
            fh.write(text)
    else:
        sys.stdout.write(text)
    for row in rows:
        if row["kind"] == "connector" and row["status"] == "not_yet_published":
            print(f"::notice::Taiwan refresh {row['name']}: not_yet_published (within provider publication tolerance)")
    if failures:
        print("::error::Taiwan refresh failed: " + "; ".join(failures))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
