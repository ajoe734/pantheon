#!/usr/bin/env python3
"""Read-only UTC audit. From the dev compose directory run

docker compose exec -T research-orchestrator-svc python -B - 2026-12-14 < scripts/probe_template_search_same_day_reuse.py

Only the two research JSON files are opened. No service calls or credentials.

Due rule for UTC day D (current `status` is never used):
  - (a) `created_at` is before D 00:00Z, and its close instant (`satisfied_at`
    when set, otherwise `expires_at`) is at or after D+1 00:00Z; or
  - (b) it has at least one `template_search` run dated D (from `run_at` or
    `created_at`).

A demand missing `created_at` or missing both `satisfied_at` and `expires_at`
produces an `undated_demand` error naming the demand (no fallback to `status`).

Accepted leniency: a demand created on D is first due on D+1, and a demand that
closes on D without a run on D is not due on D. Reason: searches run once per
day around 10:00Z, demands are opened inside the cycle, and expiry instants fall
inside the cycle window.
"""
import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re

DUE_RULE_LENIENCY = (
    "A demand created on D is first due on D+1, and a demand that closes on D "
    "without a run on D is not due on D. Reason: searches run once per day around "
    "10:00Z, demands are opened inside the cycle, and expiry instants fall inside "
    "the cycle window."
)


def utc_instant(value):
    if not value:
        return None
    try:
        instant = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(timezone.utc)


def utc_day(value):
    instant = utc_instant(value)
    return None if instant is None else instant.date()


def audit(day, runs, demands):
    day_start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    day_end = day_start + timedelta(days=1)
    by_demand = defaultdict(lambda: {"evaluated": [], "reused": [], "refused": [], "runs": []})
    trials = Counter()
    templates = defaultdict(set)
    counts = Counter()
    seen = set()
    errors = []
    snapshots = []
    completed = set()
    ran_on_day = set()
    for run_id, run in runs.items():
        params = run.get("parameters") or {}
        if params.get("action_type") != "template_search":
            continue
        result = run.get("template_search") or {}
        if utc_day(result.get("run_at") or run.get("created_at")) != day:
            continue
        did = params["demand_id"]
        ran_on_day.add(did)
        by_demand[did]["runs"].append(run_id)
        # A failed executor can have a rejection even without a final snapshot.
        reason = result.get("reason") or (run.get("rejection") or {}).get("detail") or ""
        if run.get("status") == "completed" and reason and reason != "demand_closed" and not reason.startswith(
                "template_search_unavailable:"):
            completed.add(did)
        if run.get("status") in ("failed", "timeout") and not reason.startswith("template_search_unavailable:"):
            errors.append({"failed_run": run_id, "reason": reason})
        snapshots.append((did, {**result, "reason": reason,
                                "run_at": result.get("run_at") or run.get("created_at")}))
    due_demands = set(ran_on_day)
    not_due = {}
    for row in demands:
        did = row["demand_id"]
        result = (row.get("discovery") or {}).get("template_search") or {}
        created_at = utc_instant(row.get("created_at"))
        close_at = utc_instant(row.get("satisfied_at") or row.get("expires_at"))
        if created_at is None or close_at is None:
            errors.append({"undated_demand": did})
        elif did in ran_on_day or (created_at < day_start and close_at >= day_end):
            due_demands.add(did)
        elif created_at >= day_start:
            not_due[did] = "created_on_or_after_day"
        else:
            not_due[did] = "closed_before_day_end_without_run"
        snapshots.append((did, result))

    for did in sorted(due_demands):
        by_demand[did]["due"] = True
        if did not in completed:
            errors.append({"no_completed_search": did})

    # Both stores carry cumulative snapshots. Date and count the original
    # receipt, even if a later run re-published it or its demand has closed.
    for did, result in snapshots:
        for aid, receipt in (result.get("attempts") or {}).items():
            gate = receipt.get("gate") or {}
            if utc_day(receipt.get("attempt_day") or gate.get("timestamp")) != day:
                continue
            identity = (did, aid, gate.get("gate_run_id"))
            if identity in seen:
                continue
            seen.add(identity)
            tid, dataset = receipt["template_id"], receipt["dataset_id"]
            item = {"template_id": tid, "dataset_id": dataset}
            if "reused_from" in receipt:
                by_demand[did]["reused"].append({**item, "from": receipt["reused_from"]})
                continue
            by_demand[did]["evaluated"].append(item)
            counts[dataset, tid] += 1
            family = receipt["family_id"]
            # One trial per fresh receipt, including pre-numeric refusals.
            # family_trial_count itself is a cumulative counter.
            trials[family] += 1
            templates[family].add(tid)
        reason = result.get("reason", "")
        if utc_day(result.get("run_at")) != day or not (
                reason.startswith("template_search_unavailable:") or "market_evaluation_over_" in reason):
            continue
        refusal = {"template_id": result.get("refused_template_id"), "reason": reason}
        if refusal in by_demand[did]["refused"]:
            continue
        by_demand[did]["refused"].append(refusal)
        if reason.startswith("template_search_unavailable:child_"):
            errors.append({"child_failure": did, **refusal})
        elif reason.startswith("template_search_unavailable:") and "market_evaluation_over_memory:" not in reason:
            errors.append({"search_unavailable": did, **refusal})
        if "market_evaluation_over_memory:" not in reason:
            continue
        match = re.search(r"market_evaluation_over_memory:(\d+)\+(\d+):(\d+)", reason)
        if match:
            rss, increment, limit = map(int, match.groups())
            if (rss + increment) * 10 <= limit * 9:
                errors.append({"memory_refusal_within_limit": did, **refusal})
                continue
        errors.append({"memory_refusal": did, **refusal})
    for did, summary in by_demand.items():
        if len(summary["evaluated"]) > 10:
            errors.append({"daily_budget_exceeded": did, "count": len(summary["evaluated"])})
    for (dataset, tid), count in counts.items():
        if count > 1:
            errors.append({"duplicate": tid, "dataset_id": dataset, "count": count})
    if not snapshots or not any(row["runs"] for row in by_demand.values()):
        errors.append("no_template_search_runs")
    return {
        "day": day.isoformat(),
        "due_demands": sorted(due_demands),
        "not_due": dict(sorted(not_due.items())),
        "due_rule_leniency": DUE_RULE_LENIENCY,
        "demands": dict(by_demand),
        "families": {
            f: {"trials_added": n, "distinct_templates": len(templates[f]),
                "templates": sorted(templates[f])}
            for f, n in trials.items()
        },
        "errors": errors,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", type=date.fromisoformat)
    args = parser.parse_args()
    root = Path("/data/research-orchestrator")
    with (root / "research_runs.json").open() as runs, (root / "research_demands.json").open() as demands:
        report = audit(args.day, json.load(runs), json.load(demands))
    print(json.dumps(report, sort_keys=True, indent=2))
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
