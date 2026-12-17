"""Local, synthetic measurement of the publisher (design section 8; task acceptance 7). Not part of the runtime.

Builds a store with the hosted file counts and bytes of 2026-12-17 scaled by ``--scale`` (default 10%), then runs a full
publish and an incremental publish (one more day) to a LocalDirBackend, each in its own process so the peak RSS is the
publisher's own, and extrapolates both to 59,747 files.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import resource
import subprocess
import sys
import time
from pathlib import Path

HOSTED_FILES = 59_747
# dataset -> (files, MB) on hosted 2026-12-17 (design source document header)
SHAPE = {
    "lineage": (512, 19.5),
    "features/tw_features": (6_563, 22.1),
    "keyed/tw_institutional_flow": (1_003, 89.9),
    "keyed/tw_market_status_capture": (991, 44.1),
    "keyed/other_keyed": (1_085, 13.6),  # the other 9 keyed datasets: 3,079 - 1,003 - 991 files, 147.6 - 89.9 - 44.1 MB
    "normalized/tw_price_daily": (9_867, 14_608),
    "normalized/tw_institutional_flow": (2_164, 2_585),
    "normalized/tw_trading_suspension": (12_566, 537),
    "normalized/collector_macro_series": (7_423, 177),
    "normalized/other_normalized": (48_893 - 9_867 - 2_164 - 12_566 - 7_423, 18_824 - 14_608 - 2_585 - 537 - 177),
}
DAILY_BARS = (1_052, 251.4, 512)  # files, MB, dates


def _blob(rng: random.Random, size: int) -> bytes:
    return rng.randbytes(size)


def build(root: Path, scale: float, seed: int = 7) -> dict[str, int]:
    rng = random.Random(seed)
    files = total = 0

    def put(rel: str, size: int) -> None:
        nonlocal files, total
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_blob(rng, max(1, size)))
        files += 1
        total += max(1, size)

    n_files, mb, dates = DAILY_BARS
    days = max(2, round(dates * scale))
    per_day = max(1, round(n_files * scale / days))
    for d in range(days):
        day = f"2025-{1 + d // 28:02d}-{1 + d % 28:02d}" if d < 336 else f"2026-{1 + (d - 336) // 28:02d}-{1 + d % 28:02d}"
        parts = []
        for n in range(per_day):
            rel = f"market=TW/date={day}/part-g1-{n}.parquet"
            put(f"daily_bars/{rel}", int(mb * 1e6 * scale / (days * per_day)))
            parts.append({"path": rel, "bytes": 1})
        doc = json.dumps({"generation": 1, "content_digest": f"{d:064x}", "files": parts}).encode()
        path = root / "daily_bars" / "_manifest" / f"date={day}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(doc)
        files += 1
        total += len(doc)
    for dataset, (n_files, mb) in SHAPE.items():
        count = max(1, round(n_files * scale))
        size = int(mb * 1e6 * scale / count)
        for n in range(count):
            put(f"{dataset}/date=2025-{1 + n % 12:02d}-{1 + n % 28:02d}/run-{n}.ndjson", size)
    return {"files": files, "bytes": total, "days": days}


def add_day(root: Path, scale: float, day: str = "2026-12-31") -> None:
    """One more trading day: a daily_bars date plus its share of run files (what a day adds on hosted)."""
    rng = random.Random(99)
    parts = []
    for n in range(max(1, round(DAILY_BARS[0] / DAILY_BARS[2]))):
        rel = f"market=TW/date={day}/part-g1-{n}.parquet"
        path = root / "daily_bars" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(rng.randbytes(int(DAILY_BARS[1] * 1e6 / DAILY_BARS[2] / max(1, round(DAILY_BARS[0] / DAILY_BARS[2])))))
        parts.append({"path": rel, "bytes": 1})
    manifest = root / "daily_bars" / "_manifest" / f"date={day}.json"
    manifest.write_text(json.dumps({"generation": 1, "content_digest": "f" * 64, "files": parts}))
    for dataset in ("normalized/tw_price_daily", "normalized/tw_trading_suspension", "normalized/tw_institutional_flow"):
        for n in range(3):
            path = root / dataset / f"date={day}" / f"run-{n}.ndjson"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(rng.randbytes(300_000))


def _child(store: str, bucket: str, cache: str, reason: str) -> None:
    from services.source_ingestion.research_store.backends import LocalDirBackend
    from services.source_ingestion.research_store.publish import publish

    started = time.monotonic()
    result = publish(store, LocalDirBackend(bucket), "tw-market", reason, hash_cache=cache or None)
    print(json.dumps({"seconds": round(time.monotonic() - started, 3),
                      "peak_rss_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
                      "status": result.status, "files": result.files, "bytes": result.bytes,
                      "objects_uploaded": result.objects_uploaded, "lists_uploaded": result.lists_uploaded}))


def _run(store: Path, bucket: Path, cache: str, reason: str) -> dict:
    out = subprocess.run(
        [sys.executable, "-m", "services.source_ingestion.research_store.measure", "--child", str(store), str(bucket),
         cache, reason], check=True, capture_output=True, text=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", help="empty directory for the synthetic store and the backend")
    parser.add_argument("--scale", type=float, default=0.10)
    parser.add_argument("--child", nargs=4, metavar=("STORE", "BUCKET", "CACHE", "REASON"))
    args = parser.parse_args()
    if args.child:
        _child(*args.child)
        return 0
    work = Path(args.work)
    if work.exists() and any(work.iterdir()):
        parser.error("--work must be empty")
    store, bucket, cache = work / "store", work / "bucket", work / "hashcache"
    store.mkdir(parents=True, exist_ok=True)
    built = build(store, args.scale)
    full = _run(store, bucket, "", "initial_import")
    add_day(store, args.scale)
    incremental = _run(store, bucket, "", "scheduled")
    # with the local hash cache: a full publish to a second backend fills it, one more day is then published
    bucket2 = work / "bucket-cached"
    _run(store, bucket2, str(cache), "initial_import")
    add_day(store, args.scale, "2027-01-04")
    incremental_cached = _run(store, bucket2, str(cache), "scheduled")
    factor = HOSTED_FILES / full["files"]
    report = {
        "scale": args.scale, "built": built, "full_publish": full, "incremental_publish_one_day": incremental,
        "incremental_publish_one_day_with_hash_cache": incremental_cached,
        "extrapolated_to_59747_files": {
            "factor": round(factor, 3), "full_seconds": round(full["seconds"] * factor, 1),
            "full_peak_rss_mib_upper_bound": round(full["peak_rss_mib"], 1),
            "incremental_seconds": round(incremental["seconds"] * factor, 1),
            "incremental_seconds_with_hash_cache": round(incremental_cached["seconds"] * factor, 1),
            "hash_cache_bytes": cache.stat().st_size if cache.exists() else None,
            "hash_cache_entries": built["files"],
        },
        "limit_peak_rss_mib": 256, "cpu_count": os.cpu_count(),
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
