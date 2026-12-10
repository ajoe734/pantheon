#!/usr/bin/env python3
"""One-time restamp of stored daily prices whose ``available_time`` is the collector's capture time.

SOURCE-DAILY-BARS-PUBLICATION-AVAILABLE-TIME-20261210. The collector price-history rows were stored with the time
the collector fetched them as ``available_time``, so a history fetched in one day is invisible to every
point-in-time read before that day. This tool gives those stored rows their publication time.

* dry run by default (report only, nothing is written); ``--apply`` writes;
* ``--from`` and ``--to`` name the stored trade dates examined (inclusive);
* a priced row changes only when its stored ``available_time`` is the capture time of a retained collector copy
  with the same open, high, low and close, and that copy has a valid publication time on its own trade date
  (``price_available_time``, the rule of the store merge). Nothing but ``available_time`` changes; no time is invented;
* writes go through ``DailyBarsStore`` under its manifest lock: one new generation per changed day, with the
  survivorship evidence bound to the new digest in the same write; the old generation of that day is removed by
  the same write, so at most one day exists twice on disk;
* resumable: each day is committed on its own, and a second run finds nothing to change.

Report counts are per priced row, per venue and in total:

* ``rows_to_change``;
* ``rows_already_correct``: the stored time is already on the row's own trade date, at or after the close, and no
  retained copy says it is a capture time with an earlier publication;
* ``rows_without_retained_copy``: no retained copy with these prices was captured at the stored time;
* ``price_conflicts``: the retained copies of the row all have other prices (or the one captured at the stored
  time does);
* ``rows_without_valid_publication``: the matching copy has no publication time on its own trade date.

``bytes_to_write`` is the size of the new part files, manifest and lineage of the changed days; per venue it is
that total shared by the venue's rows to change.
"""

from __future__ import annotations

import argparse
import io
import json
import resource
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import backfill_daily_bars as bf  # noqa: E402
from services.source_ingestion.daily_bars_store import (  # noqa: E402
    COLLECTOR_CAPTURE_TIME_FIELD,
    PRICE_HISTORY_SOURCE_IDS,
    ROW_GROUP_ROWS,
    DailyBarsStore,
    _available_time,
    _body_of,
    _require_pyarrow,
    _schema,
    price_available_time,
    valid_price_publication_time,
    validate_trade_date,
)

REPORT_SCHEMA = "restamp_daily_bars_available_time_report.v1"
VENUES = ("TWSE", "TPEx", "other")
COUNTS = ("rows_examined", "rows_to_change", "rows_already_correct", "rows_without_retained_copy",
          "price_conflicts", "rows_without_valid_publication")
_PRICES = ("open", "high", "low", "close")


def venue_of(symbol: str) -> str:
    suffix = symbol.rsplit(".", 1)[-1].upper() if "." in symbol else ""
    return {"TWSE": "TWSE", "TPEX": "TPEx"}.get(suffix, "other")


def index_files(root: Path, date_from: str, date_to: str) -> dict[str, list[Path]]:
    """Trade date in range -> retained run files holding it. A run file cannot hold a trade date later than the
    day it was written, so partitions written before ``date_from`` are not read."""
    out: dict[str, list[Path]] = {}
    for path in bf.run_files(root):
        if path.parent.name[5:] < date_from:
            continue
        dates = set()
        for row in bf._iter_rows(path):
            trade_date, symbol = bf.row_fields(row)
            if trade_date and symbol and date_from <= trade_date <= date_to:
                dates.add(trade_date)
        for trade_date in dates:
            out.setdefault(trade_date, []).append(path)
    return out


def retained_copies(trade_date: str, files: Sequence[Path]) -> dict[str, set[tuple]]:
    """symbol -> {(prices, capture time, publication time or None)} of the collector price-history copies."""
    out: dict[str, set[tuple]] = {}
    for path in files:
        for row in bf._iter_rows(path):
            day, symbol = bf.row_fields(row)
            if day != trade_date or symbol is None:
                continue
            meta = bf.effective_metadata(row)
            collector = meta.get("collector")
            if not isinstance(collector, Mapping) or collector.get("source_id") not in PRICE_HISTORY_SOURCE_IDS:
                continue
            if COLLECTOR_CAPTURE_TIME_FIELD in meta:  # written with the publication time already
                capture = _available_time(({"available_time": meta[COLLECTOR_CAPTURE_TIME_FIELD]},))
                publication = _available_time((meta,))
            else:
                capture = _available_time((meta,))
                normalized = meta.get("normalized_row")
                body = normalized if isinstance(normalized, Mapping) else meta
                publication, kept = price_available_time((body, _body_of(meta), meta), meta, trade_date)
                if kept:
                    publication = None
            if capture is None:
                continue
            if publication is not None and not valid_price_publication_time(publication, trade_date, capture):
                publication = None
            out.setdefault(symbol, set()).add((bf._ohlcv(row)[:4], capture, publication))
    return out


def classify_row(row: Mapping[str, Any], copies: set[tuple]) -> tuple[str, datetime | None]:
    """(report count name, new available time when it is ``rows_to_change``) of one stored priced row."""
    stored = row.get("available_time")
    prices = tuple(row.get(f) for f in _PRICES)
    captured_then = [c for c in copies if c[1] == stored]
    matched = [c for c in captured_then if c[0] == prices]
    if matched:
        publications = [c[2] for c in matched if c[2] is not None]
        if not publications:
            return "rows_without_valid_publication", None
        new = max(publications)
        return ("rows_already_correct", None) if new == stored else ("rows_to_change", new)
    if captured_then:
        return "price_conflicts", None
    if stored is not None and valid_price_publication_time(stored, row["trade_date"], stored):
        return "rows_already_correct", None
    if copies and all(c[0] != prices for c in copies):
        return "price_conflicts", None
    return "rows_without_retained_copy", None


def _bytes_to_write(store: DailyBarsStore, trade_date: str, rows: Sequence[Mapping[str, Any]]) -> int:
    """Size of one new generation of the day: its part files (encoded in memory), manifest and lineage (written
    twice by a publish)."""
    pa, pq = _require_pyarrow()
    parts: dict[tuple[str, bool], list[Mapping[str, Any]]] = {}
    for row in sorted(rows, key=lambda r: (r["market"], r["symbol"])):
        parts.setdefault((row["market"], row["close"] is None), []).append(row)
    total = 0
    for part in parts.values():
        sink = io.BytesIO()
        pq.write_table(pa.Table.from_pylist(list(part), schema=_schema(pa)), sink, compression="zstd",
                       row_group_size=ROW_GROUP_ROWS)
        total += sink.getbuffer().nbytes
    for path, times in ((store._manifest_path(trade_date), 1), (store.lineage_dir / f"date={trade_date}.json", 2)):
        if path.is_file():
            total += times * path.stat().st_size
    return total


def _block() -> dict[str, Any]:
    return {"days": 0, "days_to_change": 0, **{name: 0 for name in COUNTS},
            "old_available_time": None, "new_available_time": None, "bytes_to_write": 0}


def _widen(block: dict[str, Any], name: str, value: datetime) -> None:
    held = block[name]
    block[name] = [value, value] if held is None else [min(held[0], value), max(held[1], value)]


def restamp(root: str | Path, *, date_from: str, date_to: str, apply: bool = False,
            store: DailyBarsStore | None = None) -> dict[str, Any]:
    for value in (date_from, date_to):
        if validate_trade_date(value) != value:
            raise ValueError(f"{value!r} is not an ISO date")
    if date_from > date_to:
        raise ValueError("--from is after --to")
    started = time.monotonic()
    root = Path(root)
    # a fault hook (here a no-op) keeps the store's start-up repair of another dataset from writing
    store = store or DailyBarsStore(root, fault=lambda _step: None)
    files = index_files(root, date_from, date_to)
    venues = {venue: _block() for venue in VENUES}
    total = _block()
    days: dict[str, Any] = {}
    mismatches: list[str] = []
    rows_changed = max_day_bytes = 0
    for trade_date in store.read_manifest_dates():
        if not date_from <= trade_date <= date_to:
            continue
        rows = store._read_day_rows(store.read_manifest(trade_date))
        copies = retained_copies(trade_date, files.get(trade_date, ()))
        changes: dict[tuple[str, str, str], tuple[datetime, datetime]] = {}
        seen: set[str] = set()
        per_venue: dict[str, int] = {}
        day_counts = {name: 0 for name in COUNTS}
        for key, row in rows.items():
            if row.get("close") is None:
                continue
            venue = venue_of(row["symbol"])
            seen.add(venue)
            kind, new = classify_row(row, copies.get(row["symbol"], set()))
            for block in (venues[venue], total):
                block["rows_examined"] += 1
                block[kind] += 1
                if new is not None:
                    _widen(block, "old_available_time", row["available_time"])
                    _widen(block, "new_available_time", new)
            day_counts["rows_examined"] += 1
            day_counts[kind] += 1
            if new is not None:
                changes[key] = (row["available_time"], new)
                per_venue[venue] = per_venue.get(venue, 0) + 1
        for venue in seen:
            venues[venue]["days"] += 1
        total["days"] += 1
        if changes:
            restamped = [{**row, "available_time": changes[key][1]} if key in changes else row
                         for key, row in rows.items()]
            size = _bytes_to_write(store, trade_date, restamped)
            max_day_bytes = max(max_day_bytes, size)
            total["days_to_change"] += 1
            total["bytes_to_write"] += size
            for venue, count in per_venue.items():
                venues[venue]["days_to_change"] += 1
                venues[venue]["bytes_to_write"] += size * count // len(changes)
        del rows
        if apply:
            changed = store.restamp_available_time(trade_date, changes)
            rows_changed += changed
            if changes:
                day_counts["rows_changed"] = changed
                if changed != len(changes) or not store.verify_day(trade_date)["verified"]:
                    mismatches.append(trade_date)
        days[trade_date] = day_counts
    for block in (*venues.values(), total):
        for name in ("old_available_time", "new_available_time"):
            if block[name] is not None:
                block[name] = [t.isoformat() for t in block[name]]
    return {
        "schema_version": REPORT_SCHEMA, "root": root.as_posix(), "apply": apply, "from": date_from, "to": date_to,
        "venues": {venue: block for venue, block in venues.items() if block["days"]},
        "total": total, "rows_changed": rows_changed, "mismatches": mismatches,
        "max_day_bytes_to_write": max_day_bytes,
        "peak_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
        "elapsed_seconds": round(time.monotonic() - started, 1),
        "days": days,
    }


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", required=True, help="market_data_store root")
    ap.add_argument("--from", dest="date_from", required=True, help="first stored trade date (ISO)")
    ap.add_argument("--to", dest="date_to", required=True, help="last stored trade date (ISO)")
    ap.add_argument("--apply", action="store_true", help="write the new times (default: report only)")
    ap.add_argument("--report", help="write the report JSON here")
    args = ap.parse_args(argv)
    try:
        report = restamp(args.root, date_from=args.date_from, date_to=args.date_to, apply=args.apply)
    except ValueError as exc:
        print(f"restamp stopped: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True)
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(text + "\n", encoding="utf-8")
        print(json.dumps({k: v for k, v in report.items() if k != "days"}, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(text)
    if report["mismatches"]:
        print(f"restamp: {len(report['mismatches'])} day(s) did not verify: {', '.join(report['mismatches'][:10])}",
              file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
