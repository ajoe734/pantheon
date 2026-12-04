"""Full evaluate_template_candidate over the recorded two-year export with ALL 62 symbols and unchanged prices.

python3 .../full_eval_non_traded.py [--control]
Official status: 2317 on 2025-07-30 and 3665 on 2026-06-10 (TWTAWU records, as the attestation exposes them) and the
half-open halt windows of 0050 (2025-06-11..17) and 00631L (2026-03-25..30) read through the real
corporate-action reader from its recorded fixtures. --control removes every status: it must refuse at the first gap.
"""
import gc
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, sys.argv[0].rsplit("/", 1)[0])
from harness import artifact, dataset_and_market, export_sha256
from services.research.alpha_replication.admission import evaluate_template_candidate
from services.research.alpha_replication.shared_stores import SharedBacktestRunStore, SharedReplicationGate
from services.research import template_demand_search as search
from services.research.replication import gate as gate_module
from services.source_ingestion.tests.test_tw_corporate_action_intake import official_items, write_and_pull

control = "--control" in sys.argv
ds, market = dataset_and_market(62, 487)
assert len(market["symbols"]) == 62 and len(market["trading_sessions"]) == 487
page = os.sysconf("SC_PAGE_SIZE")
rss = lambda: int(Path("/proc/self/statm").read_text().split()[1]) * page  # noqa: E731
with tempfile.TemporaryDirectory(prefix="non-traded-eval-") as tmpdir:
    tmp = Path(tmpdir)
    if not control:
        owner = {"suspended": {"non_traded": {"sessions": {
            "2025-07-30": {"TWSE": {"ref": "TWTAWU 20250701-20250731 row 881", "no_close_row": [], "suspension_record": ["2317.TWSE"]}},
            "2026-06-10": {"TWSE": {"ref": "TWTAWU 20260601-20260630 row 246", "no_close_row": [], "suspension_record": ["3665.TWSE"]}}},
            "status_unknown": {}}}}
        market["non_traded_sessions"] = search._non_traded_sessions(owner)
        root, _ = write_and_pull(tmp / "ca", official_items())
        market["corporate_action_halts"] = search._corporate_action_halts(root, sorted(market["symbols"]), market["trading_sessions"])
        assert market["corporate_action_halts"]["status"] == "known", market["corporate_action_halts"]
    art = artifact(ds, sorted(market["symbols"]))
    gds = {**ds, "candidate_pool_market": market}
    gate = SharedReplicationGate(trial_counter_path=tmp / "t.json", backtest_run_store=SharedBacktestRunStore(tmp / "r.json"))
    protocols, original = [], gate_module.run_replication_backtest_protocol

    def tracked(*args, **kwargs):
        result = original(*args, **kwargs)
        protocols.append({"run_id": str(kwargs.get("run_id") or ""), "status": result.get("status"),
                          "backend": result.get("backend"), "unfilled": result.get("unfilled_decisions")})
        return result

    gate_module.run_replication_backtest_protocol = tracked
    gc.collect()
    base, peak, stop = rss(), [rss()], threading.Event()

    def sample():
        while not stop.is_set():
            peak[0] = max(peak[0], rss())
            stop.wait(0.02)

    threading.Thread(target=sample, daemon=True).start()
    start, error, resp = time.monotonic(), None, None
    try:
        resp = evaluate_template_candidate(gate=gate, artifact=art, dataset=gds,
                                           demand={"tenant_id": "t", "demand_id": "d", "persona_id": "p"},
                                           family_id="template:qlib_alpha158:KMID", source_ref="registry:x",
                                           timestamp="2026-11-13T00:00:00Z")
    except Exception as exc:  # the control must refuse
        error = f"{type(exc).__name__}: {exc}"
    elapsed = time.monotonic() - start
    stop.set()
    out = {"mode": "control_without_status" if control else "with_official_status", "export_sha256": export_sha256(),
           "symbols": 62, "sessions": 487, "seconds": round(elapsed, 2), "baseline_rss_mib": round(base / 2**20, 1),
           "peak_rss_mib": round(peak[0] / 2**20, 1), "increment_mib": round((peak[0] - base) / 2**20, 1),
           "error": error}
    if resp is not None:
        d = resp.to_dict()
        rbv = next((r for r in d.get("results", []) if r.get("criterion_id") == "real_backtest_validation"), {})
        out.update(admission_status=resp.admission_status.value, real_backtest_passed=rbv.get("passed"))
        out["real_backtest_evidence"] = str(rbv.get("evidence"))[:400]
        out["real_backtest_details_reason"] = str((rbv.get("details") or {}).get("reason"))[:400]
        out["failed_checks"] = (rbv.get("details") or {}).get("failed_checks")
    gate_module.run_replication_backtest_protocol = original
    out["protocols"] = [{k: v for k, v in p.items() if k != "unfilled"} for p in protocols]
    screened = next((p for p in protocols if not p["run_id"].endswith("-entry-only")), None)
    unfilled = screened["unfilled"] if screened else None
    out["unfilled_decisions"] = None if unfilled is None else [
        {"symbol": u["symbol"], "session": u["session"], "action": u["action"],
         "explained_by": [e["input"] + ("@" + e["ref"] if e.get("ref") else "") for e in u["explained_by"]]} for u in unfilled]
    print(json.dumps(out))
