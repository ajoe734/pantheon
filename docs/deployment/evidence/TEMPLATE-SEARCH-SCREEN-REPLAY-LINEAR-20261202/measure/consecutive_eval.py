"""Measure two consecutive complete template evaluations in one isolated worker process.

Uses the original authorized replay harness and recorded TWSE export with the same
official non-traded symbol exclusions and unmodified TemplateDemandSearch guard
semantics. Writes only inside a process-scoped TemporaryDirectory removed on exit.
"""
from __future__ import annotations

import argparse
import gc
import importlib.metadata
import importlib.util
import json
import os
import resource
import sys
import tempfile
import threading
import time
from functools import wraps
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import OFFICIAL_NON_TRADED_SYMBOLS, dataset_and_market, export_sha256  # noqa: E402
from services.registry.alpha_template import (  # noqa: E402
    build_alpha_template_registry_payload,
    load_library_templates,
)
from services.research import template_demand_search as tds  # noqa: E402
from services.research.alpha_replication.shared_stores import (  # noqa: E402
    SharedBacktestRunStore,
    SharedReplicationGate,
)
from services.research.replication import gate as gate_module  # noqa: E402
from services.research.research_demand import ResearchDemandStore  # noqa: E402

PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
MIB = 1024 * 1024


def _mib(value: int | None) -> float | None:
    return round(value / MIB, 2) if value is not None else None


def rss_bytes() -> int:
    return int(Path("/proc/self/statm").read_text(encoding="utf-8").split()[1]) * PAGE_SIZE


def proc_status_bytes() -> dict[str, int | None]:
    wanted = ("VmRSS", "VmHWM", "RssAnon", "RssFile", "RssShmem")
    out: dict[str, int | None] = {k: None for k in wanted}
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            key = line.split(":", 1)[0]
            if key in out:
                parts = line.split()
                if len(parts) >= 2:
                    out[key] = int(parts[1]) * 1024
    except OSError:
        pass
    return out


def ru_maxrss_bytes() -> int:
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024


def _read_int_or_str(path: Path) -> int | str | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        return int(raw)
    except ValueError:
        return raw


def _cgroup_mem(root: Path) -> dict[str, object]:
    out: dict[str, object] = {f"memory_{k}": _read_int_or_str(root / f"memory.{k}") for k in ("max", "current", "peak")}
    try:
        events = {}
        for line in (root / "memory.events").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] in ("max", "oom", "oom_kill"):
                events[parts[0]] = int(parts[1])
        out["memory_events"] = events
    except (OSError, ValueError):
        out["memory_events"] = None
    return out


def cgroup_snapshot() -> dict[str, object]:
    try:
        proc_cgroup = Path("/proc/self/cgroup").read_text(encoding="utf-8").strip()
    except OSError:
        proc_cgroup = None
    root_files = _cgroup_mem(Path("/sys/fs/cgroup"))
    session_path, session_files = None, None
    for line in (proc_cgroup or "").splitlines():
        if line.startswith("0::"):
            candidate = Path("/sys/fs/cgroup") / line[3:].lstrip("/")
            if candidate.is_dir():
                session_path, session_files = str(candidate), _cgroup_mem(candidate)
            break
    return {
        "proc_self_cgroup": proc_cgroup,
        "container_cgroup_root": root_files,
        "per_process_isolated_cgroup_available": root_files["memory_peak"] is not None,
        "host_session_cgroup_path": session_path,
        "host_session_cgroup_shared_not_per_process": session_files,
    }


def _load_research_service_module(data_dir: Path) -> object:
    service_dir = Path(__file__).resolve().parents[5] / "services" / "research"
    env = {
        "RESEARCH_ORCHESTRATOR_DATA_DIR": str(data_dir),
        "RESEARCH_ORCHESTRATOR_MAX_ACTIVE_RUNS": "8",
        "RESEARCH_ORCHESTRATOR_ENABLE_PRODUCTION_ADAPTERS": "false",
        "PANTHEON_OFFLINE_GATE_ENABLED": "false",
        "RESEARCH_WORKER_GATEWAY_URL": "http://research-worker-gateway-svc:8103",
        "REGISTRY_STORE_BACKEND": "memory",
    }
    with mock.patch.dict("os.environ", env):
        sys.modules.pop("store", None)
        sys.path.insert(0, str(service_dir))
        try:
            spec = importlib.util.spec_from_file_location(
                "research_orchestrator_consecutive_measure_main", service_dir / "main.py"
            )
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            sys.modules["research_orchestrator_consecutive_measure_main"] = module
            spec.loader.exec_module(module)
            return module
        finally:
            sys.modules.pop("store", None)
            if str(service_dir) in sys.path:
                sys.path.remove(str(service_dir))


def build_template_entries(template_ids: list[str]) -> list[dict]:
    by_id = {t["template_id"]: t for t in load_library_templates()}
    result = []
    for tid in template_ids:
        rid, payload = build_alpha_template_registry_payload(by_id[tid])
        result.append({
            "entry": {
                "registry_id": rid,
                "artifact_type": "alpha_template",
                "owner_tenant": "__builtin__",
                "checksum": payload.checksum,
                "metadata": payload.metadata,
            }
        })
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("symbols", type=int)
    parser.add_argument("days", type=int)
    parser.add_argument("--mode", choices=("standalone", "service"), default="standalone")
    parser.add_argument("--memory-limit-bytes", default="default")
    parser.add_argument("--templates", default="qlib_alpha158:KMID,qlib_alpha158:KLEN")
    parser.add_argument("--settle-seconds", type=float, default=2.0)
    args = parser.parse_args()

    template_ids = [t.strip() for t in args.templates.split(",") if t.strip()]
    assert len(template_ids) == 2, template_ids
    configured_limit = tds.DEFAULT_MEMORY_LIMIT_BYTES if args.memory_limit_bytes == "default" else int(args.memory_limit_bytes)

    with tempfile.TemporaryDirectory(prefix="pantheon-consecutive-eval-") as tmpdir:
        tmp = Path(tmpdir)
        service_module = _load_research_service_module(tmp / "research_service_data") if args.mode == "service" else None

        ds, market = dataset_and_market(args.symbols, args.days, exclude_symbols=OFFICIAL_NON_TRADED_SYMBOLS)
        assert len(market["symbols"]) == args.symbols, (len(market["symbols"]), args.symbols)
        assert len(market["trading_sessions"]) == args.days, (len(market["trading_sessions"]), args.days)

        gds = {**ds, "data_frequency": "1d", "candidate_pool_market": market}
        universe = sorted(market["symbols"])
        template_entries = build_template_entries(template_ids)

        demand_store = ResearchDemandStore(tmp / "demands.json")
        demand = demand_store.open(
            "tenant-dev",
            {
                "persona_id": "persona-measure",
                "mandate": "TW equity",
                "missing_datasets": [],
                "tried_families": [],
                "short_measure": "effective_bets",
                "pool_version": 0,
            },
        )
        gate = SharedReplicationGate(
            trial_counter_path=tmp / "trials.json",
            backtest_run_store=SharedBacktestRunStore(tmp / "backtest_runs.json"),
        )

        idle_rss = rss_bytes()
        idle_loaded = {
            "rss_bytes": idle_rss,
            "rss_mib": _mib(idle_rss),
            "proc_status_bytes": proc_status_bytes(),
            "ru_maxrss_bytes": ru_maxrss_bytes(),
            "cgroup": cgroup_snapshot(),
            "load_average": [round(x, 2) for x in os.getloadavg()],
        }

        original_protocol, original_rss_fn = gate_module.run_replication_backtest_protocol, tds.process_rss_bytes
        evaluations = []

        for eval_index in (1, 2):
            protocols: list[dict] = []
            precheck_observations: list[dict] = []

            @wraps(original_protocol)
            def tracked_protocol(*p_args, **p_kwargs):
                stage = "entry_control_protocol" if str(p_kwargs.get("run_id") or "").endswith("-entry-only") else "screened_protocol"
                before = rss_bytes()
                try:
                    result = original_protocol(*p_args, **p_kwargs)
                    protocols.append({
                        "stage": stage, "status": result.get("status"), "backend": result.get("backend"),
                        "before_rss_bytes": before, "after_rss_bytes": rss_bytes(),
                        "dataset_rows": len((p_kwargs.get("dataset") or {}).get("records", ())),
                    })
                    return result
                except Exception as exc:
                    protocols.append({
                        "stage": stage, "exception": type(exc).__name__, "message": str(exc)[:400],
                        "before_rss_bytes": before, "after_rss_bytes": rss_bytes(),
                    })
                    raise

            @wraps(original_rss_fn)
            def observed_rss(statm_path=tds.PROC_STATM_PATH):
                val = original_rss_fn(statm_path)
                precheck_observations.append({"rss_bytes": val, "rss_mib": _mib(val)})
                return val

            pre_call_rss, pre_call_status = rss_bytes(), proc_status_bytes()
            load_before = [round(x, 2) for x in os.getloadavg()]
            peak, stop = [pre_call_rss], threading.Event()

            def sample():
                while not stop.is_set():
                    peak[0] = max(peak[0], rss_bytes())
                    stop.wait(0.02)

            gate_module.run_replication_backtest_protocol, tds.process_rss_bytes = tracked_protocol, observed_rss
            th = threading.Thread(target=sample, daemon=True)
            th.start()
            t0 = time.monotonic()
            try:
                search = tds.TemplateDemandSearch(
                    store=demand_store,
                    gate=gate,
                    context_loader=lambda _d: {"dataset": gds, "universe": universe, "templates": template_entries},
                    lock_path=tmp / "template_search.lock",
                    run_budget=1,
                    memory_limit_bytes=configured_limit,
                )
                row = search.run(demand)
                immediate_rss = rss_bytes()
                peak[0] = max(peak[0], immediate_rss)
            finally:
                elapsed = time.monotonic() - t0
                stop.set()
                th.join()
                gate_module.run_replication_backtest_protocol, tds.process_rss_bytes = original_protocol, original_rss_fn

            load_after = [round(x, 2) for x in os.getloadavg()]
            immediate_status, immediate_ru_maxrss = proc_status_bytes(), ru_maxrss_bytes()
            if args.settle_seconds > 0:
                time.sleep(args.settle_seconds)
            resting_rss, resting_status = rss_bytes(), proc_status_bytes()

            ts_record = (row.get("discovery") or {}).get("template_search") or {}
            attempts = ts_record.get("attempts") or {}
            exceptions = [p for p in protocols if "exception" in p]
            assert not exceptions, f"protocol exception in eval {eval_index}: {exceptions}"

            max_resting = (configured_limit * 9) // 10 - tds.EVALUATION_MEMORY_INCREMENT_BYTES
            first_obs = precheck_observations[0]["rss_bytes"] if precheck_observations else None
            evaluations.append({
                "evaluation_index": eval_index,
                "pre_call_rss_bytes": pre_call_rss, "pre_call_rss_mib": _mib(pre_call_rss),
                "pre_call_proc_status_bytes": pre_call_status,
                "precheck_observations": precheck_observations,
                "precheck_rss_bytes": first_obs, "precheck_rss_mib": _mib(first_obs),
                "guard_limit_bytes": configured_limit, "guard_increment_bytes": tds.EVALUATION_MEMORY_INCREMENT_BYTES,
                "guard_90pct_bytes": (configured_limit * 9) // 10,
                "guard_max_resting_rss_bytes": max_resting, "guard_max_resting_rss_mib": _mib(max_resting),
                "guard_admitted": len(protocols) > 0, "reason": ts_record.get("reason"),
                "cumulative_attempts_count": len(attempts),
                "templates_attempted_this_run": ts_record.get("templates_attempted"),
                "runtime_seconds": round(elapsed, 2),
                "load_average_before": load_before, "load_average_after": load_after,
                "peak_rss_bytes": peak[0], "peak_rss_mib": _mib(peak[0]),
                "increment_over_idle_bytes": peak[0] - idle_rss, "increment_over_idle_mib": _mib(peak[0] - idle_rss),
                "increment_over_pre_call_bytes": peak[0] - pre_call_rss,
                "increment_over_pre_call_mib": _mib(peak[0] - pre_call_rss),
                "immediate_rss_bytes": immediate_rss, "immediate_rss_mib": _mib(immediate_rss),
                "immediate_proc_status_bytes": immediate_status, "immediate_ru_maxrss_bytes": immediate_ru_maxrss,
                "settle_seconds": args.settle_seconds,
                "resting_rss_bytes": resting_rss, "resting_rss_mib": _mib(resting_rss),
                "resting_proc_status_bytes": resting_status,
                "cgroup_after": cgroup_snapshot(), "protocols": protocols,
            })
            del search, row, ts_record, attempts

        gc.collect()
        post_final_gc_rss, post_final_gc_status = rss_bytes(), proc_status_bytes()
        del service_module

    print(json.dumps({
        "mode": args.mode, "symbols": args.symbols, "days": args.days, "symbol_days": args.symbols * args.days,
        "templates": template_ids, "excluded_symbols": sorted(OFFICIAL_NON_TRADED_SYMBOLS),
        "export_sha256": export_sha256(),
        "guard_constants": {
            "MAX_EVALUATION_SYMBOL_DAYS": tds.MAX_EVALUATION_SYMBOL_DAYS,
            "EVALUATION_MEMORY_INCREMENT_BYTES": tds.EVALUATION_MEMORY_INCREMENT_BYTES,
            "DEFAULT_MEMORY_LIMIT_BYTES": tds.DEFAULT_MEMORY_LIMIT_BYTES,
            "configured_limit_bytes": configured_limit,
        },
        "idle_loaded": idle_loaded, "evaluations": evaluations,
        "post_final_gc": {
            "rss_bytes": post_final_gc_rss, "rss_mib": _mib(post_final_gc_rss),
            "proc_status_bytes": post_final_gc_status,
        },
        "versions": {p: importlib.metadata.version(p) for p in ("vectorbt", "numba", "pandas", "numpy", "pydantic")},
    }, indent=2))


if __name__ == "__main__":
    main()
