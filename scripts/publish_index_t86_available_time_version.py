#!/usr/bin/env python3
"""Publish corrected publication times of the TWSE index and T86 history as new files; stored files never change.

SOURCE-INDEX-T86-AVAILABLE-TIME-VERSION-20261222. The collector rows of ``tw_index_daily`` and of the TWSE
``tw_institutional_flow`` were stored with the time the collector fetched them as ``available_time``, so a history
fetched in one day is invisible to every point-in-time read before that day.

* read-only dry run by default. Writing needs ``--apply`` together with ``--max-write-bytes`` (taken from a dry run);
* one trade date at a time, for ``--from`` to ``--to`` (inclusive);
* the correction of a day is ONE new file, ``normalized/<dataset>/date=<day>/available-time-v2.<content sha>.jsonl.gz``,
  next to the old run files. It is created without overwriting and no other file is opened for writing. The run-file
  readers read every file of a day, and a point-in-time read takes the latest version visible at its decision time:
  before the capture that is the new row, from the capture on it is the old row with the same values;
* a new row is a copy of a retained row. Only ``available_time`` (also inside ``pit``), ``collector_capture_time`` and
  the marker ``available_time_version`` differ. The time comes from ``publication_available_time``, the writer's rule;
* the files of the day are hashed before and after, in the dry run too; a difference is reported and exits 3;
* resumable: a corrected row counts as already correct, so a second run writes nothing.

A row is one (collector source, index or symbol, trade date); its retained copies are the rows of the normalized run
files, and of the raw run files when the normalized ones do not hold it. Every row has exactly one of these counts:

* ``rows_to_change``: a retained copy has a valid publication time earlier than every stored time;
* ``rows_already_correct``: a stored copy already has that time;
* ``rows_without_retained_copy``: only the keyed store holds it;
* ``rows_without_valid_publication``: no copy has a usable publication time (none is invented);
* ``rows_with_value_conflict``: two copies of the same index or symbol and day differ in a value, so it is not known
  which one was published first: nothing is written for it;
* ``rows_before_publication``: a stored time is earlier than the publication, which a new row cannot correct.

The keyed store (``keyed/<dataset>``) keeps one generation per day and deletes the old one, so it is never written
here: ``keyed_rows_late`` counts its rows that keep the capture time (read only with PANTHEON_KEYED_DATASET_READER=keyed).

``bytes_to_write`` is what the new files add on disk to ``normalized/<dataset>``. They are gzip and the collector's
run files are not, so ``uncompressed_bytes_to_write`` is given too: the pool builder scans every uncompressed byte of
the T86 files of its window. ``t86_flow_read_estimate`` applies the hosted cost of that scan to the window as it is
now and with the new files. It is an estimate: the scan is not run here, and the extra time to decompress is not in it.
"""

from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import json
import os
import resource
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.source_ingestion.candidate_pool_market_feed import MAX_BARS_PER_SYMBOL  # noqa: E402
from services.source_ingestion.connectors.collector_bundle import (  # noqa: E402
    PUBLICATION_DATASET_OF_SOURCE,
    publication_available_time,
)
from services.source_ingestion.daily_bars_store import (  # noqa: E402
    COLLECTOR_CAPTURE_TIME_FIELD,
    KEYED_DATASETS,
    KeyedDatasetError,
    KeyedDatasetStore,
)
from services.source_ingestion.market_data_storage import _iter_normalized_rows  # noqa: E402

REPORT_SCHEMA = "index_t86_available_time_version_report.v1"
VERSION = "available-time-v2"
DATASETS = ("tw_index_daily", "tw_institutional_flow")
COUNT_ONLY_DATASETS = ("tw_market_breadth_daily", "tw_margin_short_balance")
LATE_DAYS = 7  # count-only datasets: a row available more than this many days after its trade date is late
VALUE_FIELDS = {
    "tw_index_daily": ("open", "high", "low", "close", "change_points", "change_percent"),
    "tw_institutional_flow": ("foreign_net_shares", "investment_trust_net_shares", "dealer_net_shares",
                              "total_institutional_net_shares"),
}
ENTITY_FIELDS = {"tw_index_daily": ("series_id", "index_name"), "tw_institutional_flow": ("symbol",)}
COUNTS = ("rows_to_change", "rows_already_correct", "rows_without_retained_copy", "rows_without_valid_publication",
          "rows_with_value_conflict", "rows_before_publication")
# Hosted read of 60 symbols on 2026-12-22 (PR #9184, comment 7972490083): 28.4 s for 2,646 MB of plain run files.
FLOW_READ_MS_PER_MB = 10.7
FLOW_READ_CALLER_TIMEOUT_SECONDS = 30  # CANDIDATE_POOL_TIMEOUT_SECONDS in lean_runtime/pool_market_inputs.py


def _time(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if len(text) <= 10:
        return None
    try:
        out = datetime.fromisoformat(text[:-1] + "+00:00" if text[-1] in "zZ" else text)
    except ValueError:
        return None
    return out if out.tzinfo is not None else None


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _meta(row: Mapping[str, Any]) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
    nrow = meta.get("normalized_row")
    return meta, nrow if isinstance(nrow, Mapping) else {}


def _identity(dataset: str, row: Mapping[str, Any]) -> tuple[str, str] | None:
    """(collector source, entity) of a row the publication rule covers, else None."""
    meta, nrow = _meta(row)
    collector = meta.get("collector")
    source = str(collector.get("source_id") or "") if isinstance(collector, Mapping) else ""
    entity = next((str(nrow[f]) for f in ENTITY_FIELDS[dataset] if nrow.get(f)), "")
    return (source, entity) if PUBLICATION_DATASET_OF_SOURCE.get(source) == dataset and entity else None


def _run_files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.glob("*.jsonl*") if p.suffix in (".jsonl", ".gz") and p.is_file())


def _raw_files(root: Path, dataset: str, day: str) -> list[Path]:
    return [p for source, name in sorted(PUBLICATION_DATASET_OF_SOURCE.items()) if name == dataset
            for p in _run_files(root / "raw" / source / dataset / f"date={day}")]


def _days(root: Path, dataset: str, date_from: str, date_to: str) -> list[str]:
    dirs = list((root / "normalized" / dataset).glob("date=*"))
    for source, name in PUBLICATION_DATASET_OF_SOURCE.items():
        if name == dataset:  # the raw bundle cache has date= directories too, without run files of their own
            dirs += [d for d in (root / "raw" / source / dataset).glob("date=*") if _run_files(d)]
    names = {d.name[5:] for d in dirs}
    names |= {p.name[5:-5] for p in (root / "keyed" / dataset / "_manifest").glob("date=*.json")}
    return sorted(d for d in names if date_from <= d <= date_to)


def _hashes(root: Path, dataset: str, day: str) -> dict[str, str]:
    keyed = root / "keyed" / dataset
    paths = [*_run_files(root / "normalized" / dataset / f"date={day}"), *_raw_files(root, dataset, day),
             *(p for p in (keyed / f"date={day}").glob("*") if p.is_file()), keyed / "_manifest" / f"date={day}.json"]
    out = {}
    for path in paths:
        if path.is_file():
            with path.open("rb") as handle:
                out[path.relative_to(root).as_posix()] = hashlib.file_digest(handle, "sha256").hexdigest()
    return out


class _Copy:
    """One retained copy of a row, with its publication time under the writer's rule."""

    __slots__ = ("row", "file", "stored", "capture", "publication", "values", "readable")

    def __init__(self, dataset: str, day: str, source: str, row: Mapping[str, Any], file: str, readable: bool) -> None:
        meta, nrow = _meta(row)
        self.row, self.file, self.readable = row, file, readable
        self.stored = _time(meta.get("available_time"))
        self.capture = _time(meta.get(COLLECTOR_CAPTURE_TIME_FIELD)) or self.stored
        event = _time(meta.get("event_time"))
        self.publication = None
        if event is not None and self.capture is not None and str(nrow.get("trade_date") or "") == day:
            self.publication = publication_available_time(source, dataset, day, event, self.capture)
        self.values = {f: nrow[f] for f in VALUE_FIELDS[dataset] if nrow.get(f) is not None}


def _read_copies(root: Path, dataset: str, day: str, paths: Iterable[Path], readable: bool,
                 out: dict[tuple[str, str], list[_Copy]]) -> tuple[int, int]:
    """Add the covered rows of ``paths``; returns (covered lines, lines of other sources)."""
    lines = other = 0
    for path in paths:
        name = path.relative_to(root).as_posix()
        for row in _iter_normalized_rows(path):
            identity = _identity(dataset, row)
            if identity is None:
                other += 1
                continue
            lines += 1
            out.setdefault(identity, []).append(_Copy(dataset, day, identity[0], row, name, readable))
    return lines, other


def _conflicting_entities(copies: Mapping[tuple[str, str], Sequence[_Copy]]) -> set[str]:
    """Entities with two copies, of one or both sources, that differ in a value both of them have."""
    held: dict[str, dict[str, Any]] = {}
    out = set()
    for (_, entity), group in copies.items():
        values = held.setdefault(entity, {})
        for item in group:
            if any(values.setdefault(field, value) != value for field, value in item.values.items()):
                out.add(entity)
    return out


def _classify(group: Sequence[_Copy]) -> tuple[str, _Copy | None]:
    """(count name, the copy to publish when it is ``rows_to_change``) of one row without a value conflict."""
    valid = [c for c in group if c.publication is not None]
    if not valid:
        return "rows_without_valid_publication", None
    best = min(valid, key=lambda c: (c.publication, not c.readable, c.file))
    stored = [c.stored for c in group if c.readable and c.stored is not None]
    if stored and min(stored) < best.publication:
        return "rows_before_publication", None
    if stored and min(stored) == best.publication:
        return "rows_already_correct", None
    return "rows_to_change", best


def corrected_row(item: _Copy) -> dict[str, Any]:
    row = copy.deepcopy(dict(item.row))
    row = {k: v for k, v in row.items() if k in ("source_id", "connector_id", "dataset", "content_ref", "metadata")}
    meta = row["metadata"]
    row.setdefault("dataset", meta.get("dataset"))  # a raw copy has it only inside its metadata
    meta["available_time"] = _iso(item.publication)
    meta[COLLECTOR_CAPTURE_TIME_FIELD] = _iso(item.capture)
    if isinstance(meta.get("pit"), dict) and "available_time" in meta["pit"]:
        meta["pit"]["available_time"] = meta["available_time"]
    meta["available_time_version"] = {"version": VERSION, "corrects_file": item.file}
    return row


def _encode(rows: Sequence[Mapping[str, Any]]) -> tuple[str, bytes, int]:
    """(file name, gzip content, uncompressed size)."""
    payload = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
                      for r in rows).encode("utf-8")
    return f"{VERSION}.{hashlib.sha256(payload).hexdigest()[:16]}.jsonl.gz", gzip.compress(payload, mtime=0), len(payload)


def _create(directory: Path, name: str, data: bytes) -> Path:
    """Create ``directory/name`` complete or not at all; an existing file is never replaced."""
    directory.mkdir(parents=True, exist_ok=True)
    final = directory / name
    tmp = directory / f".{VERSION}.{os.getpid()}.tmp"  # not matched by the readers' *.jsonl* pattern
    try:
        with open(tmp, "xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(tmp, final)
    finally:
        tmp.unlink(missing_ok=True)
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return final


def _keyed_rows(root: Path, dataset: str, day: str) -> dict[tuple[str, str], bool]:
    """(source, entity) -> the row is late in the keyed store (more than LATE_DAYS after its trade date)."""
    store = KeyedDatasetStore(root, KEYED_DATASETS[dataset])
    manifest = store.read_manifest(day)
    out = {}
    for row in store.read_partition(manifest).values() if manifest else ():
        identity = _identity(dataset, row)
        if identity is not None:
            out[identity] = _is_late(day, _time(_meta(row)[0].get("available_time")))
    return out


def _uncompressed_size(path: Path) -> int:
    """Bytes a reader scans; for gzip the length its last member states, without decompressing."""
    if path.suffix != ".gz":
        return path.stat().st_size
    with path.open("rb") as handle:
        handle.seek(-4, os.SEEK_END)
        return int.from_bytes(handle.read(4), "little")


def _flow_window(root: Path) -> dict[str, dict[str, int]]:
    """T86 files and uncompressed bytes of each partition the pool builder reads: its newest weekday partitions."""
    names = (d.name[5:] for d in (root / "normalized" / "tw_institutional_flow").glob("date=*"))
    days = sorted(d for d in names if _run_files(root / "normalized" / "tw_institutional_flow" / f"date={d}")
                  and date.fromisoformat(d).weekday() < 5)[-MAX_BARS_PER_SYMBOL:]
    out = {}
    for day in days:
        paths = _run_files(root / "normalized" / "tw_institutional_flow" / f"date={day}")
        out[day] = {"files": len(paths), "bytes": sum(_uncompressed_size(p) for p in paths)}
    return out


def _flow_read_estimate(window: Mapping[str, Mapping[str, int]], days: Mapping[str, Any]) -> dict[str, Any]:
    """``window`` is taken before anything is written, so a dry run and its write report the same numbers."""
    added = [days[d]["uncompressed_bytes_to_write"] for d in window if "file" in days.get(d, {})]
    now, extra = sum(w["bytes"] for w in window.values()), sum(added)
    seconds = [round(size / 1e6 * FLOW_READ_MS_PER_MB / 1000, 1) for size in (now, extra, now + extra)]
    return {
        "window_from": min(window, default=None), "window_to": max(window, default=None),
        "window_partitions": len(window), "files_now": sum(w["files"] for w in window.values()),
        "files_added": len(added), "uncompressed_bytes_now": now, "uncompressed_bytes_added": extra,
        "ms_per_mb": FLOW_READ_MS_PER_MB, "seconds_now": seconds[0], "seconds_added": seconds[1],
        "seconds_after": seconds[2], "caller_timeout_seconds": FLOW_READ_CALLER_TIMEOUT_SECONDS,
    }


def _is_late(day: str, available: datetime | None) -> bool:
    return available is not None and available.date() > date.fromisoformat(day) + timedelta(days=LATE_DAYS)


def _widen(block: dict[str, Any], name: str, value: datetime | None) -> None:
    if value is not None:
        text, held = _iso(value), block[name]
        block[name] = [text, text] if held is None else [min(held[0], text), max(held[1], text)]


def _dataset_report(root: Path, dataset: str, date_from: str, date_to: str, *, apply: bool, write_left: int,
                    problems: list[str]) -> tuple[dict[str, Any], int]:
    total: dict[str, Any] = {
        "days_examined": 0, "days_to_change": 0, "days_already_correct": 0,
        **{name.replace("rows_", "days_", 1): 0 for name in COUNTS[2:]},
        "rows_examined": 0, **{name: 0 for name in COUNTS}, "retained_lines_read": 0, "lines_of_other_sources": 0,
        "rows_to_change_from_raw_copy": 0, "keyed_rows": 0, "keyed_rows_late": 0,
        "old_available_time": None, "new_available_time": None, "bytes_to_write": 0,
        "uncompressed_bytes_to_write": 0, "max_day_bytes_to_write": 0,
        "files_written": 0, "bytes_written": 0, "old_files_hashed": 0, "old_files_changed": 0,
    }
    old_digest = hashlib.sha256()
    days: dict[str, Any] = {}
    for day in _days(root, dataset, date_from, date_to):
        total["days_examined"] += 1
        entry: dict[str, Any] = {name: 0 for name in COUNTS}
        days[day] = entry
        before = _hashes(root, dataset, day)
        directory = root / "normalized" / dataset / f"date={day}"
        try:
            copies: dict[tuple[str, str], list[_Copy]] = {}
            lines, other = _read_copies(root, dataset, day, _run_files(directory), True, copies)
            keyed = _keyed_rows(root, dataset, day)
            if not copies or keyed.keys() - copies.keys():
                raw_copies: dict[tuple[str, str], list[_Copy]] = {}
                lines += _read_copies(root, dataset, day, _raw_files(root, dataset, day), False, raw_copies)[0]
                for identity, group in raw_copies.items():
                    copies.setdefault(identity, group)
        except (OSError, EOFError, ValueError, KeyedDatasetError) as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"[:200]
            problems.append(f"{dataset} {day}: unreadable, nothing written for it")
            continue
        total["retained_lines_read"] += lines
        total["lines_of_other_sources"] += other
        total["keyed_rows"] += len(keyed)
        total["keyed_rows_late"] += sum(keyed.values())
        entry["rows_without_retained_copy"] = len(keyed.keys() - copies.keys())
        conflicts = _conflicting_entities(copies)
        rows = []
        for identity in sorted(copies):
            kind, best = (("rows_with_value_conflict", None) if identity[1] in conflicts
                          else _classify(copies[identity]))
            entry[kind] += 1
            if best is not None:
                rows.append(corrected_row(best))
                total["rows_to_change_from_raw_copy"] += not best.readable
                _widen(total, "old_available_time", best.stored)
                _widen(total, "new_available_time", best.publication)
        for name in COUNTS:
            total[name] += entry[name]
            total["rows_examined"] += entry[name]
            if entry[name] and name not in COUNTS[:2]:
                total[name.replace("rows_", "days_", 1)] += 1
        total["days_already_correct"] += sum(entry[n] for n in COUNTS) == entry["rows_already_correct"] > 0
        if rows:
            name, data, plain = _encode(rows)
            total["days_to_change"] += 1
            total["bytes_to_write"] += len(data)
            total["uncompressed_bytes_to_write"] += plain
            total["max_day_bytes_to_write"] = max(total["max_day_bytes_to_write"], len(data))
            entry.update(file=name, bytes_to_write=len(data), uncompressed_bytes_to_write=plain)
            if apply:
                if len(data) > write_left:
                    problems.append(f"{dataset} {day}: stopped, --max-write-bytes reached")
                    break
                path = _create(directory, name, data)
                write_left -= len(data)
                total["files_written"] += 1
                total["bytes_written"] += len(data)
                if list(_iter_normalized_rows(path)) != rows:
                    problems.append(f"{dataset} {day}: the new file does not read back")
        after = _hashes(root, dataset, day)
        changed = sorted(name for name, digest in before.items() if after.get(name) != digest)
        total["old_files_hashed"] += len(before)
        total["old_files_changed"] += len(changed)
        for name in sorted(before):
            old_digest.update(f"{name}\0{before[name]}\n".encode())
        if changed:
            entry["old_files_changed"] = changed
            problems.append(f"{dataset} {day}: {len(changed)} old file(s) changed while the day was processed")
    total["old_files_sha256"] = old_digest.hexdigest()
    return {**total, "days": days}, write_left


def _count_only(root: Path, dataset: str, date_from: str, date_to: str) -> dict[str, Any]:
    out: dict[str, Any] = {"days": 0, "rows": 0, "rows_late": 0, "days_unreadable": 0}
    for directory in sorted((root / "normalized" / dataset).glob("date=*")):
        day = directory.name[5:]
        if not date_from <= day <= date_to:
            continue
        out["days"] += 1
        try:
            for path in _run_files(directory):
                for row in _iter_normalized_rows(path):
                    out["rows"] += 1
                    out["rows_late"] += _is_late(day, _time(_meta(row)[0].get("available_time")))
        except (OSError, EOFError, ValueError):
            out["days_unreadable"] += 1
    return out


def publish(root: str | Path, *, date_from: str, date_to: str, datasets: Sequence[str] = DATASETS,
            apply: bool = False, max_write_bytes: int | None = None) -> dict[str, Any]:
    for value in (date_from, date_to):
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError(f"{value!r} is not an ISO date")
    if date_from > date_to:
        raise ValueError("--from is after --to")
    if unknown := set(datasets) - set(DATASETS):
        raise ValueError(f"unknown dataset: {', '.join(sorted(unknown))}")
    if apply and (max_write_bytes is None or max_write_bytes <= 0):
        raise ValueError("--apply needs --max-write-bytes, the bytes_to_write of a reviewed dry run")
    root = Path(root)
    if not root.is_dir():
        raise ValueError(f"{root} is not a directory")
    started = time.monotonic()
    write_left = max_write_bytes or 0
    problems: list[str] = []
    out: dict[str, Any] = {}
    window = _flow_window(root) if "tw_institutional_flow" in datasets else {}
    for dataset in datasets:
        out[dataset], write_left = _dataset_report(root, dataset, date_from, date_to, apply=apply,
                                                   write_left=write_left, problems=problems)
        if apply and any("--max-write-bytes" in p for p in problems):
            break
    flow = out.get("tw_institutional_flow")
    return {
        "schema_version": REPORT_SCHEMA, "version": VERSION, "root": root.as_posix(), "apply": apply,
        "max_write_bytes": max_write_bytes, "from": date_from, "to": date_to, "datasets": out,
        "bytes_to_write": sum(d["bytes_to_write"] for d in out.values()),
        "bytes_written": sum(d["bytes_written"] for d in out.values()),
        "t86_flow_read_estimate": _flow_read_estimate(window, flow["days"]) if flow else None,
        "count_only": {d: _count_only(root, d, date_from, date_to) for d in COUNT_ONLY_DATASETS},
        "late_means_days_after_trade_date": LATE_DAYS, "problems": problems,
        "peak_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
        "elapsed_seconds": round(time.monotonic() - started, 1),
    }


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", required=True, help="market_data_store root")
    ap.add_argument("--from", dest="date_from", required=True, help="first trade date (ISO)")
    ap.add_argument("--to", dest="date_to", required=True, help="last trade date (ISO)")
    ap.add_argument("--dataset", action="append", choices=DATASETS, help="only this dataset (default: both)")
    ap.add_argument("--apply", action="store_true", help="create the new files (default: report only)")
    ap.add_argument("--max-write-bytes", type=int, help="required with --apply: stop before writing more than this")
    ap.add_argument("--report", help="write the full report JSON here (outside --root)")
    args = ap.parse_args(argv)
    try:
        if args.report and Path(args.report).resolve().is_relative_to(Path(args.root).resolve()):
            raise ValueError("--report must be outside --root")
        report = publish(args.root, date_from=args.date_from, date_to=args.date_to,
                         datasets=args.dataset or DATASETS, apply=args.apply, max_write_bytes=args.max_write_bytes)
    except ValueError as exc:
        print(f"stopped: {exc}", file=sys.stderr)
        return 2
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                                     encoding="utf-8")
        report = {**report, "datasets": {name: {k: v for k, v in block.items() if k != "days"}
                                         for name, block in report["datasets"].items()}}
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    for problem in report["problems"][:20]:
        print(problem, file=sys.stderr)
    return 3 if report["problems"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
