"""Runtime module and composition factory for Source Ingestion.

Constructs existing managers, stores, writers, and engines once and provides
narrow operations and dependencies for routers and entrypoints.
"""

from __future__ import annotations

import atexit
import fcntl
import gzip
import hmac
import io
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.parse
import uuid
import weakref
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Iterator, Mapping
from .tw_close_reconcile import COLLECTOR_PRICE_HISTORY_SOURCE_IDS

from fastapi import HTTPException

from services.external_egress import allowed_hosts as egress_allowed_hosts, resolve_mode as resolve_egress_mode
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
from services.knowledge.evidence import EvidenceBundleBuilder, normalize_source_record
from services.source_search_posture import require_source_search_posture

from .active_universe import (
    DEFAULT_SOURCE_UPDATE_RULES,
    ActiveUniverseMember,
    SourceUpdateRule,
    UniverseTier,
    build_active_universe_job_fanout,
    build_active_universe_update_plan,
)
from .registry.proposals import (
    ProposalStatus,
    ProposalType,
    ProposedSourceInfo,
    SourceChangeProposal,
    SourceChangeProposalError,
    SourceChangeProposalStore,
    SourceKind,
)
from .registry.llm_proposal_adapter import LLMSourceProposalAdapter
from .connectors import (
    AuthType,
    ConnectorMode,
    ConnectorStatus,
    SourceConnector,
    SourceEvidenceError,
    SourceRecord,
    SourceRecordStatus,
    SourceType,
    example_provider_catalog,
)
from .chip_publication_schedule import (
    CHIP_PUBLICATION_SCHEDULES,
    collector_publication_due_at,
    evaluate_chip_record_session,
    FINMIND_FUNDAMENTAL_PUBLICATION_DATASETS,
    finmind_fundamental_stamp_is_statutory,
    finmind_fundamental_publication_fresh,
    is_company_profile_connector,
    TAIPEI_TZ,
)
from .configured import ConfiguredConnector, ConfiguredConnectorFetcher, JsonlConfiguredConnectorStore, JsonlConnectorScheduleStore
from .connectors.agora_owner import AGORA_OWNER_ADAPTER_TOKEN, AGORA_PLATFORM_HOLDER_ID, AGORA_PLATFORM_SOURCE_CONNECTOR_ID
from .provider_adapters import validate_provider_adapter_token
from .distillation_worker import DistillationJobQueue
from .external_sources import (
    external_source_bundle_metadata,
    validate_external_source_connector,
    validate_external_source_record,
)
from .financial_source_catalog import financial_data_source_catalog_payload
from .ingest_manager import IngestManager
from .market_data_storage import MarketDataStorageWriter, _industry_codes, _industry_row, _industry_venue_files
from .pg_store import build_source_evidence_repository
from .pin_source import PinSource
from .security_listing import HOSTED_STATE_FILENAME, HostedListing, set_hosted_listing
from .policy_registry import crawler_policy_for_connector, policy_registry_payload
from .controller_state import ControllerStateError, ControllerStateStore, read_controller_state
from .controller_auth import load_controller_token
from .persona_source_reconciler import (
    RECONCILIATION_METADATA_KEY,
    UNDEFINED_BY_RELEASE_ACTIONS,
    SourceProvisioningReconciler,
)
from .process_lock import exclusive_file_lock
from .requirement_state import (
    LatestMarketSnapshotStore,
    MarketSnapshotStateError,
    RequirementSnapshotStore,
    RequirementStateError,
)
from .scheduler import IngestBatch, IngestReceipt, IngestionScheduler, JsonlIngestScheduleStore
from .source_health import (
    SourceHealth,
    SourceHealthError,
    SourceHealthStatus,
    SourceHealthStore,
    SourceUsageDaily,
    SourceUsageDailyStore,
)
from .retirement_engine import RecommendationType, RetirementRecommendation, compute_recommendations
from .connector_coverage_matrix import build_coverage_matrix, build_source_alerts
from .gap_report import generate_market_data_gap_report, render_gap_report_markdown
from .connector_definitions import (
    DEPLOYED_CONNECTOR_DEFINITIONS,
    TW_CHIP_REFRESH_PROFILES,
    get_connector_definition,
    list_connector_definitions,
)
from .source_management_models import (
    SourceManagementCommand,
    SourceManagementReceipt,
    SourceCanaryResult,
    CommandType,
    ReceiptStatus,
)
from .source_management_store import (
    SourceManagementStore,
    build_source_management_store,
    SourceInstanceNotFoundError,
    StaleRevisionError,
    IdempotencyConflictError,
    DuplicateInstanceError,
    SourceManagementContractError,
)
from .source_management_commands import (
    PENDING_NEXT_COMPLETED_RUN,
    SourceCommandEngine,
    CommandPreconditionError,
    AdapterNotSupportedError,
    record_run_observed_state,
    record_unoffered_collector_observed_state,
)
from .api_models import (
    ConfigureConnectorRequest,
    ConfiguredFetchBody,
    PersonaSourceProvisioningRequest,
    RunScheduledRequest,
    SetConnectorLifecycleRequest,
    TriggerIngestJobRequest,
)
from .pipeline import IngestDistillationJobQueue, IngestPipelineService
from .snapshot_universe import SnapshotUniverse
from .strategy_seed_store import StrategySpecSeedStore


_UNRESOLVED_DLQ_STATUSES = frozenset(
    {DeadLetterStatus.PENDING, DeadLetterStatus.REPLAY_FAILED, DeadLetterStatus.SCHEMA_REJECTED}
)


def _process_rss_mb() -> float | None:
    """Current resident set size of this process (Linux /proc), or None where it cannot be read."""
    try:
        with open("/proc/self/statm", encoding="ascii") as handle:
            resident_pages = int(handle.read().split()[1])
        return round(resident_pages * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024), 1)
    except (OSError, ValueError, IndexError):
        return None


def _process_age_s() -> float | None:
    """Seconds since this process started (the container start for the uvicorn entrypoint), or None."""
    try:
        with open("/proc/self/stat", encoding="ascii") as handle:
            fields = handle.read().rsplit(")", 1)[1].split()
        start_ticks = int(fields[19])
        with open("/proc/uptime", encoding="ascii") as handle:
            uptime_s = float(handle.read().split()[0])
        return round(uptime_s - start_ticks / os.sysconf("SC_CLK_TCK"), 2)
    except (OSError, ValueError, IndexError):
        return None


def _file_size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


def _safe_len(value: Any) -> int | None:
    try:
        return len(value)
    except TypeError:
        return None


def _evidence_repository_startup_facts(repo: Any) -> dict[str, Any]:
    facts: dict[str, Any] = {"backend": type(repo).__name__}
    for attr, key in (("_source_records", "source_records"), ("_evidence_items", "evidence_items")):
        facts[key] = _safe_len(getattr(repo, attr, None))
    for key, value in dict(getattr(repo, "startup_facts", None) or {}).items():
        facts[key] = value
    return facts


class StartupClock:
    """Times each cold-start stage and writes one JSON line per stage to stderr (SOURCE-INGEST-COLD-START-BOUNDED-20261130).

    Every Root and Taiwan refresh that recreates source-ingest then records where the cold start went in
    ``docker logs``: ``{"event": "source_ingest_startup_stage", "stage": ..., "elapsed_s": ..., "rss_mb": ...}``
    per stage and one ``source_ingest_startup_total`` line before the app serves.  ``facts`` carries counts a
    stage read (rows, bytes) so a stage that grows with stored data shows it.
    """

    def __init__(self, *, emit: bool = True) -> None:
        self.started = time.monotonic()
        self.stages: dict[str, dict[str, Any]] = {}
        self.emit = emit

    def _write(self, payload: dict[str, Any]) -> None:
        if not self.emit:
            return
        import sys

        try:
            print(json.dumps(payload, sort_keys=True, default=str), file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass

    def stage(self, name: str, **facts: Any) -> "_StartupStage":
        return _StartupStage(self, name, facts)

    def record(self, name: str, elapsed_s: float, facts: Mapping[str, Any]) -> None:
        entry: dict[str, Any] = {"elapsed_s": round(elapsed_s, 3), "rss_mb": _process_rss_mb()}
        entry.update({k: v for k, v in facts.items() if v is not None})
        self.stages[name] = entry
        self._write({"event": "source_ingest_startup_stage", "stage": name, **entry})

    def total(self, name: str = "runtime") -> dict[str, Any]:
        payload: dict[str, Any] = {
            "event": "source_ingest_startup_total",
            "scope": name,
            "total_s": round(time.monotonic() - self.started, 3),
            "process_age_s": _process_age_s(),
            "rss_mb": _process_rss_mb(),
            "stages_s": {k: v["elapsed_s"] for k, v in self.stages.items()},
        }
        self._write(payload)
        return payload


class _StartupStage:
    def __init__(self, clock: StartupClock, name: str, facts: dict[str, Any]) -> None:
        self.clock = clock
        self.name = name
        self.facts = facts

    def __enter__(self) -> dict[str, Any]:
        self.facts.setdefault("rss_before_mb", _process_rss_mb())
        self._t0 = time.monotonic()
        return self.facts

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        if exc_type is not None:
            self.facts["error"] = exc_type.__name__
            # A typed construction failure (e.g. EvidenceBootstrapLockTimeout) carries the facts the stage line
            # would otherwise have read from the object it never built.
            failure_facts = getattr(exc, "startup_facts", None)
            if isinstance(failure_facts, Mapping):
                for key, value in failure_facts.items():
                    self.facts.setdefault(key, value)
        self.clock.record(self.name, time.monotonic() - self._t0, self.facts)
        return False


def _ref_count(refs: Mapping[str, Any], listed_key: str, count_key: str) -> int:
    """Count from the receipt's count field (refs-only form) or its embedded list (older rows)."""
    value = refs.get(listed_key)
    if value:
        return len(value)
    return int(refs.get(count_key) or 0)


def _receipt_summary(receipt: IngestReceipt) -> dict[str, Any]:
    """Fixed-field read projection; full evidence stays on the receipt endpoint.

    Read attributes directly so projecting freshness never serializes or copies
    snapshot batches, admission maps, or storage manifests from the receipt.
    """
    refs = receipt.evidence_refs
    snapshots = refs.get("market_snapshots")
    snapshots = snapshots if isinstance(snapshots, Mapping) else {}
    return {
        "schema_version": "source_ingest_receipt_summary.v1",
        "ingest_run_id": receipt.ingest_run_id,
        "connector_id": receipt.connector_id,
        "status": receipt.status,
        "trigger_type": receipt.trigger_type,
        "trace_id": receipt.trace_id,
        "started_at": receipt.started_at,
        "finished_at": receipt.finished_at,
        "created_at": receipt.created_at,
        "source_timestamp": receipt.source_timestamp,
        "source_timestamp_status": receipt.source_timestamp_status,
        "raw_count": receipt.raw_count,
        "normalized_count": receipt.normalized_count,
        "rejected_count": receipt.rejected_count,
        "watermark": receipt.watermark,
        "evidence_refs": {
            "evidence_bundle_id": refs.get("evidence_bundle_id"),
            "source_id_count": _ref_count(refs, "source_ids", "source_id_count"),
            "evidence_item_id_count": _ref_count(refs, "evidence_item_ids", "evidence_item_id_count"),
            "knowledge_object_id_count": _ref_count(refs, "knowledge_object_ids", "knowledge_object_id_count"),
            "distillation_admission_count": _ref_count(
                refs, "distillation_admissions", "distillation_admission_count"),
            "market_snapshots": {
                "accepted_record_count": snapshots.get("accepted_record_count", 0),
                "updated_snapshot_count": snapshots.get("updated_snapshot_count", 0),
                "snapshot_count": _ref_count(snapshots, "snapshots", "snapshot_count"),
            },
        },
    }


def _ordered_run_receipts(receipts: Sequence[IngestReceipt], runs: Sequence[Any]) -> list[IngestReceipt]:
    """Resolve second-resolution timestamp ties by durable run insertion order."""
    positions = {run.ingest_run_id: index for index, run in enumerate(runs)}
    return sorted(receipts, key=lambda receipt: (
        receipt.finished_at or receipt.started_at,
        positions.get(receipt.ingest_run_id, -1),
        receipt.ingest_run_id,
    ))


def _resolve_data_dir() -> Path:
    data_dir = Path(os.getenv("SOURCE_INGEST_DATA_DIR", "/tmp/pantheon/source-ingest"))
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def _frontier_backlog_readback(frontier: Iterable[Any]) -> tuple[int, dict[str, int]]:
    backlog_by_connector: dict[str, int] = {}
    for item in frontier:
        if item.status not in {"queued", "retry", "running"}:
            continue
        backlog_by_connector[item.connector_id] = backlog_by_connector.get(item.connector_id, 0) + 1
    ordered = dict(sorted(backlog_by_connector.items()))
    return sum(ordered.values()), ordered


def _active_contract_symbols() -> set[str]:
    raw = os.getenv("SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS", "")
    symbols: set[str] = set()
    for item in raw.split(","):
        clean = item.strip().upper()
        if not clean:
            continue
        symbols.add(clean)
        if "." in clean:
            base, _ = clean.rsplit(".", 1)
            symbols.add(base)
            try:
                from .connectors.taiwan_official import canonical_taiwan_equity_symbol

                symbols.add(canonical_taiwan_equity_symbol(clean))
            except Exception:
                pass
    return symbols


class _StatCachedConnectorScheduleStore(JsonlConnectorScheduleStore):
    """Stat-cached schedule config store that skips full file replay when unchanged."""

    def __init__(self, path: str | Path) -> None:
        self._read_key: tuple[int, int, int] | None = None
        self.reload_count = 0
        super().__init__(path)

    def _stat_key(self) -> tuple[int, int, int] | None:
        try:
            st = self.path.stat()
            return (st.st_ino, st.st_size, st.st_mtime_ns)
        except OSError:
            return None

    def _reload_unlocked(self) -> None:
        key = self._stat_key()
        if key is None:
            self._schedules = {}
            self._read_key = None
            return
        if self._read_key is not None and key == self._read_key:
            return
        super()._reload_unlocked()
        self.reload_count += 1
        self._read_key = key

    def _append(self, record_type: str, record_id: str, payload: Mapping[str, Any]) -> None:
        super()._append(record_type, record_id, payload)
        self._read_key = self._stat_key()


_INSTRUMENT_AUTHORITY_LOCK = threading.RLock()
_INSTRUMENT_AUTHORITY_FILE_CACHE_MAX = 16384
_RunPairs = tuple[tuple[str, str], ...]
_INSTRUMENT_AUTHORITY_FILE_CACHE: dict[tuple[str, int, int, int, int], tuple[_RunPairs, str]] = {}
_INSTRUMENT_AUTHORITY_ROOT_CACHE: dict[tuple[str, bool], tuple[Any, dict[str, tuple[str, ...]]]] = {}
# relative name, byte count, SHA-256, then mtime_ns, ctime_ns, inode when the identity is trusted
_RunSignature = tuple[Any, ...]
# Unused since the summary records file identities itself; the name stays because
# tests/test_cold_start_stage_bounds.py clears it.
_INSTRUMENT_AUTHORITY_MANIFEST_COVERAGE: dict[Any, Any] = {}
# A file changed this recently may be changed again within the same filesystem timestamp tick, leaving its identity
# as it was.  Its identity is not trusted yet: the content is read again until the last change is this old.
_INSTRUMENT_AUTHORITY_RACY_NS = 2_000_000_000


def _run_file_signature(path: Path) -> tuple[str, int, int, int, int]:
    """``(path, inode, mtime_ns, size, ctime_ns)``.  ctime cannot be set back, unlike mtime."""
    st = path.stat()
    return (str(path), st.st_ino, st.st_mtime_ns, st.st_size, st.st_ctime_ns)


def _run_file_is_settled(signature: tuple[str, int, int, int, int]) -> bool:
    return time.time_ns() - signature[4] >= _INSTRUMENT_AUTHORITY_RACY_NS


def _scan_run_file_symbols(path: Path) -> tuple[tuple[str, str], ...]:
    return _scan_run_file_symbols_checked(path)[0]


class _DigestReader(io.RawIOBase):
    """Hash the stored bytes as the JSONL or gzip decoder consumes them."""

    def __init__(self, raw: io.BufferedReader) -> None:
        self.raw = raw
        self.digest = sha256()

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: bytearray) -> int:
        count = self.raw.readinto(buffer)
        self.digest.update(memoryview(buffer)[:count])
        return count


def _scan_run_file_symbols_checked(path: Path) -> tuple[_RunPairs, str | None]:
    """Return symbols and the digest from the same read. Partial reads have no digest."""
    try:
        cache_key = _run_file_signature(path)
    except OSError:
        return (), None
    settled = _run_file_is_settled(cache_key)
    with _INSTRUMENT_AUTHORITY_LOCK:
        cached = _INSTRUMENT_AUTHORITY_FILE_CACHE.get(cache_key)
        if cached is not None:
            return cached
    pairs: set[tuple[str, str]] = set()
    _INSTRUMENT_AUTHORITY_SCAN_COUNTER["files"] += 1
    _INSTRUMENT_AUTHORITY_SCAN_COUNTER["bytes"] += cache_key[3]
    try:
        with ExitStack() as stack:
            raw = stack.enter_context(path.open("rb"))
            reader = _DigestReader(raw)
            lines = stack.enter_context(io.BufferedReader(reader))
            if path.suffix == ".gz":
                lines = stack.enter_context(gzip.GzipFile(fileobj=lines, mode="rb"))
            for line in lines:
                if not line.strip():
                    continue
                meta = (json.loads(line) or {}).get("metadata") or {}
                nrow = meta.get("normalized_row") or {}
                canonical = str(meta.get("symbol_canonical") or nrow.get("symbol_canonical") or "").upper()
                if "." in canonical:
                    pairs.add((canonical.rsplit(".", 1)[0], canonical))
    except (OSError, ValueError, EOFError):
        return (), None
    result = tuple(sorted(pairs)), reader.digest.hexdigest()
    if not settled:
        return result
    with _INSTRUMENT_AUTHORITY_LOCK:
        if len(_INSTRUMENT_AUTHORITY_FILE_CACHE) >= _INSTRUMENT_AUTHORITY_FILE_CACHE_MAX:
            _INSTRUMENT_AUTHORITY_FILE_CACHE.clear()
        _INSTRUMENT_AUTHORITY_FILE_CACHE[cache_key] = result
    return result


# Process-lifetime count of run files (and bytes) decoded by the authority scan. The streaming
# content checks of normalized files without a dataset manifest do not decode JSON.  ``hashed_*`` count the run files
# read only to check their content against the summary.
_INSTRUMENT_AUTHORITY_SCAN_COUNTER: dict[str, int] = {"files": 0, "bytes": 0, "hashed_files": 0, "hashed_bytes": 0}
_INSTRUMENT_AUTHORITY_SUMMARY_SCHEMA = "source_ingest_instrument_authority_summary.v3"
_INSTRUMENT_AUTHORITY_SUMMARY_SCHEMA_V2 = "source_ingest_instrument_authority_summary.v2"
_INSTRUMENT_AUTHORITY_SUMMARY_PATHS: dict[str, Path] = {}
_INSTRUMENT_AUTHORITY_SUMMARIES: dict[str, "_InstrumentAuthoritySummary"] = {}
_INSTRUMENT_AUTHORITY_LAST_STATS: dict[str, dict[str, Any]] = {}


def _startup_log(payload: Mapping[str, Any]) -> None:
    import sys

    if os.getenv("SOURCE_INGEST_STARTUP_STAGE_LOG", "1") == "0":
        return
    try:
        print(json.dumps(dict(payload), sort_keys=True, default=str), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def register_instrument_authority_summary(root: str | Path, path: str | Path | None) -> None:
    """Persist the run-file authority scan of ``root`` at ``path`` (None stops persisting for that root)."""
    key = str(Path(root))
    with _INSTRUMENT_AUTHORITY_LOCK:
        _INSTRUMENT_AUTHORITY_SUMMARIES.pop(key, None)
        if path is None:
            _INSTRUMENT_AUTHORITY_SUMMARY_PATHS.pop(key, None)
        else:
            _INSTRUMENT_AUTHORITY_SUMMARY_PATHS[key] = Path(path)


def _is_nonneg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class _InstrumentAuthoritySummary:
    """Bounded persisted summary of the run-file instrument authority scan (SOURCE-INGEST-COLD-START-BOUNDED-20261130).

    One entry per ``normalized/<dataset>/date=*`` directory the scan had to read: one record per run file
    ``(name, size, SHA-256[, mtime_ns, ctime_ns, inode])`` and the canonical symbols found in the directory, as
    indices into one shared symbol table.  A file whose size, mtime, ctime and inode are the recorded ones keeps its
    recorded hash without being read; any other file is hashed again.  A cold start reuses an entry only when the
    directory's names, sizes and hashes are exactly the recorded ones, so only changed directories require JSON
    decoding; the result is the same union a full read gives.  The last three fields are absent for a file that was
    still recently changed when recorded (and in v2 summaries), which is then hashed again.  Missing, unreadable, corrupt or foreign summaries fall back to the full read and log why.
    Cadence: rewritten atomically (temp file + rename) after a scan that read at least one directory or saw one
    disappear, or recorded a new file identity.  Cap: one entry per date directory present in the store; directories that are gone are dropped on
    the next write.  Size: about 5 bytes per (date, symbol) plus about 160 bytes per run file.
    """

    def __init__(self, root: str, path: Path) -> None:
        self.root = root
        self.path = path
        self.dates: dict[str, tuple[tuple[_RunSignature, ...], frozenset[str]]] = {}
        self.status = "missing"
        self.dirty = False
        self.write_error: str | None = None
        self.lock = threading.Lock()

    @classmethod
    def load(cls, root: str, path: Path) -> "_InstrumentAuthoritySummary":
        summary = cls(root, path)
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            summary._fallback("missing")
            return summary
        except OSError as exc:
            summary._fallback(f"unreadable:{type(exc).__name__}")
            return summary
        try:
            doc = json.loads(raw)
            # v2 records carry no file identity; they are hashed once and rewritten as v3 without decoding.
            accepted = (_INSTRUMENT_AUTHORITY_SUMMARY_SCHEMA, _INSTRUMENT_AUTHORITY_SUMMARY_SCHEMA_V2)
            if not isinstance(doc, dict) or doc.get("schema_version") not in accepted:
                raise ValueError("schema_version")
            if doc.get("root", root) != root:
                raise ValueError("root")
            symbols = doc["symbols"]
            if not isinstance(symbols, list) or not all(isinstance(x, str) and "." in x for x in symbols):
                raise ValueError("symbols")
            raw_dates = doc["dates"]
            if not isinstance(raw_dates, dict):
                raise ValueError("dates")
            dates: dict[str, tuple[tuple[_RunSignature, ...], frozenset[str]]] = {}
            for name, entry in raw_dates.items():
                if not isinstance(entry, dict):
                    raise ValueError("dates")
                raw_files, raw_indices = entry["files"], entry["symbols"]
                if not isinstance(raw_files, list) or not all(
                    isinstance(f, list)
                    and len(f) in (3, 6)
                    and isinstance(f[0], str)
                    and _is_nonneg_int(f[1])
                    and isinstance(f[2], str) and re.fullmatch("[a-f0-9]{64}", f[2])
                    and all(_is_nonneg_int(value) for value in f[3:])
                    for f in raw_files
                ):
                    raise ValueError("files")
                # Strict indices: bool, float (0.5, inf), negative or out-of-range entries would silently map to
                # a wrong symbol (or raise outside this handler), so any of them makes the whole summary corrupt.
                if not isinstance(raw_indices, list) or not all(
                    _is_nonneg_int(i) and i < len(symbols) for i in raw_indices
                ):
                    raise ValueError("symbols")
                files = tuple(tuple(f) for f in raw_files)
                dates[name] = (files, frozenset(symbols[i] for i in raw_indices))
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, RecursionError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) and str(exc).isidentifier() else type(exc).__name__
            summary._fallback(f"corrupt:{reason}")
            return summary
        summary.dates = dates
        summary.status = "loaded"
        return summary

    def _fallback(self, reason: str) -> None:
        self.status = reason
        _startup_log(
            {
                "event": "source_ingest_summary_fallback",
                "summary": "instrument_authority",
                "path": str(self.path),
                "reason": reason,
                "action": "full_read",
            }
        )

    def recorded_files(self, name: str) -> dict[str, tuple[Any, ...]]:
        entry = self.dates.get(name)
        return {f[0]: f for f in entry[0]} if entry is not None else {}

    def lookup(self, name: str, files: tuple[_RunSignature, ...]) -> frozenset[str] | None:
        """The symbols of ``name`` when its names, sizes and hashes are the recorded ones."""
        hit = self.dates.get(name)
        if hit is not None and tuple(f[:3] for f in hit[0]) == tuple(f[:3] for f in files):
            return hit[1]
        return None

    def put(self, name: str, files: tuple[_RunSignature, ...], canonicals: frozenset[str]) -> None:
        if self.dates.get(name) != (files, canonicals):
            self.dates[name] = (files, canonicals)
            self.dirty = True

    def retain(self, names: set[str]) -> None:
        for name in [n for n in self.dates if n not in names]:
            del self.dates[name]
            self.dirty = True

    def save_if_dirty(self) -> None:
        if not self.dirty:
            return
        table = sorted({c for _, canonicals in self.dates.values() for c in canonicals})
        index = {c: i for i, c in enumerate(table)}
        doc = {
            "schema_version": _INSTRUMENT_AUTHORITY_SUMMARY_SCHEMA,
            "written_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "symbols": table,
            "dates": {
                name: {"files": [list(f) for f in files], "symbols": sorted(index[c] for c in canonicals)}
                for name, (files, canonicals) in sorted(self.dates.items())
            },
        }
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(doc, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            self.write_error = type(exc).__name__
            try:
                tmp.unlink()
            except OSError:
                pass
            return
        self.write_error = None
        self.dirty = False


def _single_root_instrument_authority(root: Path, *, from_bars: bool) -> dict[str, tuple[str, ...]]:
    from .connectors.collector_bundle import SOCIAL_SYMBOL_AUTHORITY_DATASET, _daily_bars_symbols, _slug

    root_str = str(root)
    if from_bars:
        bars_dir = root / "daily_bars"
        if not bars_dir.is_dir():
            return {}
        manifest_dir = bars_dir / "_manifest"
        try:
            manifest_sig = tuple(
                (p.name, st.st_ino, st.st_mtime_ns, st.st_size)
                for p in sorted(manifest_dir.glob("date=*.json"))
                for st in (p.stat(),)
            ) if manifest_dir.is_dir() else ()
        except OSError:
            manifest_sig = None
        if manifest_sig is not None:
            with _INSTRUMENT_AUTHORITY_LOCK:
                hit = _INSTRUMENT_AUTHORITY_ROOT_CACHE.get((root_str, True))
                if hit is not None and hit[0] == manifest_sig:
                    return hit[1]
        found: dict[str, set[str]] = {}
        for canonical in _daily_bars_symbols(root):
            canonical = canonical.upper()
            if "." in canonical:
                found.setdefault(canonical.rsplit(".", 1)[0], set()).add(canonical)
        res = {ticker: tuple(sorted(c)) for ticker, c in found.items()}
        if manifest_sig is not None:
            with _INSTRUMENT_AUTHORITY_LOCK:
                _INSTRUMENT_AUTHORITY_ROOT_CACHE[(root_str, True)] = (manifest_sig, res)
        return res

    base = root / "normalized" / _slug(SOCIAL_SYMBOL_AUTHORITY_DATASET)
    if not base.is_dir():
        return {}
    # A newer manifest timestamp cannot prove that a run file is covered by bars.
    # Match stored_instrument_authority: run_files mode uses the normalized rows.
    scan_dirs = []
    for directory in sorted(base.glob("date=*")):
        dir_files = []
        for path in sorted(directory.glob("*.jsonl*")):
            try:
                signature = _run_file_signature(path)
            except OSError:
                continue
            dir_files.append((path, signature))
        if dir_files:
            scan_dirs.append((directory.name, dir_files))

    root_sig = tuple(sig for _, files in scan_dirs for _, sig in files)
    with _INSTRUMENT_AUTHORITY_LOCK:
        hit = _INSTRUMENT_AUTHORITY_ROOT_CACHE.get((root_str, False))
        if hit is not None and hit[0] == root_sig:
            return hit[1]

    found_run: dict[str, set[str]] = {}
    summary = _instrument_authority_summary(root_str)
    summary_lock = summary.lock if summary is not None else threading.Lock()
    with summary_lock:
        scanned_before = dict(_INSTRUMENT_AUTHORITY_SCAN_COUNTER)
        summary_hits = _scan_dirs_with_summary(scan_dirs, summary, found_run)
        if summary is not None:
            summary.retain({name for name, _ in scan_dirs})
            summary.save_if_dirty()
    _INSTRUMENT_AUTHORITY_LAST_STATS[root_str] = {
        "date_dirs": len(scan_dirs),
        "covered_dates": 0,
        "scan_dates": len(scan_dirs),
        "summary_hit_dates": summary_hits,
        "files_read": _INSTRUMENT_AUTHORITY_SCAN_COUNTER["files"] - scanned_before["files"],
        "bytes_read": _INSTRUMENT_AUTHORITY_SCAN_COUNTER["bytes"] - scanned_before["bytes"],
        **{key: _INSTRUMENT_AUTHORITY_SCAN_COUNTER[key] - scanned_before[key] for key in ("hashed_files", "hashed_bytes")},
        "summary": summary.status if summary is not None else "not_registered",
        "summary_write_error": summary.write_error if summary is not None else None,
    }

    res_run = {ticker: tuple(sorted(c)) for ticker, c in found_run.items()}
    with _INSTRUMENT_AUTHORITY_LOCK:
        _INSTRUMENT_AUTHORITY_ROOT_CACHE[(root_str, False)] = (root_sig, res_run)
    return res_run


def _run_file_record(
    path: Path, signature: tuple[str, int, int, int, int], digest: str, settled: bool
) -> tuple[Any, ...]:
    """The summary record of ``path``.  Identity is kept only if the file did not change around the read."""
    _, inode, mtime_ns, size, ctime_ns = signature
    try:
        trusted = settled and _run_file_signature(path) == signature
    except OSError:
        trusted = False
    return (path.name, size, digest, mtime_ns, ctime_ns, inode) if trusted else (path.name, size, digest)


def _scan_dirs_with_summary(
    scan_dirs: list[tuple[str, list[tuple[Path, tuple[str, int, int, int, int]]]]],
    summary: "_InstrumentAuthoritySummary | None",
    found_run: dict[str, set[str]],
) -> int:
    """Read only run files whose identity is not the recorded one.  A new date is hashed during the symbol scan."""
    from .daily_bars_store import file_sha256

    summary_hits = 0
    for name, dir_files in scan_dirs:
        canonicals = None
        if summary is not None and name in summary.dates:
            recorded = summary.recorded_files(name)
            records = []
            try:
                for p, signature in dir_files:
                    _, inode, mtime_ns, size, ctime_ns = signature
                    known = recorded.get(p.name)
                    if known and known[1] == size and known[3:] == (mtime_ns, ctime_ns, inode):
                        records.append(known)
                    else:
                        settled = _run_file_is_settled(signature)
                        records.append(_run_file_record(p, signature, file_sha256(p), settled))
                        _INSTRUMENT_AUTHORITY_SCAN_COUNTER["hashed_files"] += 1
                        _INSTRUMENT_AUTHORITY_SCAN_COUNTER["hashed_bytes"] += size
            except OSError:
                pass
            if len(records) == len(dir_files):
                canonicals = summary.lookup(name, tuple(records))
                if canonicals is not None:
                    summary.put(name, tuple(records), canonicals)  # keeps newly confirmed identities
        if canonicals is not None:
            summary_hits += 1
        else:
            found: set[str] = set()
            records = []
            for p, signature in dir_files:
                settled = _run_file_is_settled(signature)
                pairs, digest = _scan_run_file_symbols_checked(p)
                if digest is not None:
                    records.append(_run_file_record(p, signature, digest, settled))
                found.update(canonical for _, canonical in pairs)
            canonicals = frozenset(found)
            if summary and records and len(records) == len(dir_files):
                summary.put(name, tuple(records), canonicals)
        for canonical in canonicals:
            found_run.setdefault(canonical.rsplit(".", 1)[0], set()).add(canonical)
    return summary_hits


def _instrument_authority_summary(root_str: str) -> "_InstrumentAuthoritySummary | None":
    with _INSTRUMENT_AUTHORITY_LOCK:
        path = _INSTRUMENT_AUTHORITY_SUMMARY_PATHS.get(root_str)
        if path is None:
            return None
        summary = _INSTRUMENT_AUTHORITY_SUMMARIES.get(root_str)
        if summary is None:
            summary = _INSTRUMENT_AUTHORITY_SUMMARIES[root_str] = _InstrumentAuthoritySummary.load(root_str, path)
        return summary


def _cached_stored_instrument_authority(*roots: str | Path) -> dict[str, tuple[str, ...]]:
    from .market_data_storage import daily_price_reader_mode

    from_bars = daily_price_reader_mode() == "daily_bars"
    unique_roots: list[Path] = []
    seen_roots: set[str] = set()
    for r in roots:
        p = Path(r)
        key = str(p)
        if key not in seen_roots:
            seen_roots.add(key)
            unique_roots.append(p)
    if len(unique_roots) == 1:
        return dict(_single_root_instrument_authority(unique_roots[0], from_bars=from_bars))
    found: dict[str, set[str]] = {}
    for p in unique_roots:
        for ticker, canonicals in _single_root_instrument_authority(p, from_bars=from_bars).items():
            found.setdefault(ticker, set()).update(canonicals)
    return {ticker: tuple(sorted(c)) for ticker, c in found.items()}


def _fast_resolve_pending_dlq_for_completed_frontiers(self: Any) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    pending_entries = [
        entry for entry in self.unresolved_dead_letter_entries(tag_filter="retry_exhausted")
        if entry.event.event_type == "source_ingestion.scheduled_run_failed"
    ]
    pending_frontier_ids = {
        str(entry.event.payload.get("frontier_id") or "").strip()
        for entry in pending_entries
    }
    pending_frontier_ids.discard("")
    if not pending_entries:
        return resolved
    pending_points = {
        (entry.event.payload.get("connector_id"), self.store._failure_key(entry.event.payload.get("watermark")))
        for entry in pending_entries
    }
    done_by_id = {
        f.frontier_id: f for f in self.store.list_frontier(status="done")
        if f.ingest_run_id and (f.frontier_id in pending_frontier_ids
            or (f.connector_id, f.starting_watermark_hash) in pending_points)
    } if hasattr(self.store, "list_frontier") else {}
    if "get_frontier" not in getattr(self.store, "__dict__", {}) and hasattr(self.store, "list_frontier"):
        for event_frontier_id in sorted(done_by_id):
            frontier = done_by_id[event_frontier_id]
            resolved.extend(
                self.resolve_pending_dlq_for_recovery(
                    frontier_id=event_frontier_id,
                    connector_id=frontier.connector_id,
                    recovery_ingest_run_id=frontier.ingest_run_id,
                )
            )
        return resolved
    pending_frontier_ids.update(done_by_id)
    for event_frontier_id in sorted(pending_frontier_ids):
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


from .connectors import collector_bundle as _collector_bundle_mod
from .pipeline import IngestPipelineService as _IngestPipelineService_mod

_collector_bundle_mod.stored_instrument_authority = _cached_stored_instrument_authority
_IngestPipelineService_mod.resolve_pending_dlq_for_completed_frontiers = (  # type: ignore[method-assign]
    _fast_resolve_pending_dlq_for_completed_frontiers
)


# Bounded refresh posture (TW-REFRESH-KEEP-STEADY-SOURCE-INGEST-SERVING-20261225). A bounded Taiwan refresh
# changes these settings of the running process instead of recreating its container, so the API keeps serving.
# The files live in the container's private filesystem (writing them needs docker access); nothing is exposed over HTTP.
RUNTIME_POSTURE_DIR_ENV = "SOURCE_INGEST_RUNTIME_POSTURE_DIR"
RUNTIME_POSTURE_KEYS = frozenset(
    {
        "PANTHEON_EXTERNAL_EGRESS",
        "PANTHEON_EXTERNAL_EGRESS_ALLOWED_HOSTS",
        "FINMIND_API_TOKEN",
        "SOURCE_INGEST_MAX_RECORDS",
        "SOURCE_INGEST_ACTIVE_PAPER_SYMBOLS",
    }
)
RUNTIME_POSTURE_TTL_SECONDS = 6 * 3600
RUNTIME_POSTURE_ACK_SECONDS = 180.0


def _write_private_json(path: Path, payload: Mapping[str, Any]) -> None:
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    os.replace(tmp, path)


def _read_json_object(path: Path) -> dict[str, Any] | None:
    """The object in ``path``; ``None`` when there is no file, ``{}`` when it is not a JSON object."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class RuntimePosture:
    """Applies ``posture.json`` to this process's environment and reverts it when the file goes or expires.

    ``applied.json`` acknowledges the applied posture id (``null`` = the values the process started with).
    Values are never logged.
    """

    def __init__(self, directory: str | Path, *, on_change: Callable[[], None], clock: Callable[[], float] = time.time):
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.posture_path = self.directory / "posture.json"
        self.applied_path = self.directory / "applied.json"
        self._on_change = on_change
        self._clock = clock
        self._originals: dict[str, str | None] = {}
        self._seen_id: str | None = None
        self.applied_path.unlink(missing_ok=True)

    def sync(self) -> None:
        posture = _read_json_object(self.posture_path)
        if posture is not None:
            expires_at = posture.get("expires_at")
            if not isinstance(expires_at, (int, float)) or expires_at <= self._clock():
                logging.getLogger(__name__).warning("runtime posture expired or has no expiry; reverting")
                self.posture_path.unlink(missing_ok=True)
                posture = None
        posture_id = None if posture is None else str(posture.get("id") or "invalid")
        if posture_id == self._seen_id and self.applied_path.exists():
            return
        ack: dict[str, Any] = {"id": posture_id}
        try:
            self._revert()
            if posture is not None:
                self._apply(posture.get("env"))
        except Exception as exc:  # noqa: BLE001 - an unusable posture must leave the started values in force
            ack["error"] = type(exc).__name__
            logging.getLogger(__name__).error("runtime posture not applied: %s", type(exc).__name__)
            self._revert()
        self._seen_id = posture_id
        _write_private_json(self.applied_path, ack)

    def _apply(self, env: Any) -> None:
        if not isinstance(env, dict) or not set(env) <= RUNTIME_POSTURE_KEYS:
            raise ValueError("unsupported posture keys")
        if not all(isinstance(value, str) for value in env.values()):
            raise ValueError("posture values must be strings")
        if resolve_egress_mode(env) != "allowlist" or not egress_allowed_hosts(env):
            raise ValueError("posture needs an exact egress allowlist")
        if int(env.get("SOURCE_INGEST_MAX_RECORDS") or 0) < 1:
            raise ValueError("posture needs a positive record cap")
        self._originals = {key: os.environ.get(key) for key in env}
        os.environ.update(env)
        self._on_change()

    def _revert(self) -> None:
        if not self._originals:
            return
        for key, value in self._originals.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._originals = {}
        self._on_change()

    def start(self, interval_seconds: float = 1.0) -> None:
        ref = weakref.ref(self)

        def loop() -> None:
            while True:
                time.sleep(interval_seconds)
                posture = ref()
                if posture is None:
                    return
                try:
                    posture.sync()
                except Exception as exc:  # noqa: BLE001 - the watcher must outlive one bad read
                    logging.getLogger(__name__).error("runtime posture sync failed: %s", type(exc).__name__)
                del posture

        threading.Thread(target=loop, name="runtime-posture", daemon=True).start()


def runtime_posture_client(
    operation: str, *, stdin: Any = None, ack_seconds: float = RUNTIME_POSTURE_ACK_SECONDS
) -> int:
    """``apply`` (environment JSON on stdin) or ``clear``, run beside the serving process; 0 once acknowledged."""
    directory = Path(os.environ[RUNTIME_POSTURE_DIR_ENV])
    posture_path, applied_path = directory / "posture.json", directory / "applied.json"
    posture_id: str | None = None
    if operation == "apply":
        posture_id = uuid.uuid4().hex
        env = json.load(stdin if stdin is not None else sys.stdin)
        _write_private_json(
            posture_path, {"id": posture_id, "env": env, "expires_at": time.time() + RUNTIME_POSTURE_TTL_SECONDS}
        )
    elif operation == "clear":
        posture_path.unlink(missing_ok=True)
    else:
        raise ValueError("operation must be apply or clear")
    deadline = time.monotonic() + ack_seconds
    while True:
        ack = _read_json_object(applied_path)
        if ack and "id" in ack and ack["id"] == posture_id:
            if "error" not in ack:
                return 0
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    if operation == "apply":
        posture_path.unlink(missing_ok=True)
    return 1


class SourceIngestionRuntime:
    """Explicit runtime holding stores, managers, locks, and configuration."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.DATA_DIR = data_dir or _resolve_data_dir()
        self.PROPOSAL_STORE_PATH = Path(
            os.getenv("SOURCE_INGEST_PROPOSAL_STORE_PATH", str(self.DATA_DIR / "source_change_proposals.jsonl"))
        )
        self.SCHEDULE_STORE_PATH = Path(
            os.getenv("SOURCE_INGEST_STORE_PATH", str(self.DATA_DIR / "ingest_schedule.jsonl"))
        )
        self.CONNECTOR_STORE_PATH = Path(
            os.getenv("SOURCE_INGEST_CONNECTOR_STORE_PATH", str(self.DATA_DIR / "connector_config.jsonl"))
        )
        self.SOURCE_EVIDENCE_STORE_PATH = Path(
            os.getenv("SOURCE_INGEST_EVIDENCE_STORE_PATH", str(self.DATA_DIR / "source_evidence.jsonl"))
        )
        self.DLQ_STORE_PATH = Path(
            os.getenv("SOURCE_INGEST_DLQ_PATH", str(self.DATA_DIR / "source_ingest_dlq.jsonl"))
        )
        self.AUDIT_STORE_PATH = Path(
            os.getenv("SOURCE_INGEST_AUDIT_PATH", str(self.DATA_DIR / "source_ingest_audit.jsonl"))
        )
        self.CONNECTOR_SCHEDULE_CONFIG_PATH = Path(
            os.getenv("SOURCE_INGEST_SCHEDULE_CONFIG_PATH", str(self.DATA_DIR / "connector_schedule.jsonl"))
        )
        self.SOURCE_HEALTH_STORE_PATH = Path(
            os.getenv("SOURCE_INGEST_HEALTH_STORE_PATH", str(self.DATA_DIR / "source_health.jsonl"))
        )
        self.SOURCE_USAGE_STORE_PATH = Path(
            os.getenv("SOURCE_INGEST_USAGE_STORE_PATH", str(self.DATA_DIR / "source_usage_daily.jsonl"))
        )
        self.MARKET_DATA_STORAGE_ROOT = Path(
            os.getenv("SOURCE_INGEST_MARKET_DATA_STORAGE_ROOT", str(self.DATA_DIR / "market_data_store"))
        )
        self.CONTROLLER_STATE_PATH = Path(
            os.getenv("SOURCE_INGEST_CONTROLLER_STATE_PATH", str(self.DATA_DIR / "controller_state.json"))
        )
        self.REQUIREMENT_STATE_PATH = Path(
            os.getenv("SOURCE_INGEST_REQUIREMENT_STATE_PATH", str(self.DATA_DIR / "requirement_snapshots.jsonl"))
        )
        self.LATEST_MARKET_SNAPSHOT_PATH = Path(
            os.getenv(
                "SOURCE_INGEST_LATEST_MARKET_SNAPSHOT_PATH",
                str(self.DATA_DIR / "latest_market_snapshots.jsonl"),
            )
        )
        self.RECONCILE_TRANSACTION_LOCK_PATH = Path(
            os.getenv(
                "SOURCE_INGEST_RECONCILE_TRANSACTION_LOCK_PATH",
                str(self.DATA_DIR / "persona_source_reconcile.lock"),
            )
        )
        self.CONTROLLER_TOKEN_PATH = Path(
            os.getenv("SOURCE_INGEST_CONTROLLER_TOKEN_FILE", str(self.DATA_DIR / "controller_token"))
        )
        self.DISTILLATION_JOB_QUEUE_PATH = Path(
            os.getenv("DISTILLATION_JOB_QUEUE_PATH", str(self.DATA_DIR / "distillation_job_queue.sqlite3"))
        )
        self.SOURCE_RECORD_SCHEMA_PATH = Path(__file__).with_name("source_record.schema.json")
        self.MAX_RECORDS_PER_JOB = int(os.getenv("SOURCE_INGEST_MAX_RECORDS", "100"))
        self.SCHEDULER_MAX_CONCURRENCY = max(1, int(os.getenv("SOURCE_INGEST_SCHEDULER_MAX_CONCURRENCY", "2")))
        self.FRONTIER_MAX_ATTEMPTS = max(1, int(os.getenv("SOURCE_INGEST_FRONTIER_MAX_ATTEMPTS", "2")))
        self.FRONTIER_BACKOFF_SECONDS = max(0, int(os.getenv("SOURCE_INGEST_FRONTIER_BACKOFF_SECONDS", "60")))
        self.FRONTIER_RUNNING_TIMEOUT_SECONDS = max(
            1,
            int(os.getenv("SOURCE_INGEST_FRONTIER_RUNNING_TIMEOUT_SECONDS", "300")),
        )
        self.DEFAULT_STALE_THRESHOLD_SECONDS = max(
            1,
            int(os.getenv("SOURCE_INGEST_DEFAULT_STALE_THRESHOLD_SECONDS", "86400")),
        )
        self.MARKET_SNAPSHOT_MAX_CLOSES = max(
            2,
            int(os.getenv("SOURCE_INGEST_MARKET_SNAPSHOT_MAX_CLOSES", "60")),
        )
        self.SOURCE_TIMESTAMP_FUTURE_TOLERANCE_SECONDS = max(
            0,
            int(os.getenv("SOURCE_INGEST_FUTURE_TIMESTAMP_TOLERANCE_SECONDS", "300")),
        )
        self.SEARCH_INGEST_NOTIFY_URL = os.getenv("SEARCH_INGEST_NOTIFY_URL", "").rstrip("/")
        self.PRODUCTION_POSTURE = require_source_search_posture("source-ingest")
        self._SOURCE_READINESS_MAX_STATE_BYTES = max(
            1,
            int(os.getenv("SOURCE_INGEST_READINESS_MAX_STATE_BYTES", str(1024 * 1024))),
        )
        self._SOURCE_READINESS_MAX_CONTROLLER_AGE_SECONDS = max(
            1,
            int(os.getenv("SOURCE_INGEST_READINESS_MAX_CONTROLLER_AGE_SECONDS", "300")),
        )

        startup = self.startup_clock = StartupClock(emit=os.getenv("SOURCE_INGEST_STARTUP_STAGE_LOG", "1") != "0")
        self.manager = IngestManager()
        with startup.stage("proposal_store", bytes=_file_size(self.PROPOSAL_STORE_PATH)):
            self.proposal_store = SourceChangeProposalStore.from_jsonl(self.PROPOSAL_STORE_PATH)
        self.llm_proposal_adapter = LLMSourceProposalAdapter(self.proposal_store)
        # Receipts that a gate proof or paper evidence references are kept past retention; when the evidence
        # cannot be read (or SOURCE_INGEST_PIN_EVIDENCE_PATHS is unset) retention drops nothing and health says why.
        with startup.stage("pin_source"):
            self.pin_source = PinSource.from_env(run_files_root=self.MARKET_DATA_STORAGE_ROOT)
        with startup.stage("schedule_store", bytes=_file_size(self.SCHEDULE_STORE_PATH)) as facts:
            self.store = JsonlIngestScheduleStore(self.SCHEDULE_STORE_PATH, pinned_run_ids=self.pin_source.run_ids)
            facts["runs"] = len(getattr(self.store, "_runs", ()) or ())
            facts["receipts"] = len(getattr(self.store, "_receipts", ()) or ())
        with startup.stage("connector_stores", bytes=_file_size(self.CONNECTOR_STORE_PATH)):
            self.connector_store = JsonlConfiguredConnectorStore(self.CONNECTOR_STORE_PATH)
            self.schedule_config_store = _StatCachedConnectorScheduleStore(self.CONNECTOR_SCHEDULE_CONFIG_PATH)
        self.configured_fetcher = ConfiguredConnectorFetcher(self.connector_store)
        with startup.stage("evidence_repository") as facts:
            self.evidence_repository = build_source_evidence_repository(self.SOURCE_EVIDENCE_STORE_PATH)
            facts.update(_evidence_repository_startup_facts(self.evidence_repository))
        self.evidence_builder = EvidenceBundleBuilder(self.evidence_repository)
        with startup.stage("dlq_spill_load", bytes=_file_size(self.DLQ_STORE_PATH)) as facts:
            self.dead_letter_queue = DeadLetterQueue(self.DLQ_STORE_PATH)
            facts["entries"] = self.dead_letter_queue.load_from_spill()
        def failure_policy(connector_id: str) -> tuple[int, int]:
            schedule = self.schedule_config_store.get_schedule(connector_id)
            return (schedule.interval_seconds if schedule else 3600, self.FRONTIER_BACKOFF_SECONDS)

        self.scheduler = IngestionScheduler(
            manager=self.manager, store=self.store, dead_letter_queue=self.dead_letter_queue,
            failure_policy=failure_policy,
        )
        self.replay_processor = DeadLetterReplayProcessor(schema_registry=SchemaRegistry())
        with startup.stage(
            "health_usage_requirement_stores",
            bytes=sum(
                _file_size(p) or 0
                for p in (self.SOURCE_HEALTH_STORE_PATH, self.SOURCE_USAGE_STORE_PATH, self.REQUIREMENT_STATE_PATH)
            ),
        ):
            self.source_health_store = SourceHealthStore.from_jsonl(self.SOURCE_HEALTH_STORE_PATH)
            self.source_usage_store = SourceUsageDailyStore.from_jsonl(self.SOURCE_USAGE_STORE_PATH)
            self.requirement_snapshot_store = RequirementSnapshotStore(self.REQUIREMENT_STATE_PATH)
        with startup.stage("latest_market_snapshot_store", bytes=_file_size(self.LATEST_MARKET_SNAPSHOT_PATH)):
            self.latest_market_snapshot_store = LatestMarketSnapshotStore(
                self.LATEST_MARKET_SNAPSHOT_PATH,
                max_closes=self.MARKET_SNAPSHOT_MAX_CLOSES,
                # MARKET_SNAPSHOT_STORE (journal default | dual | sqlite) is read by the store itself.
                # In sqlite mode the old-format export is rewritten at most once per interval (design 4.2 S2).
                export_min_interval_seconds=float(os.getenv("MARKET_SNAPSHOT_EXPORT_INTERVAL_SECONDS", "3600")),
            )
        self.snapshot_universe = SnapshotUniverse(
            self.latest_market_snapshot_store,
            state_path=self.LATEST_MARKET_SNAPSHOT_PATH.with_name(self.LATEST_MARKET_SNAPSHOT_PATH.name + ".universe.json"),
            storage_root=self.MARKET_DATA_STORAGE_ROOT,
            connector_market=self._connector_market_for_snapshot,
        )
        # The first due universe sweep runs here, before the app can answer /readyz, not inside the first
        # snapshot lookup (SOURCE-INGEST-READY-COVERS-SNAPSHOT-LOOKUP-20261118).
        self.snapshot_lookup_ready = False
        self.snapshot_warm_start_count = 0
        try:
            with startup.stage("warm_snapshot_lookup"):
                self._warm_snapshot_lookup()
        finally:
            self.snapshot_lookup_ready = True
        # The hourly sweep runs on this one background thread, never inside a lookup.
        self.snapshot_universe.start_background_sweeps()
        atexit.register(self.snapshot_universe.stop_background_sweeps)
        self.controller_token = load_controller_token(token_path=self.CONTROLLER_TOKEN_PATH, create=True)
        self.authoritative_reconcile_lock = threading.RLock()
        self.audit_store_lock = threading.RLock()
        self.source_execution_lock = threading.RLock()
        # The dated security listing: the collector host's state, read through the bundle transport (no provider
        # egress from hosted), kept as one file. Mode: SOURCE_INGEST_SECURITY_LISTING_MODE off|shadow|enforce.
        # One stage line each (SOURCE-INGEST-COLD-START-CONSTRUCTION-STAGES-20261201; Root 35 measured the three
        # together as listing_storage_writer_distillation_queue 38.4 s).
        with startup.stage("hosted_listing", bytes=_file_size(self.DATA_DIR / HOSTED_STATE_FILENAME)):
            self.hosted_listing = HostedListing(self.DATA_DIR / HOSTED_STATE_FILENAME, transport=self._listing_transport)
            set_hosted_listing(self.hosted_listing)
        with startup.stage("market_data_storage_writer"):
            self.market_data_storage_writer = MarketDataStorageWriter(
                self.MARKET_DATA_STORAGE_ROOT, listing_provider=self.hosted_listing
            )
        with startup.stage(
            "distillation_job_queue",
            bytes=_file_size(self.DISTILLATION_JOB_QUEUE_PATH),
            wal_bytes=_file_size(Path(f"{self.DISTILLATION_JOB_QUEUE_PATH}-wal")),
        ) as facts:
            self.distillation_job_queue = IngestDistillationJobQueue(self.DISTILLATION_JOB_QUEUE_PATH)
            facts["open_check"] = getattr(self.distillation_job_queue, "open_check", None)
        with startup.stage("source_management_store"):
            self.source_management_store = build_source_management_store(self.DATA_DIR)
        self._STRATEGY_SEED_STORE_PATH = Path(
            (os.getenv("STRATEGY_SPEC_SEED_STORE_PATH") or os.getenv("STRATEGY_SEED_STORE_PATH"))
            if data_dir is None and (os.getenv("STRATEGY_SPEC_SEED_STORE_PATH") or os.getenv("STRATEGY_SEED_STORE_PATH"))
            else str(self.DATA_DIR / "distill_seeds.jsonl")
        )
        self.strategy_seed_store = StrategySpecSeedStore(path=self._STRATEGY_SEED_STORE_PATH)
        self.source_command_engine = SourceCommandEngine(
            store=self.source_management_store,
            connector_store=self.connector_store,
            schedule_config_store=self.schedule_config_store,
            evidence_builder=self.evidence_builder,
        )

        self._registry_cache_lock = threading.RLock()
        self._cached_freshness_key: Any | None = None
        self._cached_freshness_group: dict[str, Any] | None = None
        self._cached_provider_examples: list[dict[str, Any]] | None = None
        self._latest_record_scan_count = 0
        self._run_winner_records: dict[str, tuple[str, SourceRecord]] = {}
        self._latest_record_cache_key: Any | None = None
        self._latest_record_cache_records: tuple[SourceRecord, ...] = ()
        self._latest_record_cache_value: dict[str, SourceRecord] = {}
        self._cached_dlq_summary_key: Any | None = None
        self._cached_dlq_summary_value: dict[str, Any] | None = None

        self._import_guard_lock = threading.RLock()
        self._last_import_input_digest: str | None = None
        self._last_import_report: Any | None = None

        self.pipeline = IngestPipelineService(self)
        # Persisted per-date summary of the run-file authority scan, so a cold start re-reads only date directories
        # whose run files changed since the last write (SOURCE-INGEST-COLD-START-BOUNDED-20261130).
        summary_env = os.getenv("SOURCE_INGEST_INSTRUMENT_AUTHORITY_SUMMARY_PATH", "").strip()
        self.INSTRUMENT_AUTHORITY_SUMMARY_PATH: Path | None = (
            None
            if summary_env.lower() in ("off", "0", "false", "no")
            else Path(summary_env or str(self.DATA_DIR / "instrument_authority_summary.json"))
        )
        register_instrument_authority_summary(self.MARKET_DATA_STORAGE_ROOT, self.INSTRUMENT_AUTHORITY_SUMMARY_PATH)
        with startup.stage("import_configured_connectors"):
            self.import_configured_connectors_if_changed()
        self.controller_readback_ready = False
        self.controller_warm_start_count = 0
        self.controller_readback_warm_error: str | None = None
        with startup.stage("warm_controller_readback"):
            self._warm_controller_readback(clock=startup)
        # The whole-file queue check reads every page; it starts only now so it never competes with the warm-up.
        start_queue_check = getattr(self.distillation_job_queue, "start_integrity_check", None)
        if start_queue_check is not None:
            start_queue_check()
        # Last: the first sync re-reads the settings above when a posture outlived a process restart.
        posture_dir = os.getenv(RUNTIME_POSTURE_DIR_ENV, "").strip()
        if posture_dir:
            self.runtime_posture = RuntimePosture(posture_dir, on_change=self._reload_posture_settings)
            self.runtime_posture.sync()
            self.runtime_posture.start()
        startup.total("runtime")

    def _reload_posture_settings(self) -> None:
        """Redo what start-up derives from the posture keys: the record cap and FinMind credential presence."""
        self.MAX_RECORDS_PER_JOB = int(os.getenv("SOURCE_INGEST_MAX_RECORDS", "100"))
        self._last_import_input_digest = None
        self.import_configured_connectors_if_changed()

    def import_configured_connectors_if_changed(self, *, force: bool = False) -> Any | None:
        """Guarded startup/change import of configured connectors into SourceManagementStore (SD-SRCM § 10.1)."""
        if not force and os.getenv("SOURCE_MANAGEMENT_STARTUP_IMPORT_ENABLED", "1").strip().lower() in ("0", "false", "no"):
            return self._last_import_report
        with self._import_guard_lock:
            try:
                configs, _fetch_states = self.connector_store.read_snapshot()
            except Exception:
                return self._last_import_report
            if not configs and not force:
                self._last_import_input_digest = "empty"
                return self._last_import_report
            try:
                schedules = self.schedule_config_store.list_schedules()
            except Exception:
                schedules = []
            try:
                managed_count = len(self.source_management_store.list_instances())
            except Exception:
                managed_count = 0

            digest_material = {
                "connectors": [
                    (c.connector.connector_id, c.connector.status.value, c.updated_at)
                    for c in sorted(configs, key=lambda item: item.connector.connector_id)
                ],
                "schedules": [
                    (s.connector_id, s.interval_seconds, s.enabled, s.updated_at)
                    for s in sorted(schedules, key=lambda item: item.connector_id)
                ],
                "managed_count": managed_count,
            }
            digest = sha256(json.dumps(digest_material, sort_keys=True).encode("utf-8")).hexdigest()
            if not force and self._last_import_input_digest == digest and managed_count >= len(configs):
                return self._last_import_report

            from .source_management_import import import_configured_connectors

            report = import_configured_connectors(
                management_store=self.source_management_store,
                connector_store=self.connector_store,
                schedule_config_store=self.schedule_config_store,
                schedule_store=self.store,
                runtime=self,
            )
            try:
                post_managed_count = len(self.source_management_store.list_instances())
            except Exception:
                post_managed_count = managed_count
            digest_material["managed_count"] = post_managed_count
            self._last_import_input_digest = sha256(
                json.dumps(digest_material, sort_keys=True).encode("utf-8")
            ).hexdigest()
            self._last_import_report = report
            return report

    # -----------------------------------------------------------------------
    # Authorization & Mutation Guards
    # -----------------------------------------------------------------------

    def _require_controller_authorization(self, authorization: str | None, *, operation: str) -> None:
        scheme, _, presented = str(authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not presented:
            raise HTTPException(
                status_code=401,
                detail=f"controller service authorization is required for {operation}",
            )
        current_token = load_controller_token(token_path=self.CONTROLLER_TOKEN_PATH, create=True)
        if not (
            hmac.compare_digest(presented, current_token)
            or hmac.compare_digest(presented, self.controller_token)
        ):
            raise HTTPException(
                status_code=403,
                detail=f"controller service authorization is invalid for {operation}",
            )

    def _require_service_authorization(self, authorization: str | None, *, operation: str) -> None:
        scheme, _, presented = str(authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not presented:
            raise HTTPException(
                status_code=401,
                detail=f"service authorization is required for {operation}",
            )
        current_controller_token = load_controller_token(token_path=self.CONTROLLER_TOKEN_PATH, create=True)
        service_token = os.getenv("SOURCE_INGEST_SERVICE_TOKEN", current_controller_token)
        if not (
            hmac.compare_digest(presented, current_controller_token)
            or hmac.compare_digest(presented, service_token)
            or hmac.compare_digest(presented, self.controller_token)
        ):
            raise HTTPException(
                status_code=403,
                detail=f"service authorization is invalid for {operation}",
            )
    def _connector_market_for_snapshot(self, connector_id: str) -> str | None:
        connector = self.manager.get_connector(connector_id)
        meta = getattr(connector, "metadata", None)
        if isinstance(meta, dict) and meta.get("market"):
            return str(meta["market"]).strip()
        return None

    def _is_controller_owned(self, connector: SourceConnector | None) -> bool:
        if connector is None:
            return False
        marker = connector.metadata.get(RECONCILIATION_METADATA_KEY)
        return bool(
            isinstance(marker, Mapping)
            and marker.get("managed_by") == "persona_source_provisioning_reconciler"
        )

    def _is_operator_stopped(self, connector: SourceConnector | None) -> bool:
        if connector is None:
            return False
        metadata = dict(connector.metadata or {})
        if metadata.get("operator_stop"):
            return True
        if connector.status == ConnectorStatus.DISABLED:
            reconciliation = metadata.get(RECONCILIATION_METADATA_KEY)
            if isinstance(reconciliation, Mapping) and reconciliation.get("retired_by_authoritative_snapshot") is True:
                return False
            return True
        return False

    def _fence_managed_connector_mutation(
        self,
        connector_id: str,
        authorization: str | None,
        *,
        operation: str,
        proposed_connector: SourceConnector | None = None,
    ) -> None:
        existing = self.connector_store.get_config(connector_id)
        if (
            self._is_controller_owned(existing.connector if existing is not None else None)
            or self._is_controller_owned(proposed_connector)
        ):
            self._require_controller_authorization(authorization, operation=operation)

    def _register_or_validate_connector(self, connector: SourceConnector) -> SourceConnector:
        connector = validate_external_source_connector(connector)
        # The manager is only a process-local cache and starts empty in the bounded runtime.
        # Compare against persisted ownership/contract even before a reconciler has warmed it,
        # and prefer that authority if another process has updated a cached connector.
        config = self.connector_store.get_config(connector.connector_id)
        existing = config.connector if config is not None else self.manager.get_connector(connector.connector_id)
        if existing is None:
            return self.manager.register_connector(connector)
        incoming = connector.to_dict()
        stored = existing.to_dict()
        if RECONCILIATION_METADATA_KEY not in (incoming.get("metadata") or {}):
            # The persona source reconciler is the only writer of its ownership marker. A caller
            # that registers the bare contract is compared against the stored contract minus that
            # marker; every other field, including all other metadata, must still match exactly.
            stored_metadata = dict(stored.get("metadata") or {})
            stored_metadata.pop(RECONCILIATION_METADATA_KEY, None)
            stored = {**stored, "metadata": stored_metadata}
        if stored != incoming:
            raise SourceEvidenceError(f"Connector already registered with different contract: {connector.connector_id}")
        self.manager.upsert_connector(existing)
        return existing

    def _assert_fetch_within_limit(self, fetch: ConfiguredFetchBody) -> None:
        if (fetch.mode == "provider_owned_adapter"
                and validate_provider_adapter_token(fetch.adapter or "") == AGORA_OWNER_ADAPTER_TOKEN):
            raise SourceEvidenceError("Agora fetch configuration is deployment-only")
        if len(fetch.records) > self.MAX_RECORDS_PER_JOB:
            raise HTTPException(status_code=413, detail=f"fetch.records exceeds SOURCE_INGEST_MAX_RECORDS={self.MAX_RECORDS_PER_JOB}")
        if fetch.mode == "external_feed" and fetch.max_records > self.MAX_RECORDS_PER_JOB:
            raise HTTPException(
                status_code=413,
                detail=f"fetch.max_records exceeds SOURCE_INGEST_MAX_RECORDS={self.MAX_RECORDS_PER_JOB}",
            )

    def _configure_connector(self, request: ConfigureConnectorRequest) -> dict[str, Any]:
        if request.connector.connector_id.strip() == AGORA_PLATFORM_SOURCE_CONNECTOR_ID:
            raise SourceEvidenceError("Agora connector configuration is deployment-only")
        self._assert_fetch_within_limit(request.fetch)
        connector = self._register_or_validate_connector(request.connector.to_domain())
        config = self.connector_store.upsert_config(connector, request.fetch.to_config())
        return {
            "connector": config.connector.to_dict(),
            "fetch": dict(config.fetch),
            "state": self.connector_store.get_fetch_state(connector.connector_id),
            "updated_at": config.updated_at,
        }

    def _source_record_schema(self) -> dict[str, Any]:
        return json.loads(self.SOURCE_RECORD_SCHEMA_PATH.read_text(encoding="utf-8"))

    # -----------------------------------------------------------------------
    # Summary & Metrics
    # -----------------------------------------------------------------------

    def _fetch_policy_summary(self, fetch: dict[str, Any] | None) -> dict[str, Any]:
        if not fetch:
            return {
                "configured": False,
                "mode": None,
            }
        mode = str(fetch.get("mode") or "")
        summary: dict[str, Any] = {
            "configured": True,
            "mode": mode,
            "allow_empty": bool(fetch.get("allow_empty", False)),
            "empty_reason": fetch.get("empty_reason"),
            "fail_until_attempt": int(fetch.get("fail_until_attempt") or 0),
        }
        if mode == "external_feed":
            parsed = urllib.parse.urlparse(str(fetch.get("url") or ""))
            summary.update(
                {
                    "url_scheme": parsed.scheme or None,
                    "url_host": parsed.netloc or None,
                    "allowed_url_prefix_count": len(fetch.get("allowed_url_prefixes") or []),
                    "timeout_seconds": fetch.get("timeout_seconds"),
                    "max_bytes": fetch.get("max_bytes"),
                    "max_records": fetch.get("max_records"),
                    "default_access_scope": list(fetch.get("default_access_scope") or []),
                    "respect_robots_txt": bool(fetch.get("respect_robots_txt", True)),
                }
            )
        elif mode == "static_records":
            summary.update(
                {
                    "records_count": len(fetch.get("records") or []),
                    "next_watermark": fetch.get("next_watermark"),
                }
            )
        elif mode == "provider_owned_adapter":
            summary.update(
                {
                    "adapter": fetch.get("adapter"),
                    "adapter_config_keys": sorted((fetch.get("adapter_config") or {}).keys()),
                    "request_keys": sorted((fetch.get("request") or {}).keys()),
                    "max_records": fetch.get("max_records"),
                    "next_watermark": fetch.get("next_watermark"),
                }
            )
        return summary

    def _schedule_summary(self, connector_id: str) -> dict[str, Any]:
        return self._schedule_summary_from_config(
            self.schedule_config_store.get_schedule(connector_id)
        )

    def _schedule_summary_from_config(self, schedule: Any | None) -> dict[str, Any]:
        if schedule is None:
            return {
                "configured": False,
                "enabled": False,
                "interval_seconds": 0,
            }
        return {
            "configured": True,
            "enabled": schedule.enabled,
            "interval_seconds": schedule.interval_seconds,
            "updated_at": schedule.updated_at,
        }

    def _run_status_value(self, run: Any) -> str:
        status = getattr(run, "status", "")
        return status.value if hasattr(status, "value") else str(status)

    def _run_effective_at(self, run: Any) -> datetime:
        from .pipeline import _parse_utc_datetime

        return (
            _parse_utc_datetime(getattr(run, "finished_at", None))
            or _parse_utc_datetime(getattr(run, "started_at", None))
            or datetime.min.replace(tzinfo=timezone.utc)
        )

    def _connector_stale_threshold_seconds(
        self,
        connector_metadata: Mapping[str, Any],
        schedule: Any | None,
    ) -> int:
        metadata = dict(connector_metadata)
        configured = metadata.get("stale_threshold_seconds") or metadata.get("freshness_sla_seconds")
        if configured not in (None, ""):
            try:
                return max(1, int(configured))
            except (TypeError, ValueError):
                pass
        cadence = int(schedule.interval_seconds) if schedule is not None else 0
        return max(self.DEFAULT_STALE_THRESHOLD_SECONDS, cadence * 2)

    def _connector_freshness_summary_from_snapshot(
        self,
        connector_id: str,
        *,
        connector_metadata: Mapping[str, Any],
        schedule: Any | None,
        watermark: Any | None,
        runs: list[Any] | tuple[Any, ...],
        receipts: list[IngestReceipt] | tuple[IngestReceipt, ...],
        now: datetime,
        latest_record: Any | None = None,
        _preordered_receipts: bool = False,
        _precomputed_latest_run: Any | None = None,
        failure_retry_at: str | None = None,
    ) -> dict[str, Any]:
        from .pipeline import _parse_utc_datetime

        # Run/receipt timestamps have second precision. Choosing the first run
        # or breaking receipt ties with a random UUID can pair current health
        # with an older bundle's run, failing the controller's real readback.
        if _precomputed_latest_run is not None:
            latest_run = _precomputed_latest_run
        else:
            latest_run = max(reversed(runs), key=self._run_effective_at) if runs else None
        if not _preordered_receipts:
            receipts = _ordered_run_receipts(receipts, runs)
        latest_receipt = receipts[-1] if receipts else None
        latest_success_receipt = None
        last_failed_receipt = None
        newest_source_receipt = None
        newest_source_dt = None
        future_limit = now + timedelta(seconds=self.SOURCE_TIMESTAMP_FUTURE_TOLERANCE_SECONDS)
        # Publication-based connectors keep their existing latest-receipt contract.
        publication_based = (
            connector_id in CHIP_PUBLICATION_SCHEDULES
            or connector_id in FINMIND_FUNDAMENTAL_PUBLICATION_DATASETS
        )
        # Completion order describes job health, not data recency: a backfill
        # can finish after today's collection. Select both in one receipt pass.
        for receipt in reversed(receipts):
            if last_failed_receipt is None and receipt.typed_failure is not None:
                last_failed_receipt = receipt
            if receipt.status != "completed":
                continue
            if latest_success_receipt is None:
                latest_success_receipt = receipt
            if publication_based:
                continue
            candidate_dt = _parse_utc_datetime(receipt.source_timestamp)
            if candidate_dt is not None and candidate_dt <= future_limit and (
                newest_source_dt is None or candidate_dt > newest_source_dt
            ):
                newest_source_receipt = receipt
                newest_source_dt = candidate_dt

        schedule_enabled = bool(schedule and schedule.enabled and schedule.interval_seconds > 0)
        last_success_at = (
            latest_success_receipt.finished_at
            if latest_success_receipt is not None
            else (watermark.updated_at if watermark is not None and not receipts else None)
        )
        last_success_dt = _parse_utc_datetime(last_success_at)
        # Retain the latest completed receipt's diagnostics if none is valid.
        source_receipt = newest_source_receipt or latest_success_receipt
        source_timestamp = source_receipt.source_timestamp if source_receipt is not None else None
        source_timestamp_dt = _parse_utc_datetime(source_timestamp)
        source_timestamp_status = (
            source_receipt.source_timestamp_status
            if source_receipt is not None
            else "missing"
        )
        if source_timestamp:
            if source_timestamp_dt is None:
                source_timestamp_status = "invalid"
            elif source_timestamp_dt > now + timedelta(seconds=self.SOURCE_TIMESTAMP_FUTURE_TOLERANCE_SECONDS):
                source_timestamp_status = "future"
                if connector_id in FINMIND_FUNDAMENTAL_PUBLICATION_DATASETS:
                    # Early-published newest closed period: its statutory stamp is legitimately ahead.
                    if finmind_fundamental_stamp_is_statutory(
                        FINMIND_FUNDAMENTAL_PUBLICATION_DATASETS[connector_id],
                        source_timestamp_dt.astimezone(TAIPEI_TZ).date(),
                        now,
                    ):
                        source_timestamp_status = "valid"
            elif source_timestamp_status in {"unknown", "missing", "invalid", "future"}:
                source_timestamp_status = "valid"
        elif not publication_based and source_timestamp_status == "valid":
            # Missing values cannot prove freshness; retain upstream failure
            # diagnostics (e.g. an invalid provider value normalized to None).
            source_timestamp_status = "missing"
        latest_run_at = self._run_effective_at(latest_run) if latest_run else None
        latest_run_status = self._run_status_value(latest_run) if latest_run else None
        next_due_at: str | None = None
        seconds_until_due: int | None = None
        staleness_seconds: int | None = None
        age_seconds = (
            max(0, int((now - source_timestamp_dt).total_seconds()))
            if source_timestamp_dt is not None and source_timestamp_status == "valid"
            else None
        )
        stale_threshold_seconds = self._connector_stale_threshold_seconds(
            connector_metadata,
            schedule,
        )
        chip_verdict = None
        if connector_id in CHIP_PUBLICATION_SCHEDULES:
            metadata = getattr(latest_record, "metadata", {}) or {}
            # A newer record from a failed/unaccepted run cannot prove freshness.
            record_run = metadata.get("source_ingest_run_id") or metadata.get("ingest_run_id")
            if latest_success_receipt is None or record_run != latest_success_receipt.ingest_run_id:
                metadata = {}
            chip_verdict = evaluate_chip_record_session(connector_id, record_metadata=metadata, now=now)
        is_taiwan = connector_id == "tw-twse-tpex-official-market"
        if is_taiwan and source_timestamp_dt is not None and source_timestamp_status == "valid":
            source_id_str = str(getattr(latest_record, "source_id", "") if latest_record is not None else "")
            if latest_record is None or not source_id_str.startswith("tw-official:"):
                stale = True
            else:
                lineage = {
                    "connector_ids": [connector_id],
                    "source_ids": [source_id_str],
                }
                cal_ev = None
                if latest_record is not None and hasattr(latest_record, "metadata") and isinstance(latest_record.metadata, Mapping):
                    cal_ev = latest_record.metadata.get("calendar_evidence")
                if cal_ev is None and latest_success_receipt is not None and hasattr(latest_success_receipt, "metadata") and isinstance(latest_success_receipt.metadata, Mapping):
                    cal_ev = latest_success_receipt.metadata.get("calendar_evidence")

                from services.execution.market_snapshot_admission import (
                    evaluate_taiwan_market_freshness,
                )

                tw_ok, _tw_reason, _tw_detail = evaluate_taiwan_market_freshness(
                    event_time_dt=source_timestamp_dt,
                    now_dt=now,
                    refresh_receipt_dt=last_success_dt,
                    lineage=lineage,
                    max_refresh_age_seconds=stale_threshold_seconds,
                    calendar_evidence=cal_ev,
                )
                stale = not tw_ok
        elif chip_verdict is not None:
            stale = chip_verdict.is_failure
        elif connector_id in FINMIND_FUNDAMENTAL_PUBLICATION_DATASETS:
            stale = source_timestamp_status != "valid" or (
                source_timestamp_dt is not None
                and not finmind_fundamental_publication_fresh(
                    FINMIND_FUNDAMENTAL_PUBLICATION_DATASETS[connector_id],
                    source_timestamp_dt,
                    now,
                )
            )
        else:
            stale = source_timestamp_status != "valid" or (
                age_seconds is not None and age_seconds > stale_threshold_seconds
            )
        is_due = False

        if schedule is None:
            status = "unscheduled"
        elif not schedule_enabled:
            status = "disabled"
        elif last_success_dt is None:
            status = "never_ingested"
            is_due = True
        else:
            due_at = last_success_dt + timedelta(seconds=schedule.interval_seconds)
            # SOURCE-TW-SUSPENSION-SAME-DAY-COVERAGE: a publication slot may only make a pull earlier.
            publication_due = collector_publication_due_at(connector_id, last_success_at=last_success_dt)
            if publication_due is not None and publication_due < due_at:
                due_at = publication_due
            next_due_at = due_at.replace(microsecond=0).isoformat().replace("+00:00", "Z")
            staleness_seconds = max(0, int((now - last_success_dt).total_seconds()))
            seconds_until_due = int((due_at - now).total_seconds())
            is_due = seconds_until_due <= 0
            status = "stale" if stale else ("due" if is_due else "fresh")
            seconds_until_due = max(0, seconds_until_due)

        if (
            latest_run is not None
            and latest_run_status in {"failed", "rejected"}
            and (last_success_dt is None or latest_run_at >= last_success_dt)
        ):
            status = "stale" if stale else "degraded"

        if (
            latest_receipt is not None
            and latest_receipt.status != "completed"
            and (
                last_success_dt is None
                or (
                    _parse_utc_datetime(latest_receipt.finished_at or latest_receipt.started_at) is not None
                    and _parse_utc_datetime(latest_receipt.finished_at or latest_receipt.started_at) >= last_success_dt
                )
            )
        ):
            status = "stale" if stale else "degraded"

        if chip_verdict is not None:
            if status in {"fresh", "due"} and chip_verdict.status == "not_yet_published":
                status = "not_yet_published"
            elif status == "stale" and chip_verdict.status == "provider_publication_late":
                status = "provider_publication_late"

        if failure_retry_at and (retry_dt := _parse_utc_datetime(failure_retry_at)) and retry_dt > now:
            is_due = False
            next_due_at = failure_retry_at
            seconds_until_due = max(0, int((retry_dt - now).total_seconds()))

        latest_run_payload = None
        if latest_run is not None:
            latest_run_payload = {
                "ingest_run_id": latest_run.ingest_run_id,
                "status": latest_run_status,
                "trigger_type": latest_run.trigger_type,
                "finished_at": latest_run.to_dict().get("finished_at"),
                "raw_count": latest_run.raw_count,
                "normalized_count": latest_run.normalized_count,
                "rejected_count": latest_run.rejected_count,
            }

        return {
            **({"chip_publication": chip_verdict.to_dict()} if chip_verdict is not None else {}),
            "schema_version": "source_connector_freshness.v2",
            "status": status,
            "stale": stale,
            "is_due": is_due,
            "schedule_enabled": schedule_enabled,
            "last_success_at": last_success_at,
            "source_timestamp": source_timestamp,
            "source_timestamp_status": source_timestamp_status,
            "age_seconds": age_seconds,
            "stale_threshold_seconds": stale_threshold_seconds,
            "last_failure_at": last_failed_receipt.finished_at if last_failed_receipt is not None else None,
            "last_typed_failure": (
                dict(last_failed_receipt.typed_failure)
                if last_failed_receipt is not None and last_failed_receipt.typed_failure is not None
                else None
            ),
            "last_watermark": watermark.value if watermark else None,
            "last_ingest_run_id": watermark.last_ingest_run_id if watermark else None,
            "latest_run": latest_run_payload,
            "latest_receipt": _receipt_summary(latest_receipt) if latest_receipt is not None else None,
            "staleness_seconds": staleness_seconds,
            "next_due_at": next_due_at,
            "next_run_at": next_due_at,
            "seconds_until_due": seconds_until_due,
        }

    def _grouped_freshness_snapshot(self) -> dict[str, Any]:
        store = self.store
        if (
            "read_freshness_snapshot" not in getattr(store, "__dict__", {})
            and hasattr(store, "_reload_if_changed_unlocked")
            and hasattr(store, "_lock_path")
            and hasattr(store, "_lock")
        ):
            from .process_lock import exclusive_file_lock

            with exclusive_file_lock(store._lock_path, store._lock):
                store._reload_if_changed_unlocked()
                last_run_obj = next(reversed(store._runs.values()), None) if store._runs else None
                last_rcp_obj = next(reversed(store._receipts.values()), None) if store._receipts else None
                wm_sig = tuple((k, id(v)) for k, v in store._watermarks.items())
                cache_key: Any = (
                    id(store),
                    getattr(store, "_read_key", None),
                    getattr(store, "_read_offset", 0),
                    len(store._runs),
                    len(store._receipts),
                    id(last_run_obj),
                    id(last_rcp_obj),
                    wm_sig,
                )
                with self._registry_cache_lock:
                    if self._cached_freshness_key == cache_key and self._cached_freshness_group is not None:
                        return self._cached_freshness_group
                runs_tuple = tuple(store._runs.values())
                receipts_tuple = tuple(store._sort_receipts_unlocked(store._receipts.values()))
                watermarks_dict = dict(store._watermarks)
        else:
            snapshot = store.read_freshness_snapshot()
            runs_tuple = tuple(snapshot.get("runs", ()))
            receipts_tuple = tuple(snapshot.get("receipts", ()))
            watermarks_dict = dict(snapshot.get("watermarks", {}))
            cache_key = None

        runs_by_connector: dict[str, list[Any]] = {}
        for run in runs_tuple:
            cid = str(getattr(run, "connector_id", ""))
            runs_by_connector.setdefault(cid, []).append(run)
        receipts_by_connector: dict[str, list[IngestReceipt]] = {}
        for receipt in receipts_tuple:
            receipts_by_connector.setdefault(receipt.connector_id, []).append(receipt)

        ordered_receipts_by_connector: dict[str, tuple[IngestReceipt, ...]] = {}
        latest_completed_run_id_by_connector: dict[str, str] = {}
        all_cids = set(runs_by_connector) | set(receipts_by_connector)
        for cid in all_cids:
            c_runs = runs_by_connector.get(cid, ())
            c_recs = receipts_by_connector.get(cid, ())
            ordered = tuple(_ordered_run_receipts(c_recs, c_runs)) if c_recs else ()
            ordered_receipts_by_connector[cid] = ordered
            latest_completed = next((r for r in reversed(ordered) if r.status == "completed"), None)
            if latest_completed is not None and latest_completed.ingest_run_id:
                latest_completed_run_id_by_connector[cid] = str(latest_completed.ingest_run_id)

        latest_run_by_connector: dict[str, Any] = {
            cid: max(reversed(c_runs), key=self._run_effective_at)
            for cid, c_runs in runs_by_connector.items()
            if c_runs
        }

        grouped = {
            "runs_by_connector": {cid: tuple(c_runs) for cid, c_runs in runs_by_connector.items()},
            "receipts_by_connector": ordered_receipts_by_connector,
            "ordered_receipts_by_connector": ordered_receipts_by_connector,
            "latest_run_by_connector": latest_run_by_connector,
            "latest_completed_run_id_by_connector": latest_completed_run_id_by_connector,
            "watermarks": watermarks_dict,
        }
        if cache_key is not None:
            with self._registry_cache_lock:
                self._cached_freshness_key = cache_key
                self._cached_freshness_group = grouped
        return grouped

    def _connector_failure_retry_at(
        self, connector_id: str, *, snapshot: Mapping[str, Any] | None = None,
        watermark: Any = None,
    ) -> str | None:
        # Snapshot-only consumers and legacy store implementations have no
        # repeat state. Keep I/O at the runtime boundary, outside the projection.
        # Bulk readbacks pass one per-sweep snapshot plus the watermark they already
        # hold, so no per-connector lock or watermark read happens inside the loop.
        store = getattr(self, "store", None)
        if snapshot is not None and callable(getattr(store, "failure_retry_at_from_snapshot", None)):
            return store.failure_retry_at_from_snapshot(
                snapshot, connector_id, getattr(watermark, "value", None))
        read_retry_at = getattr(store, "failure_retry_at", None)
        return read_retry_at(connector_id) if callable(read_retry_at) else None

    def _failure_repeat_snapshot(self) -> Mapping[str, Any] | None:
        read = getattr(getattr(self, "store", None), "failure_repeat_snapshot", None)
        return read() if callable(read) else None

    def _connector_freshness_summary(self, connector_id: str) -> dict[str, Any]:
        config = self.connector_store.get_config(connector_id)
        schedule = self.schedule_config_store.get_schedule(connector_id)
        grouped = self._grouped_freshness_snapshot()
        runs = grouped["runs_by_connector"].get(connector_id, ())
        receipts = grouped["ordered_receipts_by_connector"].get(connector_id, ())
        latest_run = grouped["latest_run_by_connector"].get(connector_id)
        if connector_id == "tw-twse-tpex-official-market" or connector_id in CHIP_PUBLICATION_SCHEDULES:
            latest_record = self._latest_source_record_by_connector(
                receipts_by_connector=grouped["ordered_receipts_by_connector"],
                runs_by_connector=grouped["runs_by_connector"],
                connector_ids=(connector_id,),
            ).get(connector_id)
            # Readback already paid for the record scan: seed the run-hook winner slot (legacy/cold
            # instances) so the ingest path never has to scan for it.
            latest_completed = next((r for r in reversed(receipts) if r.status == "completed"), None)
            if latest_record is not None and latest_completed is not None and latest_completed.ingest_run_id:
                with self._registry_cache_lock:
                    held = self._run_winner_records.get(connector_id)
                    if held is None or held[0] != str(latest_completed.ingest_run_id):
                        self._run_winner_records[connector_id] = (str(latest_completed.ingest_run_id), latest_record)
        else:
            latest_record = None
        return self._connector_freshness_summary_from_snapshot(
            connector_id,
            connector_metadata=(config.connector.metadata if config is not None else {}),
            schedule=schedule,
            watermark=grouped["watermarks"].get(connector_id),
            runs=runs,
            receipts=receipts,
            now=datetime.now(timezone.utc),
            latest_record=latest_record,
            _preordered_receipts=True,
            _precomputed_latest_run=latest_run,
            failure_retry_at=self._connector_failure_retry_at(connector_id),
        )

    def _note_run_winner_record(
        self, connector_id: str, run_id: str, records: Sequence[SourceRecord]
    ) -> None:
        """Maintain the connector's receipt-bound freshness record from the run's own records.

        The existing rank (``_source_record_rank_key``) is applied to the records the finished run
        produced, with that run as the accepted run, so no stored record is read.  The winner is kept
        per connector (one slot) and is only consulted while its run is the latest completed one.
        """
        if not run_id:
            return
        # Rejected rows are never persisted (pipeline keeps only non-rejected records), so they cannot
        # be the receipt-bound freshness record; a run with only rejected rows delivered nothing new.
        records = [record for record in records if not record.is_rejected]
        if not records:
            # A completed run that delivered nothing new (provider still serving the prior session, or
            # every row deduped) keeps the previous winner: carry it forward to this run, in process or
            # by the persisted pointer (keyed read), so the state stays run-derived.
            with self._registry_cache_lock:
                held = self._run_winner_records.get(connector_id)
            if held is None:
                carried = self._persisted_run_winner(connector_id, None)
                if carried is not None:
                    held = (run_id, carried)
            if held is not None:
                with self._registry_cache_lock:
                    self._run_winner_records[connector_id] = (run_id, held[1])
            return
        active_symbols = _active_contract_symbols()
        best: tuple[tuple[Any, ...], SourceRecord] | None = None
        from .pipeline import with_source_ingest_run

        for record in records:
            # Rank the run's rows exactly as the durable projection will carry them.
            stamped = with_source_ingest_run(record, run_id)
            key = self._source_record_rank_key(stamped, run_id, active_symbols)
            if best is None or key > best[0]:
                best = (key, stamped)
        if best is not None:
            with self._registry_cache_lock:
                self._run_winner_records[connector_id] = (run_id, best[1])

    def _persisted_run_winner(self, connector_id: str, run_id: str | None) -> SourceRecord | None:
        """The receipt-bound freshness record named by the instance's last run-derived snapshot (keyed read)."""
        mgmt = self.source_management_store
        instance = mgmt.get_instance_by_connector_id(connector_id)
        if instance is None:
            return None
        # Bounded keyed read: at most the per-instance retention cap of snapshots, newest first. Command
        # handlers (validate/canary) write snapshots without usage, so the pointer may sit behind them.
        pointer = None
        for snap in mgmt.list_observed_snapshots(instance.data_source_id, limit=int(getattr(mgmt, "max_observed_snapshots_per_instance", 100))):
            candidate = (snap.usage or {}).get("freshness_input")
            if isinstance(candidate, Mapping) and (run_id is None or str(candidate.get("run_id") or "") == run_id):
                pointer = candidate
                break
        if pointer is None:
            return None
        source_id = str(pointer.get("source_id") or "")
        record = self.evidence_repository.get_source_record(source_id) if source_id else None
        if record is None or record.connector_id != connector_id:
            return None
        return record

    def record_run_observed_state(
        self,
        connector_id: str,
        *,
        run_status: str,
        records: Sequence[SourceRecord] = (),
        run_id: str = "",
    ) -> bool:
        """Update the registered instance's observed state after one completed ingest run.

        One connector-scoped freshness read (the same ``_connector_freshness_summary_from_snapshot``
        rule as health readback) and one bounded store write; never scans the management store.
        Best effort: an observed-state failure must not fail the ingest that already finished.
        """
        try:
            store = self.store
            if not hasattr(store, "read_connector_latest_freshness_facts"):
                return False
            if run_status == "completed":
                self._note_run_winner_record(connector_id, run_id, records)
            snapshot = store.read_connector_latest_freshness_facts(connector_id)
            runs = snapshot["runs"]
            # Facts are already in full-snapshot order (durable positions); re-sorting with one run would lose it.
            receipts = tuple(snapshot["receipts"])
            latest_run = max(reversed(runs), key=self._run_effective_at) if runs else None
            config = self.connector_store.get_config(connector_id)
            latest_record = None
            freshness_input: dict[str, str] | None = None
            pending_reason: str | None = None
            if connector_id == "tw-twse-tpex-official-market" or connector_id in CHIP_PUBLICATION_SCHEDULES:
                with self._registry_cache_lock:
                    winner = self._run_winner_records.get(connector_id)
                latest_completed = next((r for r in reversed(receipts) if r.status == "completed"), None)
                if winner is not None and latest_completed is not None and winner[0] == latest_completed.ingest_run_id:
                    latest_record = winner[1]
                    freshness_input = {"run_id": winner[0], "source_id": winner[1].source_id}
                elif latest_completed is not None:
                    # Restart / cold cache: the pointer persisted with the last run-derived snapshot is
                    # re-read by key (one lookup), only while it still names the latest completed run.
                    latest_record = self._persisted_run_winner(connector_id, str(latest_completed.ingest_run_id))
                    if latest_record is None:
                        # No in-process winner and no persisted pointer (legacy/imported instance, or a command
                        # snapshot hid it): read nothing from the evidence table. The next completed run writes
                        # the pointer; until then the state reads pending_next_completed_run.
                        pending_reason = PENDING_NEXT_COMPLETED_RUN
                    if latest_record is not None:
                        with self._registry_cache_lock:
                            self._run_winner_records[connector_id] = (str(latest_completed.ingest_run_id), latest_record)
                        freshness_input = {"run_id": str(latest_completed.ingest_run_id), "source_id": latest_record.source_id}
            freshness = self._connector_freshness_summary_from_snapshot(
                connector_id,
                connector_metadata=(config.connector.metadata if config is not None else {}),
                schedule=self.schedule_config_store.get_schedule(connector_id),
                watermark=snapshot["watermarks"].get(connector_id),
                runs=runs,
                receipts=receipts,
                now=datetime.now(timezone.utc),
                latest_record=latest_record,
                _preordered_receipts=True,
                _precomputed_latest_run=latest_run,
                failure_retry_at=self._connector_failure_retry_at(connector_id),
            )
            return record_run_observed_state(
                self.source_management_store,
                connector_id=connector_id,
                freshness=freshness,
                run_status=run_status,
                freshness_input=freshness_input,
                pending_reason=pending_reason,
            ) is not None
        except Exception:
            logging.getLogger(__name__).warning(
                "run-derived observed state update failed for %s", connector_id, exc_info=True
            )
            return False

    def _connector_latest_freshness_summary(self, connector_id: str) -> Mapping[str, Any] | None:
        """Compute connector-scoped freshness via O(1) maintained facts without full-store scans."""
        store = self.store
        if not hasattr(store, "read_connector_latest_freshness_facts"):
            return None
        snapshot = store.read_connector_latest_freshness_facts(connector_id)
        runs = snapshot["runs"]
        receipts = tuple(snapshot["receipts"])
        latest_run = max(reversed(runs), key=self._run_effective_at) if runs else None
        config = self.connector_store.get_config(connector_id)
        return self._connector_freshness_summary_from_snapshot(
            connector_id,
            connector_metadata=(config.connector.metadata if config is not None else {}),
            schedule=self.schedule_config_store.get_schedule(connector_id),
            watermark=snapshot["watermarks"].get(connector_id),
            runs=runs,
            receipts=receipts,
            now=datetime.now(timezone.utc),
            latest_record=None,
            _preordered_receipts=True,
            _precomputed_latest_run=latest_run,
            failure_retry_at=self._connector_failure_retry_at(connector_id),
        )

    def record_unoffered_collector_observed_state(
        self,
        connector_id: str,
        *,
        offering: Mapping[str, Any],
        freshness: Mapping[str, Any] | None = None,
    ) -> bool:
        """Bounded change-only observed-state update for a Collector connector skipped with offered=False.

        Reuses the caller's precomputed freshness summary when supplied (reconcile post-readback),
        or computes connector-scoped freshness via O(1) maintained facts inside the store lock after
        reading management prior. Stale readback never replaces a newer completed receipt, lineage,
        watermark, or desired scope.
        Best effort: never fails reconciliation or scheduling and never manufactures an ingest run.
        """
        if not isinstance(offering, Mapping) or offering.get("offered") is not False:
            return False
        try:
            supplied_freshness = freshness if isinstance(freshness, Mapping) else None
            return (
                record_unoffered_collector_observed_state(
                    self.source_management_store,
                    connector_id=connector_id,
                    offering=offering,
                    freshness=supplied_freshness,
                    freshness_provider=(
                        None
                        if supplied_freshness is not None
                        else lambda: self._connector_latest_freshness_summary(connector_id)
                    ),
                )
                is not None
            )
        except Exception:
            logging.getLogger(__name__).warning(
                "unoffered collector observed state update failed for %s", connector_id, exc_info=True
            )
            return False

    def _reconcile_unoffered_collector_observations(self, readback: Mapping[str, Any]) -> int:
        """Project offered=False Collector statuses already present in reconcile post-readback."""
        updated = 0
        for item in readback.get("connectors") or ():
            if not isinstance(item, Mapping):
                continue
            offering = item.get("collector_offering")
            if not isinstance(offering, Mapping) or offering.get("offered") is not False:
                continue
            connector_id = str(item.get("connector_id") or "").strip()
            if not connector_id:
                continue
            freshness = item.get("freshness") if isinstance(item.get("freshness"), Mapping) else None
            if self.record_unoffered_collector_observed_state(
                connector_id,
                offering=offering,
                freshness=freshness,
            ):
                updated += 1
        return updated

    def _warm_snapshot_lookup(self) -> None:
        """Run the first due universe sweep once, before readiness, instead of inside the first lookup.

        ``SnapshotUniverse._last_sweep`` starts at 0, so the first ``snapshot_for_request`` after a start found
        the sweep due and ran it (withdraw_symbols -> journal compaction) in its ``finally`` under the universe
        lock: about 20 s on a hosted-shaped journal.  A sweep that cannot run is left for the hourly one.
        """
        universe = self.snapshot_universe
        self.snapshot_warm_start_count += 1
        with universe._lock:
            universe._last_sweep = time.monotonic()
            if not universe.ready:
                return
            try:
                universe.sweep()
            except (MarketSnapshotStateError, OSError):
                pass

    def _warm_controller_readback(self, clock: StartupClock | None = None) -> bool:
        """Warm controller-stage readback and instrument authority caches before /readyz turns 200."""
        self.controller_warm_start_count += 1
        self.controller_readback_ready = False
        clock = clock or StartupClock(emit=False)
        try:
            with clock.stage("warm_grouped_freshness") as facts:
                grouped = self._grouped_freshness_snapshot()
                facts["connectors"] = len(grouped["runs_by_connector"])
            with clock.stage("warm_latest_record") as facts:
                latest = self._latest_source_record_by_connector(
                    receipts_by_connector=grouped["ordered_receipts_by_connector"],
                    runs_by_connector=grouped["runs_by_connector"],
                    _precomputed_latest_run_by_connector=grouped["latest_completed_run_id_by_connector"],
                )
                facts["connectors"] = len(latest)
                facts["source_records_scanned"] = getattr(self, "_latest_record_scan_count", None)
                # Rows PostgreSQL cannot rank, so each read ranks them in Python; expected 0.
                facts["irregular_rows"] = getattr(self.evidence_repository, "irregular_source_record_count", None)
            with clock.stage("warm_dlq_summary"):
                self._dlq_readback_summary()
            if (self.MARKET_DATA_STORAGE_ROOT / "daily_bars" / "_manifest").is_dir() or (
                self.MARKET_DATA_STORAGE_ROOT / "normalized"
            ).is_dir():
                with clock.stage("warm_instrument_authority") as facts:
                    facts["tickers"] = len(_cached_stored_instrument_authority(self.MARKET_DATA_STORAGE_ROOT))
                    facts.update(_INSTRUMENT_AUTHORITY_LAST_STATS.get(str(self.MARKET_DATA_STORAGE_ROOT)) or {})
            if self._latest_record_cache_key is None or self._cached_dlq_summary_key is None:
                raise RuntimeError("controller readback caches remained unset after warm-up")
        except Exception as exc:
            self.controller_readback_ready = False
            self.controller_readback_warm_error = f"{type(exc).__name__}: {exc}"
            return False
        self.controller_readback_warm_error = None
        self.controller_readback_ready = True
        return True

    def _source_freshness_readiness(self) -> dict[str, Any]:
        """Return a fixed-cost readiness projection from the controller snapshot."""
        from .pipeline import _parse_utc_datetime

        if not getattr(self, "controller_readback_ready", True):
            payload: dict[str, Any] = {
                "status": "degraded",
                "data_ready": False,
                "controller_readback_ready": False,
                "scheduled_connector_count": 0,
                "stale_connector_count": 0,
                "degraded_connector_count": 0,
                "reason": "controller_readback_warming",
            }
            warm_error = getattr(self, "controller_readback_warm_error", None)
            if warm_error is not None:
                payload["warm_error"] = warm_error
            return payload

        try:
            state_size_bytes = self.CONTROLLER_STATE_PATH.stat().st_size
        except FileNotFoundError:
            return {
                "status": "not_observed",
                "data_ready": False,
                "scheduled_connector_count": 0,
                "stale_connector_count": 0,
                "degraded_connector_count": 0,
                "reason": "controller_state_missing",
            }
        except OSError as exc:
            return {
                "status": "degraded_data",
                "data_ready": False,
                "scheduled_connector_count": 0,
                "stale_connector_count": 0,
                "degraded_connector_count": 0,
                "reason": f"controller_state_stat_failed:{type(exc).__name__}",
            }
        if state_size_bytes > self._SOURCE_READINESS_MAX_STATE_BYTES:
            return {
                "status": "degraded_data",
                "data_ready": False,
                "scheduled_connector_count": 0,
                "stale_connector_count": 0,
                "degraded_connector_count": 0,
                "state_size_bytes": state_size_bytes,
                "reason": "controller_state_exceeds_readiness_budget",
            }
        try:
            state = ControllerStateStore(self.CONTROLLER_STATE_PATH).load()
        except ControllerStateError as exc:
            return {
                "status": "degraded_data",
                "data_ready": False,
                "scheduled_connector_count": 0,
                "stale_connector_count": 0,
                "degraded_connector_count": 0,
                "state_size_bytes": state_size_bytes,
                "reason": f"controller_state_invalid:{exc}",
            }
        if state is None:
            return {
                "status": "not_observed",
                "data_ready": False,
                "scheduled_connector_count": 0,
                "stale_connector_count": 0,
                "degraded_connector_count": 0,
                "reason": "controller_state_missing",
            }

        actual = dict(state.actual_readback)
        terminal_inventory = actual.get("terminal_connectors")
        terminal_connectors = (
            terminal_inventory.get("items")
            if isinstance(terminal_inventory, Mapping) and isinstance(terminal_inventory.get("items"), list)
            else []
        )
        scheduled = [
            item
            for item in terminal_connectors
            if isinstance(item, Mapping) and bool(dict(item.get("schedule") or {}).get("enabled"))
        ]
        stale = [
            item
            for item in scheduled
            if str(dict(item.get("freshness") or {}).get("status") or "") == "stale"
        ]
        degraded = [
            item
            for item in scheduled
            if str(dict(item.get("freshness") or {}).get("status") or "") in {"degraded", "never_ingested"}
        ]
        heartbeat = _parse_utc_datetime(state.heartbeat_at)
        heartbeat_age_seconds = (
            max(0, int((datetime.now(timezone.utc) - heartbeat).total_seconds()))
            if heartbeat is not None
            else None
        )
        controller_stale = (
            heartbeat_age_seconds is None
            or heartbeat_age_seconds > self._SOURCE_READINESS_MAX_CONTROLLER_AGE_SECONDS
        )
        return {
            "status": "stale" if stale or controller_stale else ("degraded_data" if degraded else "ok"),
            "data_ready": not stale and not degraded and not controller_stale,
            "controller_stale": controller_stale,
            "reason": "controller_stale" if controller_stale else None,
            "controller_max_age_seconds": self._SOURCE_READINESS_MAX_CONTROLLER_AGE_SECONDS,
            "scheduled_connector_count": len(scheduled),
            "stale_connector_count": len(stale),
            "degraded_connector_count": len(degraded),
            # Items the last reconcile left alone because a newer release wrote them (RC1 WP1.5).
            "skipped_count": int(state.reconcile.get("skipped_count") or 0),
            "skipped_ids": list(state.reconcile.get("skipped_ids") or [])[:50],
            "controller_state_size_bytes": state_size_bytes,
            "controller_heartbeat_age_seconds": heartbeat_age_seconds,
            "connector_inventory_count": (
                terminal_inventory.get("count") if isinstance(terminal_inventory, Mapping) else 0
            ),
            "connector_inventory_truncated": bool(
                terminal_inventory.get("truncated") if isinstance(terminal_inventory, Mapping) else False
            ),
            "provider_egress_attempted": bool(state.schedule.get("provider_egress_attempted")),
        }

    @staticmethod
    def _listing_transport() -> Any:
        """The bundle transport the collector pull already uses; None while no collector token is provisioned."""
        from .connectors.collector_bundle import COLLECTOR_BUNDLE_TOKEN_ENV, HttpBundleTransport, collector_host

        if not os.environ.get(COLLECTOR_BUNDLE_TOKEN_ENV, "").strip():
            return None
        return HttpBundleTransport(host=collector_host(), timeout_seconds=20.0)

    def _source_runtime_metrics(self) -> dict[str, Any]:
        readiness = self._source_freshness_readiness()
        return {
            "controller_state_size_bytes": readiness.get("controller_state_size_bytes", 0),
            "connector_count": readiness.get("connector_inventory_count", 0),
            "scheduled_connector_count": readiness.get("scheduled_connector_count", 0),
            "stale_connector_count": readiness.get("stale_connector_count", 0),
            "degraded_connector_count": readiness.get("degraded_connector_count", 0),
            "skipped_count": readiness.get("skipped_count", 0),
            "skipped_ids": readiness.get("skipped_ids", []),
            "posture_alert_count": self.PRODUCTION_POSTURE.alert_count(),
            "latest_market_snapshot_journal": self.latest_market_snapshot_store.journal_stats(),
            "ingest_schedule_journal": JsonlIngestScheduleStore.journal_stats_for_path(self.SCHEDULE_STORE_PATH),
            "security_listing": self.hosted_listing.health(),
        }

    def _connector_schema_hash(self, connector: SourceConnector, fetch: dict[str, Any] | None) -> str:
        metadata_hash = connector.metadata.get("schema_hash")
        if metadata_hash not in (None, "", [], {}):
            return str(metadata_hash)
        payload = {
            "connector_id": connector.connector_id,
            "source_type": connector.source_type.value,
            "provider": connector.provider,
            "license_scope": connector.license_scope,
            "metadata": dict(connector.metadata),
            "fetch_policy": self._fetch_policy_summary(fetch),
        }
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        return sha256(body).hexdigest()[:16]

    def _expected_rows(self, connector: SourceConnector, fetch: dict[str, Any] | None) -> int | None:
        metadata = dict(connector.metadata)
        for key in ("expected_rows_per_run", "expected_rows"):
            value = metadata.get(key)
            if value not in (None, "", [], {}):
                return int(value)
        if fetch:
            if fetch.get("mode") == "static_records":
                return len(fetch.get("records") or [])
            if fetch.get("mode") == "external_feed" and fetch.get("max_records") not in (None, ""):
                return int(fetch["max_records"])
        return None

    def _connector_health_metrics(
        self,
        connector: SourceConnector,
        *,
        fetch: dict[str, Any] | None,
        state: dict[str, Any],
        freshness: dict[str, Any],
    ) -> dict[str, Any]:
        latest_run = freshness.get("latest_run") if isinstance(freshness.get("latest_run"), dict) else None
        row_count = latest_run.get("normalized_count") if latest_run else None
        source_error = state.get("last_error")
        if not source_error and latest_run and latest_run.get("status") in {"failed", "rejected"}:
            source_error = f"latest ingest run {latest_run['status']}"
        return {
            "schema_version": "source_connector_health_metrics.v1",
            "last_success_at": freshness.get("last_success_at"),
            "row_count": row_count,
            "expected_rows": self._expected_rows(connector, fetch),
            "watermark": freshness.get("last_watermark"),
            "schema_hash": self._connector_schema_hash(connector, fetch),
            "staleness_seconds": freshness.get("staleness_seconds"),
            "source_error": source_error,
        }

    def _connector_registry_entry(
        self,
        connector: SourceConnector,
        *,
        fetch: dict[str, Any] | None,
        state: dict[str, Any] | None,
        schedule: dict[str, Any],
        freshness: dict[str, Any],
    ) -> dict[str, Any]:
        state_payload = state or {
            "connector_id": connector.connector_id,
            "attempts": 0,
            "successful_attempts": 0,
            "failed_attempts": 0,
            "last_error": None,
            "updated_at": None,
        }
        return {
            "schema_version": "source_connector_registry_entry.v1",
            "connector_id": connector.connector_id,
            "provider": connector.provider,
            "source_type": connector.source_type.value,
            "status": connector.status.value,
            "supported_modes": [mode.value for mode in connector.supported_modes],
            "policy": connector.policy_summary(),
            "metadata": dict(connector.metadata),
            "fetch_policy": self._fetch_policy_summary(fetch),
            "schedule": schedule,
            "freshness": freshness,
            "health_metrics": self._connector_health_metrics(
                connector,
                fetch=fetch,
                state=state_payload,
                freshness=freshness,
            ),
            "state": state_payload,
            "crawler_policy": crawler_policy_for_connector(
                connector,
                fetch=fetch,
                schedule=schedule,
                freshness=freshness,
                state=state_payload,
            ),
        }

    def _source_connector_entries(self) -> list[dict[str, Any]]:
        configs, fetch_states = self.connector_store.read_snapshot()
        configured_by_id = {config.connector.connector_id: config for config in configs}
        schedules = {
            schedule.connector_id: schedule
            for schedule in self.schedule_config_store.list_schedules()
        }
        grouped_freshness = self._grouped_freshness_snapshot()
        runs_by_connector = grouped_freshness["runs_by_connector"]
        receipts_by_connector = grouped_freshness["ordered_receipts_by_connector"]
        latest_run_by_connector = grouped_freshness["latest_run_by_connector"]
        watermarks = grouped_freshness["watermarks"]
        observed_at = datetime.now(timezone.utc)

        connector_ids = set(configured_by_id)
        connectors = list(self.manager.list_connectors())
        connector_ids.update(connector.connector_id for connector in connectors)

        session_connector_ids = connector_ids & ({"tw-twse-tpex-official-market"} | set(CHIP_PUBLICATION_SCHEDULES))
        if session_connector_ids:
            latest_by_connector = self._latest_source_record_by_connector(
                receipts_by_connector=receipts_by_connector,
                runs_by_connector=runs_by_connector,
                connector_ids=session_connector_ids,
            )
        else:
            latest_by_connector = {}

        entries: list[dict[str, Any]] = []
        failure_snapshot = self._failure_repeat_snapshot()
        for connector_id in sorted(connector_ids):
            config = configured_by_id.get(connector_id)
            connector = config.connector if config else self.manager.get_connector(connector_id)
            if connector is None:
                continue
            schedule_config = schedules.get(connector_id)
            entries.append(
                self._connector_registry_entry(
                    connector,
                    fetch=dict(config.fetch) if config else None,
                    state=fetch_states.get(connector_id) if config else None,
                    schedule=self._schedule_summary_from_config(schedule_config),
                    freshness=self._connector_freshness_summary_from_snapshot(
                        connector_id,
                        connector_metadata=connector.metadata,
                        schedule=schedule_config,
                        watermark=watermarks.get(connector_id),
                        runs=runs_by_connector.get(connector_id, ()),
                        receipts=receipts_by_connector.get(connector_id, ()),
                        now=observed_at,
                        latest_record=latest_by_connector.get(connector_id),
                        _preordered_receipts=True,
                        _precomputed_latest_run=latest_run_by_connector.get(connector_id),
                        failure_retry_at=self._connector_failure_retry_at(
                            connector_id, snapshot=failure_snapshot, watermark=watermarks.get(connector_id)),
                    ),
                )
            )
        return entries

    def _source_policy_registry_payload(
        self,
        entries: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if entries is None:
            entries = self._source_connector_entries()
        connector_policies = [dict(entry["crawler_policy"]) for entry in entries]
        return policy_registry_payload(
            connector_policies,
            max_records_per_job=self.MAX_RECORDS_PER_JOB,
            scheduler_max_concurrency=self.SCHEDULER_MAX_CONCURRENCY,
            frontier_max_attempts=self.FRONTIER_MAX_ATTEMPTS,
            search_ingest_notify_url=self.SEARCH_INGEST_NOTIFY_URL,
            posture=self.PRODUCTION_POSTURE.to_dict(),
        )

    def _provider_example_payloads(self) -> list[dict[str, Any]]:
        if self._cached_provider_examples is not None:
            return self._cached_provider_examples
        payloads: list[dict[str, Any]] = []
        for provider in example_provider_catalog():
            connector = provider.connector()
            payloads.append(
                {
                    "connector": connector.to_dict(),
                    "fetch_policy": self._fetch_policy_summary(dict(provider.fetch_config())),
                }
            )
        self._cached_provider_examples = payloads
        return payloads

    def _source_provisioning_reconciler(self) -> SourceProvisioningReconciler:
        return SourceProvisioningReconciler(
            manager=self.manager,
            connector_store=self.connector_store,
            schedule_store=self.schedule_config_store,
        )

    def _desired_state_digest(self, personas: list[dict[str, Any]]) -> str:
        body = json.dumps(
            personas,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return sha256(body).hexdigest()

    def _requirement_bindings(self, results: list[Any]) -> dict[str, str]:
        bindings: dict[str, str] = {}
        for result in results:
            for action in result.actions:
                if action.connector_id and action.status in {"satisfied", "mutated"}:
                    existing = bindings.get(action.idempotency_key)
                    if existing is not None and existing != action.connector_id:
                        raise SourceEvidenceError(
                            f"requirement binding conflict for {action.idempotency_key}: {existing} != {action.connector_id}"
                        )
                    bindings[action.idempotency_key] = action.connector_id
        return bindings

    def _skipped_requirements(self, results: list[Any]) -> list[dict[str, str]]:
        return [
            {
                "kind": "requirement",
                "id": action.idempotency_key,
                "reason": str(action.details.get("reason") or action.connector_action),
            }
            for result in results
            for action in result.actions
            if action.connector_action in UNDEFINED_BY_RELEASE_ACTIONS
        ]

    def _undefined_stored_records(self, reconciler: SourceProvisioningReconciler) -> list[dict[str, str]]:
        """Stored connector and schedule records this release cannot interpret (read-only)."""

        items: list[dict[str, str]] = []
        for config in sorted(self.connector_store.list_configs(), key=lambda item: item.connector.connector_id):
            reason = reconciler.undefined_reason(config)
            if reason is None:
                continue
            connector_id = config.connector.connector_id
            items.append({"kind": "connector_record", "id": connector_id, "reason": reason})
            if self.schedule_config_store.get_schedule(connector_id) is not None:
                items.append(
                    {"kind": "schedule_record", "id": connector_id, "reason": "connector-not-defined-by-this-release"}
                )
        return items

    @staticmethod
    def _dedupe_skipped(items: list[dict[str, str]]) -> list[dict[str, str]]:
        seen: set[tuple[str, str]] = set()
        unique: list[dict[str, str]] = []
        for item in items:
            key = (item["kind"], item["id"])
            if key not in seen:
                seen.add(key)
                unique.append(item)
        return unique

    def _uninterpreted_bindings(
        self, planned_bindings: Mapping[str, str], reconciler: SourceProvisioningReconciler
    ) -> dict[str, str]:
        """Previously accepted bindings whose connector record this release cannot interpret."""

        previous = self.requirement_snapshot_store.latest
        if previous is None:
            return {}
        carried: dict[str, str] = {}
        for requirement_id, connector_id in previous.bindings.items():
            if requirement_id in planned_bindings:
                continue
            config = self.connector_store.get_config(connector_id)
            if config is not None and reconciler.undefined_reason(config) is not None:
                carried[requirement_id] = connector_id
        return carried

    def _provisioning_summary(self, results: list[Any]) -> dict[str, int]:
        summary = {
            "persona_count": len(results),
            "total": 0,
            "satisfied": 0,
            "mutated": 0,
            "skipped": 0,
            "conflicts": 0,
            "unsupported": 0,
        }
        for result in results:
            for key, value in result.summary.items():
                summary[key] = int(summary.get(key, 0)) + int(value)
        return summary

    def _retire_removed_requirement_bindings(
        self,
        *,
        current_bindings: Mapping[str, str],
        reconciler: SourceProvisioningReconciler | None = None,
        skipped: list[dict[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        reconciler = reconciler or self._source_provisioning_reconciler()
        skipped = skipped if skipped is not None else []
        retained_connector_ids = set(current_bindings.values())
        removed_connector_ids = sorted(
            config.connector.connector_id
            for config in self.connector_store.list_configs()
            if (
                config.connector.connector_id not in retained_connector_ids
                and isinstance(config.connector.metadata.get(RECONCILIATION_METADATA_KEY), Mapping)
                and config.connector.metadata[RECONCILIATION_METADATA_KEY].get("managed_by")
                == "persona_source_provisioning_reconciler"
            )
        )
        actions: list[dict[str, Any]] = []
        for connector_id in removed_connector_ids:
            config = self.connector_store.get_config(connector_id)
            if config is None:
                actions.append({"connector_id": connector_id, "action": "already_absent"})
                continue
            marker = config.connector.metadata.get(RECONCILIATION_METADATA_KEY)
            owner = str(marker.get("managed_by") or "") if isinstance(marker, Mapping) else ""
            if owner != "persona_source_provisioning_reconciler":
                actions.append({"connector_id": connector_id, "action": "retained_operator_owned"})
                continue
            undefined = reconciler.undefined_reason(config)
            if undefined is not None:
                # Written by a newer release: this release cannot interpret it, so it must not
                # disable it, rewrite it or fail the tick over it. Stored bytes stay untouched.
                actions.append({"connector_id": connector_id, "action": "left_alone_not_defined_by_release"})
                continue
            schedule = self.schedule_config_store.get_schedule(connector_id)
            already_retired = (
                config.connector.status == ConnectorStatus.DISABLED
                and isinstance(marker, Mapping)
                and marker.get("retired_by_authoritative_snapshot") is True
                and (schedule is None or not schedule.enabled)
            )
            if already_retired:
                actions.append({"connector_id": connector_id, "action": "already_disabled_controller_owned"})
                continue
            connector_payload = config.connector.to_dict()
            connector_payload["status"] = ConnectorStatus.DISABLED.value
            metadata = dict(connector_payload.get("metadata") or {})
            reconciliation = dict(metadata.get(RECONCILIATION_METADATA_KEY) or {})
            reconciliation["retired_by_authoritative_snapshot"] = True
            metadata[RECONCILIATION_METADATA_KEY] = reconciliation
            connector_payload["metadata"] = metadata
            retired_connector = SourceConnector.from_dict(connector_payload)
            self.connector_store.upsert_config(retired_connector, config.fetch)
            self.manager.upsert_connector(retired_connector)
            if schedule is not None and schedule.enabled:
                self.schedule_config_store.upsert_schedule(
                    connector_id,
                    interval_seconds=schedule.interval_seconds,
                    enabled=False,
                )
            actions.append({"connector_id": connector_id, "action": "disabled_controller_owned"})
        return actions

    def _source_record_readback(self, record: SourceRecord | None) -> dict[str, Any] | None:
        if record is None:
            return None
        payload = record.to_dict()
        metadata = dict(record.metadata)
        if record.connector_id == AGORA_PLATFORM_SOURCE_CONNECTOR_ID:
            # Controller diagnostics are shared. Only expose the fields needed
            # to attest the source identity, timestamps and completed run.
            keys = ("provider", "dataset", "event_time", "available_time", "api_endpoint",
                    "access_scope", "license_scope", "schema_hash", "source_ingest_run_id", "tenant_id")
            return {
                **{key: payload[key] for key in ("source_id", "connector_id", "source_type", "content_ref",
                                                 "status", "trace_id", "created_at")},
                "provenance": {key: metadata[key] for key in keys if key in metadata},
            }
        provenance_keys = (
            "provider",
            "dataset",
            "source_dataset",
            "venue",
            "market",
            "symbol",
            "event_time",
            "available_time",
            "collector_capture_time",
            "api_endpoint",
            "access_scope",
            "license_scope",
            "schema_hash",
            "source_ingest_run_id",
            "calendar_evidence",
            "tenant_id",
        )
        return {
            "source_id": payload["source_id"],
            "connector_id": payload["connector_id"],
            "source_type": payload["source_type"],
            "title": payload["title"],
            "content_ref": payload["content_ref"],
            "status": payload["status"],
            "trace_id": payload["trace_id"],
            "created_at": payload["created_at"],
            "metadata": metadata,
            "provenance": {key: metadata[key] for key in provenance_keys if key in metadata},
        }

    def collector_market_record_from_partition(self, source_id: str, tenant_id: str) -> SourceRecord | None:
        """Resolve a snapshot's row lineage without storing per-row evidence.

        Only completed owner receipts authorize a partition read. Tenant and
        native Collector identity are checked on the row before returning it.
        """
        if not source_id.startswith("collector:"):
            return None
        native_source = source_id.split(":", 2)[1]
        day_match = re.search(r"\d{4}-\d{2}-\d{2}", source_id)
        owned_partitions = {
            str(Path(ref["uri"]).resolve())
            for summary in self.evidence_repository.list_source_records(tenant_id=tenant_id)
            if summary.metadata.get("collector_market_bundle")
            and (summary.metadata.get("collector") or {}).get("source_id") == native_source
            for ref in summary.metadata.get("normalized_partition_refs", ())
            if not day_match or ref.get("date") == day_match.group()
        }
        if not owned_partitions:
            return None
        seen: set[str] = set()
        for receipt in reversed(self.store.read_freshness_snapshot()["receipts"]):
            if receipt.status != "completed":
                continue
            for ref in receipt.storage_refs.get("normalized_refs", ()):
                if day_match and ref.get("date") != day_match.group():
                    continue
                uri = str(ref["uri"])
                path = Path(uri)
                parent_dir = path.parent.resolve()
                if uri in seen or str(parent_dir) not in owned_partitions:
                    continue
                seen.add(uri)
                if ref.get("storage_mode") == "keyed":
                    from .daily_bars_store import KEYED_DATASETS, KeyedDatasetStore

                    dataset = str(ref.get("dataset") or parent_dir.parent.name)
                    day = str(ref.get("date") or parent_dir.name.removeprefix("date="))
                    decl = KEYED_DATASETS.get(dataset)
                    if decl is None:
                        raise FileNotFoundError(f"Unknown keyed dataset for partition ref: {dataset}")
                    # parent_dir is <root>/keyed/<dataset>/date=<day>
                    store = KeyedDatasetStore(parent_dir.parents[2], decl)
                    manifest = store.read_manifest(day)
                    if manifest is None:
                        raise FileNotFoundError(f"Keyed partition manifest missing for {dataset} {day}")
                    part_paths = store.committed_part_paths(manifest)
                    if not part_paths:
                        raise FileNotFoundError(f"Keyed partition manifest has no files for {dataset} {day}")
                else:
                    part_paths = [path]
                for part_path in part_paths:
                    opener = gzip.open if part_path.suffix == ".gz" else Path.open
                    with opener(part_path, "rt", encoding="utf-8") as handle:
                        for line in handle:
                            row = json.loads(line)
                            metadata = row.get("metadata") or {}
                            if (row.get("source_id") != source_id or metadata.get("tenant_id") != tenant_id
                                    or (metadata.get("collector") or {}).get("source_id") != native_source):
                                continue
                            return SourceRecord.from_dict({
                                **row, "source_type": "market", "status": "normalized",
                                "content_ref": row.get("content_ref") or str(metadata.get("raw_uri") or uri),
                                "title": source_id.removeprefix(f"collector:{native_source}:").rsplit(":", 1)[0],
                                "trace_id": metadata.get("trace_id"), "created_at": metadata.get("ingest_time"),
                                "metadata": {**metadata, "source_ingest_run_id": receipt.ingest_run_id,
                                             "source_record_projection": "normalized_partition"},
                            })
        return None

    @staticmethod
    def _record_run_receipt_readback(
        record: SourceRecord | None, receipts: Sequence[IngestReceipt]
    ) -> dict[str, Any] | None:
        """Completed receipt of the very ingest run that produced ``record`` (None when unpaired)."""
        if record is None:
            return None
        meta = record.metadata or {}
        run_id = str(meta.get("source_ingest_run_id") or meta.get("ingest_run_id") or "")
        if not run_id:
            return None
        for receipt in reversed(tuple(receipts)):
            if receipt.status == "completed" and str(receipt.ingest_run_id) == run_id and receipt.finished_at:
                return {
                    "ingest_run_id": run_id,
                    "connector_id": receipt.connector_id,
                    "status": receipt.status,
                    "finished_at": receipt.finished_at,
                }
        return None

    def _pg_source_owner(self) -> Any | None:
        """The evidence repository when latest records must be chosen from its PostgreSQL table, else None."""
        from .pg_store import PostgresSourceEvidenceRepository

        repo = self.evidence_repository
        if (
            getattr(type(repo), "list_source_records", None) is PostgresSourceEvidenceRepository.list_source_records
            and "list_source_records" not in getattr(repo, "__dict__", {})
        ):
            return repo
        return None

    def _scan_latest_source_records(
        self, repo: Any, latest_run_by_connector: Mapping[str, str], active_symbols: Iterable[str]
    ) -> tuple[dict[str, SourceRecord], int]:
        """Winner per connector and the number of source records, reading only the rows that can win."""
        best: dict[str, tuple[tuple[Any, ...], str]] = {}
        rows, count = repo.latest_source_record_candidates(latest_run_by_connector, active_symbols)
        for record_id, source_id, connector_id, created_at, metadata in rows:
            # The stripped identity and the raw stored values ``SourceRecord.from_dict`` would hand the rank rule.
            candidate = SimpleNamespace(
                source_id=str(source_id or "").strip(),
                connector_id=str(connector_id or "").strip(),
                created_at=created_at,
                metadata=metadata,
            )
            cid = candidate.connector_id
            key = self._source_record_rank_key(candidate, latest_run_by_connector.get(cid, ""), active_symbols)
            if cid not in best or key > best[cid][0]:
                best[cid] = (key, record_id)
        records = repo.get_source_records_by_record_id([record_id for _, record_id in best.values()]) if best else {}
        return {cid: records[record_id] for cid, (_, record_id) in best.items()}, count

    @staticmethod
    def _source_record_rank_key(
        record: SourceRecord, target_run_id: str, active_symbols: Iterable[str]
    ) -> tuple[Any, ...]:
        cid = record.connector_id
        # Historical sweeps grow this population on every tick. Ranking only
        # reads scalar metadata; avoid allocating serialized record and
        # metadata mappings for every stored row in each readback.
        rec_meta = record.metadata or {}
        norm_row = rec_meta.get("normalized_row") if isinstance(rec_meta.get("normalized_row"), dict) else {}
        rec_run_id = str(rec_meta.get("source_ingest_run_id") or rec_meta.get("ingest_run_id") or "")
        is_accepted_run = 1 if (target_run_id and rec_run_id == target_run_id) else 0

        dataset = str(rec_meta.get("dataset") or norm_row.get("dataset") or "")
        is_price = 1 if dataset == "tw_price_daily" or dataset.endswith("_price_daily") else 0

        symbol = str(rec_meta.get("symbol") or norm_row.get("symbol") or "").strip().upper()
        is_active_symbol = 1 if (active_symbols and symbol in active_symbols) else 0

        rec_avail = str(
            rec_meta.get("available_time")
            or rec_meta.get("date")
            or norm_row.get("available_time")
            or norm_row.get("date")
            or ""
        )
        rec_created = (
            record.created_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            if isinstance(record.created_at, datetime) else str(record.created_at or "")
        )
        source_id = str(record.source_id or "")

        if cid in COLLECTOR_PRICE_HISTORY_SOURCE_IDS:
            # The collector backfills oldest-first after a same-day close is admitted, so the
            # latest completed run can be an older session; newest admitted session wins.
            # Rank by the validated trade date / event time, never available_time: the collector
            # sets available_time to fetched_at, so a later backfill fetch would otherwise displace
            # a newer close.
            rec_session = str(
                rec_meta.get("trade_date") or norm_row.get("trade_date") or str(rec_meta.get("event_time") or "")[:10]
            )[:10]
            rec_key = (is_price, rec_session, is_accepted_run, is_active_symbol, rec_avail, rec_created, source_id)
        else:
            rec_key = (is_accepted_run, is_price, is_active_symbol, rec_avail, rec_created, source_id)
        return rec_key

    def _latest_source_record_by_connector(
        self,
        receipts_by_connector: Mapping[str, Sequence[IngestReceipt]] | None = None,
        runs_by_connector: Mapping[str, Sequence[Any]] | None = None,
        *,
        connector_ids: Iterable[str] | None = None,
        _precomputed_latest_run_by_connector: Mapping[str, str] | None = None,
    ) -> dict[str, SourceRecord]:
        target_cids = frozenset(str(c) for c in connector_ids) if connector_ids is not None else None
        if target_cids is not None and not target_cids:
            return {}
        active_symbols = _active_contract_symbols()
        latest_run_by_connector: dict[str, str] = {}
        if _precomputed_latest_run_by_connector is not None:
            latest_run_by_connector = dict(_precomputed_latest_run_by_connector)
        elif receipts_by_connector is None:
            try:
                grouped = self._grouped_freshness_snapshot()
                latest_run_by_connector = dict(grouped["latest_completed_run_id_by_connector"])
            except Exception:
                latest_run_by_connector = {}
        else:
            try:
                grouped = self._grouped_freshness_snapshot()
                if receipts_by_connector is grouped.get("ordered_receipts_by_connector"):
                    latest_run_by_connector = dict(grouped["latest_completed_run_id_by_connector"])
            except Exception:
                pass
            if not latest_run_by_connector:
                for cid, recs in receipts_by_connector.items():
                    ordered = _ordered_run_receipts(recs, (runs_by_connector or {}).get(cid, ()))
                    latest_completed = next((r for r in reversed(ordered) if r.status == "completed"), None)
                    if latest_completed and latest_completed.ingest_run_id:
                        latest_run_by_connector[cid] = str(latest_completed.ingest_run_id)

        repo = self.evidence_repository
        pg_owner = self._pg_source_owner()
        if pg_owner is None:
            records = tuple(repo.list_source_records())
            population_key: Any = tuple(id(record) for record in records)
        else:
            # Read before the scan: a write that lands during it changes the next readback's revision.
            records = ()
            population_key = pg_owner.source_record_revision()
        full_cache_key = (
            id(repo),
            population_key,
            tuple(sorted(latest_run_by_connector.items())),
            frozenset(active_symbols),
        )
        with self._registry_cache_lock:
            if self._latest_record_cache_key == full_cache_key:
                cached_map = self._latest_record_cache_value
                if target_cids is None:
                    return dict(cached_map)
                return {cid: rec for cid, rec in cached_map.items() if cid in target_cids}

        if pg_owner is None:
            latest: dict[str, tuple[tuple[Any, ...], SourceRecord]] = {}
            for record in records:
                cid = record.connector_id
                rec_key = self._source_record_rank_key(record, latest_run_by_connector.get(cid, ""), active_symbols)
                if cid not in latest or rec_key > latest[cid][0]:
                    latest[cid] = (rec_key, record)
            result = {cid: item[1] for cid, item in latest.items()}
            scanned = len(records)
        else:
            result, scanned = self._scan_latest_source_records(pg_owner, latest_run_by_connector, active_symbols)
        with self._registry_cache_lock:
            self._latest_record_scan_count = scanned
            self._latest_record_cache_key = full_cache_key
            # In-memory keys are record ids: holding the records keeps those ids from being reused.
            self._latest_record_cache_records = records
            self._latest_record_cache_value = dict(result)
        if target_cids is None:
            return result
        return {cid: rec for cid, rec in result.items() if cid in target_cids}

    @staticmethod
    def _collector_has_consumed(
        config: ConfiguredConnector,
        *,
        watermark: Any,
        receipts: Sequence[IngestReceipt],
        fetch_state: Mapping[str, Any] | None,
    ) -> bool:
        """True once the connector has any cursor/watermark or completed ingest receipt."""
        if watermark is not None and str(getattr(watermark, "value", None) or "").strip():
            return True
        if any(getattr(receipt, "status", None) == "completed" for receipt in receipts):
            return True
        fetch = getattr(config, "fetch", None)
        if isinstance(fetch, Mapping):
            if str(fetch.get("next_watermark") or "").strip():
                return True
            request = fetch.get("request")
            if isinstance(request, Mapping) and (
                str(request.get("cursor") or "").strip()
                or str(request.get("watermark") or "").strip()
            ):
                return True
        if isinstance(fetch_state, Mapping):
            outcome = fetch_state.get("collector_outcome")
            if isinstance(outcome, Mapping) and str(outcome.get("next_cursor") or "").strip():
                return True
        return False

    def _collector_offerings(
        self,
        configs: Sequence[ConfiguredConnector],
        *,
        watermarks: Mapping[str, Any] | None = None,
        receipts_by_connector: Mapping[str, Sequence[IngestReceipt]] | None = None,
        fetch_states: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        from .connectors.collector_bundle import (
            COLLECTOR_BUNDLE_ADAPTER_TOKEN, CollectorBundleAdapter, HttpBundleTransport,
            collector_host, operation_deadline, source_offering,
        )
        documents: dict[str, Any] = {}
        offerings = {}
        reconciler = self._source_provisioning_reconciler()
        resolved_watermarks = watermarks
        resolved_receipts = receipts_by_connector
        resolved_fetch_states = fetch_states
        for config in configs:
            undefined = reconciler.undefined_reason(config)
            if undefined is not None:
                # A record a newer release wrote: not offered by this release, so the scheduler
                # skips it instead of failing the pull stage on an adapter it does not define.
                offerings[config.connector.connector_id] = {
                    "offered": False,
                    "reason": f"not-defined-by-this-release: {undefined}",
                }
                continue
            fetch = getattr(config, "fetch", None) or {}
            if fetch.get("mode") != "provider_owned_adapter" or fetch.get("adapter") != COLLECTOR_BUNDLE_ADAPTER_TOKEN:
                continue
            spec = fetch.get("adapter_config") or {}
            host = str(spec.get("host") or collector_host())
            if host not in documents:
                # One bounded status read per host for this snapshot, never per source.
                with operation_deadline(2.0):
                    try:
                        documents[host] = CollectorBundleAdapter(
                            connector_id=config.connector.connector_id, source_id=str(spec.get("source_id") or ""),
                            transport=HttpBundleTransport(host=host, timeout_seconds=2.0),
                        ).read_status()
                    except SourceEvidenceError:
                        documents[host] = None  # unavailable/malformed capability is never invented
            if resolved_watermarks is None or resolved_receipts is None:
                grouped = self._grouped_freshness_snapshot()
                if resolved_watermarks is None:
                    resolved_watermarks = grouped["watermarks"]
                if resolved_receipts is None:
                    resolved_receipts = grouped["ordered_receipts_by_connector"]
            if resolved_fetch_states is None:
                if hasattr(self.connector_store, "read_snapshot"):
                    _, resolved_fetch_states = self.connector_store.read_snapshot()
                else:
                    resolved_fetch_states = {}
            connector_id = config.connector.connector_id
            fetch_state = resolved_fetch_states.get(connector_id)
            if (
                fetch_state is None
                and fetch_states is None
                and not hasattr(self.connector_store, "read_snapshot")
                and hasattr(self.connector_store, "get_fetch_state")
            ):
                fetch_state = self.connector_store.get_fetch_state(connector_id)
            has_consumed = self._collector_has_consumed(
                config,
                watermark=resolved_watermarks.get(connector_id),
                receipts=resolved_receipts.get(connector_id, ()),
                fetch_state=fetch_state,
            )
            offerings[connector_id] = source_offering(
                documents[host],
                str(spec.get("source_id") or ""),
                has_consumed=has_consumed,
            )
        return offerings

    def _retained_industry_list_proof(
        self, connector_id: str, *, record: SourceRecord | None,
        runs: Sequence[Any], receipts: Sequence[IngestReceipt],
    ) -> dict[str, Any] | None:
        """Bounded proof that an unchanged official industry list is backed by ``record``'s run.

        None unless the connector is one of the two official industry connectors and its latest
        receipt says the venue was unchanged. Reads the venue's newest stored list only.
        """
        if record is None or not receipts or not is_company_profile_connector(connector_id):
            return None
        latest = receipts[-1]
        summary = latest.storage_refs.get("summary") or {}
        unchanged = summary.get("unchanged_company_profile_venues")
        if not unchanged:
            return None
        venue = str(TW_CHIP_REFRESH_PROFILES[connector_id]["venues"][0]).upper()
        from .pipeline import _parse_utc_datetime

        unreadable: list[Path] = []
        stored = next(_industry_venue_files(
            self.market_data_storage_writer.root, venue, unreadable=unreadable), None)
        if stored is None or unreadable:
            return None
        retained_run_id, codes = stored[0].stem, stored[1]
        record_code = _industry_codes([_industry_row(record)])
        run = next((r for r in runs if r.ingest_run_id == retained_run_id), None)
        receipt = next((r for r in reversed(receipts) if r.ingest_run_id == retained_run_id), None)
        attested = run is not None and getattr(run.status, "value", run.status) == "completed"
        if attested and receipt is not None:
            attested = receipt.status == "completed"
        elif attested:
            # A missing receipt is accepted only once receipt retention could have dropped it.
            retention_days = int(getattr(self.store, "retention_days", 0) or 0)
            finished = _parse_utc_datetime(run.to_dict().get("finished_at"))
            attested = bool(retention_days and finished
                            and datetime.now(timezone.utc) - finished > timedelta(days=retention_days))
        return {
            "ingest_run_id": latest.ingest_run_id,
            "unchanged_venues": [str(v).upper() for v in unchanged][:2],
            "retained_run_id": retained_run_id,
            "retained_company_count": len(codes),
            "retained_record_listed": bool(record_code) and record_code.items() <= codes.items(),
            "retained_run_attested": attested,
        }

    def _controller_connector_readbacks(self) -> list[dict[str, Any]]:
        configs, fetch_states = self.connector_store.read_snapshot()
        schedules = {
            schedule.connector_id: schedule
            for schedule in self.schedule_config_store.list_schedules()
        }
        grouped = self._grouped_freshness_snapshot()
        runs_by_connector = grouped["runs_by_connector"]
        receipts_by_connector = grouped["ordered_receipts_by_connector"]
        latest_run_by_connector = grouped["latest_run_by_connector"]
        watermarks = grouped["watermarks"]
        offerings = self._collector_offerings(
            configs,
            watermarks=watermarks,
            receipts_by_connector=receipts_by_connector,
            fetch_states=fetch_states,
        )
        observed_at = datetime.now(timezone.utc)
        latest_by_connector = self._latest_source_record_by_connector(
            receipts_by_connector=receipts_by_connector,
            runs_by_connector=runs_by_connector,
            _precomputed_latest_run_by_connector=grouped["latest_completed_run_id_by_connector"],
        )
        readbacks: list[dict[str, Any]] = []
        failure_snapshot = self._failure_repeat_snapshot()
        for config in sorted(configs, key=lambda item: item.connector.connector_id):
            connector = config.connector
            connector_id = connector.connector_id
            schedule = schedules.get(connector_id)
            freshness = self._connector_freshness_summary_from_snapshot(
                connector_id,
                connector_metadata=connector.metadata,
                schedule=schedule,
                watermark=watermarks.get(connector_id),
                runs=runs_by_connector.get(connector_id, ()),
                receipts=receipts_by_connector.get(connector_id, ()),
                now=observed_at,
                latest_record=latest_by_connector.get(connector_id),
                _preordered_receipts=True,
                _precomputed_latest_run=latest_run_by_connector.get(connector_id),
                failure_retry_at=self._connector_failure_retry_at(
                    connector_id, snapshot=failure_snapshot, watermark=watermarks.get(connector_id)),
            )
            health = self.source_health_store.get(connector_id)
            health_payload = health.to_dict() if health is not None else None
            if health_payload is not None:
                health_payload["staleness_seconds"] = freshness.get("staleness_seconds")
            reconciliation = connector.metadata.get(RECONCILIATION_METADATA_KEY)
            if not isinstance(reconciliation, Mapping):
                reconciliation = {}
            desired_state = reconciliation.get("desired_state")
            retained_proof = self._retained_industry_list_proof(
                connector_id,
                record=latest_by_connector.get(connector_id),
                runs=runs_by_connector.get(connector_id, ()),
                receipts=receipts_by_connector.get(connector_id, ()),
            )
            readbacks.append(
                {
                    "connector_id": connector_id,
                    "configured": True,
                    "connector": connector.to_dict(),
                    "desired_state": dict(desired_state) if isinstance(desired_state, Mapping) else {},
                    "desired_state_sha256": reconciliation.get("desired_state_sha256"),
                    "schedule": schedule.to_dict() if schedule is not None else None,
                    "fetch_state": fetch_states[connector_id],
                    "freshness": freshness,
                    "latest_source_record": self._source_record_readback(latest_by_connector.get(connector_id)),
                    "latest_source_record_receipt": self._record_run_receipt_readback(
                        latest_by_connector.get(connector_id), receipts_by_connector.get(connector_id, ())
                    ),
                    "source_health": health_payload,
                    **({"retained_list_proof": retained_proof} if retained_proof else {}),
                    **({"collector_offering": offerings[connector_id]} if connector_id in offerings else {}),
                }
            )
        return readbacks

    def _dlq_readback_summary(self) -> dict[str, Any]:
        dlq_entries = self.dead_letter_queue.entries()
        cache_key = tuple((id(e), e.status, e.replay_attempts) for e in dlq_entries)
        with self._registry_cache_lock:
            if self._cached_dlq_summary_key == cache_key and self._cached_dlq_summary_value is not None:
                return self._cached_dlq_summary_value
        dlq_status_counts = {status.value: 0 for status in DeadLetterStatus}
        dlq_status_counts_by_connector: dict[str, dict[str, int]] = {}
        dlq_oldest_unresolved_by_connector: dict[str, datetime] = {}
        for entry in dlq_entries:
            status_val = entry.status.value
            dlq_status_counts[status_val] += 1
            connector_id = entry.event.payload.get("connector_id")
            if not isinstance(connector_id, str) or not connector_id.strip():
                connector_id = ""
            counts = dlq_status_counts_by_connector.setdefault(
                connector_id, {status.value: 0 for status in DeadLetterStatus}
            )
            counts[status_val] += 1
            if entry.status in _UNRESOLVED_DLQ_STATUSES:
                rejected_at = entry.rejected_at
                oldest = dlq_oldest_unresolved_by_connector.get(connector_id)
                if oldest is None or rejected_at < oldest:
                    dlq_oldest_unresolved_by_connector[connector_id] = rejected_at
        unresolved_dlq_count = sum(
            dlq_status_counts[status.value]
            for status in (
                DeadLetterStatus.PENDING,
                DeadLetterStatus.REPLAY_FAILED,
                DeadLetterStatus.SCHEMA_REJECTED,
            )
        )
        summary = {
            "dlq_count": len(dlq_entries),
            "pending_dlq_count": dlq_status_counts[DeadLetterStatus.PENDING.value],
            "unresolved_dlq_count": unresolved_dlq_count,
            "dlq_status_counts": dlq_status_counts,
            "dlq_status_counts_by_connector": dict(sorted(dlq_status_counts_by_connector.items())),
            "dlq_oldest_unresolved_at_by_connector": {
                connector_id: rejected_at.isoformat().replace("+00:00", "Z")
                for connector_id, rejected_at in sorted(dlq_oldest_unresolved_by_connector.items())
            },
        }
        with self._registry_cache_lock:
            self._cached_dlq_summary_key = cache_key
            self._cached_dlq_summary_value = summary
        return summary

    def _controller_readback_payload(self) -> dict[str, Any]:
        if not getattr(self, "controller_readback_ready", True):
            self._warm_controller_readback()
        connector_readbacks = self._controller_connector_readbacks()
        frontier = self.store.list_frontier()
        frontier_backlog, frontier_backlog_by_connector = _frontier_backlog_readback(frontier)
        staleness_values = [
            int(item["freshness"]["staleness_seconds"])
            for item in connector_readbacks
            if item.get("freshness", {}).get("staleness_seconds") is not None
        ]
        controller_state = read_controller_state(self.CONTROLLER_STATE_PATH)
        requirement_snapshot = self.requirement_snapshot_store.latest
        dlq_summary = self._dlq_readback_summary()
        if self._pg_source_owner() is None:
            source_record_count = len(self.evidence_repository.list_source_records())
        else:
            # Counted by the latest-record scan that the connector readbacks above just validated.
            source_record_count = self._latest_record_scan_count
        return {
            "schema_version": "source_ingest_controller_readback.v1",
            "captured_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "controller_state": controller_state,
            "skipped_count": int(((controller_state or {}).get("reconcile") or {}).get("skipped_count") or 0),
            "skipped_ids": list(((controller_state or {}).get("reconcile") or {}).get("skipped_ids") or [])[:50],
            "controller_state_path": str(self.CONTROLLER_STATE_PATH),
            "requirement_snapshot": requirement_snapshot.to_dict() if requirement_snapshot is not None else None,
            "connector_count": len(connector_readbacks),
            "source_record_count": source_record_count,
            **dlq_summary,
            "frontier_backlog": frontier_backlog,
            "frontier_backlog_by_connector": dict(sorted(frontier_backlog_by_connector.items())),
            "max_lag_seconds": max(staleness_values, default=0),
            "connectors": connector_readbacks,
        }

    def _persona_source_provisioning_payload(self, request: PersonaSourceProvisioningRequest) -> dict[str, Any]:
        if request.authoritative_snapshot:
            if request.personas is None or request.persona is not None:
                raise SourceEvidenceError(
                    "authoritative source reconciliation requires an explicit canonical personas array"
                )
            if not str(request.desired_state_sha256 or "").strip():
                raise SourceEvidenceError(
                    "authoritative source reconciliation requires desired_state_sha256 from the desired-state authority"
                )
        personas = list(request.personas or [])
        if request.persona is not None:
            personas.insert(0, request.persona)
        if not request.authoritative_snapshot and any(
            str(p.get("persona_id") or "").strip() == AGORA_PLATFORM_HOLDER_ID for p in personas
        ):
            raise SourceEvidenceError("Agora requires an authoritative snapshot")
        if not personas and not request.authoritative_snapshot:
            raise SourceEvidenceError("persona or personas is required")
        desired_state_sha256 = self._desired_state_digest(personas)
        if request.desired_state_sha256 and request.desired_state_sha256 != desired_state_sha256:
            raise SourceEvidenceError("desired_state_sha256 does not match canonical persona snapshot")
        pre_readback = self._controller_readback_payload()
        reconciler = self._source_provisioning_reconciler()
        retirement_actions: list[dict[str, Any]] = []
        skipped_items: list[dict[str, str]] = []
        accepted_snapshot = None
        if request.authoritative_snapshot and not request.dry_run:
            planned_results = list(reconciler.reconcile_personas(personas, dry_run=True))
            planned_summary = self._provisioning_summary(planned_results)
            planned_bindings = self._requirement_bindings(planned_results)
            if planned_summary["conflicts"] or planned_summary["unsupported"]:
                results = planned_results
                summary = planned_summary
                bindings = planned_bindings
            else:
                uninterpreted = self._uninterpreted_bindings(planned_bindings, reconciler)
                for requirement_id, connector_id in sorted(uninterpreted.items()):
                    skipped_items.append(
                        {
                            "kind": "binding",
                            "id": requirement_id,
                            "reason": f"binding-kept-uninterpreted: connector {connector_id} is not defined by this release",
                        }
                    )
                accepted_snapshot = self.requirement_snapshot_store.append(
                    desired_state_sha256=desired_state_sha256,
                    # Bindings this release cannot interpret are carried forward, never dropped.
                    bindings={**planned_bindings, **uninterpreted},
                    persona_count=len(personas),
                    authority=str(request.source_authority or "api://persona-source-provisioning"),
                    authoritative=True,
                )
                results = list(reconciler.reconcile_personas(personas, dry_run=False))
                summary = self._provisioning_summary(results)
                bindings = self._requirement_bindings(results)
                if summary["conflicts"] or summary["unsupported"] or bindings != planned_bindings:
                    raise SourceEvidenceError(
                        "actual source convergence contradicted the admitted authoritative requirement snapshot"
                    )
                retirement_actions = self._retire_removed_requirement_bindings(
                    current_bindings={**bindings, **uninterpreted},
                    reconciler=reconciler,
                    skipped=skipped_items,
                )
        else:
            results = list(reconciler.reconcile_personas(personas, dry_run=request.dry_run))
            summary = self._provisioning_summary(results)
            bindings = self._requirement_bindings(results)
        skipped_items = self._dedupe_skipped(
            [*self._skipped_requirements(results), *skipped_items, *self._undefined_stored_records(reconciler)]
        )
        post_readback = self._controller_readback_payload()
        if not request.dry_run and not summary["conflicts"] and not summary["unsupported"]:
            self._reconcile_unoffered_collector_observations(post_readback)
        return {
            "schema_version": "persona_source_provisioning_response.v1",
            "controller": "persona_source_provisioning_reconciler",
            "dry_run": request.dry_run,
            "authoritative_snapshot": request.authoritative_snapshot,
            "desired_state_sha256": desired_state_sha256,
            "source_authority": request.source_authority,
            "summary": summary,
            "results": [result.to_dict() for result in results],
            "bindings": bindings,
            "retirement_actions": retirement_actions,
            "skipped": skipped_items,
            "skipped_count": len(skipped_items),
            "accepted_requirement_snapshot": accepted_snapshot.to_dict() if accepted_snapshot is not None else None,
            "pre_readback": pre_readback,
            "post_readback": post_readback,
        }

    def _connector_for_job(self, request: TriggerIngestJobRequest) -> SourceConnector:
        proposed_id = request.connector.connector_id.strip() if request.connector is not None else None
        if proposed_id == AGORA_PLATFORM_SOURCE_CONNECTOR_ID or (
            (request.connector_id or "").strip() == AGORA_PLATFORM_SOURCE_CONNECTOR_ID and request.records
        ):
            raise SourceEvidenceError("Agora connector and records are deployment-only")
        if request.connector is not None:
            connector = self._register_or_validate_connector(request.connector.to_domain())
            if request.connector_id and request.connector_id != connector.connector_id:
                raise SourceEvidenceError("connector_id must match connector.connector_id")
            if request.fetch is not None:
                self._assert_fetch_within_limit(request.fetch)
                self.connector_store.upsert_config(connector, request.fetch.to_config())
            return connector

        connector_id = str(request.connector_id or "").strip()
        if not connector_id:
            raise SourceEvidenceError("connector or connector_id is required")
        config = self.connector_store.get_config(connector_id)
        if config is None:
            raise SourceEvidenceError(f"Connector fetch is not configured: {connector_id}")
        return self._register_or_validate_connector(config.connector)

    def _assert_connector_lifecycle_allows_run(self, connector: SourceConnector) -> None:
        if connector.status == ConnectorStatus.DISABLED:
            raise SourceEvidenceError(f"Connector lifecycle status disabled rejects ingest runs: {connector.connector_id}")
        if connector.connector_id == AGORA_PLATFORM_SOURCE_CONNECTOR_ID:
            state = read_controller_state(self.CONTROLLER_STATE_PATH) or {}
            tenant = connector.metadata.get("tenant_id")
            if not self._is_controller_owned(connector) or not tenant or tenant != state.get("tenant_id"):
                raise SourceEvidenceError("Agora controller ownership or tenant mismatch")

    def _append_audit_actions(self, actions: tuple[Any, ...]) -> None:
        if not actions:
            return
        payloads = [action.to_dict() for action in actions]
        with self.audit_store_lock:
            self.AUDIT_STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
            file_preexisted = self.AUDIT_STORE_PATH.exists()
            wrote = False
            with self.AUDIT_STORE_PATH.open("a+", encoding="utf-8") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    handle.seek(0)
                    existing_ids = {
                        str(payload.get("action_id"))
                        for line in handle
                        if line.strip()
                        for payload in (json.loads(line),)
                        if isinstance(payload, Mapping) and payload.get("action_id")
                    }
                    handle.seek(0, os.SEEK_END)
                    for payload in payloads:
                        action_id = str(payload.get("action_id") or "").strip()
                        if action_id in existing_ids:
                            continue
                        handle.write(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n")
                        existing_ids.add(action_id)
                        wrote = True
                    if wrote:
                        handle.flush()
                        os.fsync(handle.fileno())
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            if wrote and not file_preexisted:
                directory_fd = os.open(self.AUDIT_STORE_PATH.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)

    def _load_audit_actions(self) -> list[dict[str, Any]]:
        with self.audit_store_lock:
            if not self.AUDIT_STORE_PATH.exists():
                return []
            actions: list[dict[str, Any]] = []
            with self.AUDIT_STORE_PATH.open("r", encoding="utf-8") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
                try:
                    for line in handle:
                        if line.strip():
                            actions.append(json.loads(line))
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return actions

    def _record_connector_lifecycle_audit(
        self,
        *,
        connector_id: str,
        previous_status: str,
        next_status: str,
        reason: str,
        actor_id: str,
        trace_id: str | None,
    ) -> dict[str, Any]:
        actor = ActorRef(ActorType.SERVICE, actor_id or "source-ingest-operator", roles=("source_ingest_operator",))
        trace = TraceContext(
            trace_id=trace_id or f"trace-source-ingest-lifecycle-{connector_id}",
            correlation_id=trace_id or f"trace-source-ingest-lifecycle-{connector_id}",
            environment=self.scheduler.environment,
            actor_ref=actor,
        )
        payload = {
            "connector_id": connector_id,
            "previous_status": previous_status,
            "next_status": next_status,
            "reason": reason,
        }
        action = AuditAction.record(
            actor_ref=actor,
            action_type="source_ingestion.connector_lifecycle.updated",
            target_ref=f"source_connector:{connector_id}",
            environment=self.scheduler.environment,
            reason=reason,
            trace=trace,
            payload=payload,
            before_state_ref=f"source_connector:{connector_id}:status:{previous_status}",
            after_state_ref=f"source_connector:{connector_id}:status:{next_status}",
            metadata={"connector_id": connector_id, "previous_status": previous_status, "next_status": next_status},
        )
        self._append_audit_actions((action,))
        return action.to_dict()

    def _set_connector_lifecycle(self, connector_id: str, request: SetConnectorLifecycleRequest) -> dict[str, Any]:
        config = self.connector_store.get_config(connector_id)
        if config is None:
            raise HTTPException(status_code=404, detail="connector config not found")
        reason = str(request.reason or "").strip()
        if not reason:
            raise SourceEvidenceError("lifecycle reason is required")
        previous = config.connector
        previous_status = previous.status.value
        next_status = request.status.value
        payload = previous.to_dict()
        payload["status"] = next_status
        metadata = dict(payload.get("metadata") or {})
        metadata["lifecycle"] = {
            "status": next_status,
            "previous_status": previous_status,
            "reason": reason,
            "actor_id": request.actor_id,
            "updated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        }
        payload["metadata"] = metadata
        updated_connector = validate_external_source_connector(SourceConnector.from_dict(payload))
        self.manager.upsert_connector(updated_connector)
        stored = self.connector_store.upsert_config(updated_connector, config.fetch)
        audit = self._record_connector_lifecycle_audit(
            connector_id=connector_id,
            previous_status=previous_status,
            next_status=next_status,
            reason=reason,
            actor_id=request.actor_id,
            trace_id=request.trace_id,
        )
        return {
            "connector": stored.connector.to_dict(),
            "fetch": dict(stored.fetch),
            "state": self.connector_store.get_fetch_state(connector_id),
            "lifecycle": metadata["lifecycle"],
            "audit_action": audit,
        }

    def _proposal_to_response(self, proposal: SourceChangeProposal) -> dict[str, Any]:
        return proposal.to_dict()

    def run_scheduled_connectors(
        self,
        request: RunScheduledRequest | None = None,
        authorization: str | None = None,
    ) -> dict[str, Any]:
        with self.source_execution_lock:
            if any(self._is_controller_owned(config.connector) for config in self.connector_store.list_configs()):
                self._require_controller_authorization(
                    authorization,
                    operation="controller-owned scheduled source execution",
                )
            return self.pipeline.run_scheduled_connectors(request)

    def reconcile_persona_source_provisioning(
        self,
        request: PersonaSourceProvisioningRequest,
        authorization: str | None = None,
    ) -> dict[str, Any]:
        if not request.dry_run:
            self._require_controller_authorization(
                authorization,
                operation="source reconciliation mutation",
            )
            with exclusive_file_lock(
                self.RECONCILE_TRANSACTION_LOCK_PATH,
                self.authoritative_reconcile_lock,
            ):
                self.requirement_snapshot_store.reload()
                self.connector_store.reload()
                self.schedule_config_store.reload()
                return self._persona_source_provisioning_payload(request)
        return self._persona_source_provisioning_payload(request)


def create_runtime(data_dir: Path | None = None) -> SourceIngestionRuntime:
    return SourceIngestionRuntime(data_dir=data_dir)
