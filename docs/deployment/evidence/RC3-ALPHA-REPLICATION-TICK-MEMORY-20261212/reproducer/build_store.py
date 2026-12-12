import sys, math, random
from pathlib import Path
from services.research.tests.test_governed_market_dataset import DailyBarsStore, row, trading_days
from services.source_ingestion.corporate_action_reader import persist_verified_actions
root = Path(sys.argv[1]); random.seed(1)
symbols = sorted([f"{1000+i}.TW" for i in range(1285)] + [f"{10000+i}B.TWO" for i in range(144)])
days = trading_days(540, "2026-12-11")
store = DailyBarsStore(root)
price = {s: 50.0 + j % 300 for j, s in enumerate(symbols)}
for day in days:
    rows = []
    for j, s in enumerate(symbols):
        price[s] = max(5.0, price[s] * math.exp(random.gauss(0.0003, 0.02)))
        rows.append(row(s, day, round(price[s], 2), traded_value=5e6 * 3000 ** (((j*487) % len(symbols)) / (len(symbols)-1))))
    store.write_day(day, rows, ingest_run_id="syn-" + day)
persist_verified_actions(root, [])
print("built", len(days), len(symbols))
