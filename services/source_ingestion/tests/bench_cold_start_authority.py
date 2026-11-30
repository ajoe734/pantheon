"""Manual measurement (pytest does not collect bench_*.py): run-file instrument authority warm-up, cold.

    python -m services.source_ingestion.tests.bench_cold_start_authority WORKDIR DATES [FILES_PER_DATE] [ROWS_PER_FILE]

Writes ``WORKDIR/market_data_store/normalized/tw_price_daily/date=*/ingest-*.jsonl`` (hosted shape on 2026-11-28:
8881 run files, 15 GB, about 1.7 MB per file), then times a cold ``_cached_stored_instrument_authority`` call
(every in-memory cache cleared, as after a container start) three ways: no persisted summary (the behaviour
before SOURCE-INGEST-COLD-START-BOUNDED-20261130), summary present and unchanged, and summary present after one
more date landed.  Prints one JSON line.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path


def _row(code: int, day: int) -> str:
    row = {"symbol": f"{code}", "symbol_canonical": f"{code}.TWSE", "date": f"2026-{1 + day // 28:02d}-{1 + day % 28:02d}",
           "open": 100.5, "high": 101.0, "low": 99.5, "close": 100.0, "volume": 1234567, "turnover": 123456789.0,
           "transactions": 4321, "change": 0.5, "dataset": "tw_price_daily", "provider": "twse"}
    return json.dumps({"metadata": {"normalized_row": row, "dataset": "tw_price_daily",
                                    "source_ingest_run_id": f"ingest-{day}", "available_time": "2026-11-27T08:00:00Z"},
                       "source_id": f"src-{code}-{day}", "connector_id": "collector-tw-twse-daily",
                       "title": f"{code} daily", "content_ref": f"collector://tw/{code}/{day}"})


def build(root: Path, dates: int, files: int, rows: int, *, first: int = 0) -> int:
    total = 0
    for day in range(first, first + dates):
        d = root / "normalized" / "tw_price_daily" / f"date=d{day:05d}"
        d.mkdir(parents=True, exist_ok=True)
        for f in range(files):
            p = d / f"ingest-{day:05d}-{f}.jsonl"
            with p.open("w", encoding="utf-8") as handle:
                for r in range(rows):
                    handle.write(_row(1000 + (f * rows + r) % 2400, day) + "\n")
            total += p.stat().st_size
    return total


def cold(rt, root: Path) -> tuple[float, dict]:
    rt._INSTRUMENT_AUTHORITY_FILE_CACHE.clear()
    rt._INSTRUMENT_AUTHORITY_ROOT_CACHE.clear()
    rt._INSTRUMENT_AUTHORITY_MANIFEST_COVERAGE.clear()
    rt._INSTRUMENT_AUTHORITY_SUMMARIES.clear()
    t0 = time.perf_counter()
    result = rt._cached_stored_instrument_authority(root)
    elapsed = time.perf_counter() - t0
    stats = dict(rt._INSTRUMENT_AUTHORITY_LAST_STATS[str(root)])
    stats["tickers"] = len(result)
    return round(elapsed, 2), stats


def main(argv: list[str]) -> dict:
    from services.source_ingestion import runtime as rt

    work = Path(argv[0])
    dates = int(argv[1])
    files = int(argv[2]) if len(argv) > 2 else 9
    rows = int(argv[3]) if len(argv) > 3 else 3400
    root = work / "market_data_store"
    summary = work / "instrument_authority_summary.json"
    size = build(root, dates, files, rows)
    out: dict = {"dates": dates, "run_files": dates * files, "store_bytes": size}
    rt.register_instrument_authority_summary(root, None)
    out["no_summary_s"], out["no_summary"] = cold(rt, root)
    rt.register_instrument_authority_summary(root, summary)
    summary.unlink(missing_ok=True)
    out["first_write_s"], _ = cold(rt, root)
    out["summary_bytes"] = summary.stat().st_size
    out["summary_unchanged_s"], out["summary_unchanged"] = cold(rt, root)
    build(root, 1, files, rows, first=dates)
    out["summary_plus_one_day_s"], out["summary_plus_one_day"] = cold(rt, root)
    print(json.dumps(out))
    return out


if __name__ == "__main__":
    main(sys.argv[1:])
