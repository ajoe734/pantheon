#!/usr/bin/env python3
"""Read-only UTC audit. From the dev compose directory run

docker compose exec -T research-orchestrator-svc python -B - 2026-12-14 < scripts/probe_template_search_same_day_reuse.py

Only the two research JSON files are opened. No service calls or credentials.
"""
import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
import json
from pathlib import Path
import re


def utc_day(value):
    if not value:
        return None
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return instant.astimezone(timezone.utc).date()


def audit(day, runs, demands):
    by_demand = defaultdict(lambda: {"evaluated": [], "reused": [], "refused": [], "runs": []})
    trials = Counter()
    templates = defaultdict(set)
    counts = Counter()
    seen = set()
    errors = []
    snapshots = []
    completed = set()
    for run_id, run in runs.items():
        params = run.get("parameters") or {}
        if params.get("action_type") != "template_search":
            continue
        result = run.get("template_search") or {}
        if utc_day(result.get("run_at") or run.get("created_at")) != day:
            continue
        did = params["demand_id"]
        by_demand[did]["runs"].append(run_id)
        if run.get("status") == "completed" and result.get("reason") not in (None, "demand_closed"):
            completed.add(did)
        # A failed executor can have a rejection even without a final snapshot.
        reason = result.get("reason") or (run.get("rejection") or {}).get("detail") or ""
        snapshots.append((did, {**result, "reason": reason,
                                "run_at": result.get("run_at") or run.get("created_at")}))
    for row in demands:
        did = row["demand_id"]
        result = (row.get("discovery") or {}).get("template_search") or {}
        if row["status"] == "open":
            by_demand[did]["open"] = True
            if did not in completed:
                errors.append({"no_completed_search": did})
        snapshots.append((did, result))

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
        if "market_evaluation_over_memory:" not in reason:
            continue
        match = re.search(r"market_evaluation_over_memory:(\d+)\+(\d+):(\d+)", reason)
        if match:
            rss, increment, limit = map(int, match.groups())
            if (rss + increment) * 10 <= limit * 9:
                errors.append({"memory_refusal_within_limit": did, **refusal})
                continue
        errors.append({"memory_refusal": did, **refusal})
    for (dataset, tid), count in counts.items():
        if count > 1:
            errors.append({"duplicate": tid, "dataset_id": dataset, "count": count})
    if not snapshots or not any(row["runs"] for row in by_demand.values()):
        errors.append("no_template_search_runs")
    return {"day": day.isoformat(), "demands": dict(by_demand),
            "families": {f: {"trials_added": n, "distinct_templates": len(templates[f]),
                             "templates": sorted(templates[f])} for f, n in trials.items()},
            "errors": errors}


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
