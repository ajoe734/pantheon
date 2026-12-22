"""Bit-for-bit equality harness.

  python equality.py run OUT.json [CASE...]  # in a fresh process (default: all cases)
  python equality.py merge OUT.json PART.json...
  python equality.py compare A.json B.json

``run`` evaluates the cases in common.CASES at 60 symbols x 487 days and, for alpha101:#46, also runs
the entry-only control protocol (run_replication_backtest_protocol, run id "equality-entry-only").
Each response is canonical JSON (sorted keys, compact separators) after removing ONLY:
  * every dict key named ``timestamp`` or ``created_at`` (wall clock),
  * the dict key ``gate_run_id`` (generated),
  * the dict key ``checksum`` directly under ``registry_entry`` (a hash over the generated run ids),
and replacing every string match of ``vbt-real-<12 hex>`` (generated backtest run ids, found in the
keys backtest_run_id, run_id, producer_run_id, source_run_ids) with ``<RUN_ID>``.
Everything else (gates, summaries, folds, benchmarks, trade counts, fees) is compared as is.
"""
import hashlib
import json
import re
import sys

import common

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
    ds, market, carried = common.build()
    result = {"symbols": len(market["symbols"]), "days": len(market["trading_sessions"]),
              "carried_forward": carried, "cases": {}}
    for case in (only or common.CASES):
        art, resp = common.evaluate(case, ds, market)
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
    merged["cases"] = {c: merged["cases"][c] for c in common.CASES}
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
