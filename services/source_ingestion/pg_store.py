"""Optional Postgres-backed evidence store for source-ingest.

Enabled by env; JSONL remains the default.  Source-ingest is the sole
write owner of the source_evidence table.  Other services must read
through the owner API or a read-only database role.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import time
from collections import deque
from itertools import islice
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Sequence

logger = logging.getLogger(__name__)

from services.knowledge.evidence import (
    EvidenceBundle,
    EvidenceItem,
    InMemoryEvidenceRepository,
    JsonlEvidenceRepository,
    KnowledgeObject,
)
from services.knowledge.evidence.repository import _UNSCOPED, _Unscoped, _capture_datetime, evidence_item_in_capture_window, evidence_item_linked_entity_types
from services.knowledge.evidence.models import EVIDENCE_LIST_OMITTED_METADATA_KEYS, EvidenceValidationError, strip_list_heavy_metadata
from services.source_ingestion.connectors.base import SourceRecord, SourceRecordStatus, SourceType
from services.source_ingestion.tw_close_reconcile import COLLECTOR_PRICE_HISTORY_SOURCE_IDS

_PG_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_EVIDENCE_LOADERS: Dict[str, Any] = {
    "source_record": SourceRecord.from_dict,
    "evidence_item": EvidenceItem.from_dict,
    "evidence_bundle": EvidenceBundle.from_dict,
    "knowledge_object": KnowledgeObject.from_dict,
}

# Payload upserts preserve their original append_id.  A stable knowledge object
# may therefore be updated to reference a bundle appended later.  Replay must
# retain append order within a record type while loading dependency types first.
_EVIDENCE_REPLAY_ORDER = (
    "source_record",
    "evidence_item",
    "evidence_bundle",
    "knowledge_object",
)

_DEDUPE_KEY_EXPR = (
    "(CASE record_type "
    "WHEN 'source_record' THEN payload->'metadata'->>'source_dedupe_key' "
    "WHEN 'evidence_item' THEN payload->'metadata'->>'evidence_dedupe_key' "
    "END)"
)
_TENANT_SCOPE_EXPR = "COALESCE(payload->'metadata'->>'tenant_id', '')"
# Python ``str.strip()`` whitespace, so a stored key matches the way the inherited in-memory dedupe normalizes it
# (``_metadata_text``): replay mode indexed the stripped key, so a padded stored key must dedupe an unpadded new one.
_PY_STRIP_CHARS_SQL = "E'" + "".join(
    f"\\u{code:04x}"
    for code in (
        0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x85, 0xA0, 0x1680,
        *range(0x2000, 0x200B), 0x2028, 0x2029, 0x202F, 0x205F, 0x3000,
    )
) + "'"


def _py_str_strip_sql(value: str, *, absent: str) -> str:
    """SQL for Python ``str(json.loads(stored)).strip()`` of the stored jsonb ``value``, where it is exact.

    The replay compared ``str(value).strip()`` of the stored metadata value as the models load it back.  Strings
    strip; booleans are ``True``/``False`` (not jsonb's ``true``/``false``); integers print as stored.  ``absent``
    is the result for a missing or JSON-null value.  A float (Python ``repr`` differs from any PostgreSQL text form)
    or an object/array (``str(dict)`` quoting) yields NULL: those rows are found through the non-text fallback index
    and compared in Python (``_NONTEXT_DEDUPE_PREDICATE``).
    """
    return (
        f"(CASE WHEN {value} IS NULL OR jsonb_typeof({value}) = 'null' THEN {absent} "
        f"WHEN jsonb_typeof({value}) = 'string' THEN BTRIM({value} #>> '{{}}', {_PY_STRIP_CHARS_SQL}) "
        f"WHEN jsonb_typeof({value}) = 'boolean' THEN (CASE WHEN {value} = 'true'::jsonb THEN 'True' ELSE 'False' END) "
        f"WHEN jsonb_typeof({value}) = 'number' AND ({value} #>> '{{}}') ~ '^-?[0-9]+$' THEN {value} #>> '{{}}' "
        "END)"
    )


_DEDUPE_VALUE_EXPR = (
    "(CASE record_type "
    "WHEN 'source_record' THEN payload->'metadata'->'source_dedupe_key' "
    "WHEN 'evidence_item' THEN payload->'metadata'->'evidence_dedupe_key' "
    "END)"
)
_TENANT_VALUE_EXPR = "(payload->'metadata'->'tenant_id')"
_NORMALIZED_DEDUPE_KEY_EXPR = _py_str_strip_sql(_DEDUPE_VALUE_EXPR, absent="NULL")
# The models' ``tenant_id`` is ``str(value).strip()`` of the stored metadata value (blank is untenanted), and the
# inherited replay keyed its dedupe index by that tenant: a padded or boolean stored tenant scopes like its str form.
_NORMALIZED_TENANT_SCOPE_EXPR = _py_str_strip_sql(_TENANT_VALUE_EXPR, absent="''")
# Stored dedupe rows whose key or tenant is a float or an object/array: the exact SQL form above is NULL for them,
# so the write dedupe reads them from their own partial index and compares ``str(value).strip()`` in Python.
_NONTEXT_DEDUPE_PREDICATE = (
    "record_type IN ('source_record', 'evidence_item') AND ("
    f"({_NORMALIZED_DEDUPE_KEY_EXPR} IS NULL AND jsonb_typeof({_DEDUPE_VALUE_EXPR}) IN ('number', 'object', 'array')) "
    f"OR {_NORMALIZED_TENANT_SCOPE_EXPR} IS NULL)"
)
_PY_INT_TEXT_RE = re.compile(r"-?[0-9]+")


def _may_be_nontext_str(text: str) -> bool:
    """Whether ``text`` could be ``str()`` of a stored float or object/array (so the non-text rows must be read)."""
    if not text or text[0] in "{[":
        return bool(text)
    if _PY_INT_TEXT_RE.fullmatch(text):
        return False
    try:
        float(text)
    except ValueError:
        return False
    return True


_OBJECT_ID_EXPR = (
    "(CASE record_type "
    "WHEN 'source_record' THEN payload->>'source_id' "
    "WHEN 'evidence_item' THEN payload->>'evidence_item_id' "
    "WHEN 'evidence_bundle' THEN payload->>'evidence_bundle_id' "
    "WHEN 'knowledge_object' THEN payload->>'knowledge_object_id' "
    "END)"
)
_SOURCE_CONNECTOR_EXPR = "payload->>'connector_id'"
# The metadata keys ``SourceIngestionRuntime._source_record_rank_key`` reads, so a key added to that rule must be
# added here and to the rank expressions below.
_SOURCE_RANK_METADATA_KEYS = (
    "source_ingest_run_id", "ingest_run_id", "dataset", "symbol", "available_time", "date", "trade_date", "event_time",
)
_SOURCE_RANK_NORMALIZED_ROW_KEYS = ("dataset", "symbol", "available_time", "date", "trade_date")

# The rank rule as SQL, so each connector's winner is an index seek instead of a read of every row
# (SOURCE-INGEST-COLD-START-WARMUP-RESIDUAL-20261225).  ``source_evidence_rank_key_v1`` returns one text whose
# COLLATE "C" (code point) order is the rank order: connector, [accepted run | symbol,] is_price, session, available,
# created_at, source_id, joined by \\x01.  It returns NULL for a row SQL cannot rank exactly (anything but stripped
# strings); those rows come from their own index and are ranked by the Python rule itself.  It reads the payload
# once per call, so an index build does not decompress it once per field.
# The body is baked into the indexes: change it only together with the ``_v1`` suffix of the function and indexes.
# The source_id a ``record_id`` stands for (inverse of ``_scoped_record_id``), from the column alone.  Plain string
# functions: a regular expression here costs seconds over a hosted-size table.
_SCOPE_LENGTH = "SPLIT_PART(SUBSTR(record_id, 3), ':', 1)"
_RECORD_ID_SOURCE_ID = (
    f"(CASE WHEN LEFT(record_id, 1) <> '@' THEN record_id "
    f"WHEN SUBSTR(record_id, 2, 1) = 't' AND LENGTH({_SCOPE_LENGTH}) BETWEEN 1 AND 6 "
    f"AND TRANSLATE({_SCOPE_LENGTH}, '0123456789', '') = '' "
    f"THEN SUBSTR(record_id, STRPOS(record_id, ':') + NULLIF({_SCOPE_LENGTH}, '')::int + 2) "
    "ELSE SUBSTR(record_id, 2) END)"
)
_RANK_KEY_FUNCTION = "source_evidence_rank_key_v1"
_RANK_HISTORY_IDS = ", ".join(f"'{cid}'" for cid in sorted(COLLECTOR_PRICE_HISTORY_SOURCE_IDS))


def _rank_key_body() -> str:
    checked = ", ".join(
        ["doc->'created_at'"]
        + [f"meta->'{key}'" for key in _SOURCE_RANK_METADATA_KEYS]
        + [f"norm->'{key}'" for key in _SOURCE_RANK_NORMALIZED_ROW_KEYS]
    )

    def first(*paths: str) -> str:
        return "COALESCE(" + ", ".join(f"NULLIF({path}, '')" for path in paths) + ", '')"

    return f"""
DECLARE
    doc jsonb := stored || '{{}}'::jsonb;
    meta jsonb := doc->'metadata';
    norm jsonb := meta->'normalized_row';
    sid text := doc->>'source_id';
    cid text := doc->>'connector_id';
    run text := {first("meta->>'source_ingest_run_id'", "meta->>'ingest_run_id'")};
    dataset text := {first("meta->>'dataset'", "norm->>'dataset'")};
    symbol text := {first("meta->>'symbol'", "norm->>'symbol'")};
    available text := {first("meta->>'available_time'", "meta->>'date'", "norm->>'available_time'", "norm->>'date'")};
    created text := COALESCE(doc->>'created_at', '');
    session text := '';
    is_price text;
    field jsonb;
BEGIN
    IF COALESCE(jsonb_typeof(doc->'source_id'), '') <> 'string'
       OR COALESCE(jsonb_typeof(doc->'connector_id'), '') <> 'string'
       OR sid <> BTRIM(sid, {_PY_STRIP_CHARS_SQL}) OR cid <> BTRIM(cid, {_PY_STRIP_CHARS_SQL})
       OR {_RECORD_ID_SOURCE_ID} IS DISTINCT FROM sid
       OR symbol ~ '[^\\x01-\\x7f]' THEN
        RETURN NULL;
    END IF;
    FOREACH field IN ARRAY ARRAY[{checked}] LOOP
        IF jsonb_typeof(field) NOT IN ('null', 'string') THEN
            RETURN NULL;
        END IF;
    END LOOP;
    symbol := UPPER(BTRIM(symbol, {_PY_STRIP_CHARS_SQL}) COLLATE "C");
    IF cid IN ({_RANK_HISTORY_IDS}) THEN
        session := LEFT(COALESCE(NULLIF(meta->>'trade_date', ''), NULLIF(norm->>'trade_date', ''),
                                 LEFT(COALESCE(meta->>'event_time', ''), 10)), 10);
    END IF;
    is_price := CASE WHEN dataset = 'tw_price_daily' OR RIGHT(dataset, 12) = '_price_daily' THEN '1' ELSE '0' END;
    -- The separators must sort below every character, and a btree entry has a size limit.
    IF (cid || run || symbol || session || available || created || sid) ~ '[\\x01\\x02]'
       OR OCTET_LENGTH(cid || run || symbol || session || available || created || sid) > 1500 THEN
        RETURN NULL;
    END IF;
    RETURN concat_ws(chr(1), cid, CASE part WHEN 'run' THEN run WHEN 'symbol' THEN symbol END,
                     is_price, session, available, created, sid);
END
"""


def _rank_key(function: str, part: str) -> str:
    return f"({function}(record_id, payload, '{part}') COLLATE \"C\")"


def _rank_index_specs(function: str) -> tuple[tuple[str, str], ...]:
    """Ordered rank keys for the winner per connector, per accepted run and per symbol; and the unrankable rows."""
    ordered = tuple(
        (name, f"({_rank_key(function, part)}) WHERE record_type = 'source_record'")
        for name, part in (
            ("source_evidence_rank_v1_idx", ""),
            ("source_evidence_rank_run_v1_idx", "run"),
            ("source_evidence_rank_symbol_v1_idx", "symbol"),
        )
    )
    return ordered + ((
        "source_evidence_rank_irregular_v1_idx",
        f"(append_id) WHERE record_type = 'source_record' AND {_rank_key(function, '')} IS NULL",
    ),)


_DEDUPE_FIELDS_BY_RECORD_TYPE: Dict[str, str] = {
    "source_record": "source_dedupe_key",
    "evidence_item": "evidence_dedupe_key",
}
_CONCURRENT_LOOKUP_INDEX_SPECS: tuple[tuple[str, str], ...] = (
    (
        "source_evidence_change_xid_idx",
        "(evidence_tenant_id, change_xid) WHERE record_type = 'source_record'",
    ),
    (
        "source_evidence_dedupe_lookup_idx",
        f"(record_type, {_DEDUPE_KEY_EXPR}, append_id DESC, {_TENANT_SCOPE_EXPR})",
    ),
    (
        # Lazy write dedupe (SOURCE-INGEST-COLD-START-CONSTRUCTION-STAGES-20261201): ``str(value).strip()`` of the
        # stored key per stored tenant, so existing padded/boolean keys and tenants dedupe without a start replay.
        "source_evidence_dedupe_pystr_tenant_lookup_idx",
        f"(record_type, {_NORMALIZED_DEDUPE_KEY_EXPR}, {_NORMALIZED_TENANT_SCOPE_EXPR}, append_id DESC)",
    ),
    (
        # The rows the exact form cannot express (float or object/array key or tenant); expected empty.
        "source_evidence_dedupe_nontext_lookup_idx",
        f"(record_type, append_id DESC) WHERE {_NONTEXT_DEDUPE_PREDICATE}",
    ),
    (
        "source_evidence_object_id_lookup_idx",
        f"(record_type, {_OBJECT_ID_EXPR}, append_id DESC)",
    ),
    (
        # Connector-scoped newest-first source-record pages
        # (AGORA-PROJECTOR-SOURCE-RECORDS-BOUNDED-READ-20261126): one tenant's
        # one connector is an index range, never a scan of the tenant table.
        "source_evidence_source_connector_page_idx",
        f"(evidence_tenant_id, ({_SOURCE_CONNECTOR_EXPR}), append_id DESC) "
        "WHERE record_type = 'source_record'",
    ),
)
def _jsonb_pick(source: str, keys: tuple[str, ...]) -> str:
    return "jsonb_build_object(" + ", ".join(f"'{key}', {source}->'{key}'" for key in keys) + ")"


# Hard owner cap for one connector-scoped source-record page.
SOURCE_RECORD_PAGE_MAX = 1000

# SOURCE-INGEST-COLD-START-CONSTRUCTION-STAGES-20261201: construction no longer replays every stored row into
# process memory.  Every read already goes to PostgreSQL; the replay only fed the inherited in-memory dedupe on
# writes, so writes now dedupe against the indexed owner rows instead.  "1" restores the full replay at start
# (the behaviour before this task) as an operator fallback.
EVIDENCE_STARTUP_REPLAY_ENV = "SOURCE_INGEST_EVIDENCE_STARTUP_REPLAY"


# SOURCE-INGEST-EVIDENCE-STARTUP-DDL-NO-EXCLUSIVE-LOCK-20261201: start reads the catalog first and issues DDL on
# source_evidence only for what is missing.  When DDL is needed each attempt waits at most
# ``DDL_LOCK_TIMEOUT_ENV`` seconds for its lock (default 5 s); LockNotAvailable is retried with doubling backoff
# (0.5 s, 1 s, ... capped at 8 s).  ``DDL_LOCK_BUDGET_ENV`` (default 60 s) is a monotonic deadline from the first
# DDL attempt: each attempt's lock_timeout and each backoff are clamped to the time left, and once it is spent the
# start fails with ``EvidenceBootstrapLockTimeout`` instead of leaning on the container restart policy.
DDL_LOCK_TIMEOUT_ENV = "SOURCE_INGEST_EVIDENCE_DDL_LOCK_TIMEOUT_S"
DDL_LOCK_BUDGET_ENV = "SOURCE_INGEST_EVIDENCE_DDL_LOCK_BUDGET_S"
_DDL_LOCK_TIMEOUT_DEFAULT_S = 5.0
_DDL_LOCK_BUDGET_DEFAULT_S = 60.0
_DDL_BACKOFF_FIRST_S = 0.5
_DDL_BACKOFF_CAP_S = 8.0
_LOCK_NOT_AVAILABLE_SQLSTATE = "55P03"
_VERIFIED_MARKER = "verification-record-v2"
_REWRITTEN_PROJECTIONS = ("evidence_verified", "evidence_credibility_tier")
_NON_CONCURRENT_INDEXES = ("source_evidence_page_idx", "source_evidence_summary_idx", "source_evidence_linked_types_idx")


class EvidenceBootstrapLockTimeout(RuntimeError):
    """source_evidence DDL could not take its lock within the bootstrap budget (typed start failure)."""

    def __init__(self, statement: str, attempts: int, waited_s: float, budget_s: float, timeout_s: float = 0.0) -> None:
        self.statement = statement
        self.attempts = attempts
        self.waited_s = waited_s
        self.budget_s = budget_s
        # Copied onto the evidence_repository startup stage line by runtime.StartupClock when construction fails.
        self.startup_facts: Dict[str, Any] = {
            "ddl_skipped": False,
            "ddl_failed_statement": statement,
            "ddl_attempts": attempts,
            "ddl_lock_wait_s": round(waited_s, 3),
            "ddl_lock_timeout_s": timeout_s,
            "ddl_lock_budget_s": budget_s,
        }
        super().__init__(
            f"source_evidence DDL {statement!r} could not get its lock: {attempts} attempt(s) over "
            f"{waited_s:.1f}s exceeded the {budget_s:.1f}s bootstrap budget"
        )


def _env_seconds(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, "") or default)
    except ValueError:
        return default
    return value if value > 0 else default


_DEPARSE_CAST_RE = re.compile(r"::[a-z_]+(\[\])?")
_LINK_TYPES_SCHEMA_RE = re.compile(r"[a-z0-9_]+\.(?=source_evidence_link_types)")


def _normalized_generation_expr(expr: Any) -> str:
    """Comparable form of a generation expression: pg_get_expr output and the source text normalize alike."""
    text = str(expr or "").lower().replace('"', "")
    text = _DEPARSE_CAST_RE.sub("", text)
    text = _LINK_TYPES_SCHEMA_RE.sub("", text)
    return re.sub(r"[\s()]+", "", text)


def _is_lock_not_available(exc: BaseException) -> bool:
    return getattr(exc, "sqlstate", None) == _LOCK_NOT_AVAILABLE_SQLSTATE or type(exc).__name__ == "LockNotAvailable"


def _metadata_dedupe_text(metadata: Any, field: str) -> str:
    value = metadata.get(field) if isinstance(metadata, dict) else None
    return str(value).strip() if value not in (None, "") else ""


def _normalized_tenant(value: Any) -> str | None:
    """The tenant the models report for a stored ``metadata.tenant_id`` (stripped; blank is untenanted)."""
    text = str(value).strip() if value is not None else ""
    return text or None


def _startup_replay_enabled() -> bool:
    return os.getenv(EVIDENCE_STARTUP_REPLAY_ENV, "0").strip().lower() in ("1", "true", "yes")


def _quote_pg(identifier: str) -> str:
    parts = identifier.split(".")
    if not parts or any(_PG_IDENTIFIER_RE.fullmatch(part) is None for part in parts):
        raise ValueError(f"Invalid Postgres identifier: {identifier}")
    return ".".join(f'"{part}"' for part in parts)


def _scoped_record_id(tenant_id: str | None, record_id: str) -> str:
    """Collision-safe conflict key for the shared (record_type, record_id) unique index.

    Untenanted (legacy) records keep their bare ``record_id`` unchanged so existing
    rows stay reachable without modification. Tenanted records receive a distinguished
    length-prefixed scope prefix (``@t{len}:{tenant}:{record_id}``) that cannot
    alias to another tenanted pair. Any legacy record whose ID starts with ``@`` is
    safely escaped (``@{record_id}``) so legacy and tenanted record keys can never
    collide under the ``UNIQUE (record_type, record_id)`` index.
    """
    if tenant_id is None:
        if record_id.startswith("@"):
            return f"@{record_id}"
        return record_id
    return f"@t{len(tenant_id)}:{tenant_id}:{record_id}"


def _safe_close(conn: Any) -> None:
    try:
        if hasattr(conn, "close"):
            conn.close()
    except Exception:
        pass


class _DdlLockBudget:
    """Attempts and wall time spent waiting for bootstrap DDL locks, against one total budget."""

    # Below this much time left an attempt cannot usefully wait for a lock; the budget counts as spent.
    MIN_ATTEMPT_S = 0.01

    def __init__(self, *, timeout_s: float, budget_s: float) -> None:
        self.timeout_s = timeout_s
        self.budget_s = budget_s
        self.attempts = 0
        self.waited_s = 0.0
        self._backoff = _DDL_BACKOFF_FIRST_S
        self._deadline: float | None = None

    def remaining(self) -> float:
        """Seconds left before the total deadline (the clock starts at the first DDL attempt)."""
        if self._deadline is None:
            self._deadline = time.monotonic() + self.budget_s
        return self._deadline - time.monotonic()

    def attempt_timeout(self) -> float | None:
        """lock_timeout for the next attempt, clamped to the time left; None when the budget is spent."""
        left = self.remaining()
        if left < self.MIN_ATTEMPT_S:
            return None
        return min(self.timeout_s, left)

    def next_backoff(self) -> float | None:
        """Backoff before the next attempt, at most half the time left so the attempt after it still gets the other
        half; None when that half would be too short to wait for a lock."""
        delay = self._backoff
        self._backoff = min(self._backoff * 2, _DDL_BACKOFF_CAP_S)
        half = self.remaining() / 2
        if half < self.MIN_ATTEMPT_S:
            return None
        return min(delay, half)

    def timeout_error(self, label: str) -> "EvidenceBootstrapLockTimeout":
        return EvidenceBootstrapLockTimeout(label, self.attempts, self.waited_s, self.budget_s, self.timeout_s)


class PostgresSourceEvidenceRepository(InMemoryEvidenceRepository):
    """Postgres-backed source evidence store for source-ingest.

    Write owner: source-ingest-svc.  Non-owner services must use the
    owner API or a read-only DB role — never write directly.
    """

    def __init__(
        self,
        dsn: str,
        table: str = "source_ingest.source_evidence",
        bootstrap: bool = True,
        max_connections: int = 5,
        startup_replay: bool = True,
    ) -> None:
        if not dsn:
            raise ValueError("Postgres DSN is required for PostgresSourceEvidenceRepository")
        self.dsn = dsn
        self.table = _quote_pg(table)
        self.schema = table.split(".", 1)[0] if "." in table else ""
        self.path = f"postgres:{table}"
        self._pool: queue.LifoQueue = queue.LifoQueue(maxsize=max_connections)
        self._replaying = False
        # startup_replay=False (lazy; what ``build_source_evidence_repository`` selects unless the operator fallback env
        # is set): nothing is held in process memory, reads and write dedupe query the owner table.  The constructor
        # default stays the full replay so direct callers and their tests keep the behaviour they were written for.
        self.startup_replay = bool(startup_replay)
        self.startup_facts: Dict[str, Any] = {}
        # What the schema bootstrap did (ddl_skipped, ddl_attempts, ...); merged into the construction stage facts.
        self._bootstrap_facts: Dict[str, Any] = {}
        self.irregular_source_record_count: int | None = None
        # Lazy mode only, never filled at construction.  ``_lazy_inprocess_scope`` (keyed by record type, tenant and
        # id, as the replay keyed records) holds this process's writes whose key or tenant is not round-trip exact
        # through JSON/jsonb (float, object/array, ...): the replay indexed those by ``str()`` of the in-process value,
        # not of the stored one, so the lazy write dedupe does too (expected none).  ``_lazy_inprocess_owner`` keeps
        # the replay's owner entries the stored rows no longer show: those in-process forms, and a key an owner row
        # was rewritten away from in this process (the replay never removed an owner entry).  Both grow only with
        # such writes in this process.
        self._lazy_inprocess_scope: Dict[tuple[str, str, str], tuple[str, Any, tuple[str, str, str]]] = {}
        # (record type, tenant as the stored row reports it, id) of those writes' stored rows.
        self._lazy_masked_rows: set[tuple[str, str]] = set()
        self._lazy_inprocess_owner: Dict[tuple[str, str, str], str] = {}
        # The replay answered a dedupe hit with the object its per-tenant map held for (tenant, owner id): the last add
        # for that pair, loaded rows first (append order), then this process's writes.  Stored readback reproduces that
        # from the newest physical row loading back to the pair, except for this process's writes that readback cannot
        # see as newest: non-round-trip writes (keyed by their in-process tenant) and writes whose physical row is older
        # than another row aliasing the same loaded-back pair.  Only those are held here (expected none).
        self._lazy_inprocess_latest: Dict[tuple[str, str, str], Any] = {}
        # (record type, stored record_id) of round-trip rows this process wrote: its write dedupe admitted them, so
        # the replay's map held them; older rows are admitted only if replay order would have (expected few).
        self._lazy_written_rows: set[tuple[str, str]] = set()
        # (record type, stored record_id) -> (append_id, record) of the stored form a physical row held before this
        # process first overwrote it (None: the row did not exist).  The replay decided admission of startup rows from
        # those forms, so historical owner lookups read them instead of the rewritten payload (one per written row).
        self._lazy_startup_rows: Dict[tuple[str, str], tuple[int, Any] | None] = {}
        super().__init__()
        if bootstrap:
            self._bootstrap()
        self.reload()

    def _connect(self):
        psycopg = getattr(self, "_psycopg", None)
        if psycopg is None:
            try:
                import psycopg  # type: ignore[import]
                self._psycopg = psycopg
            except ImportError as exc:
                raise RuntimeError(
                    "psycopg is required when SOURCE_INGEST_EVIDENCE_BACKEND=postgres"
                ) from exc
        conn = self._psycopg.connect(self.dsn)
        try:
            conn.autocommit = True
        except Exception:
            pass
        return conn

    @contextmanager
    def _get_connection(self):
        conn = None
        while not self._pool.empty():
            try:
                candidate = self._pool.get_nowait()
            except queue.Empty:
                break
            if getattr(candidate, "_pool_dsn", None) != self.dsn or getattr(candidate, "closed", False):
                _safe_close(candidate)
                continue
            conn = candidate
            break

        if conn is None:
            conn = self._connect()
            setattr(conn, "_pool_dsn", self.dsn)

        try:
            yield conn
        except Exception:
            _safe_close(conn)
            raise
        else:
            if not getattr(conn, "closed", False) and getattr(conn, "_pool_dsn", None) == self.dsn:
                try:
                    self._pool.put_nowait(conn)
                except queue.Full:
                    _safe_close(conn)

    def close(self) -> None:
        while not self._pool.empty():
            try:
                _safe_close(self._pool.get_nowait())
            except queue.Empty:
                break

    def _acquire_bootstrap_advisory_lock(
        self,
        conn: Any,
        lock_namespace: str,
        timeout_seconds: float = 120.0,
        poll_interval_seconds: float = 0.05,
    ) -> bool:
        """Acquire session advisory lock without holding a virtual transaction while waiting.

        A blocking SQL ``SELECT pg_advisory_lock(...)`` keeps a virtual transaction
        open while waiting, which deadlocks against ``CREATE INDEX CONCURRENTLY`` /
        ``DROP INDEX CONCURRENTLY`` waiting for older virtual transactions to finish.
        Polling ``pg_try_advisory_lock`` on an autocommit connection ends each probe
        statement immediately so the waiting session stays idle between probes.
        """
        deadline = time.monotonic() + timeout_seconds
        while True:
            rows = conn.execute(
                "SELECT pg_try_advisory_lock(hashtext(%s), hashtext(%s))",
                (lock_namespace, self.table),
            ).fetchall()
            if (
                not rows
                or not isinstance(rows[0], (tuple, list))
                or len(rows[0]) != 1
                or not isinstance(rows[0][0], bool)
            ):
                return True
            if rows[0][0]:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(poll_interval_seconds)

    def _bootstrap(self) -> None:
        lock_namespace = "source_ingest.source_evidence.bootstrap"
        with self._get_connection() as conn:
            lock_acquired = self._acquire_bootstrap_advisory_lock(conn, lock_namespace)
            try:
                if self.schema:
                    conn.execute(f"CREATE SCHEMA IF NOT EXISTS {_quote_pg(self.schema)}")
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self.table} (
                        append_id   BIGSERIAL PRIMARY KEY,
                        record_id   TEXT NOT NULL,
                        record_type TEXT NOT NULL,
                        payload     JSONB NOT NULL,
                        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
                        UNIQUE (record_type, record_id)
                    )
                    """
                )

                # Stored scalar projections avoid repeatedly detoasting the payload in
                # GROUP BY. PostgreSQL maintains them on every insert/upsert, including
                # writes from independent owner processes; no cache invalidation path.
                # A connector confidence is a score, not a verification: "verified"
                # requires a recorded verification with a method and a time
                # (BFF-EVIDENCE-DETAIL-AND-PAGING-20261125). Null confidence no
                # longer reads as verified.
                verified_expr = (
                    "CASE WHEN LENGTH(BTRIM(COALESCE(payload->'metadata'->'verification'->>'method', ''))) > 0 "
                    "AND LENGTH(BTRIM(COALESCE(payload->'metadata'->'verification'->>'verified_at', "
                    "payload->'metadata'->'verification'->>'time', ''))) > 0 THEN TRUE ELSE FALSE END"
                )
                marker = _VERIFIED_MARKER
                entity_values = " || ".join([
                    "jsonb_path_query_array(document, '$.metadata.linked_entity_type')",
                    "jsonb_path_query_array(document, '$.metadata.linked_object_summary.entity_type')",
                    *[
                        f"CASE WHEN jsonb_typeof(document->'metadata'->'{key}') = 'array' "
                        f"THEN jsonb_path_query_array(document, '$.metadata.{key}[*].entity_type') ELSE '[]'::jsonb END"
                        for key in ("linked_decisions", "linked_entities", "related_entities")
                    ],
                ])
                link_types_fn = _quote_pg(f"{self.schema or 'public'}.source_evidence_link_types")
                # SQL functions allow the immutable array reduction a generated
                # column cannot express with a subquery. Normalize at write time so
                # overlap reads use GIN without parsing/detoasting any payload.
                conn.execute(
                    f"CREATE OR REPLACE FUNCTION {link_types_fn}(document JSONB) RETURNS TEXT[] "
                    "LANGUAGE SQL IMMUTABLE PARALLEL SAFE AS $$ "
                    "SELECT COALESCE(array_agg(DISTINCT LOWER(BTRIM(value))) FILTER (WHERE value IS NOT NULL), ARRAY[]::text[]) "
                    f"FROM jsonb_array_elements_text({entity_values}) links(value) $$"
                )
                projections = {
                    "evidence_tenant_id": ("TEXT", "payload->'metadata'->>'tenant_id'"),
                    "evidence_capture_time": ("TEXT", "COALESCE(NULLIF(payload->>'available_time', ''), NULLIF(payload->>'event_time', ''))"),
                    "evidence_linked_types": ("TEXT[]", f"{link_types_fn}(payload)"),
                    "evidence_source_type": ("TEXT", "COALESCE(NULLIF(BTRIM(payload->'metadata'->>'source_class'), ''), NULLIF(BTRIM(payload->>'item_type'), ''), 'internal')"),
                    "evidence_link_type": ("TEXT", "COALESCE(NULLIF(BTRIM(payload->'metadata'->>'link_type'), ''), 'supporting')"),
                    "evidence_credibility_tier": ("TEXT", f"COALESCE(NULLIF(BTRIM(payload->'metadata'->>'credibility_tier'), ''), CASE WHEN ({verified_expr}) THEN 'verified' ELSE 'unverified' END)"),
                    "evidence_verified": ("BOOLEAN", verified_expr),
                }
                # Catalog-only check (pg_attribute/pg_attrdef/pg_index): a schema that is already current takes no
                # ACCESS EXCLUSIVE (ALTER TABLE) and no SHARE (CREATE INDEX) lock, so a busy table cannot fail the start.
                state = self._read_projection_state(conn, {**projections, "change_xid": None})
                missing = [name for name in projections if name not in state]
                marker_current = state.get("evidence_verified", {}).get("comment") == marker
                # Bound the wait for ACCESS EXCLUSIVE so a busy old container cannot hang
                # service start; the one-time rewrite below is a single atomic ALTER
                # (drop + re-add in one statement), so an old container reading during
                # the switch sees either the old or the new column, never none.
                # A marker rewrite applies only to a column that exists (a new column is created current).
                rewrite_columns = "evidence_verified" in state and not marker_current
                budget = _DdlLockBudget(
                    timeout_s=_env_seconds(DDL_LOCK_TIMEOUT_ENV, _DDL_LOCK_TIMEOUT_DEFAULT_S),
                    budget_s=_env_seconds(DDL_LOCK_BUDGET_ENV, _DDL_LOCK_BUDGET_DEFAULT_S),
                )
                executed: list[str] = []
                try:
                    if missing or rewrite_columns or "change_xid" not in state:
                        alterations = [
                            ("DROP COLUMN " + name + ", ADD COLUMN " if rewrite_columns and name in _REWRITTEN_PROJECTIONS and name in state else "ADD COLUMN IF NOT EXISTS ")
                            + f"{name} {kind} GENERATED ALWAYS AS ({expr}) STORED"
                            for name, (kind, expr) in projections.items()
                            if name in missing or (rewrite_columns and name in _REWRITTEN_PROJECTIONS)
                        ]
                        if "change_xid" not in state:
                            # Nullable, no default: a catalog addition, no rewrite
                            # or payload backfill on an already current table.
                            alterations.append("ADD COLUMN IF NOT EXISTS change_xid xid8")
                        alterations = ", ".join(alterations)
                        self._execute_ddl_with_lock_retry(conn, f"ALTER TABLE {self.table} {alterations}", "alter_table", budget)
                        executed.append("alter_table")
                        state = self._read_projection_state(conn, {**projections, "change_xid": None})
                    if state.get("evidence_verified", {}).get("comment") != marker:
                        self._execute_ddl_with_lock_retry(
                            conn, f"COMMENT ON COLUMN {self.table}.evidence_verified IS '{marker}'", "comment_marker", budget
                        )
                        executed.append("comment_marker")
                    # Paging selects ids from this index only (no payload read for rows
                    # skipped by the offset); size/build time recorded in evidence.
                    index_statements = {
                        "source_evidence_page_idx": (
                            f"CREATE INDEX IF NOT EXISTS source_evidence_page_idx ON {self.table} "
                            "(evidence_tenant_id, append_id DESC) WHERE record_type = 'evidence_item'"
                        ),
                        "source_evidence_summary_idx": (
                            f"CREATE INDEX IF NOT EXISTS source_evidence_summary_idx ON {self.table} "
                            "(evidence_tenant_id, evidence_source_type, evidence_link_type, "
                            "evidence_credibility_tier, evidence_verified) WHERE record_type = 'evidence_item'"
                        ),
                        "source_evidence_linked_types_idx": (
                            f"CREATE INDEX IF NOT EXISTS source_evidence_linked_types_idx ON {self.table} "
                            "USING GIN (evidence_linked_types) WHERE record_type = 'evidence_item'"
                        ),
                    }
                    usable = self._usable_index_names(conn)
                    for index_name in _NON_CONCURRENT_INDEXES:
                        if index_name in usable:
                            continue
                        self._execute_ddl_with_lock_retry(conn, index_statements[index_name], f"create_{index_name}", budget)
                        executed.append(f"create_{index_name}")
                except EvidenceBootstrapLockTimeout as exc:
                    exc.startup_facts["ddl_statements"] = list(executed)
                    raise
                self._bootstrap_facts = {
                    "ddl_skipped": not executed,
                    "ddl_statements": executed,
                    "ddl_attempts": budget.attempts,
                    "ddl_lock_wait_s": round(budget.waited_s, 3),
                    "ddl_lock_timeout_s": budget.timeout_s,
                    "ddl_lock_budget_s": budget.budget_s,
                }
                expression_drift = self._projection_expression_drift(projections, state)
                if expression_drift:
                    self._bootstrap_facts["ddl_expression_drift"] = expression_drift
                    logger.warning(
                        "source_evidence generated projection expressions differ from the expected form: %s "
                        "(not rewritten at start)",
                        expression_drift,
                    )
                self._ensure_concurrent_lookup_indexes(conn)
            finally:
                if lock_acquired:
                    try:
                        conn.execute(
                            "SELECT pg_advisory_unlock(hashtext(%s), hashtext(%s))",
                            (lock_namespace, self.table),
                        )
                    except Exception:
                        pass

    def _read_projection_state(self, conn: Any, projections: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        """Catalog read of the generated projection columns that exist: expression, generated flag, comment."""
        rows = conn.execute(
            "SELECT a.attname, a.attgenerated, pg_get_expr(d.adbin, d.adrelid), col_description(a.attrelid, a.attnum) "
            "FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
            "WHERE a.attrelid = %s::regclass AND a.attname = ANY(%s) AND a.attnum > 0 AND NOT a.attisdropped",
            (self.table, list(projections)),
        ).fetchall()
        state: Dict[str, Dict[str, Any]] = {}
        for row in rows or ():
            values = list(row.values()) if isinstance(row, dict) else list(row)
            if len(values) != 4 or not isinstance(values[0], str):
                continue
            generated = values[1]
            if isinstance(generated, bytes):
                generated = generated.decode()
            # A same-named column that is not a stored generated one is not the projection: treat it as missing so the
            # ALTER (ADD COLUMN IF NOT EXISTS) behaves as before; it never rewrites a plain column.
            if generated != "s" and values[0] != "change_xid":
                continue
            state[values[0]] = {"expression": values[2], "comment": values[3]}
        return state

    def _projection_expression_drift(self, projections: Dict[str, Any], state: Dict[str, Dict[str, Any]]) -> list[str]:
        """Names whose stored generation expression (catalog read) differs from the expected one.

        No DDL: both sides go through ``_normalized_generation_expr``, which removes what the server's deparse adds
        (casts, parentheses, layout, quoting, the link-types function schema).  Reports only; a drifted column is
        never rewritten at start (that would be a full table rewrite).
        """
        return sorted(
            name
            for name, info in state.items()
            if name in projections
            and _normalized_generation_expr(info.get("expression")) != _normalized_generation_expr(projections[name][1])
        )

    def _usable_index_names(self, conn: Any) -> set[str]:
        """Non-concurrent bootstrap indexes that exist and are valid and ready (catalog read only)."""
        rows = conn.execute(
            "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = COALESCE(NULLIF(%s, ''), current_schema()) AND c.relname = ANY(%s) "
            "AND i.indisvalid AND i.indisready",
            (self.schema, list(_NON_CONCURRENT_INDEXES)),
        ).fetchall()
        names: set[str] = set()
        for row in rows or ():
            name = row.get("relname") if isinstance(row, dict) else (row[0] if isinstance(row, (tuple, list)) and row else None)
            if isinstance(name, str):
                names.add(name)
        return names

    def _execute_ddl_with_lock_retry(self, conn: Any, sql: str, label: str, budget: "_DdlLockBudget") -> None:
        """Run one DDL statement; LockNotAvailable is retried with bounded backoff inside the total deadline.

        Each attempt's lock_timeout and each backoff are clamped to the time left before the deadline, so the total
        wait never exceeds the stated budget by more than statement overhead (one lock_timeout no longer overruns it).
        """
        last_exc: BaseException | None = None
        while True:
            timeout_s = budget.attempt_timeout()
            if timeout_s is None:
                raise budget.timeout_error(label) from last_exc
            budget.attempts += 1
            started = time.monotonic()
            try:
                conn.execute(f"SET lock_timeout = '{max(1, int(timeout_s * 1000))}ms'")
                try:
                    conn.execute(sql)
                finally:
                    conn.execute("RESET lock_timeout")
                budget.waited_s += time.monotonic() - started
                return
            except Exception as exc:
                budget.waited_s += time.monotonic() - started
                if not _is_lock_not_available(exc):
                    raise
                last_exc = exc
                delay = budget.next_backoff()
                if delay is None:
                    raise budget.timeout_error(label) from exc
                logger.warning(
                    "source_evidence DDL %s: lock not available (attempt %d, %.1fs of %.1fs budget); retrying in %.2fs",
                    label, budget.attempts, budget.waited_s, budget.budget_s, delay,
                )
                time.sleep(delay)
                budget.waited_s += delay

    def _ensure_concurrent_lookup_indexes(self, conn: Any) -> None:
        """Create or repair non-blocking concurrent expression lookup indexes.

        CREATE INDEX CONCURRENTLY takes SHARE UPDATE EXCLUSIVE instead of SHARE
        or ACCESS EXCLUSIVE so active service writers are not blocked while
        building on the ~203 MB hosted table. If an earlier concurrent build
        was interrupted (process killed or connection lost), PostgreSQL leaves
        an index entry with indisvalid = false (or indisready = false) that
        CREATE INDEX CONCURRENTLY IF NOT EXISTS would otherwise skip on later
        starts and that the planner never uses. Check pg_index.indisvalid and
        pg_index.indisready first; if an index exists but is not valid/ready,
        drop it with DROP INDEX CONCURRENTLY IF EXISTS and rebuild it.
        """
        function = self._rank_key_function()
        conn.execute(
            f"CREATE OR REPLACE FUNCTION {function}(record_id TEXT, stored JSONB, part TEXT) RETURNS TEXT "
            f"LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $rank${_rank_key_body()}$rank$"
        )
        index_specs = _CONCURRENT_LOOKUP_INDEX_SPECS + _rank_index_specs(function)
        index_names = tuple(name for name, _ in index_specs)
        rows = conn.execute(
            """
            SELECT c.relname, i.indisvalid, i.indisready
            FROM pg_index i
            JOIN pg_class c ON c.oid = i.indexrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = COALESCE(NULLIF(%s, ''), current_schema())
              AND c.relname = ANY(%s)
            """,
            (self.schema, list(index_names)),
        ).fetchall()
        index_states: Dict[str, tuple[bool, bool]] = {}
        for row in rows or ():
            if isinstance(row, dict):
                name = row.get("relname")
                valid = row.get("indisvalid")
                ready = row.get("indisready")
            elif isinstance(row, (tuple, list)) and len(row) == 3:
                name, valid, ready = row[0], row[1], row[2]
            else:
                continue
            if isinstance(name, str) and isinstance(valid, bool) and isinstance(ready, bool):
                index_states[name] = (valid, ready)

        for index_name, index_expr in index_specs:
            qualified_index = (
                _quote_pg(f"{self.schema}.{index_name}")
                if self.schema
                else _quote_pg(index_name)
            )
            state = index_states.get(index_name)
            if state is not None:
                is_valid, is_ready = state
                if not (is_valid and is_ready):
                    logger.warning(
                        "Lookup index %s on %s is invalid or not ready (indisvalid=%s, indisready=%s); "
                        "dropping with DROP INDEX CONCURRENTLY IF EXISTS and rebuilding",
                        index_name,
                        self.table,
                        is_valid,
                        is_ready,
                    )
                    conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {qualified_index}")
                    logger.info(
                        "Rebuilding lookup index %s on %s with CREATE INDEX CONCURRENTLY IF NOT EXISTS",
                        index_name,
                        self.table,
                    )
                    conn.execute(
                        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index_name} ON {self.table} {index_expr}"
                    )
                    continue
                logger.info(
                    "Lookup index %s on %s is already valid and ready (indisvalid=%s, indisready=%s)",
                    index_name,
                    self.table,
                    is_valid,
                    is_ready,
                )
                continue
            logger.info(
                "Creating lookup index %s on %s with CREATE INDEX CONCURRENTLY IF NOT EXISTS",
                index_name,
                self.table,
            )
            conn.execute(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index_name} ON {self.table} {index_expr}"
            )

    def _rank_key_function(self) -> str:
        return _quote_pg(f"{self.schema or 'public'}.{_RANK_KEY_FUNCTION}")

    def _stored_size_facts(self) -> Dict[str, Any]:
        """Planner row estimate and on-disk bytes: catalogue reads whose cost does not grow with the table."""
        try:
            with self._get_connection() as conn:
                row = conn.execute(
                    "SELECT GREATEST(c.reltuples, 0)::bigint, pg_table_size(c.oid) "
                    "FROM pg_class c WHERE c.oid = %s::regclass",
                    (self.table,),
                ).fetchall()
        except Exception as exc:  # noqa: BLE001 - facts only; never fails construction
            return {"stored_size_error": type(exc).__name__}
        row = row[0] if row else None
        if not isinstance(row, (tuple, list, dict)) or len(row) < 2:
            return {}
        values = list(row.values()) if isinstance(row, dict) else list(row)
        try:
            return {"stored_rows_estimate": int(values[0] or 0), "table_bytes": int(values[1] or 0)}
        except (TypeError, ValueError):
            return {}

    def reload(self) -> None:
        self.clear()
        self._lazy_inprocess_scope.clear()
        self._lazy_masked_rows.clear()
        self._lazy_inprocess_owner.clear()
        self._lazy_inprocess_latest.clear()
        self._lazy_written_rows.clear()
        self._lazy_startup_rows.clear()
        facts: Dict[str, Any] = {"mode": "replay" if self.startup_replay else "lazy"}
        facts.update(self._bootstrap_facts)
        facts.update(self._stored_size_facts())
        if not self.startup_replay:
            facts.update({"rows_read": 0, "bytes_read": 0, "source_records": 0, "evidence_items": 0})
            self.startup_facts = facts
            return
        self._replaying = True
        try:
            with self._get_connection() as conn:
                cursor = conn.execute(
                    f"SELECT record_type, payload FROM {self.table} ORDER BY append_id ASC"
                )
                rows = cursor.fetchall()
            facts["rows_read"] = len(rows)
            # The SELECT reads every row of the table (heap and TOAST); jsonb arrives parsed, so the table size is the
            # byte count that was read.
            facts["bytes_read"] = facts.get("table_bytes", 0)
            records_by_type: Dict[str, list[Any]] = {
                record_type: [] for record_type in _EVIDENCE_REPLAY_ORDER
            }
            for row in rows:
                record_type = row[0] if isinstance(row, tuple) else row.get("record_type")
                payload = row[1] if isinstance(row, tuple) else row.get("payload")
                if isinstance(payload, str):
                    payload = json.loads(payload)
                normalized_type = str(record_type or "")
                loader = _EVIDENCE_LOADERS.get(normalized_type)
                if loader is None or not isinstance(payload, dict):
                    raise EvidenceValidationError(
                        f"Unsupported source evidence record type from Postgres: {record_type!r}"
                    )
                records_by_type[normalized_type].append(loader(payload))
            for record_type in _EVIDENCE_REPLAY_ORDER:
                for obj in records_by_type[record_type]:
                    if isinstance(obj, SourceRecord):
                        InMemoryEvidenceRepository.add_source_record(self, obj)
                    elif isinstance(obj, EvidenceItem):
                        InMemoryEvidenceRepository.add_evidence_item(self, obj)
                    elif isinstance(obj, EvidenceBundle):
                        InMemoryEvidenceRepository.add_bundle(self, obj)
                    elif isinstance(obj, KnowledgeObject):
                        InMemoryEvidenceRepository.add_knowledge_object(self, obj)
            facts["source_records"] = len(self._source_records)
            facts["evidence_items"] = len(self._evidence_items)
        finally:
            self._replaying = False
            self.startup_facts = facts

    def _upsert(self, record_type: str, record_id: str, payload: Dict[str, Any], tenant_id: str | None = None) -> None:
        scoped_id = _scoped_record_id(tenant_id, record_id)
        with self._get_connection() as conn:
            conn.execute(
                f"""
                INSERT INTO {self.table} (record_id, record_type, payload, change_xid)
                VALUES (%s, %s, %s::jsonb, pg_current_xact_id())
                ON CONFLICT (record_type, record_id)
                DO UPDATE SET payload = EXCLUDED.payload, change_xid = pg_current_xact_id()
                """,
                (
                    scoped_id,
                    record_type,
                    json.dumps(payload, ensure_ascii=True, sort_keys=True),
                ),
            )

    def _rollback_source_record(self, source: SourceRecord) -> None:
        self._source_records.pop(source.source_id, None)
        self._source_records_by_tenant.pop((source.tenant_id, source.source_id), None)
        dedupe_key = source.metadata.get("source_dedupe_key") if isinstance(source.metadata, dict) else None
        if dedupe_key:
            self._source_dedupe_index.pop(str(dedupe_key), None)
            self._source_dedupe_by_tenant.pop((source.tenant_id, str(dedupe_key)), None)

    def _rollback_evidence_item(self, item: EvidenceItem) -> None:
        self._evidence_items.pop(item.evidence_item_id, None)
        self._evidence_items_by_tenant.pop((item.tenant_id, item.evidence_item_id), None)
        dedupe_key = item.metadata.get("evidence_dedupe_key") if isinstance(item.metadata, dict) else None
        if dedupe_key:
            self._evidence_dedupe_index.pop(str(dedupe_key), None)
            self._evidence_dedupe_by_tenant.pop((item.tenant_id, str(dedupe_key)), None)

    def _rollback_bundle(self, bundle: EvidenceBundle) -> None:
        self._bundles.pop(bundle.evidence_bundle_id, None)
        self._bundles_by_tenant.pop((bundle.tenant_id, bundle.evidence_bundle_id), None)

    def _rollback_knowledge_object(self, knowledge_object: KnowledgeObject) -> None:
        self._knowledge_objects.pop(knowledge_object.knowledge_object_id, None)
        self._knowledge_objects_by_tenant.pop((knowledge_object.tenant_id, knowledge_object.knowledge_object_id), None)

    def _lazy_owner(self, record_type: str, key: str, tenant: str) -> Any | None:
        """The record the replay's dedupe map named as owner of ``key`` for ``tenant`` (normalized, "" untenanted):
        this process's owner entries first (keyed as the replay keyed them), then the oldest indexed stored owner."""
        owner_id = self._lazy_inprocess_owner.get((record_type, tenant, key))
        if owner_id is not None:
            owner = self._lazy_returned(record_type, tenant, owner_id) or self._read_one(record_type, owner_id, tenant or None)
            if owner is not None:
                return owner
        owner = self._stored_owner(record_type, key, tenant)
        if owner is None:
            return None
        # It answered with the object its map held for (tenant, owner id), which a later row aliasing that pair (a
        # non-round-trip tenant loading back to this one) replaced.
        id_attr = "source_id" if record_type == "source_record" else "evidence_item_id"
        return self._lazy_returned(record_type, tenant, getattr(owner, id_attr)) or owner

    def _stored_owner(self, record_type: str, key: str, tenant: str, upto_append_id: int | None = None) -> Any | None:
        """The oldest unmasked stored row whose loaded-back (tenant, key) is (``tenant``, ``key``), optionally only
        among rows appended at or before ``upto_append_id``: the owner the replay's dedupe map named at that point."""
        field = _DEDUPE_FIELDS_BY_RECORD_TYPE[record_type]
        # Stored rows this process wrote with a non-round-trip key/tenant are matched by their in-process form above,
        # not by their stored form (the replay never indexed their stored form in this process).
        # Masks name physical stored rows (the record_id column), never a loaded-back (tenant, id): a non-round-trip
        # tenant can load back printing like another tenant, and that alias must not hide the other tenant's row.
        masked = sorted(row_id for r_type, row_id in self._lazy_masked_rows if r_type == record_type)

        def _matches(r: Any) -> bool:
            return _metadata_dedupe_text(r.metadata, field) == key and (r.tenant_id or "") == tenant

        def _first(records: list[Any]) -> Any | None:
            return next((r for r in records if _matches(r)), None)

        if upto_append_id is not None:
            # Historical lookup (the owner the replay's map named at a startup row's position): rows this process
            # rewrote or masked are judged by their startup form, never by the payload a later write left in SQL.
            touched = {row_id for r_type, row_id in self._lazy_startup_rows if r_type == record_type}
            masked = sorted(set(masked) | touched)

        unmasked = "AND NOT (record_id = ANY(%s)) " if masked else ""
        bound = "AND append_id <= %s " if upto_append_id is not None else ""
        extra: tuple[Any, ...] = (*((masked,) if masked else ()), *((upto_append_id,) if upto_append_id is not None else ()))
        scalar_sql = (
            f"SELECT append_id, payload FROM {self.table} "
            f"WHERE record_type = %s AND {_NORMALIZED_DEDUPE_KEY_EXPR} = %s AND {_NORMALIZED_TENANT_SCOPE_EXPR} = %s "
            f"{unmasked}{bound}ORDER BY append_id ASC LIMIT 1"
        )
        params: tuple[Any, ...] = (record_type, key, tenant, *extra)
        if _may_be_nontext_str(key) or _may_be_nontext_str(tenant):
            # A stored float or object/array key or tenant may print as this key/tenant.  Merge both candidate sets
            # by append_id so the earliest eligible owner wins whichever set it came from (the two sets are
            # disjoint: a scalar match has a non-null normalized key and tenant, a non-text row lacks one).
            nontext_sql = (
                f"SELECT append_id, payload FROM {self.table} "
                f"WHERE record_type = %s AND {_NONTEXT_DEDUPE_PREDICATE} {unmasked}{bound}"
            )
            sql = f"SELECT payload FROM (({scalar_sql}) UNION ALL ({nontext_sql})) AS owners ORDER BY append_id ASC"
            params = (*params, record_type, *extra)
        else:
            sql = f"SELECT payload FROM ({scalar_sql}) AS owners ORDER BY append_id ASC"
        # Oldest owner first: the replay indexed stored rows in append order and a later row with the same key
        # deduped to the earlier one, so the earliest stored owner is the one the replay named.
        if upto_append_id is None:
            return _first(self._fetch_records(sql, params, record_type, tenant_id=tenant or None))
        sql = sql.replace("SELECT payload FROM (", "SELECT append_id, payload FROM (", 1)
        candidates: list[tuple[int, Any]] = [
            (append_id, startup)
            for (r_type, _row_id), snap in self._lazy_startup_rows.items()
            if r_type == record_type and snap is not None
            for append_id, startup in (snap,)
            if append_id <= upto_append_id and _matches(startup)
        ]
        try:
            with self._get_connection() as conn:
                rows = conn.execute(sql, params).fetchall()
        except Exception as exc:
            raise RuntimeError(f"PostgreSQL evidence query failed: {type(exc).__name__}") from None
        loader = _EVIDENCE_LOADERS[record_type]
        for row in rows:
            append_id = row[0] if isinstance(row, tuple) else row.get("append_id")
            payload = row[1] if isinstance(row, tuple) else row.get("payload")
            if isinstance(payload, str):
                payload = json.loads(payload)
            if isinstance(payload, dict):
                record = loader(payload)
                if _matches(record):
                    candidates.append((int(append_id), record))
                    break
        return min(candidates, key=lambda c: c[0])[1] if candidates else None

    def _lazy_alias_rows(self, record_type: str, tenant: str, record_id: str) -> list[tuple[str, int, Any]]:
        """(stored record_id, append_id, record) of the unmasked physical rows that load back to (``tenant``, ``record_id``),
        newest append first.  Indexed by object id; one row per stored tenant spelling of this id."""
        masked = sorted(row_id for r_type, row_id in self._lazy_masked_rows if r_type == record_type)
        unmasked = "AND NOT (record_id = ANY(%s)) " if masked else ""
        sql = (
            f"SELECT record_id, payload, append_id FROM {self.table} WHERE record_type = %s AND {_OBJECT_ID_EXPR} = %s "
            f"{unmasked}ORDER BY append_id DESC"
        )
        params: tuple[Any, ...] = (record_type, record_id, *((masked,) if masked else ()))
        try:
            with self._get_connection() as conn:
                rows = conn.execute(sql, params).fetchall()
        except Exception as exc:
            raise RuntimeError(f"PostgreSQL evidence query failed: {type(exc).__name__}") from None
        loader = _EVIDENCE_LOADERS[record_type]
        id_attr = "source_id" if record_type == "source_record" else "evidence_item_id"
        found: list[tuple[str, int, Any]] = []
        for row in rows:
            stored_id = row[0] if isinstance(row, tuple) else row.get("record_id")
            payload = row[1] if isinstance(row, tuple) else row.get("payload")
            append_id = row[2] if isinstance(row, tuple) else row.get("append_id")
            if isinstance(payload, str):
                payload = json.loads(payload)
            if not isinstance(payload, dict):
                continue
            record = loader(payload)
            if getattr(record, id_attr) == record_id and (record.tenant_id or "") == tenant:
                found.append((str(stored_id), int(append_id), record))
        return found

    def _lazy_returned(self, record_type: str, tenant: str, owner_id: str) -> Any | None:
        """The object the replay's per-tenant map held for (``tenant``, ``owner_id``): this process's last write the
        stored readback cannot show as newest, else the newest unmasked physical row loading back to that pair that the
        replay admitted.  The replay rejected (never added) a row whose key an earlier row of another id owned for this
        tenant, so such an alias row never replaced the map's object."""
        held = self._lazy_inprocess_latest.get((record_type, tenant, owner_id))
        if held is not None:
            return held
        field = _DEDUPE_FIELDS_BY_RECORD_TYPE[record_type]
        id_attr = "source_id" if record_type == "source_record" else "evidence_item_id"
        for stored_id, append_id, record in self._lazy_alias_rows(record_type, tenant, owner_id):
            key = _metadata_dedupe_text(record.metadata, field)
            if not key or (record_type, stored_id) in self._lazy_written_rows:
                return record
            # The first row with this (tenant, key) in append order is always admitted (nothing earlier owned it), so
            # the owner at this row's position is the oldest such row at or before it.
            owner = self._stored_owner(record_type, key, tenant, upto_append_id=append_id)
            if owner is None or getattr(owner, id_attr) == owner_id:
                return record
        return None

    def _lazy_dedupe_hit(self, record_type: str, metadata: Any, tenant_id: str | None, own_id: str) -> Any | None:
        """The record that already owns this write's dedupe key for its tenant, unless that is this record."""
        key = _metadata_dedupe_text(metadata, _DEDUPE_FIELDS_BY_RECORD_TYPE[record_type])
        if not key:
            return None
        id_attr = "source_id" if record_type == "source_record" else "evidence_item_id"
        owner = self._lazy_owner(record_type, key, _normalized_tenant(tenant_id) or "")
        return owner if owner is not None and getattr(owner, id_attr) != own_id else None

    def _keep_loaded_alias_scope(self, record_type: str, record_id: str, record: Any) -> None:
        """Before a stored write: when the physical row it upserts still holds its stored form (no write in this process
        touched it) and that form loads back under another tenant than this write's in-process tenant, keep what the
        replay's maps held for the loaded tenant.  The replay indexed the row under its loaded-back tenant at startup and
        a write under a different tenant spelling never replaced that tenant's owner entry or returned object, while the
        upsert overwrites (or masks) the only stored copy lazy lookups would find."""
        scoped_id = _scoped_record_id(record.tenant_id, record_id)
        if (record_type, scoped_id) in self._lazy_masked_rows or (record_type, scoped_id) in self._lazy_written_rows:
            return
        sql = f"SELECT payload FROM {self.table} WHERE record_type = %s AND record_id = %s"
        id_attr = "source_id" if record_type == "source_record" else "evidence_item_id"
        stored = next(
            (r for r in self._fetch_records(sql, (record_type, scoped_id), record_type)
             if getattr(r, id_attr) == record_id),
            None,
        )
        if stored is None:
            return
        loaded_tenant = stored.tenant_id or ""
        if loaded_tenant == (record.tenant_id or ""):
            return
        key = _metadata_dedupe_text(stored.metadata, _DEDUPE_FIELDS_BY_RECORD_TYPE[record_type])
        if key and (record_type, loaded_tenant, key) not in self._lazy_inprocess_owner:
            owner = self._lazy_owner(record_type, key, loaded_tenant)
            if owner is not None and getattr(owner, id_attr) == record_id:
                self._lazy_inprocess_owner[(record_type, loaded_tenant, key)] = record_id
        latest_key = (record_type, loaded_tenant, record_id)
        if latest_key not in self._lazy_inprocess_latest:
            returned = self._lazy_returned(record_type, loaded_tenant, record_id)
            if returned is not None:
                self._lazy_inprocess_latest[latest_key] = returned

    def _snapshot_startup_row(self, record_type: str, record_id: str, record: Any) -> None:
        """Before a stored write: keep the stored form of the physical row it upserts if this process has not touched
        that row yet (that form is the one the replay loaded at startup)."""
        scoped_id = _scoped_record_id(record.tenant_id, record_id)
        row_key = (record_type, scoped_id)
        if row_key in self._lazy_startup_rows:
            return
        sql = f"SELECT append_id, payload FROM {self.table} WHERE record_type = %s AND record_id = %s"
        try:
            with self._get_connection() as conn:
                rows = conn.execute(sql, (record_type, scoped_id)).fetchall()
        except Exception as exc:
            raise RuntimeError(f"PostgreSQL evidence query failed: {type(exc).__name__}") from None
        snapshot: tuple[int, Any] | None = None
        for row in rows:
            append_id = row[0] if isinstance(row, tuple) else row.get("append_id")
            payload = row[1] if isinstance(row, tuple) else row.get("payload")
            if isinstance(payload, str):
                payload = json.loads(payload)
            if isinstance(payload, dict):
                snapshot = (int(append_id), _EVIDENCE_LOADERS[record_type](payload))
        self._lazy_startup_rows[row_key] = snapshot

    def _note_lazy_rewrite(self, record_type: str, record_id: str, record: Any) -> None:
        """Before a stored write: when it moves this record off a key the record owns, keep that owner entry.  The
        replay's dedupe map kept it, so a later record with the old key still deduped to this one in this process."""
        field = _DEDUPE_FIELDS_BY_RECORD_TYPE[record_type]
        tenant = record.tenant_id or ""
        self._snapshot_startup_row(record_type, record_id, record)
        self._keep_loaded_alias_scope(record_type, record_id, record)
        scope = self._lazy_inprocess_scope.get((record_type, tenant, record_id))
        prior = scope[1] if scope is not None else self._read_one(record_type, record_id, tenant or None)
        if prior is None:
            return
        prior_key = _metadata_dedupe_text(prior.metadata, field)
        if (
            not prior_key
            or prior_key == _metadata_dedupe_text(record.metadata, field)
            or (record_type, tenant, prior_key) in self._lazy_inprocess_owner
        ):
            return
        id_attr = "source_id" if record_type == "source_record" else "evidence_item_id"
        owner = self._lazy_owner(record_type, prior_key, tenant)
        if owner is not None and getattr(owner, id_attr) == record_id:
            self._lazy_inprocess_owner[(record_type, tenant, prior_key)] = record_id

    def _note_lazy_write(self, record_type: str, record_id: str, record: Any) -> None:
        """Remember the in-process dedupe scope of a write whose key or tenant does not survive the JSON/jsonb round
        trip unchanged (``json.dumps(sort_keys=True)`` and jsonb reorder object keys, jsonb expands ``1e+20`` to an
        integer, a tuple loads back as a list): the replay deduped later writes in this process against ``str()`` of
        the value as written, before serialization."""
        field = _DEDUPE_FIELDS_BY_RECORD_TYPE[record_type]
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        tenant = record.tenant_id or ""
        values = (metadata.get(field), metadata.get("tenant_id"))
        prior = self._lazy_inprocess_scope.pop((record_type, tenant, record_id), None)
        if prior is not None:
            self._lazy_masked_rows.discard(prior[2])
        latest_key = (record_type, tenant, record_id)
        if all(v is None or isinstance(v, (str, int)) for v in values):
            # bool is an int; str/int/bool/None print the same after the round trip.  The replay's map now holds this
            # write for (tenant, id); readback shows it only if its physical row is the newest one aliasing that pair
            # (an upsert keeps the row's first append_id).  An untenanted pair has no alias (no non-text str is blank).
            self._lazy_inprocess_latest.pop(latest_key, None)
            if tenant:
                rows = self._lazy_alias_rows(record_type, tenant, record_id)
                if rows and rows[0][0] != _scoped_record_id(record.tenant_id, record_id):
                    self._lazy_inprocess_latest[latest_key] = record
            self._lazy_written_rows.add((record_type, _scoped_record_id(record.tenant_id, record_id)))
            return
        self._lazy_inprocess_latest[latest_key] = record
        key = _metadata_dedupe_text(metadata, field)
        # Mask the physical row this write upserted (its record_id column): the loaded-back tenant/id of that row may
        # alias a distinct scoped row, which must stay visible to stored-owner lookups.
        mask_key = (record_type, _scoped_record_id(record.tenant_id, record_id))
        self._lazy_masked_rows.add(mask_key)
        self._lazy_inprocess_scope[(record_type, tenant, record_id)] = (key, record, mask_key)
        if key:
            # Like the replay's dedupe map, an owner entry is never removed by a later rewrite of the same id.
            self._lazy_inprocess_owner[(record_type, tenant, key)] = record_id

    def add_source_record(self, source: SourceRecord) -> SourceRecord:
        if not self.startup_replay:
            existing = self._lazy_dedupe_hit("source_record", source.metadata, source.tenant_id, source.source_id)
            if existing is not None:
                return existing
            self._note_lazy_rewrite("source_record", source.source_id, source)
            self._upsert("source_record", source.source_id, source.to_dict(), tenant_id=source.tenant_id)
            self._note_lazy_write("source_record", source.source_id, source)
            return source
        stored = super().add_source_record(source)
        if stored.source_id == source.source_id:
            try:
                self._upsert("source_record", stored.source_id, stored.to_dict(), tenant_id=stored.tenant_id)
            except Exception:
                self._rollback_source_record(stored)
                raise
        return stored

    def add_evidence_item(self, item: EvidenceItem) -> EvidenceItem:
        if not self.startup_replay:
            if self.get_source_record(item.source_id, tenant_id=item.tenant_id) is None:
                raise EvidenceValidationError(f"EvidenceItem references unknown source_id: {item.source_id}")
            existing = self._lazy_dedupe_hit("evidence_item", item.metadata, item.tenant_id, item.evidence_item_id)
            if existing is not None:
                return existing
            self._note_lazy_rewrite("evidence_item", item.evidence_item_id, item)
            self._upsert("evidence_item", item.evidence_item_id, item.to_dict(), tenant_id=item.tenant_id)
            self._note_lazy_write("evidence_item", item.evidence_item_id, item)
            return item
        stored = super().add_evidence_item(item)
        if stored.evidence_item_id == item.evidence_item_id:
            try:
                self._upsert("evidence_item", stored.evidence_item_id, stored.to_dict(), tenant_id=stored.tenant_id)
            except Exception:
                self._rollback_evidence_item(stored)
                raise
        return stored

    def add_bundle(self, bundle: EvidenceBundle) -> EvidenceBundle:
        if not self.startup_replay:
            # The inherited checks read every reference through this class (PostgreSQL); nothing is retained.
            stored = super().add_bundle(bundle)
            self._rollback_bundle(stored)
            self._upsert("evidence_bundle", stored.evidence_bundle_id, stored.to_dict(), tenant_id=stored.tenant_id)
            return stored
        stored = super().add_bundle(bundle)
        try:
            self._upsert("evidence_bundle", stored.evidence_bundle_id, stored.to_dict(), tenant_id=stored.tenant_id)
        except Exception:
            self._rollback_bundle(stored)
            raise
        return stored

    def add_knowledge_object(self, knowledge_object: KnowledgeObject) -> KnowledgeObject:
        if not self.startup_replay:
            stored = super().add_knowledge_object(knowledge_object)
            self._rollback_knowledge_object(stored)
            self._upsert("knowledge_object", stored.knowledge_object_id, stored.to_dict(), tenant_id=stored.tenant_id)
            return stored
        stored = super().add_knowledge_object(knowledge_object)
        try:
            self._upsert("knowledge_object", stored.knowledge_object_id, stored.to_dict(), tenant_id=stored.tenant_id)
        except Exception:
            self._rollback_knowledge_object(stored)
            raise
        return stored

    def _fetch_records(self, sql: str, params: tuple[Any, ...], r_type: str, tenant_id: str | None | _Unscoped = _UNSCOPED) -> list[Any]:
        try:
            with self._get_connection() as conn:
                rows = conn.execute(sql, params).fetchall()
        except Exception as exc:
            raise RuntimeError(f"PostgreSQL evidence query failed: {type(exc).__name__}") from None
        loader = _EVIDENCE_LOADERS.get(r_type)
        if not loader:
            return []
        results: list[Any] = []
        for row in rows:
            if isinstance(row, tuple) and len(row) > 1:
                if row[0] != r_type:
                    continue
                payload = row[1]
            else:
                payload = row[0] if isinstance(row, tuple) else (row.get("payload") if isinstance(row, dict) else row)
            if isinstance(payload, str):
                payload = json.loads(payload)
            if not isinstance(payload, dict):
                continue
            if tenant_id is not _UNSCOPED:
                # Compare the tenant the model reports (stripped), as the replay's per-tenant maps did.
                metadata = payload.get("metadata")
                t = _normalized_tenant(metadata.get("tenant_id") if isinstance(metadata, dict) else None)
                if t != _normalized_tenant(tenant_id):
                    continue
            results.append(loader(payload))
        return results

    def _read_one(self, r_type: str, r_id: str, tenant_id: str | None | _Unscoped = _UNSCOPED) -> Any | None:
        if tenant_id is not _UNSCOPED:
            sql, params = f"SELECT payload FROM {self.table} WHERE record_type = %s AND record_id = %s", (r_type, _scoped_record_id(tenant_id, r_id))
            records = self._fetch_records(sql, params, r_type, tenant_id=tenant_id)
            if not records and _scoped_record_id(tenant_id, r_id) != r_id:
                # A tenant item the list shows may be stored under the bare id; the
                # payload tenant claim is still re-checked by _fetch_records.
                sql, params = f"SELECT payload FROM {self.table} WHERE record_type = %s AND record_id = %s", (r_type, r_id)
                records = self._fetch_records(sql, params, r_type, tenant_id=tenant_id)
            k = "source_id" if r_type == "source_record" else f"{r_type}_id"
            return next((r for r in records if getattr(r, k, None) == r_id), records[0] if records else None)
        else:
            sql = (
                "SELECT payload FROM ("
                f"(SELECT append_id, payload FROM {self.table} WHERE record_type = %s AND record_id = %s ORDER BY append_id DESC LIMIT 1) "
                "UNION ALL "
                f"(SELECT append_id, payload FROM {self.table} WHERE record_type = %s AND {_OBJECT_ID_EXPR} = %s ORDER BY append_id DESC LIMIT 1)"
                ") AS matched ORDER BY append_id DESC LIMIT 1"
            )
            params = (r_type, r_id, r_type, r_id)
        records = self._fetch_records(sql, params, r_type, tenant_id=tenant_id)
        k = "source_id" if r_type == "source_record" else f"{r_type}_id"
        return next((r for r in records if getattr(r, k, None) == r_id), records[0] if records else None)

    def _read_many(self, r_type: str, tenant_id: str | None | _Unscoped = _UNSCOPED) -> list[Any]:
        if tenant_id is not _UNSCOPED:
            where = "payload->'metadata'->>'tenant_id' = %s" if tenant_id is not None else "(payload->'metadata'->>'tenant_id' IS NULL OR payload->'metadata'->>'tenant_id' = '')"
            params = (r_type, tenant_id) if tenant_id is not None else (r_type,)
            sql = f"SELECT payload FROM {self.table} WHERE record_type = %s AND {where} ORDER BY append_id ASC"
        else:
            sql, params = f"SELECT payload FROM {self.table} WHERE record_type = %s ORDER BY append_id ASC", (r_type,)
        return self._fetch_records(sql, params, r_type, tenant_id=tenant_id)

    def _read_by_dedupe(self, r_type: str, field: str, key: str, tenant_id: str | None | _Unscoped = _UNSCOPED) -> Any | None:
        if _DEDUPE_FIELDS_BY_RECORD_TYPE.get(r_type) == field:
            if tenant_id is not _UNSCOPED:
                sql = (
                    f"SELECT payload FROM {self.table} "
                    f"WHERE record_type = %s AND {_DEDUPE_KEY_EXPR} = %s AND {_TENANT_SCOPE_EXPR} = %s "
                    "ORDER BY append_id DESC LIMIT 1"
                )
                params: tuple[Any, ...] = (r_type, key, tenant_id or "")
            else:
                sql = (
                    f"SELECT payload FROM {self.table} "
                    f"WHERE record_type = %s AND {_DEDUPE_KEY_EXPR} = %s "
                    "ORDER BY append_id DESC LIMIT 1"
                )
                params = (r_type, key)
        elif tenant_id is not _UNSCOPED:
            where = "AND payload->'metadata'->>'tenant_id' = %s" if tenant_id is not None else "AND (payload->'metadata'->>'tenant_id' IS NULL OR payload->'metadata'->>'tenant_id' = '')"
            params = (r_type, field, key, tenant_id) if tenant_id is not None else (r_type, field, key)
            sql = f"SELECT payload FROM {self.table} WHERE record_type = %s AND payload->'metadata'->>%s = %s {where} ORDER BY append_id DESC LIMIT 1"
        else:
            sql, params = f"SELECT payload FROM {self.table} WHERE record_type = %s AND payload->'metadata'->>%s = %s ORDER BY append_id DESC LIMIT 1", (r_type, field, key)
        records = self._fetch_records(sql, params, r_type, tenant_id=tenant_id)
        return next((r for r in records if str(r.metadata.get(field) or "") == key), None)

    def get_source_record(self, source_id: str, tenant_id: str | None | _Unscoped = _UNSCOPED) -> SourceRecord | None:
        if getattr(self, "_replaying", False):
            return super().get_source_record(source_id, tenant_id=tenant_id)
        return self._read_one("source_record", source_id, tenant_id)

    def get_source_record_by_dedupe_key(self, source_dedupe_key: str, tenant_id: str | None | _Unscoped = _UNSCOPED) -> SourceRecord | None:
        if getattr(self, "_replaying", False):
            return super().get_source_record_by_dedupe_key(source_dedupe_key, tenant_id=tenant_id)
        return self._read_by_dedupe("source_record", "source_dedupe_key", source_dedupe_key, tenant_id)

    def list_source_records(self, tenant_id: str | None | _Unscoped = _UNSCOPED) -> List[SourceRecord]:
        return self._read_many("source_record", tenant_id)

    def source_record_revision(self) -> tuple[int, int, int]:
        """Changes whenever a stored source record is inserted, updated or deleted, by any writer.

        Every write leaves a row version with a new ``xmin``.  One aggregate over row headers and ``append_id``:
        no payload is read.
        """
        rows = self._query_rows(
            "SELECT COUNT(*), COALESCE(SUM(append_id), 0), COALESCE(SUM(xmin::text::bigint), 0) "
            f"FROM {self.table} WHERE record_type = 'source_record'",
            (),
        )
        count, append_ids, versions = rows[0]
        return int(count), int(append_ids), int(versions)

    def latest_source_record_candidates(
        self, latest_run_by_connector: Mapping[str, str], active_symbols: Iterable[str]
    ) -> tuple[list[tuple[str, str, str, Any, Dict[str, Any]]], int]:
        """``(record_id, source_id, connector_id, created_at, rank metadata)`` rows that contain every connector's
        winner, and the number of distinct source_ids.

        Per connector at most one row overall, one in the accepted run, and one per active symbol; plus every
        irregular row.  A connector's winner is the top row of the filter matching its own run and symbol flags, so
        it is always among them.  As in the full list keyed by source_id, only the last appended row of a source_id
        counts.
        """
        metadata = "payload->'metadata'"
        row_object = f"{metadata}->'normalized_row'"
        projection = (
            f"record_id, payload->>'source_id', payload->>'connector_id', payload->>'created_at', "
            f"{_jsonb_pick(metadata, _SOURCE_RANK_METADATA_KEYS)} || jsonb_build_object('normalized_row', "
            f"{_jsonb_pick(row_object, _SOURCE_RANK_NORMALIZED_ROW_KEYS)})"
        )
        function = self._rank_key_function()
        key, run_key, symbol_key = (_rank_key(function, part) for part in ("", "run", "symbol"))
        # A scalar subquery stays a per-row index probe; NOT EXISTS could be planned as a join over the whole table.
        current = (
            f"o.append_id >= (SELECT n.append_id FROM {self.table} n WHERE n.record_type = 'source_record' "
            f"AND {_OBJECT_ID_EXPR} = o.payload->>'source_id' ORDER BY n.append_id DESC LIMIT 1)"
        )

        def top(column: str, prefix: str, extra: str = "TRUE") -> str:
            """The highest current row whose key starts with ``prefix``."""
            return (
                f"CROSS JOIN LATERAL (SELECT o.append_id FROM {self.table} o WHERE o.record_type = 'source_record' "
                f"AND {column} >= {prefix} || chr(1) AND {column} < {prefix} || chr(2) AND {extra} AND {current} "
                f"ORDER BY {column} DESC LIMIT 1) t"
            )

        def next_connector(after: str) -> str:
            return (
                f"SELECT split_part({key}, chr(1), 1) FROM {self.table} "
                f"WHERE record_type = 'source_record' AND {key} >= {after} ORDER BY {key} LIMIT 1"
            )

        runs = [(str(cid), str(run)) for cid, run in latest_run_by_connector.items() if run]
        symbols = sorted(active_symbols)
        accepted = "c.cid || chr(1) || r.run"
        # The connector list is a skip scan of the rank index: one seek per connector.
        sql = (
            f"WITH RECURSIVE c(cid) AS (({next_connector(chr(39) * 2)}) "
            f"UNION ALL SELECT ({next_connector('c.cid || chr(2)')}) FROM c WHERE c.cid IS NOT NULL), "
            "r(cid, run) AS (SELECT * FROM unnest(%s::text[], %s::text[])), "
            "s(symbol) AS (SELECT unnest(%s::text[])), "
            "top(append_id) AS ("
            f"SELECT t.append_id FROM c {top(key, 'c.cid')} "
            f"UNION SELECT t.append_id FROM c JOIN r USING (cid) {top(run_key, accepted)} "
            f"UNION SELECT t.append_id FROM c CROSS JOIN s {top(symbol_key, 'c.cid || chr(1) || s.symbol')} "
            # Accepted run and active symbol together: read through the run index, since a run is small.
            f"UNION SELECT t.append_id FROM c JOIN r USING (cid) "
            f"{top(run_key, accepted, f'split_part({symbol_key}, chr(1), 2) IN (SELECT symbol FROM s)')}"
            f") SELECT {projection} FROM {self.table} WHERE append_id = ANY(ARRAY(SELECT append_id FROM top))"
        )
        candidates = self._query_rows(sql, ([cid for cid, _ in runs], [run for _, run in runs], symbols))
        irregular = self._query_rows(
            f"SELECT {projection}, {current} FROM {self.table} o "
            f"WHERE o.record_type = 'source_record' AND {key} IS NULL",
            (),
        )
        self.irregular_source_record_count = len(irregular)
        # Regular rows carry their source_id in record_id (an index-only read); irregular ones bring their own.
        count = self._query_rows(
            f"SELECT COUNT(*) FROM (SELECT {_RECORD_ID_SOURCE_ID} FROM {self.table} "
            "WHERE record_type = 'source_record' AND record_id <> ALL(%s::text[]) "
            "UNION SELECT unnest(%s::text[])) AS ids",
            ([row[0] for row in irregular], [row[1] for row in irregular if row[1]]),
        )[0][0]
        rows = [tuple(row) for row in candidates] + [tuple(row[:5]) for row in irregular if row[5] and row[1]]
        return [
            (record_id, source_id, connector_id, created_at,
             json.loads(rank) if isinstance(rank, str) else rank)
            for record_id, source_id, connector_id, created_at, rank in sorted(rows, key=lambda row: row[1])
        ], int(count)

    def get_source_records_by_record_id(self, record_ids: Sequence[str]) -> Dict[str, SourceRecord]:
        """Full records for stored ``record_id`` values (unique index); a row that is gone is an error."""
        rows = self._query_rows(
            f"SELECT record_id, payload FROM {self.table} WHERE record_type = 'source_record' AND record_id = ANY(%s)",
            (list(record_ids),),
        )
        records = {
            record_id: SourceRecord.from_dict(json.loads(payload) if isinstance(payload, str) else payload)
            for record_id, payload in rows
        }
        missing = len(set(record_ids) - set(records))
        if missing:
            raise RuntimeError(f"PostgreSQL evidence changed during readback: {missing} source record(s) gone")
        return records

    def _query_rows(self, sql: str, params: tuple[Any, ...]) -> list[Any]:
        try:
            with self._get_connection() as conn:
                return conn.execute(sql, params).fetchall()
        except Exception as exc:
            raise RuntimeError(f"PostgreSQL evidence query failed: {type(exc).__name__}") from None

    def list_source_records_page(
        self,
        tenant_id: str,
        *,
        connector_id: str,
        limit: int,
        before_append_id: int | None = None,
    ) -> tuple[List[SourceRecord], int | None]:
        """One tenant's one connector, newest append first, at most ``limit`` rows.

        Served by ``source_evidence_source_connector_page_idx``; the cursor is the
        last returned ``append_id`` (keyset, so page cost does not grow with depth).
        Returns ``(records, next_cursor)``; ``next_cursor`` is None on the last page.
        """
        tenant = str(tenant_id or "").strip()
        connector = str(connector_id or "").strip()
        if not tenant or tenant == "*":
            raise ValueError("an explicit non-wildcard tenant_id is required for source record pages")
        if not connector:
            raise ValueError("connector_id is required for source record pages")
        page = max(1, min(int(limit), SOURCE_RECORD_PAGE_MAX))
        where = f"record_type = 'source_record' AND evidence_tenant_id = %s AND {_SOURCE_CONNECTOR_EXPR} = %s"
        params: tuple[Any, ...] = (tenant, connector)
        if before_append_id is not None:
            where += " AND append_id < %s"
            params += (int(before_append_id),)
        try:
            with self._get_connection() as conn:
                rows = conn.execute(
                    f"SELECT append_id, payload FROM {self.table} WHERE {where} "
                    "ORDER BY append_id DESC LIMIT %s",
                    (*params, page + 1),
                ).fetchall()
        except Exception as exc:
            raise RuntimeError(f"PostgreSQL evidence query failed: {type(exc).__name__}") from None
        records: list[SourceRecord] = []
        last_append_id: int | None = None
        for row in rows[:page]:
            append_id = row[0] if isinstance(row, (tuple, list)) else row.get("append_id")
            payload = row[1] if isinstance(row, (tuple, list)) else row.get("payload")
            if isinstance(payload, str):
                payload = json.loads(payload)
            if not isinstance(payload, dict):
                raise EvidenceValidationError("Source evidence owner returned a malformed source record")
            source = SourceRecord.from_dict(payload)
            if source.tenant_id != tenant or source.connector_id != connector:
                raise EvidenceValidationError("Source evidence owner returned a record outside the requested scope")
            records.append(source)
            last_append_id = int(append_id)
        return records, (last_append_id if len(rows) > page else None)

    def get_evidence_item(self, evidence_item_id: str, tenant_id: str | None | _Unscoped = _UNSCOPED) -> EvidenceItem | None:
        if getattr(self, "_replaying", False):
            return super().get_evidence_item(evidence_item_id, tenant_id=tenant_id)
        return self._read_one("evidence_item", evidence_item_id, tenant_id)

    def get_evidence_item_by_dedupe_key(self, evidence_dedupe_key: str, tenant_id: str | None | _Unscoped = _UNSCOPED) -> EvidenceItem | None:
        if getattr(self, "_replaying", False):
            return super().get_evidence_item_by_dedupe_key(evidence_dedupe_key, tenant_id=tenant_id)
        return self._read_by_dedupe("evidence_item", "evidence_dedupe_key", evidence_dedupe_key, tenant_id)

    def list_evidence_items(self, tenant_id: str | None | _Unscoped = _UNSCOPED) -> List[EvidenceItem]:
        return self._read_many("evidence_item", tenant_id)

    def list_evidence_items_page(
        self,
        tenant_id: str | None | _Unscoped = _UNSCOPED,
        *,
        limit: int,
        offset: int = 0,
        captured_from: str | None = None,
        captured_before: str | None = None,
        linked_entity_types: tuple[str, ...] | None = None,
    ) -> tuple[List[EvidenceItem], int]:
        if getattr(self, "_replaying", False):
            return super().list_evidence_items_page(
                tenant_id=tenant_id, limit=limit, offset=offset,
                captured_from=captured_from, captured_before=captured_before,
                linked_entity_types=linked_entity_types,
            )
        if tenant_id is not _UNSCOPED:
            where = "evidence_tenant_id = %s" if tenant_id is not None else "(evidence_tenant_id IS NULL OR evidence_tenant_id = '')"
            scope_params: tuple[Any, ...] = (tenant_id,) if tenant_id is not None else ()
        else:
            where, scope_params = "TRUE", ()
        if linked_entity_types is not None:
            # Array overlap counts/paginates each item once even with many links.
            where += " AND evidence_linked_types && %s::text[]"
            scope_params += (list(linked_entity_types),)
        windowed = captured_from is not None or captured_before is not None
        if windowed:
            try:
                return self._list_evidence_items_window(
                    where, scope_params, tenant_id, limit, offset, captured_from, captured_before, linked_entity_types=linked_entity_types, sql_cast=True
                )
            except RuntimeError:
                # A stored timestamp the SQL cast rejects must not fail the whole
                # read: filter the same population in Python with identical rules.
                return self._list_evidence_items_window(
                    where, scope_params, tenant_id, limit, offset, captured_from, captured_before, linked_entity_types=linked_entity_types, sql_cast=False
                )
        # The heavy metadata keys are dropped in SQL so they never leave the DB.
        stripped = "payload" + "".join(f" #- '{{metadata,{k}}}'" for k in EVIDENCE_LIST_OMITTED_METADATA_KEYS)
        base = f"FROM {self.table} WHERE record_type = %s AND {where}"
        try:
            with self._get_connection() as conn:
                count_row = conn.execute(f"SELECT COUNT(*) {base}", ("evidence_item", *scope_params)).fetchone()
        except Exception as exc:
            raise RuntimeError(f"PostgreSQL evidence query failed: {type(exc).__name__}") from None
        total = int((count_row[0] if isinstance(count_row, tuple) else list(count_row.values())[0]) if count_row else 0)
        # Ids first (index-only walk), payloads only for the page: the heap and
        # TOAST cost no longer grows with the offset.
        items = self._fetch_records(
            f"SELECT {stripped} FROM {self.table} t JOIN ("
            f"SELECT append_id {base} ORDER BY append_id DESC LIMIT %s OFFSET %s"
            ") page USING (append_id) ORDER BY t.append_id DESC",
            ("evidence_item", *scope_params, int(limit), int(offset)),
            "evidence_item",
            tenant_id=tenant_id,
        )
        return items, total

    def _list_evidence_items_window(
        self,
        where: str,
        scope_params: tuple[Any, ...],
        tenant_id: str | None | _Unscoped,
        limit: int,
        offset: int,
        captured_from: str | None,
        captured_before: str | None,
        *,
        sql_cast: bool,
        linked_entity_types: tuple[str, ...] | None = None,
    ) -> tuple[List[EvidenceItem], int]:
        """Page the evidence items captured in ``[captured_from, captured_before)``.

        Capture time is ``available_time`` then ``event_time`` (the BFF rule);
        rows with no parsable time never match. ``sql_cast`` filters in SQL
        behind a strict ISO guard; otherwise the tenant population is filtered
        in Python with the shared repository predicate.
        """
        if not sql_cast:
            items = [
                i for i in self._read_many("evidence_item", tenant_id)
                if evidence_item_in_capture_window(i, captured_from, captured_before)
                and (linked_entity_types is None or evidence_item_linked_entity_types(i) & set(linked_entity_types))
            ]
            window = list(reversed(items))[int(offset): int(offset) + int(limit)]
            return [strip_list_heavy_metadata(i) for i in window], len(items)
        # No BTRIM: legacy selection only falls back on an absent/empty value, so a
        # blank or padded string stays "odd" and is judged by the Python predicate.
        raw_ts = "evidence_capture_time"
        # Strict: hours 00-23, a zone only after a time, <=6 fraction digits. Anything
        # else (date+zone, 24:00, compact forms, ...) goes to the Python predicate.
        iso_guard = (
            r"'^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])"
            r"(([T ]([01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9]([.][0-9]{1,6})?)?(Z|[+-][0-9]{2}:[0-9]{2})?)?)$'"
        )
        has_zone = r"'(Z|[+-][0-9]{2}:[0-9]{2})$'"
        captured = (
            f"(CASE WHEN {raw_ts} ~ {iso_guard} THEN "
            f"(CASE WHEN {raw_ts} ~ {has_zone} THEN REPLACE({raw_ts}, 'Z', '+00:00')::timestamptz "
            f"ELSE ({raw_ts})::timestamp AT TIME ZONE 'UTC' END) END)"
        )
        # Stored timestamps the strict ISO guard does not recognise (compact
        # dates, ``+0000`` offsets, ...) still parse under the legacy
        # ``datetime.fromisoformat`` rule. Those rare rows are judged in Python
        # with the shared predicate and joined into the SQL window by id.
        bounds: list[Any] = []
        for value in (captured_from, captured_before):
            parsed = _capture_datetime(value) if value is not None else None
            if value is not None and parsed is None:
                return [], 0
            bounds.append(parsed)
        try:
            with self._get_connection() as conn:
                odd_rows = conn.execute(
                    f"SELECT append_id, {raw_ts} FROM {self.table} "
                    f"WHERE record_type = %s AND {where} AND {raw_ts} IS NOT NULL AND NOT ({raw_ts} ~ {iso_guard})",
                    ("evidence_item", *scope_params),
                ).fetchall()
        except Exception as exc:
            raise RuntimeError(f"PostgreSQL evidence query failed: {type(exc).__name__}") from None
        odd_ids: list[int] = []
        for row in odd_rows:
            append_id, raw = (row[0], row[1]) if isinstance(row, tuple) else list(row.values())[:2]
            moment = _capture_datetime(raw)
            if moment is None:
                continue
            if (bounds[0] is None or bounds[0] <= moment) and (bounds[1] is None or moment < bounds[1]):
                odd_ids.append(append_id)
        in_window = [f"{captured} IS NOT NULL"]
        params: list[Any] = []
        for parsed, op in ((bounds[0], ">="), (bounds[1], "<")):
            if parsed is None:
                continue
            in_window.append(f"{captured} {op} %s")
            params.append(parsed)
        clause = "(" + " AND ".join(in_window) + ")"
        if odd_ids:
            clause = f"({clause} OR append_id = ANY(%s))"
            params.append(odd_ids)
        clauses = [clause]
        stripped = "payload" + "".join(f" #- '{{metadata,{k}}}'" for k in EVIDENCE_LIST_OMITTED_METADATA_KEYS)
        base = f"FROM {self.table} WHERE record_type = %s AND {where} AND " + " AND ".join(clauses)
        base_params = ("evidence_item", *scope_params, *params)
        try:
            with self._get_connection() as conn:
                count_row = conn.execute(f"SELECT COUNT(*) {base}", base_params).fetchone()
        except Exception as exc:
            raise RuntimeError(f"PostgreSQL evidence query failed: {type(exc).__name__}") from None
        total = int((count_row[0] if isinstance(count_row, tuple) else list(count_row.values())[0]) if count_row else 0)
        items = self._fetch_records(
            f"SELECT {stripped} {base} ORDER BY append_id DESC LIMIT %s OFFSET %s",
            (*base_params, int(limit), int(offset)),
            "evidence_item",
            tenant_id=tenant_id,
        )
        return items, total

    def summarize_evidence_items(
        self,
        tenant_id: str | None | _Unscoped = _UNSCOPED,
    ) -> dict[str, Any]:
        if getattr(self, "_replaying", False):
            return super().summarize_evidence_items(tenant_id=tenant_id)
        if tenant_id is not _UNSCOPED:
            where = "evidence_tenant_id = %s" if tenant_id is not None else "(evidence_tenant_id IS NULL OR evidence_tenant_id = '')"
            scope_params: tuple[Any, ...] = (tenant_id,) if tenant_id is not None else ()
        else:
            where, scope_params = "TRUE", ()
        sql = (
            "SELECT evidence_source_type AS source_type, evidence_link_type AS link_type, evidence_credibility_tier AS credibility_tier, "
            "COUNT(*) AS row_count "
            f"FROM {self.table} WHERE record_type = %s AND {where} "
            "GROUP BY 1, 2, 3"
        )
        try:
            with self._get_connection() as conn:
                rows = conn.execute(sql, ("evidence_item", *scope_params)).fetchall()
        except Exception as exc:
            raise RuntimeError(f"PostgreSQL evidence query failed: {type(exc).__name__}") from None
        total = 0
        by_source_type: dict[str, int] = {}
        by_link_type: dict[str, int] = {}
        by_credibility_tier: dict[str, int] = {}
        for row in rows or ():
            if isinstance(row, dict):
                source_type = str(row.get("source_type") or "internal").strip() or "unknown"
                link_type = str(row.get("link_type") or "supporting").strip() or "unknown"
                credibility_tier = str(row.get("credibility_tier") or "unverified").strip() or "unknown"
                count = int(row.get("row_count") or 0)
            else:
                source_type = str(row[0] or "internal").strip() or "unknown"
                link_type = str(row[1] or "supporting").strip() or "unknown"
                credibility_tier = str(row[2] or "unverified").strip() or "unknown"
                count = int(row[3] or 0)
            total += count
            by_source_type[source_type] = by_source_type.get(source_type, 0) + count
            by_link_type[link_type] = by_link_type.get(link_type, 0) + count
            by_credibility_tier[credibility_tier] = by_credibility_tier.get(credibility_tier, 0) + count
        return {
            "total": total,
            "by_source_type": by_source_type,
            "by_link_type": by_link_type,
            "by_credibility_tier": by_credibility_tier,
        }

    def get_bundle(self, evidence_bundle_id: str, tenant_id: str | None | _Unscoped = _UNSCOPED) -> EvidenceBundle | None:
        if getattr(self, "_replaying", False):
            return super().get_bundle(evidence_bundle_id, tenant_id=tenant_id)
        return self._read_one("evidence_bundle", evidence_bundle_id, tenant_id)

    def list_bundles(self, tenant_id: str | None | _Unscoped = _UNSCOPED) -> List[EvidenceBundle]:
        return self._read_many("evidence_bundle", tenant_id)

    def get_knowledge_object(self, knowledge_object_id: str, tenant_id: str | None | _Unscoped = _UNSCOPED) -> KnowledgeObject | None:
        if getattr(self, "_replaying", False):
            return super().get_knowledge_object(knowledge_object_id, tenant_id=tenant_id)
        return self._read_one("knowledge_object", knowledge_object_id, tenant_id)

    def list_knowledge_objects(self, tenant_id: str | None | _Unscoped = _UNSCOPED) -> List[KnowledgeObject]:
        return self._read_many("knowledge_object", tenant_id)


def read_source_records_page(
    repository: Any,
    tenant_id: str,
    *,
    connector_id: str,
    limit: int,
    cursor: int | None = None,
) -> tuple[List[SourceRecord], int | None]:
    """Connector-scoped newest-first page from any source evidence owner.

    PostgreSQL owners answer from the connector page index with an ``append_id``
    keyset cursor. In-memory/JSONL owners (local and test configurations) page
    the tenant's records in reverse insertion order with the same contract; there
    the cursor is the count of newest records already returned.
    """
    page = max(1, min(int(limit), SOURCE_RECORD_PAGE_MAX))
    if isinstance(repository, PostgresSourceEvidenceRepository):
        return repository.list_source_records_page(
            tenant_id, connector_id=connector_id, limit=page, before_append_id=cursor
        )
    tenant = str(tenant_id or "").strip()
    connector = str(connector_id or "").strip()
    if not tenant or tenant == "*":
        raise ValueError("an explicit non-wildcard tenant_id is required for source record pages")
    if not connector:
        raise ValueError("connector_id is required for source record pages")
    matching = [
        source for source in reversed(repository.list_source_records(tenant_id=tenant))
        if source.connector_id == connector
    ]
    start = max(0, int(cursor or 0))
    end = start + page
    return matching[start:end], (end if end < len(matching) else None)


class SourceAdmissionCapacityError(RuntimeError):
    """Discovery cannot advance safely beyond its configured row cap."""


@dataclass
class SourceAdmissionCache:
    """Disposable, bounded discovery and admission memo for one controller.

    Only ``checked`` is a confirmed durable admission. Scan cursors and dirty
    ids survive a canceled statement; payloads never live here. The commit
    watermark is a snapshot xmin (xid8), not an append/sequence watermark.
    The cap includes ineligible rows. Exhaustion fails explicitly before a
    cursor can skip an untracked row; restart always rebuilds from receipts.
    """

    max_entries: int = 1_000_000
    checked: dict[int, str] = field(default_factory=dict)
    pending: dict[int, str] = field(default_factory=dict)
    scope: tuple[str, str, str] | None = None
    revisions: dict[int, str | None] = field(default_factory=dict)
    eligible: set[int] = field(default_factory=set)
    dirty: set[int] = field(default_factory=set)
    ready: dict[int, str] = field(default_factory=dict)
    prune_ids: deque[int] = field(default_factory=deque)
    baseline_after: int = -1
    low_bound: str | None = None
    high_bound: str | None = None
    change_after: tuple[str, int] | None = None
    baseline_complete: bool = False

    def reset(self, scope: tuple[str, str, str]) -> None:
        fresh = SourceAdmissionCache(max_entries=self.max_entries, scope=scope)
        self.__dict__.update(fresh.__dict__)

    def forget(self, append_id: int) -> None:
        for mapping in (self.revisions, self.checked, self.ready, self.pending):
            mapping.pop(append_id, None)
        self.eligible.discard(append_id)
        self.dirty.discard(append_id)

    def remember(self, append_id: int, fingerprint: str) -> None:
        if append_id in self.checked or len(self.checked) < self.max_entries:
            self.checked[append_id] = fingerprint

    def confirm_admitted(self) -> None:
        """Only after catch_up durably admitted the whole returned batch."""
        for append_id, fingerprint in self.pending.items():
            self.remember(append_id, fingerprint)
            if self.ready.get(append_id) == fingerprint:
                self.ready.pop(append_id)
        self.pending.clear()


def read_source_records_for_tenant(
    *,
    jsonl_path: Path,
    tenant_id: str,
    limit: int | None = None,
    already_admitted: Callable[[SourceRecord], bool] | None = None,
    summary: dict[str, Any] | None = None,
    admission_cache: SourceAdmissionCache | None = None,
    deadline: float | None = None,
    monotonic: Callable[[], float] | None = None,
) -> list[SourceRecord]:
    """Read normalized records for one tenant without taking source write ownership.

    Postgres reads query the owner table directly with read-only autocommit
    statements and constrain rows by their persisted tenant claim. JSONL is
    retained for local/test configurations, but the caller still supplies an
    explicit tenant and the repository's tenant index enforces that scope.
    With ``limit``, stored change_xid ranges detect old-id revisions. Only
    new/rewritten rows need payloads, eligibility checks or receipt reads.
    A restart baselines all tenant source ids once, including legacy NULL
    markers. Every statement releases its snapshot before Python processing.
    The memo supplies the eligibility count; no per-tick COUNT or JSON filter.
    Without ``limit`` the original read API remains available to other callers.
    """
    tenant = str(tenant_id or "").strip()
    if not tenant or tenant == "*":
        raise ValueError("an explicit non-wildcard tenant_id is required for source evidence reads")

    if limit is not None and limit < 1:
        raise ValueError("source read limit must be positive")

    def eligible(source: SourceRecord) -> bool:
        return source.status == SourceRecordStatus.NORMALIZED and not (
            source.source_type == SourceType.MARKET and source.metadata.get("collector_market_bundle")
        )

    backend = os.getenv("SOURCE_INGEST_EVIDENCE_BACKEND", "jsonl").strip().lower()
    if backend in ("", "jsonl"):
        records = JsonlEvidenceRepository(jsonl_path).list_source_records(tenant_id=tenant)
        if limit is None:
            return records
        candidates = [source for source in records if eligible(source)]
        selected = []
        for source in candidates:
            if already_admitted is None or not already_admitted(source):
                selected.append(source)
                if len(selected) == limit:
                    break
        if summary is not None:
            summary.update(eligible_source_count=len(candidates), source_read_limit=limit,
                           source_summary_origin="source-ingest.tenant_eligible_records_jsonl")
        return selected
    if backend != "postgres":
        raise ValueError("SOURCE_INGEST_EVIDENCE_BACKEND must be jsonl or postgres")

    dsn = os.getenv("SOURCE_INGEST_EVIDENCE_DSN") or os.getenv("DATABASE_URL")
    if not dsn:
        raise ValueError("SOURCE_INGEST_EVIDENCE_DSN or DATABASE_URL is required for Postgres evidence reads")
    table = _quote_pg(os.getenv("SOURCE_INGEST_EVIDENCE_TABLE", "source_ingest.source_evidence"))
    try:
        import psycopg  # type: ignore[import]
    except ImportError as exc:
        raise RuntimeError("psycopg is required when SOURCE_INGEST_EVIDENCE_BACKEND=postgres") from exc

    records: list[SourceRecord] = []
    where = "record_type = %s AND payload->'metadata'->>'tenant_id' = %s"
    params: tuple[Any, ...] = ("source_record", tenant)

    def clock() -> float:
        return monotonic() if monotonic is not None else time.monotonic()

    def read_rows(sql: str, values: tuple[Any, ...]) -> list[Any]:
        # execute() consumes the result before returning; autocommit releases
        # its snapshot immediately. No transaction spans Python processing,
        # receipt lookups, or a subsequent payload batch. No schema changes.
        started = clock()
        try:
            with psycopg.connect(dsn, autocommit=True, application_name="distillation-worker") as conn:
                conn.execute("SET default_transaction_read_only = on")
                conn.execute("SET statement_timeout = '4500ms'")
                return conn.execute(sql, values).fetchall()
        finally:
            if summary is not None:
                summary["source_read_statements"] = summary.get("source_read_statements", 0) + 1
                summary["source_longest_read_upper_seconds"] = max(
                    summary.get("source_longest_read_upper_seconds", 0.0), clock() - started,
                )

    def decode(row: Any) -> SourceRecord:
        payload = row[0] if isinstance(row, tuple) else row.get("payload")
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            raise EvidenceValidationError("Source evidence owner returned a malformed source record")
        source = SourceRecord.from_dict(payload)
        if source.tenant_id != tenant:
            raise EvidenceValidationError("Source evidence owner returned a record outside the requested tenant")
        return source

    read_started = clock()
    if summary is not None:
        summary.update(source_read_statements=0, source_longest_read_upper_seconds=0.0, source_payloads_decoded=0)
    try:
        if limit is None:
            rows = read_rows(f"SELECT payload FROM {table} WHERE {where} ORDER BY append_id ASC", params)
            return [decode(row) for row in rows]

        cache = admission_cache if admission_cache is not None else SourceAdmissionCache()
        scope = (dsn, table, tenant)
        if cache.scope != scope:
            cache.reset(scope)
        cache.pending.clear()
        stored_scope = "record_type = 'source_record' AND evidence_tenant_id = %s"
        partial = False
        deadline_reached = False

        def over_deadline() -> bool:
            nonlocal partial, deadline_reached
            if deadline is not None and clock() >= deadline:
                partial = True
                deadline_reached = True
                return True
            return False

        def values(row: Any, *names: str) -> tuple[Any, ...]:
            return tuple(row[name] for name in names) if isinstance(row, dict) else tuple(row)

        def resumable_read(sql: str, params: tuple[Any, ...]) -> list[Any] | None:
            nonlocal partial
            try:
                return read_rows(sql, params)
            except Exception as exc:
                if getattr(exc, "sqlstate", None) != "57014" and type(exc).__name__ != "QueryCanceled":
                    raise
                partial = True
                logger.warning("Source discovery statement canceled; retaining cursor and pending ids")
                return None

        # Fixed-cost, payload-free deletion reconciliation on the existing tick,
        # independent of change discovery: at most 1000 known ids. There is no
        # delete writer today. A future retention owner must accept this bounded
        # delay or provide deletion revisions before enabling retention.
        probe = list(islice(cache.prune_ids, 1000))
        if probe and not over_deadline():
            rows = resumable_read(
                f"SELECT append_id FROM {table} WHERE {stored_scope} AND append_id = ANY(%s)",
                (tenant, probe),
            )
            if rows is not None:
                live = {int(values(row, "append_id")[0]) for row in rows}
                for append_id in probe:
                    cache.prune_ids.popleft()
                    if append_id in live:
                        cache.prune_ids.append(append_id)
                    else:
                        cache.forget(append_id)

        if cache.high_bound is None and not over_deadline():
            rows = resumable_read("SELECT pg_snapshot_xmin(pg_current_snapshot())::text AS high_bound", ())
            if rows is not None:
                cache.high_bound = str(values(rows[0], "high_bound")[0])
                if cache.low_bound is None:
                    # Capture BEFORE the baseline. A transaction that allocated
                    # an old append_id but commits after that page remains >= low.
                    cache.low_bound = cache.high_bound
        page_size = 10_000
        while cache.high_bound is not None:
            if over_deadline():
                break
            if not cache.baseline_complete:
                projection = resumable_read(
                    # Bound physical work even across a long run of other
                    # record types/tenants. Filtering before LIMIT could scan
                    # the entire remaining heap just to prove end-of-baseline.
                    f"WITH batch AS MATERIALIZED (SELECT append_id, record_type, evidence_tenant_id, change_xid "
                    f"FROM {table} WHERE append_id > %s ORDER BY append_id LIMIT %s) "
                    "SELECT append_id, change_xid::text AS change_xid, "
                    "(record_type = 'source_record' AND evidence_tenant_id = %s) AS in_scope "
                    "FROM batch ORDER BY append_id",
                    (cache.baseline_after, page_size, tenant),
                )
            else:
                # The fixed high came from an earlier snapshot xmin. Recheck it
                # in this statement's snapshot too: no transaction spans pages.
                # No transaction with xid < high can still commit later. A lower
                # xid still in progress pins xmin, so it cannot be skipped by a
                # higher xid that happens to commit first.
                cursor = "" if cache.change_after is None else " AND (change_xid, append_id) > (%s::xid8, %s)"
                projection = resumable_read(
                    f"SELECT append_id, change_xid::text AS change_xid FROM {table} "
                    f"WHERE {stored_scope} AND change_xid >= %s::xid8 AND change_xid < %s::xid8 "
                    "AND change_xid < pg_snapshot_xmin(pg_current_snapshot())" + cursor +
                    " ORDER BY change_xid, append_id LIMIT %s",
                    (tenant, cache.low_bound, cache.high_bound,
                     *((cache.change_after or ()) if cursor else ()), page_size),
                )
            if projection is None:
                break
            for row in projection:
                if not cache.baseline_complete:
                    append_id, revision, in_scope = values(row, "append_id", "change_xid", "in_scope")
                    if not in_scope:
                        cache.baseline_after = int(append_id)
                        continue
                else:
                    append_id, revision = values(row, "append_id", "change_xid")
                append_id = int(append_id)
                if append_id not in cache.revisions:
                    if len(cache.revisions) >= cache.max_entries or len(cache.prune_ids) >= cache.max_entries:
                        raise SourceAdmissionCapacityError("source admission memo capacity exceeded; increase cap before retry")
                    cache.prune_ids.append(append_id)
                    cache.dirty.add(append_id)
                elif cache.revisions[append_id] != revision:
                    cache.dirty.add(append_id)
                cache.revisions[append_id] = revision
                if not cache.baseline_complete:
                    cache.baseline_after = append_id
                else:
                    cache.change_after = (str(revision), append_id)
            if len(projection) < page_size:
                if not cache.baseline_complete:
                    cache.baseline_complete = True
                    # Reconcile writes committed during the baseline next tick.
                else:
                    cache.low_bound = cache.high_bound
                cache.high_bound = None
                cache.change_after = None
                break

        available: dict[int, SourceRecord] = {}

        def fetch(ids: list[int]) -> bool:
            rows = resumable_read(
                f"SELECT payload, append_id, md5(payload::text) AS payload_fingerprint, "
                f"change_xid::text AS change_xid FROM {table} "
                f"WHERE {stored_scope} AND append_id = ANY(%s) ORDER BY append_id",
                (tenant, ids),
            )
            if rows is None:
                return False
            found = set()
            for row in rows:
                source = decode(row)
                _, append_id, fingerprint, revision = values(row, "payload", "append_id", "payload_fingerprint", "change_xid")
                append_id = int(append_id)
                found.add(append_id)
                cache.revisions[append_id] = revision
                cache.dirty.discard(append_id)
                if summary is not None:
                    summary["source_payloads_decoded"] = summary.get("source_payloads_decoded", 0) + 1
                if not eligible(source):
                    cache.eligible.discard(append_id)
                    cache.checked.pop(append_id, None)
                    cache.ready.pop(append_id, None)
                    continue
                cache.eligible.add(append_id)
                if cache.checked.get(append_id) == fingerprint:
                    cache.ready.pop(append_id, None)
                elif already_admitted is not None and already_admitted(source):
                    cache.remember(append_id, fingerprint)
                    cache.ready.pop(append_id, None)
                else:
                    cache.ready[append_id] = fingerprint
                    # Keep at most the first admission batch of decoded bodies.
                    if len(available) < limit or append_id < max(available):
                        available[append_id] = source
                        if len(available) > limit:
                            del available[max(available)]
            for append_id in set(ids) - found:
                cache.forget(append_id)
            return True

        # Seed/update eligibility even when admission is limited to one batch.
        # Dirty ids retain canceled or deadline-paused payload work independently
        # of the scan cursor. Only pre-fetch carried-over ready ids strictly
        # below the next unresolved dirty id (``batch[0]``), and never admit any
        # ready id at or above ``min(cache.dirty)``, preserving strict append
        # order across deadline/cancel interruptions and resumes.
        dirty = sorted(cache.dirty)
        carried_ready = [i for i in sorted(cache.ready)[:limit] if i not in cache.dirty]
        carried_idx = 0
        for start in range(0, len(dirty), limit):
            batch = dirty[start:start + limit]
            if carried_idx < len(carried_ready) and carried_ready[carried_idx] < batch[0]:
                carried_before: list[int] = []
                while carried_idx < len(carried_ready) and carried_ready[carried_idx] < batch[0]:
                    append_id = carried_ready[carried_idx]
                    carried_idx += 1
                    if append_id in cache.ready and append_id not in available:
                        carried_before.append(append_id)
                if carried_before:
                    if over_deadline() or not fetch(carried_before):
                        break
            if over_deadline():
                break
            if not fetch(batch):
                break
        lowest_dirty = min(cache.dirty) if cache.dirty else None
        selected = [
            i for i in sorted(cache.ready)[:limit]
            if lowest_dirty is None or i < lowest_dirty
        ]
        missing = [i for i in selected if i not in available]
        if missing and not over_deadline():
            fetch(missing)
        for append_id in selected:
            if append_id not in cache.ready:
                continue
            if append_id not in available:
                # Preserve append order if an earlier ready id could not be
                # fetched before cancellation or the shared tick deadline.
                break
            records.append(available[append_id])
            cache.pending[append_id] = cache.ready[append_id]
        if summary is not None:
            summary.update(eligible_source_count=len(cache.eligible), source_read_limit=limit,
                           source_summary_origin="source-ingest.postgres.change_xid_memo",
                           source_scan_complete=cache.baseline_complete and cache.high_bound is None,
                           source_read_partial=partial,
                           source_read_deadline_reached=deadline_reached,
                           source_eligibility_complete=cache.baseline_complete and not cache.dirty,
                           source_changed_count=len(dirty), source_cached_count=len(cache.checked),
                           source_payloads_decoded=summary.get("source_payloads_decoded", 0),
                           source_pending_reads=len(cache.dirty), source_memo_rows=len(cache.revisions))

    except (EvidenceValidationError, SourceAdmissionCapacityError):
        raise
    except Exception as exc:
        raise RuntimeError(f"PostgreSQL evidence query failed: {type(exc).__name__}") from None
    finally:
        if summary is not None:
            summary["source_read_seconds"] = clock() - read_started
    return records


def build_source_evidence_repository(
    jsonl_path: Path,
) -> InMemoryEvidenceRepository:
    """Factory: returns JsonlEvidenceRepository unless SOURCE_INGEST_EVIDENCE_BACKEND=postgres."""
    backend = os.getenv("SOURCE_INGEST_EVIDENCE_BACKEND", "jsonl").strip().lower()
    if backend in ("", "jsonl"):
        return JsonlEvidenceRepository(jsonl_path)
    if backend != "postgres":
        raise ValueError("SOURCE_INGEST_EVIDENCE_BACKEND must be jsonl or postgres")
    dsn = os.getenv("SOURCE_INGEST_EVIDENCE_DSN") or os.getenv("DATABASE_URL")
    if not dsn:
        raise ValueError(
            "SOURCE_INGEST_EVIDENCE_DSN or DATABASE_URL is required for Postgres evidence store"
        )
    table = os.getenv("SOURCE_INGEST_EVIDENCE_TABLE", "source_ingest.source_evidence")
    bootstrap = (
        os.getenv("SOURCE_INGEST_EVIDENCE_BOOTSTRAP", "1").strip().lower()
        not in ("0", "false", "no")
    )
    return PostgresSourceEvidenceRepository(
        dsn=dsn, table=table, bootstrap=bootstrap, startup_replay=_startup_replay_enabled()
    )
