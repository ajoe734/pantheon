"""Shared fixture for equality.py and timing.py (public TWSE export, 60 symbols x 487 days).

0050 is kept; a symbol with no bar on a session of the shared calendar gets the previous
session's bar carried forward (re-dated, same values, marked suspended when volume is 0).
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
