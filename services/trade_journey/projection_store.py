"""
PostgreSQL Relational Projection Store for Trade Journey.

LIFECYCLE-PROJ-STORE-001: Provides additive relational schema management,
typed persistence interfaces, advisory locking, and atomic batch projection transactions.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from services.trade_journey.materializer import SHARED_IDENTIFIER_TYPES

logger = logging.getLogger(__name__)

DEFAULT_PROJECTION_SCHEMA = "trade_journey_projection"
DEFAULT_PROJECTION_TIMEOUT_SECONDS = 10.0
DEFAULT_PROJECTION_CONNECT_TIMEOUT_SECONDS = 10.0
DEFAULT_PROJECTION_STATEMENT_TIMEOUT_SECONDS = 10.0
DEFAULT_PROJECTION_LOCK_TIMEOUT_SECONDS = 10.0
DEFAULT_PROJECTION_MIGRATION_STATEMENT_TIMEOUT_SECONDS = 300.0
DEFAULT_PROJECTION_MIGRATION_LOCK_TIMEOUT_SECONDS = 30.0
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
INITIAL_MIGRATION_PATH = (
    MIGRATIONS_DIR / "001_create_trade_journey_projection_schema.sql"
)
DROP_REDUNDANT_RECEIPTS_INDEX_MIGRATION_PATH = (
    MIGRATIONS_DIR / "002_drop_redundant_event_receipts_index.sql"
)

DEFAULT_RECEIPT_PRUNE_BATCH_SIZE = 5000
DEFAULT_RECEIPT_PRUNE_MAX_BATCHES_PER_RUN = 20
DEFAULT_RECEIPT_PRUNE_INTERVAL_SECONDS = 10.0
DEFAULT_RECEIPT_PRUNE_STATEMENT_TIMEOUT_MS = 15000
RECEIPT_PRUNE_FULL_SCAN_SECONDS = 24 * 60 * 60

RECEIPT_PRUNE_ENABLED_ENV = "LIFECYCLE_PROJECTOR_RECEIPT_PRUNE_ENABLED"
RECEIPT_PRUNE_BATCH_SIZE_ENV = "LIFECYCLE_PROJECTOR_RECEIPT_PRUNE_BATCH_SIZE"
RECEIPT_PRUNE_MAX_BATCHES_ENV = "LIFECYCLE_PROJECTOR_RECEIPT_PRUNE_MAX_BATCHES_PER_RUN"
RECEIPT_PRUNE_INTERVAL_SECONDS_ENV = "LIFECYCLE_PROJECTOR_RECEIPT_PRUNE_INTERVAL_SECONDS"
RECEIPT_PRUNE_STATEMENT_TIMEOUT_MS_ENV = "LIFECYCLE_PROJECTOR_RECEIPT_PRUNE_STATEMENT_TIMEOUT_MS"

CANONICAL_LIFECYCLE_EVENT_TYPES = frozenset(
    {
        "trade_journey_fixture",
        "signal_generation",
        "trade_decision",
        "risk_evaluation",
        "paper_order_simulated",
        "paper_futures_settled",
        "paper_margin_call",
        "paper_forced_liquidation",
        "order_submitted",
        "order_accepted",
        "order_partially_filled",
        "paper_fill_simulated",
        "fill_received",
        "order_filled",
        "order_rejection",
        "order_rejection_simulated",
        "order_canceled",
        "order_cancelled",
        "position_snapshot",
        "position_snapshot_received",
        "broker_position_snapshot",
        "reconciliation_completed",
        "reconciliation_failed",
    }
)
CANONICAL_LIFECYCLE_EVENT_TYPE_QUERY = tuple(sorted(CANONICAL_LIFECYCLE_EVENT_TYPES))
CONTROLLER_COLUMNS = (
    "controller_id, tenant_scope, environment_scope, checkpoint_seq, "
    "source_high_watermark, backlog_count, projection_revision, "
    "deployment_sha, mode, status, accepted_live, last_poll_at, "
    "last_success_at, last_live_success_at, last_recovery_at, "
    "last_backfill_at, last_replay_at, last_failure_at, "
    "last_error_message, unresolved_quarantine_count, updated_at"
)
PROJECTION_TABLES = ("controller", "event_receipts", "identity_links", "journeys", "journey_stages", "loop_runs", "quarantine")


def _validate_timeout(
    value: Any,
    *,
    name: str = "timeout_seconds",
    default: float = DEFAULT_PROJECTION_TIMEOUT_SECONDS,
) -> float:
    if value is None:
        return float(default)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return float(default)
        value = stripped
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite positive number (got {value!r})")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite positive number (got {value!r})") from exc
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise ValueError(f"{name} must be a finite positive number (got {value!r})")
    return parsed


def _safe_close_conn(conn: Any) -> None:
    try:
        conn.close()
    except Exception:
        pass


def _can_accept_kwargs(func: Any) -> bool:
    try:
        sig = inspect.signature(func)
        for param in sig.parameters.values():
            if param.kind == inspect.Parameter.VAR_KEYWORD:
                return True
        return "connect_timeout" in sig.parameters and "options" in sig.parameters
    except (ValueError, TypeError):
        return True


def _is_signature_mismatch_error(exc: TypeError, func: Any) -> bool:
    tb = exc.__traceback__
    if tb is not None and tb.tb_next is not None:
        # The exception was raised inside the Python function body, not by argument binding
        return False
    msg = str(exc)
    name = getattr(func, "__name__", "")
    patterns = (
        "unexpected keyword argument",
        "invalid keyword argument",
        "takes no keyword arguments",
        "takes at most",
        "takes no arguments",
    )
    if any(p in msg for p in patterns):
        return True
    if name and f"{name}() takes" in msg:
        return True
    if "positional argument" in msg and "takes" in msg:
        return True
    return False


def controller_advisory_lock_id(
    controller_id: str, tenant_scope: str, environment_scope: str
) -> int:
    """Return a stable signed-bigint lock key for one controller scope.

    Python's built-in ``hash`` is randomized independently in every process,
    so it cannot coordinate PostgreSQL advisory locks across worker processes.
    """

    identity = f"{controller_id}\x1f{tenant_scope}\x1f{environment_scope}"
    digest = hashlib.sha256(identity.encode("utf-8")).digest()[:8]
    return int.from_bytes(digest, byteorder="big", signed=True)


class ProjectionStoreException(Exception):
    """Base exception for projection store operations."""


class IdentityConflictException(ProjectionStoreException):
    """Raised when an identity link conflicts with an existing different journey."""


class ConflictingDuplicateException(ProjectionStoreException):
    """Raised when an event ID is reused with a different canonical fingerprint."""


class ConcurrentReceiptClaimException(ProjectionStoreException):
    """Raised when another transaction wins a previously absent event receipt."""


class QuarantineEventException(ProjectionStoreException):
    """Raised or recorded when an event is quarantined."""


class ProjectionConcurrentIndexError(ProjectionStoreException):
    """The bounded CONCURRENTLY migration step failed closed.

    ``phase`` is one of ``preflight``, ``drop_invalid``, ``create``, ``verify``.
    ``cleanup`` is ``completed``, ``not_needed``, ``not_attempted`` or
    ``not_completed``. ``residue`` names the only INVALID index this attempt may
    leave behind; the next bootstrap drops and rebuilds it.
    """

    def __init__(
        self,
        message: str,
        *,
        index: str | None,
        phase: str,
        cleanup: str,
        residue: tuple[str, ...] = (),
        budget_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.index = index
        self.phase = phase
        self.cleanup = cleanup
        self.residue = residue
        self.budget_seconds = budget_seconds


# Only the index a CONCURRENTLY migration statement itself creates is ever
# dropped by the runner. Schema-qualified names are accepted; the bare name is
# what pg_class stores inside the projection schema.
_CONCURRENT_CREATE_INDEX_RE = re.compile(
    r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:\"?\w+\"?\s*\.\s*)?\"?(\w+)\"?\s+ON\b",
    re.IGNORECASE,
)


def _concurrent_index_name(statement: str) -> str | None:
    match = _CONCURRENT_CREATE_INDEX_RE.search(statement)
    return match.group(1) if match else None


@dataclass(frozen=True)
class _ExpectedIndex:
    name: str
    table: str
    unique: bool
    method: str
    partial: bool
    key_columns: int
    # (normalized key, desc, opclass, nulls_first, explicit collation)
    keys: tuple[tuple[str, bool, str | None, bool, str | None], ...] = ()
    predicate: str = ""
    include_columns: int = 0


_SQL_TOKEN_RE = re.compile(r"('(?:[^']|'')*'|\"(?:[^\"]|\"\")*\")")
_SIMPLE_IDENT_RE = re.compile(r"[a-z_][a-z0-9_$]*")


def _norm_sql(text: str) -> str:
    """Compare-only normalization that preserves literal/quoted-identifier semantics.

    Outside quotes: drop deparse-noise text casts, parens, whitespace and case. String literals are
    kept verbatim (case-sensitive); quoted identifiers are unquoted only when the
    quotes are redundant (simple lowercase name), otherwise kept verbatim.
    """
    out: list[str] = []
    for part in _SQL_TOKEN_RE.split(text):
        if not part:
            continue
        if part[0] == "'":
            out.append(part)
        elif part[0] == '"':
            inner = part[1:-1]
            out.append(inner if _SIMPLE_IDENT_RE.fullmatch(inner) else part)
        else:
            # Only the text cast PostgreSQL's deparse adds to varchar/text
            # columns and string literals is proven noise; every other cast
            # (e.g. ::name) changes semantics and is preserved.
            part = re.sub(
                r"::\s*(?:text|character\s+varying|varchar)\b(?!\s*\[)", "", part,
                flags=re.IGNORECASE,
            )
            part = re.sub(r"::\s*", "::", part)
            out.append(re.sub(r"[\s()]", "", part).lower())
    return "".join(out)


def _parse_key_item(item: str) -> tuple[str, bool, str | None, bool, str | None]:
    item = item.strip()
    desc = False
    nulls_first: bool | None = None
    m = re.search(r"\s+(ASC|DESC)?(?:\s*NULLS\s+(FIRST|LAST))?\s*$", item, re.IGNORECASE)
    if m and (m.group(1) or m.group(2)):
        desc = (m.group(1) or "").upper() == "DESC"
        if m.group(2):
            nulls_first = m.group(2).upper() == "FIRST"
        item = item[:m.start()].strip()
    if nulls_first is None:
        nulls_first = desc  # PostgreSQL default: ASC NULLS LAST, DESC NULLS FIRST
    collation = None
    m = re.search(r'\s+COLLATE\s+("(?:[^"]|"")*"|\w+)', item, re.IGNORECASE)
    if m:
        collation = m.group(1).strip('"')
        item = (item[:m.start()] + item[m.end():]).strip()
    opclass = None
    m = re.search(r"\s+(\w+)\s*$", item)
    if m and not item.endswith(")") and re.search(r"\s", item):
        opclass = m.group(1).lower()
        item = item[:m.start()].strip()
    return _norm_sql(item), desc, opclass, nulls_first, collation


def _split_top_level(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    cur = ""
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)
    return parts


_CONCURRENT_INDEX_SHAPE_RE = re.compile(
    r"\bCREATE\s+(?P<unique>UNIQUE\s+)?INDEX\s+CONCURRENTLY\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:\"?\w+\"?\s*\.\s*)?\"?(?P<name>\w+)\"?\s+ON\s+(?:ONLY\s+)?"
    r"(?:\"?\w+\"?\s*\.\s*)?\"?(?P<table>\w+)\"?\s*"
    r"(?:USING\s+(?P<method>\w+)\s*)?\(",
    re.IGNORECASE,
)


def _include_count(tail: str) -> int:
    m = re.match(r"\s*INCLUDE\s*\(", tail, re.IGNORECASE)
    if not m:
        return 0
    depth, pos = 1, m.end()
    while pos < len(tail) and depth:
        depth += {"(": 1, ")": -1}.get(tail[pos], 0)
        pos += 1
    return len(_split_top_level(tail[m.end():pos - 1]))


def _expected_concurrent_index(statement: str) -> _ExpectedIndex | None:
    """Bind a CONCURRENTLY statement to the table and shape it must produce."""
    match = _CONCURRENT_INDEX_SHAPE_RE.search(statement)
    if not match:
        return None
    start = match.end()
    depth = 1
    pos = start
    while pos < len(statement) and depth:
        depth += {"(": 1, ")": -1}.get(statement[pos], 0)
        pos += 1
    key_text = statement[start:pos - 1]
    tail = statement[pos:]
    return _ExpectedIndex(
        name=match.group("name"),
        table=match.group("table"),
        unique=bool(match.group("unique")),
        method=(match.group("method") or "btree").lower(),
        partial=bool(re.search(r"\bWHERE\b", tail, re.IGNORECASE)),
        key_columns=len(_split_top_level(key_text)),
        keys=tuple(_parse_key_item(k) for k in _split_top_level(key_text)),
        include_columns=_include_count(tail),
        predicate=_norm_sql(where.group(1)) if (where := re.search(
            r"\bWHERE\b(.*)$", tail, re.IGNORECASE | re.DOTALL)) else "",
    )


def _is_timeout_error(exc: BaseException) -> bool:
    return getattr(exc, "sqlstate", None) in {"55P03", "57014"}


@dataclass(frozen=True)
class ControllerStateRow:
    controller_id: str
    tenant_scope: str
    environment_scope: str
    checkpoint_seq: int
    source_high_watermark: int
    backlog_count: int
    projection_revision: int
    deployment_sha: str
    mode: str
    status: str
    accepted_live: bool
    last_poll_at: Optional[datetime] = None
    last_success_at: Optional[datetime] = None
    last_live_success_at: Optional[datetime] = None
    last_recovery_at: Optional[datetime] = None
    last_backfill_at: Optional[datetime] = None
    last_replay_at: Optional[datetime] = None
    last_failure_at: Optional[datetime] = None
    last_error_message: str = ""
    unresolved_quarantine_count: int = 0
    updated_at: Optional[datetime] = None


@dataclass(frozen=True)
class EventReceiptRow:
    event_id: str
    ingested_seq: int
    fingerprint: str
    tenant_id: str
    environment: str
    journey_id: str
    loop_run_id: str
    source_event_type: str
    created_at: datetime
    disposition: str  # 'applied', 'duplicate', 'ignored', 'quarantined'
    projection_revision: int
    projected_at: Optional[datetime] = None


@dataclass(frozen=True)
class IdentityLinkRow:
    tenant_id: str
    environment: str
    identifier_type: str
    identifier_value: str
    journey_id: str
    first_ingested_seq: int
    last_ingested_seq: int
    first_occurred_at: datetime
    last_occurred_at: datetime
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


@dataclass(frozen=True)
class JourneyRow:
    tenant_id: str
    environment: str
    journey_id: str
    status: str
    stage_coverage: dict[str, Any]
    is_terminal: bool
    first_occurred_at: datetime
    last_occurred_at: datetime
    first_ingested_seq: int
    last_ingested_seq: int
    current_identity_summary: dict[str, Any] = field(default_factory=dict)
    evidence_summary: dict[str, Any] = field(default_factory=dict)
    diagnostic_summary: dict[str, Any] = field(default_factory=dict)
    loop_run_id: str = ""
    projection_revision: int = 0
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


@dataclass(frozen=True)
class JourneyStageRow:
    tenant_id: str
    environment: str
    journey_id: str
    source_event_id: str
    stage_name: str
    stage_status: str
    stage_ordinal: int
    source_ingested_seq: int
    event_sequence: int
    occurred_at: datetime
    recorded_at: Optional[datetime] = None
    contract_fields: dict[str, Any] = field(default_factory=dict)
    evidence_references: list[dict[str, Any]] = field(default_factory=list)
    projection_revision: int = 0
    fingerprint: str = ""


@dataclass(frozen=True)
class LoopRunRow:
    tenant_id: str
    environment: str
    loop_run_id: str
    journey_id: str = ""
    status: str = "active"
    lifecycle_summary: dict[str, Any] = field(default_factory=dict)
    freshness_lineage: dict[str, Any] = field(default_factory=dict)
    contract_payload: dict[str, Any] = field(default_factory=dict)
    projection_revision: int = 0
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


@dataclass(frozen=True)
class QuarantineRow:
    event_id: str
    ingested_seq: int
    reason_code: str
    reason_detail: str
    source_event_type: str
    tenant_id: str = ""
    environment: str = ""
    journey_id: str = ""
    fingerprint: str = ""
    first_seen_at: Optional[datetime] = None
    last_seen_at: Optional[datetime] = None
    occurrence_count: int = 1
    resolution_status: str = "unresolved"
    resolution_audit_ref: str = ""


@dataclass
class BatchProjectionMutation:
    """Contains all mutations derived from a batch of events to be atomically committed."""

    receipts: list[EventReceiptRow] = field(default_factory=list)
    identity_links: list[IdentityLinkRow] = field(default_factory=list)
    journeys: list[JourneyRow] = field(default_factory=list)
    stages: list[JourneyStageRow] = field(default_factory=list)
    loop_runs: list[LoopRunRow] = field(default_factory=list)
    quarantines: list[QuarantineRow] = field(default_factory=list)

    # Controller updates
    new_checkpoint_seq: int = 0
    source_high_watermark: int = 0
    # Source-side frontier proven under the canonical writer fence. Every source
    # row through this sequence was returned (and receives a disposition) or
    # was absent from the committed source snapshot.
    source_frontier_seq: int = 0
    backlog_count: int = 0
    mode: str = "live"
    status: str = "ok"
    accepted_live: bool = False
    deployment_sha: str = ""
    error_message: str = ""


class ProjectionStore:
    """Postgres implementation of the Trade Journey projection store."""

    def __init__(
        self,
        dsn: str,
        *,
        schema: str = DEFAULT_PROJECTION_SCHEMA,
        connect: Optional[Callable[..., Any]] = None,
        bootstrap: bool = False,
        timeout_seconds: float | None = None,
        connect_timeout_seconds: float | None = None,
        statement_timeout_seconds: float | None = None,
        lock_timeout_seconds: float | None = None,
        migration_statement_timeout_seconds: float | None = None,
        migration_lock_timeout_seconds: float | None = None,
        reuse_connections: bool = False,
    ) -> None:
        if not dsn:
            raise ValueError("Postgres DSN is required for ProjectionStore")
        if not schema.replace("_", "").isalnum():
            raise ValueError("Invalid schema name for ProjectionStore")
        self.dsn = dsn
        self.schema = schema
        base_timeout = (
            _validate_timeout(
                timeout_seconds,
                name="timeout_seconds",
                default=DEFAULT_PROJECTION_TIMEOUT_SECONDS,
            )
            if timeout_seconds is not None
            else DEFAULT_PROJECTION_TIMEOUT_SECONDS
        )
        self.connect_timeout_seconds = _validate_timeout(
            connect_timeout_seconds,
            name="connect_timeout_seconds",
            default=base_timeout,
        )
        self.statement_timeout_seconds = _validate_timeout(
            statement_timeout_seconds,
            name="statement_timeout_seconds",
            default=base_timeout,
        )
        self.lock_timeout_seconds = _validate_timeout(
            lock_timeout_seconds,
            name="lock_timeout_seconds",
            default=base_timeout,
        )
        self.migration_statement_timeout_seconds = _validate_timeout(
            migration_statement_timeout_seconds,
            name="migration_statement_timeout_seconds",
            default=DEFAULT_PROJECTION_MIGRATION_STATEMENT_TIMEOUT_SECONDS,
        )
        self.migration_lock_timeout_seconds = _validate_timeout(
            migration_lock_timeout_seconds,
            name="migration_lock_timeout_seconds",
            default=DEFAULT_PROJECTION_MIGRATION_LOCK_TIMEOUT_SECONDS,
        )
        if connect is None:
            try:
                import psycopg  # type: ignore[import]
            except ImportError as exc:
                raise RuntimeError("psycopg is required for ProjectionStore") from exc
            connect = psycopg.connect
        self._connect = connect
        self._reuse_connections = reuse_connections
        self._connection_lock = threading.Lock()
        self._connection = None
        self._connection_settings = None
        if bootstrap:
            self.bootstrap_schema()

    def _connect_db(
        self,
        *,
        statement_timeout_seconds: float | None = None,
        lock_timeout_seconds: float | None = None,
        autocommit: bool = False,
    ) -> Any:
        settings = (
            statement_timeout_seconds or self.statement_timeout_seconds,
            lock_timeout_seconds or self.lock_timeout_seconds,
            autocommit,
        )
        if self._reuse_connections:
            return self._reused_connection(settings)
        return self._open_connection(*settings)

    @contextmanager
    def _reused_connection(self, settings: tuple[float, float, bool]):
        # psycopg connections may cross threads, but a transaction must have
        # exclusive use. The worker and its to_thread maintenance share one slot.
        with self._connection_lock:
            conn = self._connection
            try:
                if conn is not None and (
                    conn.closed or self._connection_settings[2] != settings[2]
                ):
                    _safe_close_conn(conn)
                    conn = self._connection = None
                if conn is None:
                    conn = self._connection = self._open_connection(*settings)
                elif self._connection_settings != settings:
                    with conn.cursor() as cur:
                        cur.execute(
                            f"SET statement_timeout = {math.ceil(settings[0] * 1000)}; "
                            f"SET lock_timeout = {math.ceil(settings[1] * 1000)};"
                        )
                    conn.commit()
                self._connection_settings = settings
                yield conn
                conn.commit()
            except BaseException:
                # Never replay a possibly committed write. Discard the failed
                # session; the next tick reconnects through the bounded opener.
                if conn is not None:
                    _safe_close_conn(conn)
                self._connection = None
                self._connection_settings = None
                raise

    def close(self) -> None:
        with self._connection_lock:
            if self._connection is not None:
                _safe_close_conn(self._connection)
            self._connection = None
            self._connection_settings = None

    def _open_connection(
        self,
        statement_timeout_seconds: float | None = None,
        lock_timeout_seconds: float | None = None,
        autocommit: bool = False,
    ) -> Any:
        stmt_ms = int(math.ceil((statement_timeout_seconds or self.statement_timeout_seconds) * 1000.0))
        lock_ms = int(math.ceil((lock_timeout_seconds or self.lock_timeout_seconds) * 1000.0))
        connect_timeout_s = max(1, int(math.ceil(self.connect_timeout_seconds)))
        options = f"-c statement_timeout={stmt_ms} -c lock_timeout={lock_ms}"

        lock = threading.Lock()
        outcome: dict[str, Any] = {
            "status": "pending",
            "conn": None,
            "error": None,
        }
        done = threading.Event()

        def _worker() -> None:
            conn = None
            try:
                can_kwargs = _can_accept_kwargs(self._connect)
                if can_kwargs:
                    try:
                        kw: dict[str, Any] = {
                            "connect_timeout": connect_timeout_s,
                            "options": options,
                        }
                        if autocommit:
                            kw["autocommit"] = True
                        conn = self._connect(self.dsn, **kw)
                    except TypeError as exc:
                        if not _is_signature_mismatch_error(exc, self._connect):
                            raise
                        conn = None

                if conn is None:
                    conn = self._connect(self.dsn)
                    if autocommit and hasattr(conn, "autocommit"):
                        conn.autocommit = True
                    with conn.cursor() as cur:
                        cur.execute(
                            f"SET statement_timeout = {stmt_ms}; SET lock_timeout = {lock_ms};"
                        )

                with lock:
                    if outcome["status"] == "pending":
                        outcome["status"] = "success"
                        outcome["conn"] = conn
                        done.set()
                        return

                if conn is not None:
                    _safe_close_conn(conn)
            except BaseException as exc:
                if conn is not None:
                    _safe_close_conn(conn)
                with lock:
                    if outcome["status"] == "pending":
                        outcome["status"] = "error"
                        outcome["error"] = exc
            finally:
                done.set()

        t = threading.Thread(target=_worker, daemon=True, name="projection-store-connect")
        t.start()

        if not done.wait(timeout=self.connect_timeout_seconds):
            conn_to_close = None
            with lock:
                if outcome["status"] == "pending":
                    outcome["status"] = "timed_out"
                elif outcome["status"] == "success":
                    outcome["status"] = "timed_out"
                    conn_to_close = outcome["conn"]
                    outcome["conn"] = None
            if conn_to_close is not None:
                threading.Thread(
                    target=_safe_close_conn,
                    args=(conn_to_close,),
                    daemon=True,
                    name="projection-store-conn-cleanup",
                ).start()
            raise TimeoutError(
                f"ProjectionStore connection to database timed out after {self.connect_timeout_seconds}s"
            )

        with lock:
            if outcome["status"] == "error":
                raise outcome["error"]
            if outcome["status"] == "success":
                return outcome["conn"]
            raise TimeoutError(
                f"ProjectionStore connection to database timed out after {self.connect_timeout_seconds}s"
            )

    def _reconcile_runtime_ddl(self, cur: Any, runtime_role: str) -> None:
        """Transfer only known projection objects, in the bootstrap transaction."""
        from psycopg import sql as pgsql

        if self.schema != DEFAULT_PROJECTION_SCHEMA:
            raise ValueError("Runtime role upgrade requires the known projection schema")
        cur.execute("SELECT oid FROM pg_roles WHERE rolname=%s", (runtime_role,))
        runtime_oid = cur.fetchone()[0]
        cur.execute("SELECT oid, rolname FROM pg_roles WHERE rolname=current_user")
        migration_oid, migration_role = cur.fetchone()
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE oid<>%s AND "
            "(rolsuper OR rolcreaterole OR rolcreatedb OR oid=%s) "
            "AND pg_has_role(%s, oid, 'MEMBER'))",
            (runtime_oid, migration_oid, runtime_oid),
        )
        if cur.fetchone()[0]:
            raise ValueError("Runtime role upgrade refuses inherited administrative authority")
        cur.execute("SELECT oid, nspowner, nspacl FROM pg_namespace WHERE nspname=%s", (self.schema,))
        namespace = cur.fetchone()
        if namespace is None:
            return
        schema_oid, owner, _ = namespace
        if owner not in (runtime_oid, migration_oid):
            raise ValueError("Runtime role upgrade requires a known schema owner")
        # PUBLIC/inherited CREATE cannot be repaired without touching other roles.
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_namespace n, "
            "LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) a "
            "WHERE n.oid=%s AND a.privilege_type='CREATE' AND a.grantee<>%s "
            "AND (a.grantee=0 OR pg_has_role(%s, a.grantee, 'MEMBER')))",
            (schema_oid, runtime_oid, runtime_oid),
        )
        if cur.fetchone()[0]:
            raise ValueError("Runtime role upgrade refuses PUBLIC or inherited schema CREATE")
        cur.execute(
            "SELECT c.relname, c.relkind, c.relowner, p.relname FROM pg_class c "
            "LEFT JOIN pg_index i ON i.indexrelid=c.oid "
            "LEFT JOIN pg_class p ON p.oid=i.indrelid WHERE c.relnamespace=%s",
            (schema_oid,),
        )
        objects = cur.fetchall()
        if any(owner not in (runtime_oid, migration_oid) or not (
            kind == 'r' and name in PROJECTION_TABLES or kind == 'i' and parent in PROJECTION_TABLES
        ) for name, kind, owner, parent in objects):
            raise ValueError("Runtime role upgrade refuses unknown projection objects or owners")
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_proc WHERE pronamespace=%s) OR "
            "EXISTS (SELECT 1 FROM pg_type WHERE typnamespace=%s AND typrelid=0 AND typelem=0)",
            (schema_oid, schema_oid),
        )
        if cur.fetchone()[0]:
            raise ValueError("Runtime role upgrade refuses custom projection routines or types")
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_class c, "
            "LATERAL aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) a "
            "WHERE c.relnamespace=%s AND c.relkind='r' AND a.privilege_type='TRIGGER' "
            "AND a.grantee<>%s AND (a.grantee=0 OR pg_has_role(%s, a.grantee, 'MEMBER'))) "
            "OR EXISTS (SELECT 1 FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
            "WHERE c.relnamespace=%s AND NOT t.tgisinternal)",
            (schema_oid, runtime_oid, runtime_oid, schema_oid),
        )
        if cur.fetchone()[0]:
            raise ValueError("Runtime role upgrade refuses inherited TRIGGER or custom triggers")
        # All admission checks precede changes; failures below roll back ownership and ACLs.
        schema = pgsql.Identifier(self.schema)
        authority = pgsql.Identifier(migration_role)
        runtime = pgsql.Identifier(runtime_role)
        for name, kind, owner, _ in objects:
            if kind == 'r':
                table = pgsql.Identifier(name)
                if owner == runtime_oid:
                    cur.execute(pgsql.SQL("ALTER TABLE {}.{} OWNER TO {}").format(schema, table, authority))
                cur.execute(pgsql.SQL("REVOKE TRIGGER ON {}.{} FROM {} RESTRICT").format(schema, table, runtime))
        if namespace[1] == runtime_oid:
            cur.execute(pgsql.SQL("ALTER SCHEMA {} OWNER TO {}").format(schema, authority))
        cur.execute(pgsql.SQL("REVOKE CREATE ON SCHEMA {} FROM {} RESTRICT").format(schema, runtime))

    def bootstrap_schema(
        self,
        *,
        runtime_role: str | None = None,
        reconcile_runtime: bool = False,
        statement_timeout_seconds: float | None = None,
        lock_timeout_seconds: float | None = None,
    ) -> None:
        """Apply the versioned migration explicitly with migration credentials."""
        stmt_timeout = _validate_timeout(
            statement_timeout_seconds,
            name="statement_timeout_seconds",
            default=self.migration_statement_timeout_seconds,
        )
        lk_timeout = _validate_timeout(
            lock_timeout_seconds,
            name="lock_timeout_seconds",
            default=self.migration_lock_timeout_seconds,
        )
        migration_files = sorted(MIGRATIONS_DIR.glob("*.sql")) if MIGRATIONS_DIR.is_dir() else [INITIAL_MIGRATION_PATH]
        tx_files = [f for f in migration_files if "CONCURRENTLY" not in f.read_text(encoding="utf-8").upper()]
        concurrent_files = [f for f in migration_files if "CONCURRENTLY" in f.read_text(encoding="utf-8").upper()]

        def _apply_grants(cur: Any, role: str) -> None:
            from psycopg import sql as pgsql

            cur.execute(
                "SELECT has_schema_privilege(%s, n.oid, 'CREATE') OR "
                "pg_has_role(%s, n.nspowner, 'MEMBER') OR EXISTS ("
                "SELECT 1 FROM pg_class c WHERE c.relnamespace=n.oid "
                "AND (pg_has_role(%s, c.relowner, 'MEMBER') OR EXISTS ("
                "SELECT 1 FROM aclexplode(c.relacl) a WHERE a.privilege_type='TRIGGER' "
                "AND (a.grantee=0 OR pg_has_role(%s, a.grantee, 'MEMBER'))))) "
                "FROM pg_namespace n WHERE n.nspname=%s",
                (role, role, role, role, self.schema),
            )
            if cur.fetchone()[0]:
                raise ValueError("Projection runtime must not hold schema/table DDL authority")
            cur.execute(pgsql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                pgsql.Identifier(self.schema), pgsql.Identifier(role)
            ))
            cur.execute(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname=%s AND c.relkind='r'",
                (self.schema,),
            )
            existing = {r[0] for r in cur.fetchall()}
            for table in PROJECTION_TABLES:
                if table in existing:
                    cur.execute(pgsql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON {}.{} TO {}").format(
                        pgsql.Identifier(self.schema), pgsql.Identifier(table),
                        pgsql.Identifier(role),
                    ))

        with self._connect_db(
            statement_timeout_seconds=stmt_timeout,
            lock_timeout_seconds=lk_timeout,
        ) as conn, conn.cursor() as cur:
            if runtime_role is not None:
                cur.execute(
                    "SELECT rolsuper, rolcreaterole, rolcreatedb FROM pg_roles WHERE rolname=%s",
                    (runtime_role,),
                )
                role = cur.fetchone()
                if role is None or any(role):
                    raise ValueError("Projection runtime must be an existing non-admin role")
                if reconcile_runtime:
                    self._reconcile_runtime_ddl(cur, runtime_role)
            for migration_file in tx_files:
                cur.execute(migration_file.read_text(encoding="utf-8").replace(DEFAULT_PROJECTION_SCHEMA, self.schema))
            if runtime_role is not None:
                _apply_grants(cur, runtime_role)

        if concurrent_files:
            statements = []
            for migration_file in concurrent_files:
                content = migration_file.read_text(encoding="utf-8").replace(DEFAULT_PROJECTION_SCHEMA, self.schema)
                statements.extend(stmt.strip() for stmt in content.split(";") if stmt.strip())
            with self._connect_db(
                statement_timeout_seconds=stmt_timeout,
                lock_timeout_seconds=lk_timeout,
                autocommit=True,
            ) as conn, conn.cursor() as cur:
                self._apply_concurrent_statements(cur, statements, budget_seconds=stmt_timeout)

    def _apply_concurrent_statements(
        self,
        cur: Any,
        statements: Sequence[str],
        *,
        budget_seconds: float,
    ) -> None:
        """Run CONCURRENTLY migration statements under one absolute deadline.

        CREATE/DROP INDEX CONCURRENTLY wait for writers and for every older
        snapshot in the database through lock waits, so a short lock_timeout
        fails them whenever any transaction stays open briefly. Each statement
        instead gets statement_timeout = lock_timeout = the time left in the
        step. The whole step (catalog reads, repair, SQL, cleanup, verification)
        ends by ``budget_seconds``. A CREATE may use all of it so a blocker that
        ends anywhere inside the budget still lets the build succeed; if the
        budget is spent no cleanup time remains and the statement's own named
        INVALID index is reported as residue for the next bootstrap. Only indexes these
        statements name are ever dropped; any other INVALID index fails closed.
        """
        started = time.monotonic()
        final_deadline = started + budget_seconds
        main_deadline = final_deadline
        schema = self.schema
        known: list[str] = []
        expected: dict[str, _ExpectedIndex] = {}
        for stmt in statements:
            exp = _expected_concurrent_index(stmt)
            if exp and exp.name not in expected:
                expected[exp.name] = exp
                known.append(exp.name)

        def _mismatches(deadline: float) -> list[str]:
            """Existing objects with a migration index name but another identity."""
            _run(
                "SELECT c.relname, t.relname, i.indisunique, am.amname, "
                "i.indpred IS NOT NULL, i.indnkeyatts, "
                "(SELECT array_agg(pg_get_indexdef(i.indexrelid, k, true) ORDER BY k) "
                " FROM generate_series(1, i.indnkeyatts) k), "
                "i.indoption::int2[], "
                "(SELECT array_agg(CASE WHEN i.indcollation[k - 1] = COALESCE("
                "  (SELECT a.attcollation FROM pg_attribute a WHERE a.attrelid = i.indrelid "
                "   AND i.indkey[k - 1] > 0 AND a.attnum = i.indkey[k - 1]), "
                "  (SELECT ty.typcollation FROM pg_opclass oc2 "
                "   JOIN pg_type ty ON ty.oid = oc2.opcintype "
                "   WHERE oc2.oid = i.indclass[k - 1])) "
                " THEN NULL ELSE (SELECT co.collname FROM pg_collation co "
                "   WHERE co.oid = i.indcollation[k - 1]) END ORDER BY k) "
                " FROM generate_series(1, i.indnkeyatts) k), "
                "i.indnatts, "
                "(SELECT array_agg(oc.opcname || ':' || oc.opcdefault::text ORDER BY o.ord) "
                " FROM unnest(i.indclass::oid[]) WITH ORDINALITY o(oid, ord) "
                " JOIN pg_opclass oc ON oc.oid = o.oid), "
                "pg_get_expr(i.indpred, i.indrelid) "
                "FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "JOIN pg_class t ON t.oid = i.indrelid "
                "JOIN pg_am am ON am.oid = c.relam "
                "WHERE n.nspname = %s AND t.relnamespace = n.oid AND c.relname = ANY(%s) "
                "ORDER BY c.relname",
                (schema, known),
                deadline=deadline,
            )
            bad: list[str] = []
            seen: set[str] = set()
            for (relname, table, uniq, method, partial, nkeys,
                 keydefs, indopt, colls, natts, opcs, pred) in cur.fetchall():
                seen.add(relname)
                exp = expected[relname]
                if (table, bool(uniq), method, bool(partial), nkeys) != (
                    exp.table, exp.unique, exp.method, exp.partial, exp.key_columns,
                ) or natts != exp.key_columns + exp.include_columns:
                    bad.append(relname)
                    continue
                actual_keys = []
                for kdef, opt, coll, opc in zip(keydefs, indopt, colls, opcs):
                    opname, is_default = opc.rsplit(":", 1)
                    actual_keys.append((
                        _norm_sql(re.sub(r'\s+COLLATE\s+("(?:[^"]|"")*"|\w+)', "", kdef,
                                         flags=re.IGNORECASE)), bool(opt & 1),
                        None if is_default == "true" else opname.lower(),
                        bool(opt & 2), coll,
                    ))
                if tuple(actual_keys) != exp.keys or _norm_sql(pred or "") != exp.predicate:
                    bad.append(relname)
            # An index of that name on a table in another schema cannot exist
            # (names are schema-scoped), but a non-index relation could.
            _run(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = %s AND c.relname = ANY(%s) AND c.relkind NOT IN ('i','I') "
                "ORDER BY 1",
                (schema, known),
                deadline=deadline,
            )
            bad += [r[0] for r in cur.fetchall() if r[0] not in bad]
            return bad

        def _fail(message: str, *, index: str | None, phase: str, cleanup: str,
                  residue: tuple[str, ...] = (), cause: BaseException | None = None) -> None:
            elapsed = time.monotonic() - started
            full = (
                f"Projection concurrent migration failed closed: phase={phase} "
                f"index={index or '-'} cleanup={cleanup} "
                f"residue={','.join(residue) or 'none'} elapsed={elapsed:.1f}s "
                f"budget={budget_seconds:.1f}s. {message}"
            )
            logger.error(full)
            raise ProjectionConcurrentIndexError(
                full, index=index, phase=phase, cleanup=cleanup,
                residue=residue, budget_seconds=budget_seconds,
            ) from cause

        def _run(sql: str, params: Any = None, *, deadline: float) -> None:
            remaining_ms = int((deadline - time.monotonic()) * 1000.0)
            if remaining_ms < 1:
                raise TimeoutError("concurrent migration budget exhausted before statement")
            cur.execute(f"SET statement_timeout = {remaining_ms}")
            cur.execute(f"SET lock_timeout = {remaining_ms}")
            if params is None:
                cur.execute(sql)
            else:
                cur.execute(sql, params)

        def _invalid_indexes(names: Sequence[str] | None, *, deadline: float) -> list[str]:
            sql = (
                "SELECT c.relname FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = %s AND NOT i.indisvalid"
            )
            params: tuple[Any, ...] = (schema,)
            if names is not None:
                sql += " AND c.relname = ANY(%s)"
                params = (schema, list(names))
            _run(sql + " ORDER BY c.relname", params, deadline=deadline)
            return [row[0] for row in cur.fetchall()]

        def _reindex_residue(*, deadline: float) -> list[str]:
            # REINDEX CONCURRENTLY leftovers, valid or not, are never expected.
            _run(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = %s AND c.relkind IN ('i','I') "
                "AND c.relname ~ '_cc(new|old)[0-9]*$' ORDER BY 1",
                (schema,),
                deadline=deadline,
            )
            return [row[0] for row in cur.fetchall()]

        def _drop(name: str, *, deadline: float) -> None:
            _run(f'DROP INDEX CONCURRENTLY IF EXISTS "{schema}"."{name}"', deadline=deadline)

        try:
            try:
                invalid = _invalid_indexes(None, deadline=main_deadline)
            except Exception as exc:  # noqa: BLE001
                _fail("Could not read index validity.", index=None, phase="preflight",
                      cleanup="not_attempted", cause=exc)
            try:
                mismatched = _mismatches(main_deadline)
            except Exception as exc:  # noqa: BLE001
                _fail("Could not read index identity.", index=None, phase="preflight",
                      cleanup="not_attempted", cause=exc)
            if mismatched:
                _fail(
                    "Existing objects use a migration index name but are not the expected index "
                    f"(wrong table or definition): {', '.join(mismatched)}. Nothing was changed; "
                    "inspect and resolve them manually.",
                    index=mismatched[0], phase="preflight", cleanup="not_attempted",
                )
            try:
                residue_idx = _reindex_residue(deadline=main_deadline)
            except Exception as exc:  # noqa: BLE001
                _fail("Could not read _ccnew/_ccold residue.", index=None, phase="preflight",
                      cleanup="not_attempted", cause=exc)
            if residue_idx:
                _fail(
                    "REINDEX _ccnew/_ccold index residue exists (valid or INVALID): "
                    f"{', '.join(residue_idx)}. Nothing was changed; inspect and resolve it manually.",
                    index=residue_idx[0], phase="preflight", cleanup="not_attempted",
                )
            unexpected = [name for name in invalid if name not in known]
            if unexpected:
                _fail(
                    "INVALID indexes not named by any CONCURRENTLY migration statement "
                    f"(possibly REINDEX _ccnew/_ccold leftovers): {', '.join(unexpected)}. "
                    "Nothing was changed; inspect and resolve them manually.",
                    index=unexpected[0], phase="preflight", cleanup="not_attempted",
                )
            for name in invalid:
                # A failed CONCURRENTLY build leaves its named entry INVALID.
                # Drop and recreate it instead of REINDEX, which would add _ccnew.
                logger.warning("Dropping INVALID migration index %s.%s before rebuild", schema, name)
                try:
                    _drop(name, deadline=main_deadline)
                except Exception as exc:  # noqa: BLE001
                    _fail(
                        f"Could not drop pre-existing INVALID index ({exc}). It is unchanged "
                        "and the next bootstrap retries after the blocking transaction ends.",
                        index=name, phase="drop_invalid", cleanup="not_attempted",
                        residue=(name,), cause=exc,
                    )
            for stmt in statements:
                name = _concurrent_index_name(stmt)
                if name is None:
                    _run(stmt, deadline=main_deadline)
                    continue
                try:
                    _run(stmt, deadline=main_deadline)
                except Exception as exc:  # noqa: BLE001
                    wait = "lock/snapshot wait" if _is_timeout_error(exc) or isinstance(exc, TimeoutError) else "error"
                    cleanup = "not_needed"
                    residue: tuple[str, ...] = ()
                    try:
                        if _invalid_indexes([name], deadline=final_deadline):
                            _drop(name, deadline=final_deadline)
                            cleanup = "completed"
                    except Exception:  # noqa: BLE001
                        cleanup = "not_completed"
                        residue = (name,)
                    _fail(
                        f"CREATE INDEX CONCURRENTLY ended by {wait}: {exc}. "
                        + ("The INVALID index remains and is never treated as deployed; the next "
                           "bootstrap drops and rebuilds it after the blocking transaction ends."
                           if residue else "No INVALID index from this attempt remains."),
                        index=name, phase="create", cleanup=cleanup, residue=residue, cause=exc,
                    )
            try:
                _run(
                    "SELECT m.name FROM unnest(%s::text[]) AS m(name) WHERE NOT EXISTS ("
                    "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "JOIN pg_class t ON t.oid = i.indrelid "
                    "WHERE n.nspname = %s AND c.relname = m.name AND i.indisvalid AND i.indisready "
                    "AND t.relnamespace = n.oid AND t.relname = (SELECT x.tbl FROM unnest(%s::text[], %s::text[]) AS x(nm, tbl) WHERE x.nm = m.name)) "
                    "ORDER BY 1",
                    (known, schema, known, [expected[n].table for n in known]),
                    deadline=final_deadline,
                )
                not_valid = [row[0] for row in cur.fetchall()]
                not_valid += [n for n in _invalid_indexes(None, deadline=final_deadline) if n not in not_valid]
                not_valid += [n for n in _mismatches(final_deadline) if n not in not_valid]
                not_valid += [n for n in _reindex_residue(deadline=final_deadline) if n not in not_valid]
            except Exception as exc:  # noqa: BLE001
                _fail("Could not verify index validity.", index=None, phase="verify",
                      cleanup="not_needed", cause=exc)
            if not_valid:
                _fail(
                    f"Indexes missing or INVALID after apply: {', '.join(not_valid)}.",
                    index=not_valid[0], phase="verify", cleanup="not_needed",
                )
            logger.info(
                "Projection concurrent migration step complete in %.1fs (budget %.1fs)",
                time.monotonic() - started, budget_seconds,
            )
        finally:
            try:
                cur.execute("RESET statement_timeout")
                cur.execute("RESET lock_timeout")
            except Exception:  # noqa: BLE001
                pass

    def _controller_query(self, *, for_update: bool = False) -> str:
        lock_clause = " FOR UPDATE" if for_update else ""
        return (
            f"SELECT {CONTROLLER_COLUMNS} FROM {self.schema}.controller "
            f"WHERE controller_id=%s AND tenant_scope=%s AND environment_scope=%s{lock_clause}"
        )

    def get_controller_state(
        self, controller_id: str, tenant_scope: str, environment_scope: str
    ) -> Optional[ControllerStateRow]:
        """Loads controller state row without locking."""
        with self._connect_db() as conn, conn.cursor() as cur:
            cur.execute(
                self._controller_query(),
                (controller_id, tenant_scope, environment_scope),
            )
            row = cur.fetchone()
            if not row:
                return None
            return ControllerStateRow(*row)

    def adopt_legacy_baseline(
        self,
        *,
        controller_id: str,
        migration_controller_id: str,
        tenant_scope: str,
        environment_scope: str,
        checkpoint_seq: int,
        deployment_sha: str,
        expected_receipts: int,
        expected_journeys: int,
        expected_loop_runs: int,
    ) -> ControllerStateRow:
        """Seed a non-live controller from an accepted legacy projection.

        This recovery-only operation is deliberately narrower than a normal
        checkpoint update. It fails closed unless the migration controller
        and exact baseline row counts are already durable, no live controller
        exists, no unresolved quarantine remains, and every retained stage
        offset is at or below the accepted legacy checkpoint. A byte-for-byte
        retry of an already adopted baseline is idempotent.

        Adoption never grants read authority: the new controller remains in
        ``recovery``/``repair_only`` with ``accepted_live=false`` until the
        shadow worker polls the retained PostgreSQL source to zero backlog.
        """

        if not controller_id or not migration_controller_id:
            raise ProjectionStoreException("Legacy baseline controller IDs are required")
        if controller_id == migration_controller_id:
            raise ProjectionStoreException(
                "Legacy baseline migration and live controller IDs must be distinct"
            )
        if checkpoint_seq <= 0:
            raise ProjectionStoreException("Legacy baseline checkpoint must be positive")
        expected = {
            "event_receipts": expected_receipts,
            "journeys": expected_journeys,
            "loop_runs": expected_loop_runs,
        }
        if any(value < 0 for value in expected.values()):
            raise ProjectionStoreException("Legacy baseline expected counts must be non-negative")

        def scoped_count(cur: Any, table: str) -> int:
            cur.execute(
                f"""
                SELECT COUNT(*) FROM {self.schema}.{table}
                WHERE (%s IN ('', '*') OR tenant_id=%s)
                  AND (%s IN ('', '*') OR environment=%s)
                """,
                (tenant_scope, tenant_scope, environment_scope, environment_scope),
            )
            return int(cur.fetchone()[0])

        controller_args = (controller_id, tenant_scope, environment_scope)
        migration_args = (
            migration_controller_id,
            tenant_scope,
            environment_scope,
        )

        with self._connect_db() as conn, conn.cursor() as cur:
            # Stable lock order prevents an accidental concurrent shadow start
            # from racing the baseline adoption.
            lock_ids = sorted(
                {
                    controller_advisory_lock_id(
                        controller_id, tenant_scope, environment_scope
                    ),
                    controller_advisory_lock_id(
                        migration_controller_id, tenant_scope, environment_scope
                    ),
                }
            )
            for lock_id in lock_ids:
                cur.execute("SELECT pg_try_advisory_xact_lock(%s)", (lock_id,))
                if not cur.fetchone()[0]:
                    raise ProjectionStoreException(
                        "Could not acquire both legacy baseline controller locks"
                    )

            cur.execute(self._controller_query(for_update=True), controller_args)
            existing_live = cur.fetchone()
            if existing_live is not None:
                existing = ControllerStateRow(*existing_live)
                if (
                    existing.checkpoint_seq == checkpoint_seq
                    and existing.source_high_watermark == checkpoint_seq
                    and existing.backlog_count == 0
                    and existing.deployment_sha == deployment_sha
                    and existing.mode == "recovery"
                    and existing.status == "repair_only"
                    and not existing.accepted_live
                    and existing.unresolved_quarantine_count == 0
                ):
                    return existing
                raise ProjectionStoreException(
                    "Live controller already exists and does not match the accepted legacy baseline"
                )

            cur.execute(self._controller_query(for_update=True), migration_args)
            migration_row = cur.fetchone()
            if migration_row is None:
                raise ProjectionStoreException(
                    "Legacy baseline migration controller is not durable"
                )
            migration = ControllerStateRow(*migration_row)
            if migration.accepted_live or migration.mode != "backfill":
                raise ProjectionStoreException(
                    "Legacy baseline migration controller has an unsafe mode or live admission"
                )

            observed = {
                table: scoped_count(cur, table)
                for table in ("event_receipts", "journeys", "loop_runs")
            }
            if observed != expected:
                raise ProjectionStoreException(
                    f"Legacy baseline count mismatch: expected {expected}, observed {observed}"
                )

            cur.execute(
                f"""
                SELECT COALESCE(MAX(source_ingested_seq), 0)
                FROM {self.schema}.journey_stages
                WHERE (%s IN ('', '*') OR tenant_id=%s)
                  AND (%s IN ('', '*') OR environment=%s)
                """,
                (tenant_scope, tenant_scope, environment_scope, environment_scope),
            )
            maximum_stage_offset = int(cur.fetchone()[0])
            if maximum_stage_offset > checkpoint_seq:
                raise ProjectionStoreException(
                    "Legacy baseline stage offset exceeds the accepted checkpoint"
                )

            cur.execute(
                f"""
                SELECT COUNT(*) FROM {self.schema}.quarantine
                WHERE resolution_status='unresolved'
                  AND (%s IN ('', '*') OR tenant_id=%s)
                  AND (%s IN ('', '*') OR environment=%s)
                """,
                (tenant_scope, tenant_scope, environment_scope, environment_scope),
            )
            if int(cur.fetchone()[0]) != 0:
                raise ProjectionStoreException(
                    "Legacy baseline has unresolved quarantine; refusing live cursor seed"
                )

            now = datetime.now(timezone.utc)
            cur.execute(
                f"""
                UPDATE {self.schema}.controller
                SET checkpoint_seq=%s,
                    source_high_watermark=%s,
                    backlog_count=0,
                    deployment_sha=%s,
                    mode='backfill',
                    status='ready',
                    accepted_live=FALSE,
                    last_backfill_at=%s,
                    last_error_message='',
                    unresolved_quarantine_count=0,
                    updated_at=%s
                WHERE controller_id=%s AND tenant_scope=%s AND environment_scope=%s
                """,
                (
                    checkpoint_seq,
                    checkpoint_seq,
                    deployment_sha,
                    now,
                    now,
                    *migration_args,
                ),
            )
            cur.execute(
                f"""
                INSERT INTO {self.schema}.controller (
                    controller_id, tenant_scope, environment_scope,
                    checkpoint_seq, source_high_watermark, backlog_count,
                    projection_revision, deployment_sha, mode, status,
                    accepted_live, last_poll_at, last_success_at,
                    last_recovery_at, last_error_message,
                    unresolved_quarantine_count, updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s, 0, %s, %s,
                    'recovery', 'repair_only', FALSE, %s, %s, %s, '', 0, %s
                )
                RETURNING {CONTROLLER_COLUMNS}
                """,
                (
                    controller_id,
                    tenant_scope,
                    environment_scope,
                    checkpoint_seq,
                    checkpoint_seq,
                    migration.projection_revision,
                    deployment_sha,
                    now,
                    now,
                    now,
                    now,
                ),
            )
            return ControllerStateRow(*cur.fetchone())

    def resolve_identity(
        self, tenant_id: str, environment: str, identifier_type: str, identifier_value: str
    ) -> Optional[str]:
        """Resolves an identity link to a journey_id."""
        sql = f"""
        SELECT journey_id FROM {self.schema}.identity_links
        WHERE tenant_id=%s AND environment=%s AND identifier_type=%s AND identifier_value=%s
        """
        with self._connect_db() as conn, conn.cursor() as cur:
            cur.execute(sql, (tenant_id, environment, identifier_type, identifier_value))
            row = cur.fetchone()
            return row[0] if row else None

    def resolve_identities(
        self, keys: Sequence[tuple[str, str, str, str]],
    ) -> dict[tuple[str, str, str, str], str | None]:
        """Load scoped identity bindings, including misses, in chunks of 1000.

        All chunks share one connection. The caller owns the batch-local map
        and may replace misses as earlier source events establish bindings.
        """
        requested = tuple(sorted(set(keys)))
        bindings = dict.fromkeys(requested)
        if not requested:
            return bindings
        with self._connect_db() as conn, conn.cursor() as cur:
            for start in range(0, len(requested), 1000):
                chunk = requested[start:start + 1000]
                placeholders = ", ".join(["(%s, %s, %s, %s)"] * len(chunk))
                cur.execute(
                    f"""
                    SELECT link.tenant_id, link.environment, link.identifier_type,
                           link.identifier_value, link.journey_id
                    FROM {self.schema}.identity_links AS link
                    JOIN (VALUES {placeholders}) AS requested
                        (tenant_id, environment, identifier_type, identifier_value)
                      ON link.tenant_id = requested.tenant_id
                     AND link.environment = requested.environment
                     AND link.identifier_type = requested.identifier_type
                     AND link.identifier_value = requested.identifier_value
                    """,
                    tuple(value for key in chunk for value in key),
                )
                for row in cur.fetchall():
                    bindings[tuple(row[:4])] = row[4]
        return bindings

    def get_receipt(self, event_id: str) -> Optional[EventReceiptRow]:
        """Gets an event receipt by event_id."""
        return self.get_receipts((event_id,)).get(event_id)

    def get_receipts(self, event_ids: list[str] | tuple[str, ...]) -> dict[str, EventReceiptRow]:
        """Load a batch's existing receipts with one indexed query.

        The relational projector performs this preflight before it starts
        reduction.  Keeping it set-based is important: a 500-row source poll
        must not turn into 500 short-lived database connections just to learn
        that all of its event IDs are new.
        """

        requested = tuple(sorted({str(event_id) for event_id in event_ids if event_id}))
        if not requested:
            return {}
        sql = f"""
        SELECT event_id, ingested_seq, fingerprint, tenant_id, environment, journey_id, loop_run_id,
               source_event_type, created_at, disposition, projection_revision, projected_at
        FROM {self.schema}.event_receipts
        WHERE event_id = ANY(%s)
        ORDER BY event_id
        """
        with self._connect_db() as conn, conn.cursor() as cur:
            cur.execute(sql, (list(requested),))
            return {str(row[0]): EventReceiptRow(*row) for row in cur.fetchall()}

    def load_journey_stage_events(
        self, tenant_id: str, environment: str, journey_id: str
    ) -> list[dict[str, Any]]:
        """Load one aggregate's bounded stage contract slice for reduction.

        This is intentionally a per-journey lookup, never a whole-projection
        snapshot.  The relational worker uses it only to hydrate an aggregate
        touched by its current source batch before it derives that aggregate's
        next summary.
        """

        key = (tenant_id, environment, journey_id)
        return self.load_journey_stage_events_bulk((key,))[key]

    @staticmethod
    def _decode_stage_contract_fields(value: Any) -> dict[str, Any]:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError as exc:
                raise ProjectionStoreException(
                    "stored journey stage contract_fields is not valid JSON"
                ) from exc
        if not isinstance(value, Mapping):
            raise ProjectionStoreException(
                "stored journey stage contract_fields is not an object"
            )
        return dict(value)

    def load_journey_stage_events_bulk(
        self, keys: list[tuple[str, str, str]] | tuple[tuple[str, str, str], ...],
    ) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
        """Hydrate every aggregate touched by one batch with one bounded read.

        The request CTE keeps the lookup bounded to the current batch's
        aggregate keys while avoiding one connection/query per journey.  A
        ``LEFT JOIN`` intentionally retains keys with no durable stages so
        callers can distinguish an empty new aggregate from a missing result.
        """

        requested = tuple(sorted(set(keys)))
        result: dict[tuple[str, str, str], list[dict[str, Any]]] = {
            key: [] for key in requested
        }
        if not requested:
            return result
        tenant_ids, environments, journey_ids = zip(*requested)
        sql = f"""
        WITH requested(tenant_id, environment, journey_id) AS (
            SELECT * FROM unnest(%s::text[], %s::text[], %s::text[])
        )
        SELECT requested.tenant_id, requested.environment, requested.journey_id,
               stage.contract_fields
        FROM requested
        LEFT JOIN {self.schema}.journey_stages AS stage
          ON stage.tenant_id = requested.tenant_id
         AND stage.environment = requested.environment
         AND stage.journey_id = requested.journey_id
        ORDER BY requested.tenant_id, requested.environment, requested.journey_id,
                 stage.event_sequence, stage.stage_ordinal, stage.occurred_at,
                 stage.source_ingested_seq, stage.source_event_id
        """
        with self._connect_db() as conn, conn.cursor() as cur:
            cur.execute(sql, (list(tenant_ids), list(environments), list(journey_ids)))
            rows = cur.fetchall()
        for row in rows:
            if isinstance(row, tuple):
                tenant_id, environment, journey_id, value = row
            else:
                tenant_id = row["tenant_id"]
                environment = row["environment"]
                journey_id = row["journey_id"]
                value = row["contract_fields"]
            if value is None:
                continue
            key = (str(tenant_id), str(environment), str(journey_id))
            result[key].append(self._decode_stage_contract_fields(value))
        return result

    def execute_batch_transaction(
        self,
        controller_id: str,
        tenant_scope: str,
        environment_scope: str,
        mutation: BatchProjectionMutation,
    ) -> ControllerStateRow:
        """
        Executes a single atomic batch transaction:
        1. Takes non-blocking Postgres advisory lock for controller (fails fast if locked).
        2. Locks controller row FOR UPDATE (creates default row if missing).
        3. Atomically claims event receipts & detects conflicts / exact duplicates.
        4. Upserts identity links & checks for identity conflicts.
        5. Upserts journey stages, journeys, loop runs, receipts, quarantines.
        6. Advances controller revision and contiguous checkpoint atomically.
        """
        has_derived_mutations = any(
            (
                mutation.identity_links,
                mutation.journeys,
                mutation.stages,
                mutation.loop_runs,
                mutation.quarantines,
            )
        )
        if has_derived_mutations and not mutation.receipts:
            raise ProjectionStoreException(
                "Projection row mutations require at least one durable event receipt"
            )

        mode = mutation.mode.lower()
        if mode not in {"live", "backfill", "recovery", "replay"}:
            raise ProjectionStoreException(f"Unsupported projection mode: {mutation.mode}")
        if mutation.source_high_watermark < 0 or mutation.backlog_count < 0:
            raise ProjectionStoreException(
                "Controller high watermark and backlog must be non-negative"
            )

        def validate_scope(kind: str, tenant_id: str, environment: str) -> None:
            if tenant_scope not in {"", "*"} and tenant_id not in {"", tenant_scope}:
                raise ProjectionStoreException(
                    f"{kind} tenant {tenant_id!r} is outside controller scope {tenant_scope!r}"
                )
            if (
                environment_scope not in {"", "*"}
                and environment not in {"", environment_scope}
            ):
                raise ProjectionStoreException(
                    f"{kind} environment {environment!r} is outside controller scope {environment_scope!r}"
                )

        for receipt in mutation.receipts:
            validate_scope("receipt", receipt.tenant_id, receipt.environment)
        for link in mutation.identity_links:
            validate_scope("identity link", link.tenant_id, link.environment)
        for journey in mutation.journeys:
            validate_scope("journey", journey.tenant_id, journey.environment)
        for stage in mutation.stages:
            validate_scope("stage", stage.tenant_id, stage.environment)
        for loop_run in mutation.loop_runs:
            validate_scope("loop run", loop_run.tenant_id, loop_run.environment)
        for quarantine in mutation.quarantines:
            validate_scope("quarantine", quarantine.tenant_id, quarantine.environment)

        receipt_keys = {
            (receipt.event_id, receipt.ingested_seq) for receipt in mutation.receipts
        }
        receipt_event_ids = {event_id for event_id, _ in receipt_keys}
        receipt_journey_keys = {
            (receipt.tenant_id, receipt.environment, receipt.journey_id)
            for receipt in mutation.receipts
            if receipt.journey_id
        }
        receipt_loop_keys = {
            (receipt.tenant_id, receipt.environment, receipt.loop_run_id)
            for receipt in mutation.receipts
            if receipt.loop_run_id
        }
        if any(
            (link.tenant_id, link.environment, link.journey_id)
            not in receipt_journey_keys
            for link in mutation.identity_links
        ):
            raise ProjectionStoreException(
                "Every identity link mutation must be owned by a journey receipt in the same batch"
            )
        if any(
            (journey.tenant_id, journey.environment, journey.journey_id)
            not in receipt_journey_keys
            for journey in mutation.journeys
        ):
            raise ProjectionStoreException(
                "Every journey mutation must be owned by a journey receipt in the same batch"
            )
        if any(stage.source_event_id not in receipt_event_ids for stage in mutation.stages):
            raise ProjectionStoreException(
                "Every stage mutation must reference an event receipt in the same batch"
            )
        if any(
            (loop_run.tenant_id, loop_run.environment, loop_run.loop_run_id)
            not in receipt_loop_keys
            and (
                not loop_run.journey_id
                or (loop_run.tenant_id, loop_run.environment, loop_run.journey_id)
                not in receipt_journey_keys
            )
            for loop_run in mutation.loop_runs
        ):
            raise ProjectionStoreException(
                "Every loop run mutation must be owned by a loop or journey receipt in the same batch"
            )
        if any(
            (quarantine.event_id, quarantine.ingested_seq) not in receipt_keys
            for quarantine in mutation.quarantines
        ):
            raise ProjectionStoreException(
                "Every quarantine mutation must reference its event receipt in the same batch"
            )

        effective_accepted_live = mode == "live" and mutation.accepted_live
        lock_id = controller_advisory_lock_id(
            controller_id, tenant_scope, environment_scope
        )

        with self._connect_db() as conn:
            with conn.cursor() as cur:
                # 1. Non-blocking advisory lock
                cur.execute("SELECT pg_try_advisory_xact_lock(%s)", (lock_id,))
                lock_acquired = cur.fetchone()[0]
                if not lock_acquired:
                    raise ProjectionStoreException(
                        f"Could not acquire advisory lock for controller {controller_id} ({tenant_scope}/{environment_scope})"
                    )

                # 2. Lock controller row FOR UPDATE
                cur.execute(
                    self._controller_query(for_update=True),
                    (controller_id, tenant_scope, environment_scope),
                )
                ctrl_row = cur.fetchone()
                if ctrl_row is None:
                    cur.execute(
                        f"""
                        INSERT INTO {self.schema}.controller (
                            controller_id, tenant_scope, environment_scope, checkpoint_seq,
                            source_high_watermark, backlog_count, projection_revision, deployment_sha,
                            mode, status, accepted_live
                        ) VALUES (%s, %s, %s, 0, 0, 0, 0, %s, %s, %s, %s)
                        """,
                        (
                            controller_id,
                            tenant_scope,
                            environment_scope,
                            mutation.deployment_sha,
                            mutation.mode,
                            mutation.status,
                            effective_accepted_live,
                        ),
                    )
                    curr_checkpoint_seq = 0
                    curr_revision = 0
                    curr_source_high_watermark = 0
                else:
                    curr_checkpoint_seq = ctrl_row[3]
                    curr_revision = ctrl_row[6]
                    curr_source_high_watermark = ctrl_row[4]

                now = datetime.now(timezone.utc)

                # 3. Claim receipts before any derived mutation. The initial read
                # distinguishes an already-durable exact retry from a concurrent
                # transaction that wins the global event_id claim after our read.
                # The latter fails this whole transaction rather than letting two
                # controller locks commit derived rows for one receipt.
                new_receipts: list[EventReceiptRow] = []
                exact_duplicate_receipts: list[EventReceiptRow] = []
                unique_receipts: dict[str, EventReceiptRow] = {}
                for receipt in mutation.receipts:
                    prior_receipt = unique_receipts.get(receipt.event_id)
                    if prior_receipt is not None:
                        if prior_receipt.fingerprint != receipt.fingerprint:
                            raise ConflictingDuplicateException(
                                f"Event {receipt.event_id} has conflicting fingerprints within one batch"
                            )
                        continue
                    unique_receipts[receipt.event_id] = receipt

                claimed_revision = curr_revision + 1
                ordered_receipts = tuple(
                    sorted(unique_receipts.values(), key=lambda item: item.event_id)
                )
                event_ids = [receipt.event_id for receipt in ordered_receipts]
                # Set-based preflight preserves the old distinction between a
                # durable exact retry and an input fingerprint conflict, while
                # avoiding one round trip for every event in a 500-row poll.
                cur.execute(
                    f"SELECT event_id, fingerprint FROM {self.schema}.event_receipts "
                    "WHERE event_id = ANY(%s)",
                    (event_ids,),
                )
                existing_fingerprints = {
                    str(event_id): str(fingerprint)
                    for event_id, fingerprint in cur.fetchall()
                }
                receipts_to_claim: list[EventReceiptRow] = []
                for receipt in ordered_receipts:
                    existing_fp = existing_fingerprints.get(receipt.event_id)
                    if existing_fp is None:
                        receipts_to_claim.append(receipt)
                        continue
                    if existing_fp != receipt.fingerprint:
                        raise ConflictingDuplicateException(
                            f"Event {receipt.event_id} reused with conflicting fingerprint "
                            f"{receipt.fingerprint} vs {existing_fp}"
                        )
                    exact_duplicate_receipts.append(receipt)

                if receipts_to_claim:
                    values_sql = ", ".join(
                        "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                        for _ in receipts_to_claim
                    )
                    insert_params: list[Any] = []
                    for receipt in receipts_to_claim:
                        insert_params.extend(
                            (
                                receipt.event_id,
                                receipt.ingested_seq,
                                receipt.fingerprint,
                                receipt.tenant_id,
                                receipt.environment,
                                receipt.journey_id,
                                receipt.loop_run_id,
                                receipt.source_event_type,
                                receipt.created_at,
                                receipt.disposition,
                                claimed_revision,
                                now,
                            )
                        )
                    cur.execute(
                        f"""
                        INSERT INTO {self.schema}.event_receipts (
                            event_id, ingested_seq, fingerprint, tenant_id, environment,
                            journey_id, loop_run_id, source_event_type, created_at, disposition,
                            projection_revision, projected_at
                        ) VALUES {values_sql}
                        ON CONFLICT DO NOTHING
                        RETURNING event_id, fingerprint
                        """,
                        tuple(insert_params),
                    )
                    claimed_fingerprints = {
                        str(event_id): str(fingerprint)
                        for event_id, fingerprint in cur.fetchall()
                    }
                    lost_claims = [
                        receipt
                        for receipt in receipts_to_claim
                        if receipt.event_id not in claimed_fingerprints
                    ]
                    new_receipts.extend(
                        receipt
                        for receipt in receipts_to_claim
                        if claimed_fingerprints.get(receipt.event_id) == receipt.fingerprint
                    )
                    if lost_claims:
                        cur.execute(
                            f"SELECT event_id, fingerprint FROM {self.schema}.event_receipts "
                            "WHERE event_id = ANY(%s)",
                            ([receipt.event_id for receipt in lost_claims],),
                        )
                        concurrent_fingerprints = {
                            str(event_id): str(fingerprint)
                            for event_id, fingerprint in cur.fetchall()
                        }
                        receipt = lost_claims[0]
                        existing_fp = concurrent_fingerprints.get(receipt.event_id)
                        if existing_fp != receipt.fingerprint:
                            raise ConflictingDuplicateException(
                                f"Event {receipt.event_id} lost its receipt claim with fingerprint "
                                f"{receipt.fingerprint} vs {existing_fp or '<missing>'}"
                            )
                        raise ConcurrentReceiptClaimException(
                            f"Event {receipt.event_id} was claimed concurrently by another projection transaction"
                        )

                if mutation.receipts and not new_receipts:
                    # Every event is already durable with the same fingerprint. Ignore
                    # all caller-supplied derived mutations so retries cannot rewrite
                    # stages or aggregates with non-canonical retry payloads.
                    cur.execute(
                        self._controller_query(),
                        (controller_id, tenant_scope, environment_scope),
                    )
                    return ControllerStateRow(*cur.fetchone())

                next_revision = claimed_revision if new_receipts else curr_revision
                new_event_ids = {receipt.event_id for receipt in new_receipts}
                new_receipt_keys = {
                    (receipt.event_id, receipt.ingested_seq)
                    for receipt in new_receipts
                }
                new_journey_keys = {
                    (receipt.tenant_id, receipt.environment, receipt.journey_id)
                    for receipt in new_receipts
                    if receipt.journey_id
                }
                duplicate_journey_keys = {
                    (receipt.tenant_id, receipt.environment, receipt.journey_id)
                    for receipt in exact_duplicate_receipts
                    if receipt.journey_id
                }
                new_loop_keys = {
                    (receipt.tenant_id, receipt.environment, receipt.loop_run_id)
                    for receipt in new_receipts
                    if receipt.loop_run_id
                }
                duplicate_loop_keys = {
                    (receipt.tenant_id, receipt.environment, receipt.loop_run_id)
                    for receipt in exact_duplicate_receipts
                    if receipt.loop_run_id
                }

                ambiguous_journey_keys = new_journey_keys & duplicate_journey_keys
                if any(
                    (row.tenant_id, row.environment, row.journey_id)
                    in ambiguous_journey_keys
                    for row in (*mutation.identity_links, *mutation.journeys)
                ):
                    raise ProjectionStoreException(
                        "Mixed duplicate/new batch has ambiguous journey-derived mutations; retry new receipts separately"
                    )
                ambiguous_loop_keys = new_loop_keys & duplicate_loop_keys
                if any(
                    (row.tenant_id, row.environment, row.loop_run_id)
                    in ambiguous_loop_keys
                    for row in mutation.loop_runs
                ):
                    raise ProjectionStoreException(
                        "Mixed duplicate/new batch has ambiguous loop-derived mutations; retry new receipts separately"
                    )

                effective_identity_links = [
                    link
                    for link in mutation.identity_links
                    if (link.tenant_id, link.environment, link.journey_id)
                    in new_journey_keys
                    and link.identifier_type not in SHARED_IDENTIFIER_TYPES
                ]
                effective_journeys = [
                    journey
                    for journey in mutation.journeys
                    if (journey.tenant_id, journey.environment, journey.journey_id)
                    in new_journey_keys
                ]
                effective_stages = [
                    stage
                    for stage in mutation.stages
                    if stage.source_event_id in new_event_ids
                ]
                effective_loop_runs = [
                    loop_run
                    for loop_run in mutation.loop_runs
                    if (
                        loop_run.tenant_id,
                        loop_run.environment,
                        loop_run.loop_run_id,
                    )
                    in new_loop_keys
                    or (
                        bool(loop_run.journey_id)
                        and (
                            loop_run.tenant_id,
                            loop_run.environment,
                            loop_run.journey_id,
                        )
                        in new_journey_keys
                    )
                ]
                effective_quarantines = [
                    quarantine
                    for quarantine in mutation.quarantines
                    if (quarantine.event_id, quarantine.ingested_seq)
                    in new_receipt_keys
                ]

                # 4. Process identity links & check for identity conflicts
                for link in effective_identity_links:
                    cur.execute(
                        f"""
                        SELECT journey_id FROM {self.schema}.identity_links
                        WHERE tenant_id=%s AND environment=%s AND identifier_type=%s AND identifier_value=%s
                        """,
                        (link.tenant_id, link.environment, link.identifier_type, link.identifier_value),
                    )
                    existing_link = cur.fetchone()
                    if existing_link is not None and existing_link[0] != link.journey_id:
                        raise IdentityConflictException(
                            f"Identity link ({link.identifier_type}={link.identifier_value}) already bound to journey {existing_link[0]}, cannot rebind to {link.journey_id}"
                        )

                    cur.execute(
                        f"""
                        INSERT INTO {self.schema}.identity_links (
                            tenant_id, environment, identifier_type, identifier_value, journey_id,
                            first_ingested_seq, last_ingested_seq, first_occurred_at,
                            last_occurred_at, created_at, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (tenant_id, environment, identifier_type, identifier_value)
                        DO UPDATE SET
                            first_ingested_seq = LEAST({self.schema}.identity_links.first_ingested_seq, EXCLUDED.first_ingested_seq),
                            last_ingested_seq = GREATEST({self.schema}.identity_links.last_ingested_seq, EXCLUDED.last_ingested_seq),
                            first_occurred_at = LEAST({self.schema}.identity_links.first_occurred_at, EXCLUDED.first_occurred_at),
                            last_occurred_at = GREATEST({self.schema}.identity_links.last_occurred_at, EXCLUDED.last_occurred_at),
                            updated_at = EXCLUDED.updated_at
                        """,
                        (
                            link.tenant_id,
                            link.environment,
                            link.identifier_type,
                            link.identifier_value,
                            link.journey_id,
                            link.first_ingested_seq,
                            link.last_ingested_seq,
                            link.first_occurred_at,
                            link.last_occurred_at,
                            now,
                            now,
                        ),
                    )

                # 5. Insert journey stages idempotently
                for stage in effective_stages:
                    cur.execute(
                        f"""
                        INSERT INTO {self.schema}.journey_stages (
                            tenant_id, environment, journey_id, source_event_id, stage_name,
                            stage_status, stage_ordinal, source_ingested_seq, event_sequence,
                            occurred_at, recorded_at, contract_fields, evidence_references,
                            projection_revision, fingerprint
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)
                        ON CONFLICT (tenant_id, environment, journey_id, source_event_id, stage_name)
                        DO NOTHING
                        """,
                        (
                            stage.tenant_id,
                            stage.environment,
                            stage.journey_id,
                            stage.source_event_id,
                            stage.stage_name,
                            stage.stage_status,
                            stage.stage_ordinal,
                            stage.source_ingested_seq,
                            stage.event_sequence,
                            stage.occurred_at,
                            now,
                            json.dumps(stage.contract_fields, sort_keys=True),
                            json.dumps(stage.evidence_references, sort_keys=True),
                            next_revision,
                            stage.fingerprint,
                        ),
                    )
                    if cur.rowcount == 0:
                        cur.execute(
                            f"""
                            SELECT fingerprint
                            FROM {self.schema}.journey_stages
                            WHERE tenant_id=%s AND environment=%s AND journey_id=%s
                              AND source_event_id=%s AND stage_name=%s
                            """,
                            (
                                stage.tenant_id,
                                stage.environment,
                                stage.journey_id,
                                stage.source_event_id,
                                stage.stage_name,
                            ),
                        )
                        existing_stage = cur.fetchone()
                        if existing_stage is None or existing_stage[0] != stage.fingerprint:
                            raise ConflictingDuplicateException(
                                f"Stage {stage.source_event_id}/{stage.stage_name} reused with a conflicting fingerprint"
                            )

                # 6. Upsert Journeys
                for journey in effective_journeys:
                    cur.execute(
                        f"""
                        INSERT INTO {self.schema}.journeys (
                            tenant_id, environment, journey_id, status, stage_coverage,
                            is_terminal, first_occurred_at, last_occurred_at, first_ingested_seq,
                            last_ingested_seq, current_identity_summary, evidence_summary,
                            diagnostic_summary, loop_run_id, projection_revision, created_at, updated_at
                        ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s, %s, %s)
                        ON CONFLICT (tenant_id, environment, journey_id)
                        DO UPDATE SET
                            status = EXCLUDED.status,
                            stage_coverage = EXCLUDED.stage_coverage,
                            is_terminal = EXCLUDED.is_terminal,
                            first_occurred_at = LEAST({self.schema}.journeys.first_occurred_at, EXCLUDED.first_occurred_at),
                            last_occurred_at = GREATEST({self.schema}.journeys.last_occurred_at, EXCLUDED.last_occurred_at),
                            first_ingested_seq = LEAST({self.schema}.journeys.first_ingested_seq, EXCLUDED.first_ingested_seq),
                            last_ingested_seq = GREATEST({self.schema}.journeys.last_ingested_seq, EXCLUDED.last_ingested_seq),
                            current_identity_summary = EXCLUDED.current_identity_summary,
                            evidence_summary = EXCLUDED.evidence_summary,
                            diagnostic_summary = EXCLUDED.diagnostic_summary,
                            loop_run_id = CASE WHEN EXCLUDED.loop_run_id != '' THEN EXCLUDED.loop_run_id ELSE {self.schema}.journeys.loop_run_id END,
                            projection_revision = EXCLUDED.projection_revision,
                            updated_at = EXCLUDED.updated_at
                        """,
                        (
                            journey.tenant_id,
                            journey.environment,
                            journey.journey_id,
                            journey.status,
                            json.dumps(journey.stage_coverage, sort_keys=True),
                            journey.is_terminal,
                            journey.first_occurred_at,
                            journey.last_occurred_at,
                            journey.first_ingested_seq,
                            journey.last_ingested_seq,
                            json.dumps(journey.current_identity_summary, sort_keys=True),
                            json.dumps(journey.evidence_summary, sort_keys=True),
                            json.dumps(journey.diagnostic_summary, sort_keys=True),
                            journey.loop_run_id,
                            next_revision,
                            now,
                            now,
                        ),
                    )

                # 7. Upsert Loop Runs
                for loop_run in effective_loop_runs:
                    cur.execute(
                        f"""
                        INSERT INTO {self.schema}.loop_runs (
                            tenant_id, environment, loop_run_id, journey_id, status,
                            lifecycle_summary, freshness_lineage, contract_payload,
                            projection_revision, created_at, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s, %s)
                        ON CONFLICT (tenant_id, environment, loop_run_id)
                        DO UPDATE SET
                            journey_id = CASE WHEN EXCLUDED.journey_id != '' THEN EXCLUDED.journey_id ELSE {self.schema}.loop_runs.journey_id END,
                            status = EXCLUDED.status,
                            lifecycle_summary = EXCLUDED.lifecycle_summary,
                            freshness_lineage = EXCLUDED.freshness_lineage,
                            contract_payload = EXCLUDED.contract_payload,
                            projection_revision = EXCLUDED.projection_revision,
                            updated_at = EXCLUDED.updated_at
                        """,
                        (
                            loop_run.tenant_id,
                            loop_run.environment,
                            loop_run.loop_run_id,
                            loop_run.journey_id,
                            loop_run.status,
                            json.dumps(loop_run.lifecycle_summary, sort_keys=True),
                            json.dumps(loop_run.freshness_lineage, sort_keys=True),
                            json.dumps(loop_run.contract_payload, sort_keys=True),
                            next_revision,
                            now,
                            now,
                        ),
                    )

                # 8. Upsert Quarantine records
                for q in effective_quarantines:
                    cur.execute(
                        f"""
                        INSERT INTO {self.schema}.quarantine (
                            event_id, ingested_seq, reason_code, reason_detail, source_event_type,
                            tenant_id, environment, journey_id, fingerprint, first_seen_at, last_seen_at,
                            occurrence_count, resolution_status, resolution_audit_ref
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (event_id, ingested_seq)
                        DO UPDATE SET
                            occurrence_count = {self.schema}.quarantine.occurrence_count + 1,
                            last_seen_at = EXCLUDED.last_seen_at
                        """,
                        (
                            q.event_id,
                            q.ingested_seq,
                            q.reason_code,
                            q.reason_detail,
                            q.source_event_type,
                            q.tenant_id,
                            q.environment,
                            q.journey_id,
                            q.fingerprint,
                            now,
                            now,
                            q.occurrence_count,
                            q.resolution_status,
                            q.resolution_audit_ref,
                        ),
                    )

                # Derive the checkpoint from durable database truth. The recursive
                # index lookups also cross a previously persisted gap tail when the
                # missing receipt arrives in a later transaction.
                start_seq = (
                    curr_checkpoint_seq
                    if curr_checkpoint_seq > 0
                    else (
                        min(receipt.ingested_seq for receipt in mutation.receipts) - 1
                        if mutation.receipts
                        else 0
                    )
                )
                cur.execute(
                    f"""
                    WITH RECURSIVE contiguous(seq) AS (
                        SELECT %s::bigint
                        UNION ALL
                        SELECT contiguous.seq + 1
                        FROM contiguous
                        WHERE EXISTS (
                            SELECT 1
                            FROM {self.schema}.event_receipts AS receipt
                            WHERE receipt.ingested_seq = contiguous.seq + 1
                              AND (%s IN ('', '*') OR receipt.tenant_id=%s)
                              AND (%s IN ('', '*') OR receipt.environment=%s)
                        )
                    )
                    SELECT MAX(seq) FROM contiguous
                    """,
                    (
                        start_seq,
                        tenant_scope,
                        tenant_scope,
                        environment_scope,
                        environment_scope,
                    ),
                )
                target_checkpoint_seq = int(cur.fetchone()[0] or 0)
                proven_frontier = int(mutation.source_frontier_seq or 0)
                if proven_frontier < 0 or proven_frontier > int(mutation.source_high_watermark):
                    raise ProjectionStoreException(
                        "Source frontier must be within the observed source high watermark"
                    )
                # The source adapter sets this only after taking the same
                # transaction advisory lock as canonical writers and fetching
                # every row through the returned sequence. Missing positions in
                # that committed snapshot are sequence holes, not missing receipts.
                if proven_frontier >= curr_checkpoint_seq:
                    target_checkpoint_seq = max(target_checkpoint_seq, proven_frontier)
                next_source_high_watermark = max(
                    int(curr_source_high_watermark),
                    int(mutation.source_high_watermark),
                    int(target_checkpoint_seq or 0),
                )
                effective_backlog_count = max(
                    0, next_source_high_watermark - int(target_checkpoint_seq or 0)
                )

                # Compute controller-scoped unresolved quarantine truth.
                cur.execute(
                    f"""
                    SELECT COUNT(*)
                    FROM {self.schema}.quarantine
                    WHERE resolution_status='unresolved'
                      AND (%s IN ('', '*') OR tenant_id=%s)
                      AND (%s IN ('', '*') OR environment=%s)
                    """,
                    (
                        tenant_scope,
                        tenant_scope,
                        environment_scope,
                        environment_scope,
                    ),
                )
                actual_unresolved_quarantine_count = cur.fetchone()[0]

                # Mode-dependent timestamp updates
                update_last_live = effective_accepted_live

                last_backfill_ts = now if mode == "backfill" else None
                last_recovery_ts = now if mode == "recovery" else None
                last_replay_ts = now if mode == "replay" else None
                last_failure_ts = (
                    now
                    if mutation.error_message or mutation.status.lower() == "failed"
                    else None
                )

                cur.execute(
                    f"""
                    UPDATE {self.schema}.controller
                    SET checkpoint_seq = %s,
                        source_high_watermark = GREATEST(source_high_watermark, %s, %s),
                        backlog_count = %s,
                        projection_revision = %s,
                        deployment_sha = %s,
                        mode = %s,
                        status = %s,
                        accepted_live = %s,
                        last_poll_at = %s,
                        last_success_at = %s,
                        last_live_success_at = CASE WHEN %s THEN %s ELSE last_live_success_at END,
                        last_backfill_at = CASE WHEN %s::timestamptz IS NOT NULL THEN %s::timestamptz ELSE last_backfill_at END,
                        last_recovery_at = CASE WHEN %s::timestamptz IS NOT NULL THEN %s::timestamptz ELSE last_recovery_at END,
                        last_replay_at = CASE WHEN %s::timestamptz IS NOT NULL THEN %s::timestamptz ELSE last_replay_at END,
                        last_failure_at = CASE WHEN %s::timestamptz IS NOT NULL THEN %s::timestamptz ELSE last_failure_at END,
                        last_error_message = %s,
                        unresolved_quarantine_count = %s,
                        updated_at = %s
                    WHERE controller_id=%s AND tenant_scope=%s AND environment_scope=%s
                    RETURNING {CONTROLLER_COLUMNS}
                    """,
                    (
                        target_checkpoint_seq,
                        next_source_high_watermark,
                        target_checkpoint_seq,
                        effective_backlog_count,
                        next_revision,
                        mutation.deployment_sha,
                        mutation.mode,
                        mutation.status,
                        effective_accepted_live,
                        now,
                        now,
                        update_last_live,
                        now,
                        last_backfill_ts,
                        last_backfill_ts,
                        last_recovery_ts,
                        last_recovery_ts,
                        last_replay_ts,
                        last_replay_ts,
                        last_failure_ts,
                        last_failure_ts,
                        mutation.error_message,
                        actual_unresolved_quarantine_count,
                        now,
                        controller_id,
                        tenant_scope,
                        environment_scope,
                    ),
                )
                updated_ctrl = cur.fetchone()
                return ControllerStateRow(*updated_ctrl)

    def prune_non_lifecycle_receipts(
        self,
        *,
        after_ingested_seq: int = 0,
        batch_size: int = DEFAULT_RECEIPT_PRUNE_BATCH_SIZE,
        max_batches: int | None = DEFAULT_RECEIPT_PRUNE_MAX_BATCHES_PER_RUN,
        statement_timeout_ms: int = DEFAULT_RECEIPT_PRUNE_STATEMENT_TIMEOUT_MS,
        lifecycle_event_types: Sequence[str] | None = None,
        extra_consumer_checkpoints: Mapping[str, int] | None = None,
    ) -> "ReceiptPruneRunResult":
        """Delete existing ignored non-lifecycle receipts with ingested_seq <= min controller checkpoint.

        Runs in bounded batches, each inside its own transaction with a
        transaction-local ``statement_timeout``. Lifecycle-type receipts
        (applied, quarantined, and superseded-retry ignored) are never deleted.
        ``after_ingested_seq`` is a process-local scan cursor, not a consumer
        checkpoint. Exhausting candidates proves the entire safe range was
        examined, including gaps and rows skipped because they were locked.
        The periodic job revisits those skipped rows in its daily full pass.
        """
        after_seq = max(0, int(after_ingested_seq))
        t0 = time.monotonic()
        effective_batch_size = max(1, int(batch_size))
        effective_timeout_ms = max(100, int(statement_timeout_ms))
        effective_lifecycle_types = list(
            lifecycle_event_types
            if lifecycle_event_types is not None
            else CANONICAL_LIFECYCLE_EVENT_TYPE_QUERY
        )

        with self._connect_db(
            statement_timeout_seconds=max(1.0, effective_timeout_ms / 1000.0)
        ) as conn:
            with conn.cursor() as cur:
                ceiling_info = _resolve_safe_ceiling_sync(
                    cur,
                    projection_schema=self.schema,
                    extra_consumer_checkpoints=extra_consumer_checkpoints,
                )
            conn.commit()

            safe_seq = int(ceiling_info["safe_ingested_seq"])
            checkpoints = dict(ceiling_info["consumer_checkpoints"])
            if safe_seq <= after_seq:
                return ReceiptPruneRunResult(
                    status="ok",
                    safe_ingested_seq=safe_seq,
                    batches_executed=0,
                    rows_deleted=0,
                    statement_timeout_ms=effective_timeout_ms,
                    batch_size=effective_batch_size,
                    duration_ms=(time.monotonic() - t0) * 1000.0,
                    consumer_checkpoints=checkpoints,
                    examined_ingested_seq=after_seq,
                )

            total_deleted = 0
            batches_run = 0

            while max_batches is None or batches_run < max_batches:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        (f"{effective_timeout_ms}ms",),
                    )
                    cur.execute(
                        f"""
                        WITH candidates AS (
                            SELECT event_id, ingested_seq
                            FROM {self.schema}.event_receipts
                            WHERE ingested_seq > %s
                              AND ingested_seq <= %s
                              AND disposition = 'ignored'
                              AND NOT (source_event_type = ANY(%s::text[]))
                              AND journey_id = ''
                              AND loop_run_id = ''
                            ORDER BY ingested_seq ASC
                            LIMIT %s
                            FOR UPDATE SKIP LOCKED
                        )
                        DELETE FROM {self.schema}.event_receipts AS r
                        USING candidates
                        WHERE r.event_id = candidates.event_id
                        RETURNING r.ingested_seq
                        """,
                        (
                            after_seq,
                            safe_seq,
                            effective_lifecycle_types,
                            effective_batch_size,
                        ),
                    )
                    deleted_rows = cur.fetchall()
                conn.commit()
                if not deleted_rows:
                    after_seq = safe_seq
                    break
                deleted_in_batch = len(deleted_rows)
                after_seq = max(int(row[0]) for row in deleted_rows)
                batches_run += 1
                total_deleted += deleted_in_batch
                if deleted_in_batch < effective_batch_size:
                    after_seq = safe_seq
                    break

        return ReceiptPruneRunResult(
            status="ok",
            safe_ingested_seq=safe_seq,
            batches_executed=batches_run,
            rows_deleted=total_deleted,
            statement_timeout_ms=effective_timeout_ms,
            batch_size=effective_batch_size,
            duration_ms=(time.monotonic() - t0) * 1000.0,
            consumer_checkpoints=checkpoints,
            examined_ingested_seq=after_seq,
        )

    prune_ignored_receipts = prune_non_lifecycle_receipts


@dataclass
class ReceiptPruneRunResult:
    """Result of one bounded non-lifecycle receipt prune execution."""

    status: str
    safe_ingested_seq: int
    batches_executed: int
    rows_deleted: int
    statement_timeout_ms: int
    batch_size: int
    duration_ms: float
    consumer_checkpoints: dict[str, int] = field(default_factory=dict)
    error: str | None = None
    examined_ingested_seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "safe_ingested_seq": self.safe_ingested_seq,
            "examined_ingested_seq": self.examined_ingested_seq,
            "batches_executed": self.batches_executed,
            "rows_deleted": self.rows_deleted,
            "statement_timeout_ms": self.statement_timeout_ms,
            "batch_size": self.batch_size,
            "duration_ms": round(self.duration_ms, 3),
            "consumer_checkpoints": dict(self.consumer_checkpoints),
            "error": self.error,
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)


_DOLLAR_PARAM_RE = re.compile(r"\$\d+")


def _is_telemetry_max_query(query: str) -> bool:
    return "FROM public.telemetry_events" in query and "MAX(ingested_seq)" in query


class _PsycopgCeilingAdapter:
    """Adapts a synchronous psycopg cursor to the asyncpg interface used by resolve_safe_ingested_seq_ceiling."""

    def __init__(self, cur: Any) -> None:
        self._cur = cur

    async def fetchval(self, query: str, *args: Any) -> Any:
        if _is_telemetry_max_query(query):
            self._cur.execute("SELECT to_regclass('public.telemetry_events')")
            reg = self._cur.fetchone()
            if reg is None or reg[0] is None:
                return 0
        sql = _DOLLAR_PARAM_RE.sub("%s", query)
        self._cur.execute(sql, args)
        row = self._cur.fetchone()
        return row[0] if row is not None else None

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        sql = _DOLLAR_PARAM_RE.sub("%s", query)
        self._cur.execute(sql, args)
        cols = [desc[0] for desc in (self._cur.description or ())]
        return [dict(zip(cols, row)) for row in self._cur.fetchall()]


class _AsyncpgCeilingProxy:
    """Wraps an asyncpg connection so resolve_safe_ingested_seq_ceiling tolerates databases without public.telemetry_events."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    async def fetchval(self, query: str, *args: Any, **kwargs: Any) -> Any:
        if _is_telemetry_max_query(query):
            reg = await self._conn.fetchval("SELECT to_regclass('public.telemetry_events')", **kwargs)
            if reg is None:
                return 0
        return await self._conn.fetchval(query, *args, **kwargs)

    async def fetch(self, query: str, *args: Any, **kwargs: Any) -> Any:
        return await self._conn.fetch(query, *args, **kwargs)


def _resolve_safe_ceiling_sync(
    cur: Any,
    *,
    projection_schema: str = DEFAULT_PROJECTION_SCHEMA,
    extra_consumer_checkpoints: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    from services.telemetry.heartbeat_retention import resolve_safe_ingested_seq_ceiling  # noqa: PLC0415

    coro = resolve_safe_ingested_seq_ceiling(
        _PsycopgCeilingAdapter(cur),
        projection_schema=projection_schema,
        extra_consumer_checkpoints=extra_consumer_checkpoints,
        require_controller_checkpoint=True,
    )
    try:
        coro.send(None)
    except StopIteration as stop:
        return dict(stop.value)
    finally:
        coro.close()
    raise RuntimeError("resolve_safe_ingested_seq_ceiling did not complete synchronously on adapter")


async def prune_non_lifecycle_receipts_on_connection(
    conn: Any,
    *,
    after_ingested_seq: int = 0,
    batch_size: int = DEFAULT_RECEIPT_PRUNE_BATCH_SIZE,
    max_batches: int | None = DEFAULT_RECEIPT_PRUNE_MAX_BATCHES_PER_RUN,
    statement_timeout_ms: int = DEFAULT_RECEIPT_PRUNE_STATEMENT_TIMEOUT_MS,
    projection_schema: str = DEFAULT_PROJECTION_SCHEMA,
    lifecycle_event_types: Sequence[str] | None = None,
    extra_consumer_checkpoints: Mapping[str, int] | None = None,
) -> ReceiptPruneRunResult:
    """Run bounded non-lifecycle ignored-receipt deletion on an open asyncpg connection."""
    from services.telemetry.heartbeat_retention import resolve_safe_ingested_seq_ceiling  # noqa: PLC0415

    if not projection_schema.isidentifier():
        raise ValueError(f"Invalid projection schema identifier: {projection_schema!r}")

    after_seq = max(0, int(after_ingested_seq))
    t0 = time.monotonic()
    effective_batch_size = max(1, int(batch_size))
    effective_timeout_ms = max(100, int(statement_timeout_ms))
    effective_lifecycle_types = list(
        lifecycle_event_types
        if lifecycle_event_types is not None
        else CANONICAL_LIFECYCLE_EVENT_TYPE_QUERY
    )

    ceiling_info = await resolve_safe_ingested_seq_ceiling(
        _AsyncpgCeilingProxy(conn),
        projection_schema=projection_schema,
        extra_consumer_checkpoints=extra_consumer_checkpoints,
        require_controller_checkpoint=True,
    )
    safe_seq = int(ceiling_info["safe_ingested_seq"])
    checkpoints = dict(ceiling_info["consumer_checkpoints"])

    if safe_seq <= after_seq:
        return ReceiptPruneRunResult(
            status="ok",
            safe_ingested_seq=safe_seq,
            batches_executed=0,
            rows_deleted=0,
            statement_timeout_ms=effective_timeout_ms,
            batch_size=effective_batch_size,
            duration_ms=(time.monotonic() - t0) * 1000.0,
            consumer_checkpoints=checkpoints,
            examined_ingested_seq=after_seq,
        )

    total_deleted = 0
    batches_run = 0

    while max_batches is None or batches_run < max_batches:
        query_timeout = (effective_timeout_ms / 1000.0) + 5.0
        async with conn.transaction():
            await conn.execute(
                "SELECT set_config('statement_timeout', $1, true)",
                f"{effective_timeout_ms}ms",
                timeout=query_timeout,
            )
            deleted_rows = await conn.fetch(
                f"""
                WITH candidates AS (
                    SELECT event_id, ingested_seq
                    FROM {projection_schema}.event_receipts
                    WHERE ingested_seq > $1
                      AND ingested_seq <= $2
                      AND disposition = 'ignored'
                      AND NOT (source_event_type = ANY($3::text[]))
                      AND journey_id = ''
                      AND loop_run_id = ''
                    ORDER BY ingested_seq ASC
                    LIMIT $4
                    FOR UPDATE SKIP LOCKED
                )
                DELETE FROM {projection_schema}.event_receipts AS r
                USING candidates
                WHERE r.event_id = candidates.event_id
                RETURNING r.ingested_seq
                """,
                after_seq,
                safe_seq,
                effective_lifecycle_types,
                effective_batch_size,
                timeout=query_timeout,
            )
            deleted_in_batch = len(deleted_rows)

        if not deleted_rows:
            after_seq = safe_seq
            break
        after_seq = max(int(row["ingested_seq"]) for row in deleted_rows)
        batches_run += 1
        total_deleted += deleted_in_batch
        if deleted_in_batch < effective_batch_size:
            after_seq = safe_seq
            break

    return ReceiptPruneRunResult(
        status="ok",
        safe_ingested_seq=safe_seq,
        batches_executed=batches_run,
        rows_deleted=total_deleted,
        statement_timeout_ms=effective_timeout_ms,
        batch_size=effective_batch_size,
        duration_ms=(time.monotonic() - t0) * 1000.0,
        consumer_checkpoints=checkpoints,
        examined_ingested_seq=after_seq,
    )


async def run_non_lifecycle_receipt_prune(
    dsn: str,
    *,
    batch_size: int = DEFAULT_RECEIPT_PRUNE_BATCH_SIZE,
    max_batches: int | None = DEFAULT_RECEIPT_PRUNE_MAX_BATCHES_PER_RUN,
    statement_timeout_ms: int = DEFAULT_RECEIPT_PRUNE_STATEMENT_TIMEOUT_MS,
    projection_schema: str = DEFAULT_PROJECTION_SCHEMA,
    lifecycle_event_types: Sequence[str] | None = None,
    extra_consumer_checkpoints: Mapping[str, int] | None = None,
) -> ReceiptPruneRunResult:
    """Connect to PostgreSQL and run a bounded non-lifecycle receipt prune pass."""
    import asyncpg  # type: ignore[import]

    conn = await asyncpg.connect(dsn)
    try:
        return await prune_non_lifecycle_receipts_on_connection(
            conn,
            batch_size=batch_size,
            max_batches=max_batches,
            statement_timeout_ms=statement_timeout_ms,
            projection_schema=projection_schema,
            lifecycle_event_types=lifecycle_event_types,
            extra_consumer_checkpoints=extra_consumer_checkpoints,
        )
    finally:
        await conn.close()


class NonLifecycleReceiptPruneJob:
    """Bounded incremental prune, with a full retry of the safe range daily.

    The cursor and daily deadline live only in this process. One-shot helpers
    still default to a full pass; no database cursor or new writer is added.
    """

    def __init__(
        self,
        store_or_dsn: ProjectionStore | str,
        *,
        projection_schema: str = DEFAULT_PROJECTION_SCHEMA,
        batch_size: int | None = None,
        max_batches_per_run: int | None = None,
        interval_seconds: float | None = None,
        statement_timeout_ms: int | None = None,
        enabled: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(store_or_dsn, ProjectionStore):
            self._store: ProjectionStore | None = store_or_dsn
            self._dsn = str(store_or_dsn.dsn or "").strip()
            self._schema = str(store_or_dsn.schema or projection_schema)
        else:
            self._store = None
            self._dsn = str(store_or_dsn or "").strip()
            self._schema = str(projection_schema or DEFAULT_PROJECTION_SCHEMA)
        self._owns_store = False
        self._batch_size = max(
            1,
            int(
                batch_size
                if batch_size is not None
                else (os.getenv(RECEIPT_PRUNE_BATCH_SIZE_ENV) or DEFAULT_RECEIPT_PRUNE_BATCH_SIZE)
            ),
        )
        self._max_batches_per_run = max(
            1,
            int(
                max_batches_per_run
                if max_batches_per_run is not None
                else (
                    os.getenv(RECEIPT_PRUNE_MAX_BATCHES_ENV)
                    or DEFAULT_RECEIPT_PRUNE_MAX_BATCHES_PER_RUN
                )
            ),
        )
        self._interval_seconds = max(
            0.1,
            float(
                interval_seconds
                if interval_seconds is not None
                else (
                    os.getenv(RECEIPT_PRUNE_INTERVAL_SECONDS_ENV)
                    or DEFAULT_RECEIPT_PRUNE_INTERVAL_SECONDS
                )
            ),
        )
        self._statement_timeout_ms = max(
            100,
            int(
                statement_timeout_ms
                if statement_timeout_ms is not None
                else (
                    os.getenv(RECEIPT_PRUNE_STATEMENT_TIMEOUT_MS_ENV)
                    or DEFAULT_RECEIPT_PRUNE_STATEMENT_TIMEOUT_MS
                )
            ),
        )
        self._enabled = bool(enabled and (self._store is not None or self._dsn))
        self._clock = clock
        self._next_due = 0.0
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._runs_completed = 0
        self._runs_failed = 0
        self._total_rows_deleted = 0
        self._last_run_at: str | None = None
        self._last_result: dict[str, Any] | None = None
        self._last_error: str | None = None
        self._after_seq = 0
        self._next_full_scan = 0.0
        self._async_connection = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def last_result(self) -> dict[str, Any]:
        return dict(self._last_result or {})

    def is_running(self) -> bool:
        return bool(self._running and self._task is not None and not self._task.done())

    def run_once_sync(self) -> ReceiptPruneRunResult:
        store = self._store
        if store is None:
            self._store = store = ProjectionStore(
                self._dsn, schema=self._schema, reuse_connections=True
            )
            self._owns_store = True
        result = store.prune_non_lifecycle_receipts(
            after_ingested_seq=self._pass_after_seq(),
            batch_size=self._batch_size,
            max_batches=self._max_batches_per_run,
            statement_timeout_ms=self._statement_timeout_ms,
        )
        self._record_cursor(result)
        return result

    def _pass_after_seq(self) -> int:
        return 0 if self._clock() >= self._next_full_scan else self._after_seq

    def _record_cursor(self, result: ReceiptPruneRunResult) -> None:
        now = self._clock()
        if now >= self._next_full_scan:
            self._next_full_scan = now + RECEIPT_PRUNE_FULL_SCAN_SECONDS
        self._after_seq = result.examined_ingested_seq

    async def run_once(self) -> ReceiptPruneRunResult:
        if not self._enabled:
            result = ReceiptPruneRunResult(
                status="skipped_disabled",
                safe_ingested_seq=0,
                batches_executed=0,
                rows_deleted=0,
                statement_timeout_ms=self._statement_timeout_ms,
                batch_size=self._batch_size,
                duration_ms=0.0,
            )
            self._last_result = result.to_dict()
            return result
        try:
            if self._store is not None:
                result = await asyncio.to_thread(self.run_once_sync)
            else:
                import asyncpg  # type: ignore[import]

                if self._async_connection is None or self._async_connection.is_closed():
                    self._async_connection = await asyncpg.connect(self._dsn)
                result = await prune_non_lifecycle_receipts_on_connection(
                    self._async_connection,
                    after_ingested_seq=self._pass_after_seq(),
                    batch_size=self._batch_size,
                    max_batches=self._max_batches_per_run,
                    statement_timeout_ms=self._statement_timeout_ms,
                    projection_schema=self._schema,
                )
                self._record_cursor(result)
            self._runs_completed += 1
            self._total_rows_deleted += result.rows_deleted
            self._last_run_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            self._last_result = result.to_dict()
            self._last_error = None
            return result
        except Exception as exc:
            if self._async_connection is not None:
                await self._async_connection.close()
                self._async_connection = None
            self._runs_failed += 1
            self._last_run_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            self._last_error = str(exc)
            raise

    async def maybe_prune(self) -> bool:
        if not self._enabled:
            return False
        now = self._clock()
        if now < self._next_due:
            return False
        self._next_due = now + self._interval_seconds
        try:
            result = await self.run_once()
        except Exception:  # noqa: BLE001 - prune must never fail the projector tick
            logger.exception("non-lifecycle receipt prune failed; retrying next interval")
            return False
        if result.rows_deleted > 0:
            logger.info("non-lifecycle receipt prune batch: %s", result.to_dict())
        return True

    async def start(self) -> None:
        if not self._enabled or self.is_running():
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="trade-journey-receipt-prune")

    async def stop(self) -> None:
        self._running = False
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001
                logger.warning("NonLifecycleReceiptPruneJob stop observed error: %s", exc)
        if self._async_connection is not None:
            await self._async_connection.close()
            self._async_connection = None
        if self._owns_store:
            self._store.close()

    async def _loop(self) -> None:
        while self._running:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("NonLifecycleReceiptPruneJob pass failed: %s", exc)
            try:
                await asyncio.sleep(self._interval_seconds)
            except asyncio.CancelledError:
                break

    def stats(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "running": self.is_running(),
            "schema": self._schema,
            "batch_size": self._batch_size,
            "max_batches_per_run": self._max_batches_per_run,
            "interval_seconds": self._interval_seconds,
            "statement_timeout_ms": self._statement_timeout_ms,
            "runs_completed": self._runs_completed,
            "runs_failed": self._runs_failed,
            "total_rows_deleted": self._total_rows_deleted,
            "last_run_at": self._last_run_at,
            "last_result": self._last_result,
            "last_error": self._last_error,
        }

