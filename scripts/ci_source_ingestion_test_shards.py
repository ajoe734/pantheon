#!/usr/bin/env python3
"""Run the source ingestion test step as deterministic parallel shards.

The Branch CI step used to run one serial pytest over every source ingestion
test and hit its 15 minute timeout.  This runner keeps the same test set but:

* collects the exact same targets, records the collected count and fails if the
  shards together do not run exactly that many tests (nothing silently dropped);
* assigns whole test files to shards with a deterministic greedy
  longest-processing-time rule over a checked-in weight table (unknown files get
  a default weight), so the split never depends on timing noise;
* gives every shard its own SOURCE_INGEST_DATA_DIR (no shared fixed paths);
* runs only this service's package in each interpreter, without rebuilding
  cross-service import roots and scanning sys.modules for every test;
* fails with a clear message when a single test exceeds --max-test-seconds, so
  the next slow test is caught in its own pull request;
* stops itself after --max-total-seconds, below the 25 minute step limit, so the
  shard logs and the unfinished shards are printed before CI kills the step.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TARGETS = ("services/source_ingestion/tests", "services/source_ingestion/test_*.py")
# Both phases run in fresh interpreters for a single service. Keep pytest from
# adding service-local paths to sys.path. Service conftests still apply.
PYTEST_ARGS = ("-q", "-p", "no:cacheprovider", "--confcutdir=services/source_ingestion", "--import-mode=importlib")
DEFAULT_SHARDS = 4
DEFAULT_MAX_TEST_SECONDS = 300.0
# Whole run, collection included. The CI step is killed at 1500s without output;
# the 100s gap covers STOP_GRACE_SECONDS plus printing logs.
DEFAULT_MAX_TOTAL_SECONDS = 1400.0
STOP_GRACE_SECONDS = 30.0
DEFAULT_WEIGHT = 2.0
# Estimated seconds per file for this runner. See source-ingest-ci-step-time
# evidence for the four-shard measurements and fixture adjustments. Small
# files use DEFAULT_WEIGHT. Refresh from the slowest-files output as tests grow.
FILE_WEIGHTS: dict[str, float] = {
    "services/source_ingestion/tests/test_snapshot_current_record_store.py": 635.0,
    "services/source_ingestion/tests/test_snapshot_read_lock_free.py": 520.0,
    "services/source_ingestion/tests/test_intraday_official_market_identity.py": 480.0,
    "services/source_ingestion/tests/test_retention.py": 438.0,
    "services/source_ingestion/tests/test_intraday_snapshot_symbol_identity.py": 330.0,
    "services/source_ingestion/tests/test_finmind_fundamentals_gate_coverage.py": 252.0,
    "services/source_ingestion/tests/test_ingest_receipt_snapshot_refs_bounded.py": 236.0,
    "services/source_ingestion/tests/test_scheduled_connector.py": 220.0,
    "services/source_ingestion/tests/test_daily_bars_store.py": 178.0,
    "services/source_ingestion/tests/test_collector_market_provenance_bound.py": 162.0,
    "services/source_ingestion/tests/test_collector_bundle_connector.py": 148.0,
    "services/source_ingestion/tests/test_hypothesis_extraction.py": 139.0,
    "services/source_ingestion/tests/test_industry_classification_storage_guard.py": 138.0,
    "services/source_ingestion/tests/test_distillation_controller.py": 126.0,
    "services/source_ingestion/tests/test_history_availability.py": 125.0,
    "services/source_ingestion/tests/test_snapshot_min_closes_window.py": 118.0,
    "services/source_ingestion/tests/test_controller_worker.py": 100.0,
    "services/source_ingestion/tests/test_intraday_pending_official_recheck.py": 98.0,
    "services/source_ingestion/tests/test_tw_suspension_holidays_intake.py": 98.0,
    "services/source_ingestion/tests/test_collector_newest_session_hosted_throughput.py": 96.0,
    "services/source_ingestion/tests/test_distillation_queue_lifetime.py": 92.0,
    "services/source_ingestion/tests/test_daily_bars_reader.py": 88.0,
    "services/source_ingestion/tests/test_distillation_worker.py": 84.0,
    "services/source_ingestion/tests/test_intraday_reconcile.py": 79.0,
    "services/source_ingestion/tests/test_collector_bundle_whole_market_day.py": 78.0,
    "services/source_ingestion/tests/test_reconcile_tolerates_newer_state.py": 70.0,
    "services/source_ingestion/tests/test_cold_start_construction_stages.py": 69.0,
    "services/source_ingestion/tests/test_collector_newest_session_progress.py": 69.0,
    "services/source_ingestion/tests/test_refresh_connector_reregistration.py": 64.0,
    "services/source_ingestion/tests/test_steady_tick_overhead.py": 64.0,
    "services/source_ingestion/tests/test_taiwan_official_connectors.py": 57.0,
    "services/source_ingestion/tests/test_discovery_summary.py": 54.0,
    "services/source_ingestion/tests/test_evidence_read_cost.py": 48.0,
    "services/source_ingestion/test_postgres_store.py": 46.0,
    "services/source_ingestion/test_service.py": 45.0,
    "services/source_ingestion/tests/test_cold_start_warmup_scaling.py": 43.0,
    "services/source_ingestion/tests/test_datasets_keyed_write.py": 43.0,
    "services/source_ingestion/tests/test_collector_market_early_fetch_pit.py": 36.0,
    "services/source_ingestion/tests/test_snapshot_universe.py": 36.0,
    "services/source_ingestion/tests/test_finmind_broker_whole_market.py": 35.0,
    "services/source_ingestion/tests/test_intraday_reconciliation_report_bounds.py": 35.0,
    "services/source_ingestion/tests/test_candidate_pool_market_feed.py": 33.0,
    "services/source_ingestion/tests/test_source_observed_from_runs.py": 32.0,
    "services/source_ingestion/tests/test_finmind_broker_backfill.py": 30.0,
    "services/source_ingestion/tests/test_scheduled_connector_tempdir_cleanup.py": 27.0,
    "services/source_ingestion/tests/test_hypothesis_compiler_wiring.py": 26.0,
    "services/source_ingestion/tests/test_demand_priority.py": 25.0,
    "services/source_ingestion/tests/test_collector_outcome_truth.py": 24.0,
    "services/source_ingestion/tests/test_market_snapshot_incremental_read.py": 23.0,
    "services/source_ingestion/tests/test_latest_market_snapshot_compaction.py": 22.0,
    "services/source_ingestion/tests/test_pg_connection_reuse.py": 19.0,
    "services/source_ingestion/tests/test_daily_bars_completion.py": 18.0,
    "services/source_ingestion/tests/test_l12_dist_001_transactional_distillation.py": 18.0,
    "services/source_ingestion/tests/test_ready_covers_snapshot_lookup.py": 17.0,
    "services/source_ingestion/tests/test_finmind_broker_whole_market_per_symbol.py": 16.0,
    "services/source_ingestion/tests/test_finmind_fundamentals_freshness.py": 15.0,
    "services/source_ingestion/tests/test_source_management_import.py": 15.0,
    "services/source_ingestion/tests/test_survivorship_attestation.py": 13.0,
    "services/source_ingestion/tests/test_pipeline_snapshot_dataset_isolation.py": 12.0,
    "services/source_ingestion/tests/test_tw_corporate_action_intake.py": 12.0,
    "services/source_ingestion/tests/test_hypothesis_compiler.py": 11.0,
    "services/source_ingestion/tests/test_latest_market_snapshot_journal_bounded.py": 11.0,
    "services/source_ingestion/tests/test_management_strategy_seeds.py": 11.0,
    "services/source_ingestion/tests/test_intraday_volume_basis.py": 10.0,
    "services/source_ingestion/tests/test_persona_source_reconciler.py": 10.0,
    "services/source_ingestion/tests/test_ingest_schedule_incremental_replay.py": 9.0,
    "services/source_ingestion/tests/test_multi_process_source_reconciliation.py": 9.0,
    "services/source_ingestion/tests/test_pg_store_bootstrap_ddl.py": 9.0,
    "services/source_ingestion/tests/test_feature_catalogue.py": 8.0,
    "services/source_ingestion/tests/test_research_store_publish.py": 8.0,
    "services/source_ingestion/tests/test_listing_hosted_state.py": 7.0,
    "services/source_ingestion/tests/test_intraday_snapshot_projection.py": 6.0,
    "services/source_ingestion/tests/test_latest_market_snapshot_state.py": 6.0,
    "services/source_ingestion/tests/test_provider_management_coverage.py": 6.0,
    "services/source_ingestion/tests/test_research_store_materialize.py": 6.0,
    "services/source_ingestion/tests/test_research_store_materialize_integration.py": 6.0,
    "services/source_ingestion/tests/test_scheduler.py": 6.0,
    "services/source_ingestion/tests/test_store_copy_content_binding.py": 6.0,
    "services/source_ingestion/tests/test_cold_start_stage_bounds.py": 5.0,
    "services/source_ingestion/tests/test_controller_worker_dlq_backlog.py": 5.0,
    "services/source_ingestion/tests/test_management_sources_embed_state.py": 5.0,
    "services/source_ingestion/tests/test_registry_receipt_summary.py": 5.0,
    "services/source_ingestion/test_pg_store.py": 4.0,
    "services/source_ingestion/tests/test_collector_empty_attempt_recovery.py": 4.0,
    "services/source_ingestion/tests/test_controller_worker_manual_once.py": 4.0,
    "services/source_ingestion/tests/test_finmind_fundamentals_history_page.py": 4.0,
    "services/source_ingestion/tests/test_intraday_reconciliation_market_result.py": 4.0,
    "services/source_ingestion/tests/test_intraday_report_symbol_universe.py": 4.0,
    "services/source_ingestion/tests/test_latest_market_snapshot.py": 4.0,
    "services/source_ingestion/tests/test_market_data_foundation.py": 4.0,
    "services/source_ingestion/tests/test_research_store_verified_resolution.py": 4.0,
    "services/source_ingestion/tests/test_snapshot_dual_compose.py": 4.0,
    "services/source_ingestion/tests/test_source_evidence_lookup_plans.py": 4.0,
    "services/source_ingestion/tests/test_source_registry_read_cost.py": 4.0,
    "services/source_ingestion/tests/test_tw_close_reconcile.py": 4.0,
}


def expand_targets() -> list[str]:
    out: list[str] = []
    for target in TARGETS:
        if any(ch in target for ch in "*?["):
            out.extend(sorted(glob.glob(str(REPO_ROOT / target))))
        else:
            out.append(str(REPO_ROOT / target))
    return [os.path.relpath(p, REPO_ROOT) for p in out]


def pytest_env() -> dict[str, str]:
    # The repo-wide conftest normally scrubs these live worker bindings.
    # Remove them before even the first plugin or test module is imported.
    env = os.environ.copy()
    env.pop("PANTHEON_TASK_STATE_STORE_MODE", None)
    env.pop("PANTHEON_TASK_STATE_EVENT_LOG", None)
    return env


def collect(python: str, timeout: float | None = None) -> dict[str, int]:
    """Return {test file: collected test count} for the exact step targets."""
    try:
        proc = subprocess.run(
            [python, "-m", "pytest", "--collect-only", *PYTEST_ARGS, *expand_targets()],
            cwd=REPO_ROOT, env=pytest_env(), capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise SystemExit(f"collection did not finish within {timeout:.0f}s") from None
    if proc.returncode not in (0,):
        sys.stderr.write(proc.stdout + proc.stderr)
        raise SystemExit(f"collection failed (exit {proc.returncode})")
    counts: dict[str, int] = {}
    for line in proc.stdout.splitlines():
        if "::" in line and not line.startswith(" "):
            counts[line.split("::", 1)[0]] = counts.get(line.split("::", 1)[0], 0) + 1
    return counts


def plan_shards(files: list[str], shards: int, weights: dict[str, float] | None = None) -> list[list[str]]:
    """Deterministic greedy LPT assignment of files to shards."""
    weights = FILE_WEIGHTS if weights is None else weights
    ordered = sorted(files, key=lambda f: (-weights.get(f, DEFAULT_WEIGHT), f))
    bins: list[list[str]] = [[] for _ in range(shards)]
    loads = [0.0] * shards
    for f in ordered:
        i = min(range(shards), key=lambda k: (loads[k], k))
        bins[i].append(f)
        loads[i] += weights.get(f, DEFAULT_WEIGHT)
    return [sorted(b) for b in bins]


def slow_tests(junit_paths: list[str], limit: float) -> list[tuple[str, float]]:
    slow = []
    for path in junit_paths:
        for case in ET.parse(path).getroot().iter("testcase"):
            t = float(case.get("time", "0"))
            if t > limit:
                slow.append((f'{case.get("classname")}::{case.get("name")}', t))
    return sorted(slow, key=lambda x: -x[1])


def junit_summary(path: str) -> tuple[int, int, int, int]:
    tests = fail = skip = 0
    for case in ET.parse(path).getroot().iter("testcase"):
        tests += 1
        if case.find("failure") is not None or case.find("error") is not None:
            fail += 1
        if case.find("skipped") is not None:
            skip += 1
    return tests, fail, skip, 0


def kill_group(proc: subprocess.Popen) -> None:
    """Kill a shard and anything its tests started (each shard leads its own group)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def stop_shards(procs: list[subprocess.Popen], grace: float) -> None:
    """Interrupt shards so pytest reports where it was, then kill what is left."""
    for proc in procs:
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
    end = time.monotonic() + grace
    for proc in procs:
        try:
            proc.wait(timeout=max(0.0, end - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
        kill_group(proc)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--shards", type=int, default=DEFAULT_SHARDS)
    ap.add_argument("--max-test-seconds", type=float, default=DEFAULT_MAX_TEST_SECONDS)
    ap.add_argument("--max-total-seconds", type=float, default=DEFAULT_MAX_TOTAL_SECONDS,
                    help="stop unfinished shards, print their logs and fail after this long")
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--report", help="write a JSON report (counts, per-file and per-shard durations)")
    ap.add_argument("--print-plan", action="store_true")
    ap.add_argument("pytest_args", nargs="*", help="extra pytest args")
    args = ap.parse_args(argv)

    deadline = time.monotonic() + args.max_total_seconds
    counts = collect(args.python, args.max_total_seconds)
    expected = sum(counts.values())
    plan = plan_shards(sorted(counts), args.shards)
    if args.print_plan:
        print(json.dumps(plan, indent=2))
    print(f"collected {expected} tests in {len(counts)} files; {args.shards} shards", flush=True)

    workdir = Path(tempfile.mkdtemp(prefix="source-ingest-shards-"))
    running = {}
    started = time.monotonic()
    failed = False
    ran = 0
    skipped = 0
    shard_info = []
    junits = []

    def finish(i: int, unfinished: bool) -> None:
        nonlocal failed, ran, skipped
        proc, junit, logpath, t0 = running.pop(i)
        rc = proc.returncode
        try:
            suite = ET.parse(junit).getroot() if junit.exists() else None
        except ET.ParseError:  # killed while writing it
            suite = None
        node = suite if suite is None or suite.tag == "testsuite" else suite.find("testsuite")
        dur = float(node.get("time", "0")) if node is not None else time.monotonic() - t0
        state = "UNFINISHED, stopped at total limit, " if unfinished else ""
        print(f"::group::shard {i} ({state}exit {rc}, {dur:.0f}s)")
        print(logpath.read_text(errors="replace")[-6000 if rc or unfinished else -1500:])
        print("::endgroup::", flush=True)
        shard_info.append({"shard": i, "exit": rc, "seconds": round(dur, 1), "unfinished": unfinished,
                           "files": plan[i]})
        if rc != 0 or unfinished:
            failed = True
        if suite is not None:
            t, _, s, _ = junit_summary(str(junit))
            ran += t
            skipped += s
            junits.append(str(junit))

    # A terminated runner must not leave shards behind.
    previous = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        for i, files in enumerate(plan):
            if not files:
                continue
            data_dir = workdir / f"data-{i}"
            data_dir.mkdir()
            env = dict(pytest_env(), SOURCE_INGEST_DATA_DIR=str(data_dir))
            junit = workdir / f"junit-{i}.xml"
            logpath = workdir / f"shard-{i}.log"
            cmd = [args.python, "-m", "pytest", *PYTEST_ARGS, f"--junitxml={junit}", "-o", "junit_family=xunit1",
                   "--durations=10", *args.pytest_args, *files]
            with logpath.open("w") as log:
                proc = subprocess.Popen(cmd, cwd=REPO_ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                                        start_new_session=True)
            running[i] = (proc, junit, logpath, time.monotonic())
        while running and time.monotonic() < deadline:
            for i in [i for i, entry in running.items() if entry[0].poll() is not None]:
                finish(i, unfinished=False)
            time.sleep(0.2)
        unfinished = [i for i, entry in running.items() if entry[0].poll() is None]
        if unfinished:
            print(f"ERROR: total limit of {args.max_total_seconds:.0f}s reached; stopping unfinished shards {unfinished}",
                  flush=True)
            stop_shards([running[i][0] for i in unfinished], STOP_GRACE_SECONDS)
        for i in list(running):
            finish(i, unfinished=i in unfinished)
    finally:
        for entry in running.values():
            kill_group(entry[0])
        signal.signal(signal.SIGTERM, previous)
    shard_info.sort(key=lambda x: x["shard"])
    total = time.monotonic() - started
    print(f"{'shards stopped after' if unfinished else 'all shards finished in'} {total:.0f}s; ran {ran} (skipped {skipped}) of {expected} collected")
    for i in unfinished:
        print(f"ERROR: shard {i} did not finish; its files: {' '.join(plan[i])}")
    if ran != expected and not unfinished:
        print(f"ERROR: collected {expected} tests but shards ran {ran}; a test was dropped or duplicated")
        failed = True
    slow = slow_tests(junits, args.max_test_seconds)
    for name, t in slow:
        print(f"ERROR: test took {t:.0f}s, over the {args.max_test_seconds:.0f}s per-test limit: {name}. "
              "Make it cheaper or shard/mark it deliberately in scripts/ci_source_ingestion_test_shards.py.")
    if slow:
        failed = True
    per_file: dict[str, float] = {}
    for jp in junits:
        for case in ET.parse(jp).getroot().iter("testcase"):
            f = case.get("file") or case.get("classname", "")
            per_file[f] = per_file.get(f, 0.0) + float(case.get("time", "0"))
    per_file = {f: round(t, 1) for f, t in sorted(per_file.items(), key=lambda x: (-x[1], x[0]))}
    print("::group::slowest files (measured seconds, weight)")
    for f, t in list(per_file.items())[:40]:
        print(f"{t:8.1f} {FILE_WEIGHTS.get(f, 'unlisted')!s:>8} {f}")
    print("::endgroup::")
    if args.report:
        Path(args.report).write_text(json.dumps({
            "collected": expected, "ran": ran, "skipped": skipped, "total_seconds": round(total, 1),
            "unfinished_shards": unfinished, "shards": shard_info, "per_file_seconds": per_file,
        }, indent=2))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
