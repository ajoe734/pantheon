#!/usr/bin/env python3
"""Read-only UTC timing audit of one day's template searches. From the dev compose directory run

docker compose exec -T research-orchestrator-svc python -B - 2026-12-23 < scripts/probe_template_search_timing.py

Only research_runs.json is opened. No service calls or credentials. A run belongs to the UTC day of its
template_search.run_at, or of created_at when run_at is missing (as in probe_template_search_same_day_reuse.py).
For each template_search run of the day it prints, in seconds:

  start_to_gate  run created_at -> template_search.run_at (queue and set-up before the first backtest)
  gate           one value per freshly evaluated attempt: the attempt's gate.timestamp minus the previous
                 attempt's gate.timestamp (the first attempt: minus run_at). Reused receipts take no gate time.
  gate_to_done   the last gate.timestamp -> the run's completed_at (or updated_at)
  evaluations    the number of templates the run evaluated (reused receipts not counted), with its reason

then the median and maximum gate seconds over the day. Exit 0 only when the median is at most 60 s, the
maximum at most 150 s, at least one gate was measured, and every run that evaluated something new has gate
times. A run that only reused receipts has none and is not an error.
"""
import argparse
from datetime import date, datetime, timezone
import json
from pathlib import Path
from statistics import median

MEDIAN_LIMIT_SECONDS = 60.0
MAX_LIMIT_SECONDS = 150.0


def instant(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def seconds(later, earlier):
    return None if later is None or earlier is None else round((later - earlier).total_seconds(), 3)


def evaluated_without_time(day, result):
    """Whether a run without gate times evaluated something new.

    attempts is the demand's cumulative snapshot, so a dated receipt of an earlier search is no evidence of
    work in this run: only the run's own counter, or an unreused receipt of this day without a gate time, is.
    """
    return (result.get("templates_attempted") or 0) > 0 or any(
        "reused_from" not in receipt
        and not (receipt.get("gate") or {}).get("timestamp")
        and receipt.get("attempt_day") in (None, day.isoformat())
        for receipt in (result.get("attempts") or {}).values())


def audit(day, runs):
    rows, gates, errors = [], [], []
    for run_id in sorted(runs):
        run = runs[run_id]
        if (run.get("parameters") or {}).get("action_type") != "template_search":
            continue
        result = run.get("template_search") or {}
        created, run_at = instant(run.get("created_at")), instant(result.get("run_at"))
        started = run_at or created
        if started is None or started.date() != day:
            continue
        stamps = sorted(
            stamp for receipt in (result.get("attempts") or {}).values()
            if "reused_from" not in receipt
            and (stamp := instant((receipt.get("gate") or {}).get("timestamp"))) is not None
            and (run_at is None or stamp >= run_at))
        done = instant(run.get("completed_at") or run.get("updated_at"))
        durations, previous = [], run_at
        for stamp in stamps:
            if previous is not None:
                durations.append(seconds(stamp, previous))
            previous = stamp
        if not stamps and evaluated_without_time(day, result):
            errors.append({"no_gate_measured": run_id})
        elif stamps and run_at is None:
            errors.append({"gate_without_run_at": run_id})
        gates.extend(durations)
        rows.append({"run_id": run_id, "start_to_gate": seconds(run_at, created), "gate": durations,
                     # The run's own counter; runs recorded without it show their measured gate times.
                     "evaluations": result.get("templates_attempted", len(stamps)),
                     "reason": result.get("reason"),
                     "gate_to_done": seconds(done, stamps[-1]) if stamps else None})
    if not rows:
        errors.append("no_template_search_runs")
    report = {"day": day.isoformat(), "runs": rows, "gate_count": len(gates),
              "median_gate_seconds": median(gates) if gates else None,
              "max_gate_seconds": max(gates) if gates else None, "errors": errors}
    if not gates:
        errors.append("no_gate_seconds")
    elif report["median_gate_seconds"] > MEDIAN_LIMIT_SECONDS:
        errors.append({"median_over": MEDIAN_LIMIT_SECONDS, "median": report["median_gate_seconds"]})
    if gates and report["max_gate_seconds"] > MAX_LIMIT_SECONDS:
        errors.append({"max_over": MAX_LIMIT_SECONDS, "max": report["max_gate_seconds"]})
    return report


def main(argv=None, root=Path("/data/research-orchestrator")):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", type=date.fromisoformat)
    args = parser.parse_args(argv)
    with (root / "research_runs.json").open() as handle:
        report = audit(args.day, json.load(handle))
    print(json.dumps(report, sort_keys=True, indent=2))
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
