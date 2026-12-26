"""Retention dry run and snapshot dual-write readback (SOURCE-RETENTION-PINS-WIRED-20261224).

GET only; never calls /retention/run. Reads GET /api/source-ingest/retention (RetentionSweeper.health) and
GET /health (snapshot mode and latest_market_snapshot_journal.snapshot_current.mismatch_count). Only a report dated
after ``FIXED_AFTER`` counts. The mismatch counter lives in memory and restarts at 0 with the service.
Exit 0 passed, 1 failed, 77 when the service URL is unset or there is no report after ``FIXED_AFTER``.
"""
from __future__ import annotations

import json
import os
import urllib.request
from typing import Any, Mapping

from acceptance.daily_bars_volume import resolve_base_url

FIXED_AFTER = "2026-12-24"  # the blocked report of that day was written by the container without the pin wiring
STORES = ("daily_bars", "lineage", "snapshot_current", "keyed", "volume_components")  # retention.STORES
COUNTS = ("would_delete_rows", "would_delete_partitions", "would_delete_bytes")


def has_report(retention: Mapping[str, Any]) -> bool:
    """False only when the service says there is no report newer than the fix; an unreadable report is not that."""
    if retention.get("alarm") == "retention_never_ran":
        return False
    day = retention.get("last_run_date")
    return not (isinstance(day, str) and day <= FIXED_AFTER)


def retention_problems(retention: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    if retention.get("alarm") == "retention_report_unreadable":
        problems.append(f"retention report unreadable: {retention.get('last_run_reason')}")
    if not isinstance(retention.get("last_run_date"), str):
        problems.append("last_run_date is missing")
    status = retention.get("last_run_status")
    if status != "dry_run":
        problems.append(f"last_run_status is {status!r}, not 'dry_run' (reason: {retention.get('last_run_reason')})")
    for key in ("last_run_mode", "mode"):
        if retention.get(key) != "dry_run":
            problems.append(f"{key} is {retention.get(key)!r}, not 'dry_run'")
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
        for field in COUNTS:
            if type(store.get(field)) is not int:
                problems.append(f"stores.{name}.{field} is missing")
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
    lines = [f"run_date {retention.get('last_run_date')} at {retention.get('last_run_at')}, "
             f"status {retention.get('last_run_status')}, alarm {retention.get('alarm')}"]
    for name in STORES:
        store = stores.get(name) or {}
        lines.append(f"  {name}: would delete rows {store.get('would_delete_rows')}, partitions "
                     f"{store.get('would_delete_partitions')}, bytes {store.get('would_delete_bytes')}")
    return "\n".join(lines)


def fetch(base_url: str, path: str) -> Mapping[str, Any]:
    request = urllib.request.Request(f"{base_url.rstrip('/')}{path}", method="GET")
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - base URL comes from the stage environment
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path} did not return a JSON object")
    return payload


def main() -> int:
    base = resolve_base_url(os.environ)
    if not base:
        print("skipped: ACCEPTANCE_SOURCE_INGEST_URL is not set")
        return 77
    try:
        retention = fetch(base, "/api/source-ingest/retention")
        if not has_report(retention):
            print(f"skipped: no retention report after {FIXED_AFTER} (last run {retention.get('last_run_date')})")
            return 77
        problems = retention_problems(retention) + snapshot_problems(fetch(base, "/health"))
        detail = summary(retention)
    except Exception as exc:  # noqa: BLE001 - an unreadable service is a failed check, not a pass
        print(f"failed: {type(exc).__name__}: {exc}"[:300])
        return 1
    # The stage keeps the last 2000 characters, so the verdict and counts come last.
    for problem in problems[:8]:
        print(f"  problem: {problem[:150]}")
    print(("failed: " if problems else "passed: ") + detail)
    return 1 if problems else 0
