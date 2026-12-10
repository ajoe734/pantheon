import gzip
import hashlib
import json
import os
import pwd
import re
import sys
from pathlib import Path

sys.path.insert(0, os.getcwd())
from services.registry import candidate_pool as cp
from services.registry.alpha_template import load_library_templates
from services.research.template_demand_search import compile_template

_REL_EXPORT = Path("pantheon-collector-real-fixtures-20261110/twse_daily_2y_20241111_20261113/twse_daily_2y.json.gz")
OFFICIAL_NON_TRADED_SYMBOLS = frozenset({"0050", "00631L", "2317", "3665"})


def _resolve_export() -> Path:
    env = os.environ.get("PANTHEON_TWSE_2Y_EXPORT")
    if env:
        return Path(env)
    for base in (Path.home(), Path(pwd.getpwuid(os.getuid()).pw_dir)):
        candidate = base / _REL_EXPORT
        if candidate.is_file():
            return candidate
    return Path.home() / _REL_EXPORT


EXPORT = _resolve_export()


def export_sha256() -> str:
    return hashlib.sha256(EXPORT.read_bytes()).hexdigest()


def load(nsym, ndays, *, exclude_symbols=()):
    excluded = {str(s) for s in exclude_symbols}
    raw = json.load(gzip.open(EXPORT))
    recs = raw["records"] if isinstance(raw, dict) else raw
    recs = [
        r for r in recs
        if re.fullmatch(r"\d{4,6}[A-Z]?", str(r["symbol"])) and str(r["symbol"]) not in excluded
    ]
    syms = sorted({str(r["symbol"]) for r in recs})[:nsym]
    days = sorted({r["date"] for r in recs})[-ndays:]
    keep = set(days)
    return [r for r in recs if str(r["symbol"]) in syms and r["date"] in keep], days


def dataset_and_market(nsym, ndays, *, exclude_symbols=()):
    recs, days = load(nsym, ndays, exclude_symbols=exclude_symbols)
    rows = [
        {
            "instrument": f"{r['symbol']}.TW",
            "date": r["date"],
            "open": r["open"],
            "high": r["high"],
            "low": r["low"],
            "close": r["close"],
            "volume": r["volume_shares"],
            "traded_value": r["turnover_twd"],
            "available_time": f"{r['date']}T08:00:00Z",
        }
        for r in recs
    ]
    symbols = {}
    for r in rows:
        bar = {"event_time": f"{r['date']}T13:30:00+08:00", "available_time": r["available_time"]}
        for f in ("open", "high", "low", "close", "volume", "traded_value"):
            bar[f] = r[f]
        bar["suspended"] = bar["volume"] <= 0
        symbols.setdefault(r["instrument"], {"dataset": "tw_price_daily", "bars": []})["bars"].append(bar)
    for p in symbols.values():
        p["bars"].sort(key=lambda b: b["event_time"])
    market = {
        "schema_version": "candidate_pool_market.v1",
        "scope": "all_governed_tw",
        "source_refs": ["recorded"],
        "trading_sessions": days,
        "calendar_coverage_through": days[-1],
        "symbols": symbols,
        "includes_delisted": True,
        "includes_suspended": True,
    }
    ds = {"dataset_id": "rec", "source_dataset_refs": ["recorded"], "records": rows}
    return ds, market


def artifact(ds, universe):
    t = next(t for t in load_library_templates() if t["template_id"] == "qlib_alpha158:KMID")
    return compile_template(t, universe=universe, demand={"tenant_id": "t", "demand_id": "d"}, source_ref="s", dataset=ds)


def setup(nsym, ndays, *, exclude_symbols=()):
    ds, market = dataset_and_market(nsym, ndays, exclude_symbols=exclude_symbols)
    art = artifact(ds, sorted(market["symbols"]))
    return art, market
