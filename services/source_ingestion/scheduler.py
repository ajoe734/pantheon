"""Governed ingestion scheduling with replayable watermarks and DLQ routing."""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import weakref
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, ClassVar, Iterable, Mapping
from uuid import uuid4

from services.external_egress import ExternalEgressBlocked
from services.foundation import (
    ActorRef,
    ActorType,
    AuditAction,
    DeadLetterEntry,
    DeadLetterQueue,
    DeadLetterStatus,
    EnvironmentName,
    EnvironmentScope,
    EventEnvelope,
    TraceContext,
)

from .connectors.base import IngestRun, IngestRunStatus, SourceEvidenceError, SourceRecord
from .connectors.collector_bundle import CollectorDelivery
from .ingest_manager import IngestManager
from .process_lock import exclusive_file_lock


@dataclass(frozen=True)
class SourceWatermark:
    connector_id: str
    source_type: str
    value: str | None
    updated_at: str
    last_ingest_run_id: str | None = None
    schema_version: str = "source_watermark.v1"

    def __post_init__(self) -> None:
        if not str(self.connector_id).strip():
            raise SourceEvidenceError("watermark connector_id is required")
        if not str(self.source_type).strip():
            raise SourceEvidenceError("watermark source_type is required")
        if not str(self.updated_at).strip():
            raise SourceEvidenceError("watermark updated_at is required")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "connector_id": self.connector_id,
            "source_type": self.source_type,
            "value": self.value,
            "updated_at": self.updated_at,
            "last_ingest_run_id": self.last_ingest_run_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SourceWatermark":
        return cls(
            connector_id=str(data["connector_id"]),
            source_type=str(data["source_type"]),
            value=data.get("value"),
            updated_at=str(data["updated_at"]),
            last_ingest_run_id=data.get("last_ingest_run_id"),
            schema_version=str(data.get("schema_version", "source_watermark.v1")),
        )


def release_collector_delivery(delivery: CollectorDelivery | None) -> None:
    """Abandon an unacknowledged delivery, including when a traceback keeps it alive."""
    release = getattr(delivery, "release", None)
    if callable(release):
        release()


@dataclass(frozen=True)
class IngestBatch:
    records: tuple[SourceRecord, ...] | list[SourceRecord] = field(default_factory=tuple)
    next_watermark: str | None = None
    empty_ok: bool = False
    empty_reason: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    derived_records: tuple[SourceRecord, ...] = field(default_factory=tuple)
    collector_delivery: CollectorDelivery | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "records", tuple(self.records))
        object.__setattr__(self, "derived_records", tuple(self.derived_records))
        for record in (*self.records, *self.derived_records):
            if not isinstance(record, SourceRecord):
                raise SourceEvidenceError("ingest batch records must be SourceRecord instances")
        object.__setattr__(self, "empty_ok", bool(self.empty_ok))
        object.__setattr__(self, "metadata", dict(self.metadata))
        if self.empty_ok and not str(self.empty_reason or "").strip():
            raise SourceEvidenceError("ingest batch empty_reason is required when empty_ok is true")


@dataclass(frozen=True)
class CrawlFrontierItem:
    frontier_id: str
    connector_id: str
    status: str = "queued"
    trigger_type: str = "scheduled"
    trace_id: str | None = None
    attempts: int = 0
    max_attempts: int = 2
    available_at: str | None = None
    last_error: str | None = None
    ingest_run_id: str | None = None
    job_parameters: Mapping[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    starting_watermark_hash: str | None = None
    schema_version: str = "crawl_frontier_item.v1"

    VALID_STATUSES: ClassVar[set[str]] = {"queued", "running", "done", "failed", "retry"}

    def __post_init__(self) -> None:
        if not str(self.frontier_id).strip():
            raise SourceEvidenceError("frontier_id is required")
        if not str(self.connector_id).strip():
            raise SourceEvidenceError("frontier connector_id is required")
        if self.status not in self.VALID_STATUSES:
            raise SourceEvidenceError(f"frontier status must be one of: {', '.join(sorted(self.VALID_STATUSES))}")
        if self.attempts < 0:
            raise SourceEvidenceError("frontier attempts must be >= 0")
        if self.max_attempts < 1:
            raise SourceEvidenceError("frontier max_attempts must be >= 1")
        now = _utc_now()
        object.__setattr__(self, "created_at", self.created_at or now)
        object.__setattr__(self, "updated_at", self.updated_at or now)
        object.__setattr__(self, "job_parameters", dict(self.job_parameters))

    @classmethod
    def new(
        cls,
        *,
        connector_id: str,
        trigger_type: str = "scheduled",
        trace_id: str | None = None,
        max_attempts: int = 2,
        available_at: str | None = None,
        job_parameters: Mapping[str, Any] | None = None,
    ) -> "CrawlFrontierItem":
        return cls(
            frontier_id=f"frontier-{uuid4().hex[:12]}",
            connector_id=connector_id,
            trigger_type=trigger_type,
            trace_id=trace_id,
            max_attempts=max_attempts,
            available_at=available_at or _utc_now(),
            job_parameters=dict(job_parameters or {}),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "frontier_id": self.frontier_id,
            "connector_id": self.connector_id,
            "status": self.status,
            "trigger_type": self.trigger_type,
            "trace_id": self.trace_id,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "available_at": self.available_at,
            "last_error": self.last_error,
            "ingest_run_id": self.ingest_run_id,
            "job_parameters": dict(self.job_parameters),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "starting_watermark_hash": self.starting_watermark_hash,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CrawlFrontierItem":
        return cls(
            frontier_id=str(data["frontier_id"]),
            connector_id=str(data["connector_id"]),
            status=str(data.get("status", "queued")),
            trigger_type=str(data.get("trigger_type", "scheduled")),
            trace_id=data.get("trace_id"),
            attempts=int(data.get("attempts", 0)),
            max_attempts=int(data.get("max_attempts", 2)),
            available_at=data.get("available_at"),
            last_error=data.get("last_error"),
            ingest_run_id=data.get("ingest_run_id"),
            job_parameters=dict(data.get("job_parameters") or {}),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            starting_watermark_hash=data.get("starting_watermark_hash"),
            schema_version=str(data.get("schema_version", "crawl_frontier_item.v1")),
        )


@dataclass(frozen=True)
class ScheduledIngestResult:
    run: IngestRun
    watermark: SourceWatermark | None
    records: tuple[SourceRecord, ...]
    dlq_entries: tuple[DeadLetterEntry, ...] = field(default_factory=tuple)
    audit_actions: tuple[AuditAction, ...] = field(default_factory=tuple)
    frontier_id: str | None = None
    typed_failure: Mapping[str, Any] | None = None
    collector_delivery: CollectorDelivery | None = None


# Receipts reference updated market snapshots by identity; the bodies live in the
# latest market snapshot store. A body is dropped to keep a receipt line bounded.
SNAPSHOT_REF_SCHEMA_VERSION = "source_ingest_snapshot_ref.v1"
DEFAULT_SNAPSHOT_DATASET = "tw_price_daily"
JOURNAL_SLIM_MIN_LINE_BYTES = 16 * 1024
JOURNAL_WARN_BYTES = 256 * 1024 * 1024
# SOURCE-RECEIPT-REFS-ONLY: a receipt line holds counts and references only.
RECEIPT_REFS_SCHEMA_VERSION = "source_ingest_receipt_refs.v1"
RECEIPT_LINE_BUDGET_BYTES = 16 * 1024
JOURNAL_GROWTH_ALARM_BYTES_PER_HOUR = 5 * 1024 * 1024
DEFAULT_RECEIPT_RETENTION_DAYS = 30
RECEIPT_RETENTION_DAYS_ENV = "SOURCE_INGEST_RECEIPT_RETENTION_DAYS"
# SOURCE-RECEIPT-SLIM-KEEPS-BACKUP: a rewrite keeps the previous journal 7 days as a hard link
# named <journal>.pre-migrate.bak (the name scripts/migrate_ingest_receipts.py uses).
RECEIPT_BACKUP_SUFFIX = ".pre-migrate.bak"
DEFAULT_RECEIPT_BACKUP_KEEP_DAYS = 7
RECEIPT_BACKUP_KEEP_DAYS_ENV = "SOURCE_INGEST_RECEIPT_BACKUP_KEEP_DAYS"
# The rewrite writes up to the journal's size again; it is skipped unless that much plus this
# margin is free on the journal's filesystem.
DEFAULT_REWRITE_FREE_MARGIN_BYTES = 256 * 1024 * 1024
REWRITE_FREE_MARGIN_BYTES_ENV = "SOURCE_INGEST_RECEIPT_REWRITE_FREE_MARGIN_BYTES"
logger = logging.getLogger(__name__)
_ID_LIST_COUNT_KEYS = {
    "source_ids": "source_id_count",
    "evidence_item_ids": "evidence_item_id_count",
    "knowledge_object_ids": "knowledge_object_id_count",
}


def snapshot_ref(body: Mapping[str, Any]) -> dict[str, Any]:
    """Bounded reference to one updated snapshot: id, symbol, dataset, newest event time."""
    return {
        "snapshot_id": body.get("snapshot_id"),
        "symbol": body.get("symbol"),
        "dataset": body.get("dataset") or DEFAULT_SNAPSHOT_DATASET,
        "event_time": body.get("event_time"),
    }


def slim_market_snapshot_batch(batch: Any) -> Any:
    """Return ``batch`` with every snapshot body replaced by a reference.

    Idempotent; entries that already are references (no ``closes``) are kept. Counts
    and every other batch field are preserved. Non-mapping input is returned as is.
    """
    if not isinstance(batch, Mapping):
        return batch
    snapshots = batch.get("snapshots")
    if not isinstance(snapshots, list) or not any(
        isinstance(item, Mapping) and "closes" in item for item in snapshots
    ):
        return batch
    slim = dict(batch)
    slim["snapshots"] = [
        snapshot_ref(item) if isinstance(item, Mapping) and "closes" in item else item for item in snapshots
    ]
    return slim


def slim_receipt_payload(payload: Mapping[str, Any]) -> tuple[Mapping[str, Any], bool]:
    """Slim ``evidence_refs.market_snapshots`` of a receipt payload; keeps all other fields."""
    refs = payload.get("evidence_refs")
    if not isinstance(refs, Mapping):
        return payload, False
    batch = refs.get("market_snapshots")
    slim = slim_market_snapshot_batch(batch)
    if slim is batch:
        return payload, False
    return {**payload, "evidence_refs": {**refs, "market_snapshots": slim}}, True


def compact_receipt_evidence_refs(refs: Mapping[str, Any]) -> tuple[Mapping[str, Any], bool]:
    """Counts and references only: no per-record list survives in a receipt.

    ``source_ids`` / ``evidence_item_ids`` / ``knowledge_object_ids`` become counts (the
    evidence bundle id stays the reference to the items); ``distillation_admissions`` becomes
    a count and a status histogram; ``market_snapshots.snapshots`` becomes ``snapshot_count``
    plus one reference to the latest market snapshot store keyed by the ingest run id.
    Idempotent; every other field is kept.
    """
    out = dict(refs)
    changed = False
    for key, count_key in _ID_LIST_COUNT_KEYS.items():
        value = out.get(key)
        if isinstance(value, (list, tuple)):
            out[count_key] = len(value)
            del out[key]
            changed = True
    admissions = out.get("distillation_admissions")
    if isinstance(admissions, Mapping):
        histogram: dict[str, int] = {}
        for item in admissions.values():
            status = str(item.get("status") if isinstance(item, Mapping) else "unknown")
            histogram[status] = histogram.get(status, 0) + 1
        out["distillation_admission_count"] = len(admissions)
        out["distillation_admission_status_counts"] = dict(sorted(histogram.items()))
        del out["distillation_admissions"]
        changed = True
    batch = out.get("market_snapshots")
    if isinstance(batch, Mapping) and isinstance(batch.get("snapshots"), list):
        snapshots = batch["snapshots"]
        datasets = sorted({str(item.get("dataset") or DEFAULT_SNAPSHOT_DATASET)
                           for item in snapshots if isinstance(item, Mapping)})[:8]
        compact = {key: value for key, value in batch.items() if key != "snapshots"}
        compact["snapshot_count"] = len(snapshots)
        compact["snapshot_refs"] = {
            "schema_version": RECEIPT_REFS_SCHEMA_VERSION,
            "store": "latest_market_snapshots",
            "ingest_run_id": batch.get("ingest_run_id"),
            "datasets": datasets,
        }
        out["market_snapshots"] = compact
        changed = True
    return (out, True) if changed else (refs, False)


STORAGE_REFS_COMPACT_SCHEMA = "source_ingest_receipt_storage_refs.v2"
_STORAGE_REF_STORES = {"raw_refs": "raw", "normalized_refs": "normalized", "feature_refs": "feature"}
_STORAGE_GROUP_OMIT = frozenset({"date", "uri", "row_count", "schema_hash", "feature_as_of_time"})
_STORAGE_INLINE_CAP = 32
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _storage_group_key(ref: Mapping[str, Any]) -> tuple[str, str]:
    return str(ref.get("dataset") or ""), str(ref.get("source_dataset") or "")


def compact_receipt_storage_refs(refs: Mapping[str, Any]) -> tuple[Mapping[str, Any], bool]:
    """Counts per store and dataset, first/last date and one digest; never the full list.

    ``raw_refs`` / ``normalized_refs`` / ``feature_refs`` lists (one entry per dataset and date)
    become, per store and dataset, ``{count, row_count, first_date, last_date, uri_pattern,
    fields}``, plus ``digest`` (sha256 of the canonical full list). The partition files are
    named by pattern, so every reader gets its refs back from the store itself (see
    ``LazyStorageRefs``). A ref that does not fit its group's pattern stays inline (capped).
    Idempotent; ``summary`` and every other field are kept.
    """
    if refs.get("compact_schema") == STORAGE_REFS_COMPACT_SCHEMA:
        return refs, False
    if not any(isinstance(refs.get(key), (list, tuple)) for key in _STORAGE_REF_STORES):
        return refs, False
    full = {key: [dict(r) for r in refs.get(key) or () if isinstance(r, Mapping)] for key in _STORAGE_REF_STORES}
    digest = hashlib.sha256(json.dumps(full, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
    out = {k: v for k, v in refs.items() if k not in _STORAGE_REF_STORES}
    stores: dict[str, list[dict[str, Any]]] = {}
    inline: dict[str, list[dict[str, Any]]] = {}
    unlisted = 0
    for key, store in _STORAGE_REF_STORES.items():
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for ref in full[key]:
            date, uri = str(ref.get("date") or ""), str(ref.get("uri") or "")
            fields = {k: v for k, v in ref.items() if k not in _STORAGE_GROUP_OMIT}
            marker = f"date={date}"
            pattern = uri.replace(marker, "date={date}", 1) if date and uri and marker in uri else ""
            group = groups.get(_storage_group_key(ref))
            fits = bool(pattern) and _DATE_RE.match(date) and "{" not in pattern.replace("{date}", "") and (
                group is None or (group["uri_pattern"] == pattern and group["fields"] == fields))
            if not fits:
                if len(inline.setdefault(store, [])) < _STORAGE_INLINE_CAP:
                    inline[store].append(ref)
                else:
                    unlisted += 1
                continue
            if group is None:
                group = groups[_storage_group_key(ref)] = {
                    "dataset": ref.get("dataset"), "uri_pattern": pattern, "fields": fields,
                    "count": 0, "row_count": 0, "first_date": date, "last_date": date}
                if ref.get("source_dataset") is not None:
                    group["source_dataset"] = ref.get("source_dataset")
            group["count"] += 1
            group["row_count"] += int(ref.get("row_count") or 0)
            group["first_date"] = min(group["first_date"], date)
            group["last_date"] = max(group["last_date"], date)
        if groups:
            stores[store] = [groups[k] for k in sorted(groups)]
    out["compact_schema"] = STORAGE_REFS_COMPACT_SCHEMA
    out["digest"] = digest
    out["ref_counts"] = {store: sum(g["count"] for g in stores.get(store, ())) + len(inline.get(store, ()))
                         for store in _STORAGE_REF_STORES.values()}
    out["stores"] = stores
    if inline:
        out["inline_refs"] = inline
    if unlisted:
        out["unlisted_ref_count"] = unlisted
    return out, True


class _LazyRef(dict):
    """A ref whose ``row_count`` is read from its partition file only when asked for."""

    def __missing__(self, key: str) -> Any:
        if key != "row_count":
            raise KeyError(key)
        count = _count_partition_rows(str(self["uri"]))
        self["row_count"] = count
        return count


def _count_partition_rows(uri: str) -> int:
    opener = gzip.open if uri.endswith(".gz") else open
    try:
        with opener(uri, "rb") as handle:  # type: ignore[operator]
            return sum(1 for line in handle if line.strip())
    except OSError:
        return 0


def expand_receipt_storage_refs(compact: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Rebuild the ref lists of a compact receipt from the partition files that exist now.

    Dates come from the store (directory listing inside the recorded first/last date); a partition
    removed since the receipt was written is simply absent. ``schema_hash`` is not rebuilt.
    """
    result: dict[str, list[dict[str, Any]]] = {key: [] for key in _STORAGE_REF_STORES}
    for key, store in _STORAGE_REF_STORES.items():
        for group in (compact.get("stores") or {}).get(store, ()):
            prefix, _, suffix = str(group["uri_pattern"]).partition("{date}")
            first, last = str(group["first_date"]), str(group["last_date"])
            parent, _, stem = prefix.rpartition("/")  # stem is the "date=" prefix of the directory
            try:
                names = sorted(os.listdir(parent or "."))
            except OSError:
                continue
            for name in names:
                if not name.startswith(stem):
                    continue
                date = name[len(stem):]
                if not _DATE_RE.match(date) or not first <= date <= last:
                    continue
                uri = f"{prefix}{date}{suffix}"
                if not os.path.exists(uri):
                    continue
                ref = _LazyRef({**group["fields"], "dataset": group.get("dataset"), "date": date, "uri": uri})
                if "source_dataset" in group:
                    ref["source_dataset"] = group["source_dataset"]
                if store == "feature":
                    ref["feature_as_of_time"] = date
                result[key].append(ref)
        result[key].extend(dict(r) for r in (compact.get("inline_refs") or {}).get(store, ()))
    return result


class LazyStorageRefs(dict):
    """Compact receipt ``storage_refs`` that still answers ``.get('normalized_refs')`` and friends.

    Serialises as the compact form only; the full lists are rebuilt from the store on first use.
    """

    def _expanded(self) -> dict[str, list[dict[str, Any]]]:
        cached = self.__dict__.get("_cache")
        if cached is None:
            cached = self.__dict__["_cache"] = expand_receipt_storage_refs(self)
        return cached

    def get(self, key: Any, default: Any = None) -> Any:
        if key in _STORAGE_REF_STORES and not dict.__contains__(self, key):
            return self._expanded()[key]
        return dict.get(self, key, default)

    def __missing__(self, key: Any) -> Any:
        if key in _STORAGE_REF_STORES:
            return self._expanded()[key]
        raise KeyError(key)

    def __contains__(self, key: Any) -> bool:
        return key in _STORAGE_REF_STORES or dict.__contains__(self, key)


def _wrap_storage_refs(refs: Mapping[str, Any]) -> dict[str, Any]:
    if refs.get("compact_schema") == STORAGE_REFS_COMPACT_SCHEMA:
        return LazyStorageRefs(refs)
    return dict(refs)


def compact_receipt_payload(payload: Mapping[str, Any]) -> tuple[Mapping[str, Any], bool]:
    """Receipt payload with counts and references only; idempotent; other fields untouched."""
    out = dict(payload)
    changed = False
    refs = payload.get("evidence_refs")
    if isinstance(refs, Mapping):
        compact, did = compact_receipt_evidence_refs(refs)
        if did:
            out["evidence_refs"], changed = dict(compact), True
    storage = payload.get("storage_refs")
    if isinstance(storage, Mapping):
        compact, did = compact_receipt_storage_refs(storage)
        if did:
            out["storage_refs"], changed = dict(compact), True
    return (out, True) if changed else (payload, False)


_TAIL_ID_RE = re.compile(rb'"record_id":"((?:[^"\\]|\\.)*)","record_type":"([a-z_]+)"')
# In sorted receipt payloads this field precedes evidence_refs. A nested
# created_at must never stand in for a missing receipt timestamp.
_CREATED_AT_RE = re.compile(rb'^\{"payload":\{(?:"connector_id":"(?:[^"\\]|\\.)*",)?"created_at":"([^"]+)"')
# fromisoformat alone normalizes malformed offsets such as +00:60.
_JOURNAL_TIME_RE = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d(?::?[0-5]\d)?)")


def _retention_instant(value: str | datetime) -> datetime | None:
    """Require an explicit zone before using a journal time to authorize deletion."""
    try:
        if isinstance(value, str):
            if not _JOURNAL_TIME_RE.fullmatch(value):
                return None
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if value.utcoffset() is None:
            return None
        return value.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def receipt_retention_days(default: int = DEFAULT_RECEIPT_RETENTION_DAYS) -> int:
    raw = os.getenv(RECEIPT_RETENTION_DAYS_ENV)
    try:
        return max(0, int(raw)) if raw not in (None, "") else default
    except ValueError:
        return default


def _env_int(name: str, default: int, minimum: int) -> int:
    raw = os.getenv(name)
    try:
        return max(minimum, int(raw)) if raw not in (None, "") else default
    except ValueError:
        return default


def receipt_backup_keep_days() -> int:
    return _env_int(RECEIPT_BACKUP_KEEP_DAYS_ENV, DEFAULT_RECEIPT_BACKUP_KEEP_DAYS, 1)


def rewrite_free_margin_bytes() -> int:
    return _env_int(REWRITE_FREE_MARGIN_BYTES_ENV, DEFAULT_REWRITE_FREE_MARGIN_BYTES, 0)


def journal_backup_path(journal: Path) -> Path:
    return journal.with_name(journal.name + RECEIPT_BACKUP_SUFFIX)


def journal_backup_info(journal: Path, *, keep_days: int | None = None) -> dict[str, Any] | None:
    """Size and expiry of the one backup next to ``journal`` (None when there is none).

    The backup's mtime is stamped when it is made (see ``keep_journal_backup``), so expiry is
    mtime plus the keep window.
    """
    backup = journal_backup_path(Path(journal))
    try:
        stat = backup.stat()
    except OSError:
        return None
    days = receipt_backup_keep_days() if keep_days is None else keep_days
    return {"path": str(backup), "bytes": stat.st_size, "keep_days": days,
            "created_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            "expires_at": datetime.fromtimestamp(stat.st_mtime + days * 86400, timezone.utc).isoformat(),
            "_expires_ts": stat.st_mtime + days * 86400}


def public_backup_info(info: dict[str, Any] | None) -> dict[str, Any] | None:
    return None if info is None else {k: v for k, v in info.items() if not k.startswith("_")}


def expire_journal_backup(journal: Path, *, now: datetime | None = None,
                          keep_days: int | None = None) -> bool:
    """Remove the backup only once its keep window has passed; True when it was removed."""
    info = journal_backup_info(journal, keep_days=keep_days)
    current = (now or datetime.now(timezone.utc)).timestamp()
    if info is None or current < info["_expires_ts"]:
        return False
    try:
        journal_backup_path(Path(journal)).unlink()
    except OSError:
        return False
    return True


def keep_journal_backup(journal: Path, *, bytes_needed: int, now: datetime | None = None,
                        keep_days: int | None = None) -> dict[str, Any]:
    """Hard-link ``journal`` as its backup before a rewrite replaces it (shared by service and script).

    Returns ``{"ok": True, "created": bool, "backup": info}``; ``created`` is False when an
    unexpired backup already exists, which is never replaced so the oldest complete copy
    survives the window. Fails closed (``ok`` False, readable ``reason``) when free disk is under
    ``bytes_needed`` plus the margin or the filesystem cannot hard link.
    """
    journal = Path(journal)
    current = now or datetime.now(timezone.utc)
    days = receipt_backup_keep_days() if keep_days is None else keep_days
    expire_journal_backup(journal, now=current, keep_days=days)
    try:
        free = shutil.disk_usage(journal.parent).free
    except OSError as exc:
        return {"ok": False, "reason": f"cannot read free disk space: {exc}"}
    margin = rewrite_free_margin_bytes()
    if free < bytes_needed + margin:
        return {"ok": False, "free_bytes": free, "reason": (
            f"free disk {free} bytes is below the {bytes_needed} bytes the rewrite may write plus the "
            f"{margin} byte margin; rewrite skipped, journal unchanged")}
    existing = journal_backup_info(journal, keep_days=days)
    if existing is not None:
        return {"ok": True, "created": False, "backup": public_backup_info(existing)}
    backup = journal_backup_path(journal)
    try:
        stamp = current.timestamp()
        os.utime(journal, (stamp, stamp))  # shared inode: creation time recorded before the link
        os.link(journal, backup)
    except OSError as exc:
        return {"ok": False, "reason": f"cannot keep a backup ({exc}); rewrite skipped, journal unchanged"}
    return {"ok": True, "created": True, "backup": public_backup_info(journal_backup_info(journal, keep_days=days))}


def discard_created_backup(journal: Path) -> None:
    try:
        journal_backup_path(Path(journal)).unlink()
    except OSError:
        pass


def _line_identity(line: bytes) -> tuple[str, str] | None:
    """(record_type, record_id) read from the tail of a sorted-key row without parsing it."""
    match = _TAIL_ID_RE.search(line[-400:])
    if match is None:
        return None
    return match.group(2).decode("ascii"), json.loads(b'"' + match.group(1) + b'"')


@dataclass
class JournalScan:
    """One streaming pass over a journal: what a rewrite must change. Holds ids only."""

    rows: int = 0
    bytes: int = 0
    oversize_receipt_lines: int = 0
    shrinkable_receipt_lines: int = 0
    receipts: int = 0
    drop_ids: frozenset[str] = frozenset()
    pinned_ids: frozenset[str] = frozenset()

    @property
    def needs_rewrite(self) -> bool:
        return bool(self.shrinkable_receipt_lines or self.drop_ids)

    def note_oversize(self, line: bytes) -> None:
        # Unknown large fields still warrant an alarm, but never a backup
        # and full journal copy. Use the very same transform as the writer.
        self.oversize_receipt_lines += 1
        if rewrite_journal_line(line, frozenset()) is not line:
            self.shrinkable_receipt_lines += 1


def scan_journal(
    path: Path,
    *,
    retention_days: int,
    now: datetime | None = None,
    extra_pinned_run_ids: Iterable[str] = (),
) -> JournalScan:
    """Stream ``path`` once; decide which receipt rows are past retention and unpinned.

    Pinned receipts (never dropped): referenced by a watermark, by a frontier item, by a run
    that is not terminal, the newest run of each connector, or named in ``extra_pinned_run_ids``
    (lineage). Parse only small non-receipt rows and over-budget receipts, one at a time.
    """
    scan = JournalScan()
    cutoff = _retention_instant(now or datetime.now(timezone.utc)) if retention_days > 0 else None
    if cutoff is not None:
        try:
            cutoff -= timedelta(days=retention_days)
        except OverflowError:
            # The window reaches before the earliest representable receipt.
            cutoff = None
    expired: set[str] = set()
    watermark_runs: dict[str, str | None] = {}
    frontier_runs: dict[str, str | None] = {}
    run_state: dict[str, tuple[str, datetime | None, str]] = {}
    try:
        handle = path.open("rb")
    except OSError:
        return scan
    with handle:
        while line := handle.readline():
            scan.rows += 1
            scan.bytes += len(line)
            ident = _line_identity(line) if line.endswith(b"\n") else None
            if ident is None:
                continue
            record_type, record_id = ident
            if record_type == "ingest_receipt":
                scan.receipts += 1
                if len(line) > RECEIPT_LINE_BUDGET_BYTES:
                    scan.note_oversize(line)
                if cutoff is not None:
                    match = _CREATED_AT_RE.match(line, 0, 4096)
                    stamp = _retention_instant(match.group(1).decode(errors="replace")) if match else None
                    # As in replay, the last receipt for this run wins.
                    if stamp is not None and stamp < cutoff:
                        expired.add(record_id)
                    else:
                        expired.discard(record_id)
                continue
            if len(line) > 256 * 1024:
                continue
            try:
                payload = json.loads(line).get("payload") or {}
            except ValueError:
                continue
            if record_type == "source_watermark":
                watermark_runs[record_id] = payload.get("last_ingest_run_id")
            elif record_type == "crawl_frontier_item":
                frontier_runs[record_id] = payload.get("ingest_run_id")
            elif record_type == "ingest_run":
                run_state[record_id] = (
                    str(payload.get("status") or ""), _retention_instant(str(payload.get("started_at") or "")),
                    str(payload.get("connector_id") or ""))
    pinned: set[str] = {str(v) for v in watermark_runs.values() if v}
    pinned.update(str(v) for v in frontier_runs.values() if v)
    pinned.update(str(v) for v in extra_pinned_run_ids if v)
    newest: dict[str, datetime] = {}
    for run_id, (status, started, connector) in run_state.items():
        if status not in {"completed", "failed", "rejected"} or started is None:
            pinned.add(run_id)
        if connector and started is not None and (connector not in newest or started > newest[connector]):
            newest[connector] = started
    # Protect every tied latest run, independent of row order or offset spelling.
    pinned.update(rid for rid, (_, started, connector) in run_state.items() if started == newest.get(connector))
    scan.pinned_ids = frozenset(pinned)
    expired.difference_update(pinned)
    scan.drop_ids = frozenset(expired)
    return scan


def scan_oversize_receipts(path: Path) -> JournalScan:
    """``scan_journal`` for the case where nothing can expire: only over-budget receipt rows matter.

    A row within the line budget needs no rewrite whatever its type, so no such row is parsed
    (replay parses it anyway). Count oversize rows and the subset that actually shrink.
    """
    scan = JournalScan()
    try:
        handle = path.open("rb")
    except OSError:
        return scan
    with handle:
        while line := handle.readline():
            if len(line) <= RECEIPT_LINE_BUDGET_BYTES or not line.endswith(b"\n"):
                continue
            ident = _line_identity(line)
            if ident is not None and ident[0] == "ingest_receipt":
                scan.note_oversize(line)
    return scan


def rewrite_journal_line(line: bytes, drop_ids: frozenset[str]) -> bytes | None:
    """The row to write for ``line``: None drops it, receipts are compacted, others are kept as is."""
    if b'"record_type":"ingest_receipt"' not in line[-400:] or not line.endswith(b"\n"):
        return line
    ident = _line_identity(line)
    if ident is not None and ident[1] in drop_ids:
        return None
    if len(line) <= RECEIPT_LINE_BUDGET_BYTES:
        return line
    try:
        entry = json.loads(line.decode("utf-8"))
        payload = entry.get("payload")
        if not isinstance(payload, Mapping):
            return line
        new_payload, _ = compact_receipt_payload(payload)
        row, _ = _receipt_row({**entry, "payload": new_payload})
    except (ValueError, AttributeError, TypeError):
        return line
    return row.encode("utf-8") if len(row) < len(line) else line


def _entry_line(entry: Mapping[str, Any]) -> str:
    return json.dumps(entry, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _receipt_row(entry: Mapping[str, Any]) -> tuple[str, Mapping[str, Any]]:
    """Budget the entire compact JSONL row, including the envelope and newline.

    JSON uses ASCII escapes, so the character count is the UTF-8 byte count.
    Prefer keeping expandable storage refs. If they cannot fit, retain their
    original digest and counts and explicitly account for omitted exceptions.
    """
    payload = entry["payload"]
    row = _entry_line(entry) + "\n"
    if len(row) <= RECEIPT_LINE_BUDGET_BYTES:
        return row, payload

    alternatives = []
    evidence = payload.get("evidence_refs")
    ids = evidence.get("evidence_bundle_ids") if isinstance(evidence, Mapping) else None
    if isinstance(ids, (list, tuple)) and ids:
        summary = dict(evidence)
        del summary["evidence_bundle_ids"]
        summary["evidence_bundle_id_count"] = len(ids)
        summary["evidence_bundle_ids_sha256"] = hashlib.sha256(
            json.dumps(ids, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        alternatives.append({**payload, "evidence_refs": summary})

    storage = payload.get("storage_refs")
    if isinstance(storage, Mapping) and storage.get("compact_schema") == STORAGE_REFS_COMPACT_SCHEMA:
        inline = storage.get("inline_refs")
        unlisted = storage.get("unlisted_ref_count", 0)
        if (isinstance(inline, Mapping) and inline and isinstance(unlisted, int)
                and all(isinstance(v, (list, tuple)) for v in inline.values())):
            counts = dict(storage)
            del counts["inline_refs"]
            counts["unlisted_ref_count"] = unlisted + sum(map(len, inline.values()))
            # Try omitting inline refs alone before summarizing both lists.
            for base in (payload, *alternatives):
                alternatives.append({**base, "storage_refs": counts})

    for candidate in alternatives:
        shorter = _entry_line({**entry, "payload": candidate}) + "\n"
        if len(shorter) <= RECEIPT_LINE_BUDGET_BYTES:
            return shorter, candidate
    # Other large fields remain intact and visible to the existing alarm.
    return row, payload


@dataclass(frozen=True)
class IngestReceipt:
    """Durable, secret-free result receipt for one governed source run."""

    ingest_run_id: str
    connector_id: str
    status: str
    trigger_type: str
    trace_id: str
    started_at: str
    finished_at: str | None
    raw_count: int
    normalized_count: int
    rejected_count: int
    watermark: str | None
    source_timestamp: str | None
    source_timestamp_status: str = "unknown"
    evidence_refs: Mapping[str, Any] = field(default_factory=dict)
    storage_refs: Mapping[str, Any] = field(default_factory=dict)
    typed_failure: Mapping[str, Any] | None = None
    created_at: str = field(default_factory=lambda: _utc_now())
    schema_version: str = "source_ingest_receipt.v1"

    def __post_init__(self) -> None:
        for field_name in ("ingest_run_id", "connector_id", "status", "trigger_type", "trace_id", "started_at"):
            if not str(getattr(self, field_name) or "").strip():
                raise SourceEvidenceError(f"receipt {field_name} is required")
        for field_name in ("raw_count", "normalized_count", "rejected_count"):
            if int(getattr(self, field_name)) < 0:
                raise SourceEvidenceError(f"receipt {field_name} must be >= 0")
        if self.source_timestamp_status not in {"valid", "missing", "invalid", "future", "unknown"}:
            raise SourceEvidenceError("receipt source_timestamp_status is invalid")
        object.__setattr__(self, "evidence_refs", dict(self.evidence_refs))
        object.__setattr__(self, "storage_refs", _wrap_storage_refs(self.storage_refs))
        if self.typed_failure is not None:
            object.__setattr__(self, "typed_failure", dict(self.typed_failure))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ingest_run_id": self.ingest_run_id,
            "connector_id": self.connector_id,
            "status": self.status,
            "trigger_type": self.trigger_type,
            "trace_id": self.trace_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "raw_count": self.raw_count,
            "normalized_count": self.normalized_count,
            "rejected_count": self.rejected_count,
            "watermark": self.watermark,
            "source_timestamp": self.source_timestamp,
            "source_timestamp_status": self.source_timestamp_status,
            "evidence_refs": dict(self.evidence_refs),
            "storage_refs": _wrap_storage_refs(self.storage_refs),
            "typed_failure": dict(self.typed_failure) if self.typed_failure is not None else None,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "IngestReceipt":
        return cls(
            ingest_run_id=str(data["ingest_run_id"]),
            connector_id=str(data["connector_id"]),
            status=str(data["status"]),
            trigger_type=str(data["trigger_type"]),
            trace_id=str(data["trace_id"]),
            started_at=str(data["started_at"]),
            finished_at=data.get("finished_at"),
            raw_count=int(data.get("raw_count") or 0),
            normalized_count=int(data.get("normalized_count") or 0),
            rejected_count=int(data.get("rejected_count") or 0),
            watermark=data.get("watermark"),
            source_timestamp=data.get("source_timestamp"),
            source_timestamp_status=str(
                data.get("source_timestamp_status")
                or ("valid" if data.get("source_timestamp") else "unknown")
            ),
            evidence_refs=dict(data.get("evidence_refs") or {}),
            storage_refs=_wrap_storage_refs(data.get("storage_refs") or {}),
            typed_failure=dict(data["typed_failure"]) if isinstance(data.get("typed_failure"), Mapping) else None,
            created_at=str(data.get("created_at") or _utc_now()),
            schema_version=str(data.get("schema_version") or "source_ingest_receipt.v1"),
        )


class JsonlIngestScheduleStore:
    """Append/replay store for ingest-run state and connector watermarks."""

    _live_by_path: ClassVar[dict[str, "weakref.ReferenceType[JsonlIngestScheduleStore]"]] = {}

    # One latest failure per connector hash, independent of frontier turnover.
    # Fixed-size digests keep the snapshot <=512 KiB even for hostile errors.
    FAILURE_REPEAT_MAX_CONNECTORS = 1024
    FAILURE_REPEAT_MAX_BYTES = 512 * 1024
    FAILURE_REPEAT_RETENTION_SECONDS = 30 * 86400

    @property
    def failure_repeat_path(self) -> Path:
        return self.path.with_suffix(self.path.suffix + ".failure_repeats.json")

    def _failure_repeats_unlocked(self) -> dict[str, Any]:
        try:
            with self.failure_repeat_path.open("rb") as handle:
                raw = handle.read(self.FAILURE_REPEAT_MAX_BYTES + 1)
        except FileNotFoundError:
            return {}
        if len(raw) > self.FAILURE_REPEAT_MAX_BYTES:
            raise SourceEvidenceError("failure repeat snapshot exceeds byte cap")
        return json.loads(raw)

    @staticmethod
    def _failure_key(value: Any) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    def failure_repeat_state(self, connector_id: str) -> dict[str, Any]:
        with exclusive_file_lock(self._lock_path, self._lock):
            return dict(self._failure_repeats_unlocked().get(self._failure_key(connector_id), {}))

    def _write_failure_repeats_unlocked(self, states: dict[str, Any]) -> None:
        payload = json.dumps(states, sort_keys=True, separators=(",", ":")).encode()
        if len(payload) > self.FAILURE_REPEAT_MAX_BYTES:
            raise SourceEvidenceError("failure repeat snapshot exceeds byte cap")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.failure_repeat_path.with_suffix(".json.tmp")
        try:
            with temporary.open("wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.failure_repeat_path)
            directory_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temporary.unlink(missing_ok=True)

    def clear_failure_repeat(self, connector_id: str) -> None:
        with exclusive_file_lock(self._lock_path, self._lock):
            states = self._failure_repeats_unlocked()
            if states.pop(self._failure_key(connector_id), None) is not None:
                self._write_failure_repeats_unlocked(states)

    def note_failure_repeat(
        self, connector_id: str, watermark: str | None, error: str, *,
        cadence_seconds: int, backoff_seconds: int,
    ) -> dict[str, Any]:
        with exclusive_file_lock(self._lock_path, self._lock):
            now = _parse_utc(_utc_now())
            states = {key: value for key, value in self._failure_repeats_unlocked().items()
                      if (now - _parse_utc(value["last_seen_at"])).total_seconds()
                      < self.FAILURE_REPEAT_RETENTION_SECONDS}
            key = self._failure_key(connector_id)
            fingerprint = self._failure_key([connector_id, watermark, error])
            previous = states.get(key, {})
            count = min(2**63 - 1, int(previous.get("count", 0)) + 1) if previous.get("fingerprint") == fingerprint else 1
            delay = min(max(1, cadence_seconds), max(0, backoff_seconds) * 2**min(count - 1, 32))
            state = {"fingerprint": fingerprint, "watermark_hash": self._failure_key(watermark),
                     "count": count, "last_seen_at": _utc_now(), "backoff_seconds": delay,
                     "next_retry_at": (now + timedelta(seconds=delay)).isoformat().replace("+00:00", "Z")}
            states.pop(key, None)
            if len(states) >= self.FAILURE_REPEAT_MAX_CONNECTORS:
                states.pop(min(states, key=lambda k: states[k]["last_seen_at"]))
            states[key] = state
            self._write_failure_repeats_unlocked(states)
            return state

    def failure_repeat_snapshot(self) -> dict[str, Any]:
        """One locked read of every connector's repeat state, for per-sweep reuse."""
        with exclusive_file_lock(self._lock_path, self._lock):
            return dict(self._failure_repeats_unlocked())

    def failure_retry_at_from_snapshot(
        self, snapshot: Mapping[str, Any], connector_id: str, watermark_value: str | None,
    ) -> str | None:
        state = snapshot.get(self._failure_key(connector_id)) or {}
        if state.get("watermark_hash") != self._failure_key(watermark_value):
            return None
        return state.get("next_retry_at")

    def failure_retry_at(self, connector_id: str) -> str | None:
        state = self.failure_repeat_state(connector_id)
        watermark = self.get_watermark(connector_id)
        if state.get("watermark_hash") != self._failure_key(watermark.value if watermark else None):
            return None
        return state.get("next_retry_at")

    def __init__(
        self,
        path: str | Path,
        *,
        retention_days: int | None = None,
        pinned_run_ids: Callable[[], Iterable[str]] | None = None,
    ) -> None:
        self.path = Path(path)
        # Receipts older than this many days expire unless a run, watermark, frontier item or
        # lineage (``pinned_run_ids``) still references them; 0 keeps every receipt.
        self.retention_days = receipt_retention_days() if retention_days is None else max(0, int(retention_days))
        self._pinned_run_ids = pinned_run_ids
        self._pin_state: dict[str, Any] | None = None
        self._last_retention_check = time.monotonic()
        self._growth_samples: deque[tuple[float, int]] = deque(maxlen=512)
        self._max_receipt_line = 0
        self._oversize_receipt_lines = 0
        self._lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self._lock = threading.RLock()
        self._runs: dict[str, IngestRun] = {}
        self._watermarks: dict[str, SourceWatermark] = {}
        self._frontier: dict[str, CrawlFrontierItem] = {}
        self._receipts: dict[str, IngestReceipt] = {}
        self._conn_runs: dict[str, dict[str, tuple[int, IngestRun]]] = {}
        self._conn_receipts: dict[str, dict[str, tuple[int, IngestReceipt]]] = {}
        self._conn_facts: dict[str, dict[str, Any]] = {}
        self._conn_seq = 0
        self._read_key: tuple[int, int, int] | None = (-1, -1, -1)
        self._read_offset = 0
        self._read_line_no = 0
        self._last_slim: dict[str, Any] | None = None
        self.reload()
        JsonlIngestScheduleStore._live_by_path[str(self.path)] = weakref.ref(self)

    def reload(self) -> None:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._slim_journal_unlocked()
            self._reload_unlocked(recover_incomplete=True)

    def _slim_journal_unlocked(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Crash-safe in-place rewrite: receipts become counts and references; old ones expire.

        One streaming scan decides what changes (shrinkable over-budget receipts, receipt rows
        past ``retention_days`` that no run, watermark, frontier item or lineage pin references).
        With nothing to expire the scan looks only at over-budget rows (``scan_oversize_receipts``).
        Nothing to change: the journal is not touched. Otherwise the journal streams to a sibling
        temp file, fsyncs, then atomically replaces the journal. Every state on disk (old file,
        temp file, new file) is a readable journal; a leftover temp from a crash is discarded.
        Every non-receipt row is preserved byte for byte. A failed rewrite leaves the journal
        untouched (replay still compacts in memory).
        """
        tmp = self.path.with_name(self.path.name + ".slim.tmp")
        stats = {"rewritten": False, "rows": 0, "slimmed_rows": 0, "expired_rows": 0,
                 "bytes_before": 0, "bytes_after": 0}
        try:
            tmp.unlink()
        except OSError:
            pass
        current = now or datetime.now(timezone.utc)
        expire_journal_backup(self.path, now=current)
        try:
            size = self.path.stat().st_size
        except OSError:
            return stats
        if size == 0:
            return stats
        pins: tuple[str, ...] = ()
        retention_days = self.retention_days
        if self._pinned_run_ids:
            try:
                pins = tuple(self._pinned_run_ids() or ())
                self._pin_state = {"resolved": True, "pinned_run_id_count": len(pins)}
            except Exception as exc:  # noqa: BLE001 - unresolved pins: this run drops nothing (fail closed)
                retention_days = 0
                reason = f"{type(exc).__name__}: {exc}"[:300]
                self._pin_state = {"resolved": False, "reason": reason, "retention_dropped_nothing": True}
                stats["pin_source"] = self._pin_state
                logger.warning("ingest receipt retention drops nothing this run: pin references unresolved (%s)", reason)
        if retention_days > 0:
            scan = scan_journal(self.path, retention_days=retention_days, now=now, extra_pinned_run_ids=pins)
        else:
            scan = scan_oversize_receipts(self.path)
        stats["bytes_before"] = size
        if not scan.needs_rewrite:
            stats["bytes_after"] = size
            return stats
        # What this start will do, readable before anything is replaced (health payload and log).
        plan = {"receipts_to_compact": scan.shrinkable_receipt_lines, "receipts_to_drop_by_retention": len(scan.drop_ids),
                "bytes_before": size, "bytes_after": None}
        stats["plan"] = plan
        # Space needed: the new file (at most the old size); the backup is a hard link and adds none now.
        gate = keep_journal_backup(self.path, bytes_needed=size, now=current)
        if not gate["ok"]:
            stats["skipped_reason"] = gate["reason"]
            logger.warning("ingest receipt journal rewrite skipped: %s (plan=%s)", gate["reason"], plan)
            self._last_slim = stats
            return stats
        created = bool(gate["created"])
        slimmed = expired = 0
        try:
            with self.path.open("rb") as src, tmp.open("wb") as dst:
                while line := src.readline():
                    out = rewrite_journal_line(line, scan.drop_ids)
                    if out is None:
                        expired += 1
                        continue
                    if out is not line:
                        slimmed += 1
                    dst.write(out)
                    stats["rows"] += 1
                dst.flush()
                os.fsync(dst.fileno())
                plan["bytes_after"] = dst.tell()
            logger.info(
                "ingest receipt journal rewrite: compact %s receipts, drop %s by retention, %s -> %s bytes; "
                "previous file kept as %s", plan["receipts_to_compact"], plan["receipts_to_drop_by_retention"],
                size, plan["bytes_after"], journal_backup_path(self.path))
            os.replace(tmp, self.path)
            directory_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
            if created and self.path.stat().st_size == size:
                discard_created_backup(self.path)  # journal untouched: no need to hold a copy
            return stats
        stats.update(rewritten=True, slimmed_rows=slimmed, expired_rows=expired,
                     bytes_after=self.path.stat().st_size, backup_created=created)
        self._last_slim = stats
        self._growth_samples.clear()
        return stats

    def enforce_retention_unlocked(self, *, now: datetime | None = None) -> dict[str, Any]:
        stats = self._slim_journal_unlocked(now=now)
        self._last_retention_check = time.monotonic()
        if stats["rewritten"]:
            self._reload_unlocked(recover_incomplete=False)
        return stats

    def enforce_retention(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Apply receipt retention now (also done on start and once a day on the write path)."""
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            stats = self._slim_journal_unlocked(now=now)
            self._last_retention_check = time.monotonic()
            if stats["rewritten"]:
                self._reload_unlocked(recover_incomplete=False)
            return stats

    @classmethod
    def journal_stats_for_path(cls, path: str | Path) -> dict[str, Any]:
        """``journal_stats`` of the live store for ``path`` without touching a runtime store handle.

        Readiness probes must not replay or call stores; this reads one stat and counters.
        """
        live = cls._live_by_path.get(str(Path(path)))
        store = live() if live is not None else None
        if store is not None:
            return store.journal_stats()
        try:
            size = Path(path).stat().st_size
        except OSError:
            size = 0
        return {"journal_bytes": size, "journal_lines": None, "receipt_count": None, "run_count": None,
                "warn_bytes": JOURNAL_WARN_BYTES,
                "warning": "ingest_schedule_journal_large" if size >= JOURNAL_WARN_BYTES else None,
                "receipt_line_budget_bytes": RECEIPT_LINE_BUDGET_BYTES, "alarms": [],
                "rewrite_backup": public_backup_info(journal_backup_info(Path(path)))}

    def journal_stats(self) -> dict[str, Any]:
        """Journal size and receipt count readback; no replay, no file scan."""
        try:
            size = self.path.stat().st_size
        except OSError:
            size = 0
        self._sample_growth(size)
        growth = self._growth_last_hour(size)
        alarms = []
        if self._oversize_receipt_lines:
            alarms.append("ingest_receipt_line_over_16kb")
        if growth > JOURNAL_GROWTH_ALARM_BYTES_PER_HOUR:
            alarms.append("ingest_schedule_journal_growth_over_5mb_per_hour")
        stats: dict[str, Any] = {
            "journal_bytes": size,
            "journal_lines": self._read_line_no,
            "receipt_count": len(self._receipts),
            "run_count": len(self._runs),
            "warn_bytes": JOURNAL_WARN_BYTES,
            "warning": "ingest_schedule_journal_large" if size >= JOURNAL_WARN_BYTES else None,
            "receipt_line_budget_bytes": RECEIPT_LINE_BUDGET_BYTES,
            "max_receipt_line_bytes": self._max_receipt_line,
            "receipt_lines_over_budget": self._oversize_receipt_lines,
            "growth_bytes_last_hour": growth,
            "growth_alarm_bytes_per_hour": JOURNAL_GROWTH_ALARM_BYTES_PER_HOUR,
            "retention_days": self.retention_days,
            "alarms": alarms,
            "rewrite_backup": public_backup_info(journal_backup_info(self.path)),
        }
        if self._last_slim:
            stats["last_slim_rewrite"] = dict(self._last_slim)
        if self._pinned_run_ids is not None:
            stats["receipt_pin_source"] = dict(self._pin_state or {"resolved": None, "reason": "not evaluated yet: no receipt journal to sweep"})
        return stats

    def _sample_growth(self, size: int) -> None:
        now = time.monotonic()
        if not self._growth_samples or now - self._growth_samples[-1][0] >= 30:
            self._growth_samples.append((now, size))

    def _growth_last_hour(self, size: int) -> int:
        now = time.monotonic()
        window = [(t, b) for t, b in self._growth_samples if now - t <= 3600]
        return max(0, size - window[0][1]) if window else 0

    def _stat_key(self) -> tuple[int, int, int] | None:
        try:
            stat = self.path.stat()
            return (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        except OSError:
            return None

    def _reload_if_changed_unlocked(self) -> None:
        """Catch up under the transaction lock only when the journal changed."""
        if self._stat_key() != self._read_key:
            self._reload_unlocked(recover_incomplete=False)

    def _reload_unlocked(self, *, recover_incomplete: bool) -> None:
        key = self._stat_key()
        # Append-only growth of the same inode preserves the consumed prefix.
        # Explicit reload/startup, replacement, shrink, and same-size rewrites
        # must rebuild all four projections instead.
        if (
            recover_incomplete
            or key is None
            or self._read_key is None
            or key[0] != self._read_key[0]
            or key[1] < self._read_key[1]
            or (key != self._read_key and key[1] == self._read_key[1])
        ):
            self._runs = {}
            self._watermarks = {}
            self._frontier = {}
            self._receipts = {}
            self._conn_runs = {}
            self._conn_receipts = {}
            self._conn_facts = {}
            self._conn_seq = 0
            self._read_offset = 0
            self._read_line_no = 0
            self._read_key = None
            self._max_receipt_line = 0
            self._oversize_receipt_lines = 0
        if key is not None:
            # Binary offsets remain correct even if a writer stops within a
            # multibyte character. Only newline-terminated rows are consumed.
            with self.path.open("rb") as handle:
                handle.seek(self._read_offset)
                while line := handle.readline():
                    if not line.endswith(b"\n"):
                        break
                    self._apply_line_unlocked(line, self._read_line_no + 1)
                    self._read_offset = handle.tell()
                    self._read_line_no += 1
        self._read_key = key
        if recover_incomplete:
            self._recover_incomplete_receipts()

    def _apply_line_unlocked(self, line: bytes, line_no: int) -> None:
        if not line.strip():
            return
        try:
            entry = json.loads(line.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise SourceEvidenceError(f"Invalid ingest schedule JSONL at {self.path}:{line_no}: {exc.msg}") from exc
        record_type = str(entry.get("record_type") or "")
        payload = entry.get("payload")
        if not isinstance(payload, Mapping):
            raise SourceEvidenceError(f"Invalid ingest schedule payload at {self.path}:{line_no}")
        if record_type == "ingest_run":
            run = IngestRun.from_dict(payload)
            self._put_run_unlocked(run)
        elif record_type == "source_watermark":
            watermark = SourceWatermark.from_dict(payload)
            self._watermarks[watermark.connector_id] = watermark
        elif record_type == "crawl_frontier_item":
            item = CrawlFrontierItem.from_dict(payload)
            self._frontier[item.frontier_id] = item
        elif record_type == "ingest_receipt":
            self._note_receipt_line(len(line))
            payload, _ = compact_receipt_payload(payload)
            if len(line) > RECEIPT_LINE_BUDGET_BYTES:
                # A low-space gate may have left the original row on disk.
                _, payload = _receipt_row({**entry, "payload": payload})
            receipt = IngestReceipt.from_dict(payload)
            self._put_receipt_unlocked(receipt)
        else:
            raise SourceEvidenceError(f"Unsupported ingest schedule record: {record_type or '<missing>'}")

    def _put_run_unlocked(self, run: IngestRun) -> None:
        self._runs[run.ingest_run_id] = run
        index = self._conn_runs.setdefault(run.connector_id, {})
        if run.ingest_run_id in index:
            seq = index[run.ingest_run_id][0]
            index[run.ingest_run_id] = (seq, run)
        else:
            self._conn_seq += 1
            seq = self._conn_seq
            index[run.ingest_run_id] = (seq, run)
        self._note_run_fact_unlocked(run, seq)

    def _put_receipt_unlocked(self, receipt: IngestReceipt) -> None:
        self._receipts[receipt.ingest_run_id] = receipt
        index = self._conn_receipts.setdefault(receipt.connector_id, {})
        if receipt.ingest_run_id in index:
            seq = index[receipt.ingest_run_id][0]
            index[receipt.ingest_run_id] = (seq, receipt)
        else:
            self._conn_seq += 1
            seq = self._conn_seq
            index[receipt.ingest_run_id] = (seq, receipt)
        self._note_receipt_fact_unlocked(receipt, seq)

    # Maintained per-connector freshness winners (latest run, latest receipt, latest completed
    # receipt, latest typed-failure receipt).  Updated in O(1) per journal row; a winner that is
    # replaced by a row that no longer outranks it marks the connector dirty and the next read
    # rebuilds it once from that connector's own index.
    _FACT_SLOTS = ("latest_receipt", "latest_success", "latest_failed")

    @staticmethod
    def _run_fact_key(run: IngestRun, seq: int) -> tuple[Any, ...]:
        from .pipeline import _parse_utc_datetime

        at = (
            _parse_utc_datetime(getattr(run, "finished_at", None))
            or _parse_utc_datetime(getattr(run, "started_at", None))
            or datetime.min.replace(tzinfo=timezone.utc)
        )
        return (at, seq)

    def _receipt_fact_key(self, receipt: IngestReceipt, seq: int) -> tuple[Any, ...]:
        # Mirrors runtime._ordered_run_receipts: ties resolve by durable run position, with
        # receipt-only rows (no run) before run-backed rows, then by run id.
        ts = receipt.finished_at or receipt.started_at
        run_entry = self._conn_runs.get(receipt.connector_id, {}).get(receipt.ingest_run_id)
        if run_entry is not None:
            return (ts, run_entry[0], receipt.ingest_run_id)
        return (ts, -1, receipt.ingest_run_id)

    @staticmethod
    def _receipt_qualifies(slot: str, receipt: IngestReceipt) -> bool:
        if slot == "latest_success":
            return receipt.status == "completed"
        if slot == "latest_failed":
            return receipt.typed_failure is not None
        return True

    def _facts_for(self, connector_id: str) -> dict[str, Any]:
        return self._conn_facts.setdefault(connector_id, {"dirty": False})

    # Each slot keeps a short ascending candidate list (bounded by _FACT_DEPTH) so a normal
    # demotion -- a completed receipt replaced by a failed one after a watermark failure --
    # falls back to the previous winner without rebuilding from the whole connector history.
    _FACT_DEPTH = 4

    def _note_receipt_fact_unlocked(self, receipt: IngestReceipt, seq: int) -> None:
        facts = self._facts_for(receipt.connector_id)
        if facts["dirty"]:
            return
        key = self._receipt_fact_key(receipt, seq)
        for slot in self._FACT_SLOTS:
            entry = facts.setdefault(slot, {"items": [], "truncated": False})
            items = entry["items"]
            existing = next((i for i, h in enumerate(items) if h[1].ingest_run_id == receipt.ingest_run_id), None)
            if existing is not None:
                old_key = items[existing][0]
                del items[existing]
                if not self._receipt_qualifies(slot, receipt):
                    if not items and entry["truncated"]:
                        facts["dirty"] = True
                        return
                    continue
                if key < old_key and entry["truncated"]:
                    facts["dirty"] = True
                    return
            elif not self._receipt_qualifies(slot, receipt):
                continue
            elif entry["truncated"] and items and key < items[0][0]:
                continue
            items.append((key, receipt))
            items.sort(key=lambda h: h[0])
            if len(items) > self._FACT_DEPTH:
                del items[0]
                entry["truncated"] = True

    def _note_run_fact_unlocked(self, run: IngestRun, seq: int) -> None:
        facts = self._facts_for(run.connector_id)
        if facts["dirty"]:
            return
        # A run arriving after its receipt re-keys that receipt (run-backed rows sort earlier).
        for slot in self._FACT_SLOTS:
            for held_key, held in facts.get(slot, {"items": []})["items"]:
                if held.ingest_run_id == run.ingest_run_id and self._receipt_fact_key(held, 0) != held_key:
                    facts["dirty"] = True
                    return
        key = self._run_fact_key(run, seq)
        holder = facts.get("latest_run")
        if holder is not None and holder[1].ingest_run_id == run.ingest_run_id:
            if key >= holder[0]:
                facts["latest_run"] = (key, run)
            else:
                facts["dirty"] = True
        elif holder is None or key > holder[0]:
            facts["latest_run"] = (key, run)

    def _rebuild_facts_unlocked(self, connector_id: str) -> dict[str, Any]:
        facts: dict[str, Any] = {"dirty": False}
        self._conn_facts[connector_id] = facts
        for seq, run in self._conn_runs.get(connector_id, {}).values():
            self._note_run_fact_unlocked(run, seq)
        for seq, receipt in self._conn_receipts.get(connector_id, {}).values():
            self._note_receipt_fact_unlocked(receipt, seq)
        return facts

    def _note_receipt_line(self, size: int) -> None:
        self._max_receipt_line = max(self._max_receipt_line, size)
        if size > RECEIPT_LINE_BUDGET_BYTES:
            self._oversize_receipt_lines += 1

    def _recover_incomplete_receipts(self) -> list[IngestReceipt]:
        """Durably terminalize receipts stranded by a post-processing crash.

        A ``processing`` receipt is written only after the scheduler has made
        the ingest run terminal.  Seeing that pair during replay therefore
        proves that post-processing did not publish its final receipt.  Append
        a secret-free typed failure before exposing the reloaded store so a
        restart cannot leave completed run truth paired with a permanently
        nonterminal receipt.
        """

        recovered: list[IngestReceipt] = []
        for ingest_run_id, receipt in list(self._receipts.items()):
            run = self._runs.get(ingest_run_id)
            if receipt.status != "processing" or run is None or run.status != IngestRunStatus.COMPLETED:
                continue
            run_payload = run.to_dict()
            terminal_receipt = IngestReceipt(
                ingest_run_id=receipt.ingest_run_id,
                connector_id=receipt.connector_id,
                status="failed",
                trigger_type=receipt.trigger_type,
                trace_id=receipt.trace_id,
                started_at=receipt.started_at,
                finished_at=run_payload.get("finished_at") or receipt.finished_at,
                raw_count=receipt.raw_count,
                normalized_count=receipt.normalized_count,
                rejected_count=receipt.rejected_count,
                watermark=receipt.watermark,
                source_timestamp=receipt.source_timestamp,
                source_timestamp_status=receipt.source_timestamp_status,
                evidence_refs=receipt.evidence_refs,
                storage_refs=receipt.storage_refs,
                typed_failure={
                    "schema_version": "source_ingest_typed_failure.v1",
                    "category": "persistence",
                    "code": "post_processing_interrupted",
                    "error_type": "IncompleteReceiptRecovered",
                    "retryable": True,
                    "stage": "restart_recovery",
                },
            )
            recovered.append(self._append_receipt_unlocked(terminal_receipt))
        return recovered

    def upsert_run(self, run: IngestRun) -> IngestRun:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            self._append("ingest_run", run.ingest_run_id, run.to_dict())
            self._put_run_unlocked(run)
            return run

    def update_watermark(self, watermark: SourceWatermark) -> SourceWatermark:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            self._append("source_watermark", watermark.connector_id, watermark.to_dict())
            self._watermarks[watermark.connector_id] = watermark
            return watermark

    def get_run(self, ingest_run_id: str) -> IngestRun | None:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            return self._runs.get(ingest_run_id)

    def run_follows(self, connector_id: str, earlier_run_id: str, later_run_id: str) -> bool:
        """Compare durable run admission order, including within one clock second."""
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            runs = self._conn_runs.get(connector_id, {})
            earlier = runs.get(earlier_run_id)
            later = runs.get(later_run_id)
            return earlier is not None and later is not None and later[0] > earlier[0]

    def get_job(self, ingest_run_id: str) -> tuple[IngestRun | None, IngestReceipt | None]:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            run = self._runs.get(ingest_run_id)
            if run is None:
                return None, None
            return run, self._receipts.get(ingest_run_id)

    def list_runs(self) -> list[IngestRun]:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            return list(self._runs.values())

    def list_runs_page(
        self,
        *,
        statuses: frozenset[str] | None = None,
        limit: int,
        offset: int = 0,
    ) -> tuple[list[IngestRun], list[IngestReceipt], int]:
        """Bounded run listing: newest first, optional status filter, one journal replay.

        Returns ``(runs_page, receipts_for_those_runs, total_matching)`` so a
        caller never has to materialise every run and receipt.
        """
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            runs = list(self._runs.values())
            if statuses:
                runs = [run for run in runs if str(getattr(run.status, "value", run.status)).lower() in statuses]
            run_positions = {run_id: pos for pos, run_id in enumerate(self._runs)}
            runs.sort(
                key=lambda run: (str(run.started_at), run_positions[run.ingest_run_id]),
                reverse=True,
            )
            total = len(runs)
            page = runs[offset : offset + limit]
            receipts = [self._receipts[run.ingest_run_id] for run in page if run.ingest_run_id in self._receipts]
            return page, receipts, total

    def _append_receipt_unlocked(self, receipt: IngestReceipt) -> IngestReceipt:
        payload = receipt.to_dict()
        persisted = self._append("ingest_receipt", receipt.ingest_run_id, payload)
        if persisted is not payload:
            receipt = replace(receipt, evidence_refs=persisted["evidence_refs"], storage_refs=persisted["storage_refs"])
        self._put_receipt_unlocked(receipt)
        return receipt

    def upsert_receipt(self, receipt: IngestReceipt) -> IngestReceipt:
        # The durable receipt carries references, never snapshot bodies; the caller
        # keeps its own full batch. Memory and journal hold the identical slim form.
        compact_refs, changed = compact_receipt_evidence_refs(receipt.evidence_refs)
        if changed:
            receipt = replace(receipt, evidence_refs=dict(compact_refs))
        compact_storage, storage_changed = compact_receipt_storage_refs(receipt.storage_refs)
        if storage_changed:
            receipt = replace(receipt, storage_refs=dict(compact_storage))
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            receipt = self._append_receipt_unlocked(receipt)
            if self.retention_days and time.monotonic() - self._last_retention_check > 86400:
                self.enforce_retention_unlocked()
            return receipt

    def get_receipt(self, ingest_run_id: str) -> IngestReceipt | None:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            return self._receipts.get(ingest_run_id)

    def _sort_receipts_unlocked(self, receipts: Iterable[IngestReceipt]) -> list[IngestReceipt]:
        """Order by timestamp; ties by durable run position, then receipt position, then id."""
        run_positions = {run_id: pos for pos, run_id in enumerate(self._runs)}
        receipt_positions = {run_id: pos for pos, run_id in enumerate(self._receipts)}

        def key(receipt: IngestReceipt) -> tuple[Any, ...]:
            ts = receipt.finished_at or receipt.started_at
            run_pos = run_positions.get(receipt.ingest_run_id)
            if run_pos is not None:
                return (ts, 0, run_pos, receipt.ingest_run_id)
            return (ts, 1, receipt_positions.get(receipt.ingest_run_id, 0), receipt.ingest_run_id)

        return sorted(receipts, key=key)

    def list_receipts(self, *, connector_id: str | None = None) -> list[IngestReceipt]:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            receipts = list(self._receipts.values())
            if connector_id is not None:
                receipts = [receipt for receipt in receipts if receipt.connector_id == connector_id]
            return self._sort_receipts_unlocked(receipts)

    def read_freshness_snapshot(self) -> dict[str, Any]:
        """Read all freshness inputs from one replay of the durable journal.

        Health aggregation is fleet-wide. Calling the point lookup methods for
        every connector replays the same JSONL file once per lookup and turns a
        linear read into connector-count multiplied by journal-size work. This
        snapshot keeps the existing cross-process refresh semantics while
        giving callers one immutable-by-convention view to aggregate.
        """

        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            receipts = self._sort_receipts_unlocked(self._receipts.values())
            return {
                "runs": tuple(self._runs.values()),
                "receipts": tuple(receipts),
                "watermarks": dict(self._watermarks),
            }

    def read_connector_freshness_snapshot(self, connector_id: str) -> dict[str, Any]:
        """Freshness inputs for one connector, bounded by that connector's own history.

        Per-connector indexes are maintained incrementally with the journal tail, so cost does
        not grow with unrelated connectors' runs or receipts. Ordering matches
        ``_sort_receipts_unlocked`` using the global arrival sequence stored at first insert.
        """

        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            run_index = self._conn_runs.get(connector_id, {})
            receipt_index = self._conn_receipts.get(connector_id, {})
            runs = tuple(run for _, run in run_index.values())

            def key(item: tuple[int, IngestReceipt]) -> tuple[Any, ...]:
                seq, receipt = item
                ts = receipt.finished_at or receipt.started_at
                run_entry = run_index.get(receipt.ingest_run_id)
                if run_entry is not None:
                    return (ts, 0, run_entry[0], receipt.ingest_run_id)
                return (ts, 1, seq, receipt.ingest_run_id)

            receipts = tuple(receipt for _, receipt in sorted(receipt_index.values(), key=key))
            return {
                "runs": runs,
                "receipts": receipts,
                "watermarks": {connector_id: self._watermarks[connector_id]} if connector_id in self._watermarks else {},
            }

    def read_connector_latest_freshness_facts(self, connector_id: str) -> dict[str, Any]:
        """Freshness inputs for one connector from maintained winners: O(1) in stored history.

        Returns the latest run and the (at most three) distinct receipts the freshness rule reads
        -- latest, latest completed, latest typed-failure -- in the same order as the full
        snapshot, so ``receipts[-1]`` and the reversed scans pick the same rows.
        """

        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            facts = self._conn_facts.get(connector_id)
            if facts is None or facts["dirty"]:
                facts = self._rebuild_facts_unlocked(connector_id)
            picked = {}
            for slot in self._FACT_SLOTS:
                items = facts.get(slot, {"items": []})["items"]
                if items:
                    holder = items[-1]
                    picked[holder[1].ingest_run_id] = holder
            receipts = tuple(r for _, r in sorted(picked.values(), key=lambda h: h[0]))
            run_holder = facts.get("latest_run")
            return {
                "runs": (run_holder[1],) if run_holder is not None else (),
                "receipts": receipts,
                "watermarks": {connector_id: self._watermarks[connector_id]} if connector_id in self._watermarks else {},
            }

    def get_watermark(self, connector_id: str) -> SourceWatermark | None:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            return self._watermarks.get(connector_id)

    def enqueue_frontier(
        self,
        *,
        connector_id: str,
        trigger_type: str = "scheduled",
        trace_id: str | None = None,
        max_attempts: int = 2,
        available_at: str | None = None,
        job_parameters: Mapping[str, Any] | None = None,
    ) -> CrawlFrontierItem:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            for item in self._frontier.values():
                if (
                    item.connector_id == connector_id
                    and item.status in {"queued", "running", "retry"}
                    and dict(item.job_parameters) == dict(job_parameters or {})
                ):
                    return item
            item = CrawlFrontierItem.new(
                connector_id=connector_id,
                trigger_type=trigger_type,
                trace_id=trace_id,
                max_attempts=max_attempts,
                available_at=available_at,
                job_parameters=job_parameters,
            )
            self._append("crawl_frontier_item", item.frontier_id, item.to_dict())
            self._frontier[item.frontier_id] = item
            return item

    def list_frontier(self, status: str | None = None) -> list[CrawlFrontierItem]:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            return self._list_frontier_unlocked(status=status)

    def _list_frontier_unlocked(self, status: str | None = None) -> list[CrawlFrontierItem]:
        items = list(self._frontier.values())
        if status:
            items = [item for item in items if item.status == status]
        return sorted(items, key=lambda item: (item.available_at or item.created_at, item.frontier_id))

    def get_frontier(self, frontier_id: str) -> CrawlFrontierItem | None:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            return self._frontier.get(frontier_id)

    def claim_due_frontier(
        self,
        *,
        limit: int,
        now: str | None = None,
        connector_ids: Iterable[str] | None = None,
    ) -> list[CrawlFrontierItem]:
        if limit < 1:
            raise SourceEvidenceError("frontier claim limit must be >= 1")
        allowed_connector_ids = (
            None
            if connector_ids is None
            else {str(connector_id).strip() for connector_id in connector_ids if str(connector_id).strip()}
        )
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            claimed: list[CrawlFrontierItem] = []
            now_dt = _parse_utc(now or _utc_now())
            for item in self._list_frontier_unlocked():
                if len(claimed) >= limit:
                    break
                if item.status not in {"queued", "retry"}:
                    continue
                if allowed_connector_ids is not None and item.connector_id not in allowed_connector_ids:
                    continue
                if item.available_at and _parse_utc(item.available_at) > now_dt:
                    continue
                claimed_item = self._claimed_frontier(item)
                self._append("crawl_frontier_item", claimed_item.frontier_id, claimed_item.to_dict())
                self._frontier[item.frontier_id] = claimed_item
                claimed.append(claimed_item)
            return claimed

    def claim_frontier(self, frontier_id: str, *, now: str | None = None) -> CrawlFrontierItem:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            item = self._require_frontier(frontier_id)
            if item.status not in {"queued", "retry"}:
                raise SourceEvidenceError(f"frontier item is not claimable: {frontier_id} status={item.status}")
            now_dt = _parse_utc(now or _utc_now())
            if item.available_at and _parse_utc(item.available_at) > now_dt:
                raise SourceEvidenceError(f"frontier item is not yet available: {frontier_id}")
            claimed_item = self._claimed_frontier(item)
            self._append("crawl_frontier_item", claimed_item.frontier_id, claimed_item.to_dict())
            self._frontier[item.frontier_id] = claimed_item
            return claimed_item

    def _claimed_frontier(self, item: CrawlFrontierItem) -> CrawlFrontierItem:
        watermark = self._watermarks.get(item.connector_id)
        return CrawlFrontierItem(
            **{
                **item.to_dict(),
                "status": "running",
                "attempts": item.attempts + 1,
                "starting_watermark_hash": self._failure_key(watermark.value if watermark else None),
                "updated_at": _utc_now(),
            }
        )

    def complete_frontier(self, frontier_id: str, *, ingest_run_id: str) -> CrawlFrontierItem:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            item = self._require_frontier(frontier_id)
            updated = CrawlFrontierItem(
                **{
                    **item.to_dict(),
                    "status": "done",
                    "available_at": None,
                    "last_error": None,
                    "ingest_run_id": ingest_run_id,
                    "updated_at": _utc_now(),
                }
            )
            self._append("crawl_frontier_item", frontier_id, updated.to_dict())
            self._frontier[frontier_id] = updated
            return updated

    def replay_frontier(
        self,
        frontier_id: str,
        *,
        trace_id: str | None = None,
        trigger_type: str = "dlq_replay",
        available_at: str | None = None,
    ) -> CrawlFrontierItem:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            item = self._require_frontier(frontier_id)
            if item.status not in {"failed", "retry"}:
                raise SourceEvidenceError(f"frontier item is not replayable: {frontier_id} status={item.status}")
            updated = CrawlFrontierItem(
                **{
                    **item.to_dict(),
                    "status": "retry",
                    "trigger_type": trigger_type,
                    "trace_id": trace_id or item.trace_id,
                    "max_attempts": max(item.max_attempts, item.attempts + 1),
                    "available_at": available_at or _utc_now(),
                    "last_error": None,
                    "updated_at": _utc_now(),
                }
            )
            self._append("crawl_frontier_item", frontier_id, updated.to_dict())
            self._frontier[frontier_id] = updated
            return updated

    def fail_frontier(
        self,
        frontier_id: str,
        *,
        error: str,
        backoff_seconds: int,
        ingest_run_id: str | None = None,
    ) -> CrawlFrontierItem:
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            item = self._require_frontier(frontier_id)
            terminal = item.attempts >= item.max_attempts
            updated = CrawlFrontierItem(
                **{
                    **item.to_dict(),
                    "status": "failed" if terminal else "retry",
                    "available_at": None if terminal else _utc_after(backoff_seconds),
                    "last_error": error,
                    "ingest_run_id": ingest_run_id or item.ingest_run_id,
                    "updated_at": _utc_now(),
                }
            )
            self._append("crawl_frontier_item", frontier_id, updated.to_dict())
            self._frontier[frontier_id] = updated
            return updated

    def recover_stale_running(
        self,
        *,
        timeout_seconds: int,
        now: str | None = None,
    ) -> list[CrawlFrontierItem]:
        """Durably fence crash-stranded running work before scheduling again."""

        if timeout_seconds < 1:
            raise SourceEvidenceError("frontier running timeout must be >= 1")
        with exclusive_file_lock(self._lock_path, self._lock):
            self._reload_if_changed_unlocked()
            now_value = now or _utc_now()
            now_dt = _parse_utc(now_value)
            recovered: list[CrawlFrontierItem] = []
            for item in self._list_frontier_unlocked(status="running"):
                if (now_dt - _parse_utc(item.updated_at)).total_seconds() < timeout_seconds:
                    continue
                terminal = item.attempts >= item.max_attempts
                updated = CrawlFrontierItem(
                    **{
                        **item.to_dict(),
                        "status": "failed" if terminal else "retry",
                        "available_at": None if terminal else now_value,
                        "last_error": "stale running frontier recovered after worker restart",
                        "updated_at": now_value,
                    }
                )
                self._append("crawl_frontier_item", item.frontier_id, updated.to_dict())
                self._frontier[item.frontier_id] = updated
                recovered.append(updated)
            return recovered

    def _require_frontier(self, frontier_id: str) -> CrawlFrontierItem:
        item = self._frontier.get(frontier_id)
        if item is None:
            raise SourceEvidenceError(f"Unknown crawl frontier item: {frontier_id}")
        return item

    def _append(self, record_type: str, record_id: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        if self._read_key is not None and self._read_offset != self._read_key[1]:
            raise SourceEvidenceError(f"Incomplete ingest schedule JSONL tail at {self.path}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        file_preexisted = self.path.exists()
        entry = {
            "schema_version": "ingest_schedule_store.v1",
            "record_type": record_type,
            "record_id": record_id,
            "payload": payload,
        }
        if record_type == "ingest_receipt":
            row, payload = _receipt_row(entry)
            self._note_receipt_line(len(row))
        else:
            row = _entry_line(entry) + "\n"
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(row)
            handle.flush()
            os.fsync(handle.fileno())
            stat = os.fstat(handle.fileno())
        if not file_preexisted:
            directory_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        # The caller applies this row to its projection before releasing the
        # same exclusive lock. A subsequent read need not deserialize it again.
        self._read_offset = stat.st_size
        self._read_line_no += 1
        self._sample_growth(stat.st_size)
        self._read_key = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        return payload


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _utc_after(seconds: int) -> str:
    bounded_seconds = max(0, int(seconds))
    return (datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=bounded_seconds)).isoformat().replace(
        "+00:00", "Z"
    )


def _parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def typed_failure_for_exception(exc: Exception) -> dict[str, Any]:
    """Map an exception to a stable, secret-free failure classification."""

    if isinstance(exc, ExternalEgressBlocked):
        payload = exc.to_dict()
        return {
            "schema_version": "source_ingest_typed_failure.v1",
            "category": "external_egress",
            "code": payload["code"],
            "error_type": type(exc).__name__,
            "retryable": payload["code"] == "dns_resolution_failed",
            "egress_denial": payload,
        }
    error_type = type(exc).__name__
    lowered = error_type.lower()
    if "credential" in lowered or "auth" in lowered:
        category, code, retryable = "credential", "credential_unavailable", False
    elif "quota" in lowered or "ratelimit" in lowered:
        category, code, retryable = "provider", "provider_quota_or_rate_limit", True
    elif isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        category, code, retryable = "network", "network_transport_failure", True
    elif isinstance(exc, SourceEvidenceError):
        category, code, retryable = "validation", "source_evidence_rejected", False
    else:
        category, code, retryable = "provider", "provider_fetch_failed", True
    return {
        "schema_version": "source_ingest_typed_failure.v1",
        "category": category,
        "code": code,
        "error_type": error_type,
        "retryable": retryable,
    }


class IngestionScheduler:
    """Runs governed batch ingestion from persisted watermarks."""

    def __init__(
        self,
        *,
        manager: IngestManager,
        store: JsonlIngestScheduleStore,
        dead_letter_queue: DeadLetterQueue,
        environment: EnvironmentScope | None = None,
        actor_ref: ActorRef | None = None,
        max_attempts: int = 2,
        failure_policy: Callable[[str], tuple[int, int]] | None = None,
    ) -> None:
        if max_attempts < 1:
            raise SourceEvidenceError("max_attempts must be >= 1")
        self.manager = manager
        self.store = store
        self.dead_letter_queue = dead_letter_queue
        self.environment = environment or EnvironmentScope(EnvironmentName.PAPER, timezone="UTC")
        self.actor_ref = actor_ref or ActorRef(ActorType.SERVICE, "source-ingestion-scheduler", roles=("source_ingest",))
        self.max_attempts = max_attempts
        self.failure_policy = failure_policy

    def run_once(
        self,
        *,
        connector_id: str,
        fetch_batch: Callable[[str | None], IngestBatch | Iterable[SourceRecord]],
        trace_id: str,
        trigger_type: str = "scheduled",
        frontier_id: str | None = None,
        defer_commit: bool = False,
        failure_cadence_seconds: int = 3600,
        failure_backoff_seconds: int = 60,
    ) -> ScheduledIngestResult:
        connector = self.manager.get_connector(connector_id)
        if connector is None:
            raise SourceEvidenceError(f"Unknown connector: {connector_id}")

        run = self.manager.start_ingest_run(
            connector_id=connector_id,
            trigger_type=trigger_type,
            trace_id=trace_id,
        )
        self.store.upsert_run(run)
        starting_watermark = self.store.get_watermark(connector_id)
        message = "scheduled ingest failed"
        last_typed_failure: Mapping[str, Any] | None = None

        for _ in range(self.max_attempts):
            pending_delivery = None
            try:
                fetched = fetch_batch(starting_watermark.value if starting_watermark else None)
                batch = fetched if isinstance(fetched, IngestBatch) else IngestBatch(records=tuple(fetched))
                pending_delivery = batch.collector_delivery
                for record in batch.records:
                    if record.connector_id != connector_id:
                        raise SourceEvidenceError("fetched record connector_id must match job connector")
                    if record.source_type != connector.source_type:
                        raise SourceEvidenceError("fetched record source_type must match job connector")
                if batch.derived_records and not isinstance(batch.collector_delivery, CollectorDelivery):
                    raise SourceEvidenceError("derived records require a verified Collector delivery")
                if batch.collector_delivery is not None:
                    # The adapter emits derived rows first. Validate its in-process
                    # proof before composing the records for the existing writer.
                    batch.collector_delivery.validate((*batch.derived_records, *batch.records))
                    expected_dataset = {"macro": "tw_macro_series", "social": "tw_community_daily"}.get(
                        connector.source_type.value)
                    if any(r.connector_id != connector_id or r.source_type.value != "market"
                           or r.metadata.get("dataset") != expected_dataset for r in batch.derived_records):
                        raise SourceEvidenceError("derived record connector/type/dataset mismatch")
                batch = replace(batch, records=(*batch.derived_records, *batch.records), derived_records=())
                run.raw_count = len(batch.records)
                run.normalized_count = sum(1 for record in batch.records if not record.is_rejected)
                run.rejected_count = sum(1 for record in batch.records if record.is_rejected)
                if run.raw_count == 0 and not batch.empty_ok:
                    raise SourceEvidenceError(
                        "scheduled ingest returned zero rows without explicit no-new-data marker"
                    )
                rejected_dlq_entries: list[DeadLetterEntry] = []
                rejected_audit_actions: list[AuditAction] = []
                for index, record in enumerate((record for record in batch.records if record.is_rejected), start=1):
                    dlq_entry, audit_action = self._dead_letter_rejected_record(
                        run=run,
                        record=record,
                        connector_id=connector_id,
                        trigger_type=trigger_type,
                        trace_id=trace_id,
                        starting_watermark=starting_watermark.value if starting_watermark else None,
                        sequence_no=index,
                    )
                    rejected_dlq_entries.append(dlq_entry)
                    rejected_audit_actions.append(audit_action)
                if run.status == IngestRunStatus.FETCHING:
                    run.transition(IngestRunStatus.NORMALIZING, message="Scheduled source records fetched")
                all_rejected = run.raw_count > 0 and run.rejected_count == run.raw_count
                commit_now = not defer_commit and not (pending_delivery is not None and any(
                    r.source_type != connector.source_type for r in batch.records))
                # Keep acknowledgement failures retryable. NORMALIZING can
                # still transition to REJECTED or FAILED on a later attempt.
                if not all_rejected and commit_now and pending_delivery is not None:
                    pending_delivery.acknowledge()
                    pending_delivery = None
            except Exception as exc:  # noqa: BLE001 - scheduler must DLQ final governed failures.
                message = str(exc)
                last_typed_failure = typed_failure_for_exception(exc)
            else:
                # Never replay a successful acknowledgement on a storage error.
                if all_rejected:
                    run.transition(IngestRunStatus.REJECTED, message="Scheduled source records rejected and routed to DLQ")
                    self.store.upsert_run(run)
                    return ScheduledIngestResult(
                        run=run,
                        watermark=starting_watermark,
                        records=batch.records,
                        dlq_entries=tuple(rejected_dlq_entries),
                        audit_actions=tuple(rejected_audit_actions),
                        frontier_id=frontier_id,
                        typed_failure={
                            "schema_version": "source_ingest_typed_failure.v1",
                            "category": "validation",
                            "code": "all_records_rejected",
                            "error_type": "SourceEvidenceRejected",
                            "retryable": False,
                        },
                    )
                run.transition(IngestRunStatus.INDEXING, message="Scheduled source records normalized")
                run.transition(IngestRunStatus.COMPLETED, message="Scheduled source records ready for indexing")
                self.store.upsert_run(run)
                watermark = SourceWatermark(
                    connector_id=connector_id,
                    source_type=connector.source_type.value,
                    value=batch.next_watermark if batch.next_watermark is not None else (starting_watermark.value if starting_watermark else None),
                    updated_at=run.finished_at.isoformat().replace("+00:00", "Z")
                    if hasattr(run.finished_at, "isoformat")
                    else str(run.finished_at),
                    last_ingest_run_id=run.ingest_run_id,
                )
                if commit_now:
                    self.store.update_watermark(watermark)
                    self.store.clear_failure_repeat(connector_id)
                result = ScheduledIngestResult(
                    run=run,
                    watermark=watermark,
                    records=batch.records,
                    dlq_entries=tuple(rejected_dlq_entries),
                    audit_actions=tuple(rejected_audit_actions),
                    frontier_id=frontier_id,
                    collector_delivery=batch.collector_delivery,
                )
                # Only a fully constructed result can take deferred ownership.
                pending_delivery = None
                return result
            finally:
                release_collector_delivery(pending_delivery)
                # Preserve prompt disposal for legacy deliveries without release.
                fetched = batch = pending_delivery = None

        self.manager.fail_run(run.ingest_run_id, message=message)
        self.store.upsert_run(run)
        trace = TraceContext(
            trace_id=trace_id,
            correlation_id=trace_id,
            environment=self.environment,
            actor_ref=self.actor_ref,
        )
        event = EventEnvelope.new(
            event_type="source_ingestion.scheduled_run_failed",
            aggregate_type="source_ingest_run",
            aggregate_id=run.ingest_run_id,
            sequence_no=1,
            trace=trace,
            producer_service="source-ingestion",
            payload={
                "ingest_run_id": run.ingest_run_id,
                "connector_id": connector_id,
                "source_type": connector.source_type.value,
                "trigger_type": trigger_type,
                "attempts": self.max_attempts,
                "error": message,
                "watermark": starting_watermark.value if starting_watermark else None,
                "frontier_id": frontier_id,
                "starting_watermark_hash": self.store._failure_key(starting_watermark.value if starting_watermark else None),
            },
        )
        audit_action = AuditAction.record(
            actor_ref=self.actor_ref,
            action_type="source_ingestion.scheduled_run.dead_lettered",
            target_ref=f"source_ingest_run:{run.ingest_run_id}",
            environment=self.environment,
            reason="scheduled ingest exhausted retries",
            trace=trace,
            payload=event.payload,
            metadata={
                "connector_id": connector_id,
                "attempts": self.max_attempts,
                "watermark": starting_watermark.value if starting_watermark else None,
                "frontier_id": frontier_id,
            },
        )
        # Match the original unresolved event, not the short-lived frontier/run.
        # Historical spill bytes remain untouched, including pre-upgrade rows.
        dlq_entry = next((entry for entry in self.dead_letter_queue.entries(tag_filter="retry_exhausted")
                          if entry.status in {DeadLetterStatus.PENDING, DeadLetterStatus.REPLAY_FAILED,
                                              DeadLetterStatus.SCHEMA_REJECTED}
                          and entry.event.event_type == event.event_type
                          and entry.event.payload.get("connector_id") == connector_id
                          and entry.event.payload.get("watermark") == event.payload["watermark"]
                          and entry.reason == message), None)
        repeated = dlq_entry is not None
        if dlq_entry is None:
            dlq_entry = self.dead_letter_queue.reject(
                event, reason=message,
                tags=("source_ingestion", "scheduled_ingest", "retry_exhausted"),
                source_ref=f"source_ingest_run:{run.ingest_run_id}",
            )
        if self.failure_policy is not None:
            failure_cadence_seconds, failure_backoff_seconds = self.failure_policy(connector_id)
        repeat_state = self.store.note_failure_repeat(
            connector_id, event.payload["watermark"], message,
            cadence_seconds=failure_cadence_seconds, backoff_seconds=failure_backoff_seconds,
        )
        last_typed_failure = {**(last_typed_failure or {}), "failure_repeat": repeat_state}
        return ScheduledIngestResult(
            run=run,
            watermark=starting_watermark,
            records=(),
            dlq_entries=(dlq_entry,),
            audit_actions=() if repeated else (audit_action,),
            frontier_id=frontier_id,
            typed_failure=last_typed_failure,
        )

    def _dead_letter_rejected_record(
        self,
        *,
        run: IngestRun,
        record: SourceRecord,
        connector_id: str,
        trigger_type: str,
        trace_id: str,
        starting_watermark: str | None,
        sequence_no: int,
    ) -> tuple[DeadLetterEntry, AuditAction]:
        trace = TraceContext(
            trace_id=record.trace_id or trace_id,
            correlation_id=trace_id,
            environment=self.environment,
            actor_ref=self.actor_ref,
        )
        payload = {
            "ingest_run_id": run.ingest_run_id,
            "connector_id": connector_id,
            "source_id": record.source_id,
            "source_type": record.source_type.value,
            "trigger_type": trigger_type,
            "watermark": starting_watermark,
            "record_status": record.status.value,
            "metadata": dict(record.metadata),
        }
        event = EventEnvelope.new(
            event_type="source_ingestion.source_record_rejected",
            aggregate_type="source_record",
            aggregate_id=record.source_id,
            sequence_no=sequence_no,
            trace=trace,
            producer_service="source-ingestion",
            payload=payload,
        )
        audit_action = AuditAction.record(
            actor_ref=self.actor_ref,
            action_type="source_ingestion.source_record.dead_lettered",
            target_ref=f"source_record:{record.source_id}",
            environment=self.environment,
            reason="source record rejected during scheduled ingest",
            trace=trace,
            payload=payload,
            metadata={"connector_id": connector_id, "ingest_run_id": run.ingest_run_id},
        )
        dlq_entry = self.dead_letter_queue.reject(
            event,
            reason=str(record.metadata.get("reject_reason") or "source record rejected during scheduled ingest"),
            tags=("source_ingestion", "scheduled_ingest", "source_record_rejected"),
            source_ref=f"source_record:{record.source_id}",
        )
        return dlq_entry, audit_action
