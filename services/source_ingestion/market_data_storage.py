"""JSONL-backed dev storage refs for market-data ingestion outputs."""

from __future__ import annotations

import contextlib
import json
import gzip
import hashlib
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from .connectors.base import SourceConnector, SourceRecord

logger = logging.getLogger(__name__)
TAIPEI_TZ = timezone(timedelta(hours=8))
# ``keyed_receipts`` is persisted inside the run receipt line (at most 16 KiB). Entries are added only while the
# compacted storage_refs stays under this size (the rest of the line is left for evidence_refs and run fields),
# and never more than KEYED_RECEIPTS_MAX; the others are counted by status only, when the counts themselves fit.
KEYED_RECEIPTS_MAX = 16
KEYED_STORAGE_REFS_MAX_BYTES = 12 * 1024
_KEYED_PROVEN = ("written", "unchanged")


# SOURCE-MARKET-STORE-BACKFILL-AND-CLEANUP-20261118-R2: two named settings, both default to today's behaviour.
DAILY_PRICE_READER_ENV = "PANTHEON_DAILY_PRICE_READER"  # run_files (default, old read) | daily_bars
TW_PRICE_DAILY_RUN_FILES_ENV = "PANTHEON_TW_PRICE_DAILY_RUN_FILES"  # on (default) | off


def daily_price_reader_mode(env: Mapping[str, str] | None = None) -> str:
    """Which store the daily price readers use. An unknown value fails closed (no silent fallback)."""
    import os

    raw = str((env if env is not None else os.environ).get(DAILY_PRICE_READER_ENV, "") or "").strip().lower()
    if raw in ("", "run_files"):
        return "run_files"
    if raw == "daily_bars":
        return "daily_bars"
    raise ValueError(f"{DAILY_PRICE_READER_ENV}={raw!r} is not one of run_files, daily_bars")


def tw_price_daily_run_files_enabled(env: Mapping[str, str] | None = None) -> bool:
    """False stops the raw and normalized run files of tw_price_daily; other datasets are untouched."""
    import os

    raw = str((env if env is not None else os.environ).get(TW_PRICE_DAILY_RUN_FILES_ENV, "") or "").strip().lower()
    if raw in ("", "on", "1", "true"):
        return True
    if raw in ("off", "0", "false"):
        return False
    raise ValueError(f"{TW_PRICE_DAILY_RUN_FILES_ENV}={raw!r} is not one of on, off")


# SOURCE-DATASETS-KEYED-WRITE-20261119: three named settings, defaults keep today's reads working.
KEYED_DATASETS_WRITE_ENV = "PANTHEON_KEYED_DATASETS_WRITE"  # dual (default) | keyed_only | run_files
KEYED_DATASET_READER_ENV = "PANTHEON_KEYED_DATASET_READER"  # run_files (default, old read) | keyed
FEATURE_FILES_ENV = "PANTHEON_FEATURE_FILES"  # off (default: derived on read, not stored) | on (old write)

# SOURCE-TW-CORPORATE-ACTION-REFERENCE-PRICES-20261202 (B2): bounded raw/normalized
# run-file cache and write-time cleanup for the official Taiwan corporate-action
# datasets only; other datasets and the revision SQLite index are untouched.
CORPORATE_ACTION_RUN_FILE_DATASETS = frozenset({"tw_corporate_action", "tw_corporate_action_capture"})
CORPORATE_ACTION_RUN_FILES_MAX_BYTES = 128 * 1024 * 1024
CORPORATE_ACTION_RUN_FILES_MAX_FILES = 4096
CORPORATE_ACTION_RUN_FILES_RETENTION_DAYS = 90

# SOURCE-SURVIVORSHIP-AUX-DATASETS-KEYED-20261204: these three auxiliary survivorship datasets
# write keyed-only into KEYED_DATASETS (6A) with write-time per-date summaries and stop creating
# new whole-history raw/normalized run-file copies; all other datasets keep global defaults.
SURVIVORSHIP_AUX_KEYED_DATASETS = frozenset({
    "tw_trading_suspension",
    "tw_trading_holidays",
    "tw_market_status_capture",
})


def _env_choice(name: str, allowed: Sequence[str], default: str, env: Mapping[str, str] | None) -> str:
    import os

    raw = str((env if env is not None else os.environ).get(name, "") or "").strip().lower()
    if raw == "":
        return default
    if raw in allowed:
        return raw
    raise ValueError(f"{name}={raw!r} is not one of {', '.join(allowed)}")


def keyed_datasets_write_mode(env: Mapping[str, str] | None = None) -> str:
    """dual: run files and keyed store; keyed_only: keyed store only for declared datasets; run_files: old only."""
    return _env_choice(KEYED_DATASETS_WRITE_ENV, ("dual", "keyed_only", "run_files"), "dual", env)


def keyed_dataset_reader_mode(env: Mapping[str, str] | None = None) -> str:
    return _env_choice(KEYED_DATASET_READER_ENV, ("run_files", "keyed"), "run_files", env)


def feature_files_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Derived feature files stay written (dual-write step of the rollout) until the named setting is
    ``off``; training-session authority still reads ``feature_refs``, so the stop is an explicit rollout step."""
    return _env_choice(FEATURE_FILES_ENV, ("on", "off"), "on", env) == "on"


def normalized_dataset_base(root: str | Path, dataset: str, *, env: Mapping[str, str] | None = None) -> Path:
    """Directory a reader scans for ``date=*/<file>.jsonl[.gz]`` of a dataset. Declared 6A datasets
    resolve to the keyed store when ``PANTHEON_KEYED_DATASET_READER=keyed``; everything else (and the
    default) is the run-file tree, except breadth, whose history exists only in keyed."""
    from .daily_bars_store import KEYED_DATASETS, keyed_dataset_dir

    if dataset == "tw_market_breadth_daily" or (keyed_dataset_reader_mode(env) == "keyed" and dataset in KEYED_DATASETS):
        return keyed_dataset_dir(root, dataset)
    return Path(root) / "normalized" / dataset


def _run_observed_at(result: Any) -> str:
    """Observation time of a run = its recorded finish time (stable across replays), else now."""
    try:
        finished = result.run.to_dict().get("finished_at")
    except Exception:  # noqa: BLE001 - observation time is metadata only
        finished = None
    return str(finished) if finished else utc_now_iso()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _slug(value: Any, default: str = "unknown") -> str:
    text = re.sub(r"[^A-Za-z0-9_.=-]+", "-", str(value or "").strip().lower()).strip("-")
    return text or default


def _date_for_record(record: SourceRecord) -> str:
    metadata = dict(record.metadata)
    for key in ("trade_date", "as_of_date", "date", "event_time", "available_time"):
        value = metadata.get(key)
        if value not in (None, ""):
            return str(value)[:10]
    return utc_now_iso()[:10]


def _dataset_for_record(record: SourceRecord, connector: SourceConnector) -> str:
    metadata = dict(record.metadata)
    for key in ("normalized_dataset", "dataset", "source_dataset", "dataset_code"):
        value = metadata.get(key)
        if value not in (None, "", [], {}):
            return str(value)
    for key in ("normalized_target", "dataset"):
        value = connector.metadata.get(key)
        if value not in (None, "", [], {}):
            return str(value)
    return record.source_type.value


def _schema_hash(records: Sequence[SourceRecord], connector: SourceConnector) -> str | None:
    for record in records:
        value = record.metadata.get("schema_hash")
        if value not in (None, "", [], {}):
            return str(value)
    value = connector.metadata.get("schema_hash")
    return str(value) if value not in (None, "", [], {}) else None


def _feature_targets(records: Sequence[SourceRecord], connector: SourceConnector) -> list[str]:
    targets: list[str] = []
    meta = connector.metadata or {}
    for value in meta.get("feature_targets") or ():
        text = str(value).strip()
        if text and text not in targets:
            targets.append(text)
    for value in meta.get("storage_targets") or ():
        text = str(value).strip()
        if text.startswith("features/"):
            feat = text.split("features/", 1)[1].strip()
            if feat and feat not in targets:
                targets.append(feat)
    if not targets:
        try:
            from .connector_definitions import get_connector_definition

            defn = get_connector_definition(connector.connector_id)
            if defn is not None and defn.metadata:
                for value in defn.metadata.get("feature_targets") or ():
                    text = str(value).strip()
                    if text and text not in targets:
                        targets.append(text)
                for value in defn.metadata.get("storage_targets") or ():
                    text = str(value).strip()
                    if text.startswith("features/"):
                        feat = text.split("features/", 1)[1].strip()
                        if feat and feat not in targets:
                            targets.append(feat)
        except Exception:
            pass
    for record in records:
        metadata = dict(record.metadata)
        for key in ("feature_targets", "feature_datasets"):
            raw = metadata.get(key)
            if isinstance(raw, str):
                raw = [raw]
            for value in raw or ():
                text = str(value).strip()
                if text and text not in targets:
                    targets.append(text)
        target = metadata.get("feature_dataset")
        if target not in (None, "", [], {}):
            text = str(target).strip()
            if text and text not in targets:
                targets.append(text)
    return targets


def _encode_jsonl_bytes(rows: Sequence[Mapping[str, Any]], *, compression: str = "none") -> bytes:
    payload = "".join(
        json.dumps(dict(row), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        for row in rows
    ).encode("utf-8")
    if compression == "gzip":
        return gzip.compress(payload)
    return payload


def _append_jsonl(path: Path, rows: Sequence[Mapping[str, Any]], *, compression: str = "none") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    opener = gzip.open if compression == "gzip" or path.suffix == ".gz" else Path.open
    mode = "at" if opener is gzip.open else "a"
    with opener(path, mode, encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(dict(row), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")


def _merge_policy(target: dict[str, Any], value: Any) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if item not in (None, "", [], {}):
                target[str(key)] = item


def _raw_storage_policy(
    records: Sequence[SourceRecord],
    connector: SourceConnector,
    dataset: str,
) -> dict[str, Any]:
    policy: dict[str, Any] = {}
    _merge_policy(policy, connector.metadata.get("raw_storage_policy"))
    storage_meta = connector.metadata.get("storage")
    if isinstance(storage_meta, Mapping):
        _merge_policy(policy, storage_meta.get("raw_storage_policy"))
    dataset_overrides = policy.pop("dataset_overrides", None)
    if isinstance(dataset_overrides, Mapping):
        _merge_policy(policy, dataset_overrides.get(dataset))
    for record in records:
        _merge_policy(policy, record.metadata.get("raw_storage_policy"))
        record_overrides = record.metadata.get("raw_storage_policy_by_dataset")
        if isinstance(record_overrides, Mapping):
            _merge_policy(policy, record_overrides.get(dataset))
    compression = str(policy.get("compression") or "none").strip().lower()
    if compression not in {"none", "gzip"}:
        compression = "none"
    policy["compression"] = compression
    if policy.get("retention_days") not in (None, "", [], {}):
        policy["retention_days"] = int(policy["retention_days"])
    return policy


def _record_symbol(record: SourceRecord) -> str | None:
    meta = record.metadata if isinstance(record.metadata, Mapping) else {}
    nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
    sym = nrow.get("symbol_canonical") or nrow.get("symbol") or meta.get("symbol_canonical") or meta.get("symbol")
    sym = str(sym or "").strip()
    return sym or None


@dataclass(frozen=True)
class MarketDataStorageManifest:
    ingest_run_id: str
    raw_refs: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    normalized_refs: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    feature_refs: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    created_at: str = field(default_factory=utc_now_iso)
    schema_version: str = "market_data_storage_manifest.v1"
    skipped_not_listed_count: int = 0
    skipped_index_rows: int | None = None
    breadth_keyed_base: str | None = None
    unchanged_company_profile_venues: tuple[str, ...] = ()
    skipped_unchanged_fundamentals_count: int = 0
    # Keyed partitions of this run refused by their section 6A day budget (dual mode: the run files were written).
    keyed_rejections: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    # What the keyed writer answered for this run, per dataset and partition (see ``_write_keyed``). Only
    # ``written`` and ``unchanged`` entries prove that rows are stored; no entry proves nothing.
    keyed_receipts: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def _keyed_receipts_dict(self, other_refs: Mapping[str, Any]) -> dict[str, Any]:
        """``keyed_receipts`` bounded by the serialized size the other storage refs leave in the receipt line."""
        if not self.keyed_receipts:
            return {}
        from .scheduler import compact_receipt_storage_refs

        def size(value: Mapping[str, Any]) -> int:  # as the journal writes it: ASCII escaped, no spaces
            return len(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str))

        # Failures first, then the newest partitions, so the bound never hides a failure behind successes.
        ordered = sorted(self.keyed_receipts, key=lambda r: str(r.get("partition") or ""), reverse=True)
        ordered.sort(key=lambda r: r["status"] in _KEYED_PROVEN)

        def fields(kept: int) -> dict[str, Any]:
            omitted: dict[str, int] = {}
            for entry in ordered[kept:]:
                omitted[entry["status"]] = omitted.get(entry["status"], 0) + 1
            out: dict[str, Any] = {"keyed_receipts": [dict(r) for r in ordered[:kept]]} if kept else {}
            if omitted:
                out["keyed_receipts_omitted"] = omitted
            return out

        room = KEYED_STORAGE_REFS_MAX_BYTES - size(compact_receipt_storage_refs(other_refs)[0])
        kept = min(len(ordered), KEYED_RECEIPTS_MAX)
        while kept and size(fields(kept)) > room:
            kept -= 1
        out = fields(kept)
        return out if size(out) <= room else {}  # not even the counts fit: add nothing, so nothing is proven

    def to_dict(self) -> dict[str, Any]:
        unchanged = {"unchanged_company_profile_venues": list(self.unchanged_company_profile_venues)} \
            if self.unchanged_company_profile_venues else {}
        skipped_fund = {"skipped_unchanged_fundamentals_count": self.skipped_unchanged_fundamentals_count} \
            if self.skipped_unchanged_fundamentals_count else {}
        refused = {"keyed_rejections": [dict(r) for r in self.keyed_rejections]} if self.keyed_rejections else {}
        out = {
            **({"breadth_keyed_base": self.breadth_keyed_base} if self.breadth_keyed_base else {}),
            **refused,  # top level: a receipt compacts the ref lists and replaces no other key
            "schema_version": self.schema_version,
            "ingest_run_id": self.ingest_run_id,
            "created_at": self.created_at,
            "raw_refs": [dict(ref) for ref in self.raw_refs],
            "normalized_refs": [dict(ref) for ref in self.normalized_refs],
            "feature_refs": [dict(ref) for ref in self.feature_refs],
            "summary": {
                "raw_ref_count": len(self.raw_refs),
                "normalized_ref_count": len(self.normalized_refs),
                "feature_ref_count": len(self.feature_refs),
                "normalized_row_count": sum(int(ref.get("row_count") or 0) for ref in self.normalized_refs),
                "skipped_not_listed_count": self.skipped_not_listed_count,
                **({"skipped_index_rows": self.skipped_index_rows} if self.skipped_index_rows is not None else {}),
                **unchanged,
                **skipped_fund,
            },
        }
        return {**out, **self._keyed_receipts_dict(out)}


def _compact_keyed_record(record: SourceRecord, dataset: str) -> dict[str, Any]:
    """Record shape of the keyed store = the normalized run-file shape, minus what the run-file tree
    already holds per run: ``content_ref`` (a per-run raw pointer) and metadata entries that repeat
    the same value inside ``normalized_row``. Readers read ``metadata.normalized_row`` and fall back to
    the row for ``available_time`` / ``ingest_time``, so values are unchanged.

    ``taifex_ssf_contracts`` also drops two copies of ``normalized_row`` when they are exactly restorable from it:
    ``body`` = ``json.dumps(normalized_row, ensure_ascii=False, sort_keys=True)`` and ``raw_row`` =
    ``{"margin": normalized_row["raw_margin_row"], "market": normalized_row["raw_market_row"]}``."""
    meta = dict(record.metadata)
    nrow = meta.get("normalized_row")
    if isinstance(nrow, Mapping):
        meta = {k: v for k, v in meta.items() if k == "normalized_row" or k not in nrow or nrow[k] != v}
        if dataset == "taifex_ssf_contracts":
            if meta.get("body") == json.dumps(dict(nrow), ensure_ascii=False, sort_keys=True):
                del meta["body"]
            raw = {"margin": nrow.get("raw_margin_row") or {}, "market": nrow.get("raw_market_row") or {}}
            # Compared as JSON text: Python == also equates true, 1 and 1.0, which would not read back the same.
            if "raw_row" in meta and json.dumps(meta["raw_row"], sort_keys=True) == json.dumps(raw, sort_keys=True):
                del meta["raw_row"]
    return {"source_id": record.source_id, "connector_id": record.connector_id, "dataset": dataset, "metadata": meta}


def _add_keyed_receipt(receipts: dict[tuple[Any, ...], dict[str, Any]], entry: Mapping[str, Any],
                       keys: set[tuple[str, ...]] | None = None) -> None:
    """One entry per dataset, outcome and actual partition of a run. A run can write one partition in several calls
    (batches are per record date, the partition comes from the store key): the latest ref replaces the older
    generation and the successful keys are united."""
    proven = entry["status"] in _KEYED_PROVEN
    slot = (entry["dataset"], "proven" if proven else entry["status"], entry["partition"], entry.get("run_date"),
            entry.get("error_type"))
    old = receipts.get(slot)
    merged = dict(entry)
    if proven:
        merged["_keys"] = set(keys or ()) | (old["_keys"] if old else set())
        merged["run_key_count"] = len(merged["_keys"])
        if old and old["status"] == "written":
            merged["status"] = "written"
    elif old and "record_count" in merged:
        merged["record_count"] += old["record_count"]
    receipts[slot] = merged


INDUSTRY_CLASSIFICATION_DATASET = "tw_industry_classification"

FUNDAMENTAL_DEDUP_DATASETS = frozenset({"tw_monthly_revenue", "tw_financial_statement"})
_FUNDAMENTAL_VOLATILE_FIELDS = frozenset({
    "ingest_time",
    "ingest_run_id",
    "fetched_at",
    "observed_at",
    "created_at",
    "raw_ref",
    "content_ref",
    "refresh_coverage",
    "ingest_job",
    "as_of_date",
    "body",
})


def _canonical_fundamental_symbol(row: Mapping[str, Any], meta: Mapping[str, Any]) -> str | None:
    raw = row.get("symbol_canonical") or meta.get("symbol_canonical") or row.get("symbol") or meta.get("symbol")
    text = str(raw or "").strip().upper()
    if not text:
        return None
    if "." in text:
        code, _, suffix = text.rpartition(".")
        if suffix in {"TW", "TWSE"}:
            return f"{code}.TWSE"
        if suffix in {"TWO", "TPEX"}:
            return f"{code}.TPEX"
        return text
    venue = str(row.get("venue") or meta.get("venue") or "").strip().upper()
    if venue in {"TWSE", "TW"}:
        return f"{text}.TWSE"
    if venue in {"TPEX", "TWO"}:
        return f"{text}.TPEX"
    return text


def _canonical_fundamental_available_time(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) == 10 and "T" not in text and "t" not in text and " " not in text:
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError:
            return None
    if text[-1] in "zZ":
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    utc = dt.astimezone(timezone.utc)
    if utc.microsecond:
        return utc.isoformat().replace("+00:00", "Z")
    return utc.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_ingest_stamp(row: Mapping[str, Any], meta: Mapping[str, Any]) -> datetime:
    raw = row.get("ingest_time") or meta.get("ingest_time")
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text[-1] in "zZ":
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is not None and dt.utcoffset() is not None:
                return dt.astimezone(timezone.utc)
        except ValueError:
            pass
    return datetime.min.replace(tzinfo=timezone.utc)


def _fundamental_key_and_hash(
    dataset_slug: str,
    meta: Mapping[str, Any],
) -> tuple[tuple[str, str, str, str], str] | None:
    row = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else meta
    sym = _canonical_fundamental_symbol(row, meta)
    event = str(row.get("event_time") or row.get("date") or meta.get("event_time") or meta.get("date") or "").strip()[:10]
    avail = _canonical_fundamental_available_time(row.get("available_time") or meta.get("available_time"))
    if not sym or len(event) != 10 or not avail:
        return None
    cleaned = {k: v for k, v in row.items() if k not in _FUNDAMENTAL_VOLATILE_FIELDS}
    cleaned["symbol_canonical"] = sym
    cleaned["event_time"] = event
    cleaned["available_time"] = avail
    for field_name in ("value_revision", "source_dataset"):
        val = row.get(field_name) or meta.get(field_name)
        if val not in (None, ""):
            cleaned[field_name] = val
    content_hash = hashlib.sha256(
        json.dumps(cleaned, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return (dataset_slug, sym, event, avail), content_hash


def _industry_row(record: SourceRecord) -> Mapping[str, Any]:
    row = record.metadata.get("normalized_row") if isinstance(record.metadata, Mapping) else None
    return row if isinstance(row, Mapping) else dict(record.metadata)


def _industry_codes(rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """{symbol: industry_code_raw}. The report date and the observation times are not content."""
    codes: dict[str, str] = {}
    for row in rows:
        symbol = str(row.get("symbol") or "").strip()
        code = str(row.get("industry_code_raw") if row.get("industry_code_raw") not in (None, "") else row.get("industry_code") or "").strip()
        if symbol and code:
            codes[symbol] = code
    return codes


INDUSTRY_RETAINED_LISTS_PER_VENUE = 60
# A new official list holding fewer than this share of the venue's stored latest list is an incomplete response.
INDUSTRY_MIN_LIST_SHARE = 0.98
INDUSTRY_LIST_REFUSED_CODE = "industry_classification_list_incomplete"


class IndustryClassificationListRefused(ValueError):
    """An empty or short official list for a venue; the previous stored list stays the latest."""

    typed_code = INDUSTRY_LIST_REFUSED_CODE

    def __init__(self, venue: str, received: int, stored: int | None, reason: str) -> None:
        self.venue, self.received, self.stored, self.reason = venue, received, stored, reason
        super().__init__(
            f"{venue} industry classification refused ({reason}): received {received} companies, "
            f"stored latest list has {stored}; nothing stored"
        )

    @property
    def typed_detail(self) -> dict[str, Any]:
        return {"venue": self.venue, "received": self.received, "stored": self.stored, "reason": self.reason}


def _industry_venue_files(
    root: str | Path, venue: str, as_of: date | None = None, unreadable: list[Path] | None = None,
) -> Iterator[tuple[Path, dict[str, str]]]:
    """Stored run files of ``venue``, newest observation first within each UTC partition: (path, {symbol: code}).

    ``as_of`` keeps lists observed (``observed_at``, Taipei date) on or before that day. The partition name is the
    UTC date, which is never later than the Taipei date, so a later partition is skipped without opening it.
    """
    base = Path(root) / "normalized" / INDUSTRY_CLASSIFICATION_DATASET
    if not base.is_dir():
        return
    for partition in sorted((p for p in base.iterdir() if p.is_dir() and p.name.startswith("date=")), reverse=True):
        if as_of is not None and partition.name > f"date={as_of.isoformat()}":
            continue
        candidates = []
        for path in partition.glob("*.jsonl"):
            rows: list[Mapping[str, Any]] = []
            try:
                with path.open(encoding="utf-8") as handle:
                    for line in handle:
                        if not line.strip():
                            continue
                        meta = (json.loads(line) or {}).get("metadata") or {}
                        row = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else meta
                        if str(row.get("venue") or meta.get("venue") or "").upper() == venue.upper():
                            rows.append(row)
                if not rows:
                    continue
                observed = max(
                    (datetime.fromisoformat(str(row["observed_at"]).replace("Z", "+00:00"))
                     for row in rows if row.get("observed_at")), default=None,
                )
                if observed is not None and observed.tzinfo is None:
                    observed = observed.replace(tzinfo=timezone.utc)
                if as_of is not None and (observed is None or observed.astimezone(TAIPEI_TZ).date() > as_of):
                    continue
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                logger.warning("unreadable industry classification file %s: %s", path, type(exc).__name__)
                if unreadable is not None:
                    unreadable.append(path)
                continue
            candidates.append((observed or datetime.min.replace(tzinfo=timezone.utc), path, _industry_codes(rows)))
        for _, path, codes in sorted(candidates, reverse=True):
            yield path, codes


def latest_stored_industry_codes(
    root: str | Path, venue: str, *, as_of: date | None = None, unreadable: list[Path] | None = None,
) -> dict[str, str] | None:
    """Complete list of ``venue`` from its newest stored run file (observed by ``as_of``), or None when there is none.

    Files that could not be read on the way are logged and appended to ``unreadable``.
    """
    return next((codes for _path, codes in _industry_venue_files(root, venue, as_of, unreadable)), None)


def prune_industry_history(root: str | Path, venue: str, keep: int = INDUSTRY_RETAINED_LISTS_PER_VENUE) -> int:
    """Keep the newest ``keep`` stored lists of a venue; delete older normalized and raw run files (the cap)."""
    removed = 0
    for path, _codes in list(_industry_venue_files(root, venue))[max(1, int(keep)):]:
        run = path.stem
        raw_dir = Path(root) / "raw"
        targets = [path, *raw_dir.glob(f"*/{INDUSTRY_CLASSIFICATION_DATASET}/{path.parent.name}/{run}.*")]
        for target in targets:
            try:
                target.unlink()
                removed += 1
                if not any(target.parent.iterdir()):
                    target.parent.rmdir()
            except OSError:
                continue
    return removed


class MarketDataStorageWriter:
    """Writes bounded JSONL dev artifacts and returns storage refs."""

    def __init__(
        self,
        root: str | Path,
        *,
        daily_bars_store: Any | None = None,
        listing_filter: Any | None = None,
        listing_provider: Any | None = None,
    ) -> None:
        from .daily_bars_store import DailyBarsStore

        # SOURCE-WARRANT-LISTING-EXPIRY: defence in depth. A tw_price_daily record whose symbol is in
        # no current exchange listing (expired warrant, unknown code) is not stored. None = off.
        self.listing_filter = listing_filter
        # SOURCE-HOSTED-LISTING-STATE-AND-PIN-SOURCE-20261118: ``HostedListing`` (security_listing). Builds one
        # filter per run from the dated hosted state; mode shadow counts only, enforce skips, off reads nothing.
        self.listing_provider = listing_provider

        self.root = Path(root)
        # Dual write (SD_MARKET_DATA_ONE_WRITE_PER_DAY T1): nothing reads it yet except tests.
        self.daily_bars_store = daily_bars_store if daily_bars_store is not None else DailyBarsStore(self.root)
        self._completion_guard = threading.Lock()
        self._fundamentals_lock = threading.Lock()
        self._completion_running = False
        self._completion_last = -1e9
        self.last_daily_bars_completion: dict[str, Any] | None = None
        self.keyed_errors: dict[str, str] = {}
        self.keyed_counters: dict[str, int] = {"partitions_written": 0, "partitions_unchanged": 0, "rejected_no_key": 0}
        self.corporate_action_run_file_cleanup: dict[str, int] | None = None

    def _refuse_incomplete_company_profiles(self, records: list[SourceRecord], connector: SourceConnector) -> None:
        """Raise before any write when a venue's official list is empty or below 98 percent of its stored latest list."""
        by_venue: dict[str, list[Mapping[str, Any]]] = {}
        for record in records:
            if _slug(_dataset_for_record(record, connector)) == INDUSTRY_CLASSIFICATION_DATASET:
                row = _industry_row(record)
                by_venue.setdefault(str(row.get("venue") or "").upper(), []).append(row)
        from .chip_publication_schedule import is_company_profile_connector
        if is_company_profile_connector(connector.connector_id):
            from .connector_definitions import TW_CHIP_REFRESH_PROFILES
            for venue in TW_CHIP_REFRESH_PROFILES[connector.connector_id]["venues"]:
                by_venue.setdefault(str(venue).upper(), [])
        for venue, rows in sorted(by_venue.items()):
            if not venue:
                continue
            received = len(_industry_codes(rows))
            stored = latest_stored_industry_codes(self.root, venue)
            if received == 0:
                raise IndustryClassificationListRefused(venue, 0, len(stored) if stored is not None else None, "empty")
            if stored and received < INDUSTRY_MIN_LIST_SHARE * len(stored):
                raise IndustryClassificationListRefused(venue, received, len(stored), "short")

    def _drop_unchanged_company_profiles(
        self, records: list[SourceRecord], connector: SourceConnector,
    ) -> tuple[list[SourceRecord], tuple[str, ...]]:
        """An identical official classification of a venue writes no new data file.

        Changed venue: the complete list of that venue is stored (every record of the run), under the new
        observation time, never only the changed companies. The point-in-time reader keeps answering the old
        code for any time before that observation.
        """
        by_venue: dict[str, list[SourceRecord]] = {}
        for record in records:
            if _slug(_dataset_for_record(record, connector)) == INDUSTRY_CLASSIFICATION_DATASET:
                by_venue.setdefault(str(_industry_row(record).get("venue") or "").upper(), []).append(record)
        if not by_venue:
            return records, ()
        dropped: set[int] = set()
        unchanged: list[str] = []
        for venue, venue_records in sorted(by_venue.items()):
            stored = latest_stored_industry_codes(self.root, venue) if venue else None
            if stored is not None and stored == _industry_codes([_industry_row(r) for r in venue_records]):
                dropped.update(id(r) for r in venue_records)
                unchanged.append(venue)
        return [r for r in records if id(r) not in dropped], tuple(unchanged)

    def _latest_stored_fundamental_hashes(
        self,
        dataset_slug: str,
        symbols: set[str],
    ) -> dict[tuple[str, str, str, str], tuple[datetime, str]]:
        """Map (dataset, canonical_symbol, event_date, canonical_available_time) -> (ingest_stamp, content_hash).

        Scans existing normalized run files in sorted path order so the tie-breaking rule matches
        ``candidate_pool_market_feed._read_observations`` (latest ingest_time wins; first sorted
        file wins an exact tie).
        """
        base = self.root / "normalized" / dataset_slug
        if not symbols or not base.is_dir():
            return {}
        latest: dict[tuple[str, str, str, str], tuple[datetime, str]] = {}
        for path in sorted(base.glob("date=*/*.jsonl*")):
            try:
                for row in _iter_normalized_rows(path):
                    meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
                    row_obj = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else meta
                    sym = _canonical_fundamental_symbol(row_obj, meta)
                    if sym is None or sym not in symbols:
                        continue
                    parsed = _fundamental_key_and_hash(dataset_slug, meta)
                    if parsed is None:
                        continue
                    key, content_hash = parsed
                    stamp = _parse_ingest_stamp(row_obj, meta)
                    held = latest.get(key)
                    if held is None or stamp > held[0]:
                        latest[key] = (stamp, content_hash)
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("unreadable fundamental run file %s: %s", path, type(exc).__name__)
                continue
        return latest

    def _drop_unchanged_fundamentals(
        self,
        records: list[SourceRecord],
        connector: SourceConnector,
    ) -> tuple[list[SourceRecord], int]:
        """Drop identical fundamental rows already stored under the same (dataset, symbol, event_time, available_time).

        Content changes at the same or a distinct ``available_time`` are always kept so version
        and restatement history remain intact.
        """
        symbols_by_dataset: dict[str, set[str]] = {}
        for record in records:
            dataset_slug = _slug(_dataset_for_record(record, connector))
            if dataset_slug not in FUNDAMENTAL_DEDUP_DATASETS:
                continue
            row_obj = record.metadata.get("normalized_row") if isinstance(record.metadata.get("normalized_row"), Mapping) else record.metadata
            sym = _canonical_fundamental_symbol(row_obj, record.metadata)
            if sym is not None:
                symbols_by_dataset.setdefault(dataset_slug, set()).add(sym)
        if not symbols_by_dataset:
            return records, 0
        latest_by_dataset = {
            dataset_slug: self._latest_stored_fundamental_hashes(dataset_slug, syms)
            for dataset_slug, syms in symbols_by_dataset.items()
        }
        kept: list[SourceRecord] = []
        skipped = 0
        for record in records:
            dataset_slug = _slug(_dataset_for_record(record, connector))
            if dataset_slug not in FUNDAMENTAL_DEDUP_DATASETS:
                kept.append(record)
                continue
            parsed = _fundamental_key_and_hash(dataset_slug, record.metadata)
            if parsed is None:
                kept.append(record)
                continue
            key, content_hash = parsed
            latest = latest_by_dataset.setdefault(dataset_slug, {})
            row_obj = record.metadata.get("normalized_row") if isinstance(record.metadata.get("normalized_row"), Mapping) else record.metadata
            stamp = _parse_ingest_stamp(row_obj, record.metadata)
            held = latest.get(key)
            if held is not None and held[1] == content_hash:
                skipped += 1
                continue
            kept.append(record)
            latest[key] = (max(stamp, held[0]) if held is not None else stamp, content_hash)
        return kept, skipped

    def _corporate_action_run_file_entries(self, *, source: str) -> tuple[list[tuple[int, int, Path]], bool]:
        """List existing corporate-action raw/normalized JSONL run files only (never SQLite or bundles)."""
        entries: list[tuple[int, int, Path]] = []
        any_unreadable = False
        bases = [
            *(self.root / "raw" / source / ds for ds in sorted(CORPORATE_ACTION_RUN_FILE_DATASETS)),
            *(self.root / "normalized" / ds for ds in sorted(CORPORATE_ACTION_RUN_FILE_DATASETS)),
        ]
        for base in bases:
            try:
                with os.scandir(base) as it:
                    date_entries = sorted(it, key=lambda entry: entry.name)
            except FileNotFoundError:
                continue
            except OSError:
                any_unreadable = True
                continue
            for date_entry in date_entries:
                if not date_entry.name.startswith("date="):
                    continue
                try:
                    is_date_dir = date_entry.is_dir(follow_symlinks=True)
                except OSError:
                    any_unreadable = True
                    continue
                if not is_date_dir:
                    continue
                date_dir = Path(date_entry.path)
                try:
                    with os.scandir(date_dir) as file_it:
                        file_entries = sorted(file_it, key=lambda entry: entry.name)
                except OSError:
                    any_unreadable = True
                    continue
                for file_entry in file_entries:
                    if not (file_entry.name.endswith(".jsonl") or file_entry.name.endswith(".jsonl.gz")):
                        continue
                    try:
                        if not file_entry.is_file(follow_symlinks=True):
                            continue
                        st = file_entry.stat(follow_symlinks=True)
                    except OSError:
                        any_unreadable = True
                        continue
                    entries.append((st.st_mtime_ns, st.st_size, Path(file_entry.path)))
        return entries, any_unreadable

    def _check_corporate_action_batch_budget(
        self,
        grouped: Mapping[tuple[str, str], Sequence[SourceRecord]],
        *,
        source: str,
        ingest_run_id: str,
        connector: SourceConnector,
    ) -> None:
        """Fail closed before writing if a single corporate-action batch exceeds the retained cap."""
        batch_bytes = 0
        batch_files = 0
        for (dataset, run_date), dataset_records in sorted(grouped.items()):
            dataset_slug = _slug(dataset)
            if dataset_slug not in CORPORATE_ACTION_RUN_FILE_DATASETS:
                continue
            raw_policy = _raw_storage_policy(dataset_records, connector, dataset)
            compression = str(raw_policy.get("compression") or "none")
            raw_suffix = ".jsonl.gz" if compression == "gzip" else ".jsonl"
            raw_path = self.root / "raw" / source / dataset_slug / f"date={run_date}" / f"{ingest_run_id}{raw_suffix}"
            normalized_path = self.root / "normalized" / dataset_slug / f"date={run_date}" / (f"{ingest_run_id}" + ".jsonl")
            raw_existing = raw_path.stat().st_size if raw_path.is_file() else 0
            norm_existing = normalized_path.stat().st_size if normalized_path.is_file() else 0
            raw_payload = _encode_jsonl_bytes([r.to_dict() for r in dataset_records], compression=compression)
            norm_payload = _encode_jsonl_bytes([
                {
                    "source_id": record.source_id,
                    "connector_id": record.connector_id,
                    "dataset": dataset,
                    "content_ref": record.content_ref,
                    "metadata": dict(record.metadata),
                }
                for record in dataset_records
            ])
            batch_bytes += raw_existing + len(raw_payload) + norm_existing + len(norm_payload)
            batch_files += 2
        if batch_bytes > CORPORATE_ACTION_RUN_FILES_MAX_BYTES:
            raise ValueError(
                f"corporate-action run-file byte cap exceeded: {batch_bytes} > {CORPORATE_ACTION_RUN_FILES_MAX_BYTES}"
            )
        if batch_files > CORPORATE_ACTION_RUN_FILES_MAX_FILES:
            raise ValueError(
                f"corporate-action run-file count cap exceeded: {batch_files} > {CORPORATE_ACTION_RUN_FILES_MAX_FILES}"
            )

    def _cleanup_corporate_action_run_files(self, *, source: str, protected: set[Path]) -> dict[str, int]:
        """Enforce age, file-count, and total-byte caps on corporate-action JSONL run files.

        Never removes protected current-run files, SQLite revision history, or other datasets.
        """
        entries, initial_unreadable = self._corporate_action_run_file_entries(source=source)
        if initial_unreadable:
            raise ValueError(
                "corporate-action run-file cap unverifiable: unreadable corporate-action run-file directory"
            )
        protected_resolved = {p.resolve() for p in protected}
        total_bytes = sum(size for _, size, _ in entries)
        total_files = len(entries)
        removed_files = 0
        removed_bytes = 0
        touched_dirs: set[Path] = set()
        cutoff_ns = (
            int((time.time() - CORPORATE_ACTION_RUN_FILES_RETENTION_DAYS * 86400) * 1_000_000_000)
            if CORPORATE_ACTION_RUN_FILES_RETENTION_DAYS > 0
            else None
        )
        remaining_unprotected: list[tuple[int, int, Path]] = []
        for mtime_ns, size, path in entries:
            if path.resolve() in protected_resolved:
                continue
            if cutoff_ns is not None and mtime_ns < cutoff_ns:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    remaining_unprotected.append((mtime_ns, size, path))
                    continue
                total_bytes -= size
                total_files -= 1
                removed_files += 1
                removed_bytes += size
                touched_dirs.add(path.parent)
            else:
                remaining_unprotected.append((mtime_ns, size, path))
        # Age expiry above is operational. For count/byte eviction use partition and run ID.
        remaining_unprotected.sort(key=lambda item: (item[2].parent.name, item[2].name, item[2].as_posix()))
        for _mtime_ns, size, path in remaining_unprotected:
            if total_bytes <= CORPORATE_ACTION_RUN_FILES_MAX_BYTES and total_files <= CORPORATE_ACTION_RUN_FILES_MAX_FILES:
                break
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
            total_bytes -= size
            total_files -= 1
            removed_files += 1
            removed_bytes += size
            touched_dirs.add(path.parent)
        for parent in touched_dirs:
            try:
                if parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
            except OSError:
                pass
        retained, final_unreadable = self._corporate_action_run_file_entries(source=source)
        retained_bytes = sum(size for _, size, _ in retained)
        retained_files = len(retained)
        if retained_bytes > CORPORATE_ACTION_RUN_FILES_MAX_BYTES or retained_files > CORPORATE_ACTION_RUN_FILES_MAX_FILES:
            raise ValueError(
                f"corporate-action run-file cap exceeded after cleanup: "
                f"bytes={retained_bytes}/{CORPORATE_ACTION_RUN_FILES_MAX_BYTES} "
                f"files={retained_files}/{CORPORATE_ACTION_RUN_FILES_MAX_FILES}"
            )
        if final_unreadable:
            raise ValueError(
                "corporate-action run-file cap unverifiable: unreadable corporate-action run-file directory"
            )
        summary = {
            "removed_files": removed_files,
            "removed_bytes": removed_bytes,
            "retained_files": retained_files,
            "retained_bytes": retained_bytes,
            "max_bytes": CORPORATE_ACTION_RUN_FILES_MAX_BYTES,
            "max_files": CORPORATE_ACTION_RUN_FILES_MAX_FILES,
            "retention_days": CORPORATE_ACTION_RUN_FILES_RETENTION_DAYS,
        }
        self.corporate_action_run_file_cleanup = summary
        return summary

    def _write_keyed(
        self,
        dataset: str,
        run_date: str,
        dataset_records: Sequence[SourceRecord],
        *,
        ingest_run_id: str,
        fail_closed: bool = False,
        rejections: list[dict[str, Any]] | None = None,
        receipts: dict[tuple[Any, ...], dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Write one declared 6A dataset through the keyed partition writer. In dual mode a failure is
        recorded in ``keyed_errors`` and does not fail the run; in keyed_only or fail_closed mode it raises.
        A day budget refusal that does not raise is also appended to ``rejections`` (this run's readback).

        ``receipts`` (see ``_add_keyed_receipt``) gets one entry per partition the writer answered for, with status
        ``written`` or ``unchanged`` (``stored_row_count`` = rows of the committed partition, ``run_key_count`` =
        distinct keys of this run in it) or ``preserved`` (stored under another key version, these rows are not in
        it). Rows without a key give a ``no_key`` entry, also when the write fails; a failure gives a ``refused`` or
        ``error`` entry (exception class only, never its message)."""
        from .daily_bars_store import DailyBudgetError, keyed_dataset_store

        store = keyed_dataset_store(self.root, dataset)
        if store is None:
            return None
        rows = [_compact_keyed_record(r, dataset) for r in dataset_records]
        identity = {"dataset": dataset, "ingest_run_id": ingest_run_id}
        def add_no_key(count: int) -> None:
            if receipts is not None and count:
                _add_keyed_receipt(receipts, {**identity, "status": "no_key", "partition": None,
                                              "record_count": count})

        try:
            out = store.write_records(rows, ingest_run_id=ingest_run_id)
        except Exception as exc:  # noqa: BLE001
            # The writer's own count is lost with the exception: count the rows without a key here.
            keyed_rows = [store.key_of(r) for r in rows]
            self.keyed_counters["rejected_no_key"] += keyed_rows.count(None)
            if fail_closed or keyed_datasets_write_mode() == "keyed_only":
                raise
            self.keyed_errors[dataset] = f"{type(exc).__name__}: {exc}"[:300]
            if rejections is not None and isinstance(exc, DailyBudgetError):
                rejections.append(exc.rejection())
            if receipts is not None:
                refused = isinstance(exc, DailyBudgetError)
                failed = exc.partition if refused else None
                # Partitions this call may have replaced before it failed: their earlier refs are no longer evidence.
                stale = {keyed[1] for keyed in keyed_rows if keyed} - {failed}
                for slot in [k for k in receipts if k[:2] == (dataset, "proven") and k[2] in stale]:
                    del receipts[slot]
                _add_keyed_receipt(receipts, {
                    **identity, "status": "refused" if refused else "error", "partition": failed,
                    **({} if refused else {"run_date": run_date, "error_type": type(exc).__name__[:64]})})
                add_no_key(keyed_rows.count(None))
            return None
        self.keyed_counters["partitions_written"] += len(out["partitions_written"])
        self.keyed_counters["partitions_unchanged"] += len(out["partitions_unchanged"])
        self.keyed_counters["rejected_no_key"] += out["rejected_no_key"]
        if receipts is not None:
            keys: dict[str, set[tuple[str, ...]]] = {}
            for keyed in filter(None, map(store.key_of, rows)):
                keys.setdefault(keyed[1], set()).add(keyed[0])
            for status in (*_KEYED_PROVEN, "preserved"):
                for partition in out[f"partitions_{status}"]:
                    entry = {**identity, "status": status, "partition": partition}
                    if status in _KEYED_PROVEN:
                        ref = out["partition_refs"][partition]
                        entry.update(generation=ref["generation"], content_digest=ref["content_digest"],
                                     stored_row_count=ref["row_count"])
                    _add_keyed_receipt(receipts, entry, keys.get(partition))
            add_no_key(out["rejected_no_key"])
        return out

    def _dual_write_daily_bars(self, grouped, *, result: Any, connector: SourceConnector) -> None:
        """Also write tw_price_daily records to daily_bars. Never changes the existing stores:
        a failure is counted and shown in the health payload, not raised into the ingest run."""
        daily = [r for (dataset, _), recs in grouped.items() if _slug(dataset) == _slug(_DAILY_BAR_DATASET) for r in recs]
        if not daily:
            return
        try:
            market = (connector.metadata or {}).get("market")
            self.daily_bars_store.write_records(
                daily,
                ingest_run_id=result.run.ingest_run_id,
                default_market=str(market).strip() if market else None,
                connector_id=connector.connector_id,
                observed_at=_run_observed_at(result),
            )
        except Exception as exc:  # noqa: BLE001 - dual write must not fail the run; health reports it
            self.daily_bars_store.record_dual_write_error(exc)
        self._start_daily_bars_completion()

    COMPLETION_MIN_INTERVAL_SECONDS = 30.0
    COMPLETION_CALL_PAUSE_SECONDS = 5.0
    # 484 days at 3 a call is 162 calls; hosted read rate 11.5 to 20 MB/s over 13.6 GB read twice (index, then the
    # day's files) is about 1,400 to 2,400 s, 70 to 120 calls of 20 s; see the task evidence for the measured total.
    COMPLETION_MAX_CALLS = 400

    def _start_daily_bars_completion(self) -> None:
        """DAILY-BARS-COLLECTOR-VOLUME-VALUE-20261125: the source-ingest owner completes stored days from the retained
        run files. One bounded call (days, seconds, memory, partitions; see daily_bars_completion) on a daemon thread,
        single flight, at most once per ``COMPLETION_MIN_INTERVAL_SECONDS``; it never delays or fails the ingest run.
        ``SOURCE_INGEST_DAILY_BARS_COMPLETION=off`` disables it (``on`` forces it under pytest)."""
        from .daily_bars_store import DailyBarsStore

        setting = os.getenv("SOURCE_INGEST_DAILY_BARS_COMPLETION", "").strip().lower()
        if setting in {"off", "0", "false"} or (not setting and os.getenv("PYTEST_CURRENT_TEST")):
            return  # unset means on, except under pytest: a background writer would race tests that list the root
        if not isinstance(self.daily_bars_store, DailyBarsStore):
            return
        now = time.monotonic()
        with self._completion_guard:
            if self._completion_running or now - self._completion_last < self.COMPLETION_MIN_INTERVAL_SECONDS:
                return
            self._completion_running = True
            self._completion_last = now
        threading.Thread(target=self._run_daily_bars_completion, name="daily-bars-completion", daemon=True).start()

    def _run_daily_bars_completion(self) -> None:
        try:
            from .daily_bars_completion import DailyBarsCompleter

            # The only external trigger is a daily bars dual write, which on hosted happens about once a day per source
            # (definition cadence 86400 s). At 3 days a call that would be ~162 daily writes for 484 days, so the
            # thread keeps calling (one bounded call at a time, ``COMPLETION_CALL_PAUSE_SECONDS`` apart) while a
            # call stopped only because its own day/second/partition budget ran out. A memory stop or a call that
            # made no progress ends the loop (the next dual write re-arms it); ``COMPLETION_MAX_CALLS`` bounds it.
            # DAILY-BARS-COMPLETION-RESUMABLE-INDEX-20261126: progress is counted per run file (indexed or staged), so
            # a 350 MB partition or day spread over several calls keeps the loop going; a seconds stop always has
            # progress (the completer checks time only after its first recorded file or day).
            for _ in range(self.COMPLETION_MAX_CALLS):
                report = DailyBarsCompleter(self.daily_bars_store, self.root).run()
                self.last_daily_bars_completion = report
                progressed = bool(report.get("progress") or report["completed_days"] or report["unchanged_days"]
                                  or report["indexed_partitions"])
                if report["stopped"] not in ("days", "seconds", "partitions") or not progressed:
                    break
                time.sleep(self.COMPLETION_CALL_PAUSE_SECONDS)
        except Exception as exc:  # noqa: BLE001 - completion is a repair path: counted, never raised into ingest
            self.daily_bars_store.record_dual_write_error(exc)
        finally:
            with self._completion_guard:
                self._completion_running = False

    def write_run(
        self,
        *,
        result: Any,
        connector: SourceConnector,
        extra_protected_corporate_action_paths: Sequence[Path] = (),
    ) -> MarketDataStorageManifest:
        records = [record for record in result.records if not record.is_rejected]
        skipped_not_listed = 0
        run_filter = self.listing_filter
        provider_run = False
        if run_filter is None and self.listing_provider is not None and any(
            _slug(_dataset_for_record(r, connector)) == _slug(_DAILY_BAR_DATASET) for r in records
        ):
            provider_run = True
            run_filter = self.listing_provider.filter_for_run()
        if run_filter is not None and getattr(run_filter, "enabled", True):
            kept: list[SourceRecord] = []
            for record in records:
                if _slug(_dataset_for_record(record, connector)) == _slug(_DAILY_BAR_DATASET):
                    sym = _record_symbol(record)
                    if sym is not None and not run_filter.admits(sym):
                        skipped_not_listed += 1
                        continue
                kept.append(record)
            records = kept
        if provider_run:
            self.listing_provider.record_run(result.run.ingest_run_id, run_filter)
        if str(getattr(getattr(result.run, "status", None), "value", "")) not in ("failed", "rejected"):  # a failed fetch keeps its own typed failure
            self._refuse_incomplete_company_profiles(records, connector)
        records, unchanged_venues = self._drop_unchanged_company_profiles(records, connector)
        has_fundamentals = any(
            _slug(_dataset_for_record(r, connector)) in FUNDAMENTAL_DEDUP_DATASETS for r in records
        )
        skipped_fundamentals = 0
        with self._fundamentals_lock if has_fundamentals else contextlib.nullcontext():
            if has_fundamentals:
                records, skipped_fundamentals = self._drop_unchanged_fundamentals(records, connector)
            if not records:
                return MarketDataStorageManifest(
                    ingest_run_id=result.run.ingest_run_id, skipped_not_listed_count=skipped_not_listed,
                    unchanged_company_profile_venues=unchanged_venues,
                    skipped_unchanged_fundamentals_count=skipped_fundamentals,
                )

            grouped: dict[tuple[str, str], list[SourceRecord]] = {}
            for record in records:
                grouped.setdefault((_dataset_for_record(record, connector), _date_for_record(record)), []).append(record)

            raw_refs: list[dict[str, Any]] = []
            normalized_refs: list[dict[str, Any]] = []
            feature_refs: list[dict[str, Any]] = []
            keyed_rejections: list[dict[str, Any]] = []
            keyed_receipts: dict[tuple[Any, ...], dict[str, Any]] = {}
            source = _slug(connector.connector_id)
            has_corporate_action = any(
                _slug(dataset) in CORPORATE_ACTION_RUN_FILE_DATASETS for dataset, _ in grouped
            )
            if has_corporate_action:
                self._check_corporate_action_batch_budget(
                    grouped, source=source, ingest_run_id=result.run.ingest_run_id, connector=connector
                )
            protected_corporate_action_paths: set[Path] = set()
            skip_daily_run_files = not tw_price_daily_run_files_enabled()
            keyed_mode = keyed_datasets_write_mode()
            from .daily_bars_store import KEYED_DATASETS

            # Keyed-only batch write for the three survivorship auxiliary datasets (when not explicitly
            # rolled back to run_files): stops whole-history run-file copies while keeping global defaults intact.
            aux_handled_slugs: set[str] = set()
            if keyed_mode != "run_files":
                aux_by_dataset: dict[str, list[tuple[str, str, list[SourceRecord]]]] = {}
                for (dataset, run_date), dataset_records in sorted(grouped.items()):
                    dataset_slug = _slug(dataset)
                    if dataset_slug in SURVIVORSHIP_AUX_KEYED_DATASETS and dataset_slug in KEYED_DATASETS:
                        aux_by_dataset.setdefault(dataset_slug, []).append((dataset, run_date, dataset_records))
                for dataset_slug, date_groups in sorted(aux_by_dataset.items()):
                    all_records = [rec for _, _, recs in date_groups for rec in recs]
                    out = self._write_keyed(
                        dataset_slug, "", all_records, ingest_run_id=result.run.ingest_run_id, fail_closed=True,
                        receipts=keyed_receipts,
                    )
                    part_refs = (out or {}).get("partition_refs") or {}
                    for dataset, run_date, dataset_records in date_groups:
                        ref_info = part_refs.get(run_date)
                        if ref_info is not None:
                            normalized_refs.append(
                                {
                                    "ref_type": "normalized_rows",
                                    "dataset": dataset,
                                    "date": run_date,
                                    "uri": ref_info["uri"],
                                    "row_count": len(dataset_records),
                                    "schema_hash": _schema_hash(dataset_records, connector),
                                    "storage_mode": "keyed",
                                    "content_digest": ref_info["content_digest"],
                                }
                            )
                    aux_handled_slugs.add(dataset_slug)

            skipped_index_rows = None
            for (dataset, run_date), dataset_records in sorted(grouped.items()):
                dataset_slug = _slug(dataset)
                if dataset_slug in aux_handled_slugs:
                    continue
                if skip_daily_run_files and dataset_slug == _slug(_DAILY_BAR_DATASET):
                    continue  # daily_bars (dual write below) is the only store of this dataset

                if dataset_slug == "tw_market_breadth_daily" and any(
                    (r.metadata.get("collector") or {}).get("source_id") == "collector-tw-twse-index-breadth"
                    for r in dataset_records
                ):
                    # The reader always needs keyed breadth, including on a daily run.
                    # Write a mixed day together, then keep only scheduled rows for dual writes.
                    self._write_keyed(dataset_slug, run_date, dataset_records, ingest_run_id=result.run.ingest_run_id,
                                      fail_closed=True, receipts=keyed_receipts)
                    scheduled = []
                    for record in dataset_records:
                        collector = record.metadata.get("collector") or {}
                        if "skipped_index_rows" in collector:
                            skipped_index_rows = (skipped_index_rows or 0) + collector["skipped_index_rows"]
                        else:
                            scheduled.append(record)
                    dataset_records = scheduled
                    if not scheduled or keyed_mode == "keyed_only":
                        continue
                elif keyed_mode != "run_files" and dataset_slug in KEYED_DATASETS:
                    self._write_keyed(dataset_slug, run_date, dataset_records, ingest_run_id=result.run.ingest_run_id,
                                      rejections=keyed_rejections, receipts=keyed_receipts)
                    if keyed_mode == "keyed_only":
                        continue  # the keyed store is the only store of this dataset
                raw_policy = _raw_storage_policy(dataset_records, connector, dataset)
                raw_suffix = ".jsonl.gz" if raw_policy.get("compression") == "gzip" else ".jsonl"
                raw_path = self.root / "raw" / source / dataset_slug / f"date={run_date}" / f"{result.run.ingest_run_id}{raw_suffix}"
                normalized_path = (
                    self.root
                    / "normalized"
                    / dataset_slug
                    / f"date={run_date}"
                    / f"{result.run.ingest_run_id}.jsonl"
                )
                _append_jsonl(
                    raw_path,
                    [record.to_dict() for record in dataset_records],
                    compression=str(raw_policy.get("compression") or "none"),
                )
                _append_jsonl(
                    normalized_path,
                    [
                        {
                            "source_id": record.source_id,
                            "connector_id": record.connector_id,
                            "dataset": dataset,
                            "content_ref": record.content_ref,
                            "metadata": dict(record.metadata),
                        }
                        for record in dataset_records
                    ],
                )
                if dataset_slug in CORPORATE_ACTION_RUN_FILE_DATASETS:
                    protected_corporate_action_paths.add(raw_path)
                    protected_corporate_action_paths.add(normalized_path)
                raw_refs.append(
                    {
                        "ref_type": "raw_object",
                        "source": connector.connector_id,
                        "dataset": dataset,
                        "date": run_date,
                        "uri": raw_path.as_posix(),
                        "row_count": len(dataset_records),
                        "compression": raw_policy.get("compression", "none"),
                        "retention_days": raw_policy.get("retention_days"),
                        "retention_policy_ref": raw_policy.get("retention_policy_ref"),
                        "storage_class": raw_policy.get("storage_class"),
                    }
                )
                normalized_refs.append(
                    {
                        "ref_type": "normalized_rows",
                        "dataset": dataset,
                        "date": run_date,
                        "uri": normalized_path.as_posix(),
                        "row_count": len(dataset_records),
                        "schema_hash": _schema_hash(dataset_records, connector),
                    }
                )
                raw_only = {str(v) for v in (connector.metadata or {}).get("raw_only_datasets") or ()}
                for feature_dataset in () if (dataset in raw_only or dataset_slug == INDUSTRY_CLASSIFICATION_DATASET
                                              or not feature_files_enabled()) else _feature_targets(dataset_records, connector):
                    feature_path = (
                        self.root
                        / "features"
                        / _slug(feature_dataset)
                        / f"date={run_date}"
                        / f"{result.run.ingest_run_id}.jsonl"
                    )
                    _append_jsonl(
                        feature_path,
                        [
                            {
                                "source_id": record.source_id,
                                "connector_id": record.connector_id,
                                "source_dataset": dataset,
                                "feature_dataset": feature_dataset,
                                "feature_as_of_time": record.metadata.get("feature_as_of_time")
                                or record.metadata.get("available_time")
                                or record.metadata.get("event_time")
                                or run_date,
                            }
                            for record in dataset_records
                        ],
                    )
                    feature_refs.append(
                        {
                            "ref_type": "feature_rows",
                            "dataset": feature_dataset,
                            "source_dataset": dataset,
                            "date": run_date,
                            "uri": feature_path.as_posix(),
                            "row_count": len(dataset_records),
                            "feature_as_of_time": run_date,
                        }
                    )

        if protected_corporate_action_paths:
            protected_corporate_action_paths.update(extra_protected_corporate_action_paths)
            self._cleanup_corporate_action_run_files(source=source, protected=protected_corporate_action_paths)
        self._dual_write_daily_bars(grouped, result=result, connector=connector)
        for venue in sorted({str(_industry_row(r).get("venue") or "").upper() for r in records
                             if _slug(_dataset_for_record(r, connector)) == INDUSTRY_CLASSIFICATION_DATASET} - {""}):
            prune_industry_history(self.root, venue)
        return MarketDataStorageManifest(
            ingest_run_id=result.run.ingest_run_id,
            raw_refs=tuple(raw_refs),
            normalized_refs=tuple(normalized_refs),
            feature_refs=tuple(feature_refs),
            skipped_not_listed_count=skipped_not_listed,
            unchanged_company_profile_venues=unchanged_venues,
            skipped_unchanged_fundamentals_count=skipped_fundamentals,
            skipped_index_rows=skipped_index_rows,
            breadth_keyed_base=(str(normalized_dataset_base(self.root, "tw_market_breadth_daily"))
                                if skipped_index_rows is not None else None),
            keyed_rejections=tuple(keyed_rejections),
            keyed_receipts=tuple({k: v for k, v in r.items() if k != "_keys"} for r in keyed_receipts.values()),
        )


# ---------------------------------------------------------------------------
# Stored history depth (task GOVERNED-FEATURE-DATASETS-20261110)
# ---------------------------------------------------------------------------

HISTORY_DEPTH_SCHEMA_VERSION = "feature_history_depth.v1"
_DAILY_BAR_DATASET = "tw_price_daily"


def _iter_normalized_rows(path: Path) -> Any:
    opener = gzip.open if path.suffix == ".gz" else Path.open
    with opener(path, "rt", encoding="utf-8") as handle:  # type: ignore[operator]
        for line in handle:
            line = line.strip()
            if line:
                yield json.loads(line)


def _row_meta(row: Mapping[str, Any]) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
    nrow = meta.get("normalized_row") if isinstance(meta.get("normalized_row"), Mapping) else {}
    return meta, nrow


def _row_entity(row: Mapping[str, Any]) -> str | None:
    meta, nrow = _row_meta(row)
    entity = (
        meta.get("symbol_canonical")
        or nrow.get("symbol_canonical")
        or nrow.get("series_id")
        or meta.get("series_id")
        or meta.get("symbol")
        or nrow.get("symbol")
    )
    return str(entity) if entity else None


def _row_event_date(row: Mapping[str, Any]) -> str | None:
    meta, nrow = _row_meta(row)
    event = nrow.get("event_time") or nrow.get("date") or meta.get("event_time") or meta.get("date") or meta.get("trade_date")
    return str(event)[:10] if event and len(str(event)) >= 10 else None


def _row_entity_and_event_date(row: Mapping[str, Any]) -> tuple[str, str] | None:
    entity, event = _row_entity(row), _row_event_date(row)
    return (entity, event) if entity and event else None


def _committed_keyed_store(root: str | Path, dataset: str) -> Any:
    """Keyed store to measure ``dataset`` from, or None when its reader takes the run files. Chosen as the readers
    choose. Built directly: ``keyed_dataset_store`` repairs (writes) ``tw_broker_top``."""
    from .candidate_pool_market_feed import _aux_uses_keyed
    from .daily_bars_store import KEYED_DATASETS, KeyedDatasetStore

    if dataset not in KEYED_DATASETS:
        return None
    store = KeyedDatasetStore(root, KEYED_DATASETS[dataset])
    if dataset == "tw_broker_top":  # read_tw_broker_top_rows: keyed once it holds a partition, whatever the setting
        return store if store.partitions() else None
    if normalized_dataset_base(root, dataset) == store.base or _aux_uses_keyed(Path(root), dataset):
        return store
    return None


def _iter_keyed_entity_dates(store: Any) -> Iterator[tuple[str, str] | None]:
    """``(entity, date)`` of every row of the committed partitions, None for a row lacking either. A row naming no
    symbol or series (a market aggregate) takes its first key part, e.g. the market, as the entity."""
    from .daily_bars_store import validate_trade_date

    for partition in store.partitions():
        manifest = store.read_manifest(partition)
        if manifest is None:  # deleted since it was listed
            continue
        for path in store.committed_part_paths(manifest):
            for row in _iter_normalized_rows(path):
                meta = row.get("metadata") or {}
                if (meta.get("normalized_row") or {}).get("record_kind") == "fetch_coverage":
                    continue  # says which range was fetched; its date is not an observed one
                keyed = store.key_of(row)
                if keyed is None:
                    yield None
                    continue
                parsed = _row_entity_and_event_date(row)
                entity = parsed[0] if parsed else _row_entity(row) or next((k for k in keyed[0] if k != keyed[1]), "")
                # A month-keyed partition (macro ``period``) is not a date: take the row's own.
                day = validate_trade_date(keyed[1]) or _row_event_date(row)
                yield (entity, day) if entity and day else None


def _depth_stats(dates: set[str]) -> dict[str, Any]:
    if not dates:
        return {"distinct_event_dates": 0, "first_event_date": None, "last_event_date": None, "span_days": 0}
    first, last = min(dates), max(dates)
    span = (datetime.fromisoformat(last) - datetime.fromisoformat(first)).days + 1
    return {
        "distinct_event_dates": len(dates),
        "first_event_date": first,
        "last_event_date": last,
        "span_days": span,
    }


def _stats_from_range(days: int, first: str, last: str) -> dict[str, Any]:
    span = (datetime.fromisoformat(last) - datetime.fromisoformat(first)).days + 1
    return {"distinct_event_dates": days, "first_event_date": first, "last_event_date": last, "span_days": span}


def _bars_depth_entry(stats: Mapping[str, tuple[int, str, str]], dates: Sequence[str]) -> dict[str, Any]:
    """Depth entry of the daily price dataset read from daily_bars (one row per symbol and day)."""
    if not stats:
        return {"row_count": 0, "rows_without_entity_or_event_time": 0, "entity_count": 0,
                **_depth_stats(set()), "per_entity": {}}
    rows = sum(v[0] for v in stats.values())
    return {
        "row_count": rows, "rows_without_entity_or_event_time": 0, "entity_count": len(stats),
        **_stats_from_range(len(dates), min(dates), max(dates)),
        "per_entity": {s: _stats_from_range(*v) for s, v in sorted(stats.items())},
    }


def measure_stored_history_depth(root: str | Path, *, daily_bar_dataset: str = _DAILY_BAR_DATASET) -> dict[str, Any]:
    """Measure stored event-time history per normalized dataset and per symbol. Read-only.

    Reads ``<root>/normalized/<dataset>/date=*/<run>.jsonl[.gz]``, or, for a declared dataset whose reader takes the
    keyed store, the parts its committed ``<root>/keyed/<dataset>/_manifest`` names. Depth is counted in
    distinct event dates (re-ingested rows are not double counted). For symbol-keyed
    datasets, ``per_daily_bar_symbol`` lists every symbol that has stored daily bars,
    reporting zero depth where the dataset holds nothing for it; macro series are
    reported per series.
    """
    base = Path(root) / "normalized"
    per_dataset: dict[str, dict[str, set[str]]] = {}
    row_counts: dict[str, int] = {}
    skipped: dict[str, int] = {}
    bars_mode = daily_price_reader_mode() == "daily_bars"
    bars_stats: dict[str, tuple[int, str, str]] = {}
    bars_dates: list[str] = []
    if bars_mode:
        from .daily_bars_reader import DailyBarsReader

        _reader = DailyBarsReader(root)
        bars_stats = _reader.list_symbols()
        bars_dates = _reader.trade_dates()
    from .daily_bars_store import KEYED_DATASETS

    def add(name: str, parsed: tuple[str, str] | None) -> None:
        row_counts[name] = row_counts.get(name, 0) + 1
        if parsed is None:
            skipped[name] = skipped.get(name, 0) + 1
            return
        per_dataset[name].setdefault(parsed[0], set()).add(parsed[1])

    keyed_stores = {name: store for name in sorted(KEYED_DATASETS)
                    if (store := _committed_keyed_store(root, name)) is not None}
    for name, store in keyed_stores.items():
        if store.partitions():
            per_dataset[name] = {}
            for parsed in _iter_keyed_entity_dates(store):
                add(name, parsed)
    if base.is_dir():
        for dataset_dir in sorted(p for p in base.iterdir() if p.is_dir()):
            if bars_mode and dataset_dir.name == _slug(daily_bar_dataset):
                continue  # read from daily_bars below
            per_dataset.setdefault(dataset_dir.name, {})
            if dataset_dir.name in keyed_stores:
                continue  # its reader does not take these run files
            for path in sorted(dataset_dir.glob("date=*/*.jsonl*")):
                for row in _iter_normalized_rows(path):
                    add(dataset_dir.name, _row_entity_and_event_date(row))
    from .feature_catalogue import dataset_specs

    for spec in dataset_specs():  # governed datasets with nothing stored are reported as zero
        per_dataset.setdefault(_slug(spec.normalized_dataset), {})
    if bars_mode:
        per_dataset.setdefault(_slug(daily_bar_dataset), {})
    bar_symbols = sorted(bars_stats) if bars_mode else sorted(per_dataset.get(_slug(daily_bar_dataset), {}))
    datasets: dict[str, Any] = {}
    for name, entities in sorted(per_dataset.items()):
        if bars_mode and name == _slug(daily_bar_dataset):
            datasets[name] = _bars_depth_entry(bars_stats, bars_dates)
            continue
        all_dates = set().union(*entities.values()) if entities else set()
        entry: dict[str, Any] = {
            "row_count": row_counts.get(name, 0),
            "rows_without_entity_or_event_time": skipped.get(name, 0),
            "entity_count": len(entities),
            **_depth_stats(all_dates),
        }
        if name == _slug(daily_bar_dataset) or name == "tw_macro_series":
            entry["per_entity"] = {e: _depth_stats(d) for e, d in sorted(entities.items())}
        else:
            entry["per_daily_bar_symbol"] = {s: _depth_stats(entities.get(s, set())) for s in bar_symbols}
            entry["daily_bar_symbols_without_history"] = sum(1 for s in bar_symbols if not entities.get(s))
        datasets[name] = entry
    return {
        "schema_version": HISTORY_DEPTH_SCHEMA_VERSION,
        "storage_root": Path(root).as_posix(),
        "daily_bar_dataset": _slug(daily_bar_dataset),
        "daily_bar_symbol_count": len(bar_symbols),
        "datasets": datasets,
    }


if __name__ == "__main__":  # pragma: no cover - operator CLI
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Measure stored feature history depth for a market data store root.")
    parser.add_argument("root", help="market_data_store root containing normalized/ and keyed/")
    args = parser.parse_args()
    json.dump(measure_stored_history_depth(args.root), sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
    sys.stdout.write("\n")
