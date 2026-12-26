#!/usr/bin/env python3
"""Backfill keyed partitions and write-time summaries for the three survivorship auxiliary datasets.

SOURCE-SURVIVORSHIP-AUX-DATASETS-KEYED-20261204:
  - ``tw_trading_suspension``
  - ``tw_trading_holidays``
  - ``tw_market_status_capture``

Dry-run by default: scans existing ``normalized/<dataset>/date=*/*.jsonl*`` run files, reports
file/row counts, input and projected keyed bytes, elapsed run time, and every date where
duplicate copies of the same key disagree in substantive content. Pass ``--apply`` (requires
operator approval on hosted) to write the keyed partitions and per-date summaries through
``KeyedDatasetStore``. Never deletes any existing run files.

MARKET-KEYED-FLOW-MARGIN-DAY-BUDGET-20261225: ``--datasets tw_institutional_flow tw_margin_short_balance``
(not in the default set) rebuilds the partitions from ``--since`` (default 2026-12-22) onward. The report
gives, per date, rows by connector and the projected bytes of the merge with the stored partition against
the day budget. A refused date is listed and the other dates are still applied.

``dates[].projected_*`` is what ``--apply`` would publish; ``dates[].stored_check`` compares what is stored now
(under ``--apply``: before the write) with the run files, key by key and by content hash. After a backfill, run
``<root> --datasets tw_institutional_flow tw_margin_short_balance --verify``: it writes nothing and exits 1
unless every date of each dataset is complete. "Complete" is relative to the run files: a date or a source that
never reached ``normalized/`` cannot be told from here.
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

DEFAULT_DATASETS: tuple[str, ...] = (
    "tw_trading_suspension",
    "tw_trading_holidays",
    "tw_market_status_capture",
)
OFFICIAL_CHIP_DATASETS: tuple[str, ...] = ("tw_institutional_flow", "tw_margin_short_balance")
# First date written under the current key (symbol.before.market); older partitions are left alone.
OFFICIAL_CHIP_SINCE = "2026-12-22"
SCHEMA_VERSION = "backfill_keyed_aux_datasets.v1"
_MAX_SAMPLE_FILES_PER_KEY = 4
_MAX_SAMPLE_KEYS = 20


def _compact_raw_row(row: Mapping[str, Any], dataset: str, *, dir_date: str) -> dict[str, Any]:
    """Normalize a stored run-file row into the compact keyed record shape without losing provenance."""
    raw_meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
    meta = dict(raw_meta)
    nrow_raw = meta.get("normalized_row")
    nrow = dict(nrow_raw) if isinstance(nrow_raw, Mapping) else {}
    if nrow:
        if not any(nrow.get(k) not in (None, "") for k in ("date", "trade_date", "as_of_date", "event_time")) and len(dir_date) == 10:
            nrow["trade_date"] = dir_date
            nrow.setdefault("date", dir_date)
        meta["normalized_row"] = nrow
        meta = {k: v for k, v in meta.items() if k == "normalized_row" or k not in nrow or nrow[k] != v}
    elif len(dir_date) == 10 and not any(meta.get(k) not in (None, "") for k in ("date", "trade_date", "as_of_date", "event_time")):
        meta["trade_date"] = dir_date
    return {
        "source_id": str(row.get("source_id") or ""),
        "connector_id": str(row.get("connector_id") or ""),
        "dataset": dataset,
        "metadata": meta,
    }


def _substantive_fields(record: Mapping[str, Any], dataset: str) -> dict[str, Any]:
    from services.source_ingestion.daily_bars_store import (
        KEYED_VOLATILE_FIELDS,
        KeyedDatasetStore,
        _SUSPENSION_EVENT_FETCH_METADATA_FIELDS,
    )

    sources = KeyedDatasetStore._sources(record)
    nrow = sources[0] or sources[1]
    ignored = KEYED_VOLATILE_FIELDS
    if dataset == "tw_trading_suspension" and nrow.get("record_kind") != "fetch_coverage":
        ignored = ignored | _SUSPENSION_EVENT_FETCH_METADATA_FIELDS
    return {k: v for k, v in nrow.items() if k not in ignored}


def _differing_fields(a: Mapping[str, Any], b: Mapping[str, Any]) -> list[str]:
    keys = sorted(set(a) | set(b))
    return [k for k in keys if a.get(k) != b.get(k)]


def _iter_jsonl_rows(path: Path):
    opener = gzip.open if path.suffix == ".gz" else Path.open
    with opener(path, "rt", encoding="utf-8") as handle:  # type: ignore[operator]
        for line in handle:
            text = line.strip()
            if text:
                yield json.loads(text)


def _scan_run_files(root: Path, dataset: str) -> list[tuple[str, int, str, int, Path]]:
    """Return ``(dir_date, mtime_ns, name, size, path)`` in chronological merge order."""
    base = root / "normalized" / dataset
    if not base.is_dir():
        return []
    entries: list[tuple[str, int, str, int, Path]] = []
    for date_dir in sorted(base.glob("date=*")):
        if not date_dir.is_dir():
            continue
        dir_date = date_dir.name[5:]
        for path in sorted(date_dir.glob("*.jsonl*")):
            if not path.is_file() or path.suffix not in (".jsonl", ".gz"):
                continue
            st = path.stat()
            entries.append((dir_date, st.st_mtime_ns, path.name, st.st_size, path))
    entries.sort(key=lambda item: (item[0], item[1], item[2]))
    return entries


def _part_size(items: Mapping[tuple[str, ...], Mapping[str, Any]], generation: int) -> int:
    """Bytes ``KeyedDatasetStore`` would publish for these items (same lines, same gzip header)."""
    from services.source_ingestion.daily_bars_store import _canonical

    out = io.BytesIO()
    with gzip.GzipFile(filename=f"part-g{generation}.jsonl.gz.tmp", fileobj=out, mode="wb", mtime=0) as gz:
        for key in sorted(items):
            gz.write((_canonical({k: v for k, v in items[key].items() if k != "_hash"}) + "\n").encode("utf-8"))
    return len(out.getvalue())


def _stored_check(
    stored: Mapping[tuple[str, ...], Mapping[str, Any]],
    incoming: Mapping[tuple[str, ...], Mapping[str, Any]],
    problems: list[str],
    *,
    comparable: bool,
) -> dict[str, Any]:
    """Stored records of one date against the run-file records. Not comparable: counts are null."""
    missing = sorted(set(incoming) - set(stored))
    mismatched = sorted(k for k in set(incoming) & set(stored) if incoming[k]["_hash"] != stored[k]["_hash"])
    extra = sorted(set(stored) - set(incoming))
    sources: dict[str, dict[str, int]] = {}

    def count(name: str, record: Mapping[str, Any]) -> None:
        connector = str(record.get("connector_id") or "")
        row = sources.setdefault(connector, dict.fromkeys(("expected", "stored", "missing", "mismatched", "extra"), 0))
        row[name] += 1

    for name, keys, records in (
        ("expected", incoming, incoming), ("stored", stored, stored), ("missing", missing, incoming),
        ("mismatched", mismatched, incoming), ("extra", extra, stored),
    ):
        for key in keys:
            count(name, records[key])
    if not incoming:
        problems = [*problems, "no_expected_rows"]
    if comparable and missing:
        problems = [*problems, "missing_keys"]
    if mismatched:
        problems = [*problems, "content_mismatch"]
    if not comparable:
        for row in sources.values():
            row.update(dict.fromkeys(("stored", "missing", "mismatched", "extra")))
    return {
        "complete": comparable and not problems,
        "reasons": problems,
        "expected_rows": len(incoming),
        "stored_rows": len(stored) if comparable else None,
        "missing_keys": len(missing) if comparable else None,
        "mismatched_keys": len(mismatched) if comparable else None,
        "extra_keys": len(extra) if comparable else None,
        "by_connector": dict(sorted(sources.items())),
        "sample_missing_keys": [list(k) for k in missing[:_MAX_SAMPLE_KEYS]] if comparable else [],
        "sample_mismatched_keys": [list(k) for k in mismatched[:_MAX_SAMPLE_KEYS]],
        "sample_extra_keys": [list(k) for k in extra[:_MAX_SAMPLE_KEYS]],
    }


def _project_partition(
    store: Any,
    part: str,
    incoming: Mapping[tuple[str, ...], Mapping[str, Any]],
    *,
    verify: bool = False,
) -> dict[str, Any]:
    """Read-only check of one date: what is stored now, and what ``--apply`` would publish against the day budget.

    A stored partition that cannot be read raises, except under ``verify`` where it is reported as incomplete.
    """
    from services.source_ingestion.daily_bars_store import _sha

    decl = store.declaration
    manifest = None
    preserved = False
    stored: dict[tuple[str, ...], dict[str, Any]] = {}
    problems: list[str] = []
    unreadable = False
    try:
        manifest = store.read_manifest(part)
        preserved = manifest is not None and manifest.get("key_version") != decl.key_version
        if manifest is None:
            problems.append("no_keyed_partition")
        elif preserved:
            problems.append("key_version_mismatch")
        else:
            stored = store.read_partition(manifest)
            if manifest.get("key_fields") != list(decl.key_fields):
                problems.append("key_fields_mismatch")
            digest = _sha(sorted([list(k), v["_hash"]] for k, v in stored.items()))
            if digest != manifest.get("content_digest") or len(stored) != manifest.get("row_count"):
                problems.append("manifest_mismatch")
    except Exception as exc:  # noqa: BLE001 - a damaged partition is a finding of the check, not its end
        if not verify:
            raise
        manifest, stored, unreadable = None, {}, True
        problems.append(f"stored_unreadable: {type(exc).__name__}: {exc}"[:200])
    check = _stored_check(stored, incoming, problems, comparable=not (preserved or unreadable))
    merged = dict(stored)
    changed = manifest is None
    for key, item in incoming.items():
        old = merged.get(key)
        if old is None or old["_hash"] != item["_hash"]:
            merged[key] = item
            changed = True
    by_connector: dict[str, int] = {}
    for item in incoming.values():
        connector = str(item.get("connector_id") or "")
        by_connector[connector] = by_connector.get(connector, 0) + 1
    if unreadable:
        size = None
    elif preserved:
        size = int(manifest.get("bytes") or 0)
    else:
        size = _part_size(merged, int((manifest or {}).get("generation", 0)) + 1) if changed else int(manifest["bytes"])
    return {
        "date": part,
        "rows_by_connector": dict(sorted(by_connector.items())),
        "normalized_rows": len(incoming),
        "stored_rows": int((manifest or {}).get("row_count", 0)),
        "projected_rows": None if unreadable else int(manifest.get("row_count", 0)) if preserved else len(merged),
        "stored_rows_not_in_run_files": 0 if preserved else len(set(merged) - set(incoming)),
        "projected_bytes": size,
        "day_budget_bytes": decl.day_budget_bytes,
        "over_budget": size is not None and decl.day_budget_bytes is not None and size > decl.day_budget_bytes,
        "preserved_other_key_version": preserved,
        "stored_check": check,
    }


def backfill_dataset(
    root: Path,
    dataset: str,
    *,
    apply: bool = False,
    since: str | None = None,
    verify: bool = False,
) -> dict[str, Any]:
    """Scan existing run files for one dataset, detect disagreements, and dry-run or apply keyed backfill."""
    from services.source_ingestion.daily_bars_store import (
        KEYED_DATASETS,
        KEYED_SCHEMA_VERSION,
        SURVIVORSHIP_AUX_KEYED_DATASETS,
        DailyBudgetError,
        KeyedDatasetStore,
        _canonical,
        _sha,
        _suspension_coverage_record,
        build_keyed_survivorship_summary,
        parse_suspension_endpoint,
        valid_keyed_survivorship_summary,
    )

    decl = KEYED_DATASETS.get(dataset)
    if decl is None:
        raise ValueError(f"dataset {dataset!r} is not declared in KEYED_DATASETS")
    store = KeyedDatasetStore(root, decl)
    started = time.perf_counter()

    chips = dataset in OFFICIAL_CHIP_DATASETS
    since = (since or OFFICIAL_CHIP_SINCE) if chips else None
    files = _scan_run_files(root, dataset)
    if since:
        files = [item for item in files if item[0] >= since]
    run_files_scanned = len(files)
    run_files_bytes = sum(item[3] for item in files)
    rows_read = 0
    rows_skipped_no_key = 0
    skipped_by_dir: dict[str, int] = {}
    dirs_with_rows: set[str] = set()

    # partition -> key -> latest record (chronological order, newer wins)
    by_part: dict[str, dict[tuple[str, ...], dict[str, Any]]] = {}
    # (partition, key) -> {hash: (sample_fields, sample_file_list)}
    seen_hashes: dict[tuple[str, tuple[str, ...]], dict[str, tuple[dict[str, Any], list[str]]]] = {}
    coverage_seen: dict[tuple[str, str, str, str], str] = {}

    for dir_date, _mtime_ns, _name, _size, path in files:
        rel = path.relative_to(root).as_posix()
        for raw_row in _iter_jsonl_rows(path):
            rows_read += 1
            compact = _compact_raw_row(raw_row, dataset, dir_date=dir_date)
            if dataset == "tw_trading_suspension":
                sources = store._sources(compact)
                nrow = sources[0] or {}
                meta = sources[1] if len(sources) > 1 else {}
                venue = str(nrow.get("venue") or meta.get("venue") or "")
                endpoint = str(nrow.get("api_endpoint") or meta.get("api_endpoint") or "")
                parsed = parse_suspension_endpoint(venue, endpoint)
                if parsed is not None:
                    first, last, ep = parsed
                    coverage_seen.setdefault(
                        (venue, first, last, ep),
                        str(compact.get("connector_id") or "collector-tw-trading-suspension"),
                    )
                    if not str(nrow.get("symbol") or "").strip():
                        # Synthetic/legacy coverage-only row with no symbol: preserve via coverage_seen.
                        continue
            keyed = store.key_of(compact)
            if keyed is None:
                rows_skipped_no_key += 1
                skipped_by_dir[dir_date] = skipped_by_dir.get(dir_date, 0) + 1
                continue
            key, partition = keyed
            if since and partition < since:
                continue
            dirs_with_rows.add(dir_date)
            h = store.content_hash(compact)
            by_part.setdefault(partition, {})[key] = {"_hash": h, **compact}
            bucket = seen_hashes.setdefault((partition, key), {})
            if h not in bucket:
                bucket[h] = (_substantive_fields(compact, dataset), [rel])
            elif len(bucket[h][1]) < _MAX_SAMPLE_FILES_PER_KEY and rel not in bucket[h][1]:
                bucket[h][1].append(rel)

    if dataset == "tw_trading_suspension" and coverage_seen:
        for (venue, first, last, endpoint), connector_id in sorted(coverage_seen.items()):
            cov = _suspension_coverage_record(venue, first, last, endpoint, connector_id=connector_id)
            keyed_cov = store.key_of(cov)
            if keyed_cov is not None:
                cov_key, cov_part = keyed_cov
                by_part.setdefault(cov_part, {})[cov_key] = {"_hash": store.content_hash(cov), **cov}

    # Build per-date disagreement report (every date where duplicate copies of a key disagreed).
    disagreements_map: dict[str, list[dict[str, Any]]] = {}
    for (partition, key), variants in sorted(seen_hashes.items()):
        if len(variants) <= 1:
            continue
        items = list(variants.items())
        first_fields = items[0][1][0]
        diff_fields: set[str] = set()
        for _h, (fields, _files) in items[1:]:
            diff_fields.update(_differing_fields(first_fields, fields))
        disagreements_map.setdefault(partition, []).append(
            {
                "key": list(key),
                "distinct_versions": len(items),
                "fields_differing": sorted(diff_fields),
                "sample_files": [f for _h, (_fields, fs) in items for f in fs][: _MAX_SAMPLE_FILES_PER_KEY * 2],
            }
        )
    disagreements = [
        {"date": d, "disagreement_count": len(keys), "keys": keys}
        for d, keys in sorted(disagreements_map.items())
    ]

    keyed_part_bytes = 0
    keyed_manifest_bytes = 0
    keyed_rows = sum(len(v) for v in by_part.values())
    max_day_part_bytes = 0
    max_day_manifest_bytes = 0
    over_budget_partitions: list[dict[str, Any]] = []
    partitions_written = 0
    partitions_unchanged = 0
    verified_partitions = 0
    verification_failures: list[dict[str, Any]] = []
    # Projected before any write, so both modes report the same per-date figures.
    dates = []
    if chips:
        # Also the dates that have no usable run-file row: a stored partition, or a run directory with nothing in it.
        run_dirs = {p.name[5:] for p in (root / "normalized" / dataset).glob("date=*") if p.is_dir()}
        unsampled = set(store.partitions()) | (run_dirs - dirs_with_rows)
        for part in sorted(set(by_part) | {d for d in unsampled if d >= since}):
            # A date --apply does not write must not stop it: report its damaged partition instead of raising.
            day = _project_partition(store, part, by_part.get(part, {}), verify=verify or part not in by_part)
            check = day["stored_check"]
            if skipped_by_dir.get(part):
                check["reasons"].append("rows_without_key")
                check["complete"] = False
            check["rows_without_key"] = skipped_by_dir.get(part, 0)
            check["conflicting_keys"] = len(disagreements_map.get(part, ()))
            dates.append(day)

    if apply and chips:
        # One write per date: a refused date must not stop the dates after it.
        for part in sorted(by_part):
            records = [{k: v for k, v in item.items() if k != "_hash"}
                       for _key, item in sorted(by_part[part].items())]
            try:
                write_out = store.write_records(records, ingest_run_id="backfill-keyed-aux-datasets")
            except DailyBudgetError as exc:
                over_budget_partitions.append(
                    {"partition": exc.partition, "bytes": exc.size, "day_budget_bytes": exc.limit})
                continue
            partitions_written += len(write_out["partitions_written"])
            partitions_unchanged += len(write_out["partitions_unchanged"])
            v = store.verify_partition(part)
            if v.get("verified"):
                verified_partitions += 1
            else:
                verification_failures.append({"partition": part, "verify": v.get("reason")})
            manifest = store.read_manifest(part)
            if manifest is not None:
                pbytes = int(manifest.get("bytes") or 0)
                mbytes = store._manifest_path(part).stat().st_size
                keyed_part_bytes += pbytes
                keyed_manifest_bytes += mbytes
                max_day_part_bytes = max(max_day_part_bytes, pbytes)
                max_day_manifest_bytes = max(max_day_manifest_bytes, mbytes)
    elif apply:
        all_records = [
            {k: v for k, v in item.items() if k != "_hash"}
            for part in sorted(by_part)
            for _key, item in sorted(by_part[part].items())
        ]
        write_out = store.write_records(all_records, ingest_run_id="backfill-keyed-aux-datasets")
        partitions_written = len(write_out["partitions_written"])
        partitions_unchanged = len(write_out["partitions_unchanged"])
        for part in sorted(by_part):
            v = store.verify_partition(part)
            manifest = store.read_manifest(part)
            summary = valid_keyed_survivorship_summary(manifest, base_dir=store.base)
            if v.get("verified") and summary is not None:
                verified_partitions += 1
            else:
                verification_failures.append(
                    {"partition": part, "verify": v.get("reason"), "summary_valid": summary is not None}
                )
            if manifest is not None:
                pbytes = int(manifest.get("bytes") or 0)
                mbytes = store._manifest_path(part).stat().st_size
                keyed_part_bytes += pbytes
                keyed_manifest_bytes += mbytes
                max_day_part_bytes = max(max_day_part_bytes, pbytes)
                max_day_manifest_bytes = max(max_day_manifest_bytes, mbytes)
    else:
        for part in sorted(by_part):
            merged = by_part[part]
            raw_lines = "".join(
                _canonical({k: v for k, v in merged[key].items() if k != "_hash"}) + "\n"
                for key in sorted(merged)
            ).encode("utf-8")
            gz_bytes = gzip.compress(raw_lines, mtime=0)
            pbytes = len(gz_bytes)
            digest = _sha(sorted([list(k), v["_hash"]] for k, v in merged.items()))
            manifest: dict[str, Any] = {
                "schema_version": KEYED_SCHEMA_VERSION,
                "dataset": dataset,
                "key_fields": list(decl.key_fields),
                "partition": part,
                "generation": 1,
                "row_count": len(merged),
                "bytes": pbytes,
                "files": [{"path": f"date={part}/part-g1.jsonl.gz", "rows": len(merged), "bytes": pbytes}],
                "content_digest": digest,
            }
            if dataset in SURVIVORSHIP_AUX_KEYED_DATASETS:
                manifest["survivorship_summary"] = build_keyed_survivorship_summary(
                    dataset, part, manifest, merged.values(),
                )
            mbytes = len(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8"))
            keyed_part_bytes += pbytes
            keyed_manifest_bytes += mbytes
            max_day_part_bytes = max(max_day_part_bytes, pbytes)
            max_day_manifest_bytes = max(max_day_manifest_bytes, mbytes)
            if not chips and decl.day_budget_bytes is not None and pbytes > decl.day_budget_bytes:
                over_budget_partitions.append(
                    {"partition": part, "bytes": pbytes, "day_budget_bytes": decl.day_budget_bytes}
                )

    if chips and not apply:
        over_budget_partitions = [
            {"partition": d["date"], "bytes": d["projected_bytes"], "day_budget_bytes": d["day_budget_bytes"]}
            for d in dates if d["over_budget"]
        ]

    elapsed_seconds = round(time.perf_counter() - started, 4)
    return {
        "dataset": dataset,
        **({"since": since, "dates": dates,
            "stored_complete": bool(dates) and all(d["stored_check"]["complete"] for d in dates)} if chips else {}),
        "run_files_scanned": run_files_scanned,
        "run_files_bytes": run_files_bytes,
        "rows_read": rows_read,
        "rows_skipped_no_key": rows_skipped_no_key,
        "keyed_partitions": len(by_part),
        "keyed_rows": keyed_rows,
        "keyed_part_bytes": keyed_part_bytes,
        "keyed_manifest_bytes": keyed_manifest_bytes,
        "keyed_total_bytes": keyed_part_bytes + keyed_manifest_bytes,
        "max_day_part_bytes": max_day_part_bytes,
        "max_day_manifest_bytes": max_day_manifest_bytes,
        "day_budget_bytes": decl.day_budget_bytes,
        "retention_days": decl.retention_days,
        "over_budget_partitions": over_budget_partitions,
        "partitions_written": partitions_written,
        "partitions_unchanged": partitions_unchanged,
        "verified_partitions": verified_partitions,
        "verification_failures": verification_failures,
        "disagreement_dates": [d["date"] for d in disagreements],
        "disagreement_keys_count": sum(d["disagreement_count"] for d in disagreements),
        "disagreements": disagreements,
        "elapsed_seconds": elapsed_seconds,
    }


def backfill_store(
    root: str | Path,
    *,
    datasets: Sequence[str] = DEFAULT_DATASETS,
    apply: bool = False,
    since: str | None = None,
    verify: bool = False,
) -> dict[str, Any]:
    if verify and (apply or not set(datasets) <= set(OFFICIAL_CHIP_DATASETS)):
        raise ValueError(f"verify is read-only and covers only {', '.join(OFFICIAL_CHIP_DATASETS)}")
    root_path = Path(root).resolve()
    started = time.perf_counter()
    results = {ds: backfill_dataset(root_path, ds, apply=apply, since=since, verify=verify) for ds in datasets}
    elapsed_seconds = round(time.perf_counter() - started, 4)
    totals = {
        "run_files_scanned": sum(r["run_files_scanned"] for r in results.values()),
        "run_files_bytes": sum(r["run_files_bytes"] for r in results.values()),
        "rows_read": sum(r["rows_read"] for r in results.values()),
        "rows_skipped_no_key": sum(r["rows_skipped_no_key"] for r in results.values()),
        "keyed_partitions": sum(r["keyed_partitions"] for r in results.values()),
        "keyed_rows": sum(r["keyed_rows"] for r in results.values()),
        "keyed_part_bytes": sum(r["keyed_part_bytes"] for r in results.values()),
        "keyed_manifest_bytes": sum(r["keyed_manifest_bytes"] for r in results.values()),
        "keyed_total_bytes": sum(r["keyed_total_bytes"] for r in results.values()),
        "disagreement_dates_count": sum(len(r["disagreement_dates"]) for r in results.values()),
        "disagreement_keys_count": sum(r["disagreement_keys_count"] for r in results.values()),
        "over_budget_partitions_count": sum(len(r["over_budget_partitions"]) for r in results.values()),
        "verification_failures_count": sum(len(r["verification_failures"]) for r in results.values()),
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "apply" if apply else "dry_run",
        "root": str(root_path),
        "elapsed_seconds": elapsed_seconds,
        "totals": totals,
        "datasets": results,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", type=Path, help="Market data store root (contains normalized/ and keyed/)")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write keyed partitions and per-date summaries (default is dry-run; hosted apply needs operator approval)",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Read-only: exit 1 unless every date of the flow and margin datasets is stored completely",
    )
    parser.add_argument(
        "--datasets",
        nargs="+",
        default=list(DEFAULT_DATASETS),
        choices=[*DEFAULT_DATASETS, *OFFICIAL_CHIP_DATASETS],
        help="Datasets to process (default: the three auxiliary datasets)",
    )
    parser.add_argument(
        "--since",
        help=f"First date of the flow and margin datasets (default {OFFICIAL_CHIP_SINCE}; ignored by the others)",
    )
    parser.add_argument("--output", type=Path, help="Optional JSON report output path")
    args = parser.parse_args(argv)
    if args.verify and (args.apply or not set(args.datasets) <= set(OFFICIAL_CHIP_DATASETS)):
        parser.error(f"--verify excludes --apply and needs --datasets {' '.join(OFFICIAL_CHIP_DATASETS)}")
    report = backfill_store(args.root, datasets=tuple(args.datasets), apply=bool(args.apply), since=args.since,
                            verify=args.verify)
    text = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    ok = (
        report["totals"]["over_budget_partitions_count"] == 0
        and report["totals"]["verification_failures_count"] == 0
        and (not args.verify or all(r["stored_complete"] for r in report["datasets"].values()))
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
