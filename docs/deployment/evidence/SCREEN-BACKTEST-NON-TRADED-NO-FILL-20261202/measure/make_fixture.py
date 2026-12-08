"""Cut the small committed cases from the recorded two-year TWSE export (uncommitted, read-only).

python3 docs/deployment/evidence/SCREEN-BACKTEST-NON-TRADED-NO-FILL-20261202/measure/make_fixture.py
Each case keeps the real rows (item_id/bundle provenance) of the gap symbol and three peers for the
gap sessions +- 16 sessions. No value is modified.
"""
import gzip
import hashlib
import json
import os
from pathlib import Path

EXPORT = Path(os.environ.get("PANTHEON_TWSE_2Y_EXPORT") or
              Path.home() / "pantheon-collector-real-fixtures-20261110/twse_daily_2y_20241111_20261113/twse_daily_2y.json.gz")
OUT = Path(__file__).resolve().parents[5] / "services/research/tests/fixtures/non_traded_sessions/cases.json"
PEERS = ("2330", "2454", "2882")
GAPS = {"2317": ("TWSE", "no official suspension record needed: all-market status lists it", ["2025-07-30"]),
        "3665": ("TWSE", "", ["2026-06-10"]),
        "0050": ("TWSE", "", ["2025-06-11", "2025-06-12", "2025-06-13", "2025-06-16", "2025-06-17"]),
        "00631L": ("TWSE", "", ["2026-03-25", "2026-03-26", "2026-03-27", "2026-03-30"])}
raw = json.load(gzip.open(EXPORT))
days = sorted({r["date"] for r in raw["records"]})
cases = {}
for symbol in GAPS:
    present = {r["date"] for r in raw["records"] if r["symbol"] == symbol}
    missing = [d for d in days if d not in present]
    assert missing == GAPS[symbol][2], (symbol, missing)
    lo, hi = days.index(missing[0]) - 16, days.index(missing[-1]) + 16
    window = days[lo:hi + 1]
    keep = {symbol, *PEERS}
    rows = [{k: r[k] for k in ("symbol", "date", "open", "high", "low", "close", "volume_shares", "turnover_twd", "item_id", "bundle")}
            for r in raw["records"] if r["symbol"] in keep and r["date"] in set(window)]
    cases[symbol] = {"sessions": window, "missing": missing, "rows": rows}
out = {"source": "twse_daily_2y.json.gz", "source_sha256": hashlib.sha256(EXPORT.read_bytes()).hexdigest(),
       "peers": list(PEERS), "cases": cases}
OUT.write_text(json.dumps(out, separators=(",", ":"), sort_keys=True) + "\n")
print(OUT, OUT.stat().st_size)
