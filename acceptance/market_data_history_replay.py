"""Read-only historical replay parity for daily bars and the market snapshot (MARKET-DATA-HISTORY-REPLAY-CHECK-20261226).

Separates the functional check of MARKET-DATA-ONE-WRITE-HOSTED-ACCEPTANCE-20261117 from the long background soak:
the stored history is replayed on demand instead of waiting for new days.

* ``--market-data-root`` (holds ``normalized/`` and ``daily_bars/``): for every trade date the rows expected from the
  ``normalized/tw_price_daily`` run files (the rules of ``scripts/backfill_daily_bars.py`` and
  ``DailyBarsStore.extract_rows``) are compared by ``(market, symbol, trade_date)`` with the rows the committed manifest
  names; the manifest date, the partition path of every file and the date and market of every row must agree, and
  the file kind and symbol range the readers prune by must not hide a row. ``--listing-state`` leaves out expired
  warrants only while the list is fresh on ``--today`` (the replay basis date); otherwise every row stays expected
  and the check does not pass.
* ``--journal`` (+ ``--sqlite``, default ``<journal>.current.sqlite3``): the last 60 daily closes of every symbol in
  the journal are compared with the SQLite ``snapshot_current`` record, and the journal, the database and its WAL are
  each checked against the byte limits of design SD_MARKET_DATA_ONE_WRITE_PER_DAY section 6.

Nothing is written below the source paths and no service is called. SQLite is never opened in place (opening a WAL
database can create or recover its side files): the database and WAL are copied to a temporary directory that is
removed afterwards. No store writer lock is taken; a source that changes while it is read is retried and then
reported as inconclusive. The report goes to stdout only.

Exit 0 passed, 1 failed, 2 inconclusive (nothing to compare, unreadable input, source kept changing) or bad usage.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from scripts.backfill_daily_bars import collect_day, index_run_files
from services.source_ingestion import requirement_state as snapshot_state
from services.source_ingestion.daily_bars_store import (
    NEW_COLUMNS,
    STATUS_ONLY_KIND,
    DailyBarsStore,
    _require_pyarrow,
    file_sha256,
)
from services.source_ingestion.security_listing import ListingState

SCHEMA_VERSION = "market_data_history_replay.v1"
PASSED, FAILED, INCONCLUSIVE = "passed", "failed", "inconclusive"
EXIT_CODES = {PASSED: 0, FAILED: 1, INCONCLUSIVE: 2}
SAMPLE_LIMIT = 20  # keys listed per finding; the counts are always complete
CLOSE_WINDOW = 60
READ_ATTEMPTS = 3
BAR_FIELDS = ("open", "high", "low", "close", "volume", "adjusted", *NEW_COLUMNS)
# As in snapshot_current_stats(): the database/live ratio only counts for a database file above this size (schema
# pages dominate a small one). The WAL has its own limit.
FILE_RATIO_MIN_DB_BYTES = 8 * 1024 * 1024
# Findings an expired warrant can cause: they prove nothing while the given listing cannot be used.
LISTING_DEPENDENT = frozenset({"missing_days", "missing_in_daily_bars", "conflicting_normalized_keys"})
# Hard limits fail the check; budgets only warn.
LIMITS: Mapping[str, float] = {
    "record_bytes": snapshot_state.SNAPSHOT_RECORD_ALARM_BYTES,
    "live_bytes": snapshot_state.SNAPSHOT_LIVE_CEILING_BYTES,
    "file_to_live_ratio": snapshot_state.SNAPSHOT_FILE_ALARM_RATIO,
    "wal_bytes": snapshot_state.SNAPSHOT_WAL_BUDGET_BYTES,
    "journal_bytes": snapshot_state.MARKET_SNAPSHOT_CAPTURE_BOUND_BYTES,
}
BUDGETS: Mapping[str, float] = {
    "record_bytes": snapshot_state.SNAPSHOT_RECORD_BUDGET_BYTES,
    "live_bytes": snapshot_state.SNAPSHOT_LIVE_BUDGET_BYTES,
    "file_to_live_ratio": snapshot_state.SNAPSHOT_FILE_BUDGET_RATIO,
}


class SourceChanged(RuntimeError):
    """The source files changed during every read attempt."""


class _EverySymbolListed:
    """Without a usable listing state nothing is treated as an expired warrant: every normalized symbol is expected."""

    ordinary_share_registry: Mapping[str, Any] = {}

    def is_listed(self, symbol: str) -> bool:
        return True


class _Findings:
    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self.samples: dict[str, list[str]] = {}

    def add(self, kind: str, key: str) -> None:
        self.counts[kind] += 1
        held = self.samples.setdefault(kind, [])
        if len(held) < SAMPLE_LIMIT:
            held.append(key)


# -- daily bars ----------------------------------------------------------------------------------

def _stored_rows(
    store: DailyBarsStore, day: str, manifest: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str]]:
    """Every stored row (duplicates kept) of the files one manifest names, what is wrong with those files, where the
    manifest, a file path or a row disagrees with the date (or market) of its partition, and which file entries
    would make ``DailyBarsReader`` skip rows the file holds."""
    _, pq = _require_pyarrow()
    rows: list[dict[str, Any]] = []
    problems: list[str] = []
    misplaced: list[str] = []
    hidden: list[str] = []
    if manifest.get("trade_date") != day:
        misplaced.append(f"manifest trade_date {manifest.get('trade_date')}")
    for entry in manifest.get("files", ()):
        path = store.bars_dir / entry["path"]
        if not path.is_file() or path.stat().st_size != int(entry["bytes"]):
            problems.append(f"{entry['path']}: missing or different size")
            continue
        if entry.get("sha256") and file_sha256(path) != entry["sha256"]:
            problems.append(f"{entry['path']}: different sha256")
            continue
        held = pq.ParquetFile(path).read().to_pylist()
        parts = Path(entry["path"]).parts
        if len(parts) != 3 or parts[1] != f"date={day}":
            misplaced.append(f"{entry['path']}: file outside date={day}")
        wrong = sum(1 for r in held if r.get("trade_date") != day or parts[0] != f"market={r.get('market')}")
        if wrong:
            misplaced.append(f"{entry['path']}: {wrong} rows of another date or market")
        symbols = [str(r.get("symbol")) for r in held]
        low, high = entry.get("min_symbol"), entry.get("max_symbol")
        if symbols and (low is None or high is None or low > min(symbols) or high < max(symbols)):
            hidden.append(f"{entry['path']}: symbol range {low}..{high} does not cover its rows")
        # Price reads skip status only files; the not-traded read opens nothing else.
        if entry.get("kind") == STATUS_ONLY_KIND:
            if any(r.get("close") is not None for r in held):
                hidden.append(f"{entry['path']}: marked {STATUS_ONLY_KIND} but holds rows with a close")
        elif any(r.get("close") is None and r.get("trading_status") == "not_traded" for r in held):
            hidden.append(f"{entry['path']}: holds not_traded rows but is not marked {STATUS_ONLY_KIND}")
        rows.extend(held)
    return rows, problems, misplaced, hidden


def check_daily_bars(
    root: str | Path,
    *,
    listing_state: str | Path | None = None,
    today: str | None = None,
    start: str | None = None,
    end: str | None = None,
    last_days: int | None = None,
) -> dict[str, Any]:
    root = Path(root)
    listing: Any = _EverySymbolListed()
    listing_status = None
    if listing_state is not None:
        if not Path(listing_state).is_file():
            raise FileNotFoundError(f"listing state not found: {listing_state}")
        if today is None:
            raise ValueError("a listing state needs the replay basis date (today)")
        state = ListingState.load(listing_state)
        listing_status = state.status(today)
        if listing_status == "fresh":  # as in backfill: an older list cannot tell expired warrants apart
            listing = state
    listing_unusable = listing_status not in (None, "fresh")
    # The no-op fault hook turns off the constructor's keyed-store repair, which writes.
    store = DailyBarsStore(root, fault=lambda step: None)
    plans, totals = index_run_files(root)
    stored_dates = set(store.read_manifest_dates())
    dates = sorted(d for d in set(plans) | stored_dates if (not start or d >= start) and (not end or d <= end))
    if last_days is not None:
        dates = dates[-last_days:]

    findings = _Findings()
    days: dict[str, Any] = {}
    unverifiable: list[str] = []
    totals_out = Counter({"expected_rows": 0, "stored_rows": 0, "duplicate_normalized_rows": 0,
                          "resolved_volume_conflicts": 0, "v1_days": 0})
    rejected_total: Counter[str] = Counter()
    seen: set[tuple[str, str, str]] = set()  # stored keys of all days: a key belongs to exactly one place

    def read_stored(day: str, manifest: Mapping[str, Any]) -> tuple[dict[tuple[str, str, str], Mapping[str, Any]], int]:
        raw, problems, misplaced, hidden = _stored_rows(store, day, manifest)
        for problem in hidden:
            findings.add("manifest_entry_mismatch", f"{day} {problem}")
        for problem in problems:
            findings.add("unreadable_files", f"{day} {problem}")
        for problem in misplaced:
            findings.add("partition_date_mismatch", f"{day} {problem}")
        if len(raw) != manifest.get("row_count"):
            findings.add("manifest_row_count_mismatch", f"{day} {len(raw)} != {manifest.get('row_count')}")
        stored: dict[tuple[str, str, str], Mapping[str, Any]] = {}
        for row in raw:
            key = (row["market"], row["symbol"], row["trade_date"])
            if key in seen:
                findings.add("duplicate_daily_bars_keys", f"{key[2]} {key[0]}:{key[1]} (read in date={day})")
            seen.add(key)
            stored[key] = row
        return stored, len(raw)

    def close_day(day: str, before: Counter[str]) -> None:
        delta = findings.counts - before
        if delta:
            days[day] = dict(sorted(delta.items()))

    for day in dates:
        before = Counter(findings.counts)
        if day not in plans:  # run files were cleaned up: no values to compare, but the partition must still agree
            unverifiable.append(day)
            read_stored(day, store.read_manifest(day))
            close_day(day, before)
            continue
        collected = collect_day(day, plans[day].files, listing)
        rows, rejected, _ = store.extract_rows(
            collected["records"], ingest_run_id=f"replay-{day}", default_market="TW")
        rejected_total.update(rejected)
        conflicting = {s for s, kind in collected["conflicts"].items() if kind == "price"}
        expected = {(r["market"], r["symbol"], r["trade_date"]): r for r in rows if r["symbol"] not in conflicting}
        for symbol in sorted(conflicting):
            findings.add("conflicting_normalized_keys", f"{day} {symbol}")

        manifest = store.read_manifest(day)
        stored: dict[tuple[str, str, str], Mapping[str, Any]] = {}
        fields = BAR_FIELDS
        stored_count = 0
        if manifest is None:
            if expected:  # the writer commits no manifest for a day with nothing to write
                findings.add("missing_days", day)
        else:
            if manifest.get("schema_version") == "daily_bars_manifest.v1":
                totals_out["v1_days"] += 1
                fields = tuple(f for f in BAR_FIELDS if f not in NEW_COLUMNS)
            stored, stored_count = read_stored(day, manifest)

        for market, symbol, trade_date in sorted(expected.keys() - stored.keys()):
            findings.add("missing_in_daily_bars", f"{trade_date} {market}:{symbol}")
        for market, symbol, trade_date in sorted(stored.keys() - expected.keys()):
            if symbol not in conflicting or trade_date != day:
                findings.add("extra_in_daily_bars", f"{trade_date} {market}:{symbol} (read in date={day})")
        for key in sorted(expected.keys() & stored.keys()):
            differing = [f for f in fields if expected[key].get(f) != stored[key].get(f)]
            if differing:
                findings.add("different_rows", f"{day} {key[0]}:{key[1]} {','.join(differing)}")

        totals_out["expected_rows"] += len(expected)
        totals_out["stored_rows"] += stored_count
        totals_out["duplicate_normalized_rows"] += collected["duplicates"]
        totals_out["resolved_volume_conflicts"] += sum(1 for k in collected["conflicts"].values() if k == "volume")
        close_day(day, before)

    compared = len(dates) - len(unverifiable)
    if set(findings.counts) - (LISTING_DEPENDENT if listing_unusable else frozenset()):
        status = FAILED
    elif listing_unusable or not compared or not totals_out["expected_rows"] or totals["rows_without_trade_date"] \
            or totals["rows_without_symbol"]:
        status = INCONCLUSIVE
    else:
        status = PASSED
    return {
        "status": status,
        "listing_state_used": listing_status == "fresh",
        "listing_status": listing_status,
        "listing_basis_date": today if listing_state is not None else None,
        "normalized_files": totals["files"],
        "normalized_rows": totals["rows"],
        "normalized_rows_without_trade_date": totals["rows_without_trade_date"],
        "normalized_rows_without_symbol": totals["rows_without_symbol"],
        "compared_days": compared,
        "first_date": dates[0] if dates else None,
        "last_date": dates[-1] if dates else None,
        "unverifiable_days_without_run_files": len(unverifiable),
        "unverifiable_days_sample": unverifiable[:SAMPLE_LIMIT],
        **totals_out,
        "rejected_normalized_rows": dict(sorted(rejected_total.items())),
        "findings": dict(sorted(findings.counts.items())),
        "samples": dict(sorted(findings.samples.items())),
        "days_with_findings": days,
    }


# -- market snapshot -----------------------------------------------------------------------------

def _signature(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def _journal_lines(path: Path) -> Iterator[str]:
    with path.open("rb") as handle:
        for line in handle:
            if line.endswith(b"\n"):  # a partial tail is an append in progress
                yield line[:-1].decode("utf-8")


def _read_snapshot_sources(journal: Path, database: Path) -> tuple[dict, list[tuple], dict[str, int]]:
    """One consistent view: (journal latest per key, SQLite rows, file sizes)."""
    wal = Path(f"{database}-wal")
    paths = (journal, database, wal)
    for _attempt in range(READ_ATTEMPTS):
        before = [_signature(p) for p in paths]
        for path, signature in zip(paths[:2], before):
            if signature is None:
                raise FileNotFoundError(f"snapshot source not found: {path}")
        try:
            published = snapshot_state._market_snapshots_from_lines(_journal_lines(journal), path=journal)
            with tempfile.TemporaryDirectory(prefix="history-replay-") as scratch:
                copy = Path(scratch) / "current.sqlite3"
                shutil.copyfile(database, copy)
                if before[2] is not None:
                    shutil.copyfile(wal, f"{copy}-wal")
                with closing(sqlite3.connect(copy)) as conn:
                    rows = conn.execute(
                        "SELECT symbol, dataset, digest, record, observed_at FROM snapshot_current"
                    ).fetchall()
        except Exception:
            if [_signature(p) for p in paths] == before:
                raise  # the source did not move: it really is unreadable
            continue
        if [_signature(p) for p in paths] == before:
            sizes = {name: (s[1] if s else 0) for name, s in zip(("journal", "database", "wal"), before)}
            return published, rows, sizes
    raise SourceChanged(f"snapshot sources changed during {READ_ATTEMPTS} reads; replay a copy or retry when idle")


def _closes(snapshot: Any) -> list[tuple[str, float]]:
    return [(p.event_time, p.close) for p in snapshot.points][-CLOSE_WINDOW:]


def check_snapshot(
    journal: str | Path,
    database: str | Path | None = None,
    *,
    limits: Mapping[str, float] = LIMITS,
) -> dict[str, Any]:
    journal = Path(journal)
    database = Path(database) if database is not None else Path(f"{journal}.current.sqlite3")
    published, rows, sizes = _read_snapshot_sources(journal, database)
    daily = snapshot_state.DAILY_SNAPSHOT_DATASET
    findings = _Findings()

    journal_records = {symbol: snap for (symbol, dataset), snap in published.items() if dataset == daily}
    stored: dict[str, Any] = {}
    for symbol, dataset, digest, record, observed_at in rows:
        if dataset != daily:
            continue
        try:
            stored[symbol] = snapshot_state._snapshot_from_row(
                (symbol, dataset), (digest, bytes(record), observed_at))
        except snapshot_state.MarketSnapshotStateError as exc:
            findings.add("unreadable_sqlite_records", f"{symbol}: {exc}")

    unreadable = {symbol for symbol, dataset, *_ in rows if dataset == daily} - stored.keys()
    for symbol in sorted(journal_records.keys() - stored.keys() - unreadable):
        findings.add("missing_in_sqlite", symbol)
    for symbol in sorted(stored.keys() - journal_records.keys()):
        findings.add("extra_in_sqlite", symbol)
    compared_closes = 0
    for symbol in sorted(journal_records.keys() & stored.keys()):
        left, right = _closes(journal_records[symbol]), _closes(stored[symbol])
        compared_closes += len(left)
        if left != right:
            lost, added = set(left) - set(right), set(right) - set(left)
            findings.add("different_close_windows",
                         f"{symbol}: {len(lost)} only in journal, {len(added)} only in sqlite")
    for side, records in (("journal", journal_records), ("sqlite", stored)):
        for symbol, snap in sorted(records.items()):
            trade_days = [snapshot_state._taipei_trade_date(p.event_time) for p in snap.points]
            if len(set(trade_days)) != len(trade_days):
                findings.add("duplicate_trade_dates", f"{side} {symbol}")
            if len(snap.points) > CLOSE_WINDOW:
                findings.add("windows_over_60_closes", f"{side} {symbol}: {len(snap.points)}")

    # Byte bounds cover every stored dataset, not only the daily one.
    record_sizes = [len(row[3]) for row in rows]
    live = sum(record_sizes)
    measured: dict[str, float | None] = {
        "record_bytes": max(record_sizes, default=0),
        "live_bytes": live,
        "file_to_live_ratio": sizes["database"] / live
        if live and sizes["database"] > FILE_RATIO_MIN_DB_BYTES else None,
        "wal_bytes": sizes["wal"],
        "journal_bytes": sizes["journal"],
    }
    over = {k: {"measured": v, "limit": limits[k]} for k, v in measured.items() if v is not None and v > limits[k]}
    over_budget = {k: {"measured": v, "budget": BUDGETS[k]} for k, v in measured.items()
                   if k in BUDGETS and v is not None and v > BUDGETS[k]}

    if findings.counts or over:
        status = FAILED
    elif not compared_closes:
        status = INCONCLUSIVE
    else:
        status = PASSED
    return {
        "status": status,
        "journal_daily_symbols": len(journal_records),
        "sqlite_daily_symbols": len(stored),
        "compared_closes": compared_closes,
        "close_window": CLOSE_WINDOW,
        "findings": dict(sorted(findings.counts.items())),
        "samples": dict(sorted(findings.samples.items())),
        "bytes": {**measured, "database_bytes": sizes["database"]},
        "over_limit": over,
        "over_budget_warning": over_budget,
    }


# -- CLI -----------------------------------------------------------------------------------------

def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _iso_date(text: str) -> str:
    return date.fromisoformat(text).isoformat()


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--market-data-root", help="directory holding normalized/ and daily_bars/")
    ap.add_argument("--listing-state", help="listing state file: expired warrants are not expected (as in backfill)")
    ap.add_argument("--today", type=_iso_date, help="replay basis date of the listing freshness check")
    ap.add_argument("--from", dest="start", help="first trade date (YYYY-MM-DD)")
    ap.add_argument("--to", dest="end", help="last trade date (YYYY-MM-DD)")
    ap.add_argument("--last-days", type=_positive, help="only the newest N trade dates")
    ap.add_argument("--journal", help="market snapshot journal (JSONL)")
    ap.add_argument("--sqlite", help="snapshot_current database (default: <journal>.current.sqlite3)")
    args = ap.parse_args(argv)
    if not args.market_data_root and not args.journal:
        ap.error("give --market-data-root, --journal, or both")
    if args.sqlite and not args.journal:
        ap.error("--sqlite needs --journal")
    if args.listing_state and not args.today:
        ap.error("--listing-state needs --today")

    checks = []
    if args.market_data_root:
        checks.append(("daily_bars", lambda: check_daily_bars(
            args.market_data_root, listing_state=args.listing_state, today=args.today,
            start=args.start, end=args.end, last_days=args.last_days)))
    if args.journal:
        checks.append(("snapshot_current", lambda: check_snapshot(args.journal, args.sqlite)))
    report: dict[str, Any] = {"schema_version": SCHEMA_VERSION}
    for name, run in checks:
        try:
            report[name] = run()
        except Exception as exc:  # noqa: BLE001 - an unreadable source is never a pass
            report[name] = {"status": INCONCLUSIVE, "error": f"{type(exc).__name__}: {exc}"[:300]}
    statuses = [report[name]["status"] for name, _ in checks]
    report["status"] = next(s for s in (FAILED, INCONCLUSIVE, PASSED) if s in statuses)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return EXIT_CODES[report["status"]]


if __name__ == "__main__":
    sys.exit(main())
