"""Ingest application pipeline service.

Consolidates job execution, record ingestion, scheduled runs, frontier replay,
DLQ resolution, evidence persistence, market data storage persistence, distillation
admission, health/usage updates, and search refresh notifications into one
canonical pipeline service.
"""

from __future__ import annotations

import json
import re
import sqlite3
import urllib.parse
import urllib.request
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from fastapi import HTTPException

from services.foundation import (
    ActorRef,
    ActorType,
    AuditAction,
    DeadLetterQueue,
    DeadLetterReplayProcessor,
    DeadLetterStatus,
    SchemaRegistry,
    TraceContext,
)
from services.knowledge.evidence import (
    EvidenceBundleBuilder,
    EvidenceItem,
    normalize_source_evidence,
    normalize_source_record,
)
from services.knowledge.evidence.models import EvidenceValidationError
from services.knowledge.evidence.normalization import normalize_evidence_item

from .connectors import (
    ConnectorStatus,
    IngestEvent,
    SourceConnector,
    SourceEvidenceError,
    SourceRecord,
    SourceRecordStatus,
)
from .connectors.collector_bundle import CollectorDelivery, TW_MARKET_BREADTH_DATASET
from .configured import ConfiguredConnectorFetcher, JsonlConfiguredConnectorStore, JsonlConnectorScheduleStore
from .controller_state import read_controller_state
from .distillation_worker import DistillationJobQueue
from .external_sources import (
    external_source_bundle_metadata,
    validate_external_source_connector,
    validate_external_source_record,
)
from .ingest_manager import IngestManager
from .corporate_action_reader import (
    CorporateActionUnavailable,
    DATASET as CORPORATE_ACTION_DATASET,
    SOURCE_ID as CORPORATE_ACTION_SOURCE_ID,
    persist_verified_actions,
)
from .market_data_storage import (
    CORPORATE_ACTION_RUN_FILE_DATASETS,
    SURVIVORSHIP_AUX_KEYED_DATASETS,
    INDUSTRY_CLASSIFICATION_DATASET,
    MarketDataStorageWriter,
    _compact_keyed_record,
    _dataset_for_record,
    _industry_row,
    _iter_normalized_rows,
    _slug,
)
from .requirement_state import LatestMarketSnapshotStore
from .scheduler import (
    IngestBatch, IngestReceipt, IngestionScheduler, JsonlIngestScheduleStore, SourceWatermark,
    release_collector_delivery,
)
from .source_health import (
    SourceHealth,
    SourceHealthStatus,
    SourceHealthStore,
    SourceUsageDaily,
    SourceUsageDailyStore,
)
from .api_models import RunScheduledRequest, TriggerIngestJobRequest


def _parse_utc_datetime(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def stable_ref(prefix: str, value: str) -> str:
    digest = sha256(value.encode("utf-8")).hexdigest()[:12]
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", value).strip("-").lower()[:48]
    return f"{prefix}-{slug}-{digest}" if slug else f"{prefix}-{digest}"


# Collector sources whose items are individual posts of one board page. The collector gives every
# post a native item id and a "#article-"/"#reel-" URL fragment, but URL normalization drops the
# fragment, so the page URL is not an identity. Other social sources (PTT, Threads, YouTube) have
# one URL per post and keep their URL key.
SOCIAL_BOARD_POST_SOURCES: Mapping[str, str] = {
    "collector-tw-cmoney-forum": "cmoney-",
    "collector-tw-instagram-popular": "ig-reel-",
}


def social_board_post_key(collector_source: str, post_id: Any) -> str | None:
    """Per-post source dedupe key for a collector cmoney/Instagram native post id, else None."""
    prefix = SOCIAL_BOARD_POST_SOURCES.get(str(collector_source or ""))
    post = str(post_id or "").strip()
    if not prefix or not post.startswith(prefix) or len(post) == len(prefix) or re.search(r"\s", post):
        return None
    return f"collector-post:{collector_source}:{post}"


def social_board_post_dedupe_key(record: SourceRecord) -> str | None:
    """Per-post source dedupe key of a collector cmoney/Instagram post record, else None (URL key stays)."""
    if record.source_type.value != "social":
        return None
    collector = record.metadata.get("collector")
    collector_source = str(collector.get("source_id") or "") if isinstance(collector, Mapping) else ""
    return social_board_post_key(collector_source, record.metadata.get("post_id"))


def adopt_stored_capture_identity(repository: Any, record: SourceRecord, page_keyed: SourceRecord, item: EvidenceItem) -> EvidenceItem:
    """Reuse the evidence identity of this capture when it was first stored under the board-page key.

    The re-key tool keeps evidence ids and evidence dedupe keys, so a replay of an old capture must
    resolve to them; deriving a key from the per-post key would store the same capture twice.
    """
    legacy_key = (f"{page_keyed.metadata['source_dedupe_key']}#item:{item.item_type}:"
                  f"{page_keyed.metadata['content_hash']}")
    stored = repository.get_evidence_item_by_dedupe_key(legacy_key, tenant_id=page_keyed.tenant_id)
    if stored is None or stored.metadata.get("post_id") != record.metadata.get("post_id"):
        return item
    return replace(item, metadata={**item.metadata, "evidence_dedupe_key": legacy_key,
                                   "evidence_owner_id": stored.evidence_item_id})


def list_metadata(value: Any, default: list[str]) -> list[str]:
    if isinstance(value, list):
        normalized = [str(item).strip() for item in value if str(item).strip()]
        return normalized or default
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return default


def evidence_item_for_record(record: SourceRecord, run: Any) -> EvidenceItem:
    metadata = dict(record.metadata)
    item_id = str(metadata.get("evidence_item_id") or stable_ref("evi", record.source_id))
    body = str(metadata.get("body") or metadata.get("excerpt") or record.title)
    citation_label = str(metadata.get("citation_label") or record.title or record.source_id)
    trace_refs = []
    for trace_ref in (record.trace_id, run.trace_id):
        if trace_ref and trace_ref not in trace_refs:
            trace_refs.append(trace_ref)
    return EvidenceItem(
        evidence_item_id=item_id,
        source_id=record.source_id,
        item_type=str(metadata.get("evidence_item_type") or "source_record"),
        content_ref=record.content_ref,
        citation_label=citation_label,
        body=body,
        event_time=metadata.get("event_time"),
        available_time=metadata.get("available_time"),
        confidence=float(metadata.get("confidence", 1.0)),
        access_scope=list_metadata(metadata.get("access_scope"), ["public"]),
        trace_refs=trace_refs,
        metadata={**metadata, "source_ingest_run_id": run.ingest_run_id},
    )


def market_raw_refs_for_record(record: SourceRecord, storage_refs: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not storage_refs:
        return []
    dataset = str(record.metadata.get("dataset") or record.metadata.get("source_dataset") or "")
    raw_refs = [dict(ref) for ref in storage_refs.get("raw_refs") or []]
    if not dataset:
        return raw_refs
    matched = [ref for ref in raw_refs if str(ref.get("dataset") or "") == dataset]
    return matched or raw_refs


def compact_bulk_market_record(record: SourceRecord, storage_refs: dict[str, Any] | None) -> SourceRecord:
    if record.source_type.value != "market":
        return record
    metadata = dict(record.metadata)
    removed = []
    for key in ("raw_row", "raw_rows", "raw_payload", "payload", "body"):
        if key in metadata:
            metadata.pop(key, None)
            removed.append(key)
    raw_refs = market_raw_refs_for_record(record, storage_refs)
    if raw_refs:
        metadata["raw_storage_refs"] = raw_refs
    if removed:
        metadata["bulk_payload_redacted_from_evidence"] = True
        metadata["bulk_payload_redacted_fields"] = removed
    return SourceRecord(
        source_id=record.source_id,
        connector_id=record.connector_id,
        source_type=record.source_type.value,
        title=record.title,
        content_ref=record.content_ref,
        status=record.status.value,
        metadata=metadata,
        trace_id=record.trace_id,
        created_at=record.created_at,
    )


def _collector_market_group(record: SourceRecord) -> tuple[str, ...]:
    meta = record.metadata
    collector = meta.get("collector") or {}
    return (record.connector_id, record.tenant_id or "", str(collector.get("source_id") or ""),
            str(collector.get("bundle_sha256") or ""), str(meta.get("dataset") or ""),
            str(meta.get("trade_date") or meta.get("event_time") or "")[:10])


def _collector_bundle_source_id(group: tuple[str, ...]) -> str:
    identity = json.dumps(group, separators=(",", ":"))
    return f"collector:{group[2]}:bundle:{sha256(identity.encode()).hexdigest()}"


def _collector_evidence_id(group: tuple[str, ...]) -> str:
    return stable_ref("evbundle", _collector_bundle_source_id(group))


def _collector_row_identity(record: SourceRecord) -> tuple[str, ...]:
    """The native id contains the item but only a prefix of the content hash."""
    connector, tenant, source, _, dataset, day = _collector_market_group(record)
    meta = record.metadata
    return (connector, tenant, source, dataset, day, record.source_id,
            meta["content_hash"], meta["event_time"], meta["available_time"])


def _collector_partition_rows(path: Path, *, raw_path: Path | None = None) -> Iterable[SourceRecord]:
    """The writer emits raw and normalized rows in the same order for a run file."""
    try:
        raw_rows = iter(_iter_normalized_rows(raw_path)) if raw_path else None
        count = 0
        for row in _iter_normalized_rows(path):
            if raw_rows is not None:
                raw = next(raw_rows, None)
                if not raw or any(row[k] != raw[k] for k in ("connector_id", "source_id", "content_ref", "metadata")):
                    raise ValueError("normalized row differs from recorded source")
            if row["dataset"] != row["metadata"]["dataset"]:
                raise ValueError("normalized dataset mismatch")
            count += 1
            yield SourceRecord.from_dict({**row, "source_type": "market", "title": "partition row"})
        if raw_rows is not None and (not count or next(raw_rows, None) is not None):
            raise ValueError("missing normalized rows")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SourceEvidenceError("Collector normalized partition is missing or invalid") from exc


def _collector_run_file(ref: Mapping[str, Any]) -> tuple[str, str, str]:
    """Match raw, normalized and feature refs without inheriting unrelated dates."""
    return (ref.get("source_dataset") or ref["dataset"], ref["date"], Path(ref["uri"]).name.removesuffix(".gz"))


def _collector_written_proof(run_id: str, count: int, last: str, digest: str, written: set[str]) -> str:
    """Bind the producer's groups to the complete receipt even if reused refs are omitted."""
    payload = json.dumps([run_id, count, last, digest, sorted(written)], separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


def _collector_receipt_ids(receipt: IngestReceipt, records: Sequence[SourceRecord]) -> set[str]:
    """Prove membership even when the journal retained only the ordered list digest."""
    proof = receipt.evidence_refs
    ids = proof.get("evidence_bundle_ids")
    if isinstance(ids, (list, tuple)):
        return set(ids)

    count = proof.get("evidence_bundle_id_count")
    last = proof.get("evidence_bundle_id")
    digest = proof.get("evidence_bundle_ids_sha256")
    if not isinstance(count, int) or not isinstance(last, str) or not isinstance(digest, str):
        raise SourceEvidenceError("Collector missing completed bundle receipt proof")

    def verified(candidate: list[str]) -> bool:
        if not candidate or len(candidate) != count or candidate[-1] != last:
            return False
        encoded = json.dumps(candidate, separators=(",", ":")).encode()
        return sha256(encoded).hexdigest() == digest

    # Historical lists followed delivery order. A full replay can supply that
    # order, but the paired files must still prove each individual row below.
    delivered = list(dict.fromkeys(_collector_evidence_id(_collector_market_group(r))
                                   for r in records if not r.is_rejected))
    if verified(delivered):
        return set(delivered)
    # A partial replay needs the complete receipt, including unrequested dates.
    # New summaries have a deterministic order. Older history bundles also
    # arrived in descending date order before the journal discarded that order.
    groups = set()
    written = set()
    for ref in receipt.storage_refs.get("normalized_refs", ()):
        path = Path(ref["uri"])
        for row in _collector_partition_rows(path):
            group = _collector_market_group(row)
            groups.add(group)
            if path.stem == receipt.ingest_run_id:
                written.add(_collector_evidence_id(group))
    ordered = [_collector_evidence_id(group) for group in sorted(groups)]
    if verified(ordered) or verified(ordered[::-1]):
        return set(ordered)
    # Compaction can also drop the reused file list. Only the producing
    # run's own groups are covered by this fixed-size secondary proof.
    if written and proof.get("collector_written_ids_sha256") == _collector_written_proof(
            receipt.ingest_run_id, count, last, digest, written):
        return written
    raise SourceEvidenceError("Collector cannot verify completed bundle receipt digest")


class _CollectorMarketRefs(dict):
    """In-process receipt proofs. Only the ordinary storage manifest is serialized."""

    def __init__(self) -> None:
        super().__init__()
        self.written_ids: set[str] = set()
        self.origins: dict[tuple[str, ...], tuple[tuple[str, ...], str]] = {}
        self.pages: dict[tuple[str, ...], set[str]] = {}


def _breadth_backfill(record: SourceRecord) -> bool:
    collector = record.metadata.get("collector") or {}
    return (record.metadata.get("dataset") == TW_MARKET_BREADTH_DATASET
            and collector.get("source_id") == "collector-tw-twse-index-breadth"
            and "skipped_index_rows" in collector)


def _verified_breadth_directory(record: SourceRecord, refs: Mapping[str, Any]) -> str:
    """Check the committed publication, including an earlier version after a correction.

    The journal can truncate per-day keyed receipts. One base path suffices to
    check every day without manufacturing raw or normalized run-file references.
    """
    from .daily_bars_store import keyed_dataset_store

    base = refs.get("breadth_keyed_base")
    day = _collector_market_group(record)[-1]
    store = keyed_dataset_store(Path(base).parents[1], TW_MARKET_BREADTH_DATASET) if base else None
    if store is None or store.base != Path(base) or not store.verify_partition(day)["verified"]:
        raise SourceEvidenceError("Collector missing committed breadth partition")
    expected = _compact_keyed_record(record, TW_MARKET_BREADTH_DATASET)
    for held in store.records(day):
        for version in (held, *held.get("breadth_versions", ())):
            if (version["connector_id"] == expected["connector_id"] and version["source_id"] == expected["source_id"]
                    and all(version["metadata"].get(k) == expected["metadata"].get(k) for k in (
                        "tenant_id", "collector", "source_uri", "content_hash", "event_time",
                        "available_time", "normalized_row"))):
                return str(store.base / f"date={day}")
    raise SourceEvidenceError("Collector missing committed breadth publication")


def collector_market_bundle_records(result: Any, storage_refs: Mapping[str, Any]) -> list[SourceRecord]:
    """Bound evidence by verified bundle/dataset/session, including capped deliveries.

    Rows stay in normalized partitions. Directory references plus the bundle hash
    select their exact lineage without persisting symbol/id/partition-file lists
    proportional to row count. Recompute from disk so retries cannot double count.
    """
    grouped: dict[tuple[str, ...], list[SourceRecord]] = {}
    required_by_group: dict[tuple[str, ...], dict[tuple[str, ...], str | None]] = {}
    for record in result.records:
        if record.is_rejected:
            continue
        group = _collector_market_group(record)
        if group[-2] not in SURVIVORSHIP_AUX_KEYED_DATASETS and not _breadth_backfill(record):
            identity = _collector_row_identity(record)
            uri = None
            if isinstance(storage_refs, _CollectorMarketRefs):
                group, uri = storage_refs.origins.get((*identity, group[3]), (group, None))
            required_by_group.setdefault(group, {})[identity] = uri
        grouped.setdefault(group, []).append(record)
    summaries = []
    # Allow compact receipts to be verified independently of the next delivery order.
    for group, records in sorted(grouped.items()):
        first = records[0]
        dataset, day = group[-2:]
        refs = [ref for ref in storage_refs.get("normalized_refs", ())
                if ref.get("dataset") == dataset and ref.get("date") == day]
        directories = sorted({str(Path(ref["uri"]).parent) for ref in refs})
        historical = [r for r in records if _breadth_backfill(r)]
        if historical:
            keyed_dirs = {_verified_breadth_directory(r, storage_refs) for r in historical}
            # A scheduled report can have the same bundle digest and day. Its
            # run file must still pass the normal independent proof below.
            if len(historical) == len(records):
                directories = sorted(keyed_dirs)
            else:
                first = next(r for r in records if not _breadth_backfill(r))
        if len(directories) != 1:
            raise SourceEvidenceError("Collector market provenance requires one normalized date partition")
        rows_by_id: dict[str, SourceRecord] = {}
        if _breadth_backfill(first):
            rows_by_id = {r.source_id: r for r in historical}
        elif any(ref.get("storage_mode") == "keyed" for ref in refs):
            from .daily_bars_store import KEYED_DATASETS, KeyedDatasetStore

            decl = KEYED_DATASETS.get(dataset)
            if decl is None:
                raise SourceEvidenceError(f"Collector market keyed provenance unknown dataset: {dataset}")
            # directories[0] is <root>/keyed/<dataset>/date=<day>
            keyed_root = Path(directories[0]).parents[2]
            store = KeyedDatasetStore(keyed_root, decl)
            manifest = store.read_manifest(day)
            if manifest is None:
                raise SourceEvidenceError("Collector market provenance is missing keyed partition manifest")
            stored_by_key = store.read_partition(manifest)
            for rec in records:
                compact = _compact_keyed_record(rec, dataset)
                keyed = store.key_of(compact)
                if keyed is None:
                    raise SourceEvidenceError("Collector market provenance record has no keyed identity")
                held = stored_by_key.get(keyed[0])
                if held is None or held.get("_hash") != store.content_hash(compact):
                    raise SourceEvidenceError("Collector market provenance is missing keyed normalized rows")
                rows_by_id[rec.source_id] = rec
        else:
            # A capped page contributes to the whole original bundle. Only the
            # referenced file can prove a delivered row, never a sibling file.
            referenced = {ref["uri"] for ref in refs}
            required = required_by_group[group]
            first_identity = _collector_row_identity(first)
            if isinstance(storage_refs, _CollectorMarketRefs):
                paths = storage_refs.pages.get(group, set())
            else:
                paths = {str(path) for path in Path(directories[0]).glob("*.jsonl")}
            for uri in sorted(paths):
                for stored in _collector_partition_rows(Path(uri)):
                    if _collector_market_group(stored) != group:
                        continue
                    identity = _collector_row_identity(stored)
                    if uri in referenced and identity in required and required[identity] in (None, uri):
                        del required[identity]
                        if identity == first_identity:
                            # Preserve the actual raw URI, capture and bundle, even
                            # when the current verified delivery is a different run.
                            first = replace(first, metadata=stored.metadata, content_ref=stored.content_ref)
                    prior = rows_by_id.get(stored.source_id)
                    if prior is None or str(stored.metadata["available_time"]) >= str(prior.metadata["available_time"]):
                        rows_by_id[stored.source_id] = stored
            if required:
                raise SourceEvidenceError("Collector market provenance is missing normalized rows")
        meta = first.metadata
        source_id = _collector_bundle_source_id(group)
        row_count = len(rows_by_id)
        event_times = [str(r.metadata["event_time"]) for r in rows_by_id.values()]
        available_times = [str(r.metadata["available_time"]) for r in rows_by_id.values()]
        digest = sha256("\n".join(sorted(
            f"{r.source_id}:{r.metadata['content_hash']}" for r in rows_by_id.values())).encode()).hexdigest()
        # An allowlist prevents accidental retention of per-symbol numeric payloads.
        metadata = {key: meta[key] for key in (
            "tenant_id", "license_scope", "license_policy", "entitlement_tags", "access_scope",
            "terms_ref", "robots_decision", "attribution_required", "attribution_text",
            "redistribution_allowed", "direct_execution_allowed", "collector", "collector_close",
            "pit", "governance", "schema_hash",
        ) if key in meta}
        metadata.update({
            "collector_market_bundle": {"schema_version": "collector_market_bundle.v1",
                "row_count": row_count, "rows_sha256": digest, "bundle_sha256": group[3],
                "event_time_min": min(event_times), "event_time_max": max(event_times),
                "available_time_min": min(available_times), "available_time_max": max(available_times)},
            "dataset": dataset, "trade_date": day, "event_time": max(event_times),
            "available_time": max(available_times), "content_hash": "sha256:" + group[3],
            # Identical bundles can resume from a later Collector run directory.
            # The exact per-row raw URI stays in the selected normalized rows.
            **({"source_uri": meta["source_uri"]} if _breadth_backfill(first) else
               {"raw_uri": str(Path(str(meta["raw_uri"])).parents[2])}),
            "normalized_partition_refs": [{"uri": directories[0], "dataset": dataset, "date": day,
                "selector": {"connector_id": group[0], "tenant_id": first.tenant_id,
                             "collector_source_id": group[2], "bundle_sha256": group[3]}}],
            "body": f"{group[2]} {dataset} {day}: {row_count} normalized market rows; bundle {group[3]}.",
        })
        metadata["pit"] = {**metadata.get("pit", {}), "event_time": max(event_times),
                           "available_time": max(available_times), "validated": True}
        summaries.append(replace(first, source_id=source_id, title=f"{group[2]} {dataset} {day}",
                                 metadata=metadata))
    return summaries


def with_source_ingest_run(record: SourceRecord, ingest_run_id: str) -> SourceRecord:
    """Keep the producing run on the durable SourceRecord projection."""
    return SourceRecord(
        source_id=record.source_id,
        connector_id=record.connector_id,
        source_type=record.source_type.value,
        title=record.title,
        content_ref=record.content_ref,
        status=record.status.value,
        metadata={**record.metadata, "source_ingest_run_id": ingest_run_id},
        trace_id=record.trace_id,
        created_at=record.created_at,
    )


# SOURCE-INGEST-COLD-START-CONSTRUCTION-STAGES-20261201: "full" restores the whole-file quick_check at open
# (the behaviour before this task); "deferred" (default) checks the header and schema at open and runs the
# whole-file check on a background thread after construction.
DISTILLATION_QUEUE_OPEN_CHECK_ENV = "SOURCE_INGEST_DISTILLATION_QUEUE_OPEN_CHECK"
_QUEUE_INTEGRITY_FAILED = "distillation queue integrity check failed; offline recovery required"


def _log_queue_integrity(payload: dict[str, Any]) -> None:
    import sys

    try:
        print(json.dumps({"event": "source_ingest_distillation_queue_integrity", **payload}, sort_keys=True),
              file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


class IngestDistillationJobQueue(DistillationJobQueue):
    """Reuse one thread-local connection per ingest batch, keeping every durable transaction.

    The queue's schema, FULL synchronous setting, identity checks, per-record
    commit/rollback and cross-process consumer API are inherited unchanged.

    Open cost does not grow with the queue file: ``PRAGMA quick_check`` reads every page (about 532 MB on hosted
    on 2026-11-30), so the open reads only the header and the schema (an unreadable or non-SQLite file still fails
    construction) and the whole-file check runs on one daemon thread that the runtime starts after its warm-up.  A failed background check is
    logged and fences the queue: every later connection raises the same ``offline recovery required`` error, so
    admission reports ``admission_failed`` and controller catch-up remains the recovery path.
    """

    def __init__(self, *args: Any, open_check: str | None = None, **kwargs: Any) -> None:
        import os
        import threading

        self._ingest_connection: ContextVar[Any] = ContextVar("ingest_distillation_connection", default=None)
        mode = (open_check or os.getenv(DISTILLATION_QUEUE_OPEN_CHECK_ENV, "deferred")).strip().lower()
        self.open_check = mode if mode in ("full", "deferred") else "deferred"
        self.integrity_state = "pending" if self.open_check == "deferred" else "ok"
        self.integrity_error: str | None = None
        self.integrity_check_s: float | None = None
        self._integrity_thread: threading.Thread | None = None
        self._integrity_start_lock = threading.Lock()
        super().__init__(*args, **kwargs)

    def _open_integrity_check(self, connection: Any) -> None:
        if self.open_check == "full":
            super()._open_integrity_check(connection)
            return
        # Bounded: page 1 header plus the schema table.  "file is not a database" still raises here.
        connection.execute("PRAGMA schema_version").fetchone()
        connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()

    def _background_integrity_check(self) -> None:
        import time as _time

        started = _time.monotonic()
        try:
            with DistillationJobQueue._connect(self) as connection:
                DistillationJobQueue._open_integrity_check(self, connection)
        except Exception as exc:  # noqa: BLE001 - recorded and fenced, never raised on the thread
            self.integrity_error = f"{type(exc).__name__}: {exc}"[:300]
            self.integrity_state = "failed"
        else:
            self.integrity_state = "ok"
        self.integrity_check_s = round(_time.monotonic() - started, 3)
        _log_queue_integrity({"state": self.integrity_state, "elapsed_s": self.integrity_check_s,
                              "error": self.integrity_error, "path": str(self.path)})

    def start_integrity_check(self) -> None:
        """Start the whole-file check on one daemon thread (once).  The runtime calls this after its warm-up so the
        page reads (minutes on a cold page cache: 111 s for 578 MB on the bench VM) never compete with start-up."""
        import threading

        with self._integrity_start_lock:
            if self.open_check != "deferred" or self._integrity_thread is not None:
                return
            self._integrity_thread = threading.Thread(
                target=self._background_integrity_check, name="distillation-queue-quick-check", daemon=True,
            )
            self._integrity_thread.start()

    def wait_integrity_check(self, timeout: float | None = None) -> str:
        self.start_integrity_check()
        thread = self._integrity_thread
        if thread is not None:
            thread.join(timeout)
        return self.integrity_state

    @contextmanager
    def _connect(self):
        if self.integrity_state == "failed":
            raise sqlite3.DatabaseError(_QUEUE_INTEGRITY_FAILED)
        active = self._ingest_connection.get()
        if active is not None:
            yield active
        else:
            with super()._connect() as connection:
                yield connection

    @contextmanager
    def admission_connection(self):
        with self._connect() as connection:
            token = self._ingest_connection.set(connection)
            try:
                yield
            finally:
                self._ingest_connection.reset(token)


def admit_normalized_records_to_distillation(
    distillation_job_queue: DistillationJobQueue,
    normalized_source_records: Iterable[SourceRecord],
) -> dict[str, Any]:
    # Idempotent: same source_id + content digest resolves to the same job,
    # so a later controller catch_up pass over the same version is a no-op.
    # Never raises; catch_up remains the missed-event recovery path for
    # whatever admission could not enqueue here.
    admissions: dict[str, Any] = {}
    sources = tuple(s for s in normalized_source_records if s.status == SourceRecordStatus.NORMALIZED
                    and not (s.source_type.value == "market" and s.metadata.get("collector_market_bundle")))
    if not sources:
        return admissions
    context = (distillation_job_queue.admission_connection()
               if isinstance(distillation_job_queue, IngestDistillationJobQueue) else nullcontext())
    try:
        with context:
            for source in sources:
                try:
                    job = distillation_job_queue.enqueue_source_record(source, requested_by="source-ingest")
                except Exception as exc:  # noqa: BLE001 - admission remains non-blocking.
                    admissions[source.source_id] = {"status": "admission_failed", "error": str(exc)[:300]}
                    continue
                admissions[source.source_id] = {
                    "status": "admitted", "job_id": job.job_id, "source_digest": job.source_digest,
                }
    except Exception as exc:  # connection setup/teardown must preserve catch-up recovery too
        for source in sources:
            admissions.setdefault(source.source_id, {"status": "admission_failed", "error": str(exc)[:300]})
    return admissions


def stamp_source_record_tenant(record: SourceRecord, tenant_id: str) -> SourceRecord:
    if record.metadata.get("tenant_id") == tenant_id:
        return record
    meta = dict(record.metadata)
    meta["tenant_id"] = tenant_id
    return SourceRecord(
        source_id=record.source_id,
        connector_id=record.connector_id,
        source_type=record.source_type.value if hasattr(record.source_type, "value") else str(record.source_type),
        title=record.title,
        content_ref=record.content_ref,
        status=record.status.value if hasattr(record.status, "value") else str(record.status),
        metadata=meta,
        trace_id=record.trace_id,
        created_at=record.created_at,
    )


def _resolve_connector_tenant(
    connector: SourceConnector | None,
    runtime: Any = None,
) -> str | None:
    if connector and runtime is not None and hasattr(runtime, "_is_controller_owned") and runtime._is_controller_owned(connector):
        state_path = getattr(runtime, "CONTROLLER_STATE_PATH", None)
        state = read_controller_state(state_path) if state_path else None
        tenant_id = str(state.get("tenant_id") or "").strip() if isinstance(state, Mapping) else ""
        if not tenant_id:
            raise SourceEvidenceError(
                f"controller tenant identity is unavailable for controller-owned connector {connector.connector_id}"
            )
        return tenant_id
    if connector and isinstance(connector.metadata, Mapping) and connector.metadata.get("tenant_id"):
        return str(connector.metadata["tenant_id"]).strip() or None
    return None


def persist_source_evidence_refs(
    manager: IngestManager,
    evidence_repository: Any,
    evidence_builder: EvidenceBundleBuilder,
    distillation_job_queue: DistillationJobQueue,
    result: Any,
    storage_refs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    connector = manager.get_connector(result.run.connector_id)

    if (isinstance(getattr(result, "collector_delivery", None), CollectorDelivery)
            and connector is not None and connector.source_type.value == "market"
            and result.records and not all(r.metadata.get("collector_market_bundle") for r in result.records)):
        summaries = collector_market_bundle_records(result, storage_refs or {})
        combined: dict[str, Any] = {"source_ids": [], "evidence_item_ids": [], "knowledge_object_ids": [],
                                    "evidence_bundle_id": None, "evidence_bundle_ids": [], "distillation_admissions": {}}
        for summary in summaries:
            refs = persist_source_evidence_refs(manager, evidence_repository, evidence_builder,
                distillation_job_queue, replace(result, records=(summary,)), storage_refs={})
            for key in ("source_ids", "evidence_item_ids", "knowledge_object_ids"):
                combined[key].extend(refs[key])
            combined["evidence_bundle_id"] = refs["evidence_bundle_id"]
            combined["evidence_bundle_ids"].append(refs["evidence_bundle_id"])
        return combined

    # A venue whose classification is unchanged was not stored: it sends no evidence and no distillation job.
    unchanged_profile_venues = {
        str(v).upper() for v in ((storage_refs or {}).get("summary") or {}).get("unchanged_company_profile_venues", ())
    }

    def _unchanged_profile(record: SourceRecord) -> bool:
        return bool(unchanged_profile_venues and connector is not None
                    and _slug(_dataset_for_record(record, connector)) == INDUSTRY_CLASSIFICATION_DATASET
                    and str(_industry_row(record).get("venue") or "").upper() in unchanged_profile_venues)

    source_records = [
        with_source_ingest_run(
            compact_bulk_market_record(record, storage_refs),
            result.run.ingest_run_id,
        )
        for record in result.records
        if not record.is_rejected and not _unchanged_profile(record)
    ]
    if not source_records:
        return {
            "source_ids": [],
            "evidence_item_ids": [],
            "evidence_bundle_id": None,
            "knowledge_object_ids": [],
            "distillation_admissions": {},
        }

    if len({record.tenant_id for record in source_records}) != 1:
        raise EvidenceValidationError("An ingest evidence batch must have one tenant identity")

    source_records = [
        validate_external_source_record(record, connector=connector)
        for record in source_records
    ]
    normalized_source_records_by_id: dict[str, SourceRecord] = {}
    source_by_evidence_item_id: dict[str, SourceRecord] = {}
    evidence_items_by_id: dict[str, EvidenceItem] = {}
    source_owner_by_dedupe_key: dict[str, SourceRecord] = {}
    connector_license_scope = connector.license_scope if connector else None
    for record in source_records:
        candidate_source = normalize_source_record(record, connector_license_scope=connector_license_scope)
        delivered = isinstance(getattr(result, "collector_delivery", None), CollectorDelivery)
        verified_market = (
            delivered
            and record.source_type.value == "market"
            and isinstance(record.metadata.get("collector"), Mapping)
        )
        # A verified cmoney article or Instagram reel keeps its own source identity; the
        # normalized page URL (fragment dropped) is only the board and would merge every post.
        social_post_key = social_board_post_dedupe_key(record) if delivered else None
        page_keyed_source = candidate_source
        if verified_market:
            # One exchange URL describes thousands of distinct verified market
            # items. URL-only dedupe retained the first prefix's run forever,
            # failing the next controller tick's real record/run readback.
            # Keep the original URL/hash/PIT/tenant, deduping by native item ID.
            prefix = ("collector-close" if isinstance(record.metadata.get("collector_close"), Mapping) else
                      "collector-bundle" if record.metadata.get("collector_market_bundle") else "collector-market")
            candidate_source = replace(candidate_source, metadata={
                **candidate_source.metadata, "source_dedupe_key": f"{prefix}:{record.source_id}",
            })
        elif social_post_key:
            candidate_source = replace(candidate_source, metadata={
                **candidate_source.metadata, "source_dedupe_key": social_post_key,
            })
        source_dedupe_key = str(candidate_source.metadata["source_dedupe_key"])
        # Verified collector market dedupe keys contain the complete native source id
        # (including the item hash). Their owner can only be this same source id.
        # Avoid a PostgreSQL metadata/dedupe scan per row; retain normal validation,
        # per-item evidence ids and all repository writes below.
        source_owner = candidate_source if verified_market else (
            evidence_repository.get_source_record_by_dedupe_key(source_dedupe_key, tenant_id=candidate_source.tenant_id)
            or source_owner_by_dedupe_key.get(source_dedupe_key)
            or candidate_source
        )
        source_owner_by_dedupe_key[source_dedupe_key] = source_owner
        if verified_market or social_post_key:
            # The evidence key is derived from the overridden source key, never the page URL.
            normalized_source = candidate_source if source_owner.source_id == candidate_source.source_id else source_owner
            raw_item = evidence_item_for_record(record, result.run)
            if social_post_key:
                raw_item = adopt_stored_capture_identity(evidence_repository, record, page_keyed_source, raw_item)
            normalized_item = normalize_evidence_item(
                candidate_source, raw_item,
                source_owner_id=source_owner.source_id,
            )
        else:
            normalized = normalize_source_evidence(
                source_record=record,
                evidence_item=evidence_item_for_record(record, result.run),
                connector_license_scope=connector_license_scope,
                source_owner_id=source_owner.source_id,
            )
            normalized_source = source_owner if source_owner.source_id != record.source_id else normalized.source_record
            normalized_item = normalized.evidence_item
        normalized_source_records_by_id[normalized_source.source_id] = normalized_source
        source_by_evidence_item_id[normalized_item.evidence_item_id] = normalized_source
        evidence_items_by_id[normalized_item.evidence_item_id] = normalized_item
    evidence_items = list(evidence_items_by_id.values())
    bundle_metadata = {
        "connector_id": result.run.connector_id,
        "ingest_run_id": result.run.ingest_run_id,
        "trigger_type": result.run.trigger_type,
        "normalization_schema": "source_evidence_normalization.v1",
        **external_source_bundle_metadata(
            list(normalized_source_records_by_id.values()),
            evidence_items,
        ),
    }
    bundle = evidence_builder.build_bundle(
        source_records=list(normalized_source_records_by_id.values()),
        evidence_items=evidence_items,
        summary=f"Source ingest run {result.run.ingest_run_id} persisted {len(source_records)} source record(s).",
        created_by="source-ingest",
        evidence_bundle_id=stable_ref("evbundle", source_records[0].source_id
            if source_records[0].metadata.get("collector_market_bundle") else result.run.ingest_run_id),
        metadata=bundle_metadata,
    )
    distillation_admissions = admit_normalized_records_to_distillation(
        distillation_job_queue,
        normalized_source_records_by_id.values(),
    )
    knowledge_object_ids: list[str] = []
    for item in evidence_items:
        record = source_by_evidence_item_id[item.evidence_item_id]
        metadata = dict(record.metadata)
        knowledge_object = evidence_builder.build_knowledge_object(
            knowledge_object_id=str(metadata.get("knowledge_object_id") or stable_ref("ko", item.evidence_item_id)),
            source_record=record,
            evidence_item=item,
            evidence_bundle=bundle,
            title=record.title,
            text=item.body,
            access_scope=item.access_scope,
            keywords=list_metadata(metadata.get("keywords"), []),
            metadata={
                "connector_id": record.connector_id,
                "ingest_run_id": result.run.ingest_run_id,
                "content_ref": record.content_ref,
                "source_dedupe_key": metadata.get("source_dedupe_key"),
                "evidence_dedupe_key": item.metadata.get("evidence_dedupe_key"),
                "evidence_owner_id": item.metadata.get("evidence_owner_id"),
                "available_time": metadata.get("available_time"),
                "entitlement_tags": metadata.get("entitlement_tags"),
                "pit": metadata.get("pit"),
                "governance": metadata.get("governance"),
                **({"collector_market_bundle": metadata["collector_market_bundle"],
                    "normalized_partition_refs": metadata["normalized_partition_refs"]}
                   if metadata.get("collector_market_bundle") else {}),
            },
        )
        knowledge_object_ids.append(knowledge_object.knowledge_object_id)
    return {
        "source_ids": list(normalized_source_records_by_id),
        "evidence_item_ids": [item.evidence_item_id for item in evidence_items],
        "evidence_bundle_id": bundle.evidence_bundle_id,
        "knowledge_object_ids": knowledge_object_ids,
        "distillation_admissions": distillation_admissions,
    }


def persist_market_data_storage_refs(
    manager: IngestManager,
    market_data_storage_writer: MarketDataStorageWriter,
    result: Any,
    *,
    extra_protected_corporate_action_paths: Sequence[Path] = (),
) -> dict[str, Any]:
    connector = manager.get_connector(result.run.connector_id)
    if connector is None:
        return {
            "schema_version": "market_data_storage_manifest.v1",
            "ingest_run_id": result.run.ingest_run_id,
            "raw_refs": [],
            "normalized_refs": [],
            "feature_refs": [],
            "summary": {"raw_ref_count": 0, "normalized_ref_count": 0, "feature_ref_count": 0, "normalized_row_count": 0},
        }
    if extra_protected_corporate_action_paths:
        return market_data_storage_writer.write_run(
            result=result,
            connector=connector,
            extra_protected_corporate_action_paths=extra_protected_corporate_action_paths,
        ).to_dict()
    return market_data_storage_writer.write_run(result=result, connector=connector).to_dict()


def persist_latest_market_snapshots(
    latest_market_snapshot_store: LatestMarketSnapshotStore,
    result: Any,
    *,
    connector: Any | None = None,
) -> dict[str, Any]:
    """Project completed normalized SourceRecords into the read-only paper API."""
    if result.run.status.value != "completed":
        return {
            "schema_version": "source_ingest_latest_market_snapshot_batch.v1",
            "ingest_run_id": result.run.ingest_run_id,
            "accepted_record_count": 0,
            "updated_snapshot_count": 0,
            "snapshots": [],
        }
    # SD_INTRADAY_MINUTE_BARS §4/§6: tw_price_1m never enters the daily latest-close
    # projection (a minute close would masquerade as the day's close). Permanent
    # exclusion; K4's reconciled-only projection is a separate frequency-keyed writer.
    non_corporate = [record for record in result.records if not is_corporate_action_record(record)]
    records = [record for record in non_corporate
               if not is_minute_bar_record(record) and not is_index_breadth_record(record)]
    excluded = len(non_corporate) - len(records)
    if connector is not None and _connector_declares_minute_dataset(connector):
        records, excluded = [], len(result.records)
    projected = latest_market_snapshot_store.append_normalized_records(
        records,
        ingest_run_id=result.run.ingest_run_id,
        observed_at=run_finished_at_iso(result.run),
        connector=connector,
    )
    if excluded:
        projected = {**projected, "excluded_minute_record_count": excluded}
    return projected


class ReceiptSnapshotUnavailable(SourceEvidenceError):
    """A receipt snapshot reference no longer resolves to its original snapshot."""


def resolve_receipt_snapshot_bodies(
    latest_market_snapshot_store: LatestMarketSnapshotStore,
    batch: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Resolve a receipt ``market_snapshots`` batch to snapshot bodies by identifier.

    Receipts written before the reference format still embed bodies and are returned
    as stored. A reference resolves only while its snapshot is still the latest one for
    (symbol, dataset); a superseded or missing snapshot fails closed with a readable reason.
    """
    bodies: list[dict[str, Any]] = []
    if not (batch or {}).get("snapshots") and (batch or {}).get("snapshot_count"):
        refs = (batch or {}).get("snapshot_refs") or {}
        raise ReceiptSnapshotUnavailable(
            f"receipt carries counts and a reference only ({batch['snapshot_count']} snapshots of run "
            f"{refs.get('ingest_run_id')}); read the bodies from the latest market snapshot store"
        )
    for item in (batch or {}).get("snapshots") or ():
        if not isinstance(item, Mapping):
            raise ReceiptSnapshotUnavailable("receipt snapshot entry is not an object")
        if "closes" in item:
            bodies.append(dict(item))
            continue
        symbol, dataset, snapshot_id = item.get("symbol"), item.get("dataset"), item.get("snapshot_id")
        current = latest_market_snapshot_store.get(str(symbol), str(dataset)) if symbol and dataset else None
        if current is None:
            raise ReceiptSnapshotUnavailable(
                f"snapshot {snapshot_id} for {symbol}/{dataset} is no longer in the latest market snapshot store"
            )
        if current.snapshot_id != snapshot_id:
            raise ReceiptSnapshotUnavailable(
                f"snapshot {snapshot_id} for {symbol}/{dataset} was superseded by {current.snapshot_id}"
            )
        bodies.append(current.to_public_dict())
    return bodies


# REGIME-DATA-INDEX-BREADTH-INTAKE: index closes and market breadth are not per-symbol
# stock closes, so they never enter the latest-close snapshot projection.
INDEX_BREADTH_DATASETS = frozenset({"tw_index_daily", "tw_index_ohlc_daily", "tw_market_breadth_daily"})
INDEX_BREADTH_CONNECTOR_IDS = frozenset({"collector-tw-twse-index-breadth", "collector-tw-twse-taiex-history"})


def is_index_breadth_record(record: Any) -> bool:
    """True for any record that belongs to the index or market breadth datasets."""
    if getattr(record, "connector_id", None) in INDEX_BREADTH_CONNECTOR_IDS:
        return True
    metadata = getattr(record, "metadata", None)
    if not isinstance(metadata, Mapping):
        return False
    normalized = metadata.get("normalized_row")
    candidates = [metadata.get("dataset"), metadata.get("normalized_target"), metadata.get("normalized_dataset"),
                  metadata.get("storage_dataset")]
    if isinstance(normalized, Mapping):
        candidates.append(normalized.get("dataset"))
    return bool(INDEX_BREADTH_DATASETS & {str(c) for c in candidates if c})


def is_corporate_action_record(record: Any) -> bool:
    """True for official corporate-action records, which never enter daily-close snapshots."""
    if getattr(record, "connector_id", None) == CORPORATE_ACTION_SOURCE_ID:
        return True
    metadata = getattr(record, "metadata", None)
    if not isinstance(metadata, Mapping):
        return False
    normalized = metadata.get("normalized_row")
    candidates = [metadata.get("dataset"), metadata.get("normalized_target"), metadata.get("normalized_dataset"),
                  metadata.get("storage_dataset")]
    if isinstance(normalized, Mapping):
        candidates.append(normalized.get("dataset"))
    return bool(CORPORATE_ACTION_RUN_FILE_DATASETS & {str(c) for c in candidates if c})


MINUTE_BAR_DATASET = "tw_price_1m"
MINUTE_BAR_CONNECTOR_IDS = frozenset({"tw-finmind-kbar-1m"})
MINUTE_BAR_SOURCE_DATASETS = frozenset({"TaiwanStockKBar"})


def is_minute_bar_record(record: Any) -> bool:
    """True for any record that belongs to the ``tw_price_1m`` dataset."""
    if getattr(record, "connector_id", None) in MINUTE_BAR_CONNECTOR_IDS:
        return True
    metadata = getattr(record, "metadata", None)
    if not isinstance(metadata, Mapping):
        return False
    normalized = metadata.get("normalized_row")
    candidates = [
        metadata.get("dataset"), metadata.get("normalized_target"), metadata.get("normalized_dataset"),
        metadata.get("storage_dataset"),
    ]
    if isinstance(normalized, Mapping):
        candidates.append(normalized.get("dataset"))
    if MINUTE_BAR_DATASET in {str(c) for c in candidates if c}:
        return True
    return str(metadata.get("source_dataset") or "") in MINUTE_BAR_SOURCE_DATASETS


def _connector_declares_minute_dataset(connector: Any) -> bool:
    if getattr(connector, "connector_id", None) in MINUTE_BAR_CONNECTOR_IDS:
        return True
    metadata = getattr(connector, "metadata", None)
    if isinstance(metadata, Mapping) and MINUTE_BAR_DATASET in {
        str(metadata.get("normalized_dataset") or ""), str(metadata.get("dataset") or "")}:
        return True
    return MINUTE_BAR_DATASET in {str(d) for d in (getattr(connector, "datasets", None) or ())}


def run_finished_at_iso(run: Any) -> str:
    value = run.to_dict().get("finished_at") or run.to_dict().get("started_at")
    return str(value or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"))


def run_date(run: Any) -> str:
    return run_finished_at_iso(run)[:10]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def record_ingest_usage(source_usage_store: SourceUsageDailyStore, connector_id: str, run: Any) -> None:
    date = run_date(run)
    existing = source_usage_store.get(date, connector_id)
    source_usage_store.upsert(
        SourceUsageDaily(
            date=date,
            source_id=connector_id,
            source_kind="data_source",
            ingest_run_count=(existing.ingest_run_count if existing else 0) + 1,
            query_count=existing.query_count if existing else 0,
            search_hit_count=existing.search_hit_count if existing else 0,
            persona_match_count=existing.persona_match_count if existing else 0,
            strategy_seed_yield_count=existing.strategy_seed_yield_count if existing else 0,
            strategy_promotion_count=existing.strategy_promotion_count if existing else 0,
            experiment_dependency_count=existing.experiment_dependency_count if existing else 0,
            active_strategy_dependency_count=existing.active_strategy_dependency_count if existing else 0,
            cost_estimate=existing.cost_estimate if existing else None,
        )
    )


def health_status_for_run(run: Any) -> str:
    if run.status.value == "completed":
        return SourceHealthStatus.DEGRADED.value if run.rejected_count else SourceHealthStatus.OK.value
    if run.status.value == "rejected":
        return SourceHealthStatus.DEGRADED.value
    return SourceHealthStatus.FAILED.value


def source_error_for_result(result: Any) -> str | None:
    if result.run.status.value == "completed":
        return None
    if result.dlq_entries:
        return str(result.dlq_entries[0].reason)
    event_messages = [event.message for event in result.run.events if event.message]
    return str(event_messages[-1]) if event_messages else f"source ingest run status={result.run.status.value}"


def provider_metadata_from_records(result: Any) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    for record in result.records:
        record_metadata = dict(record.metadata)
        for key in (
            "quota",
            "rate_limit",
            "provider_quota",
            "provider_rate_limit",
            "source_error",
            "readback_file_hash",
            "readback_timestamp",
        ):
            if key in record_metadata and key not in metadata:
                metadata[key] = record_metadata[key]
    return metadata


def source_health_outcome(result: Any) -> dict[str, Any]:
    """Project the scheduler's typed receipt truth onto SourceHealth."""
    if result.run.status.value == "completed":
        return {
            "schema_version": "source_health_outcome.v1",
            "classification": "success",
            "category": "success",
            "code": "completed",
            "retryable": False,
        }
    typed_failure = dict(result.typed_failure) if isinstance(result.typed_failure, Mapping) else {}
    category = str(typed_failure.get("category") or "unknown")
    classification = {
        "external_egress": "policy_denial",
        "credential": "credential_unavailable",
        "provider": "provider_failure",
    }.get(category, "failure")
    return {
        "schema_version": "source_health_outcome.v1",
        "classification": classification,
        "category": category,
        "code": str(typed_failure.get("code") or "source_ingest_failed"),
        "error_type": str(typed_failure.get("error_type") or "UnknownSourceFailure"),
        "retryable": bool(typed_failure.get("retryable", False)),
    }


def source_timestamp_state_for_result(
    result: Any,
    *,
    now: datetime | None = None,
    future_tolerance_seconds: int = 300,
) -> tuple[str | None, str]:
    timestamps: list[datetime] = []
    explicit_candidate_seen = False
    for record in result.records:
        metadata = dict(record.metadata)
        normalized_row = metadata.get("normalized_row")
        # collector daily prices are available from their publication; freshness is about the last fetch
        candidates: list[Any] = [metadata.get("collector_capture_time")]
        if isinstance(normalized_row, Mapping):
            candidates.extend(
                normalized_row.get(key)
                for key in ("available_time", "as_of_time", "event_time", "timestamp", "date")
            )
        candidates.extend(
            metadata.get(key)
            for key in ("available_time", "as_of_time", "event_time", "source_timestamp", "date")
        )
        for candidate in candidates:
            if candidate in (None, ""):
                continue
            explicit_candidate_seen = True
            parsed = _parse_utc_datetime(candidate)
            if parsed is not None:
                timestamps.append(parsed)
                break
    if not timestamps:
        return None, "invalid" if explicit_candidate_seen else "missing"
    latest = max(timestamps).replace(microsecond=0)
    captured_at = now or datetime.now(timezone.utc)
    if captured_at.tzinfo is None:
        captured_at = captured_at.replace(tzinfo=timezone.utc)
    captured_at = captured_at.astimezone(timezone.utc)
    status = (
        "future"
        if latest > captured_at + timedelta(seconds=future_tolerance_seconds)
        else "valid"
    )
    return latest.isoformat().replace("+00:00", "Z"), status


def source_timestamp_for_result(result: Any, *, future_tolerance_seconds: int = 300) -> str | None:
    return source_timestamp_state_for_result(result, future_tolerance_seconds=future_tolerance_seconds)[0]


def persist_ingest_receipt(
    store: JsonlIngestScheduleStore,
    result: Any,
    evidence_refs: Mapping[str, Any],
    *,
    status: str | None = None,
    typed_failure: Mapping[str, Any] | None = None,
    future_tolerance_seconds: int = 300,
) -> IngestReceipt:
    run = result.run.to_dict()
    storage_refs = evidence_refs.get("storage_refs")
    ids = evidence_refs.get("evidence_bundle_ids")
    if (isinstance(storage_refs, _CollectorMarketRefs)
            and (storage_refs.origins or storage_refs.get("breadth_keyed_base"))
            and storage_refs.written_ids and ids):
        if not storage_refs.written_ids.issubset(ids):
            raise SourceEvidenceError("Collector written groups missing from bundle evidence")
        digest = sha256(json.dumps(ids, separators=(",", ":")).encode()).hexdigest()
        evidence_refs = {**evidence_refs, "collector_written_ids_sha256": _collector_written_proof(
            result.run.ingest_run_id, len(ids), ids[-1], digest, storage_refs.written_ids)}
    source_timestamp, source_timestamp_status = source_timestamp_state_for_result(
        result,
        future_tolerance_seconds=future_tolerance_seconds,
    )
    receipt = IngestReceipt(
        ingest_run_id=result.run.ingest_run_id,
        connector_id=result.run.connector_id,
        status=status or result.run.status.value,
        trigger_type=result.run.trigger_type,
        trace_id=result.run.trace_id,
        started_at=str(run["started_at"]),
        finished_at=run.get("finished_at"),
        raw_count=int(result.run.raw_count or 0),
        normalized_count=int(result.run.normalized_count or 0),
        rejected_count=int(result.run.rejected_count or 0),
        watermark=result.watermark.value if result.watermark else None,
        source_timestamp=source_timestamp,
        source_timestamp_status=source_timestamp_status,
        evidence_refs={key: value for key, value in evidence_refs.items() if key != "storage_refs"},
        storage_refs=dict(storage_refs) if isinstance(storage_refs, Mapping) else {},
        typed_failure=(
            dict(typed_failure)
            if typed_failure is not None
            else (dict(result.typed_failure) if result.typed_failure is not None else None)
        ),
    )
    return store.upsert_receipt(receipt)


def post_processing_typed_failure(exc: Exception, *, stage: str) -> dict[str, Any]:
    return {
        "schema_version": "source_ingest_typed_failure.v1",
        "category": "persistence",
        "code": getattr(exc, "typed_code", None) or "post_processing_failed",
        "error_type": type(exc).__name__,
        "retryable": isinstance(exc, OSError),
        "stage": stage,
        **(getattr(exc, "typed_detail", None) or {}),
    }


def search_refresh_event_summary(refresh: dict[str, Any]) -> dict[str, Any]:
    search_service = refresh.get("search_service") if isinstance(refresh.get("search_service"), dict) else {}
    return {
        "schema_version": "source_search_refresh_observed.v1",
        "status": refresh.get("status"),
        "configured": bool(refresh.get("configured")),
        "ingest_run_id": refresh.get("ingest_run_id"),
        "attempted_at": refresh.get("attempted_at"),
        "search_url": refresh.get("search_url"),
        "http_status": refresh.get("http_status"),
        "pipeline_run_id": search_service.get("pipeline_run_id"),
        "freshness_status": search_service.get("freshness_status"),
        "freshness_within_sla": search_service.get("freshness_within_sla"),
        "materialized": search_service.get("materialized"),
        "materialized_matches_completion": search_service.get("materialized_matches_completion"),
        "error": refresh.get("error"),
    }


def record_search_refresh_event(store: JsonlIngestScheduleStore, run: Any, refresh: dict[str, Any]) -> None:
    summary = search_refresh_event_summary(refresh)
    run.events.append(
        IngestEvent(
            event_type="SearchIndexRefreshObserved",
            ingest_run_id=run.ingest_run_id,
            status=run.status,
            trace_id=run.trace_id,
            message=json.dumps(summary, sort_keys=True, separators=(",", ":")),
        )
    )
    store.upsert_run(run)


def notify_search_index_refresh(
    search_ingest_notify_url: str,
    ingest_run_id: str,
    *,
    connector_id: str | None = None,
    source_type: str | None = None,
    trace_id: str | None = None,
    normalized_count: int = 0,
    evidence_refs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """POST source completion to search service and return a compact observable summary."""
    attempted_at = utc_now_iso()
    summary: dict[str, Any] = {
        "schema_version": "source_search_refresh_notification.v1",
        "ingest_run_id": ingest_run_id,
        "configured": bool(search_ingest_notify_url),
        "status": "not_configured",
        "attempted_at": attempted_at,
        "search_url": search_ingest_notify_url or None,
        "search_service": None,
    }
    if not search_ingest_notify_url:
        return summary
    evidence_refs = evidence_refs or {}
    try:
        payload = json.dumps(
            {
                "ingest_run_id": ingest_run_id,
                "connector_id": connector_id,
                "source_type": source_type,
                "trace_id": trace_id,
                "normalized_count": normalized_count,
                "source_ids": list(evidence_refs.get("source_ids") or []),
                "evidence_bundle_id": evidence_refs.get("evidence_bundle_id"),
                "knowledge_object_ids": list(evidence_refs.get("knowledge_object_ids") or []),
                "materialize": True,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{search_ingest_notify_url}/api/search/index/source-completions",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as response:  # noqa: S310
            body = response.read().decode("utf-8")
            search_payload = json.loads(body) if body else {}
        truth = search_payload.get("truth") if isinstance(search_payload, dict) else {}
        if not isinstance(truth, dict):
            truth = {}
        summary.update(
            {
                "status": "refreshed" if truth.get("index_refreshed") else "accepted",
                "http_status": response.getcode(),
                "search_service": {
                    "schema_version": "source_search_refresh_service_summary.v1",
                    "pipeline_run_id": truth.get("pipeline_run_id"),
                    "freshness_status": truth.get("freshness_status"),
                    "freshness_within_sla": truth.get("freshness_within_sla"),
                    "materialized": truth.get("materialized"),
                    "materialized_at": truth.get("materialized_at"),
                    "materialized_matches_completion": truth.get("materialized_matches_completion"),
                },
            }
        )
        return summary
    except Exception as exc:  # noqa: BLE001 - ingest completion must remain non-blocking.
        summary.update({"status": "notify_failed", "error": str(exc)[:300]})
        return summary


def result_error(result: Any) -> str:
    if result.dlq_entries:
        return str(result.dlq_entries[0].reason)
    return f"source ingest run ended with status={result.run.status.value}"


_UNSET_WATERMARK = object()


def _corporate_action_cursor_order(cursor: str) -> tuple[str, int, int]:
    """Monotonic collector cursor ordering: partial ``<base>|items=<n>`` < complete ``<base>``."""
    if "|items=" in cursor:
        base, _, raw_n = cursor.rpartition("|items=")
        try:
            return (base, 0, int(raw_n))
        except ValueError:
            return (cursor, 1, 0)
    return (cursor, 1, 0)


def _corporate_action_cursor_committed(receipt_watermark: str | None, committed_watermark: str | None) -> bool:
    """True when ``receipt_watermark`` is at or before ``committed_watermark``."""
    if not receipt_watermark or not committed_watermark:
        return False
    return _corporate_action_cursor_order(receipt_watermark) <= _corporate_action_cursor_order(committed_watermark)


_ZERO_ROW_REJECTION = "scheduled ingest returned zero rows without explicit no-new-data marker"


class IngestPipelineService:
    """Consolidated ingest execution and post-processing pipeline service."""

    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self.corporate_action_recovery_error: str | None = None
        self._corporate_action_index_committed_runs: set[str] = set()
        if getattr(runtime, "store", None) is not None and getattr(runtime, "market_data_storage_writer", None) is not None:
            try:
                self.recover_pending_corporate_action_index()
            except (OSError, CorporateActionUnavailable, SourceEvidenceError) as exc:
                self.corporate_action_recovery_error = f"{type(exc).__name__}: {exc}"[:300]

    @property
    def manager(self) -> IngestManager:
        return self.runtime.manager

    @property
    def store(self) -> JsonlIngestScheduleStore:
        return self.runtime.store

    @property
    def connector_store(self) -> JsonlConfiguredConnectorStore:
        return self.runtime.connector_store

    @property
    def schedule_config_store(self) -> JsonlConnectorScheduleStore:
        return self.runtime.schedule_config_store

    @property
    def configured_fetcher(self) -> ConfiguredConnectorFetcher:
        return self.runtime.configured_fetcher

    @property
    def evidence_repository(self) -> Any:
        return self.runtime.evidence_repository

    @property
    def evidence_builder(self) -> EvidenceBundleBuilder:
        return self.runtime.evidence_builder

    @property
    def dead_letter_queue(self) -> DeadLetterQueue:
        return self.runtime.dead_letter_queue

    @property
    def scheduler(self) -> IngestionScheduler:
        return self.runtime.scheduler

    @property
    def replay_processor(self) -> DeadLetterReplayProcessor:
        return self.runtime.replay_processor

    @property
    def source_health_store(self) -> SourceHealthStore:
        return self.runtime.source_health_store

    @property
    def source_usage_store(self) -> SourceUsageDailyStore:
        return self.runtime.source_usage_store

    @property
    def latest_market_snapshot_store(self) -> LatestMarketSnapshotStore:
        return self.runtime.latest_market_snapshot_store

    @property
    def market_data_storage_writer(self) -> MarketDataStorageWriter:
        return self.runtime.market_data_storage_writer

    @property
    def distillation_job_queue(self) -> DistillationJobQueue:
        return self.runtime.distillation_job_queue

    def inline_fetch(self, records: tuple[SourceRecord, ...], next_watermark: str | None) -> Any:
        return lambda _watermark: IngestBatch(records=records, next_watermark=next_watermark)

    def configured_fetch(
        self,
        connector_id: str,
        *,
        trace_id: str = "",
        job_parameters: dict[str, Any] | None = None,
    ) -> Any:
        return lambda watermark: self.configured_fetcher.fetch_batch(
            connector_id,
            watermark,
            trace_id=trace_id,
            job_parameters=job_parameters,
        )

    def update_source_health_and_usage(
        self,
        *,
        connector: SourceConnector,
        result: Any,
        storage_refs: dict[str, Any],
    ) -> None:
        finished_at = run_finished_at_iso(result.run)
        existing = self.source_health_store.get(connector.connector_id)
        previous_failures = int((existing.metadata.get("failure_count") if existing else 0) or 0)
        status = health_status_for_run(result.run)
        source_error = source_error_for_result(result)
        failure_count = 0 if result.run.status.value == "completed" else previous_failures + 1
        fetch_state = self.connector_store.get_fetch_state(connector.connector_id)
        config = self.connector_store.get_config(connector.connector_id)
        total_attempts = max(1, int(fetch_state.get("attempts") or 0))
        failed_attempts = int(fetch_state.get("failed_attempts") or 0)
        watermark = result.watermark.value if result.watermark else None
        health = SourceHealth(
            source_id=connector.connector_id,
            source_kind="data_source",
            status=status,
            last_success_at=finished_at if result.run.status.value == "completed" else (existing.last_success_at if existing else None),
            last_failure_at=finished_at if result.run.status.value != "completed" else (existing.last_failure_at if existing else None),
            latest_watermark=watermark,
            row_count_last_run=int(result.run.normalized_count or 0),
            rejected_count_last_run=int(result.run.rejected_count or 0),
            schema_hash=self.runtime._connector_schema_hash(connector, config.fetch if config else None),
            staleness_seconds=self.runtime._connector_freshness_summary(connector.connector_id).get("staleness_seconds"),
            error_rate_7d=min(1.0, failed_attempts / total_attempts),
            cost_estimate_30d=existing.cost_estimate_30d if existing else None,
            metadata={
                **(dict(existing.metadata) if existing else {}),
                "last_ingest_run_id": result.run.ingest_run_id,
                "last_run_status": result.run.status.value,
                "last_outcome": source_health_outcome(result),
                "source_error": source_error,
                "failure_count": failure_count,
                "storage_refs": storage_refs,
                **provider_metadata_from_records(result),
            },
        )
        self.source_health_store.upsert(health)
        record_ingest_usage(self.source_usage_store, connector.connector_id, result.run)

    def result_payload(
        self,
        result: Any,
        evidence_refs: dict[str, Any] | None = None,
        source_search_refresh: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        receipt = self.store.get_receipt(result.run.ingest_run_id)
        return {
            "run": result.run.to_dict(),
            "watermark": result.watermark.to_dict() if result.watermark else None,
            "records": [record.to_dict() for record in result.records],
            "evidence_refs": evidence_refs
            or {
                "source_ids": [],
                "evidence_item_ids": [],
                "evidence_bundle_id": None,
                "knowledge_object_ids": [],
            },
            "storage_refs": (evidence_refs or {}).get("storage_refs"),
            "source_search_refresh": source_search_refresh,
            "dlq_entries": [entry.to_dict() for entry in result.dlq_entries],
            "audit_actions": [action.to_dict() for action in result.audit_actions],
            "frontier_id": getattr(result, "frontier_id", None),
            "receipt": receipt.to_dict() if receipt is not None else None,
        }

    def _empty_industry_list_failure(self, connector: SourceConnector, result: Any) -> Any:
        """A genuinely empty official industry list carries its own typed reason, not the generic zero-row rejection."""
        from .chip_publication_schedule import is_company_profile_connector
        failure = result.typed_failure
        if (result.run.status.value != "failed" or result.run.raw_count != 0 or not failure
                or failure.get("code") != "source_evidence_rejected"
                or failure.get("error_type") != "SourceEvidenceError"
                or not any(entry.reason == _ZERO_ROW_REJECTION for entry in result.dlq_entries)
                or not is_company_profile_connector(connector.connector_id)):
            return result
        from .connector_definitions import TW_CHIP_REFRESH_PROFILES
        from .market_data_storage import INDUSTRY_LIST_REFUSED_CODE, latest_stored_industry_codes
        venue_ids = TW_CHIP_REFRESH_PROFILES[connector.connector_id]["venues"]
        venues = "/".join(str(v).upper() for v in venue_ids)
        stored_lists = [latest_stored_industry_codes(self.market_data_storage_writer.root, v) for v in venue_ids]
        stored = sum(len(c) for c in stored_lists if c is not None) if any(c is not None for c in stored_lists) else None
        return replace(result, typed_failure={
            **failure, "category": "persistence", "code": INDUSTRY_LIST_REFUSED_CODE, "retryable": False,
            "venue": venues, "received": 0, "stored": stored, "reason": "empty"})

    def run_job(
        self,
        *,
        connector: SourceConnector,
        trace_id: str,
        trigger_type: str,
        fetch_batch: Any,
        frontier_id: str | None = None,
    ) -> tuple[Any, dict[str, Any], dict[str, Any] | None]:
        self.runtime._assert_connector_lifecycle_allows_run(connector)
        connector_tenant = _resolve_connector_tenant(connector, runtime=self.runtime)
        starting_watermark = self.store.get_watermark(connector.connector_id)

        effective_fetch_batch = fetch_batch
        if connector_tenant:
            def tenant_stamped_fetch_batch(watermark: str | None) -> Any:
                fetched = fetch_batch(watermark)
                if not isinstance(fetched, IngestBatch):
                    # Finish the fetch before stamping any part of a plain iterator.
                    records = tuple(fetched)
                    return tuple(stamp_source_record_tenant(r, connector_tenant) for r in records)
                try:
                    return replace(
                        fetched,
                        records=tuple(stamp_source_record_tenant(r, connector_tenant) for r in fetched.records),
                        derived_records=tuple(
                            stamp_source_record_tenant(r, connector_tenant) for r in fetched.derived_records
                        ),
                    )
                except BaseException:
                    # A failed fetch never reaches the scheduler's ownership boundary.
                    release_collector_delivery(fetched.collector_delivery)
                    raise
            effective_fetch_batch = tenant_stamped_fetch_batch

        result = self.scheduler.run_once(
            connector_id=connector.connector_id,
            trace_id=trace_id,
            trigger_type=trigger_type,
            fetch_batch=effective_fetch_batch,
            frontier_id=frontier_id,
            defer_commit=True,
        )
        pending_delivery = result.collector_delivery
        post_processing_stage = "initial_receipt"
        watermark_updated = False
        try:
            result = self._empty_industry_list_failure(connector, result)
            evidence_refs: dict[str, Any] = {
                "source_ids": [],
                "evidence_item_ids": [],
                "evidence_bundle_id": None,
                "knowledge_object_ids": [],
                "storage_refs": {},
            }
            initial_receipt_status = "processing" if result.run.status.value == "completed" else result.run.status.value
            persist_ingest_receipt(
                self.store,
                result,
                evidence_refs,
                status=initial_receipt_status,
                future_tolerance_seconds=self.runtime.SOURCE_TIMESTAMP_FUTURE_TOLERANCE_SECONDS,
            )
            post_processing_stage = "audit"
            self.runtime._append_audit_actions(result.audit_actions)
            post_processing_stage = "market_storage"
            storage_refs = self._persist_collector_market_storage(result)
            evidence_refs["storage_refs"] = storage_refs
            post_processing_stage = "latest_market_snapshot"
            market_snapshots = persist_latest_market_snapshots(
                self.latest_market_snapshot_store,
                result,
                connector=connector,
            )
            evidence_refs["market_snapshots"] = market_snapshots
            post_processing_stage = "source_evidence"
            evidence_refs = persist_source_evidence_refs(
                self.manager,
                self.evidence_repository,
                self.evidence_builder,
                self.distillation_job_queue,
                result,
                storage_refs=storage_refs,
            )
            evidence_refs["storage_refs"] = storage_refs
            evidence_refs["market_snapshots"] = market_snapshots
            post_processing_stage = "source_health_usage"
            self.update_source_health_and_usage(connector=connector, result=result, storage_refs=storage_refs)
            corporate_action_index_state = self._pending_corporate_action_index_state(
                connector=connector,
                result=result,
            )
            if corporate_action_index_state is not None:
                evidence_refs["corporate_action_index"] = corporate_action_index_state
            post_processing_stage = "receipt_finalize"
            persist_ingest_receipt(
                self.store,
                result,
                evidence_refs,
                future_tolerance_seconds=self.runtime.SOURCE_TIMESTAMP_FUTURE_TOLERANCE_SECONDS,
            )
            if result.run.status.value == "completed":
                post_processing_stage = "delivery_acknowledgement"
                if pending_delivery is not None:
                    pending_delivery.acknowledge()
                    pending_delivery = None
                post_processing_stage = "watermark"
                if result.watermark is not None:
                    self.store.update_watermark(result.watermark)
                    watermark_updated = True
            # One observed write per final outcome: only after delivery ack and watermark succeeded.
            post_processing_stage = "observed_state"
            self.runtime.record_run_observed_state(
                connector.connector_id,
                run_status=result.run.status.value,
                records=result.records,
                run_id=result.run.ingest_run_id,
            )
            if result.run.status.value == "completed" and connector.connector_id == CORPORATE_ACTION_SOURCE_ID:
                post_processing_stage = "corporate_action_index"
                self._publish_corporate_action_index(
                    connector=connector,
                    result=result,
                    receipt=self.store.get_receipt(result.run.ingest_run_id),
                    starting_watermark=starting_watermark,
                )
                self.corporate_action_recovery_error = None
                if corporate_action_index_state is not None:
                    evidence_refs["corporate_action_index"] = {
                        **corporate_action_index_state,
                        "status": "published",
                    }
        except Exception as exc:
            if post_processing_stage == "initial_receipt":
                # There is no processing receipt to mark failed yet.
                raise
            if result.run.ingest_run_id in self._corporate_action_index_committed_runs:
                # SQLite already committed this run's verified corporate actions.
                # Preserve the committed Source receipt (corporate_action_index.status="pending"),
                # watermark, and observed state so restart or the next verified run
                # idempotently marks the receipt "published" without Source/index drift.
                self._corporate_action_index_committed_runs.discard(result.run.ingest_run_id)
                self.corporate_action_recovery_error = f"{type(exc).__name__}: {exc}"[:300]
                raise
            if post_processing_stage == "corporate_action_index":
                self.corporate_action_recovery_error = f"{type(exc).__name__}: {exc}"[:300]
            if watermark_updated:
                rollback_watermark = starting_watermark or SourceWatermark(
                    connector_id=connector.connector_id,
                    source_type=connector.source_type.value,
                    value=None,
                    updated_at="1970-01-01T00:00:00Z",
                    last_ingest_run_id=None,
                )
                try:
                    self.store.update_watermark(rollback_watermark)
                except Exception:  # noqa: BLE001 - preserve the original post-processing failure
                    pass
            persist_ingest_receipt(
                self.store,
                replace(result, watermark=starting_watermark),
                evidence_refs,
                status="failed",
                typed_failure=post_processing_typed_failure(exc, stage=post_processing_stage),
                future_tolerance_seconds=self.runtime.SOURCE_TIMESTAMP_FUTURE_TOLERANCE_SECONDS,
            )
            self.runtime.record_run_observed_state(connector.connector_id, run_status="failed")
            raise
        finally:
            self._corporate_action_index_committed_runs.discard(result.run.ingest_run_id)
            release_collector_delivery(pending_delivery)
        source_search_refresh: dict[str, Any] | None = None
        if result.run.status.value == "completed":
            self.store.clear_failure_repeat(connector.connector_id)
            source_search_refresh = notify_search_index_refresh(
                self.runtime.SEARCH_INGEST_NOTIFY_URL,
                result.run.ingest_run_id,
                connector_id=connector.connector_id,
                source_type=connector.source_type.value,
                trace_id=result.run.trace_id,
                normalized_count=result.run.normalized_count,
                evidence_refs=evidence_refs,
            )
            record_search_refresh_event(self.store, result.run, source_search_refresh)
        return result, evidence_refs, source_search_refresh

    @staticmethod
    def _pending_corporate_action_index_state(
        *,
        connector: SourceConnector,
        result: Any,
    ) -> dict[str, Any] | None:
        """Compact durable marker recorded on verified corporate-action receipts pending index publication."""
        if (
            connector.connector_id != CORPORATE_ACTION_SOURCE_ID
            or result.run.status.value != "completed"
            or not isinstance(getattr(result, "collector_delivery", None), CollectorDelivery)
        ):
            return None
        accepted = [
            record for record in result.records
            if not record.is_rejected and record.metadata.get("dataset") in CORPORATE_ACTION_RUN_FILE_DATASETS
        ]
        if not accepted:
            return None
        action_row_count = sum(
            1 for record in accepted if record.metadata.get("dataset") == CORPORATE_ACTION_DATASET
        )
        return {
            "status": "pending",
            "verified_collector_delivery": True,
            "accepted_count": len(accepted),
            "action_row_count": action_row_count,
        }

    @staticmethod
    def _corporate_action_pending_state(receipt: IngestReceipt) -> Mapping[str, Any] | None:
        if receipt.connector_id != CORPORATE_ACTION_SOURCE_ID or receipt.status != "completed":
            return None
        state = receipt.evidence_refs.get("corporate_action_index")
        if (
            not isinstance(state, Mapping)
            or state.get("status") != "pending"
            or state.get("verified_collector_delivery") is not True
        ):
            return None
        return state

    def _load_corporate_action_rows_from_receipt(
        self,
        receipt: IngestReceipt,
        state: Mapping[str, Any],
    ) -> list[Mapping[str, Any]]:
        """Read verified corporate-action rows from a committed receipt's normalized run files."""
        storage_refs = receipt.storage_refs if isinstance(receipt.storage_refs, Mapping) else {}
        if int(storage_refs.get("unlisted_ref_count") or 0) > 0:
            raise CorporateActionUnavailable("pending corporate-action receipt has unlisted normalized refs")
        normalized_refs = [
            ref for ref in (storage_refs.get("normalized_refs") or ())
            if isinstance(ref, Mapping) and str(ref.get("dataset") or "") in CORPORATE_ACTION_RUN_FILE_DATASETS
        ]
        ref_counts = storage_refs.get("ref_counts") if isinstance(storage_refs.get("ref_counts"), Mapping) else {}
        expected_refs = int(ref_counts.get("normalized") or 0)
        if expected_refs and len(normalized_refs) < expected_refs:
            raise CorporateActionUnavailable("pending corporate-action normalized run file is missing")
        expected_accepted = int(state.get("accepted_count") or 0)
        expected_actions = int(state.get("action_row_count") or 0)
        accepted_loaded = 0
        rows: list[Mapping[str, Any]] = []
        seen_uris: set[str] = set()
        for ref in normalized_refs:
            uri = str(ref.get("uri") or "")
            if not uri or uri in seen_uris:
                continue
            seen_uris.add(uri)
            path = Path(uri)
            if not path.is_file():
                raise CorporateActionUnavailable(f"pending corporate-action normalized file missing: {path.name}")
            try:
                with path.open("rt", encoding="utf-8") as handle:
                    for line in handle:
                        text = line.strip()
                        if not text:
                            continue
                        entry = json.loads(text)
                        if (
                            not isinstance(entry, Mapping)
                            or entry.get("connector_id") != CORPORATE_ACTION_SOURCE_ID
                            or entry.get("dataset") not in CORPORATE_ACTION_RUN_FILE_DATASETS
                        ):
                            continue
                        accepted_loaded += 1
                        if entry.get("dataset") == CORPORATE_ACTION_DATASET:
                            meta = entry.get("metadata")
                            nrow = meta.get("normalized_row") if isinstance(meta, Mapping) else None
                            if not isinstance(nrow, Mapping):
                                raise CorporateActionUnavailable("pending corporate-action row missing normalized_row")
                            rows.append(nrow)
            except CorporateActionUnavailable:
                raise
            except (OSError, ValueError) as exc:
                raise CorporateActionUnavailable("pending corporate-action normalized file is unreadable") from exc
        if accepted_loaded < expected_accepted or len(rows) < expected_actions:
            raise CorporateActionUnavailable("pending corporate-action normalized files are incomplete")
        return rows

    def _mark_corporate_action_receipt_status(self, receipt: IngestReceipt, status: str) -> IngestReceipt:
        state = receipt.evidence_refs.get("corporate_action_index")
        if not isinstance(state, Mapping) or state.get("status") == status:
            return receipt
        updated = replace(
            receipt,
            evidence_refs={
                **receipt.evidence_refs,
                "corporate_action_index": {**dict(state), "status": status},
            },
        )
        return self.store.upsert_receipt(updated)

    def _pending_corporate_action_protected_paths(self, connector_id: str) -> tuple[Path, ...]:
        """Protect normalized run files of pending committed corporate-action receipts from B2 pruning."""
        if connector_id != CORPORATE_ACTION_SOURCE_ID:
            return ()
        watermark = self.store.get_watermark(CORPORATE_ACTION_SOURCE_ID)
        committed_value = watermark.value if watermark is not None else None
        if not committed_value:
            return ()
        snapshot = self.store.read_connector_freshness_snapshot(CORPORATE_ACTION_SOURCE_ID)
        protected: list[Path] = []
        for receipt in snapshot.get("receipts", ()):
            if self._corporate_action_pending_state(receipt) is None:
                continue
            if not _corporate_action_cursor_committed(receipt.watermark, committed_value):
                continue
            storage_refs = receipt.storage_refs if isinstance(receipt.storage_refs, Mapping) else {}
            for ref in storage_refs.get("normalized_refs") or ():
                if isinstance(ref, Mapping) and str(ref.get("dataset") or "") in CORPORATE_ACTION_RUN_FILE_DATASETS:
                    uri = str(ref.get("uri") or "")
                    if uri:
                        protected.append(Path(uri))
        return tuple(protected)

    def recover_pending_corporate_action_index(
        self,
        *,
        committed_watermark: Any = _UNSET_WATERMARK,
        exclude_run_id: str | None = None,
        mark_uncommitted_superseded: bool = False,
    ) -> int:
        """Idempotently publish pending committed corporate-action receipts in arrival order.

        Only receipts with ``status == "completed"``, a verified Collector delivery
        marker, and a watermark at or before ``committed_watermark`` are published.
        Uncommitted receipts (interrupted before watermark commit) remain invisible
        and, once a later committed run completes, are marked ``superseded_uncommitted``.
        """
        watermark = (
            self.store.get_watermark(CORPORATE_ACTION_SOURCE_ID)
            if committed_watermark is _UNSET_WATERMARK
            else committed_watermark
        )
        committed_value = watermark.value if watermark is not None else None
        if not committed_value and not mark_uncommitted_superseded:
            return 0
        snapshot = self.store.read_connector_freshness_snapshot(CORPORATE_ACTION_SOURCE_ID)
        published_runs = 0
        for receipt in snapshot.get("receipts", ()):
            if exclude_run_id is not None and receipt.ingest_run_id == exclude_run_id:
                continue
            state = self._corporate_action_pending_state(receipt)
            if state is None:
                continue
            if _corporate_action_cursor_committed(receipt.watermark, committed_value):
                rows = self._load_corporate_action_rows_from_receipt(receipt, state)
                persist_verified_actions(self.market_data_storage_writer.root, rows)
                self._mark_corporate_action_receipt_status(receipt, "published")
                published_runs += 1
            elif mark_uncommitted_superseded:
                self._mark_corporate_action_receipt_status(receipt, "superseded_uncommitted")
        return published_runs

    def _publish_corporate_action_index(
        self,
        *,
        connector: SourceConnector,
        result: Any,
        receipt: IngestReceipt | None,
        starting_watermark: Any = _UNSET_WATERMARK,
    ) -> int:
        """Publish verified corporate actions to the in-process index only after committed receipt."""
        if (
            connector.connector_id != CORPORATE_ACTION_SOURCE_ID
            or result.run.status.value != "completed"
            or not isinstance(getattr(result, "collector_delivery", None), CollectorDelivery)
            or receipt is None
            or receipt.status != "completed"
            or receipt.ingest_run_id != result.run.ingest_run_id
        ):
            return 0
        prior_watermark = (
            self.store.get_watermark(CORPORATE_ACTION_SOURCE_ID)
            if starting_watermark is _UNSET_WATERMARK
            else starting_watermark
        )
        recovered = self.recover_pending_corporate_action_index(
            committed_watermark=prior_watermark,
            exclude_run_id=result.run.ingest_run_id,
            mark_uncommitted_superseded=True,
        )
        accepted = [
            record for record in result.records
            if not record.is_rejected and record.metadata.get("dataset") in CORPORATE_ACTION_RUN_FILE_DATASETS
        ]
        if not accepted:
            return recovered
        rows = [
            record.metadata["normalized_row"]
            for record in accepted
            if record.metadata.get("dataset") == CORPORATE_ACTION_DATASET
        ]
        persist_verified_actions(self.market_data_storage_writer.root, rows)
        self._corporate_action_index_committed_runs.add(result.run.ingest_run_id)
        self._mark_corporate_action_receipt_status(receipt, "published")
        self._corporate_action_index_committed_runs.discard(result.run.ingest_run_id)
        return recovered + len(rows)

    def _persist_collector_market_storage(self, result: Any) -> dict[str, Any]:
        """Replay verified market rows through their completed persisted receipt.

        Raw cache/cursors alone never suppress a write. Reuse requires the same
        tenant/item/hash/PIT row in an existing normalized partition and its own
        completed receipt; new/corrected rows still use the normal writer.
        """
        connector = self.manager.get_connector(result.run.connector_id)
        if (not isinstance(getattr(result, "collector_delivery", None), CollectorDelivery)
                or connector is None or connector.source_type.value != "market"):
            return persist_market_data_storage_refs(self.manager, self.market_data_storage_writer, result)
        refs = _CollectorMarketRefs()
        fresh = []
        reused_files: dict[str, set[tuple[str, str, str]]] = {}
        reused_receipts: dict[str, IngestReceipt] = {}
        requested = {_collector_market_group(r)[-2:] for r in result.records
                     if not r.is_rejected and not _breadth_backfill(r)
                     and r.metadata.get("dataset") not in SURVIVORSHIP_AUX_KEYED_DATASETS}
        owners: dict[tuple[str, str, str], tuple[Path, str, list[IngestReceipt]]] = {}
        for receipt in self.store.read_freshness_snapshot()["receipts"]:
            if receipt.status != "completed" or receipt.connector_id != connector.connector_id:
                continue
            # Compacted receipts rebuild refs from files that still exist.
            # A surviving raw run must not mask a missing normalized file.
            raw_paths = {_collector_run_file(r): Path(r["uri"]) for r in receipt.storage_refs.get("raw_refs", ())
                         if (r["dataset"], r["date"]) in requested}
            for ref in receipt.storage_refs.get("normalized_refs", ()):
                key = (ref["dataset"], ref["date"])
                if key not in requested:
                    continue
                uri = str(ref["uri"])
                run_file = _collector_run_file(ref)
                raw_path = raw_paths.pop(run_file, None)
                if key[0] in CORPORATE_ACTION_RUN_FILE_DATASETS and not Path(uri).exists():
                    continue
                if raw_path is None:
                    raise SourceEvidenceError("Collector completed receipt is missing the source partition")
                # The producer attests the whole file. After retention, each
                # replay can attest only the origins that it actually delivered.
                raw, normalized, receipts = owners.setdefault(run_file, (raw_path, uri, []))
                if (raw, normalized) != (raw_path, uri):
                    raise SourceEvidenceError("Collector completed receipts disagree on partition paths")
                if Path(uri).stem == receipt.ingest_run_id:
                    receipts[:] = [receipt]
                elif not receipts or receipts[0].ingest_run_id != Path(uri).stem:
                    receipts.append(receipt)
            if any(k[0] not in CORPORATE_ACTION_RUN_FILE_DATASETS for k in raw_paths):
                raise SourceEvidenceError("Collector completed receipt is missing the normalized partition")

        origins_by_identity = {}
        unverified = set()
        proofs = {}
        for run_file, (raw_path, uri, receipts) in owners.items():
            for receipt in receipts:
                if receipt.ingest_run_id not in proofs:
                    proofs[receipt.ingest_run_id] = _collector_receipt_ids(receipt, result.records)
            for stored in _collector_partition_rows(Path(uri), raw_path=raw_path):
                origin = _collector_market_group(stored)
                if origin[0] != connector.connector_id or origin[-2:] != run_file[:2]:
                    raise SourceEvidenceError("Collector normalized row does not match completed bundle receipt")
                identity = _collector_row_identity(stored)
                evidence_id = _collector_evidence_id(origin)
                owner = next((r for r in receipts if evidence_id in proofs[r.ingest_run_id]), None)
                if owner is None:
                    if receipts[0].ingest_run_id == Path(uri).stem:
                        raise SourceEvidenceError("Collector normalized row does not match completed bundle receipt")
                    unverified.add(identity)
                    continue
                refs.pages.setdefault(origin, set()).add(uri)
                origins_by_identity.setdefault(identity, {})[origin[3]] = (origin, uri, owner)

        pending = set()
        for record in result.records:
            group = _collector_market_group(record)
            key = group[-2:]
            if record.is_rejected or _breadth_backfill(record) or key[0] in SURVIVORSHIP_AUX_KEYED_DATASETS:
                # Keyed auxiliary partitions deduplicate unchanged records and preserve coverage idempotently.
                fresh.append(record)
                continue
            identity = _collector_row_identity(record)
            matches = origins_by_identity.get(identity)
            if matches:
                origin, uri, owner = matches.get(group[3]) or next(iter(matches.values()))
                refs.origins[(*identity, group[3])] = (origin, uri)
                run_file = (*key, Path(uri).name)
                reused_receipts[owner.ingest_run_id] = owner
                reused_files.setdefault(owner.ingest_run_id, set()).add(run_file)
            elif identity in unverified:
                raise SourceEvidenceError("Collector row lacks a completed bundle receipt")
            else:
                # Repeated deliveries within one tick share a single new row
                # only for the same physical bundle, capture and payload.
                pending_key = (*identity, group[3], record.metadata.get("collector_capture_time"),
                               json.dumps(record.metadata.get("normalized_row"), sort_keys=True))
                if pending_key not in pending:
                    pending.add(pending_key)
                    fresh.append(record)
        protected = self._pending_corporate_action_protected_paths(connector.connector_id)
        refs.update(persist_market_data_storage_refs(
            self.manager, self.market_data_storage_writer, replace(result, records=tuple(fresh)),
            extra_protected_corporate_action_paths=protected,
        ))
        new_paths = {(r["dataset"], r["date"]): r["uri"] for r in refs["normalized_refs"]}
        for record in fresh:
            group = _collector_market_group(record)
            if not record.is_rejected and not _breadth_backfill(record) and group[-2:] in new_paths:
                refs.pages.setdefault(group, set()).add(new_paths[group[-2:]])
                refs.written_ids.add(_collector_evidence_id(group))
        new_count = refs["summary"]["normalized_row_count"]
        for key in ("raw_refs", "normalized_refs", "feature_refs"):
            by_uri = {r["uri"]: r for r in refs[key]}
            for run_id, files in reused_files.items():
                for ref in reused_receipts[run_id].storage_refs.get(key, ()):
                    if _collector_run_file(ref) in files:
                        by_uri.setdefault(ref["uri"], ref)
            refs[key] = list(by_uri.values())
        refs["summary"] = {
            **({"skipped_index_rows": refs["summary"]["skipped_index_rows"]}
               if "skipped_index_rows" in refs["summary"] else {}),
            "raw_ref_count": len(refs["raw_refs"]), "normalized_ref_count": len(refs["normalized_refs"]),
            "feature_ref_count": len(refs["feature_refs"]),
            "normalized_row_count": sum(r["row_count"] for r in refs["normalized_refs"]),
            "new_normalized_row_count": new_count, "reused_record_count": len(result.records) - len(fresh),
        }
        return refs

    def run_ingest_request(self, request: TriggerIngestJobRequest) -> dict[str, Any]:
        if len(request.records) > self.runtime.MAX_RECORDS_PER_JOB:
            raise HTTPException(
                status_code=413,
                detail=f"records exceeds SOURCE_INGEST_MAX_RECORDS={self.runtime.MAX_RECORDS_PER_JOB}",
            )

        try:
            connector = self.runtime._connector_for_job(request)
            if request.records:
                records = tuple(
                    validate_external_source_record(record.to_domain(), connector=connector)
                    for record in request.records
                )
                for record in records:
                    if record.connector_id != connector.connector_id:
                        raise SourceEvidenceError("record connector_id must match job connector")
                    if record.source_type != connector.source_type:
                        raise SourceEvidenceError("record source_type must match job connector")
                fetch_batch = self.inline_fetch(records, request.next_watermark)
            else:
                fetch_batch = self.configured_fetch(
                    connector.connector_id,
                    trace_id=request.trace_id,
                    job_parameters=request.job_parameters,
                )
            result, evidence_refs, source_search_refresh = self.run_job(
                connector=connector,
                trace_id=request.trace_id,
                trigger_type=request.trigger_type,
                fetch_batch=fetch_batch,
            )
            return self.result_payload(result, evidence_refs, source_search_refresh)
        except (EvidenceValidationError, SourceEvidenceError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def run_frontier_item(
        self,
        item: Any,
        *,
        resolve_correlated_dlq: bool = True,
    ) -> tuple[Any, dict[str, Any], Any, dict[str, Any] | None]:
        config = self.connector_store.get_config(item.connector_id)
        if config is None:
            updated = self.store.fail_frontier(
                item.frontier_id,
                error="connector config not found",
                backoff_seconds=self.runtime.FRONTIER_BACKOFF_SECONDS,
            )
            raise SourceEvidenceError(f"Connector fetch is not configured: {item.connector_id}; frontier={updated.status}")
        connector = self.runtime._register_or_validate_connector(config.connector)
        try:
            result, evidence_refs, source_search_refresh = self.run_job(
                connector=connector,
                trace_id=item.trace_id or f"frontier-{item.frontier_id}",
                trigger_type=item.trigger_type,
                fetch_batch=self.configured_fetch(
                    item.connector_id,
                    trace_id=item.trace_id or f"frontier-{item.frontier_id}",
                    job_parameters=dict(item.job_parameters),
                ),
                frontier_id=item.frontier_id,
            )
        except Exception as exc:
            updated = self.store.fail_frontier(
                item.frontier_id,
                error=str(exc),
                backoff_seconds=self.runtime.FRONTIER_BACKOFF_SECONDS,
            )
            raise SourceEvidenceError(f"frontier run failed before ingest result persisted: {updated.last_error}") from exc

        if result.run.status.value == "completed":
            updated = self.store.complete_frontier(item.frontier_id, ingest_run_id=result.run.ingest_run_id)
            if resolve_correlated_dlq:
                self.resolve_pending_dlq_for_recovery(
                    frontier_id=item.frontier_id,
                    connector_id=item.connector_id,
                    recovery_ingest_run_id=result.run.ingest_run_id,
                )
        else:
            repeat = (result.typed_failure or {}).get("failure_repeat", {})
            updated = self.store.fail_frontier(
                item.frontier_id,
                error=result_error(result),
                backoff_seconds=int(repeat.get("backoff_seconds", self.runtime.FRONTIER_BACKOFF_SECONDS)),
                ingest_run_id=result.run.ingest_run_id,
            )
        return result, evidence_refs, updated, source_search_refresh

    def unresolved_dead_letter_entries(self, *, tag_filter: str | None = None) -> list[Any]:
        entries: list[Any] = []
        for status in (
            DeadLetterStatus.PENDING,
            DeadLetterStatus.REPLAY_FAILED,
            DeadLetterStatus.SCHEMA_REJECTED,
        ):
            entries.extend(self.dead_letter_queue.entries(status=status, tag_filter=tag_filter))
        return entries

    def resolve_pending_dlq_for_recovery(
        self,
        *,
        frontier_id: str,
        connector_id: str,
        recovery_ingest_run_id: str,
    ) -> list[dict[str, Any]]:
        recovery_run = self.store.get_run(recovery_ingest_run_id)
        frontier = self.store.get_frontier(frontier_id)
        if (
            recovery_run is None
            or recovery_run.status.value != "completed"
            or recovery_run.connector_id != connector_id
            or frontier is None
            or frontier.connector_id != connector_id
            or frontier.status != "done"
            or frontier.ingest_run_id != recovery_ingest_run_id
        ):
            return []
        resolved: list[dict[str, Any]] = []
        for entry in self.unresolved_dead_letter_entries(tag_filter="retry_exhausted"):
            if entry.event.event_type != "source_ingestion.scheduled_run_failed":
                continue
            event_frontier_id = str(entry.event.payload.get("frontier_id") or "").strip()
            event_connector_id = str(entry.event.payload.get("connector_id") or "").strip()
            if event_connector_id != connector_id:
                continue
            if event_frontier_id != frontier_id and (
                not frontier.starting_watermark_hash
                or entry.event.payload.get("starting_watermark_hash") != frontier.starting_watermark_hash
                or frontier.starting_watermark_hash != self.store._failure_key(entry.event.payload.get("watermark"))
            ):
                continue
            failed_ingest_run_id = str(entry.event.payload.get("ingest_run_id") or "").strip()
            failed_run = self.store.get_run(failed_ingest_run_id)
            if (
                not failed_ingest_run_id
                or entry.event.aggregate_type != "source_ingest_run"
                or entry.event.aggregate_id != failed_ingest_run_id
                or failed_run is None
                or failed_run.connector_id != connector_id
                or failed_run.status.value != "failed"
            ):
                continue
            # A prior successful poll at this watermark cannot settle a later
            # failure. Legacy entries without explicit failure correlation keep
            # exact-id recovery; a later claim alone cannot authorize their closeout.
            if event_frontier_id != frontier_id:
                failed_at = _parse_utc_datetime(failed_run.finished_at)
                recovery_started_at = _parse_utc_datetime(recovery_run.started_at)
                if failed_at is None or recovery_started_at is None or recovery_started_at < failed_at:
                    continue
                if not self.store.run_follows(connector_id, failed_ingest_run_id, recovery_ingest_run_id):
                    continue
            audit = AuditAction.record(
                actor_ref=self.scheduler.actor_ref,
                action_type="source_ingestion.scheduled_run.recovered",
                target_ref=f"dead_letter:{entry.entry_id}",
                environment=self.scheduler.environment,
                reason="durable crawl frontier retry completed the dead-lettered source run",
                trace=entry.event.trace,
                payload={
                    "entry_id": entry.entry_id,
                    "frontier_id": frontier_id,
                    "failed_frontier_id": event_frontier_id,
                    "connector_id": connector_id,
                    "failed_ingest_run_id": failed_ingest_run_id,
                    "recovery_ingest_run_id": recovery_ingest_run_id,
                },
                before_state_ref=f"dead_letter:{entry.entry_id}:{entry.status.value}",
                after_state_ref=f"source_ingest_run:{recovery_ingest_run_id}:completed",
                metadata={
                    "dead_letter_entry_id": entry.entry_id,
                    "frontier_id": frontier_id,
                    "failed_frontier_id": event_frontier_id,
                    "failed_ingest_run_id": failed_ingest_run_id,
                    "recovery_ingest_run_id": recovery_ingest_run_id,
                },
            )
            audit = replace(
                audit,
                action_id=(
                    "audit-source-recovery-"
                    + sha256(
                        f"{entry.entry_id}:{frontier_id}:{recovery_ingest_run_id}".encode("utf-8")
                    ).hexdigest()
                ),
            )
            updated = entry.with_replay_result(status=DeadLetterStatus.REPLAYED, audit_action=audit)
            self.runtime._append_audit_actions((audit,))
            self.dead_letter_queue.replace_entry(updated)
            resolved.append(
                {
                    "entry_id": entry.entry_id,
                    "frontier_id": frontier_id,
                    "recovery_ingest_run_id": recovery_ingest_run_id,
                    "status": updated.status.value,
                }
            )
        return resolved

    def resolve_pending_dlq_for_completed_frontiers(self) -> list[dict[str, Any]]:
        resolved: list[dict[str, Any]] = []
        pending_entries = [
            entry for entry in self.unresolved_dead_letter_entries(tag_filter="retry_exhausted")
            if entry.event.event_type == "source_ingestion.scheduled_run_failed"
        ]
        if not pending_entries:
            return resolved
        pending_frontier_ids = {
            str(entry.event.payload.get("frontier_id") or "").strip()
            for entry in pending_entries
        }
        pending_points = {
            (entry.event.payload.get("connector_id"), self.store._failure_key(entry.event.payload.get("watermark")))
            for entry in pending_entries
        }
        # Include completed successors: a reused DLQ still names the exhausted
        # original frontier. The persisted claim hash survives success and restart.
        pending_frontier_ids.update(
            item.frontier_id for item in self.store.list_frontier(status="done")
            if (item.connector_id, item.starting_watermark_hash) in pending_points
        )
        for event_frontier_id in sorted(pending_frontier_ids):
            if not event_frontier_id:
                continue
            frontier = self.store.get_frontier(event_frontier_id)
            if frontier is None or frontier.status != "done" or not frontier.ingest_run_id:
                continue
            resolved.extend(
                self.resolve_pending_dlq_for_recovery(
                    frontier_id=event_frontier_id,
                    connector_id=frontier.connector_id,
                    recovery_ingest_run_id=frontier.ingest_run_id,
                )
            )
        return resolved

    def replay_source_event(self, event: Any) -> str:
        if event.event_type != "source_ingestion.scheduled_run_failed":
            raise SourceEvidenceError(f"Unsupported source-ingest DLQ replay event: {event.event_type}")
        connector_id = str(event.payload.get("connector_id") or "").strip()
        if not connector_id:
            raise SourceEvidenceError("DLQ replay event is missing connector_id")
        frontier_id = str(event.payload.get("frontier_id") or "").strip()
        if frontier_id:
            self.store.replay_frontier(frontier_id, trace_id=event.trace_id)
            item = self.store.claim_frontier(frontier_id)
            result, _evidence_refs, updated, _source_search_refresh = self.run_frontier_item(item)
            if result.run.status.value != "completed":
                raise SourceEvidenceError(
                    f"DLQ replay did not complete frontier {frontier_id}: run={result.run.status.value} frontier={updated.status}"
                )
            return f"crawl_frontier:{frontier_id}:source_ingest_run:{result.run.ingest_run_id}"
        config = self.connector_store.get_config(connector_id)
        if config is None:
            raise SourceEvidenceError(f"Connector fetch is not configured: {connector_id}")
        connector = self.runtime._register_or_validate_connector(config.connector)
        result, _evidence_refs, _source_search_refresh = self.run_job(
            connector=connector,
            trace_id=event.trace_id,
            trigger_type="dlq_replay",
            fetch_batch=self.configured_fetch(connector.connector_id, trace_id=event.trace_id),
        )
        if result.run.status.value != "completed":
            raise SourceEvidenceError(f"DLQ replay did not complete ingest run: {result.run.status.value}")
        return f"source_ingest_run:{result.run.ingest_run_id}"

    def run_scheduled_connectors(self, request: RunScheduledRequest | None = None) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        now_iso = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        max_concurrency = (
            request.max_concurrency
            if request and request.max_concurrency is not None
            else self.runtime.SCHEDULER_MAX_CONCURRENCY
        )
        force_connector_ids = {
            str(connector_id).strip()
            for connector_id in (request.force_connector_ids if request else [])
            if str(connector_id).strip()
        }
        exclusive_connector_ids = {
            str(connector_id).strip()
            for connector_id in (request.exclusive_connector_ids if request else [])
            if str(connector_id).strip()
        }
        if exclusive_connector_ids and force_connector_ids - exclusive_connector_ids:
            raise HTTPException(
                status_code=400,
                detail="force_connector_ids must stay within exclusive_connector_ids",
            )
        force_connector_ids.update(exclusive_connector_ids)
        if max_concurrency < 1:
            raise HTTPException(status_code=400, detail="max_concurrency must be >= 1")
        if max_concurrency > self.runtime.SCHEDULER_MAX_CONCURRENCY:
            raise HTTPException(
                status_code=400,
                detail=f"max_concurrency exceeds SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY={self.runtime.SCHEDULER_MAX_CONCURRENCY}",
            )
        schedules = self.schedule_config_store.list_schedules()
        offerings = self.runtime._collector_offerings(self.connector_store.list_configs())
        not_offered = {cid for cid, offering in offerings.items() if offering.get("offered") is False}
        failure_snapshot = self.store.failure_repeat_snapshot()
        sweep_watermarks = {
            sched.connector_id: self.store.get_watermark(sched.connector_id)
            for sched in schedules
            if self.store._failure_key(sched.connector_id) in failure_snapshot
        }
        cooling = {sched.connector_id for sched in schedules
                   if (retry_at := self.store.failure_retry_at_from_snapshot(
                       failure_snapshot, sched.connector_id,
                       getattr(sweep_watermarks.get(sched.connector_id), "value", None)))
                   and datetime.fromisoformat(retry_at.replace("Z", "+00:00")) > now}
        enqueued: list[dict[str, Any]] = []
        ran: list[dict[str, Any]] = []
        skipped: list[str] = []
        excluded: list[str] = []
        failed: list[dict[str, Any]] = []
        resolved_dlq = self.resolve_pending_dlq_for_completed_frontiers()
        recovered_frontier = self.store.recover_stale_running(
            timeout_seconds=self.runtime.FRONTIER_RUNNING_TIMEOUT_SECONDS,
            now=now_iso,
        )
        active_frontier_connector_ids = {
            item.connector_id
            for item in self.store.list_frontier()
            if item.status in {"queued", "running", "retry"}
        }
        configured_schedule_ids = {schedule.connector_id for schedule in schedules}
        for connector_id in sorted(exclusive_connector_ids - configured_schedule_ids):
            failed.append({"connector_id": connector_id, "error": "exclusively selected connector schedule not found"})
        for connector_id in sorted(force_connector_ids - configured_schedule_ids - exclusive_connector_ids):
            failed.append({"connector_id": connector_id, "error": "forced connector schedule not found"})

        for sched in schedules:
            if exclusive_connector_ids and sched.connector_id not in exclusive_connector_ids:
                excluded.append(sched.connector_id)
                continue
            if sched.connector_id in cooling:
                skipped.append(sched.connector_id)
                continue
            if sched.connector_id in not_offered:
                if hasattr(self.runtime, "record_unoffered_collector_observed_state"):
                    self.runtime.record_unoffered_collector_observed_state(
                        sched.connector_id,
                        offering=offerings[sched.connector_id],
                    )
                skipped.append(sched.connector_id)
                continue
            if not sched.enabled or sched.interval_seconds <= 0:
                if sched.connector_id in exclusive_connector_ids:
                    config = self.connector_store.get_config(sched.connector_id)
                    is_op_stop = False
                    if (
                        config is not None
                        and config.connector.status == ConnectorStatus.DISABLED
                        and hasattr(self.runtime, "_is_operator_stopped")
                    ):
                        is_op_stop = self.runtime._is_operator_stopped(config.connector)
                    err_msg = (
                        "exclusively selected connector is disabled by explicit operator stop"
                        if is_op_stop
                        else "exclusively selected connector schedule is disabled"
                    )
                    failed.append({
                        "connector_id": sched.connector_id,
                        "error": err_msg,
                    })
                else:
                    skipped.append(sched.connector_id)
                continue
            if sched.connector_id in active_frontier_connector_ids:
                skipped.append(sched.connector_id)
                continue
            watermark = self.store.get_watermark(sched.connector_id)
            if watermark is not None and sched.connector_id not in force_connector_ids:
                try:
                    last_run = datetime.fromisoformat(watermark.updated_at.replace("Z", "+00:00"))
                    elapsed = (now - last_run).total_seconds()
                    if elapsed < sched.interval_seconds:
                        skipped.append(sched.connector_id)
                        continue
                except ValueError:
                    pass
            config = self.connector_store.get_config(sched.connector_id)
            if config is None:
                failed.append({"connector_id": sched.connector_id, "error": "connector config not found"})
                continue
            if config.connector.status == ConnectorStatus.DISABLED:
                is_op_stop = False
                if hasattr(self.runtime, "_is_operator_stopped"):
                    is_op_stop = self.runtime._is_operator_stopped(config.connector)
                err_msg = (
                    "exclusively selected connector is disabled by explicit operator stop"
                    if is_op_stop
                    else "exclusively selected connector is disabled"
                )
                if sched.connector_id in exclusive_connector_ids:
                    failed.append({
                        "connector_id": sched.connector_id,
                        "error": err_msg,
                    })
                else:
                    skipped.append(sched.connector_id)
                continue
            try:
                self.runtime._register_or_validate_connector(config.connector)
                frontier = self.store.enqueue_frontier(
                    connector_id=sched.connector_id,
                    trace_id=f"scheduled-{sched.connector_id}-{int(now.timestamp())}",
                    trigger_type="scheduled",
                    max_attempts=self.runtime.FRONTIER_MAX_ATTEMPTS,
                    available_at=now_iso,
                )
                enqueued.append(frontier.to_dict())
                active_frontier_connector_ids.add(sched.connector_id)
            except (EvidenceValidationError, SourceEvidenceError) as exc:
                failed.append({"connector_id": sched.connector_id, "error": str(exc)})

        claimed = self.store.claim_due_frontier(
            limit=max_concurrency,
            now=now_iso,
            connector_ids=((exclusive_connector_ids or {c.connector.connector_id for c in self.connector_store.list_configs()})
                           - not_offered - cooling) if not_offered or cooling else exclusive_connector_ids or None,
        )
        for frontier in claimed:
            try:
                result, evidence_refs, updated_frontier, source_search_refresh = self.run_frontier_item(frontier)
                payload = {
                    "connector_id": frontier.connector_id,
                    "frontier": updated_frontier.to_dict(),
                    "run": result.run.to_dict(),
                    "evidence_refs": evidence_refs,
                    "source_search_refresh": source_search_refresh,
                    "receipt": (
                        self.store.get_receipt(result.run.ingest_run_id).to_dict()
                        if self.store.get_receipt(result.run.ingest_run_id) is not None
                        else None
                    ),
                }
                if result.run.status.value != "completed":
                    failed.append({**payload, "error": result_error(result)})
                else:
                    ran.append(payload)
            except (EvidenceValidationError, SourceEvidenceError) as exc:
                latest = self.store.get_frontier(frontier.frontier_id)
                failed.append(
                    {
                        "connector_id": frontier.connector_id,
                        "frontier": latest.to_dict() if latest else frontier.to_dict(),
                        "error": str(exc),
                    }
                )

        if exclusive_connector_ids:
            accounted_connector_ids = {
                str(item.get("connector_id") or "")
                for item in [*ran, *failed]
                if isinstance(item, Mapping)
            }
            claimed_connector_ids = {item.connector_id for item in claimed}
            for connector_id in sorted(exclusive_connector_ids - accounted_connector_ids - claimed_connector_ids - not_offered - cooling):
                failed.append({
                    "connector_id": connector_id,
                    "error": "exclusively selected connector was not runnable",
                })

        return {
            "enqueued": enqueued,
            "claimed": [item.to_dict() for item in claimed],
            "ran": ran,
            "skipped": skipped,
            "excluded": excluded,
            "failed": failed,
            "recovered_frontier": [item.to_dict() for item in recovered_frontier],
            "resolved_dlq": resolved_dlq,
            "summary": {
                "total_ran": len(ran),
                "total_skipped": len(skipped),
                "total_failed": len(failed),
                "total_enqueued": len(enqueued),
                "max_concurrency": max_concurrency,
                "forced_connector_count": len(force_connector_ids),
                "exclusive_connector_count": len(exclusive_connector_ids),
                "total_excluded": len(excluded),
                "recovered_frontier_count": len(recovered_frontier),
                "resolved_dlq_count": len(resolved_dlq),
            },
        }
