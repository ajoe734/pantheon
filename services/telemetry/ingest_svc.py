"""
Telemetry Ingest Service — shock absorption layer.

TEL-002: This is the main service that ties together:
- DurableBuffer (Layer C)
- AsyncBatchWriter (Layer D)
- BackpressureController
- DeadLetterQueue

Per TELEMETRY_INGEST_AND_STORAGE_ARCHITECTURE.md §2.2, this service is the
formal path between event producers and canonical Postgres — LEAN runtime
must NEVER directly write to Postgres telemetry tables.

The ingest service provides:
1. Event intake with schema validation (TEL-001 evidence contract E-1 through E-6)
2. RuntimeBinding truth validation (binding_id resolved against authoritative store)
3. Durable buffering (bounded, with overflow protection)
4. Async batch writing (micro-batching, retry, partition routing)
5. Backpressure management (adaptive concurrency, delay non-critical events)
6. Dead-letter handling (diagnostic tags, JSONL spill, startup loading,
   and replay support)
7. Idempotent deduplication by event_id (service layer + transactional conflict
   detection at the canonical write layer)

Replay policy
-------------
replay_dlq() only re-enqueues events whose DLQ tag indicates a *write failure*
(TAG_WRITER_ERROR, TAG_RETRY_EXHAUSTED).  Events rejected for schema or
evidence violations are never re-enqueued without operator intervention,
because replaying a binding-invalid event into the canonical write path would
break AC-1 (canonical stage/binding-reference guarantee).

All replay goes through the full ingest() path (re-validates schema + evidence).

Production wiring
-----------------
Replace the default memory-only sink with build_postgres_write_fn():

    write_fn = build_postgres_write_fn(dsn=os.environ["TELEMETRY_DB_DSN"])
    svc = TelemetryIngestService(write_fn=write_fn, ...)

The Postgres write function distinguishes an exact retry from a conflicting
reuse of an event_id in the same transaction.  Newly committed rows emit one
transaction-scoped pg_notify wake-up; PostgreSQL delivers that notification
only after the rows are commit-visible.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Coroutine, Mapping, Optional, Protocol, runtime_checkable

try:  # POSIX advisory locking makes the admission ledger replica-safe.
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

from .buffer import DurableBuffer, PutResult, create_buffer
from .batch_writer import AsyncBatchWriter, WriteResult
from .backpressure import BackpressureController, CRITICAL_EVENT_TYPES
from .dead_letter import (
    DeadLetterEntry,
    DeadLetterQueue,
    TAG_SCHEMA_VIOLATION,
    TAG_BINDING_MISMATCH,
    TAG_TEMPORAL_VIOLATION,
    TAG_BUFFER_OVERFLOW,
    TAG_WRITER_ERROR,
    TAG_RETRY_EXHAUSTED,
)
from .runtime_summary import RuntimeSummaryProjectionStore
from .trade_episode_projection import TradeEpisodeProjectionStore

TRADE_JOURNAL_EVENT_TYPES = frozenset({
    "trade_episode.opened",
    "trade_episode.updated",
    "trade_episode.closed",
    "trade_episode.unresolved",
    "trade_reflection.requested",
    "trade_reflection.completed",
    "trade_reflection.failed",
    "trade_lesson.proposed",
    "trade_lesson.reviewed",
    "trade_lesson.merged",
    "trade_lesson.quarantined",
})

PAPER_FUTURES_LIFECYCLE_EVENT_TYPES = frozenset({
    "paper_futures_settled",
    "paper_margin_call",
    "paper_forced_liquidation",
})

import jsonschema

log = logging.getLogger(__name__)

TELEMETRY_COMMIT_NOTIFY_CHANNEL = "pantheon_lifecycle_events"

# --- Non-trading infrastructure health contract -----------------------------
# OPS-L12-BFF-INFRA-TELEMETRY-AUTHORITY-001. Infrastructure health is admitted
# through its own authoritative schema and its own strict-auth route. It never
# carries, requires, or invents RuntimeBinding evidence, and it never enters the
# trading ingest path, so trading binding and lineage validation are unaffected.
INFRASTRUCTURE_HEALTH_EVENT_TYPE = "infrastructure_health"
INFRASTRUCTURE_HEALTH_SCHEMA_VERSION = "pantheon.infrastructure-health/1"
INFRASTRUCTURE_HEALTH_SCHEMA_DEFINITION = "InfrastructureHealthEvent"
INFRASTRUCTURE_HEALTH_LEDGER_FILENAME = "infrastructure_health_admissions.jsonl"

# RuntimeBinding evidence fields. An infrastructure producer presenting any of
# these — at any depth, including inside metadata — is rejected outright rather
# than being allowed to look like an attributable trading event.
RUNTIME_BINDING_EVIDENCE_FIELDS = frozenset({
    "binding_id",
    "runtime_id",
    "capital_pool_id",
    "artifact_id",
    "artifact_version",
    "deployment_stage",
    "execution_mode",
    "plan_id",
    "persona_capital_binding_id",
    "rollback_parent",
    "rollback_action_type",
})

TRADE_JOURNEY_FIXTURE_EVENT_TYPE = "trade_journey_fixture"
TRADE_JOURNEY_FIXTURE_SCHEMA_VERSION = "pantheon.trade-journey-fixture.v1"
TRADE_JOURNEY_FIXTURE_SOURCE = "tj_e2e_012_hosted_seed_v3"
TRADE_JOURNEY_FIXTURE_TENANT = "tenant-dev"


class ConflictingTelemetryEventError(ValueError):
    """An event_id was reused for content other than the immutable original."""


class ReplayResult(int):
    """Integer count of genuinely enqueued replay events, with breakdown attributes.

    Subclasses ``int`` so existing callers that compare or serialize the return
    value of ``replay_dlq()`` as an integer count continue to work unchanged,
    while callers inspecting ``.replayed``, ``.suppressed``, ``.refused``, or
    ``.to_dict()`` get the separated replay accounting.
    """

    def __new__(
        cls,
        replayed: int,
        *,
        suppressed: int = 0,
        refused: int = 0,
    ) -> "ReplayResult":
        obj = int.__new__(cls, int(replayed))
        obj.replayed = int(replayed)
        obj.enqueued = int(replayed)
        obj.suppressed = int(suppressed)
        obj.refused = int(refused)
        return obj

    def to_dict(self) -> dict[str, int]:
        return {
            "replayed": self.replayed,
            "suppressed": self.suppressed,
            "refused": self.refused,
        }


# ---------------------------------------------------------------------------
# Canonical Postgres value normalization
# ---------------------------------------------------------------------------

def _coerce_postgres_created_at(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value or "").strip()
        if not text:
            raise ValueError("telemetry event missing created_at")
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"invalid telemetry created_at: {value!r}") from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)

# ---------------------------------------------------------------------------
# Replay policy constants
# ---------------------------------------------------------------------------

# Tags that indicate a transient *write failure* — safe to replay after recovery
_WRITE_FAILURE_TAGS = (TAG_WRITER_ERROR, TAG_RETRY_EXHAUSTED)

# Tags that indicate a *validation failure* — must NOT be replayed without
# operator intervention and re-validation
_VALIDATION_FAILURE_TAGS = frozenset({
    TAG_SCHEMA_VIOLATION,
    TAG_BINDING_MISMATCH,
    TAG_TEMPORAL_VIOLATION,
})

# ---------------------------------------------------------------------------
# Durable infrastructure health admission ledger
# ---------------------------------------------------------------------------


def infrastructure_health_fingerprint(event: Mapping[str, Any]) -> str:
    """Return the content fingerprint used to detect event_id reuse."""

    payload = json.dumps(
        dict(event),
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
        default=str,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


@dataclass(frozen=True)
class InfrastructureHealthReservation:
    """Result of one attempt to reserve a stable infrastructure event ID."""

    outcome: str
    token: Optional[str] = None
    detail: Optional[str] = None


class RetainedDeadLetterQueue(DeadLetterQueue):
    """Dead-letter queue whose spill file is capped by age.

    Entries carrying any of ``replayable_tags`` are what startup replay may
    still retry, so they are never aged out; everything else is dropped once it
    is older than ``retention_seconds``. The cap is applied at load time by a
    streamed, atomic rewrite, so startup reads only the retained spill.
    """

    DEFAULT_RETENTION_SECONDS = 7 * 24 * 3600.0

    def __init__(
        self,
        *args: Any,
        retention_seconds: float = DEFAULT_RETENTION_SECONDS,
        replayable_tags: tuple[str, ...] = _WRITE_FAILURE_TAGS,
        compact_interval_seconds: float | None = None,
        clock: Callable[[], datetime] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._retention_seconds = max(1.0, float(retention_seconds))
        self._replayable_tags = frozenset(replayable_tags)
        # Injectable so elapsed-time behaviour is testable deterministically.
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        if compact_interval_seconds is None:
            compact_interval_seconds = min(3600.0, self._retention_seconds)
        self._compact_interval_seconds = max(1.0, float(compact_interval_seconds))
        self._last_compact_at = self._clock()
        # Re-entrant: reject() compacts while still holding the append lock.
        self._spill_lock = threading.RLock()
        self._spill_expired_dropped = 0

    def reject(self, *args: Any, **kwargs: Any) -> bool:
        # Serialise spill appends with compaction so a rewrite cannot lose them.
        with self._spill_lock:
            persisted = super().reject(*args, **kwargs)
            # Apply retention during normal operation, not only at load, so a
            # long-running service keeps the spill bounded. The append above is
            # already fsynced; compaction never drops replayable entries.
            elapsed = (self._clock() - self._last_compact_at).total_seconds()
            if elapsed >= self._compact_interval_seconds:
                self.compact_spill()
            return persisted

    def _spill_line_expired(self, line: str, cutoff: datetime) -> bool:
        """Whether a spill line is past retention and not replayable."""
        try:
            data = json.loads(line)
        except ValueError:
            return True
        if not isinstance(data, dict):
            return True
        tags = data.get("tags")
        if isinstance(tags, list) and self._replayable_tags.intersection(tags):
            return False
        try:
            rejected = datetime.fromisoformat(str(data.get("rejected_at", "")).replace("Z", "+00:00"))
        except ValueError:
            return True
        if rejected.tzinfo is None:
            rejected = rejected.replace(tzinfo=timezone.utc)
        return rejected < cutoff

    def compact_spill(self) -> int:
        """Drop spill entries past retention, keeping every replayable one.

        Streams the file (it may be far larger than memory) into a temp file and
        replaces the spill atomically. Returns the number of entries dropped.
        """
        if not self._spill_path or not self._spill_path.exists():
            return 0
        now = self._clock()
        cutoff = now - timedelta(seconds=self._retention_seconds)
        tmp_path = self._spill_path.with_name(self._spill_path.name + ".compact.tmp")
        dropped = 0
        kept = 0
        with self._spill_lock:
            self._last_compact_at = now
            try:
                with open(self._spill_path, "r") as src, open(tmp_path, "w") as dst:
                    for raw in src:
                        line = raw.strip()
                        if not line:
                            continue
                        if self._spill_line_expired(line, cutoff):
                            dropped += 1
                            continue
                        dst.write(line + "\n")
                        kept += 1
                    dst.flush()
                    os.fsync(dst.fileno())
                if dropped:
                    os.replace(tmp_path, self._spill_path)
            except Exception as e:
                log.error(f"DeadLetterQueue.compact_spill failed: {e}")
                return 0
            finally:
                if tmp_path.exists():
                    tmp_path.unlink()
        self._spill_expired_dropped += dropped
        if dropped:
            log.info(
                "DeadLetterQueue spill retention dropped %s expired entries, kept %s",
                dropped,
                kept,
            )
        return dropped

    def load_from_spill(self) -> int:
        self.compact_spill()
        return super().load_from_spill()

    def stats(self) -> dict[str, Any]:
        stats = super().stats()
        stats["retention_seconds"] = self._retention_seconds
        stats["spill_expired_dropped"] = self._spill_expired_dropped
        return stats


class InfrastructureHealthAdmissionLedger:
    """Durable, replica-safe two-phase admission log keyed by stable event ID.

    The in-process dedup set of :class:`TelemetryIngestService` is lost on
    restart and is not shared between replicas, so it cannot by itself make
    admission idempotent for a producer that retries across a redeploy or that
    runs two probe replicas. This ledger is an append-only JSONL file in the
    shared telemetry storage directory, guarded by a POSIX advisory lock so
    concurrent replicas serialise on the same event_id.

    Admission is deliberately **two-phase**, because a single-phase
    "record then enqueue" log has a loss window: a second caller arriving
    between the record and the durable enqueue would be answered as a
    successful duplicate even though nothing had been persisted yet, and a crash
    in that window would leave an event_id that was permanently marked admitted
    and permanently never enqueued.

    Record states:

    * ``reserved`` — one caller holds a leased, fenced claim on the event_id.
      It carries the owner ``token`` and an ``expires_at`` lease. No caller may
      be told the event was accepted while the claim is only reserved.
    * ``committed`` — a durable enqueue receipt exists. Only now is the event_id
      an idempotent success for every later retry.
    * ``released`` — the owner's enqueue did not succeed, so the event_id is
      free to be admitted again.

    ``commit`` and ``release`` are token-scoped, so a slow owner whose lease
    expired and was taken over by another caller is fenced out and cannot
    resurrect or cancel someone else's claim. An expired reservation left by a
    crashed process is recovered by the next caller, which steals the claim with
    a fresh token.
    """

    STATE_RESERVED = "reserved"
    STATE_COMMITTED = "committed"
    STATE_RELEASED = "released"

    OUTCOME_RESERVED = "reserved"
    OUTCOME_COMMITTED = "committed"
    OUTCOME_IN_FLIGHT = "in_flight"
    OUTCOME_CONFLICT = "conflict"
    OUTCOME_FENCED = "fenced"

    DEFAULT_LEASE_SECONDS = 30.0
    DEFAULT_DEDUPE_HORIZON_SECONDS = 24 * 3600.0
    DEFAULT_COMPACTION_INTERVAL_SECONDS = 600.0

    def __init__(
        self,
        path: str,
        *,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        dedupe_horizon_seconds: float = DEFAULT_DEDUPE_HORIZON_SECONDS,
        compaction_interval_seconds: float = DEFAULT_COMPACTION_INTERVAL_SECONDS,
    ) -> None:
        """Open the ledger.

        ``dedupe_horizon_seconds`` bounds the ledger: an event whose
        ``created_at`` is older than the horizon is never admitted (see
        :meth:`within_horizon`), so a record for such an event can no longer be
        needed for dedupe and is dropped from memory, from startup replay and,
        on compaction, from the file.
        """
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.touch(exist_ok=True)
        self._lease_seconds = max(0.1, float(lease_seconds))
        self._dedupe_horizon = timedelta(seconds=max(1.0, float(dedupe_horizon_seconds)))
        self._compaction_interval = max(1.0, float(compaction_interval_seconds))
        self._lock = threading.Lock()
        self._records: dict[str, dict[str, Any]] = {}
        self._offset = 0
        self._inode: Optional[int] = None
        self._last_compaction = time.monotonic()
        self._compacted_records = 0
        with self._lock:
            self._refresh_locked()
        self.compact()

    @property
    def path(self) -> str:
        return str(self._path)

    @property
    def lease_seconds(self) -> float:
        return self._lease_seconds

    @property
    def dedupe_horizon_seconds(self) -> float:
        return self._dedupe_horizon.total_seconds()

    def within_horizon(self, created_at: Any, *, now: Optional[datetime] = None) -> bool:
        """Return whether an event created at *created_at* may still be admitted.

        An unreadable timestamp is not rejected here; schema validation owns
        that. Such a record is aged by its ledger timestamps instead.
        """
        created = self._parse_stamp(created_at)
        if created is None:
            return True
        return created >= (now or self._now()) - self._dedupe_horizon

    def _record_expired(self, record: Mapping[str, Any], now: datetime) -> bool:
        """Whether *record* can no longer matter for dedupe.

        A live reservation is never expired. Otherwise the record ages by the
        event's ``created_at`` (a retry of that event is rejected once it is
        past the horizon), falling back to the ledger's own timestamps.
        """
        if record.get("state") == self.STATE_RESERVED and not self._reservation_expired(record, now):
            return False
        cutoff = now - self._dedupe_horizon
        for key in ("created_at", "committed_at", "reserved_at"):
            stamp = self._parse_stamp(record.get(key))
            if stamp is not None:
                return stamp < cutoff
        return True

    # -- internal helpers --

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    @staticmethod
    def _stamp(moment: datetime) -> str:
        return moment.isoformat().replace("+00:00", "Z")

    @classmethod
    def _parse_stamp(cls, value: Any) -> Optional[datetime]:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @classmethod
    def _reservation_expired(cls, record: Mapping[str, Any], now: datetime) -> bool:
        expires_at = cls._parse_stamp(record.get("expires_at"))
        if expires_at is None:
            # A reservation without a readable lease cannot be trusted to be
            # live; treat it as expired so a crashed owner never blocks forever.
            return True
        return now >= expires_at

    def _refresh_locked(self) -> None:
        """Replay ledger records written since the last read, in order.

        Records already past the dedupe horizon are not retained, so memory and
        startup replay are bounded by the horizon, not by the file's history.
        If the file was replaced by a compaction (another replica or this one)
        the replay restarts from the beginning of the new file.
        """
        stat = self._path.stat()
        if self._inode != stat.st_ino or stat.st_size < self._offset:
            self._inode = stat.st_ino
            self._offset = 0
            self._records.clear()
        now = self._now()
        consumed = 0
        with self._path.open("rb") as handle:
            handle.seek(self._offset)
            for raw_line in handle:
                if not raw_line.endswith(b"\n"):
                    # Partial trailing write from a crashed or concurrent writer.
                    # Leave it unconsumed and re-read it once it is complete.
                    break
                consumed += len(raw_line)
                try:
                    record = json.loads(raw_line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    log.warning("Skipping unreadable infrastructure health ledger record")
                    continue
                if not isinstance(record, dict):
                    continue
                event_id = str(record.get("event_id") or "").strip()
                if not event_id:
                    continue
                if record.get("state") == self.STATE_RELEASED:
                    self._records.pop(event_id, None)
                elif self._record_expired(record, now):
                    self._records.pop(event_id, None)
                else:
                    self._records[event_id] = record
        self._offset += consumed

    def compact(self) -> int:
        """Rewrite the ledger without records past the dedupe horizon.

        Runs under the same advisory lock as admission and replaces the file
        atomically. Live reservations are always kept. Returns the number of
        ledger lines removed.
        """
        with self._lock:
            handle = self._locked_handle()
            try:
                self._refresh_locked()
                now = self._now()
                self._last_compaction = time.monotonic()
                self._records = {
                    event_id: record
                    for event_id, record in self._records.items()
                    if not self._record_expired(record, now)
                }
                before = self._path.stat().st_size
                tmp_path = self._path.with_name(self._path.name + f".compact.{os.getpid()}.tmp")
                kept = 0
                written = 0
                try:
                    with tmp_path.open("wb") as out:
                        for record in self._records.values():
                            line = (
                                json.dumps(record, separators=(",", ":"), sort_keys=True).encode("utf-8")
                                + b"\n"
                            )
                            out.write(line)
                            written += len(line)
                            kept += 1
                        out.flush()
                        os.fsync(out.fileno())
                        tmp_ino = os.fstat(out.fileno()).st_ino
                    if written >= before:
                        # Nothing to reclaim; keep the original file and inode.
                        return 0
                    os.replace(tmp_path, self._path)
                finally:
                    if tmp_path.exists():
                        tmp_path.unlink()
                # Track only what this compaction wrote; another replica may
                # lock the new inode and append right after os.replace, and
                # _refresh_locked must replay those records from `written`.
                self._inode = tmp_ino
                self._offset = written
                removed = max(0, before - written)
                self._compacted_records += 1
                log.info(
                    "Compacted infrastructure health ledger: kept=%s bytes_before=%s bytes_after=%s",
                    kept,
                    before,
                    written,
                )
                return removed
            finally:
                self._unlock(handle)

    def _compact_if_due(self) -> None:
        if time.monotonic() - self._last_compaction >= self._compaction_interval:
            try:
                self.compact()
            except OSError as exc:
                self._last_compaction = time.monotonic()
                log.error("Infrastructure health ledger compaction failed: %s", exc)

    def _append_locked(self, handle, record: dict[str, Any]) -> None:
        line = json.dumps(record, separators=(",", ":"), sort_keys=True).encode("utf-8") + b"\n"
        handle.seek(0, os.SEEK_END)
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
        self._offset = handle.tell()

    def _locked_handle(self):
        while True:
            handle = self._path.open("r+b")
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                # A compaction may have replaced the file while this caller
                # waited on the lock; appending to the orphaned inode would lose
                # the record, so re-open the current file.
                if os.fstat(handle.fileno()).st_ino == self._path.stat().st_ino:
                    return handle
            except OSError:
                pass
            self._unlock(handle)

    @staticmethod
    def _unlock(handle) -> None:
        try:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    # -- public API --

    def begin(
        self,
        event_id: str,
        fingerprint: str,
        *,
        attributes: Optional[Mapping[str, Any]] = None,
    ) -> InfrastructureHealthReservation:
        """Phase one: try to take a leased, fenced claim on *event_id*.

        Outcomes:

        * ``reserved`` — the caller owns the claim and must follow with
          :meth:`commit` after a durable enqueue, or :meth:`release`;
        * ``committed`` — a durable receipt already exists for identical
          content, so this is a true idempotent duplicate;
        * ``in_flight`` — another caller holds a live claim and no durable
          receipt exists yet, so this caller must not be told it succeeded;
        * ``conflict`` — the event_id is already bound to different content.
        """
        clean_id = str(event_id or "").strip()
        if not clean_id:
            raise ValueError("infrastructure health admission requires an event_id")
        self._compact_if_due()
        now = self._now()
        with self._lock:
            handle = self._locked_handle()
            try:
                self._refresh_locked()
                current = self._records.get(clean_id)
                if current is not None:
                    if str(current.get("fingerprint") or "") != fingerprint:
                        return InfrastructureHealthReservation(
                            self.OUTCOME_CONFLICT,
                            detail=f"event_id is bound to state {current.get('state')!r} with different content",
                        )
                    if current.get("state") == self.STATE_COMMITTED:
                        return InfrastructureHealthReservation(self.OUTCOME_COMMITTED)
                    if not self._reservation_expired(current, now):
                        return InfrastructureHealthReservation(
                            self.OUTCOME_IN_FLIGHT,
                            detail="another admission attempt holds a live reservation",
                        )
                token = uuid.uuid4().hex
                record: dict[str, Any] = {
                    "event_id": clean_id,
                    "fingerprint": fingerprint,
                    "state": self.STATE_RESERVED,
                    "token": token,
                    "reserved_at": self._stamp(now),
                    "expires_at": self._stamp(now + timedelta(seconds=self._lease_seconds)),
                }
                if current is not None:
                    # Recovering a crashed or stalled owner's expired claim.
                    record["recovered_token"] = current.get("token")
                for key, value in (attributes or {}).items():
                    record.setdefault(str(key), value)
                self._append_locked(handle, record)
                self._records[clean_id] = record
                return InfrastructureHealthReservation(self.OUTCOME_RESERVED, token=token)
            finally:
                self._unlock(handle)

    def commit(self, event_id: str, fingerprint: str, token: str) -> str:
        """Phase two: record the durable receipt for a claim this caller owns.

        Returns ``committed`` when the receipt is now durable — including the
        case where the current owner already committed identical content —
        ``conflict`` when the event_id is bound to different content, and
        ``fenced`` when this caller no longer owns the claim.
        """
        clean_id = str(event_id or "").strip()
        if not clean_id:
            return self.OUTCOME_FENCED
        now = self._now()
        with self._lock:
            handle = self._locked_handle()
            try:
                self._refresh_locked()
                current = self._records.get(clean_id)
                if current is None:
                    return self.OUTCOME_FENCED
                if str(current.get("fingerprint") or "") != fingerprint:
                    return self.OUTCOME_CONFLICT
                if current.get("state") == self.STATE_COMMITTED:
                    # Someone durably committed identical content. The receipt
                    # this caller needs already exists, so this is not a loss.
                    return self.OUTCOME_COMMITTED
                if str(current.get("token") or "") != str(token or ""):
                    return self.OUTCOME_FENCED
                record = {
                    key: value
                    for key, value in current.items()
                    if key not in ("state", "expires_at")
                }
                record["state"] = self.STATE_COMMITTED
                record["committed_at"] = self._stamp(now)
                self._append_locked(handle, record)
                self._records[clean_id] = record
                return self.OUTCOME_COMMITTED
            finally:
                self._unlock(handle)

    def release(self, event_id: str, token: str) -> bool:
        """Release a claim this caller owns whose durable enqueue failed."""
        clean_id = str(event_id or "").strip()
        if not clean_id:
            return False
        with self._lock:
            handle = self._locked_handle()
            try:
                self._refresh_locked()
                current = self._records.get(clean_id)
                if current is None:
                    return False
                if current.get("state") != self.STATE_RESERVED:
                    return False
                if str(current.get("token") or "") != str(token or ""):
                    # Fenced: the lease was taken over by another caller.
                    return False
                self._append_locked(
                    handle,
                    {
                        "event_id": clean_id,
                        "state": self.STATE_RELEASED,
                        "token": current.get("token"),
                        "released_at": self._stamp(self._now()),
                    },
                )
                self._records.pop(clean_id, None)
                return True
            finally:
                self._unlock(handle)

    def is_committed(self, event_id: str) -> bool:
        """Return whether a durable receipt exists for *event_id*."""
        clean_id = str(event_id or "").strip()
        if not clean_id:
            return False
        with self._lock:
            self._refresh_locked()
            current = self._records.get(clean_id)
            return bool(current) and current.get("state") == self.STATE_COMMITTED

    def state_of(self, event_id: str) -> Optional[str]:
        clean_id = str(event_id or "").strip()
        if not clean_id:
            return None
        with self._lock:
            self._refresh_locked()
            current = self._records.get(clean_id)
            return None if current is None else str(current.get("state") or "")

    def stats(self) -> dict[str, Any]:
        now = self._now()
        with self._lock:
            self._refresh_locked()
            committed = 0
            open_reservations = 0
            expired_reservations = 0
            for record in self._records.values():
                if record.get("state") == self.STATE_COMMITTED:
                    committed += 1
                elif record.get("state") == self.STATE_RESERVED:
                    if self._reservation_expired(record, now):
                        expired_reservations += 1
                    else:
                        open_reservations += 1
            return {
                "path": str(self._path),
                "committed_event_ids": committed,
                "open_reservations": open_reservations,
                "recoverable_expired_reservations": expired_reservations,
                "lease_seconds": self._lease_seconds,
                "dedupe_horizon_seconds": self.dedupe_horizon_seconds,
                "compactions": self._compacted_records,
            }


# ---------------------------------------------------------------------------
# RuntimeBinding protocol (injected dependency)
# ---------------------------------------------------------------------------


@runtime_checkable
class RuntimeBindingProtocol(Protocol):
    """
    Protocol for authoritative RuntimeBinding lookups.

    The ingest service uses this to resolve binding_id references against the
    canonical RuntimeBinding store (owned by the Runtime Manager service).

    In production, inject the RuntimeManagerService or a thin read-only adapter.
    In tests, inject a mock or stub that returns pre-configured bindings.
    """

    def get_binding(self, binding_id: str) -> Optional[Any]:
        """
        Look up a RuntimeBinding by ID.

        Returns the binding object (must expose runtime_id, capital_pool_id,
        artifact_id, artifact_version, deployment_mode, effective_at,
        retired_at, plan_id, persona_capital_binding_id attributes) or None
        if the binding_id is not found.
        """
        ...


# ---------------------------------------------------------------------------
# Canonical Postgres write function factory
# ---------------------------------------------------------------------------


def build_postgres_write_fn(
    dsn: str,
    table: str = "telemetry_events",
    notify_channel: str = TELEMETRY_COMMIT_NOTIFY_CHANNEL,
) -> Callable[[list[dict[str, Any]]], Coroutine[Any, Any, WriteResult]]:
    """
    Build the canonical Postgres batch-write function for production wiring.

    A batch is committed atomically.  ON CONFLICT (event_id) DO NOTHING is
    followed by an equality check against the committed immutable row:

    * exact duplicates are successful no-ops;
    * conflicting duplicates are returned in WriteResult.rejected (batch index
      and reason) and nothing else in the batch is affected;
    * new rows receive database-owned ingested_seq / ingested_at values.

    When at least one new row is inserted, pg_notify is invoked inside the
    write transaction.  PostgreSQL releases the notification only when that
    same transaction commits, so consumers can immediately read every
    advertised ingested_seq from the canonical table.

    Example
    -------
        write_fn = build_postgres_write_fn(dsn=os.environ["TELEMETRY_DB_DSN"])
        svc = TelemetryIngestService(write_fn=write_fn, binding_store=store)

    The expected table DDL (simplified):

        CREATE TABLE telemetry_events (
            event_id        TEXT PRIMARY KEY,
            event_type      TEXT NOT NULL,
            created_at      TIMESTAMPTZ NOT NULL,
            payload         JSONB NOT NULL,
            ingested_seq    BIGINT NOT NULL DEFAULT nextval('telemetry_events_ingested_seq_seq'),
            ingested_at     TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
        );
    """
    import json as _json

    table_parts = table.split(".")
    if not table_parts or any(
        not part
        or not (part[0].isalpha() or part[0] == "_")
        or any(not (char.isalnum() or char == "_") for char in part)
        for part in table_parts
    ):
        raise ValueError(f"invalid Postgres table identifier: {table!r}")
    if not notify_channel or len(notify_channel.encode("utf-8")) > 63 or "\x00" in notify_channel:
        raise ValueError("notify_channel must be a non-empty Postgres identifier of at most 63 bytes")

    # One statement inserts the whole batch in batch order; RETURNING yields
    # the rows that were actually inserted (conflicting ids are skipped).
    insert_sql = (
        f"INSERT INTO {table} (event_id, event_type, created_at, payload) "
        f"SELECT event_id, event_type, created_at, payload::jsonb "
        f"FROM unnest($1::text[], $2::text[], $3::timestamptz[], $4::text[]) "
        f"WITH ORDINALITY AS t(event_id, event_type, created_at, payload, ordinality) "
        f"ORDER BY ordinality "
        f"ON CONFLICT (event_id) DO NOTHING "
        f"RETURNING event_id, ingested_seq"
    )
    # One statement returns the event_ids of skipped rows that are not exact
    # duplicates of the committed immutable row.
    conflicting_duplicate_sql = (
        f"SELECT t.event_id, t.ordinality "
        f"FROM unnest($1::text[], $2::text[], $3::timestamptz[], $4::text[], $5::int[]) "
        f"AS t(event_id, event_type, created_at, payload, ordinality) "
        f"LEFT JOIN {table} e ON e.event_id = t.event_id "
        f"WHERE e.event_id IS NULL "
        f"OR e.event_type IS DISTINCT FROM t.event_type "
        f"OR e.created_at IS DISTINCT FROM t.created_at "
        f"OR e.payload IS DISTINCT FROM t.payload::jsonb "
        f"ORDER BY t.ordinality"
    )

    async def _postgres_write(batch: list[dict[str, Any]]) -> WriteResult:
        try:
            import asyncpg  # type: ignore[import]
        except ImportError:
            return WriteResult.fail("asyncpg not installed", retryable=False)
        try:
            conn = await asyncpg.connect(dsn)
            try:
                rows = [
                    (
                        ev.get("event_id"),
                        ev.get("event_type"),
                        _coerce_postgres_created_at(ev.get("created_at")),
                        _json.dumps(ev, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                    )
                    for ev in batch
                ]
                inserted_sequences: list[int] = []
                rejected: list[tuple[int, str]] = []
                if not rows:
                    return WriteResult.ok(0)
                insert_stmt = await conn.prepare(insert_sql)
                async with conn.transaction():
                    # Sequence values are allocated before commit. Serializing
                    # canonical writer transactions prevents a later sequence
                    # from committing before an earlier one and being used to
                    # advance a projector checkpoint past an invisible gap.
                    await conn.execute(
                        "SELECT pg_advisory_xact_lock(hashtext($1))",
                        table,
                    )
                    inserted_rows = await insert_stmt.fetch(
                        *(list(column) for column in zip(*rows))
                    )
                    inserted_sequences = [int(r["ingested_seq"]) for r in inserted_rows]
                    # The first occurrence of an inserted id is the inserted row;
                    # any later in-batch copy is a skipped duplicate to verify.
                    pending_ids = {r["event_id"] for r in inserted_rows}
                    skipped = []
                    skipped_index: list[int] = []
                    for index, row in enumerate(rows):
                        if row[0] in pending_ids:
                            pending_ids.discard(row[0])
                        else:
                            skipped.append(row)
                            skipped_index.append(index)
                    if skipped:
                        # Conflicting duplicates are isolated, not fatal: the
                        # rows inserted above stay in this transaction.
                        conflicts = await conn.fetch(
                            conflicting_duplicate_sql,
                            *(list(column) for column in zip(*skipped)),
                            list(range(len(skipped))),
                        )
                        for conflict in conflicts:
                            rejected.append(
                                (
                                    skipped_index[int(conflict["ordinality"])],
                                    f"conflicting duplicate event_id={conflict['event_id']}",
                                )
                            )

                    if inserted_sequences:
                        notification = _json.dumps(
                            {
                                "schema_version": "telemetry-commit-notification/1",
                                "table": table,
                                "inserted_count": len(inserted_sequences),
                                "first_ingested_seq": min(inserted_sequences),
                                "last_ingested_seq": max(inserted_sequences),
                            },
                            separators=(",", ":"),
                            sort_keys=True,
                        )
                        await conn.execute(
                            "SELECT pg_notify($1, $2)",
                            notify_channel,
                            notification,
                        )
            finally:
                await conn.close()
            return WriteResult.ok(len(inserted_sequences), rejected=rejected)
        except ConflictingTelemetryEventError as exc:
            return WriteResult.fail(str(exc), retryable=False)
        except Exception as exc:  # noqa: BLE001
            return WriteResult.fail(str(exc), retryable=True)

    return _postgres_write


def build_postgres_event_reader(
    dsn: str,
    table: str = "telemetry_events",
) -> tuple[Callable[..., Any], Callable[..., list[dict[str, Any]]]]:
    """Build durable, tenant-scoped, and fetch-bounded event and binding readers querying canonical PostgreSQL."""
    if not str(table).isidentifier(): raise ValueError(f"invalid table name: {table}")
    import asyncpg, concurrent.futures, json as _json, threading, time

    # asyncpg pools are bound to one event loop, while callers arrive from sync threads and from
    # inside running loops. A single private loop thread owns one bounded pool; every read hops there.
    state: dict[str, Any] = {"loop": None, "pool": None, "pool_lock": None}
    start_lock = threading.Lock()

    def _ensure_loop() -> asyncio.AbstractEventLoop:
        with start_lock:
            if state["loop"] is None:
                loop = asyncio.new_event_loop()
                state["pool_lock"] = None
                threading.Thread(target=loop.run_forever, name="telemetry-event-reader", daemon=True).start()
                state["loop"] = loop
            return state["loop"]

    async def _get_pool(deadline: float) -> Any:
        if state["pool"] is not None: return state["pool"]
        if state["pool_lock"] is None: state["pool_lock"] = asyncio.Lock()
        async with state["pool_lock"]:
            if state["pool"] is None:
                state["pool"] = await asyncpg.create_pool(dsn, min_size=1, max_size=4, timeout=min(deadline, 5.0))
            return state["pool"]

    async def _fetch(sql: str, *args: Any, deadline: float = 5.0) -> list[dict[str, Any]]:
        t0 = time.monotonic()
        pool = await _get_pool(deadline)
        async with pool.acquire(timeout=max(0.01, deadline - (time.monotonic() - t0))) as conn:
            records = await conn.fetch(sql, *args, timeout=max(0.01, deadline - (time.monotonic() - t0)))
        return [dict({k: v for k, v in (_json.loads(r["payload"]) if isinstance(r["payload"], str) else dict(r["payload"])).items() if k != "ingested_seq"}, **({"ingested_seq": int(r["ingested_seq"])} if "ingested_seq" in r and r["ingested_seq"] is not None else {}), **({"event_id": str(r["event_id"])} if "event_id" in r and r["event_id"] is not None else {})) for r in records]

    def _sync(sql: str, *args: Any, timeout: float = 5.0) -> list[dict[str, Any]]:
        try:
            fut = asyncio.run_coroutine_threadsafe(asyncio.wait_for(_fetch(sql, *args, deadline=timeout), timeout), _ensure_loop())
            try: return fut.result(timeout=timeout + 0.5)
            except concurrent.futures.TimeoutError:
                fut.cancel()
                raise TimeoutError(f"event read exceeded {timeout:.1f}s deadline") from None
        except Exception as exc:
            raise RuntimeError(f"PostgreSQL lineage store unavailable: {type(exc).__name__}: {exc}") from exc

    def _fetch_event(eid: Any, tenant_id: Optional[str] = None, event_types: Optional[Any] = None) -> Any:
        if isinstance(eid, (list, tuple)):
            if not (clean := [s for x in eid if (s := str(x or "").strip())]): return {}
            clean_types = [s for x in event_types if (s := str(x or "").strip())] if isinstance(event_types, (list, tuple, set)) else None
            tid, where, params = str(tenant_id or "").strip(), ["event_id = ANY($1::text[])"], [clean]
            if clean_types: params.append(clean_types); where.append(f"event_type = ANY(${len(params)}::text[])")
            if tid: params.append(tid); where.append(f"(payload->>'tenant_id' = ${len(params)} OR payload->'metadata'->>'tenant_id' = ${len(params)})")
            sql = f"SELECT event_id, payload, ingested_seq FROM {table} WHERE " + " AND ".join(where)
            return {r["event_id"]: r for r in _sync(sql, *params)}
        if not (clean_eid := str(eid or "").strip()): return None
        tid = str(tenant_id or "").strip()
        sql = f"SELECT event_id, payload, ingested_seq FROM {table} WHERE event_id = $1" + (" AND (payload->>'tenant_id' = $2 OR payload->'metadata'->>'tenant_id' = $2) LIMIT 1" if tid else " LIMIT 1")
        r = _sync(sql, clean_eid, tid) if tid else _sync(sql, clean_eid)
        return r[0] if r else None

    def _fetch_binding_events(bid: str, tenant_id: Optional[str] = None, limit: int = 50) -> list[dict[str, Any]]:
        if not (clean_bid := str(bid or "").strip()): return []
        fetch_lim, tid = min(max(1, int(limit or 50)), 100), str(tenant_id or "").strip()
        cond = " AND (payload->>'tenant_id' = $2 OR payload->'metadata'->>'tenant_id' = $2)"
        b1 = f"payload->>'binding_id' = $1 AND CASE WHEN jsonb_typeof(payload->'binding_id') = 'string' AND (payload->>'runtime_binding_id' IS NULL OR (payload->>'runtime_binding_id' = $1 AND jsonb_typeof(payload->'runtime_binding_id') = 'string'))" + (cond if tid else "") + " THEN TRUE ELSE FALSE END"
        b2 = f"payload @> jsonb_build_object('runtime_binding_id', $1::text) AND payload->>'binding_id' IS NULL" + (cond if tid else "")
        lim = f" ORDER BY created_at DESC, ingested_seq DESC LIMIT ${3 if tid else 2}"
        sql = f"SELECT t.event_id, t.payload, t.ingested_seq FROM (SELECT event_id, created_at, ingested_seq FROM ((SELECT event_id, created_at, ingested_seq FROM {table} WHERE {b1}{lim}) UNION ALL (SELECT event_id, created_at, ingested_seq FROM {table} WHERE {b2}{lim})) u{lim}) sub JOIN {table} t ON t.event_id = sub.event_id ORDER BY sub.created_at DESC, sub.ingested_seq DESC"
        rows = _sync(sql, clean_bid, tid, fetch_lim) if tid else _sync(sql, clean_bid, fetch_lim)
        out, seen = [], set()
        for r in rows:
            b1, b2 = r.get("binding_id"), r.get("runtime_binding_id")
            s1, s2 = str(b1).strip() if b1 else None, str(b2).strip() if b2 else None
            if (s1 and s2 and s1 != s2) or (s1 != clean_bid and s2 != clean_bid): continue
            if tid:
                t1 = str(r.get("tenant_id") or "").strip()
                t2 = str((r.get("metadata") or {}).get("tenant_id") or "").strip() if isinstance(r.get("metadata"), dict) else ""
                if t1 != tid and t2 != tid: continue
            eid = r.get("event_id")
            if eid and eid in seen: continue
            if eid: seen.add(eid)
            out.append(r)
        return out

    def _fetch_binding_paper_fills(bid: str, tenant_id: Optional[str] = None, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        """One page of paper_fill_simulated events, filtered by event type/tenant/binding BEFORE limiting."""
        tid, clean_bid = str(tenant_id or "").strip(), str(bid or "").strip()
        if not (clean_bid and tid): return []
        page, off = min(max(1, int(limit or 100)), 100), max(0, int(offset or 0))
        sql = (f"SELECT event_id, payload, ingested_seq FROM {table} WHERE event_type = 'paper_fill_simulated'"
               " AND (payload->>'tenant_id' = $2 OR payload->'metadata'->>'tenant_id' = $2)"
               # JSONB containment (index-usable via the payload GIN index) instead of text-extract OR filters.
               " AND (payload @> jsonb_build_object('binding_id', $1::text)"
               " OR payload @> jsonb_build_object('runtime_binding_id', $1::text)"
               " OR payload @> jsonb_build_object('metadata', jsonb_build_object('binding_id', $1::text)))"
               " ORDER BY created_at DESC, ingested_seq DESC LIMIT $3 OFFSET $4")
        return _sync(sql, clean_bid, tid, page, off)

    async def _account_snapshot(binding_ids: list[str], tenant_id: str) -> dict[str, Any]:
        """Execute history once; fetch bounded batches from one read-only cursor.

        Separate binding expressions so the primary key expression uses its
        btree and legacy aliases use payload GIN. Per-binding limits also keep
        the planner from flattening the lateral probes into an event-type scan.
        UNION preserves conflicting aliases for validation without duplicate rows.
        """
        tenant = "(payload->>'tenant_id' = $2 OR payload->'metadata'->>'tenant_id' = $2)"
        columns = "event_id, payload, ingested_seq, created_at"
        branches = []
        for predicate in (
            "payload->>'binding_id' = bid",
            "payload @> jsonb_build_object('runtime_binding_id', bid)",
            "payload @> jsonb_build_object('metadata', jsonb_build_object('binding_id', bid))",
        ):
            branches.append(
                f"SELECT probe.* FROM unnest($1::text[]) AS ids(bid) CROSS JOIN LATERAL "
                f"(SELECT {columns} FROM {table} WHERE {predicate} AND {tenant} "
                "AND event_type IN ('paper_fill_simulated', 'paper_futures_settled', 'paper_corporate_action_adjusted') LIMIT 5000) probe")
        sql = ("WITH history AS (" + " UNION ".join(branches) + "), anchors AS ("
               f"SELECT probe.* FROM unnest($1::text[]) AS ids(bid) CROSS JOIN LATERAL "
               f"(SELECT {columns} FROM {table} WHERE payload->>'binding_id' = bid "
               f"AND event_type = 'pnl_snapshot' AND {tenant} "
               "ORDER BY created_at DESC, ingested_seq DESC LIMIT 1) probe) "
               "SELECT * FROM (SELECT * FROM history UNION SELECT * FROM anchors) account_events "
               "ORDER BY created_at, event_id LIMIT 5000")
        pool = await _get_pool(5.0)
        out, size = [], 0
        async with pool.acquire(timeout=5.0) as conn:
            async with conn.transaction(isolation='repeatable_read', readonly=True):
                try:
                    cursor = await conn.cursor(sql, binding_ids, tenant_id, timeout=5.0)
                except asyncio.TimeoutError:
                    return {'complete': False, 'reason': 'paper_account_history_page_timeout'}
                for _ in range(50):
                    try:
                        records = await cursor.fetch(100, timeout=5.0)
                    except asyncio.TimeoutError:
                        return {'complete': False, 'reason': 'paper_account_history_page_timeout'}
                    for row in records:
                        payload = row['payload']
                        raw = payload if isinstance(payload, str) else _json.dumps(dict(payload))
                        size += len(raw.encode('utf-8'))
                        if size > 32 * 1024 * 1024:
                            return {'complete': False, 'reason': 'paper_account_history_byte_limit'}
                        event = _json.loads(raw)
                        if event.get('event_id') != row['event_id']:
                            return {'complete': False, 'reason': 'paper_account_history_event_id_conflict'}
                        out.append(event)
                    if len(records) < 100:
                        return {'complete': True, 'events': out}
        return {'complete': False, 'reason': 'paper_account_history_page_limit'}

    def _fetch_account_snapshot(binding_ids: list[str], tenant_id: str) -> dict[str, Any]:
        future = asyncio.run_coroutine_threadsafe(
            asyncio.wait_for(_account_snapshot(binding_ids, tenant_id), 30.0), _ensure_loop())
        try:
            return future.result(timeout=30.5)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise TimeoutError('paper_account_history_deadline') from None

    _fetch_binding_events.paper_account_snapshot = _fetch_account_snapshot  # type: ignore[attr-defined]
    _fetch_binding_events.paper_fills = _fetch_binding_paper_fills  # type: ignore[attr-defined]
    return _fetch_event, _fetch_binding_events


_READ_FAILURE_URL_SCHEME_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://")
_READ_FAILURE_STANDALONE_QUERY_START_RE = re.compile(r"\?|\\+(?:u003[fF]|x3[fF])")
_READ_FAILURE_URL_QUERY_OR_FRAGMENT_SEP_RE = re.compile(r"[?#]|\\+(?:u003[fF]|x3[fF]|u0023|x23)")
_READ_FAILURE_URL_ESCAPED_AT_RE = re.compile(r"\\+(?:u0040|x40)")
_READ_FAILURE_URL_ESCAPED_COLON_RE = re.compile(r"\\+(?:u003[aA]|x3[aA])")
_READ_FAILURE_PY_STR_PREFIXES = frozenset({"b", "r", "u", "f", "rb", "br", "rf", "fr"})
_READ_FAILURE_HEADERS_START_RE = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9_\\-])|(?<=\\[nrt]))(?:(?:[bBrRuUfF]{1,2})?\\*['\"])?(?:[A-Za-z0-9]+[_-])*headers?(?:\\*['\"])?"
    r"(?:\s*[:=]\s*(?:[{\[(]|[A-Za-z_][A-Za-z0-9_.]*\()|\()"
)
_READ_FAILURE_HEADERS_PREFIX_RE = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9_\\-])|(?<=\\[nrt]))(?:(?:[bBrRuUfF]{1,2})?\\*['\"])?(?:[A-Za-z0-9]+[_-])*headers?(?:\\*['\"])?[ \t]*(?P<sep>[:=])[ \t]*"
)
_READ_FAILURE_HEADER_NAMES = (
    r"authorization|proxy-authorization|www-authenticate|proxy-authenticate|"
    r"set-cookie|cookie|x-[a-z0-9-]+|"
    r"[a-z0-9]+(?:-[a-z0-9]+)*-(?:key|token|secret|auth|cred|credential|credentials|password|passwd|signature|session)"
)
_READ_FAILURE_HEADER_TUPLE_PREFIX_RE = re.compile(
    rf"(?i)(?P<open>[\(\[])\s*(?:(?:[bBrRuUfF]{{1,2}})?\\*['\"])(?P<name>{_READ_FAILURE_HEADER_NAMES})(?:\\*['\"])\s*,\s*"
)
_READ_FAILURE_HEADER_PREFIX_RE = re.compile(
    rf"(?i)(?:(?<![A-Za-z0-9_\\-])|(?<=\\[nrt]))(?:(?:[bBrRuUfF]{{1,2}})?\\*['\"])?(?P<name>{_READ_FAILURE_HEADER_NAMES})(?:\\*['\"])?[ \t]*[:=][ \t]*"
)
_READ_FAILURE_AUTH_SCHEME_START_RE = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))(?P<scheme>bearer|basic|token|apikey)[ \t]+"
)
_READ_FAILURE_AUTH_TOKEN_FIRST_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._~+/=-"
)
_READ_FAILURE_JWT_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}(?:\.[A-Za-z0-9_-]*)?"
)
_READ_FAILURE_PROVIDER_SECRET_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrt]))(?:sk|pk|ghp|gho|ghs|ghu|github_pat|xox[baprs]|AKIA)[A-Za-z0-9_-]{8,}\b"
)
_READ_FAILURE_SECRET_KV_PREFIX_RE = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9\\])|(?<=\\[nrt]))(?:(?:(?<![A-Za-z0-9_])[bBrRuUfF]{1,2})?\\*['\"])?(?:"
    r"password|passwd|pwd|secret|token|access[_-]?token|refresh[_-]?token|id[_-]?token|"
    r"api[_-]?key|apikey|subscription[_-]?key|access[_-]?key|secret[_-]?key|signing[_-]?key|"
    r"oauth|auth|authorization|cred|credential|credentials|private[_-]?key|"
    r"client[_-]?secret|session[_-]?id|session|cookie|dsn|connection[_-]?string"
    r")(?:\\*['\"])?[ \t]*[:=][ \t]*"
)
_READ_FAILURE_CONSTRUCTOR_PREFIX_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*\(")
_READ_FAILURE_UNQUOTED_HEADER_RE = re.compile(r"[^\r\n]+")
_READ_FAILURE_NULL_VALUE_RE = re.compile(r"(?i)(?:none|null)(?=$|[\s,;)\]}])")


def _count_leading_backslashes(text: str, idx: int) -> int:
    end = idx
    length = len(text)
    while end < length and text[end] == "\\":
        end += 1
    return end - idx


def _starts_sensitive_field(text: str, idx: int) -> bool:
    if idx >= len(text):
        return False
    return bool(
        _READ_FAILURE_SECRET_KV_PREFIX_RE.match(text, idx)
        or _READ_FAILURE_HEADER_PREFIX_RE.match(text, idx)
        or _READ_FAILURE_HEADERS_START_RE.match(text, idx)
        or _READ_FAILURE_HEADERS_PREFIX_RE.match(text, idx)
        or _READ_FAILURE_AUTH_SCHEME_START_RE.match(text, idx)
    )


def _is_closing_quote_at(text: str, idx: int) -> bool:
    """Return True when text[idx:] starts with a plain or backslash-escaped
    closing quote immediately followed by a structural delimiter or EOF."""
    length = len(text)
    cur = idx
    matched_any = False
    while cur < length:
        bs = _count_leading_backslashes(text, cur)
        q_pos = cur + bs
        if q_pos >= length or text[q_pos] not in ('"', "'"):
            return False
        matched_any = True
        nxt = q_pos + 1
        if nxt == length or text[nxt].isspace() or text[nxt] in ")]}>":
            return True
        if text[nxt] in ",;":
            after_sep = nxt + 1
            return (
                after_sep == length
                or text[after_sep].isspace()
                or text[after_sep] in ")]}>'\"\\"
                or _starts_sensitive_field(text, after_sep)
            )
        if text[nxt] in ('"', "'", "\\"):
            cur = nxt
            continue
        return False
    return matched_any


def _is_delimiter_boundary(text: str, end: int) -> bool:
    """Return True when text[end:] begins a genuine structural boundary
    (whitespace, EOF, closing brackets/quotes, escaped newline/tab, or a
    comma/semicolon delimiter) rather than unredacted credential text."""
    length = len(text)
    cur = end
    while cur < length and text[cur] in ")]}>":
        cur += 1
    if cur >= length or text[cur].isspace():
        return True
    if text[cur] in ",;":
        after_sep = cur + 1
        return (
            after_sep == length
            or text[after_sep].isspace()
            or text[after_sep] in ")]}>'\"\\"
            or _starts_sensitive_field(text, after_sep)
        )
    if text[cur] == "\\":
        bs = _count_leading_backslashes(text, cur)
        if cur + bs < length and text[cur + bs] in ("n", "r", "t"):
            return True
        return _is_closing_quote_at(text, cur)
    if text[cur] in ('"', "'"):
        return _is_closing_quote_at(text, cur)
    return False


def _trim_trailing_closers(text: str, start: int, end: int) -> int:
    """Trim structural closing delimiters from the right edge of an unquoted
    token without leaving any credential suffix behind."""
    while end > start:
        ch = text[end - 1]
        if ch in ",;)]}>":
            end -= 1
            continue
        if ch in ('"', "'"):
            q_end = end - 1
            while q_end > start and text[q_end - 1] == "\\":
                q_end -= 1
            end = q_end
            continue
        break
    return end


def _detect_preceding_quote(text: str, idx: int) -> Optional[tuple[int, str]]:
    if idx <= 0 or text[idx - 1] not in ('"', "'"):
        return None
    q_open = text[idx - 1]
    bs = 0
    pos = idx - 2
    while pos >= 0 and text[pos] == "\\":
        bs += 1
        pos -= 1
    return (bs, q_open)


def _scan_url_token_end(
    text: str,
    start: int,
    *,
    quote_open: Optional[tuple[int, str]],
) -> int:
    """Scan a URL or standalone query body conservatively across backslash
    escapes (e.g. ``\\u0026``, ``\\u003d``, nested JSON/repr escapes) and
    punctuation, stopping only on whitespace, angle brackets, escaped newlines
    preceding a sensitive field, or the enclosing closing quote."""
    length = len(text)
    pos = start
    closed_by_opening_quote = False
    while pos < length:
        ch = text[pos]
        if ch.isspace():
            break
        if ch == "\\":
            run_bs = _count_leading_backslashes(text, pos)
            after = pos + run_bs
            if after < length and text[after] in ("n", "r", "t") and _starts_sensitive_field(text, after + 1):
                break
            if quote_open is not None:
                bs_open, q_open = quote_open
                if after < length and text[after] == q_open:
                    if run_bs == bs_open:
                        closed_by_opening_quote = True
                        break
                    pos = after + 1
                    continue
            elif after < length and text[after] in ('"', "'"):
                if _is_closing_quote_at(text, pos):
                    break
                pos = after + 1
                continue
            pos = after
            continue
        if quote_open is not None:
            bs_open, q_open = quote_open
            if ch == q_open and bs_open == 0:
                closed_by_opening_quote = True
                break
        elif ch in ('"', "'") and _is_closing_quote_at(text, pos):
            break
        pos += 1
    if closed_by_opening_quote:
        return pos
    return _trim_trailing_closers(text, start, pos)


def _strip_url_credentials_and_query(scheme: str, rest: str) -> str:
    sep_match = _READ_FAILURE_URL_QUERY_OR_FRAGMENT_SEP_RE.search(rest)
    if sep_match is not None:
        rest = rest[: sep_match.start()]
    slash_idx = rest.find("/")
    authority = rest if slash_idx == -1 else rest[:slash_idx]
    path = "" if slash_idx == -1 else rest[slash_idx:]
    norm_authority = _READ_FAILURE_URL_ESCAPED_COLON_RE.sub(
        ":",
        _READ_FAILURE_URL_ESCAPED_AT_RE.sub("@", authority),
    )
    if "@" in norm_authority:
        authority = "[redacted]@" + norm_authority.rsplit("@", 1)[1]
    elif ":" in norm_authority and not norm_authority.startswith("["):
        _, after_colon = norm_authority.split(":", 1)
        if not (after_colon.isdigit() and 1 <= len(after_colon) <= 5 and int(after_colon) <= 65535):
            authority = "[redacted]"
    return f"{scheme}{authority}{path}"


def _strip_urls(text: str) -> str:
    out: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        match = _READ_FAILURE_URL_SCHEME_RE.search(text, pos)
        if match is None:
            out.append(text[pos:])
            break
        scheme = match.group(0)
        rest_start = match.end()
        quote_open = _detect_preceding_quote(text, match.start())
        end = _scan_url_token_end(text, rest_start, quote_open=quote_open)
        if end <= rest_start:
            out.append(text[pos:rest_start])
            pos = rest_start
            continue
        out.append(text[pos:match.start()])
        out.append(_strip_url_credentials_and_query(scheme, text[rest_start:end]))
        pos = end
    return "".join(out)


def _strip_standalone_queries(text: str) -> str:
    out: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        match = _READ_FAILURE_STANDALONE_QUERY_START_RE.search(text, pos)
        if match is None:
            out.append(text[pos:])
            break
        body_start = match.end()
        if (
            body_start >= length
            or text[body_start].isspace()
            or text[body_start] in "<>)]},;"
            or _is_closing_quote_at(text, body_start)
        ):
            out.append(text[pos:body_start])
            pos = body_start
            continue
        end = _scan_url_token_end(text, body_start, quote_open=None)
        if end <= body_start:
            out.append(text[pos:body_start])
            pos = body_start
            continue
        out.append(text[pos:match.start()])
        pos = end
    return "".join(out)


def _match_quoted_open(text: str, idx: int) -> Optional[tuple[int, int, str]]:
    """If text[idx:] opens a plain, backslash-escaped, or Python-prefixed
    (e.g. ``b'...'``, ``rb\"...\"``) quoted string, return
    ``(bs_open, q_pos, q_open)``."""
    length = len(text)
    if idx >= length:
        return None
    if idx == 0 or not (text[idx - 1].isalnum() or text[idx - 1] == "_"):
        for plen in (2, 1):
            if idx + plen < length and text[idx : idx + plen].lower() in _READ_FAILURE_PY_STR_PREFIXES:
                after_p = idx + plen
                bs = _count_leading_backslashes(text, after_p)
                if after_p + bs < length and text[after_p + bs] in ('"', "'"):
                    return (bs, after_p + bs, text[after_p + bs])
    bs_open = _count_leading_backslashes(text, idx)
    q_pos = idx + bs_open
    if q_pos >= length or text[q_pos] not in ('"', "'"):
        return None
    return (bs_open, q_pos, text[q_pos])


def _scan_quoted_string(text: str, idx: int) -> Optional[int]:
    """Scan an unescaped, backslash-escaped, or Python-prefixed (e.g. bytes
    repr ``b'...'``) quoted string starting at idx.

    Supports arbitrary JSON/repr escaping depths (0, odd, or positive even
    leading backslash runs). Conservatively closes only on a matching quote
    preceded by the exact opening backslash depth so inner escaped quotes
    (which carry strictly more backslashes, including repr-doubled escapes
    such as ``\\"`` inside ``"..."``) never terminate scanning early.
    Returns the index immediately after its matching closing quote, len(text)
    if unclosed/truncated (conservative redaction), or None if idx does not
    start a quoted string.
    """
    opened = _match_quoted_open(text, idx)
    if opened is None:
        return None
    bs_open, q_pos, q_open = opened
    length = len(text)
    pos = q_pos + 1
    while pos < length:
        ch = text[pos]
        if ch == "\\":
            run_bs = _count_leading_backslashes(text, pos)
            after = pos + run_bs
            if after < length and text[after] == q_open:
                if run_bs == bs_open:
                    return after + 1
                if bs_open == 0 and run_bs % 2 == 0 and _is_delimiter_boundary(text, after + 1):
                    return after + 1
                pos = after + 1
            else:
                pos = after
        elif ch == q_open and bs_open == 0:
            return pos + 1
        else:
            pos += 1
    return length


def _scan_container(text: str, idx: int) -> int:
    """Scan a balanced {}, [], or () container starting at idx, respecting
    unescaped, escaped, and Python-prefixed quoted strings; returns len(text)
    if unclosed.
    """
    length = len(text)
    open_ch = text[idx]
    close_ch = {"{": "}", "[": "]", "(": ")"}[open_ch]
    depth = 0
    while idx < length:
        q_end = _scan_quoted_string(text, idx)
        if q_end is not None:
            idx = q_end
            continue
        ch = text[idx]
        if ch == "\\":
            idx += _count_leading_backslashes(text, idx)
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return idx + 1
        idx += 1
    return length


def _scan_unquoted_secret_value(text: str, val_start: int) -> Optional[int]:
    """Scan an unquoted secret value conservatively across embedded punctuation
    (such as libpq conninfo values containing ``,``, ``;``, ``)``, ``]``, ``}``,
    quotes, or escaped spaces), stopping only at real whitespace, angle
    brackets, closing quotes of an enclosing serialized string, or delimiters
    immediately preceding another sensitive field."""
    length = len(text)
    pos = val_start
    while pos < length:
        ch = text[pos]
        if ch.isspace():
            break
        if ch in ",;" and _starts_sensitive_field(text, pos + 1):
            break
        if ch == "\\":
            run_bs = _count_leading_backslashes(text, pos)
            after = pos + run_bs
            if after < length and text[after] in ("n", "r", "t") and _starts_sensitive_field(text, after + 1):
                break
            if run_bs % 2 == 1 and after < length and text[after] == " ":
                pos = after + 1
                continue
            if after < length and text[after] in ('"', "'"):
                if _is_closing_quote_at(text, pos):
                    break
                pos = after + 1
                continue
            pos = after
            continue
        if ch in ('"', "'") and _is_closing_quote_at(text, pos):
            break
        pos += 1
    end = _trim_trailing_closers(text, val_start, pos)
    return end if end > val_start else None


def _scan_unquoted_header_value(text: str, val_start: int) -> Optional[int]:
    tok = _READ_FAILURE_UNQUOTED_HEADER_RE.match(text, val_start)
    return tok.end() if tok is not None else None


def _redact_headers_mappings(text: str) -> str:
    out: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        match = _READ_FAILURE_HEADERS_START_RE.search(text, pos)
        if match is None:
            out.append(text[pos:])
            break
        out.append(text[pos:match.start()])
        out.append("headers=[redacted]")
        pos = _scan_container(text, match.end() - 1)
    return "".join(out)


def _redact_headers_string_values(text: str) -> str:
    out: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        match = _READ_FAILURE_HEADERS_PREFIX_RE.search(text, pos)
        if match is None:
            out.append(text[pos:])
            break
        val_start = match.end()
        if text.startswith("[redacted]", val_start):
            end = val_start + len("[redacted]")
            if _is_delimiter_boundary(text, end):
                out.append(text[pos:end])
                pos = end
                continue
        q_end = _scan_quoted_string(text, val_start)
        if q_end is not None:
            out.append(text[pos:match.start()])
            out.append("headers=[redacted]")
            pos = q_end
            continue
        null_match = _READ_FAILURE_NULL_VALUE_RE.match(text, val_start)
        if null_match is not None:
            out.append(text[pos:null_match.end()])
            pos = null_match.end()
            continue
        if text[val_start:].strip():
            out.append(text[pos:match.start()])
            out.append("headers=[redacted]")
            pos = length
            break
        out.append(text[pos:val_start])
        pos = val_start
    return "".join(out)


def _redact_header_tuples(text: str) -> str:
    out: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        match = _READ_FAILURE_HEADER_TUPLE_PREFIX_RE.search(text, pos)
        if match is None:
            out.append(text[pos:])
            break
        open_ch = match.group("open")
        close_ch = ")" if open_ch == "(" else "]"
        val_start = match.end()
        q_end = _scan_quoted_string(text, val_start)
        if q_end is not None:
            end = q_end
            while end < length and text[end].isspace():
                end += 1
            if end < length and text[end] == close_ch:
                end += 1
        else:
            end = val_start
            while end < length and text[end] not in (close_ch, "\r", "\n"):
                end += 1
            if end < length and text[end] == close_ch:
                end += 1
        out.append(text[pos:match.start()])
        out.append(f"{open_ch}{match.group('name')}: [redacted]{close_ch}")
        pos = end
    return "".join(out)


def _redact_auth_schemes(text: str) -> str:
    out: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        match = _READ_FAILURE_AUTH_SCHEME_START_RE.search(text, pos)
        if match is None:
            out.append(text[pos:])
            break
        val_start = match.end()
        if text.startswith("[redacted]", val_start):
            end = val_start + len("[redacted]")
            if _is_delimiter_boundary(text, end):
                out.append(text[pos:end])
                pos = end
                continue
        q_end = _scan_quoted_string(text, val_start)
        if q_end is not None:
            end = q_end
            if not _is_delimiter_boundary(text, end):
                ext = _scan_unquoted_secret_value(text, end)
                if ext is not None:
                    end = ext
            out.append(text[pos:match.start()])
            out.append(f"{match.group('scheme')} [redacted]")
            pos = end
            continue
        if val_start < length and text[val_start] in _READ_FAILURE_AUTH_TOKEN_FIRST_CHARS:
            end = _scan_unquoted_secret_value(text, val_start)
            if end is not None and (end - val_start) >= 4:
                out.append(text[pos:match.start()])
                out.append(f"{match.group('scheme')} [redacted]")
                pos = end
                continue
        out.append(text[pos:val_start])
        pos = val_start
    return "".join(out)


def _redact_keyed_values(
    text: str,
    prefix_re: re.Pattern[str],
    unquoted_scanner: Callable[[str, int], Optional[int]],
    *,
    format_replacement: Callable[[re.Match[str]], str],
) -> str:
    out: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        match = prefix_re.search(text, pos)
        if match is None:
            out.append(text[pos:])
            break
        val_start = match.end()
        if text.startswith("[redacted]", val_start):
            end = val_start + len("[redacted]")
            if _is_delimiter_boundary(text, end):
                out.append(text[pos:end])
                pos = end
                continue
        q_end = _scan_quoted_string(text, val_start)
        if q_end is not None:
            end = q_end
            if not _is_delimiter_boundary(text, end):
                ext = unquoted_scanner(text, end)
                if ext is not None:
                    end = ext
        elif val_start < length and text[val_start] in ("{", "[", "("):
            end = _scan_container(text, val_start)
            if not _is_delimiter_boundary(text, end):
                ext = unquoted_scanner(text, end)
                if ext is not None:
                    end = ext
        else:
            ctor = _READ_FAILURE_CONSTRUCTOR_PREFIX_RE.match(text, val_start)
            if ctor is not None:
                end = _scan_container(text, ctor.end() - 1)
                if not _is_delimiter_boundary(text, end):
                    ext = unquoted_scanner(text, end)
                    if ext is not None:
                        end = ext
            else:
                end = unquoted_scanner(text, val_start)
                if end is None:
                    out.append(text[pos:val_start])
                    pos = val_start
                    continue
        out.append(text[pos:match.start()])
        out.append(format_replacement(match))
        pos = end
    return "".join(out)


def _sanitize_read_failure_message(raw: Any, *, max_len: int = 300) -> str:
    text = str(raw or "")
    text = _strip_urls(text)
    text = _strip_standalone_queries(text)
    text = _redact_headers_mappings(text)
    text = _redact_headers_string_values(text)
    text = _redact_header_tuples(text)
    text = _redact_keyed_values(
        text,
        _READ_FAILURE_HEADER_PREFIX_RE,
        _scan_unquoted_header_value,
        format_replacement=lambda m: f"{m.group('name')}: [redacted]",
    )
    text = _redact_auth_schemes(text)
    text = _READ_FAILURE_JWT_RE.sub("[redacted]", text)
    text = _READ_FAILURE_PROVIDER_SECRET_RE.sub("[redacted]", text)
    text = _redact_keyed_values(
        text,
        _READ_FAILURE_SECRET_KV_PREFIX_RE,
        _scan_unquoted_secret_value,
        format_replacement=lambda m: f"{m.group(0)}[redacted]",
    )
    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3] + "..."
    return cleaned


class CanonicalFillHistoryReader:
    """Read-only fill-history source for startup position-cost backfill.

    Unions the in-memory retained fills with canonical ``paper_fill_simulated``
    events read through the existing binding reader. Only events whose tenant,
    runtime and binding all match the requested identity are returned; fills are
    deduplicated by ``event_id`` and, for ``ledger_fill_count``, the retained
    copy wins. Completeness of the committed sequence is still judged by the
    caller (``backfill_open_position_costs``), so any gap stays unknown.
    Performs no writes.
    """

    _FILL_PAGE_SIZE = 100
    _MAX_FILL_PAGES = 50
    _READ_FAILURE_LOG_INTERVAL_SECONDS = 300.0
    _READ_FAILURE_MESSAGE_MAX_CHARS = 300
    _READ_FAILURE_LOG_MAX_KEYS = 256

    def __init__(self, retained_store: Any, binding_events: Optional[Callable[..., Any]]) -> None:
        self._retained_store = retained_store
        self._binding_events = binding_events
        self._read_failure_log_lock = threading.Lock()
        self._read_failure_log_last_at: dict[tuple[str, str], float] = {}

    def _log_durable_history_read_failure(
        self,
        *,
        tenant_id: str,
        binding_id: str,
        lineage_length: int,
        error_class: str,
        exc: Exception,
    ) -> None:
        now = time.monotonic()
        key = (binding_id, error_class)
        interval = self._READ_FAILURE_LOG_INTERVAL_SECONDS
        with self._read_failure_log_lock:
            last = self._read_failure_log_last_at.get(key)
            if last is not None and (now - last) < interval:
                return
            expired = [k for k, ts in self._read_failure_log_last_at.items() if (now - ts) >= interval]
            for k in expired:
                del self._read_failure_log_last_at[k]
            if len(self._read_failure_log_last_at) >= self._READ_FAILURE_LOG_MAX_KEYS:
                oldest = min(self._read_failure_log_last_at, key=self._read_failure_log_last_at.__getitem__)
                del self._read_failure_log_last_at[oldest]
            self._read_failure_log_last_at[key] = now
        try:
            raw_msg = str(exc)
        except Exception:
            raw_msg = ""
        sanitized = _sanitize_read_failure_message(raw_msg, max_len=self._READ_FAILURE_MESSAGE_MAX_CHARS)
        log.warning(
            "paper_account_durable_history_read_failed tenant=%s binding_id=%s lineage_length=%d error_class=%s message=%s",
            tenant_id,
            binding_id,
            lineage_length,
            error_class,
            sanitized,
        )

    def complete_paper_account_history(self, binding: dict[str, Any], bindings: list[dict[str, Any]]) -> dict[str, Any]:
        """Strict recovery read; retained-only data never asserts completeness.

        The legacy cost-backfill method below retains its existing semantics.
        This mode reuses its durable owner but refuses an incomplete book.
        """
        from services.execution.lean_runtime.paper_runtime import (
            paper_account_identity, validate_corporate_action_row, verified_paper_account_lineage,
        )
        def incomplete(reason: str) -> dict[str, Any]:
            return {'complete': False, 'reason': reason}
        tenant_id = ""
        current_binding_id = ""
        lineage_length = 0
        if isinstance(binding, dict):
            current_binding_id = str(binding.get('binding_id') or '').strip()
            meta = binding.get('metadata') if isinstance(binding.get('metadata'), dict) else {}
            tenant_id = str(binding.get('tenant_id') or meta.get('tenant_id') or '').strip()
        try:
            identity = paper_account_identity(binding)
            tenant_id = str(identity.get('tenant_id') or tenant_id)
            if identity['tenant_id'] == 'tenant-capacity':
                return incomplete('paper_account_history_retention_not_guaranteed')
            lineage = verified_paper_account_lineage(binding, bindings)
            ids = [item['binding_id'] for item in lineage]
            lineage_length = len(ids)
            if ids:
                current_binding_id = str(ids[-1])
            source = getattr(self._binding_events, 'paper_account_snapshot', None)
            if not callable(source):
                return incomplete('paper_account_durable_history_unavailable')
            snapshot = source(ids, identity['tenant_id'])
            if snapshot.get('complete') is not True:
                return incomplete(snapshot.get('reason') or 'paper_account_history_incomplete')
            rows = snapshot.get('events')
            if not isinstance(rows, list) or len(rows) >= 5000:
                return incomplete('paper_account_history_page_limit')
            if not rows and len(lineage) == 1:
                return {'complete': True, 'initial_cash': None, 'unfunded': True, 'events': [],
                        'paper_account': identity, 'binding_lineage': ids, 'bindings': lineage}
            seen, cash_values, fills, checkpoints, pnl_snapshots = set(), set(), [], {}, {}
            corporate_actions_by_id: dict[str, dict[str, Any]] = {}
            pnl_snapshot_keys: dict[str, tuple[datetime, str]] = {}
            for event in rows:
                meta = event.get('metadata') or {}
                bid = event.get('binding_id') or event.get('runtime_binding_id')
                if bid not in ids or event.get('deployment_stage') != 'paper':
                    return incomplete('paper_account_history_identity_mismatch')
                for key in ('tenant_id', 'runtime_id', 'capital_pool_id'):
                    if (event.get(key) != identity[key]
                            or meta.get(key, identity[key]) != identity[key]):
                        return incomplete('paper_account_history_identity_mismatch')
                if (event.get('runtime_binding_id', bid) != bid
                        or meta.get('binding_id', bid) != bid):
                    return incomplete('paper_account_history_identity_mismatch')
                eid = event.get('event_id')
                if not isinstance(eid, str) or not eid or eid in seen:
                    return incomplete('paper_account_history_duplicate_event_id')
                seen.add(eid)
                if meta.get('ledger_initial_cash') is not None:
                    if isinstance(meta['ledger_initial_cash'], bool):
                        return incomplete('paper_account_recorded_starting_cash_invalid')
                    cash_values.add(float(meta['ledger_initial_cash']))
                kind = event.get('event_type')
                if kind == 'paper_fill_simulated':
                    fills.append(event)
                elif kind == 'paper_futures_settled':
                    # Fill-only cash replay cannot recreate daily margin/session
                    # settlement state. Presence of rows alone is insufficient.
                    return incomplete('paper_account_futures_recovery_requires_settlement_history')
                elif kind == 'paper_corporate_action_adjusted':
                    if meta.get('paper_account') not in (None, identity):
                        return incomplete('paper_account_history_identity_mismatch')
                    if meta.get('ledger_committed') is not True:
                        return incomplete('paper_account_corporate_action_uncommitted')
                    ca_kind = meta.get('kind')
                    if ca_kind not in (None, 'cash_share'):
                        return incomplete('paper_account_corporate_action_kind_unsupported')
                    validated_ca, ca_err = validate_corporate_action_row(meta)
                    if validated_ca is None:
                        return incomplete(
                            f'paper_account_{ca_err}'
                            if ca_err and not ca_err.startswith('paper_account_')
                            else (ca_err or 'paper_account_corporate_action_invalid')
                        )
                    created_at = event.get('created_at')
                    if not isinstance(created_at, str) or not created_at.strip():
                        return incomplete('paper_account_corporate_action_invalid')
                    parsed_ca_at = datetime.fromisoformat(created_at.strip().replace('Z', '+00:00'))
                    if parsed_ca_at.tzinfo is None or parsed_ca_at.utcoffset() is None:
                        return incomplete('paper_account_corporate_action_invalid')
                    aid = validated_ca['action_id']
                    existing_ca = corporate_actions_by_id.get(aid)
                    if existing_ca is not None and existing_ca != validated_ca:
                        return incomplete('paper_account_corporate_action_conflict')
                    corporate_actions_by_id[aid] = validated_ca
                elif kind == 'pnl_snapshot':
                    metrics = event.get('metrics') or {}
                    if meta.get('paper_account') not in (None, identity):
                        return incomplete('paper_account_history_identity_mismatch')
                    if isinstance(metrics.get('initial_cash'), bool):
                        return incomplete('paper_account_recorded_starting_cash_invalid')
                    cash_values.add(float(metrics['initial_cash']))
                    count = metrics.get('fill_count')
                    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                        return incomplete('paper_account_history_checkpoint_invalid')
                    created_at = event.get('created_at')
                    if not isinstance(created_at, str) or not created_at.strip():
                        return incomplete('paper_account_history_checkpoint_invalid')
                    parsed_snap_at = datetime.fromisoformat(created_at.strip().replace('Z', '+00:00'))
                    if parsed_snap_at.tzinfo is None or parsed_snap_at.utcoffset() is None:
                        return incomplete('paper_account_history_checkpoint_invalid')
                    snap_key = (parsed_snap_at.astimezone(timezone.utc), eid)
                    if bid not in pnl_snapshot_keys or snap_key > pnl_snapshot_keys[bid]:
                        pnl_snapshot_keys[bid] = snap_key
                        pnl_snapshots[bid] = event
                        checkpoints[bid] = (count, bool(meta.get('paper_account')))
                else:
                    return incomplete('paper_account_history_event_type_unavailable')
            if len(cash_values) != 1:
                return incomplete('paper_account_recorded_starting_cash_unavailable')
            # Validate each committed counter as well as the retained latest
            # checkpoint: missing terminal fills cannot look like a new account.
            ordered_corporate_actions = [
                corporate_actions_by_id[aid]
                for aid in sorted(
                    corporate_actions_by_id,
                    key=lambda k: (corporate_actions_by_id[k]['effective_date'], k),
                )
            ]
            from services.execution.lean_runtime.paper_runtime import PaperExecutionAlgorithm
            initial_cash = next(iter(cash_values))
            replay = PaperExecutionAlgorithm._replay_account_fills(
                identity, ids, fills, initial_cash,
                pnl_snapshots=pnl_snapshots,
                corporate_actions=ordered_corporate_actions or None,
            )
            for bid, (count, global_count) in checkpoints.items():
                available = len(fills) if global_count else sum(
                    (e.get('binding_id') or e.get('runtime_binding_id')) == bid for e in fills
                )
                if count > available:
                    return incomplete('paper_account_committed_fill_history_gap')
            ordered = sorted(fills, key=lambda e: (
                datetime.fromisoformat(e['created_at'].replace('Z', '+00:00')).astimezone(timezone.utc), e['event_id']))
            result = {
                'complete': True,
                'initial_cash': replay._initial_cash,
                'events': ordered,
                'paper_account': identity,
                'binding_lineage': ids,
                'bindings': lineage,
            }
            if pnl_snapshots:
                result['pnl_snapshots'] = pnl_snapshots
            if ordered_corporate_actions:
                result['corporate_actions'] = ordered_corporate_actions
            return result
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            reason = str(exc) if str(exc).startswith('paper_account_') else 'paper_account_history_unreadable'
            return incomplete(reason)
        except TimeoutError:
            return incomplete('paper_account_history_deadline')
        except Exception as exc:  # durable source failure must not fall back to retained rows
            error_class = type(exc).__name__
            self._log_durable_history_read_failure(
                tenant_id=tenant_id or 'unknown',
                binding_id=current_binding_id or 'unknown',
                lineage_length=lineage_length,
                error_class=error_class,
                exc=exc,
            )
            return {
                'complete': False,
                'reason': 'paper_account_durable_history_read_failed',
                'error_class': error_class,
            }

    def retained_paper_fill_events(
        self,
        *,
        tenant_id: Optional[str] = None,
        runtime_id: Optional[str] = None,
        binding_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_lfc: set[int] = set()

        def _lfc(ev: dict[str, Any]) -> Optional[int]:
            meta = ev.get("metadata") if isinstance(ev.get("metadata"), dict) else {}
            v = meta.get("ledger_fill_count")
            return v if isinstance(v, int) and not isinstance(v, bool) and v >= 1 else None

        def _add(ev: dict[str, Any]) -> None:
            eid = str(ev.get("event_id") or "").strip()
            if eid and eid in seen_ids:
                return
            lfc = _lfc(ev)
            if lfc is not None and lfc in seen_lfc:
                return
            if eid:
                seen_ids.add(eid)
            if lfc is not None:
                seen_lfc.add(lfc)
            out.append(ev)

        retained = getattr(self._retained_store, "retained_paper_fill_events", None)
        if callable(retained):
            for ev in retained(tenant_id=tenant_id, runtime_id=runtime_id, binding_id=binding_id):
                if isinstance(ev, dict):
                    _add(ev)

        bid = str(binding_id or "").strip()
        tid = str(tenant_id or "").strip()
        rid = str(runtime_id or "").strip()
        if self._binding_events is None or not (bid and tid and rid):
            return out
        paged = getattr(self._binding_events, "paper_fills", None)
        rows: list[dict[str, Any]] = []
        try:
            if callable(paged):
                # Event-type filtering happens in SQL before paging, so newer non-fill events
                # can never hide committed fills. Bounded; truncation leaves a ledger gap -> unknown.
                for page_no in range(self._MAX_FILL_PAGES):
                    page = list(paged(bid, tenant_id=tid, limit=self._FILL_PAGE_SIZE, offset=page_no * self._FILL_PAGE_SIZE) or [])
                    rows.extend(page)
                    if len(page) < self._FILL_PAGE_SIZE:
                        break
            else:
                rows = self._binding_events(bid, tenant_id=tid, limit=100)
        except Exception as exc:  # noqa: BLE001 - history stays unknown on read failure
            log.warning("canonical fill history read failed for binding_id=%s: %s", bid, exc)
            return out
        for ev in rows or []:
            if not isinstance(ev, dict) or ev.get("event_type") != "paper_fill_simulated":
                continue
            meta = ev.get("metadata") if isinstance(ev.get("metadata"), dict) else {}
            if str(ev.get("runtime_id") or meta.get("runtime_id") or "").strip() != rid:
                continue
            ev_tid = str(ev.get("tenant_id") or meta.get("tenant_id") or "").strip()
            if ev_tid != tid:
                continue
            b1 = str(ev.get("binding_id") or "").strip()
            b2 = str(ev.get("runtime_binding_id") or meta.get("binding_id") or "").strip()
            if (b1 and b1 != bid) or (b2 and b2 != bid) or not (b1 or b2):
                continue
            _add(ev)
        return out


# ---------------------------------------------------------------------------
# Main service
# ---------------------------------------------------------------------------


class TelemetryIngestService:
    """
    Main telemetry ingest service with shock absorption.

    Usage:
        service = TelemetryIngestService(
            schema_path="services/telemetry/telemetry_event.schema.json",
            storage_dir="/tmp/telemetry_spill",
            binding_store=runtime_manager_service,  # for production
            write_fn=build_postgres_write_fn(dsn=os.environ["TELEMETRY_DB_DSN"]),
        )
        await service.start()

        # Ingest events
        await service.ingest(event_dict)

        # Shutdown
        await service.stop()
    """

    def __init__(
        self,
        schema_path: Optional[str] = None,
        storage_dir: Optional[str] = None,
        buffer_backend: str = "memory",
        buffer: Optional[DurableBuffer] = None,
        buffer_maxsize: int = 100_000,
        buffer_redis_url: str = "redis://localhost:6379/0",
        buffer_nats_url: str = "nats://localhost:4222",
        buffer_stream_name: str = "PANTHEON_TELEMETRY_INGEST",
        buffer_subject: str = "pantheon.telemetry.ingest",
        buffer_durable_name: str = "telemetry-postgres-writer",
        batch_size: int = 500,
        batch_interval: float = 1.0,
        max_retries: int = 5,
        dlq_spill_path: Optional[str] = None,
        dlq_incident_threshold: int = 100,
        write_fn: Optional[Callable[[list[dict[str, Any]]], Coroutine[Any, Any, WriteResult]]] = None,
        schema: Optional[dict[str, Any]] = None,
        binding_store: Optional[RuntimeBindingProtocol] = None,
        runtime_summary_store: Optional[RuntimeSummaryProjectionStore] = None,
        trade_episode_projection_store: Optional[TradeEpisodeProjectionStore] = None,
        lineage_write_store: Optional[Any] = None,
        dedup_max_size: int = 500_000,
        replay_dlq_on_start: bool = False,
        dlq_replay_tag_filter: Optional[str] = None,
        infrastructure_health_ledger_path: Optional[str] = None,
        infrastructure_health_lease_seconds: Optional[float] = None,
        infrastructure_health_dedupe_horizon_seconds: Optional[float] = None,
        dlq_retention_seconds: Optional[float] = None,
        event_reader: Optional[Callable[[str], Optional[dict[str, Any]]]] = None,
    ):
        """
        Parameters
        ----------
        schema_path : str, optional
            Path to telemetry_event.schema.json for validation.
        storage_dir : str, optional
            Directory for spill files (DLQ, emergency buffer).
        buffer_backend : str
            "jetstream" (deployed default), "redis", or explicit test-only
            "memory".
        buffer : DurableBuffer, optional
            Pre-built buffer instance used instead of the ``buffer_backend``
            factory. This is an in-process wiring seam for tests and embedders
            that supply their own broker adapter; it is deliberately not
            reachable from configuration, and it grants no durability of its
            own. Infrastructure health admission trusts ``is_durable()`` alone,
            so injecting a volatile buffer here still fails closed.
        buffer_maxsize : int
            Max events in buffer before backpressure.
        buffer_redis_url : str
            Redis URL (only used if buffer_backend="redis").
        buffer_nats_url : str
            NATS URL (only used if buffer_backend="jetstream").
        batch_size : int
            Max events per write batch.
        batch_interval : float
            Max seconds before flushing a partial batch.
        max_retries : int
            Max retries for transient write failures.
        dlq_spill_path : str, optional
            Path to DLQ JSONL spill file.
        dlq_incident_threshold : int
            DLQ entries before incident alert fires.
        write_fn : async callable, optional
            Custom write function.  If None, uses a memory-only test sink.
            For production, use build_postgres_write_fn().
        schema : dict, optional
            Pre-loaded schema dict (alternative to schema_path).
        binding_store : RuntimeBindingProtocol, optional
            Authoritative RuntimeBinding store for evidence cross-validation.
            When provided, binding_id is resolved and all identity fields plus
            temporal window are verified against the canonical binding record.
            When absent, only field-presence and enum checks are applied.
        runtime_summary_store : RuntimeSummaryProjectionStore, optional
            Telemetry-owned read model updated after validated paper telemetry
            is accepted, used by the BFF runtime-state surfaces.
        lineage_write_store : LineageReadService, optional
            LIN-003 live lineage write path. When provided, every accepted
            event (and its resolved RuntimeBinding, if not already a graph
            node) is admitted into this lineage graph immediately, so the
            deployed lineage read surface resolves newly-ingested events
            without waiting for a static corpus reload. Failures here are
            logged and never fail the ingest call.
        dedup_max_size : int
            Maximum number of event_ids tracked for idempotent deduplication.
            When exceeded, the oldest half of tracked IDs are evicted.
        replay_dlq_on_start : bool
            If True, load persisted DLQ spill entries and replay safe write
            failures after the writer starts. Validation-failure entries remain
            blocked by replay_dlq() policy.
        infrastructure_health_dedupe_horizon_seconds : float, optional
            Admission ledger dedupe horizon (default 24h).
        dlq_retention_seconds : float, optional
            Age cap for DLQ spill entries startup replay cannot retry (default 7d).
        dlq_replay_tag_filter : str, optional
            Optional explicit tag filter for startup replay. When None, startup
            replay uses the safe default write-failure tag set.
        infrastructure_health_ledger_path : str, optional
            Path to the durable infrastructure health admission ledger. Defaults
            to ``<storage_dir>/infrastructure_health_admissions.jsonl``. When no
            path can be resolved, infrastructure health ingestion fails closed
            rather than admitting events it cannot deduplicate durably.
        infrastructure_health_lease_seconds : float, optional
            Lease held by one infrastructure health admission reservation before
            another caller may recover it. It must exceed the worst-case durable
            enqueue latency; a crashed owner's claim becomes recoverable only
            after it expires.
        """
        # Schema
        self._schema: Optional[dict[str, Any]] = schema
        self._schema_path = schema_path
        self._infrastructure_health_schema: Optional[dict[str, Any]] = None
        self._trade_journal_schema: Optional[dict[str, Any]] = None
        self._trade_journal_schema_path = str(Path(schema_path).parent / "trade_journal_event.schema.json") if schema_path else None
        if self._schema_path and not self._schema:
            self._load_schema()
        self._infrastructure_health_schema = self._extract_infrastructure_health_schema()

        # Buffer
        if buffer is not None:
            self._buffer: DurableBuffer = buffer
        else:
            buffer_kwargs: dict[str, Any] = {"maxsize": buffer_maxsize}
            if buffer_backend == "redis":
                buffer_kwargs["redis_url"] = buffer_redis_url
            elif buffer_backend in {"jetstream", "nats", "nats_jetstream"}:
                buffer_kwargs.update(
                    {
                        "nats_url": buffer_nats_url,
                        "stream_name": buffer_stream_name,
                        "subject": buffer_subject,
                        "durable_name": buffer_durable_name,
                    }
                )
            self._buffer = create_buffer(backend=buffer_backend, **buffer_kwargs)

        # Dead-letter queue
        dlq_spill = dlq_spill_path
        if not dlq_spill and storage_dir:
            dlq_spill = str(Path(storage_dir) / "dead_letter.jsonl")
        # Entries startup replay may still retry are exempt from the age cap.
        dlq_replayable_tags = tuple(
            dict.fromkeys(
                _WRITE_FAILURE_TAGS
                + ((dlq_replay_tag_filter,) if dlq_replay_tag_filter else ())
            )
        )
        self._dlq = RetainedDeadLetterQueue(
            spill_path=dlq_spill,
            incident_threshold=dlq_incident_threshold,
            retention_seconds=(
                dlq_retention_seconds
                if dlq_retention_seconds is not None
                else RetainedDeadLetterQueue.DEFAULT_RETENTION_SECONDS
            ),
            replayable_tags=dlq_replayable_tags,
        )

        # Backpressure controller
        self._backpressure = BackpressureController(
            max_concurrency=8,
            default_concurrency=4,
            min_concurrency=1,
        )
        self._backpressure.set_buffer_utilization_fn(
            lambda: self._buffer.size() / buffer_maxsize if buffer_maxsize else 0.0
        )

        # RuntimeBinding store for authoritative evidence cross-validation
        self._binding_store = binding_store
        self._runtime_summary_store = runtime_summary_store
        self._trade_episode_projection_store = trade_episode_projection_store
        if (
            self._runtime_summary_store is not None
            and self._trade_episode_projection_store is not None
            and hasattr(self._runtime_summary_store, "backfill_open_position_costs")
        ):
            self._runtime_summary_store.backfill_open_position_costs(
                self._trade_episode_projection_store
            )
        self._lineage_write_store = lineage_write_store
        self._event_reader = event_reader

        # Write function
        self._write_fn = write_fn or self._default_write_fn

        # Batch writer
        self._writer = AsyncBatchWriter(
            buffer=self._buffer,
            write_fn=self._write_fn,
            dead_letter_queue=self._dlq,
            backpressure=self._backpressure,
            batch_size=batch_size,
            batch_interval=batch_interval,
            max_retries=max_retries,
        )

        # Idempotent deduplication by event_id
        self._seen_event_ids: dict[str, dict[str, Any]] = {}
        self._event_locks: dict[str, list[Any]] = {}
        self._dedup_max_size = dedup_max_size

        # Durable infrastructure health admission ledger. Unlike the in-process
        # dedup set above, this survives restart and is shared between replicas
        # that mount the same telemetry storage directory.
        ledger_path = infrastructure_health_ledger_path
        if not ledger_path and storage_dir:
            ledger_path = str(Path(storage_dir) / INFRASTRUCTURE_HEALTH_LEDGER_FILENAME)
        self._infrastructure_health_ledger: Optional[InfrastructureHealthAdmissionLedger] = None
        if ledger_path:
            try:
                self._infrastructure_health_ledger = InfrastructureHealthAdmissionLedger(
                    ledger_path,
                    lease_seconds=(
                        infrastructure_health_lease_seconds
                        if infrastructure_health_lease_seconds is not None
                        else InfrastructureHealthAdmissionLedger.DEFAULT_LEASE_SECONDS
                    ),
                    dedupe_horizon_seconds=(
                        infrastructure_health_dedupe_horizon_seconds
                        if infrastructure_health_dedupe_horizon_seconds is not None
                        else InfrastructureHealthAdmissionLedger.DEFAULT_DEDUPE_HORIZON_SECONDS
                    ),
                )
            except OSError as exc:
                log.error(
                    "Infrastructure health admission ledger unavailable at %s: %s",
                    ledger_path,
                    exc,
                )
        else:
            log.warning(
                "No telemetry storage directory configured — infrastructure health "
                "ingestion will fail closed without a durable admission ledger"
            )
        self._infrastructure_health_admitted = 0
        self._infrastructure_health_duplicates = 0
        self._infrastructure_health_conflicts = 0
        self._infrastructure_health_in_flight = 0
        self._infrastructure_health_fenced = 0
        self._infrastructure_health_non_durable = 0
        self._infrastructure_health_rejected = 0

        # State
        self._started = False
        self._total_ingested = 0
        self._total_rejected = 0
        self._total_duplicates = 0
        self._start_time: Optional[float] = None
        self._dlq_loaded_from_spill = False
        self._dlq_loaded_from_spill_count = 0
        self._replay_dlq_on_start = replay_dlq_on_start
        self._dlq_replay_tag_filter = dlq_replay_tag_filter
        self._startup_dlq_replay_count = 0

    def _load_schema(self) -> None:
        """Load JSON schemas from file."""
        for path_val, attr, name in (
            (self._schema_path, "_schema", "telemetry"),
            (self._trade_journal_schema_path, "_trade_journal_schema", "trade journal"),
        ):
            if path_val and Path(path_val).exists():
                try:
                    with open(path_val, "r", encoding="utf-8") as f:
                        setattr(self, attr, json.load(f))
                    log.info("Loaded %s schema from %s", name, path_val)
                except Exception as e:
                    log.warning("Failed to load %s schema: %s", name, e)
                    setattr(self, attr, None)

    def _extract_infrastructure_health_schema(self) -> Optional[dict[str, Any]]:
        """Return the standalone non-trading infrastructure health schema."""
        if not isinstance(self._schema, dict):
            return None
        definitions = self._schema.get("definitions")
        if not isinstance(definitions, dict):
            return None
        infrastructure = definitions.get(INFRASTRUCTURE_HEALTH_SCHEMA_DEFINITION)
        if not isinstance(infrastructure, dict):
            log.warning(
                "Telemetry schema has no %s definition — infrastructure health "
                "ingestion will fail closed",
                INFRASTRUCTURE_HEALTH_SCHEMA_DEFINITION,
            )
            return None
        return infrastructure

    def _validate_event(self, event: dict[str, Any]) -> tuple[bool, Optional[str]]:
        """
        Validate event against schema.

        Returns (valid, error_message).
        """
        event_type = event.get("event_type")
        if event_type == INFRASTRUCTURE_HEALTH_EVENT_TYPE:
            # Infrastructure health has its own authority, its own schema, and
            # its own route. It must never reach the trading ingest path, where
            # there is no RuntimeBinding to validate it against.
            return False, (
                "infrastructure_health events must be admitted through the "
                "infrastructure health authority, not the trading telemetry path"
            )
        schema = self._trade_journal_schema if event_type in TRADE_JOURNAL_EVENT_TYPES else self._schema
        if not schema:
            return (False, "Telemetry schema is unavailable") if self._schema_path else (True, None)
        try:
            jsonschema.validate(instance=event, schema=schema)
            return True, None
        except jsonschema.ValidationError as e:
            return False, e.message
        except jsonschema.SchemaError as e:
            return False, f"Schema error: {e.message}"

    def _validate_evidence_contract(
        self, event: dict[str, Any]
    ) -> tuple[bool, Optional[str], Optional[Any]]:
        """
        Validate TEL-001A evidence contract (E-1 through E-6).

        When a binding_store is configured, binding_id is resolved against the
        authoritative RuntimeBinding record and all identity fields plus the
        temporal window are cross-checked.

        Returns (valid, error_message, binding). ``binding`` is the resolved
        RuntimeBinding record (or None) so callers with a lineage_write_store
        (LIN-003) can admit it without a second authoritative lookup.
        """
        event_type = event.get("event_type")
        if event_type in TRADE_JOURNAL_EVENT_TYPES:
            return True, None, None
        if event_type == TRADE_JOURNEY_FIXTURE_EVENT_TYPE:
            metadata = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
            envelope = (
                event.get("correlation_envelope")
                if isinstance(event.get("correlation_envelope"), dict)
                else {}
            )
            fixture_enabled = (
                os.getenv("PANTHEON_TJ_E2E_FIXTURE_INGEST_ENABLED", "").lower()
                == "true"
            )
            if not fixture_enabled:
                return False, "Trade Journey dev fixture ingest is disabled", None
            if (
                metadata.get("fixture_schema_version")
                != TRADE_JOURNEY_FIXTURE_SCHEMA_VERSION
                or metadata.get("fixture_source") != TRADE_JOURNEY_FIXTURE_SOURCE
                or metadata.get("fixture_scope") != "dev-only"
                or envelope.get("tenant_id") != TRADE_JOURNEY_FIXTURE_TENANT
            ):
                return False, "Trade Journey dev fixture scope is invalid", None

        # E-1: Minimal binding identity (field presence)
        binding_id = event.get("binding_id")
        if not binding_id:
            return False, "Missing binding_id (Evidence E-1)", None

        required_identity = ["runtime_id", "capital_pool_id", "artifact_id", "artifact_version"]
        missing = [f for f in required_identity if not event.get(f)]
        if missing:
            return False, f"Missing binding identity fields: {missing} (Evidence E-1)", None

        # E-2: Deployment stage and execution mode proof (field presence + enum)
        deployment_stage = event.get("deployment_stage")
        if not deployment_stage or deployment_stage not in ("paper", "canary", "live", "frozen"):
            return False, f"Invalid deployment_stage: {deployment_stage} (Evidence E-2)", None
        execution_mode = event.get("execution_mode")
        if not execution_mode or execution_mode not in ("paper", "canary", "live", "frozen"):
            return False, f"Invalid execution_mode: {execution_mode} (Evidence E-2)", None
        if execution_mode != deployment_stage:
            return False, (
                f"execution_mode/deployment_stage mismatch: execution_mode {execution_mode!r} must match deployment_stage "
                f"{deployment_stage!r} (Evidence E-2)"
            ), None

        # E-3: Governance admissibility
        if not event.get("plan_id") or not event.get("persona_capital_binding_id"):
            return False, "Missing governance admissibility fields (Evidence E-3)", None

        # E-5: Rollback lineage consistency
        rollback_parent = event.get("rollback_parent")
        rollback_action_type = event.get("rollback_action_type")
        if (rollback_parent is not None) != (rollback_action_type is not None):
            return False, "rollback_parent and rollback_action_type must both be set or both absent (Evidence E-5)", None

        # --- RuntimeBinding authoritative cross-validation (requires binding_store) ---
        if self._binding_store is not None:
            binding = self._binding_store.get_binding(binding_id)
            if binding is None:
                return False, (
                    f"binding_id {binding_id!r} not found in RuntimeBinding store — "
                    f"event cannot be attributed to an authoritative binding (Evidence E-1)"
                ), None

            # E-1 cross-check: all identity fields must match the canonical binding
            identity_fields = (
                "runtime_id",
                "capital_pool_id",
                "artifact_id",
                "artifact_version",
                "plan_id",
                "persona_capital_binding_id",
            )
            mismatches = []
            for field_name in identity_fields:
                event_val = event.get(field_name)
                binding_val = getattr(binding, field_name, None)
                if event_val != binding_val:
                    mismatches.append(
                        f"{field_name}: event={event_val!r} binding={binding_val!r}"
                    )
            if mismatches:
                return False, (
                    f"RuntimeBinding identity mismatch for {binding_id!r}: "
                    f"{'; '.join(mismatches)} (Evidence E-1)"
                ), None

            # E-2 cross-check: deployment_stage must equal binding.deployment_mode
            binding_mode = getattr(binding, "deployment_mode", None)
            if deployment_stage != binding_mode:
                return False, (
                    f"deployment_stage {deployment_stage!r} does not match binding "
                    f"deployment_mode {binding_mode!r} (Evidence E-2)"
                ), None
            binding_execution_mode = getattr(binding, "execution_mode", None) or binding_mode
            if execution_mode != binding_execution_mode:
                return False, (
                    f"execution_mode {execution_mode!r} does not match binding "
                    f"execution_mode {binding_execution_mode!r} (Evidence E-2)"
                ), None

            # E-4: Temporal window — event.created_at must fall within
            # [binding.effective_at, binding.retired_at]
            event_ts = event.get("created_at")
            effective_at = getattr(binding, "effective_at", None)
            retired_at = getattr(binding, "retired_at", None)

            # Use the canonical writer's UTC rules without changing raw rows
            # or the diagnostic values below. Only an absent retirement is open.
            instants = {}
            for field_name, raw_stamp in (
                ("created_at", event_ts),
                ("effective_at", effective_at),
                ("retired_at", retired_at),
            ):
                if field_name == "retired_at" and raw_stamp is None:
                    instants[field_name] = None
                    continue
                try:
                    instants[field_name] = _coerce_postgres_created_at(raw_stamp)
                except (ValueError, TypeError, OverflowError):
                    return False, (
                        f"Invalid temporal timestamp {field_name} {raw_stamp!r} "
                        f"(Evidence E-4)"
                    ), None

            if instants["created_at"] < instants["effective_at"]:
                return False, (
                    f"Event created_at {event_ts!r} precedes binding effective_at "
                    f"{effective_at!r} — temporal violation (Evidence E-4)"
                ), None
            if instants["retired_at"] is not None and instants["created_at"] > instants["retired_at"]:
                return False, (
                    f"Event created_at {event_ts!r} is after binding retired_at "
                    f"{retired_at!r} — temporal violation (Evidence E-4)"
                ), None

            return True, None, binding

        return True, None, None

    async def _put_to_buffer(
        self,
        event: dict[str, Any],
        *,
        timeout: Optional[float] = None,
        replay_key: Optional[str] = None,
    ) -> PutResult:
        if replay_key is not None:
            try:
                raw = await self._buffer.put(
                    event,
                    timeout=timeout,
                    replay_key=replay_key,  # type: ignore[call-arg]
                )
            except TypeError:
                raw = await self._buffer.put(event, timeout=timeout)
        else:
            raw = await self._buffer.put(event, timeout=timeout)
        if isinstance(raw, PutResult):
            return raw
        accepted = bool(raw)
        duplicate = bool(getattr(raw, "duplicate", False))
        enqueued = bool(getattr(raw, "enqueued", accepted and not duplicate))
        return PutResult(
            accepted=accepted,
            enqueued=enqueued,
            duplicate=duplicate,
            receipt_id=getattr(raw, "receipt_id", None),
        )

    async def ingest(self, event: dict[str, Any], timeout: Optional[float] = None) -> bool:
        """
        Ingest a single telemetry event.

        Flow:
        0. Idempotent deduplication by event_id
        1. Schema validation
        2. Evidence contract validation (TEL-001A E-1 through E-6)
           — includes RuntimeBinding authoritative lookup when binding_store is set
        3. Push to durable buffer
        4. Backpressure: if buffer full, overflow to DLQ

        Parameters
        ----------
        event : dict
            Telemetry event envelope.
        timeout : float, optional
            Timeout for buffer put operation.

        Returns
        -------
        bool
            True if event was enqueued successfully (or was a known duplicate).
        """
        outcome = await self._ingest_event(event, timeout=timeout)
        return bool(outcome.accepted)

    async def _ingest_event(
        self,
        event: dict[str, Any],
        timeout: Optional[float] = None,
        *,
        replay_key: Optional[str] = None,
    ) -> PutResult:
        # 0. Idempotent deduplication — prevent the same event_id from being
        #    counted or written more than once within this service instance.
        event_id = event.get("event_id")
        lock: Optional[asyncio.Lock] = None
        acquired = False
        try:
            if event_id:
                if event_id not in self._event_locks:
                    self._event_locks[event_id] = [asyncio.Lock(), 0]
                entry = self._event_locks[event_id]
                entry[1] += 1
                lock = entry[0]
                await lock.acquire()
                acquired = True
            if event_id and event_id in self._seen_event_ids:
                # 0.a. Validate schema on duplicate retry
                valid_schema, schema_err = self._validate_event(event)
                if not valid_schema:
                    self._total_rejected += 1
                    self._dlq.reject(
                        event=event,
                        tags=[TAG_SCHEMA_VIOLATION],
                        reason=f"Schema validation failed on duplicate retry: {schema_err}",
                    )
                    log.warning(f"Ingest duplicate retry rejected (schema): {schema_err}")
                    return PutResult(accepted=False)

                # 0.b. Validate evidence contract on duplicate retry
                valid_ev, ev_err, resolved_binding = await asyncio.to_thread(
                    self._validate_evidence_contract, event
                )
                if not valid_ev:
                    err_lower = ev_err.lower()
                    if "temporal" in err_lower or "effective_at" in err_lower or "retired_at" in err_lower:
                        tag = TAG_TEMPORAL_VIOLATION
                    elif "binding" in err_lower or "mismatch" in err_lower or "not found" in err_lower:
                        tag = TAG_BINDING_MISMATCH
                    else:
                        tag = TAG_SCHEMA_VIOLATION

                    self._total_rejected += 1
                    self._dlq.reject(
                        event=event,
                        tags=[tag],
                        reason=f"Evidence contract violation on duplicate retry: {ev_err}",
                    )
                    log.warning(f"Ingest duplicate retry rejected (evidence): {ev_err}")
                    return PutResult(accepted=False)

                # 0.c. Reject same-ID content mismatch
                original_event = self._seen_event_ids[event_id]
                mismatch = False
                for k in (set(event.keys()) | set(original_event.keys())):
                    if event.get(k) != original_event.get(k):
                        mismatch = True
                        break
                if mismatch:
                    self._total_rejected += 1
                    self._dlq.reject(
                        event=event,
                        tags=[TAG_SCHEMA_VIOLATION],
                        reason=f"Content mismatch for duplicate event_id={event_id}",
                    )
                    log.warning(f"Ingest duplicate retry rejected (content mismatch for event_id={event_id})")
                    return PutResult(accepted=False)

                self._total_duplicates += 1
                log.debug(f"Ingest skipped (duplicate event_id): {event_id}")
                if self._lineage_write_store is not None:
                    try:
                        # Lineage repair must use the immutable originally accepted payload
                        self._lineage_write_store.admit_telemetry_event(original_event, resolved_binding)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("Lineage live-write admission failed for duplicate event %s: %s", event_id, exc)
                return PutResult(accepted=True, enqueued=False, duplicate=True)

            # 1. Schema validation
            valid, error_msg = self._validate_event(event)
            if not valid:
                self._total_rejected += 1
                self._dlq.reject(
                    event=event,
                    tags=[TAG_SCHEMA_VIOLATION],
                    reason=f"Schema validation failed: {error_msg}",
                )
                log.warning(f"Ingest rejected (schema): {error_msg}")
                return PutResult(accepted=False)

            # 2. Evidence contract validation (field presence + RuntimeBinding cross-check)
            valid, error_msg, resolved_binding = await asyncio.to_thread(
                self._validate_evidence_contract, event
            )
            if not valid:
                # Classify the tag based on the error type
                err_lower = error_msg.lower()
                if "temporal" in err_lower or "effective_at" in err_lower or "retired_at" in err_lower:
                    tag = TAG_TEMPORAL_VIOLATION
                elif "binding" in err_lower or "mismatch" in err_lower or "not found" in err_lower:
                    tag = TAG_BINDING_MISMATCH
                else:
                    tag = TAG_SCHEMA_VIOLATION

                self._total_rejected += 1
                self._dlq.reject(
                    event=event,
                    tags=[tag],
                    reason=f"Evidence contract violation: {error_msg}",
                )
                log.warning(f"Ingest rejected (evidence): {error_msg}")
                return PutResult(accepted=False)

            # 3. Push to durable buffer
            put_result = await self._put_to_buffer(
                event,
                timeout=timeout,
                replay_key=replay_key,
            )
            if not put_result.accepted:
                self._total_rejected += 1
                self._dlq.reject(
                    event=event,
                    tags=[TAG_BUFFER_OVERFLOW],
                    reason="Buffer full — backpressure overflow to DLQ",
                )
                log.warning("Ingest rejected (buffer overflow): buffer at capacity")
                return PutResult(accepted=False)

            # Track event_id for idempotent dedup after successful enqueue
            if event_id:
                # Keep an immutable snapshot so producer-side mutation cannot turn
                # a conflicting retry into an apparent exact duplicate.
                self._seen_event_ids[event_id] = copy.deepcopy(event)
                # Evict oldest half when the dedup set exceeds its size limit
                if len(self._seen_event_ids) > self._dedup_max_size:
                    evict = list(self._seen_event_ids.keys())[: self._dedup_max_size // 2]
                    for eid in evict:
                        self._seen_event_ids.pop(eid, None)

            if put_result.duplicate or not put_result.enqueued:
                self._total_duplicates += 1
                log.debug("Ingest deduplicated by broker receipt: %s", event_id)
                if self._lineage_write_store is not None:
                    try:
                        self._lineage_write_store.admit_telemetry_event(event, resolved_binding)
                    except Exception as exc:  # noqa: BLE001
                        log.warning(
                            "Lineage live-write admission failed for duplicate event %s: %s",
                            event_id,
                            exc,
                        )
                return put_result

            self._total_ingested += 1
            if self._runtime_summary_store is not None:
                try:
                    self._runtime_summary_store.project_event(event)
                except Exception as exc:  # noqa: BLE001
                    log.warning("Runtime summary projection failed for event %s: %s", event_id, exc)

            if self._lineage_write_store is not None:
                try:
                    self._lineage_write_store.admit_telemetry_event(event, resolved_binding)
                except Exception as exc:  # noqa: BLE001
                    log.warning("Lineage live-write admission failed for event %s: %s", event_id, exc)

            if self._trade_episode_projection_store is not None:
                has_episode = (
                    event.get("trade_episode_id")
                    or event.get("payload", {}).get("trade_episode_id")
                    or event.get("metadata", {}).get("trade_episode_id")
                )
                if has_episode:
                    try:
                        self._trade_episode_projection_store.project_event(event)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("Trade episode projection failed for event %s: %s", event_id, exc)
            return put_result
        finally:
            if lock is not None and event_id:
                if acquired:
                    lock.release()
                entry = self._event_locks.get(event_id)
                if entry is not None:
                    entry[1] -= 1
                    if entry[1] <= 0:
                        self._event_locks.pop(event_id, None)

    async def ingest_batch(self, events: list[dict[str, Any]]) -> dict[str, int]:
        """
        Ingest a batch of events.

        Returns dict with keys: ingested, rejected
        """
        ingested = 0
        rejected = 0
        for event in events:
            if await self.ingest(event):
                ingested += 1
            else:
                rejected += 1
        return {"ingested": ingested, "rejected": rejected}

    # -- Non-trading infrastructure health admission --

    @staticmethod
    def _forbidden_binding_fields(value: Any) -> list[str]:
        """Return every RuntimeBinding evidence key present at any depth.

        "At any depth" is literal. The traversal is iterative over an explicit
        stack, so it has no depth ceiling of its own and cannot exhaust the
        interpreter stack on a deeply nested payload. An earlier revision
        recursed and gave up past depth 8 by returning no findings, which made
        the contract false in the one direction that matters: a ``binding_id``
        nested deeper than the cap was silently admitted rather than rejected.
        A scan that cannot see the whole payload must never answer "clean".

        Containers are tracked by identity so a payload that reuses or
        self-references an object terminates instead of looping. Re-visiting is
        skipped only after that object's keys have already been collected, so
        the returned key set is unaffected.
        """
        found: list[str] = []
        visited: set[int] = set()
        stack: list[Any] = [value]
        while stack:
            current = stack.pop()
            if isinstance(current, Mapping):
                if id(current) in visited:
                    continue
                visited.add(id(current))
                for key, item in current.items():
                    if str(key) in RUNTIME_BINDING_EVIDENCE_FIELDS:
                        found.append(str(key))
                    stack.append(item)
            elif isinstance(current, (list, tuple, set, frozenset)):
                if id(current) in visited:
                    continue
                visited.add(id(current))
                stack.extend(current)
        return found

    def _buffer_durability_defect(self) -> Optional[str]:
        """Return why the configured buffer cannot back an admission, or None.

        Infrastructure health admission is authoritative: a 202 plus a committed
        ledger receipt is a promise that the event survives this process. A
        volatile buffer cannot keep that promise — a crash erases the only copy
        of the event while the committed receipt makes every later producer
        retry an idempotent ``duplicate``, so the observation is permanently
        lost with no error anywhere. The buffer's own ``is_durable()`` is the
        single authority here; there is no configuration, environment variable,
        or event field that can assert durability on a backend's behalf.
        """

        buffer = self._buffer
        is_durable = getattr(buffer, "is_durable", None)
        if not callable(is_durable):
            return (
                f"Configured telemetry buffer {type(buffer).__name__!r} does not "
                "implement the durable broker contract"
            )
        try:
            durable = bool(is_durable())
        except Exception as exc:  # noqa: BLE001 - an unprovable buffer is not durable
            return (
                f"Configured telemetry buffer {type(buffer).__name__!r} could not "
                f"prove durability: {exc}"
            )
        if not durable:
            return (
                f"Configured telemetry buffer {type(buffer).__name__!r} is volatile; "
                "infrastructure health admission requires a durable broker so an "
                "admitted event survives process crash, restart, and replica failover"
            )
        return None

    def _reject_infrastructure_health(
        self,
        event: dict[str, Any],
        code: str,
        message: str,
        *,
        tag: str = TAG_SCHEMA_VIOLATION,
        dead_letter: bool = True,
    ) -> dict[str, Any]:
        self._infrastructure_health_rejected += 1
        if dead_letter:
            self._dlq.reject(
                event=event,
                tags=[tag],
                reason=f"{code}: {message}",
            )
        log.warning("Infrastructure health ingest rejected (%s): %s", code, message)
        return {
            "status": "rejected",
            "code": code,
            "message": message,
            "event_id": str(event.get("event_id") or ""),
        }

    async def ingest_infrastructure_health(
        self,
        event: dict[str, Any],
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        """Admit one non-trading infrastructure health event.

        The caller must already have been authenticated and tenant/producer
        bound by the infrastructure health authority in ``services.telemetry.auth``.

        Flow
        ----
        1. Reject anything that is not an infrastructure_health event.
        2. Reject any RuntimeBinding evidence field at any depth — an
           infrastructure producer must never be able to present, invent, or
           spoof trading binding identity.
        3. Validate against the authoritative non-trading schema. Fail closed
           when that schema or its validator is unavailable.
        4. Fail closed *before* any reservation when the configured buffer is
           not a durable broker, so no volatile enqueue can ever be recorded as
           an admitted event.
        5. Take a leased, fenced reservation on the stable event_id in the
           durable admission ledger. A live reservation held by another attempt
           is answered as retryable, never as success.
        6. Enqueue for durable persistence, re-check durability, then commit the
           reservation. A failed enqueue releases it so the producer's retry
           still works.

        Only a committed reservation — one backed by a durable enqueue receipt —
        makes a later retry an idempotent ``duplicate``.

        Returns a result dict with ``status`` of ``accepted``, ``duplicate``, or
        ``rejected``; rejections carry a stable ``code``.
        """
        if event.get("event_type") != INFRASTRUCTURE_HEALTH_EVENT_TYPE:
            return self._reject_infrastructure_health(
                event,
                "INFRA_EVENT_TYPE_INVALID",
                f"event_type must be {INFRASTRUCTURE_HEALTH_EVENT_TYPE!r}",
            )

        forbidden = list(dict.fromkeys(self._forbidden_binding_fields(event)))
        if forbidden:
            return self._reject_infrastructure_health(
                event,
                "INFRA_BINDING_FIELD_FORBIDDEN",
                (
                    "infrastructure health telemetry must not carry RuntimeBinding "
                    f"evidence fields: {forbidden}"
                ),
                tag=TAG_BINDING_MISMATCH,
            )

        if self._infrastructure_health_schema is None:
            return self._reject_infrastructure_health(
                event,
                "INFRA_SCHEMA_UNAVAILABLE",
                "Authoritative infrastructure health schema is not loaded",
                dead_letter=False,
            )
        try:
            jsonschema.validate(
                instance=event,
                schema=self._infrastructure_health_schema,
            )
        except jsonschema.ValidationError as exc:
            return self._reject_infrastructure_health(
                event,
                "INFRA_SCHEMA_VIOLATION",
                exc.message,
            )
        except jsonschema.SchemaError as exc:
            return self._reject_infrastructure_health(
                event,
                "INFRA_SCHEMA_UNAVAILABLE",
                f"Schema error: {exc.message}",
                dead_letter=False,
            )

        event_id = str(event.get("event_id") or "").strip()
        if not event_id:
            return self._reject_infrastructure_health(
                event,
                "INFRA_EVENT_ID_REQUIRED",
                "infrastructure health telemetry requires a stable event_id",
            )

        # Durability is checked before the reservation, not after the enqueue.
        # A reservation taken against a volatile buffer could still be committed
        # by this attempt, and a committed receipt is irreversible: it turns
        # every later retry of a lost event into a successful duplicate.
        durability_defect = self._buffer_durability_defect()
        if durability_defect is not None:
            self._infrastructure_health_non_durable += 1
            return self._reject_infrastructure_health(
                event,
                "INFRA_BUFFER_NOT_DURABLE",
                durability_defect,
                dead_letter=False,
            )

        ledger = self._infrastructure_health_ledger
        if ledger is None:
            return self._reject_infrastructure_health(
                event,
                "INFRA_LEDGER_UNCONFIGURED",
                (
                    "Durable infrastructure health admission ledger is unavailable; "
                    "refusing to admit an event that cannot be deduplicated durably"
                ),
                dead_letter=False,
            )

        # Dedupe is only guaranteed inside the ledger's horizon, so an event
        # older than it is refused rather than admitted without a durable
        # dedupe record. Nothing inside the horizon is affected. Not
        # dead-lettered: a stale event is not replayable and spooling it is
        # what let the spill grow without bound.
        if not ledger.within_horizon(event.get("created_at")):
            return self._reject_infrastructure_health(
                event,
                "INFRA_EVENT_TOO_OLD",
                (
                    f"created_at {event.get('created_at')!r} is older than the "
                    f"{ledger.dedupe_horizon_seconds:g}s dedupe horizon"
                ),
                dead_letter=False,
            )

        fingerprint = infrastructure_health_fingerprint(event)
        component = event.get("component") if isinstance(event.get("component"), dict) else {}
        reservation = ledger.begin(
            event_id,
            fingerprint,
            attributes={
                "tenant_id": event.get("tenant_id"),
                "producer": event.get("producer"),
                "service_name": component.get("service_name"),
                "created_at": event.get("created_at"),
            },
        )
        if reservation.outcome == ledger.OUTCOME_CONFLICT:
            self._infrastructure_health_conflicts += 1
            return self._reject_infrastructure_health(
                event,
                "INFRA_EVENT_ID_CONFLICT",
                f"event_id {event_id!r} is already bound to different content",
            )
        if reservation.outcome == ledger.OUTCOME_COMMITTED:
            # A durable receipt already exists for identical content, so this is
            # a true idempotent duplicate rather than an optimistic success.
            self._infrastructure_health_duplicates += 1
            log.debug("Infrastructure health admission skipped (duplicate): %s", event_id)
            return {
                "status": "duplicate",
                "event_id": event_id,
                "fingerprint": fingerprint,
            }
        if reservation.outcome == ledger.OUTCOME_IN_FLIGHT:
            # Another attempt holds a live reservation and nothing is durable
            # yet. Answering "accepted" here would be a false success that stops
            # the producer from retrying an event that may never be persisted.
            self._infrastructure_health_in_flight += 1
            return self._reject_infrastructure_health(
                event,
                "INFRA_ADMISSION_IN_FLIGHT",
                (
                    f"event_id {event_id!r} is being admitted by another attempt and has no "
                    "durable receipt yet; retry"
                ),
                dead_letter=False,
            )

        token = reservation.token or ""
        try:
            enqueued = await self._buffer.put(event, timeout=timeout)
        except BaseException:
            # Never strand the reservation on cancellation or a buffer error.
            ledger.release(event_id, token)
            raise
        if not enqueued:
            # The reservation must not outlive a failed enqueue, otherwise the
            # producer's retry would be answered as an already-admitted event
            # that was never persisted.
            ledger.release(event_id, token)
            return self._reject_infrastructure_health(
                event,
                "INFRA_BUFFER_OVERFLOW",
                "Buffer full — infrastructure health event was not durably enqueued",
                tag=TAG_BUFFER_OVERFLOW,
            )

        # Re-prove durability before the commit makes the receipt permanent. A
        # backend that degraded to a volatile path during this enqueue must not
        # be able to convert an unsafe write into an idempotent success; release
        # the claim so the producer's retry is still admissible.
        durability_defect = self._buffer_durability_defect()
        if durability_defect is not None:
            ledger.release(event_id, token)
            self._infrastructure_health_non_durable += 1
            return self._reject_infrastructure_health(
                event,
                "INFRA_BUFFER_NOT_DURABLE",
                durability_defect,
                dead_letter=False,
            )

        commit_outcome = ledger.commit(event_id, fingerprint, token)
        if commit_outcome == ledger.OUTCOME_CONFLICT:
            self._infrastructure_health_conflicts += 1
            return self._reject_infrastructure_health(
                event,
                "INFRA_EVENT_ID_CONFLICT",
                f"event_id {event_id!r} is already bound to different content",
            )
        if commit_outcome != ledger.OUTCOME_COMMITTED:
            # This attempt's lease expired and another caller took the claim over.
            # The event is durably enqueued, but this attempt cannot own the
            # admission record, so report a retryable failure rather than a
            # success it cannot prove.
            self._infrastructure_health_fenced += 1
            return self._reject_infrastructure_health(
                event,
                "INFRA_ADMISSION_FENCED",
                (
                    f"reservation for event_id {event_id!r} expired and was taken over by "
                    "another admission attempt; retry"
                ),
                dead_letter=False,
            )

        self._seen_event_ids[event_id] = copy.deepcopy(event)
        if len(self._seen_event_ids) > self._dedup_max_size:
            evict = list(self._seen_event_ids.keys())[: self._dedup_max_size // 2]
            for eid in evict:
                self._seen_event_ids.pop(eid, None)

        self._infrastructure_health_admitted += 1
        return {
            "status": "accepted",
            "event_id": event_id,
            "fingerprint": fingerprint,
        }

    def infrastructure_health_stats(self) -> dict[str, Any]:
        ledger = self._infrastructure_health_ledger
        durability_defect = self._buffer_durability_defect()
        return {
            "schema_version": INFRASTRUCTURE_HEALTH_SCHEMA_VERSION,
            "schema_loaded": self._infrastructure_health_schema is not None,
            "buffer_type": type(self._buffer).__name__,
            "buffer_durable": durability_defect is None,
            "buffer_durability_defect": durability_defect,
            "admitted": self._infrastructure_health_admitted,
            "duplicates": self._infrastructure_health_duplicates,
            "conflicts": self._infrastructure_health_conflicts,
            "in_flight_rejections": self._infrastructure_health_in_flight,
            "fenced_rejections": self._infrastructure_health_fenced,
            "non_durable_rejections": self._infrastructure_health_non_durable,
            "rejected": self._infrastructure_health_rejected,
            "ledger": ledger.stats() if ledger is not None else {
                "path": None,
                "committed_event_ids": 0,
                "open_reservations": 0,
                "recoverable_expired_reservations": 0,
                "lease_seconds": None,
            },
        }

    async def start(self) -> None:
        """Start the ingest service (buffer + batch writer)."""
        if self._started:
            return
        self._load_dlq_from_spill_once()
        # Fail startup closed when a configured durable backend cannot prove
        # its stream/consumer safety. HTTP must never acknowledge into a
        # process-local fallback.
        await self._buffer.start()
        self._started = True
        self._start_time = time.monotonic()
        await self._writer.start()
        if self._replay_dlq_on_start:
            self._startup_dlq_replay_count = await self.replay_dlq(
                tag_filter=self._dlq_replay_tag_filter
            )
            log.info(
                "TelemetryIngestService startup DLQ replay complete: replayed=%s",
                self._startup_dlq_replay_count,
            )
        log.info("TelemetryIngestService started")

    def _load_dlq_from_spill_once(self) -> int:
        """Load persisted DLQ spill entries once per service instance."""
        if self._dlq_loaded_from_spill:
            return 0
        self._dlq_loaded_from_spill = True
        self._dlq_loaded_from_spill_count = self._dlq.load_from_spill()
        if self._dlq_loaded_from_spill_count:
            log.info(
                "TelemetryIngestService loaded %s DLQ entries from spill",
                self._dlq_loaded_from_spill_count,
            )
        return self._dlq_loaded_from_spill_count

    async def stop(self, graceful: bool = True) -> None:
        """Stop the ingest service."""
        await self._writer.stop(graceful=graceful)
        await self._buffer.close()
        self._started = False
        log.info(
            f"TelemetryIngestService stopped. "
            f"ingested={self._total_ingested}, rejected={self._total_rejected}, "
            f"duplicates={self._total_duplicates}"
        )

    @staticmethod
    async def _default_write_fn(batch: list[dict[str, Any]]) -> WriteResult:
        """
        Default write function — memory-only sink for development and testing.

        WARNING: This is a no-op sink. In production, replace with
        build_postgres_write_fn(dsn=...) to persist events to the canonical
        Postgres telemetry store with ON CONFLICT (event_id) DO NOTHING for
        idempotent inserts.
        """
        return WriteResult.ok(len(batch))

    def stats(self) -> dict[str, Any]:
        """Return comprehensive service statistics."""
        uptime = time.monotonic() - self._start_time if self._start_time else 0.0
        return {
            "service": {
                "started": self._started,
                "uptime_seconds": round(uptime, 2),
                "total_ingested": self._total_ingested,
                "total_rejected": self._total_rejected,
                "total_duplicates": self._total_duplicates,
                "dedup_tracked_ids": len(self._seen_event_ids),
            },
            "buffer": self._buffer.stats() if hasattr(self._buffer, "stats") else {
                "size": self._buffer.size(),
                "capacity": self._buffer.capacity(),
            },
            "writer": self._writer.stats(),
            "dead_letter_queue": self._dlq.stats(),
            "backpressure": self._backpressure.stats(),
            "runtime_summary_projection": (
                self._runtime_summary_store.stats()
                if self._runtime_summary_store is not None
                else {"summary_count": 0, "path": None}
            ),
            "trade_episode_projection": (
                self._trade_episode_projection_store.stats()
                if self._trade_episode_projection_store is not None
                else {"projection_count": 0, "projections_path": None}
            ),
            "infrastructure_health": self.infrastructure_health_stats(),
            "startup": {
                "dlq_loaded_from_spill": self._dlq_loaded_from_spill_count,
                "dlq_replay_on_start": self._replay_dlq_on_start,
                "dlq_replay_tag_filter": self._dlq_replay_tag_filter,
                "dlq_replayed_on_start": self._startup_dlq_replay_count,
            },
        }

    @staticmethod
    def _event_tenant_id(event: dict[str, Any]) -> str:
        locs = [
            event.get("tenant_id"),
            (event.get("metadata") or {}).get("tenant_id") if isinstance(event.get("metadata"), dict) else None,
            (event.get("correlation_envelope") or {}).get("tenant_id") if isinstance(event.get("correlation_envelope"), dict) else None,
        ]
        non_empty = [str(x).strip() for x in locs if x is not None]
        if not non_empty:
            return ""
        distinct = set(x for x in non_empty if x)
        if len(distinct) != 1:
            return "__CONFLICT__"
        return next(iter(distinct))

    def _enrich_with_committed_position_snapshots(
        self,
        summaries: list[dict[str, Any]],
        *,
        tenant_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        if not summaries or self._event_reader is None:
            return summaries

        all_eids: list[str] = []
        for s in summaries:
            if s.get("committed_position_snapshot"):
                continue
            raw = s.get("recent_lifecycle_event_ids")
            if isinstance(raw, list):
                ring = [str(x).strip() for x in raw if isinstance(x, str) and str(x).strip()][:512]
                all_eids.extend(ring)
        all_eids = list(dict.fromkeys(all_eids))
        if not all_eids:
            return summaries

        events_by_id = self._event_reader(
            all_eids,
            tenant_id=tenant_id,
            event_types=("position_snapshot", "reconciliation_completed", "reconciliation_failed"),
        )
        if not isinstance(events_by_id, dict):
            return summaries

        def _is_finite_num(val: Any) -> bool:
            if isinstance(val, bool) or val is None:
                return False
            try:
                f = float(val)
                return math.isfinite(f)
            except (ValueError, TypeError):
                return False

        def _is_positive_seq(val: Any) -> bool:
            return isinstance(val, int) and not isinstance(val, bool) and val > 0

        for summary in summaries:
            if summary.get("committed_position_snapshot"):
                continue
            raw_eids = summary.get("recent_lifecycle_event_ids")
            if not isinstance(raw_eids, list):
                continue
            s_eids = [str(x).strip() for x in raw_eids if isinstance(x, str) and str(x).strip()][:512]
            s_events = [
                events_by_id[eid]
                for eid in s_eids
                if eid in events_by_id and isinstance(events_by_id[eid], dict)
            ]
            if not s_events:
                continue

            s_tid = tenant_id or self._event_tenant_id(summary) or str(summary.get("tenant_id") or "").strip()
            s_bid = str(summary.get("binding_id") or summary.get("runtime_binding_id") or "").strip()
            s_rid = str(summary.get("runtime_id") or "").strip()
            s_aid = str(summary.get("artifact_id") or "").strip()
            s_aver = str(summary.get("artifact_version") or "").strip()
            s_pid = str(summary.get("deployment_plan_id") or summary.get("plan_id") or "").strip()
            s_cpid = str(summary.get("capital_pool_id") or "").strip()
            s_pcb = str(summary.get("persona_capital_binding_id") or "").strip()
            s_auth = summary.get("authority_refs") if isinstance(summary.get("authority_refs"), dict) else {}
            s_meta = summary.get("metadata") if isinstance(summary.get("metadata"), dict) else {}
            s_persona = str(summary.get("persona_id") or s_auth.get("persona_id") or s_meta.get("persona_id") or "").strip()

            terminal_events: list[dict[str, Any]] = []
            for ev in s_events:
                if ev.get("event_type") not in ("reconciliation_completed", "reconciliation_failed"):
                    continue
                t_seq = ev.get("ingested_seq")
                if not _is_positive_seq(t_seq):
                    continue
                t_tid = self._event_tenant_id(ev)
                if s_tid and t_tid != s_tid:
                    continue
                t_bid = str(ev.get("binding_id") or ev.get("runtime_binding_id") or "").strip()
                if s_bid and t_bid != s_bid:
                    continue
                t_rid = str(ev.get("runtime_id") or "").strip()
                if s_rid and t_rid != s_rid:
                    continue
                t_aid = str(ev.get("artifact_id") or "").strip()
                if s_aid and t_aid != s_aid:
                    continue
                t_aver = str(ev.get("artifact_version") or "").strip()
                if s_aver and t_aver != s_aver:
                    continue
                t_pid = str(ev.get("deployment_plan_id") or ev.get("plan_id") or "").strip()
                if s_pid and t_pid != s_pid:
                    continue
                t_cpid = str(ev.get("capital_pool_id") or "").strip()
                if s_cpid and t_cpid != s_cpid:
                    continue
                t_pcb = str(ev.get("persona_capital_binding_id") or "").strip()
                if s_pcb and t_pcb != s_pcb:
                    continue
                t_auth = ev.get("authority_refs") if isinstance(ev.get("authority_refs"), dict) else {}
                t_meta = ev.get("metadata") if isinstance(ev.get("metadata"), dict) else {}
                t_persona = str(t_auth.get("persona_id") or t_meta.get("persona_id") or "").strip()
                if s_persona and t_persona != s_persona:
                    continue
                terminal_events.append(ev)

            candidates: list[dict[str, Any]] = []
            for ev in s_events:
                if ev.get("event_type") != "position_snapshot":
                    continue
                ingested_seq = ev.get("ingested_seq")
                if not _is_positive_seq(ingested_seq):
                    continue

                if str(ev.get("deployment_stage") or "").strip().lower() != "paper":
                    continue
                env = str(ev.get("environment") or "").strip().lower()
                if env and env != "paper":
                    continue
                mode = str(ev.get("execution_mode") or "").strip().lower()
                if mode and mode != "paper":
                    continue
                src_mode = str(ev.get("source_mode") or "").strip().lower()
                if src_mode and src_mode != "live":
                    continue

                ev_tid = self._event_tenant_id(ev)
                if s_tid and ev_tid != s_tid:
                    continue
                ev_bid = str(ev.get("binding_id") or ev.get("runtime_binding_id") or "").strip()
                if s_bid and ev_bid != s_bid:
                    continue
                ev_rid = str(ev.get("runtime_id") or "").strip()
                if s_rid and ev_rid != s_rid:
                    continue
                ev_aid = str(ev.get("artifact_id") or "").strip()
                if s_aid and ev_aid != s_aid:
                    continue
                ev_aver = str(ev.get("artifact_version") or "").strip()
                if s_aver and ev_aver != s_aver:
                    continue
                ev_pid = str(ev.get("deployment_plan_id") or ev.get("plan_id") or "").strip()
                if s_pid and ev_pid != s_pid:
                    continue
                ev_cpid = str(ev.get("capital_pool_id") or "").strip()
                if s_cpid and ev_cpid != s_cpid:
                    continue
                ev_pcb = str(ev.get("persona_capital_binding_id") or "").strip()
                if s_pcb and ev_pcb != s_pcb:
                    continue

                auth_refs = ev.get("authority_refs") if isinstance(ev.get("authority_refs"), dict) else {}
                meta = ev.get("metadata") if isinstance(ev.get("metadata"), dict) else {}
                persona_id = str(auth_refs.get("persona_id") or meta.get("persona_id") or "").strip()
                if not persona_id:
                    continue
                if s_persona and persona_id != s_persona:
                    continue

                metrics = ev.get("metrics") if isinstance(ev.get("metrics"), dict) else {}
                non_finite = any(
                    val is not None and not _is_finite_num(val)
                    for k in ("position_qty", "price", "cash")
                    for val in (metrics.get(k), ev.get(k))
                )
                if non_finite:
                    continue
                has_all_metrics = all(
                    _is_finite_num(metrics.get(k)) or _is_finite_num(ev.get(k))
                    for k in ("position_qty", "price", "cash")
                )
                if not has_all_metrics:
                    continue

                snap_eid = str(ev.get("event_id") or "").strip()
                snap_run = str(ev.get("run_id") or meta.get("run_id") or "").strip()
                snap_seq = ev.get("sequence_no") if _is_positive_seq(ev.get("sequence_no")) else meta.get("sequence_no")
                reconciled = False
                for t in terminal_events:
                    t_meta = t.get("metadata") if isinstance(t.get("metadata"), dict) else {}
                    t_parent = str(t.get("causal_parent_id") or t_meta.get("causal_parent_id") or "").strip()
                    if t_parent and t_parent == snap_eid:
                        reconciled = True
                        break
                    t_env = t.get("correlation_envelope") if isinstance(t.get("correlation_envelope"), dict) else {}
                    if str(t_env.get("causation_event_id") or "").strip() == snap_eid:
                        reconciled = True
                        break
                    t_run = str(t.get("run_id") or t_meta.get("run_id") or "").strip()
                    t_seq = t.get("sequence_no") if _is_positive_seq(t.get("sequence_no")) else t_meta.get("sequence_no")
                    if snap_run and t_run == snap_run:
                        if _is_positive_seq(snap_seq) and _is_positive_seq(t_seq) and t_seq > snap_seq:
                            reconciled = True
                            break
                        elif int(t.get("ingested_seq") or 0) > int(ev.get("ingested_seq") or 0):
                            reconciled = True
                            break
                if reconciled:
                    continue

                candidates.append(ev)

            if candidates:
                candidates.sort(key=lambda x: (int(x.get("ingested_seq") or 0), s_eids.index(str(x.get("event_id")))))
                selected = copy.deepcopy(candidates[-1])
                if not selected.get("plan_id") and selected.get("deployment_plan_id"):
                    selected["plan_id"] = selected["deployment_plan_id"]
                if not selected.get("aggregate_type"):
                    selected["aggregate_type"] = "trade_journey"
                env_dict = selected.get("correlation_envelope") if isinstance(selected.get("correlation_envelope"), dict) else {}
                if not selected.get("aggregate_id") and env_dict.get("journey_id"):
                    selected["aggregate_id"] = env_dict["journey_id"]
                if not selected.get("trace_id") and env_dict.get("trace_id"):
                    selected["trace_id"] = env_dict["trace_id"]
                if not (selected.get("authority_refs") or {}).get("persona_id") and (selected.get("metadata") or {}).get("persona_id"):
                    selected.setdefault("authority_refs", {})["persona_id"] = selected["metadata"]["persona_id"]
                summary["committed_position_snapshot"] = selected

        return summaries

    def get_runtime_summary(
        self,
        runtime_id: str,
        *,
        tenant_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        if self._runtime_summary_store is None:
            return None
        return self._runtime_summary_store.get(runtime_id, tenant_id=tenant_id)

    def list_runtime_summaries(
        self,
        *,
        tenant_id: Optional[str] = None,
        include_retired: bool = False,
    ) -> list[dict[str, Any]]:
        if self._runtime_summary_store is None:
            return []
        summaries = self._runtime_summary_store.list(
            tenant_id=tenant_id, include_retired=include_retired
        )
        return self._enrich_with_committed_position_snapshots(summaries, tenant_id=tenant_id)

    def get_accepted_event(
        self,
        event_id: str,
        *,
        tenant_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Return the immutable event accepted by this owner process.

        The exact event lookup is deliberately separate from runtime summaries:
        summaries are continuously updated by concurrent heartbeats and are not
        a stable acknowledgement surface for one producer event.
        """

        clean_event_id = str(event_id or "").strip()
        if not clean_event_id:
            return None
        event = self._seen_event_ids.get(clean_event_id)
        if event is None and self._event_reader is not None:
            try:
                event = self._event_reader(clean_event_id, tenant_id=tenant_id)
            except TypeError:
                event = self._event_reader(clean_event_id)
        if (
            event is not None
            and tenant_id is not None
            and self._event_tenant_id(event) != tenant_id
        ):
            return None
        return copy.deepcopy(event) if event is not None else None

    def get_accepted_event_pair_order(
        self, accepted_event_id: str, observed_event_id: str, *, tenant_id: Optional[str] = None,
        expected_binding_id: Optional[str] = None, expected_runtime_id: Optional[str] = None,
        expected_artifact_id: Optional[str] = None, expected_artifact_version: Optional[str] = None,
    ) -> tuple[bool, Optional[str], Optional[dict[str, Any]]]:
        """Verify strict durable order of accepted event before observed event in PostgreSQL."""
        if tenant_id is not None and (not isinstance(tenant_id, str) or not tenant_id.strip()): return False, "tenant_mismatch", None
        clean_tid = tenant_id.strip() if tenant_id else None
        if not isinstance(accepted_event_id, str) or not isinstance(observed_event_id, str): return False, "missing_event_id", None
        a_id, o_id = accepted_event_id.strip(), observed_event_id.strip()
        if not a_id or not o_id: return False, "missing_event_id", None
        if a_id == o_id: return False, "equal_event_id", None
        if any(exp is not None and (not isinstance(exp, str) or not exp.strip()) for exp in (expected_binding_id, expected_runtime_id, expected_artifact_id, expected_artifact_version)): return False, "expected_identity_mismatch", None
        if self._event_reader is None: return False, "database_unavailable", None
        try:
            evs = self._event_reader([a_id, o_id], tenant_id=clean_tid)
            if not isinstance(evs, dict): return False, "database_unavailable", None
            ev_a, ev_o = evs.get(a_id), evs.get(o_id)
        except RuntimeError: raise
        except Exception: return False, "database_unavailable", None
        if ev_a is None or ev_o is None: return False, "event_not_found", None
        tid_a, tid_o = self._event_tenant_id(ev_a), self._event_tenant_id(ev_o)
        if not tid_a or not tid_o or tid_a != tid_o or (clean_tid and tid_a != clean_tid): return False, "tenant_mismatch", None
        def _canon(ev: dict[str, Any]) -> Optional[tuple[str, str, str, str]]:
            b1, b2 = ev.get("binding_id"), ev.get("runtime_binding_id")
            if (b1 is not None and (not isinstance(b1, str) or not b1.strip())) or (b2 is not None and (not isinstance(b2, str) or not b2.strip())): return None
            s1, s2 = b1.strip() if b1 else None, b2.strip() if b2 else None
            if (s1 and s2 and s1 != s2) or not (s1 or s2): return None
            r, a, v = ev.get("runtime_id"), ev.get("artifact_id"), ev.get("artifact_version")
            return ((s1 or s2), r.strip(), a.strip(), v.strip()) if all(isinstance(x, str) and x.strip() for x in (r, a, v)) else None
        id_a, id_o = _canon(ev_a), _canon(ev_o)
        if not id_a or not id_o: return False, "invalid_identity", None
        bid_a, rid_a, aid_a, aver_a = id_a
        bid_o, rid_o, aid_o, aver_o = id_o
        for name, va, vo, exp in (("binding", bid_a, bid_o, expected_binding_id), ("runtime_id", rid_a, rid_o, expected_runtime_id), ("artifact_id", aid_a, aid_o, expected_artifact_id), ("artifact_version", aver_a, aver_o, expected_artifact_version)):
            if va != vo: return False, f"{name}_mismatch", None
            if exp is not None and (not isinstance(exp, str) or va != exp.strip()): return False, "expected_identity_mismatch", None
        seq_a, seq_o = ev_a.get("ingested_seq"), ev_o.get("ingested_seq")
        if type(seq_a) is not int or type(seq_o) is not int: return False, "missing_ingested_seq", None
        if seq_a >= seq_o: return False, "out_of_order_ingested_seq", None
        return True, None, {
            "accepted_event_id": a_id, "observed_event_id": o_id, "accepted_ingested_seq": seq_a, "observed_ingested_seq": seq_o,
            "tenant_id": tid_a, "binding_id": bid_a, "runtime_id": rid_a, "artifact_id": aid_a, "artifact_version": aver_a,
        }

    def get_trade_episode_projection(
        self,
        trade_episode_id: str,
        *,
        as_of: Optional[str] = None,
        as_of_sequence: Optional[int] = None,
        tenant_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        if self._trade_episode_projection_store is None:
            return None
        return self._trade_episode_projection_store.get(
            trade_episode_id,
            as_of=as_of,
            as_of_sequence=as_of_sequence,
            tenant_id=tenant_id,
        )

    def list_trade_episode_projections(
        self,
        *,
        persona_id: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: int = 20,
        environment: Optional[str] = None,
        strategy_id: Optional[str] = None,
        instrument_id: Optional[str] = None,
        side: Optional[str] = None,
        status: Optional[str] = None,
        outcome: Optional[str] = None,
        reflection_state: Optional[str] = None,
        coverage_state: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> dict[str, Any]:
        if self._trade_episode_projection_store is None:
            return {"projections": [], "next_cursor": None, "count": 0}
        return self._trade_episode_projection_store.list(
            persona_id=persona_id,
            cursor=cursor,
            limit=limit,
            environment=environment,
            strategy_id=strategy_id,
            instrument_id=instrument_id,
            side=side,
            status=status,
            outcome=outcome,
            reflection_state=reflection_state,
            coverage_state=coverage_state,
            start_time=start_time,
            end_time=end_time,
            tenant_id=tenant_id,
        )

    def has_runtime_binding_store(self) -> bool:
        return self._binding_store is not None

    def resolve_runtime_binding(self, binding_id: str) -> Optional[Any]:
        if self._binding_store is None:
            return None
        return self._binding_store.get_binding(binding_id)

    # -- Diagnostics / Replay --

    def get_dlq_entries(
        self,
        tag_filter: Optional[str] = None,
        limit: int = 100,
        *,
        tenant_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Get dead-letter queue entries."""
        entries = self._dlq.get_entries_as_dicts(
            tag_filter=tag_filter,
            limit=max(limit, 10_000) if tenant_id is not None else limit,
        )
        if tenant_id is not None:
            entries = [
                entry
                for entry in entries
                if isinstance(entry.get("event"), dict)
                and self._event_tenant_id(entry["event"]) == tenant_id
            ]
        return entries[-limit:]

    @staticmethod
    def _deduplicate_replay_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return replay candidates once per event_id while preserving order."""
        seen: set[str] = set()
        deduplicated: list[dict[str, Any]] = []
        for event in events:
            eid = event.get("event_id")
            if eid:
                if eid in seen:
                    continue
                seen.add(eid)
            deduplicated.append(event)
        return deduplicated

    @staticmethod
    def _is_self_conflict_entry(entry: DeadLetterEntry) -> bool:
        event = entry.event
        if not isinstance(event, dict):
            return False
        marker = "conflicting duplicate event_id="
        reason = entry.reason or ""
        if marker not in reason:
            return False
        conflict_id = reason.split(marker, 1)[1].strip()
        return bool(conflict_id and conflict_id == str(event.get("event_id")))

    def _replay_candidates(self, tag: str) -> list[dict[str, Any]]:
        """Events of one tag, minus the conflicting rows themselves.

        An entry whose reason says ``conflicting duplicate event_id=X`` is a
        conflict only when X is its own event_id; other events dead-lettered
        with the same reason (the old whole-batch behaviour) are replayed.
        """
        entries, _ = self._replay_candidate_entries(tag_filter=tag)
        return [entry.event for entry in entries]

    def _replay_candidate_entries(
        self,
        tag_filter: Optional[str] = None,
        *,
        tenant_id: Optional[str] = None,
    ) -> tuple[list[DeadLetterEntry], int]:
        """Return deduplicated replayable DeadLetterEntry items and refused conflict count."""
        if tag_filter is not None:
            raw_entries = self._dlq.get_entries(tag_filter=tag_filter, limit=10_000)
        else:
            raw_entries = []
            for tag in _WRITE_FAILURE_TAGS:
                raw_entries.extend(self._dlq.get_entries(tag_filter=tag, limit=10_000))

        ordered_keys: list[str] = []
        by_key: dict[str, DeadLetterEntry] = {}
        conflict_keys: set[str] = set()
        anon_entries: list[DeadLetterEntry] = []
        anon_conflicts = 0

        for entry in raw_entries:
            event = entry.event
            if not isinstance(event, dict):
                continue
            if tenant_id is not None and self._event_tenant_id(event) != tenant_id:
                continue
            eid = str(event.get("event_id") or "").strip()
            is_conflict = self._is_self_conflict_entry(entry)
            if eid:
                if eid not in by_key:
                    ordered_keys.append(eid)
                by_key[eid] = entry
                if is_conflict:
                    conflict_keys.add(eid)
            else:
                if is_conflict:
                    anon_conflicts += 1
                else:
                    anon_entries.append(entry)

        candidates: list[DeadLetterEntry] = []
        refused_conflicts = anon_conflicts
        for eid in ordered_keys:
            if eid in conflict_keys:
                refused_conflicts += 1
                continue
            candidates.append(by_key[eid])
        candidates.extend(anon_entries)
        return candidates, refused_conflicts

    async def replay_dlq(
        self,
        tag_filter: Optional[str] = None,
        *,
        tenant_id: Optional[str] = None,
    ) -> ReplayResult:
        """
        Replay dead-letter events through the full ingest validation path.

        Replay policy
        -------------
        By default (tag_filter=None), only write-failure entries are replayed
        (TAG_WRITER_ERROR, TAG_RETRY_EXHAUSTED).  These are events that passed
        validation but could not be persisted due to a transient storage error.

        Validation failures (TAG_SCHEMA_VIOLATION, TAG_BINDING_MISMATCH,
        TAG_TEMPORAL_VIOLATION) are NEVER replayed automatically, because
        forwarding a binding-invalid event into the canonical write path would
        violate AC-1 (canonical stage and binding-reference guarantee).

        When tag_filter is provided explicitly, only entries with that tag are
        replayed, and they still pass through the full ingest() validation path.
        Operators who wish to force-replay a rejected event must correct the
        event data externally before manually re-ingesting it.

        All replay re-enters ingest() so schema and evidence are re-validated.
        Events that fail re-validation are re-routed to the DLQ under the
        appropriate tag rather than silently dropped.

        Parameters
        ----------
        tag_filter : str, optional
            If provided, replay only entries with this specific tag.
            If None, replay all write-failure-tagged entries (safe default).

        Returns
        -------
        ReplayResult
            Integer count of events genuinely re-enqueued, with ``.suppressed``
            and ``.refused`` counts reported separately.
        """
        candidate_entries, refused = self._replay_candidate_entries(
            tag_filter=tag_filter,
            tenant_id=tenant_id,
        )

        replayed = 0
        suppressed = 0
        for entry in candidate_entries:
            event = entry.event
            # Re-enter the full ingest path — re-validates schema + evidence.
            # Clear the event_id from the dedup set so replay reaches the broker
            # with a replay-specific message ID (content hash + rejected_at).
            eid = event.get("event_id")
            if eid:
                self._seen_event_ids.pop(eid, None)
            replay_key = str(entry.rejected_at or "").strip() or "replay"
            outcome = await self._ingest_event(
                event,
                timeout=5.0,
                replay_key=replay_key,
            )
            if not outcome.accepted:
                refused += 1
            elif outcome.duplicate or not outcome.enqueued:
                suppressed += 1
            else:
                replayed += 1
        log.info(
            "Replayed %s/%s DLQ write-failure events through ingest path (suppressed=%s, refused=%s)",
            replayed,
            len(candidate_entries),
            suppressed,
            refused,
        )
        return ReplayResult(replayed, suppressed=suppressed, refused=refused)
