"""Read-only retention and snapshot checks.

Run this module directly for dry-run evidence only. The scheduled state probe calls main() to
check the current mode, including completed enforcement after cutover.

GET only; never calls /retention/run. Reads GET /api/source-ingest/retention (RetentionSweeper.health) and
GET /health (snapshot mode and latest_market_snapshot_journal.snapshot_current.mismatch_count). Only a report dated
after ``FIXED_AFTER`` counts. The mismatch counter lives in memory and restarts at 0 with the service.
Exit 0 passed, 1 failed, 77 for an unset URL, no report yet or a valid date on or before ``FIXED_AFTER``.
"""
from __future__ import annotations

import json
import os
import urllib.request
from datetime import date
from typing import Any, Mapping

from acceptance.daily_bars_volume import resolve_base_url

FIXED_AFTER = date(2026, 12, 24)  # the blocked report of that day predates the pin wiring
STORES = ("daily_bars", "lineage", "snapshot_current", "keyed", "volume_components")  # retention.STORES
COUNTS = ("would_delete_rows", "would_delete_partitions", "would_delete_bytes")
DELETED = ("deleted_rows", "deleted_partitions", "deleted_bytes")


def _report_day(retention: Mapping[str, Any]) -> date | None:
    raw = retention.get("last_run_date")
    if not isinstance(raw, str):
        return None
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        return None
    # fromisoformat also accepts compact dates and ISO week dates.
    return day if day.isoformat() == raw else None


def has_report(retention: Mapping[str, Any]) -> bool:
    """Only skip confirmed absence or an old report. Leave malformed replies for validation."""
    alarm = retention.get("alarm")
    if alarm == "retention_report_unreadable":
        return True
    if alarm == "retention_never_ran":
        return any(retention.get(key) is not None for key in ("last_run_date", "last_run_status", "stores"))
    day = _report_day(retention)
    return day is None or day > FIXED_AFTER


def _valid_count(value: Any) -> bool:
    return type(value) is int and value >= 0  # bool is an int subclass


def retention_problems(retention: Mapping[str, Any]) -> list[str]:
    """Strict pre-cutover evidence. Never infer the expected mode from the service."""
    return _report_problems(retention, expected_mode="dry_run")


def _report_problems(retention: Mapping[str, Any], *, expected_mode: str) -> list[str]:
    enforcing = expected_mode == "enforce"
    problems: list[str] = []
    if retention.get("alarm") == "retention_report_unreadable":
        problems.append(f"retention report unreadable: {retention.get('last_run_reason')}")
    elif retention.get("alarm") == "retention_never_ran":
        problems.append("retention_never_ran conflicts with report data")
    elif retention.get("alarm"):
        problems.append(f"retention alarm: {retention['alarm']}")
    day = _report_day(retention)
    if day is None:
        problems.append("last_run_date is missing or invalid (expected YYYY-MM-DD)")
    elif day <= FIXED_AFTER:
        problems.append(f"last_run_date must be after {FIXED_AFTER}")
    if retention.get("mode_problem") not in (None, "") or retention.get("last_run_mode_problem"):
        # sweep_mode includes the raw environment value in the diagnostic.
        problems.append("mode_problem reported by the retention service")
    status = retention.get("last_run_status")
    expected_status = "completed" if enforcing else "dry_run"
    if status != expected_status:
        problems.append(f"last_run_status is {status!r}, expected {expected_status!r} (reason: {retention.get('last_run_reason')})")
    # Older dry-run health payloads signal unresolved pins through blocked status only.
    if (enforcing or "pins_resolved" in retention) and retention.get("pins_resolved") is not True:
        problems.append("pin resolution not confirmed")
    for key in ("last_run_mode", "mode"):
        if retention.get(key) != expected_mode:
            problems.append(f"{key} is {retention.get(key)!r}, expected {expected_mode!r}")
    # A blocked listing still reports status dry_run, with zero counts that were never planned.
    warrant = retention.get("warrant_step") or {}
    if warrant.get("status") != "ok":
        problems.append(f"warrant_step is {warrant.get('status')!r} (reason: {warrant.get('reason')})")
    stores = retention.get("stores") or {}
    for name in STORES:
        store = stores.get(name)
        if not isinstance(store, Mapping):
            problems.append(f"stores.{name} is missing")
            continue
        for marker in ("blocked", "refused", "note"):
            if store.get(marker):
                problems.append(f"stores.{name} {marker}: {store[marker]}")
        if not enforcing and any(field in store and (not _valid_count(store[field]) or store[field] != 0)
                                 for field in DELETED):
            problems.append(f"stores.{name} has invalid or nonzero dry-run deletion counts")
        for field in (COUNTS + DELETED if enforcing else COUNTS):
            if not _valid_count(store.get(field)):
                problems.append(f"stores.{name}.{field} is missing or invalid (expected a non-negative integer)")
    return problems


def snapshot_problems(health: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    journal = health.get("latest_market_snapshot_journal") or {}
    for label, mode in (("market_snapshot_store", health.get("market_snapshot_store")),
                        ("latest_market_snapshot_journal.store_mode", journal.get("store_mode"))):
        if mode != "dual":
            problems.append(f"{label} is {mode!r}, not 'dual'")
    current = journal.get("snapshot_current") or {}
    mismatches = current.get("mismatch_count")
    if type(mismatches) is not int:
        problems.append(f"snapshot_current.mismatch_count is missing (reason: {current.get('reason')})")
    elif mismatches != 0:
        problems.append(f"snapshot_current.mismatch_count is {mismatches}")
    if current.get("shadow_error"):
        problems.append(f"snapshot_current.shadow_error: {current['shadow_error']}")
    return problems


def summary(retention: Mapping[str, Any]) -> str:
    """Report date and per store counts, the figures the original task records."""
    stores = retention.get("stores") or {}
    enforcing = retention.get("mode") == "enforce"
    lines = [f"run_date {_report_day(retention) or 'invalid'} at {retention.get('last_run_at')}, "
             f"mode {retention.get('mode')}, status {retention.get('last_run_status')}, alarm {retention.get('alarm')}"]
    for name in STORES:
        store = stores.get(name)
        if not isinstance(store, Mapping):
            lines.append(f"  {name}: missing")
            continue
        counts = []
        for field in (DELETED if enforcing else COUNTS):
            value = store.get(field)
            counts.append(f"{field.rsplit('_', 1)[-1]} {value if _valid_count(value) else 'invalid'}")
        action = "deleted" if enforcing else "would delete"
        lines.append(f"  {name}: {action} {', '.join(counts)}")
    return "\n".join(lines)


def fetch(base_url: str, path: str) -> Mapping[str, Any]:
    request = urllib.request.Request(f"{base_url.rstrip('/')}{path}", method="GET")
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - base URL comes from the stage environment
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path} did not return a JSON object")
    return payload


def main(*, require_dry_run: bool = False) -> int:
    base = resolve_base_url(os.environ)
    if not base:
        print("skipped: ACCEPTANCE_SOURCE_INGEST_URL is not set")
        return 77
    try:
        retention = fetch(base, "/api/source-ingest/retention")
        if not has_report(retention):
            print(f"skipped: no retention report after {FIXED_AFTER} (last run {retention.get('last_run_date')})")
            return 77
        if not require_dry_run and retention.get("mode") == "enforce":
            problems = _report_problems(retention, expected_mode="enforce")
        else:
            problems = retention_problems(retention)
        problems += snapshot_problems(fetch(base, "/health"))
        detail = summary(retention)
    except Exception as exc:  # noqa: BLE001 - an unreadable service is a failed check, not a pass
        print(f"failed: {type(exc).__name__}: {exc}"[:300])
        return 1
    # The stage keeps the last 2000 characters, so the verdict and counts come last.
    for problem in problems[:8]:
        print(f"  problem: {problem[:150]}")
    print(("failed: " if problems else "passed: ") + detail)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(require_dry_run=True))
