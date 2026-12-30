#!/usr/bin/env python3
"""Read-only UTC timing audit of one day's template searches. From the dev compose directory run

docker compose exec -T research-orchestrator-svc python -B - 2026-12-23 < scripts/probe_template_search_timing.py

Reads research_runs.json and, when present, research_demands.json for missing receipts. No service calls or credentials. A run belongs to the UTC day of its
template_search.run_at, or of created_at when run_at is missing (as in probe_template_search_same_day_reuse.py).
For each template_search run of the day it prints, in seconds:

  start_to_gate  run created_at -> template_search.run_at (queue and set-up before the first backtest)
  gate           one value per freshly evaluated attempt: the attempt's gate.timestamp minus the previous
                 attempt's gate.timestamp (the first attempt: minus run_at). Reused receipts take no gate time.
  gate_to_done   the last gate.timestamp -> the run's completed_at (or updated_at)
  evaluations    the number of templates the run evaluated (reused receipts not counted), with its reason

then the median and maximum gate seconds over the day. Exit 0 only when the median is at most 60 s, the
maximum at most 150 s, at least one gate was measured, and every run that evaluated something new has gate
times. Failures and unlinked daily receipts remain errors even after retry. Each logical gate contributes
once. A run that only reused receipts has none and is not an error.

Append --verify-backtests to compare fresh daily performance groups with the W3
baseline and recheck the seven daily numerical decisions. Equal metrics alone
cannot prove equal orders. Diversity is descriptive, with no new admission floor.
"""
import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
import json
import math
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


def _verified_performance(gate):
    """Independent readback of the daily template gate, including undefined Sharpes."""
    result, = [r for r in gate["results"] if r["criterion_id"] == "real_backtest_validation"]
    d = result["details"]
    costs = d["transaction_costs"]
    n = d["family_total_trial_count"]
    threshold = round(0.50 + 0.25 * math.sqrt(2 * math.log(n)), 6)
    if (not d["backtest_run_id"] or d["deflated_sharpe_threshold"] != threshold
            or d["mandate_max_drawdown"] != 0.25
            or d["fill_convention"] != "daily_decision_close_d_fills_open_d_plus_1"
            or costs["applied_on_every_fill"] is not True
            or not costs["citations"]
            or (costs["commission_rate"], costs["equity_transaction_tax_rate"], costs["etf_transaction_tax_rate"])
            != (0.001425, 0.003, 0.001)):
        raise ValueError("daily gate policy mismatch")
    training, oos = d["in_sample_sharpe_ratio"], d["out_of_sample_sharpe_ratio"]
    hold, index = d["buy_and_hold_sharpe_ratio"], d["tw_0050_sharpe_ratio"]
    drawdown, trips = d["out_of_sample_max_drawdown"], d["out_of_sample_round_trips"]
    folds, returns = tuple(d["walk_forward_fold_sharpes"]), tuple(d["walk_forward_fold_returns"])
    if len(folds) != 3 or len(returns) != 3:
        raise ValueError("expected three folds")

    def finite(x):
        return type(x) in (float, int) and math.isfinite(x)

    positive = [r for r in returns if finite(r) and r > 0]
    checks = {
        "sharpe_values_finite": all(map(finite, (training, oos, hold, index, *folds))),
        "oos_sharpe_positive_after_costs": finite(oos) and oos > 0,
        "oos_sharpe_exceeds_deflated_threshold": finite(oos) and oos > threshold,
        "oos_sharpe_beats_buy_and_hold": finite(oos) and finite(hold) and oos > hold,
        "oos_max_drawdown_within_mandate": finite(drawdown) and drawdown <= 0.25,
        "oos_minimum_round_trips_met": trips >= 20,
        "walk_forward_consistent_across_folds": all(finite(s) and s > 0 for s in folds)
        and len(positive) >= 2 and max(positive) / sum(positive) < 1,
    }
    if (set(d["checks"]) != set(checks) or any(d["checks"][k] is not v for k, v in checks.items())
            or result["passed"] is not all(checks.values())):
        raise ValueError("daily gate decisions disagree")
    return d["backtest_run_id"], (training, oos, drawdown, trips, hold, index, folds, returns,
                                  d["out_of_sample_total_return"])


def audit(day, runs, demands=(), *, verify_backtests=False):
    rows, gates, errors = [], [], []
    seen = set()
    backtests, groups, by_demand = set(), Counter(), defaultdict(set)
    for run_id in sorted(runs):
        run = runs[run_id]
        if (run.get("parameters") or {}).get("action_type") != "template_search":
            continue
        result = run.get("template_search") or {}
        created, run_at = instant(run.get("created_at")), instant(result.get("run_at"))
        started = run_at or created
        if started is None or started.date() != day:
            continue
        params = run["parameters"]
        reason = result.get("reason") or (run.get("rejection") or {}).get("detail") or ""
        if run.get("status") in ("failed", "timeout") or reason.startswith("template_search_unavailable:"):
            errors.append({"failed_run": run_id, "reason": reason})
        # A retry can contain all its parent's evidence. Keep prior timestamps as
        # interval boundaries without including the same gate in the median twice.
        stamps = []
        for aid, receipt in (result.get("attempts") or {}).items():
            if "reused_from" in receipt or receipt.get("attempt_day") not in (None, day.isoformat()):
                continue
            gate = receipt.get("gate") or {}
            stamp = instant(gate.get("timestamp"))
            if stamp is not None and (run_at is None or stamp >= run_at):
                identity = (params.get("demand_id", run_id), aid, gate.get("gate_run_id"))
                stamps.append((stamp, identity))
        stamps.sort(key=lambda item: item[0])
        done = instant(run.get("completed_at") or run.get("updated_at"))
        if result.get("start_upper_bound"):
            errors.append({"original_start_unknown": run_id})
        durations, previous = [], None if result.get("start_upper_bound") else run_at
        for stamp, identity in stamps:
            if verify_backtests and identity not in seen:
                did, aid, _ = identity
                try:
                    backtest, metrics = _verified_performance(result["attempts"][aid]["gate"])
                    if backtest in backtests:
                        raise ValueError("duplicate backtest id")
                    groups[metrics] += 1
                    by_demand[did].add(metrics)
                    backtests.add(backtest)
                except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                    errors.append({"unverified_backtest": aid, "reason": str(exc)})
            if previous is not None and identity not in seen:
                durations.append(seconds(stamp, previous))
            seen.add(identity)
            previous = stamp
        if not stamps and evaluated_without_time(day, result):
            errors.append({"no_gate_measured": run_id})
        elif stamps and run_at is None:
            errors.append({"gate_without_run_at": run_id})
        elif (result.get("templates_attempted") or 0) > len(stamps):
            errors.append({"missing_gate_times": run_id})
        gates.extend(durations)
        queued = seconds(run_at, created)
        rows.append({"run_id": run_id, "start_to_gate": queued if queued is not None and queued >= 0
                     and not result.get("start_upper_bound") else None, "gate": durations,
                     # The run's own counter; runs recorded without it show their measured gate times.
                     "evaluations": result.get("templates_attempted", len(stamps)),
                     "reason": reason or None,
                     "gate_to_done": seconds(done, stamps[-1][0]) if stamps else None})
    # Legacy failures erased the run view. Expose held gates separately: the
    # original start cannot be inferred from queue time or the overwritten run_at.
    for demand in demands:
        did = demand["demand_id"]
        search = (demand.get("discovery") or {}).get("template_search") or {}
        unlinked = [aid for aid, receipt in (search.get("attempts") or {}).items()
                    if receipt.get("attempt_day") == day.isoformat() and "reused_from" not in receipt
                    and (did, aid, (receipt.get("gate") or {}).get("gate_run_id")) not in seen]
        if unlinked:
            errors.append({"unlinked_fresh": did, "count": len(unlinked)})
    if not rows:
        errors.append("no_template_search_runs")
    report = {"day": day.isoformat(), "runs": rows, "gate_count": len(gates),
              "median_gate_seconds": median(gates) if gates else None,
              "max_gate_seconds": max(gates) if gates else None, "errors": errors}
    if verify_backtests:
        report["backtests"] = {"verified": len(backtests), "decisions_checked": 7 * len(backtests),
                               "performance_groups": len(groups), "largest_group": max(groups.values(), default=0),
                               "groups_by_demand": {did: len(values) for did, values in by_demand.items()}}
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
    parser.add_argument("--verify-backtests", action="store_true")
    args = parser.parse_args(argv)
    with (root / "research_runs.json").open() as handle:
        runs = json.load(handle)
    path = root / "research_demands.json"
    report = audit(args.day, runs, json.loads(path.read_text()) if path.exists() else (),
                   verify_backtests=args.verify_backtests)
    print(json.dumps(report, sort_keys=True, indent=2))
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
