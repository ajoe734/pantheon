import gc
import importlib.metadata
import json
import os
import sys
import tempfile
import threading
import time
from functools import wraps
from pathlib import Path

sys.path.insert(0, sys.argv[0].rsplit("/", 1)[0])
from harness import OFFICIAL_NON_TRADED_SYMBOLS, artifact, dataset_and_market, export_sha256
from services.research.alpha_replication.admission import evaluate_template_candidate
from services.research.alpha_replication.shared_stores import SharedBacktestRunStore, SharedReplicationGate
from services.research.replication import gate as gate_module

n, d = int(sys.argv[1]), int(sys.argv[2])
ds, market = dataset_and_market(n, d, exclude_symbols=OFFICIAL_NON_TRADED_SYMBOLS)
assert len(market["symbols"]) == n, (len(market["symbols"]), n)
assert len(market["trading_sessions"]) == d, (len(market["trading_sessions"]), d)
art = artifact(ds, sorted(market["symbols"]))
gds = {**ds, "candidate_pool_market": market}

page_size = os.sysconf("SC_PAGE_SIZE")


def rss() -> int:
    return int(Path("/proc/self/statm").read_text().split()[1]) * page_size


protocols = []
original_protocol = gate_module.run_replication_backtest_protocol


@wraps(original_protocol)
def tracked_protocol(*args, **kwargs):
    run_id = str(kwargs.get("run_id") or "")
    stage = "entry_control_protocol" if run_id.endswith("-entry-only") else "screened_protocol"
    before = rss()
    try:
        result = original_protocol(*args, **kwargs)
        protocols.append(
            {
                "stage": stage,
                "status": result.get("status"),
                "backend": result.get("backend"),
                "before_rss_bytes": before,
                "after_rss_bytes": rss(),
                "dataset_rows": len((kwargs.get("dataset") or {}).get("records", ())),
            }
        )
        return result
    except Exception as exc:
        protocols.append(
            {
                "stage": stage,
                "exception": type(exc).__name__,
                "message": str(exc)[:400],
                "before_rss_bytes": before,
                "after_rss_bytes": rss(),
            }
        )
        raise


with tempfile.TemporaryDirectory(prefix="pantheon-full-eval-") as tmpdir:
    tmp = Path(tmpdir)
    gate = SharedReplicationGate(
        trial_counter_path=tmp / "t.json",
        backtest_run_store=SharedBacktestRunStore(tmp / "r.json"),
    )
    gate_module.run_replication_backtest_protocol = tracked_protocol

    gc.collect()
    load_before = [round(x, 2) for x in os.getloadavg()]
    base = rss()
    peak = [base]
    stop = threading.Event()

    def sample():
        while not stop.is_set():
            peak[0] = max(peak[0], rss())
            stop.wait(0.02)

    th = threading.Thread(target=sample, daemon=True)
    th.start()
    demand = {"tenant_id": "t", "demand_id": "d", "persona_id": "p"}
    t0 = time.monotonic()
    try:
        resp = evaluate_template_candidate(
            gate=gate,
            artifact=art,
            dataset=gds,
            demand=demand,
            family_id="template:qlib_alpha158:KMID",
            source_ref="registry:x",
            timestamp="2026-11-13T00:00:00Z",
        )
        end_rss = rss()
        peak[0] = max(peak[0], end_rss)
    finally:
        elapsed = time.monotonic() - t0
        stop.set()
        th.join()
        gate_module.run_replication_backtest_protocol = original_protocol

load_after = [round(x, 2) for x in os.getloadavg()]
status = resp.admission_status.value
resp_dict = resp.to_dict()
rbv = next((r for r in resp_dict.get("results", []) if r.get("criterion_id") == "real_backtest_validation"), {})
rbv_summary = {
    "passed": rbv.get("passed"),
    "evidence": rbv.get("evidence"),
}
del resp, resp_dict, rbv
gc.collect()
post_gc_rss = rss()

exceptions = [p for p in protocols if "exception" in p]
assert not exceptions, f"protocol exception encountered: {exceptions}"
screened = [p for p in protocols if p["stage"] == "screened_protocol"]
control = [p for p in protocols if p["stage"] == "entry_control_protocol"]
assert screened and all(p["status"] == "completed" and p["backend"] == "vectorbt_portfolio" for p in screened), screened
assert all(p["status"] == "completed" and p["backend"] == "vectorbt_portfolio" for p in control), control

print(
    json.dumps(
        {
            "symbols": n,
            "days": d,
            "symbol_days": n * d,
            "excluded_symbols": sorted(OFFICIAL_NON_TRADED_SYMBOLS),
            "export_sha256": export_sha256(),
            "seconds": round(elapsed, 2),
            "load_average_before": load_before,
            "load_average_after": load_after,
            "baseline_rss_bytes": base,
            "peak_rss_bytes": peak[0],
            "end_rss_bytes": end_rss,
            "post_gc_rss_bytes": post_gc_rss,
            "increment_bytes": peak[0] - base,
            "increment_mib": round((peak[0] - base) / 2**20, 2),
            "admission_status": status,
            "real_backtest_validation": rbv_summary,
            "screened_protocols": len(screened),
            "control_protocols": len(control),
            "protocols": protocols,
            "versions": {
                pkg: importlib.metadata.version(pkg)
                for pkg in ("vectorbt", "numba", "pandas", "numpy", "pydantic")
            },
        }
    )
)
