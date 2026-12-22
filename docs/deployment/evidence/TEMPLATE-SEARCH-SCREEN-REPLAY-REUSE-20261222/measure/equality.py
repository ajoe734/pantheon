"""Bit-for-bit equality harness.

  python equality.py run OUT.json [CASE...]  # in a fresh process (default: all cases)
  python equality.py merge OUT.json PART.json...
  python equality.py compare A.json B.json

``run`` evaluates the cases in CASES at 60 symbols x 487 days and, for alpha101:#46, also runs
the entry-only control protocol (run_replication_backtest_protocol, run id "equality-entry-only").
Each response is canonical JSON (sorted keys, compact separators) after removing ONLY:
  * every dict key named ``timestamp`` or ``created_at`` (wall clock),
  * the dict key ``gate_run_id`` (generated),
  * the dict key ``checksum`` directly under ``registry_entry`` (a hash over the generated run ids),
and replacing every string match of ``vbt-real-<12 hex>`` (generated backtest run ids, found in the
keys backtest_run_id, run_id, producer_run_id, source_run_ids) with ``<RUN_ID>``.
Everything else (gates, summaries, folds, benchmarks, trade counts, fees) is compared as is.
"""
import copy
import gzip
import json
import os
import re
import sys
import tempfile
from pathlib import Path

# Always import the checkout the harness is run from (the venv's editable finder maps one checkout).
sys.meta_path[:] = [f for f in sys.meta_path if "Editable" not in type(f).__name__ and "editable" not in getattr(f, "__module__", "")]
sys.path.insert(0, os.getcwd())
from services.registry.alpha_template import load_library_templates
from services.research.template_demand_search import compile_template

EXPORT = Path(os.environ.get(
    "PANTHEON_TWSE_2Y_EXPORT",
    "/home/chloe_ong_dev_cctech_support_com/pantheon-collector-real-fixtures-20261110/"
    "twse_daily_2y_20241111_20261113/twse_daily_2y.json.gz"))
CASES = ["alpha101:#6", "alpha101:#7", "alpha101:#9", "alpha101:#12", "alpha101:#23",
         "alpha101:#46", "qlib_alpha158:KMID"]
N_SYMBOLS, N_DAYS = 60, 487


def build(nsym=N_SYMBOLS, ndays=N_DAYS):
    raw = json.load(gzip.open(EXPORT))
    recs = raw["records"] if isinstance(raw, dict) else raw
    recs = [r for r in recs if re.fullmatch(r"\d{4,6}", str(r["symbol"]))]
    syms = sorted({str(r["symbol"]) for r in recs})[:nsym]
    days = sorted({r["date"] for r in recs})[-ndays:]
    by = {s: {} for s in syms}
    for r in recs:
        if str(r["symbol"]) in by and r["date"] in set(days):
            by[str(r["symbol"])][r["date"]] = r
    carried = []
    rows = []
    for s in syms:
        prev = None
        for d in days:
            r = by[s].get(d)
            if r is None:
                if prev is None:
                    continue
                r = dict(prev, date=d)
                carried.append((s, d))
            prev = r
            rows.append({"instrument": f"{s}.TW", "date": d, "open": r["open"], "high": r["high"],
                         "low": r["low"], "close": r["close"], "volume": r["volume_shares"],
                         "traded_value": r["turnover_twd"], "available_time": f"{d}T08:00:00Z"})
    symbols = {}
    for r in rows:
        bar = {"event_time": f"{r['date']}T13:30:00+08:00", "available_time": r["available_time"]}
        for f in ("open", "high", "low", "close", "volume", "traded_value"):
            bar[f] = r[f]
        bar["suspended"] = bar["volume"] <= 0
        symbols.setdefault(r["instrument"], {"dataset": "tw_price_daily", "bars": []})["bars"].append(bar)
    for p in symbols.values():
        p["bars"].sort(key=lambda b: b["event_time"])
    market = {"schema_version": "candidate_pool_market.v1", "scope": "all_governed_tw",
              "source_refs": ["recorded"], "trading_sessions": days, "calendar_coverage_through": days[-1],
              "symbols": symbols, "includes_delisted": True, "includes_suspended": True}
    ds = {"dataset_id": "rec", "source_dataset_refs": ["recorded"], "records": rows}
    return ds, market, carried


def artifact(template_id, ds, universe):
    t = next(t for t in load_library_templates() if t["template_id"] == template_id)
    return compile_template(t, universe=universe, demand={"tenant_id": "t", "demand_id": "d"},
                            source_ref="s", dataset=ds)


def evaluate(template_id, ds, market):
    from services.research.alpha_replication.admission import evaluate_template_candidate
    from services.research.alpha_replication.shared_stores import SharedBacktestRunStore, SharedReplicationGate
    art = artifact(template_id, ds, sorted(market["symbols"]))
    gds = {**ds, "candidate_pool_market": market}
    with tempfile.TemporaryDirectory(prefix="pantheon-reuse-") as tmp:
        tmp = Path(tmp)
        gate = SharedReplicationGate(trial_counter_path=tmp / "t.json",
                                     backtest_run_store=SharedBacktestRunStore(tmp / "r.json"))
        resp = evaluate_template_candidate(
            gate=gate, artifact=art, dataset=gds, demand={"tenant_id": "t", "demand_id": "d", "persona_id": "p"},
            family_id=f"template:{template_id}", source_ref="registry:x", timestamp="2026-11-13T00:00:00Z")
    return art, resp.to_dict()


import hashlib
import json
import re
import sys

REMOVED_KEYS = {"timestamp", "created_at", "gate_run_id"}
RUN_ID = re.compile(r"vbt-real-[0-9a-f]{12}")


def clean(obj, removed, parent=None):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in REMOVED_KEYS or (k == "checksum" and parent == "registry_entry"):
                removed[k] = removed.get(k, 0) + 1
                continue
            out[k] = clean(v, removed, k)
        return out
    if isinstance(obj, list):
        return [clean(v, removed, parent) for v in obj]
    if isinstance(obj, str):
        obj, n = RUN_ID.subn("<RUN_ID>", obj)
        if n:
            removed["run_id_strings_masked"] = removed.get("run_id_strings_masked", 0) + n
    return obj


def digest(response):
    removed = {}
    cleaned = clean(response, removed)
    blob = json.dumps(cleaned, sort_keys=True, separators=(",", ":"), default=repr, allow_nan=True)
    return hashlib.sha256(blob.encode()).hexdigest(), len(blob), removed


def control_response(art, ds, market):
    from services.research.replication.gate import ReplicationGate
    from services.research.vectorbt.adapter.vectorbt_adapter import run_replication_backtest_protocol
    control = ReplicationGate._whole_boundary_control_artifact(art, sorted(market["symbols"]))
    return run_replication_backtest_protocol(
        strategy_artifact=control, dataset={**ds, "strategy_id": art["strategy_id"], "candidate_pool_market": market},
        mandate_max_drawdown=0.25, min_oos_round_trips=20, run_id="equality-entry-only")


def run(out, only=None):
    ds, market, carried = build()
    result = {"symbols": len(market["symbols"]), "days": len(market["trading_sessions"]),
              "carried_forward": carried, "cases": {}}
    for case in (only or CASES):
        art, resp = evaluate(case, ds, market)
        d, size, removed = digest(resp)
        entry = {"digest": d, "bytes": size, "removed": removed,
                 "admission_status": resp.get("admission_status")}
        if case == "alpha101:#46":
            c = control_response(art, ds, market)
            cd, csize, cremoved = digest(c)
            entry["entry_only_control"] = {"digest": cd, "bytes": csize, "removed": cremoved,
                                           "status": c.get("status")}
        result["cases"][case] = entry
        print(case, d[:16], flush=True)
    json.dump(result, open(out, "w"), indent=1, sort_keys=True)


def merge(out, *parts):
    merged = None
    for part in parts:
        data = json.load(open(part))
        if merged is None:
            merged = data
        else:
            merged["cases"].update(data["cases"])
    merged["cases"] = {c: merged["cases"][c] for c in CASES}
    json.dump(merged, open(out, "w"), indent=1, sort_keys=True)


def compare(a, b):
    A, B = json.load(open(a)), json.load(open(b))
    ok = True
    for case, ea in A["cases"].items():
        eb = B["cases"][case]
        same = ea["digest"] == eb["digest"]
        ctl = ea.get("entry_only_control")
        if ctl is not None:
            same = same and ctl["digest"] == eb["entry_only_control"]["digest"]
        ok = ok and same
        print(("EQUAL  " if same else "DIFFER ") + case)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    {"run": lambda: run(sys.argv[2], sys.argv[3:] or None), "merge": lambda: merge(sys.argv[2], *sys.argv[3:]), "compare": lambda: compare(sys.argv[2], sys.argv[3])}[sys.argv[1]]()
