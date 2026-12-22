"""Postgres-backed retrieval engine combining native FTS and pgvector via native SQL RRF."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import psycopg
from psycopg.rows import dict_row

try:
    import pgvector.psycopg
    _PGVECTOR_AVAILABLE = True
except ImportError:
    _PGVECTOR_AVAILABLE = False

from services.search.filters import (
    INDEX_WRITE_STATEMENT_TIMEOUT_MS,
    QUERY_READ_STATEMENT_TIMEOUT_MS,
    E2E_CONNECTOR_ID_PREFIXES,
    E2E_CONTENT_REF_PREFIXES,
    E2E_DATA_ORIGINS,
    E2E_METADATA_KEYS,
    E2E_PROVIDER_MARKER,
    INDEX_TEST_ORIGIN_METADATA_KEY,
    SearchAccessContext,
    SearchCapabilityUnavailableError,
    SearchFilters,
    SearchPolicyError,
    SearchRequest,
)
from services.search.evaluation.replay_context import (
    ReplayContextError,
    build_replay_context,
    configured_signing_key,
)
from services.search.local_embeddings import LocalEmbeddingEngine
from services.search.zh_segmentation import lexical_text


# Schema application at service start. The advisory lock id is a fixed literal so every search-svc
# (and rebuild_index) contends on the same lock.
_SCHEMA_LOCK_ID = int.from_bytes(hashlib.sha256(b"search_retrieval_index_schema").digest()[:8], "big", signed=True)
_PRIMARY_KEY_MIGRATION_SQL = """
    DO $$
    BEGIN
        IF EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'search_retrieval_index'::regclass
              AND conname = 'search_retrieval_index_pkey'
              AND pg_get_constraintdef(oid) = 'PRIMARY KEY (id)'
        ) THEN
            ALTER TABLE search_retrieval_index DROP CONSTRAINT search_retrieval_index_pkey;
            ALTER TABLE search_retrieval_index ADD PRIMARY KEY (tenant_id, id);
        END IF;
    END $$;
"""

# Access paths of the hybrid keyword leg, applied by setup_schema after the schema file, so an
# existing database gets them at the next service start.
#
# The leg wants the newest LEXICAL_WINDOW eligible matches. For a common term the partial index
# returns active rows newest first and the scan stops once the window is full. For a rare term that
# scan would read every active row, so the matches are looked up in the GIN index instead.
# Row-level security keeps the retrieval role from using that GIN index directly: tsv @@ query is
# not leakproof, so it may only run after the tenant policy, as a per-row filter that detoasts tsv.
# The function therefore runs as the table owner and applies the tenant policy itself (no tenant
# set means no rows). It returns nothing but ids of the caller's own active rows, newest first; the
# caller still reads those rows under RLS with the full eligibility filter. More ids than the limit
# means a common term (and an arbitrary subset of its matches): use the newest-first scan.
# cpu_tuple_cost: the planner does not count detoasting tsv, so it could pick a btree index alone and
# filter every active row. At 1000 per fetched row the GIN index is always worth its pages, and it
# is still combined with an active-row index, which skips the heap pages of superseded matches.
LEXICAL_RARE_MATCH_LIMIT = 2000
_LEXICAL_ACCESS_PATH_SQL = f"""
    CREATE INDEX IF NOT EXISTS idx_search_retrieval_active_recent
        ON search_retrieval_index (tenant_id, updated_at DESC, id) WHERE is_active;
    CREATE OR REPLACE FUNCTION search_lexical_match_ids(match tsquery) RETURNS SETOF varchar
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = pg_catalog, public, pg_temp
    SET enable_seqscan = off
    SET enable_indexscan = off
    SET cpu_tuple_cost = 1000
    AS $fn$
        SELECT id FROM (
            SELECT id, updated_at FROM search_retrieval_index
            WHERE is_active
              AND tenant_id = current_setting('pantheon.current_tenant', true)
              AND current_setting('pantheon.current_tenant', true) <> ''
              AND tsv @@ match
            LIMIT {LEXICAL_RARE_MATCH_LIMIT + 1}
        ) matched
        ORDER BY updated_at DESC, id
    $fn$;
    REVOKE ALL ON FUNCTION search_lexical_match_ids(tsquery) FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION search_lexical_match_ids(tsquery) TO pantheon_retrieval;
"""


def _schema_marker(sql: str) -> str:
    """Table comment proving this schema file (and the fixed statements after it) was applied."""
    applied = "\n--\n".join((sql, _PRIMARY_KEY_MIGRATION_SQL, _LEXICAL_ACCESS_PATH_SQL))
    digest = hashlib.sha256(applied.encode("utf-8")).hexdigest()
    return f"pantheon_search_schema_sha256:{digest}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _test_origin_sql_predicate() -> str:
    """Canonical SQL predicate matching filters.is_test_origin_record on indexed rows."""
    return """
        COALESCE((metadata -> %(index_test_origin_key)s::text) = 'true'::jsonb, FALSE)
        OR EXISTS (
            SELECT 1
            FROM unnest(%(e2e_connector_id_prefixes)s::text[]) AS p
            WHERE starts_with(btrim(COALESCE(metadata ->> 'connector_id', '')), p)
        )
        OR EXISTS (
            SELECT 1
            FROM unnest(%(e2e_content_ref_prefixes)s::text[]) AS p
            WHERE starts_with(btrim(COALESCE(metadata ->> 'content_ref', '')), p)
               OR starts_with(btrim(COALESCE(metadata ->> 'canonical_url', '')), p)
               OR starts_with(COALESCE(content_ref, ''), p)
        )
        OR EXISTS (
            SELECT 1
            FROM unnest(%(e2e_metadata_keys)s::text[]) AS k
            WHERE metadata ? k
              AND metadata -> k IS NOT NULL
              AND metadata -> k NOT IN ('null'::jsonb, 'false'::jsonb, '""'::jsonb, '0'::jsonb, '[]'::jsonb, '{}'::jsonb)
        )
        OR strpos(lower(COALESCE(metadata ->> 'provider', '')), %(e2e_provider_marker)s::text) > 0
        OR COALESCE((metadata -> 'is_test') = 'true'::jsonb, FALSE)
        OR COALESCE((metadata -> 'test_only') = 'true'::jsonb, FALSE)
        OR lower(btrim(COALESCE(metadata ->> 'data_origin', ''))) = ANY(%(e2e_data_origins)s::text[])
    """


def _test_origin_sql_params() -> dict[str, Any]:
    return {
        "index_test_origin_key": INDEX_TEST_ORIGIN_METADATA_KEY,
        "e2e_connector_id_prefixes": list(E2E_CONNECTOR_ID_PREFIXES),
        "e2e_content_ref_prefixes": list(E2E_CONTENT_REF_PREFIXES),
        "e2e_metadata_keys": list(E2E_METADATA_KEYS),
        "e2e_provider_marker": E2E_PROVIDER_MARKER,
        "e2e_data_origins": sorted(E2E_DATA_ORIGINS),
    }


# One active index row per page: news, social and paper rows that share a tenant and a
# metadata.source_dedupe_key keep only the newest capture; older captures are deactivated and
# lose their embedding (id and content stay for audit). macro, market and internal_note rows and
# rows without a key are never touched. The literals below must match the partial index in
# sql/retrieval_index.sql (idx_search_retrieval_page_dedupe_key).
ONE_ROW_PER_PAGE_SOURCE_TYPES = ("news", "social", "paper")
_PAGE_TYPES_SQL = "('news', 'social', 'paper')"
_PAGE_KEY_SQL = "NULLIF(btrim(metadata ->> 'source_dedupe_key'), '')"
# Deterministic "newest capture first" order: the row event_time, then available_time, then id.
# indexed_at is deliberately not used: it differs between rebuilds, so the winner of a page
# would change when the index is rebuilt. COLLATE "C" keeps SQL and Python tie-breaking identical.
_NEWEST_FIRST_SQL = 'event_time DESC NULLS LAST, available_time DESC NULLS LAST, id COLLATE "C" DESC'
DEFAULT_RETIRE_BATCH_SIZE = 500
_MIN_DT = datetime.min.replace(tzinfo=timezone.utc)
# Desired-active flag of the canonical record, mirrored from metadata like bool(meta.get("is_active", True)).
_META_DESIRED_ACTIVE_SQL = (
    "NOT COALESCE(metadata -> 'is_active' IN "
    "('false'::jsonb, '0'::jsonb, '\"\"'::jsonb, 'null'::jsonb), FALSE)"
)
# A superseded row counts as correctly indexed: it reports the canonical desired flag, so the
# rolling audit, the update sweep and force_full neither re-activate nor re-embed it.
_PROJECTED_ACTIVE_SQL = (
    f"CASE WHEN superseded_by IS NOT NULL AND NOT is_active THEN {_META_DESIRED_ACTIVE_SQL} "
    "ELSE is_active END"
)


def page_dedupe_key(record: Any) -> str | None:
    """The page key of an index record when it takes part in one-row-per-page, else None."""
    if str(getattr(record, "source_type", "") or "") not in ONE_ROW_PER_PAGE_SOURCE_TYPES:
        return None
    key = str((getattr(record, "metadata", None) or {}).get("source_dedupe_key") or "").strip()
    return key or None


def capture_order_key(
    event_time: Any, available_time: Any, row_id: str
) -> tuple[bool, datetime, bool, datetime, str]:
    """Python twin of _NEWEST_FIRST_SQL: non-null beats null, newer timestamp beats older, then id DESC."""
    et = _parse_iso(event_time)
    at = _parse_iso(available_time)
    return (et is not None, et or _MIN_DT, at is not None, at or _MIN_DT, str(row_id))


def _page_lock_id(tenant_id: str) -> int:
    """Stable signed 64-bit advisory lock id for the page writers of one tenant."""
    digest = hashlib.sha256(f"search_index_one_row_per_page:{tenant_id}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


# Eligible candidates for a page key are rows currently active OR previously deactivated only by
# supersession whose canonical metadata still desires active. Explicitly soft-deleted rows
# (is_active = FALSE, superseded_by IS NULL) and canonically inactive rows are excluded.
_ELIGIBLE_WINNER_SQL = f"""
SELECT id, is_active, superseded_by, (embedding IS NULL) AS needs_embedding, search_text
FROM search_retrieval_index
WHERE tenant_id = %(tenant_id)s AND source_type IN {_PAGE_TYPES_SQL}
  AND {_PAGE_KEY_SQL} = %(page_key)s
  AND (is_active OR (superseded_by IS NOT NULL AND {_META_DESIRED_ACTIVE_SQL}))
ORDER BY {_NEWEST_FIRST_SQL}
LIMIT 1
"""

_PROMOTE_WINNER_SQL = """
UPDATE search_retrieval_index
SET is_active = TRUE, superseded_by = NULL, updated_at = NOW()
WHERE tenant_id = %(tenant_id)s AND id = %(winner_id)s
  AND (NOT is_active OR superseded_by IS NOT NULL)
"""

_SUPERSEDE_OTHERS_SQL = f"""
UPDATE search_retrieval_index
SET is_active = FALSE, embedding = NULL, superseded_by = %(winner_id)s, updated_at = NOW()
WHERE tenant_id = %(tenant_id)s AND is_active AND source_type IN {_PAGE_TYPES_SQL}
  AND {_PAGE_KEY_SQL} = %(page_key)s
  AND id <> %(winner_id)s
"""

# Rows retired earlier by a capture that has itself been superseded or re-keyed now point at the kept row.
_REPOINT_SQL = f"""
UPDATE search_retrieval_index
SET superseded_by = %(winner_id)s, updated_at = NOW()
WHERE tenant_id = %(tenant_id)s AND NOT is_active AND superseded_by IS NOT NULL
  AND superseded_by <> %(winner_id)s AND source_type IN {_PAGE_TYPES_SQL}
  AND {_PAGE_KEY_SQL} = %(page_key)s
  AND id <> %(winner_id)s
"""

_CLEAR_ORPHAN_SUPERSEDED_SQL = f"""
UPDATE search_retrieval_index
SET superseded_by = NULL, updated_at = NOW()
WHERE tenant_id = %(tenant_id)s AND source_type IN {_PAGE_TYPES_SQL}
  AND {_PAGE_KEY_SQL} = %(page_key)s
  AND superseded_by IS NOT NULL
"""

_RETIRE_SQL = f"""
WITH dup_keys AS (
    SELECT {_PAGE_KEY_SQL} AS page_key
    FROM search_retrieval_index
    WHERE tenant_id = %(tenant_id)s AND is_active AND source_type IN {_PAGE_TYPES_SQL}
      AND {_PAGE_KEY_SQL} IS NOT NULL
    GROUP BY 1
    HAVING count(*) > 1
), ranked AS (
    SELECT s.id,
           row_number() OVER w AS rn,
           first_value(s.id) OVER w AS winner_id
    FROM search_retrieval_index s
    JOIN dup_keys d ON NULLIF(btrim(s.metadata ->> 'source_dedupe_key'), '') = d.page_key
    WHERE s.tenant_id = %(tenant_id)s AND s.is_active AND s.source_type IN {_PAGE_TYPES_SQL}
    WINDOW w AS (
        PARTITION BY d.page_key
        ORDER BY s.event_time DESC NULLS LAST, s.available_time DESC NULLS LAST, s.id COLLATE "C" DESC
    )
), losers AS (
    SELECT id, winner_id FROM ranked WHERE rn > 1 ORDER BY id LIMIT %(limit)s
), retired AS (
    UPDATE search_retrieval_index s
    SET is_active = FALSE, embedding = NULL, superseded_by = losers.winner_id, updated_at = NOW()
    FROM losers
    WHERE s.tenant_id = %(tenant_id)s AND s.id = losers.id AND s.is_active
    RETURNING s.id
)
SELECT (SELECT count(*) FROM retired) AS retired,
       (SELECT count(*) FROM ranked WHERE rn > 1) AS total_duplicates
"""

# Market rows are excluded from the research search index (source records stay in source_evidence).
# Existing market rows are retired through the same bounded Phase D step: deactivated and stripped
# of their embedding while keeping their id/content for audit.
_RETIRE_MARKET_SQL = """
WITH candidates AS (
    SELECT id
    FROM search_retrieval_index
    WHERE tenant_id = %(tenant_id)s
      AND source_type = 'market'
      AND (is_active OR embedding IS NOT NULL)
    ORDER BY id COLLATE "C" ASC
), targets AS (
    SELECT id FROM candidates LIMIT %(limit)s
), retired AS (
    UPDATE search_retrieval_index s
    SET is_active = FALSE, embedding = NULL, superseded_by = NULL, updated_at = NOW()
    FROM targets
    WHERE s.tenant_id = %(tenant_id)s AND s.id = targets.id
      AND (s.is_active OR s.embedding IS NOT NULL)
    RETURNING s.id
)
SELECT (SELECT count(*) FROM retired) AS retired,
       (SELECT count(*) FROM candidates) AS total_market
"""


def _parse_iso(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _format_lexical_query(query: str) -> str:
    return lexical_text(query)


@dataclass
class RetrievalIndexRecord:
    id: str
    record_kind: str
    title: str
    search_text: str
    tenant_id: str = "default"
    persona_id: str | None = None
    workspace_id: str | None = None
    environment_scope: Sequence[str] = ("paper",)
    access_scope: Sequence[str] = ("public",)
    license_scope: str = "internal"
    role_scope: Sequence[str] = ()
    sensitivity: str = "internal"
    capital_pool_scope: Sequence[str] = ()
    source_type: str = "internal_note"
    asset_class: Sequence[str] = ()
    strategy_id: str | None = None
    content_ref: str | None = None
    citation_label: str | None = None
    evidence_bundle_id: str | None = None
    evidence_item_id: str | None = None
    event_time: datetime | str | None = None
    available_time: datetime | str | None = None
    relevance_score: float = 0.0
    embedding: list[float] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    version: int = 1
    is_active: bool = True
    indexed_at: datetime | str | None = None
    updated_at: datetime | str | None = None


@dataclass(frozen=True)
class RetrievalHitItem:
    id: str
    record_kind: str
    score: float
    title: str
    search_text: str
    content_ref: str | None
    citation_label: str | None
    evidence_bundle_id: str | None
    evidence_item_id: str | None
    component_scores: dict[str, Any]
    metadata: dict[str, Any]
    updated_at: str | None
    ranker_version: str
    matched_terms: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "record_kind": self.record_kind,
            "score": self.score,
            "title": self.title,
            "search_text": self.search_text,
            "content_ref": self.content_ref,
            "citation_label": self.citation_label,
            "evidence_bundle_id": self.evidence_bundle_id,
            "evidence_item_id": self.evidence_item_id,
            "component_scores": dict(self.component_scores),
            "metadata": dict(self.metadata),
            "updated_at": self.updated_at,
            "ranker_version": self.ranker_version,
            "matched_terms": list(self.matched_terms),
        }


class PostgresRetrievalBackend:
    """Production retrieval backend utilizing Postgres FTS + pgvector."""

    def __init__(
        self,
        dsn: str | None = None,
        embedding_engine: LocalEmbeddingEngine | None = None,
    ) -> None:
        self.dsn = dsn or os.getenv(
            "PANTHEON_SEARCH_POSTGRES_DSN",
            "postgresql://postgres:postgres@localhost:25432/pantheon_search",
        )
        self.embedding_engine = embedding_engine or LocalEmbeddingEngine()
        if self.embedding_engine.dimension != 1024:
            raise SearchCapabilityUnavailableError("Selected model dimension requires an explicit retrieval schema migration")

    def _get_connection(self, *, schema_admin: bool = False) -> psycopg.Connection:
        conn = None
        try:
            conn = psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=5,
                                   options=f"-c statement_timeout={INDEX_WRITE_STATEMENT_TIMEOUT_MS}")
            if _PGVECTOR_AVAILABLE and not schema_admin:
                pgvector.psycopg.register_vector(conn)
            with conn.cursor() as cur:
                cur.execute("SET random_page_cost = 1.1;")
                if not schema_admin:
                    cur.execute("SET ROLE pantheon_retrieval")
            return conn
        except Exception as exc:
            if conn is not None:
                conn.close()
            raise SearchCapabilityUnavailableError("Retrieval database connection unavailable") from exc

    def check_health(self) -> dict[str, Any]:
        try:
            lexical_text("")
            with self._get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.execute("SELECT extversion FROM pg_extension WHERE extname='vector'")
                    row = cur.fetchone()
                    vector_version = row["extversion"] if row else None
                    cur.execute("SELECT lexical_text FROM search_retrieval_index LIMIT 0")
            embedding_ready = self.embedding_engine.is_ready()
            return {
                "status": "ok" if vector_version and embedding_ready else "unavailable",
                "backend": "postgres_pgvector",
                "pgvector_version": vector_version,
                "vector_dimension": self.embedding_engine.dimension,
                "embedding_ready": embedding_ready,
                "reason": None if embedding_ready else "embedding_model_unavailable",
            }
        except Exception as exc:
            return {"status": "unavailable", "backend": "postgres_pgvector", "reason": "retrieval_database_unavailable"}

    def setup_schema(self, schema_file: str | None = None, *, skip_if_current: bool = False) -> bool:
        """Apply the idempotent retrieval schema; return True when DDL ran, False when skipped as current.

        Runs under a transaction-scoped advisory lock so two starts (or a start and a rebuild)
        cannot interleave their DDL. With ``skip_if_current`` (the service start path) the schema
        file is applied only when the table comment does not carry the digest of this exact file:
        the check is a catalog read that writes no row and takes no table lock, whereas re-running
        the file would take ACCESS EXCLUSIVE (ALTER TABLE, POLICY) and SHARE (CREATE INDEX) locks
        on a live table even when nothing changes. rebuild_index applies unconditionally.
        """
        sql_path = schema_file or str(Path(__file__).parent / "sql" / "retrieval_index.sql")
        if not os.path.exists(sql_path):
            return False
        with open(sql_path, "r", encoding="utf-8") as f:
            sql = f.read()
        marker = _schema_marker(sql)
        with self._get_connection(schema_admin=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_ID,))
                if skip_if_current:
                    cur.execute(
                        "SELECT obj_description(to_regclass('search_retrieval_index'), 'pg_class') AS marker"
                    )
                    row = cur.fetchone()
                    if row and row["marker"] == marker:
                        conn.rollback()
                        return False
                cur.execute(sql)
                cur.execute(_PRIMARY_KEY_MIGRATION_SQL)
                cur.execute(_LEXICAL_ACCESS_PATH_SQL)
                cur.execute("ALTER TABLE search_retrieval_index FORCE ROW LEVEL SECURITY;")
                cur.execute(f"COMMENT ON TABLE search_retrieval_index IS '{marker}'")
            conn.commit()
        return True

    def index_documents(self, records: Sequence[RetrievalIndexRecord]) -> int:
        if not records:
            return 0
        # Older captures of a page are written without an embedding (they are superseded in the
        # same transaction), so a rebuild never pays to embed a row that cannot be searched.
        losers = self._superseded_record_ids(records)
        texts_to_embed = [r.search_text for r in records if r.embedding is None and r.id not in losers]
        embeddings = []
        if texts_to_embed:
            if not self.embedding_engine.is_ready():
                # Never upsert null embeddings into the hybrid index: that would let the
                # pipeline checkpoint and scheduler report a healthy tick over an unsearchable index.
                raise SearchCapabilityUnavailableError(
                    "embedding_model_unavailable: local embedding engine is not ready; index not written"
                )
            embeddings = self.embedding_engine.embed_documents(texts_to_embed)

        emb_idx = 0
        final_records = []
        for rec in records:
            if rec.embedding is None and rec.id in losers:
                final_records.append(rec)
            elif rec.embedding is None:
                final_records.append(
                    RetrievalIndexRecord(
                        id=rec.id,
                        record_kind=rec.record_kind,
                        tenant_id=rec.tenant_id,
                        persona_id=rec.persona_id,
                        workspace_id=rec.workspace_id,
                        environment_scope=rec.environment_scope,
                        access_scope=rec.access_scope,
                        license_scope=rec.license_scope,
                        role_scope=rec.role_scope,
                        sensitivity=rec.sensitivity,
                        capital_pool_scope=rec.capital_pool_scope,
                        source_type=rec.source_type,
                        asset_class=rec.asset_class,
                        strategy_id=rec.strategy_id,
                        title=rec.title,
                        search_text=rec.search_text,
                        content_ref=rec.content_ref,
                        citation_label=rec.citation_label,
                        evidence_bundle_id=rec.evidence_bundle_id,
                        evidence_item_id=rec.evidence_item_id,
                        event_time=rec.event_time,
                        available_time=rec.available_time,
                        relevance_score=rec.relevance_score,
                        embedding=embeddings[emb_idx],
                        metadata=rec.metadata,
                        version=rec.version,
                        is_active=rec.is_active,
                    )
                )
                emb_idx += 1
            else:
                final_records.append(rec)

        return self._upsert_documents_impl(final_records, require_promoted_embeddings=True)

    def purge_legacy_memory(self) -> dict[str, Any]:
        """Remove only the retired memory projection using rebuild maintenance authority.

        The normal retrieval role remains tenant-scoped. Maintenance must see all
        tenants: row_security=off raises rather than silently counting an RLS
        subset when the configured schema-admin connection cannot bypass RLS.
        Counts and deletion share a transaction and exclude concurrent writers.
        """
        kinds = ("institutional_memory", "persona_memory")
        with self._get_connection(schema_admin=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL row_security = off")
                cur.execute("LOCK TABLE search_retrieval_index IN SHARE ROW EXCLUSIVE MODE")

                def counts() -> dict[str, int]:
                    cur.execute("SELECT record_kind, count(*) AS n FROM search_retrieval_index GROUP BY record_kind")
                    return {row["record_kind"]: row["n"] for row in cur.fetchall()}

                before = counts()
                cur.execute("DELETE FROM search_retrieval_index WHERE record_kind = ANY(%s)", (list(kinds),))
                deleted = cur.rowcount
                after = counts()
                if any(after.get(kind, 0) for kind in kinds) or deleted != sum(before.get(kind, 0) for kind in kinds):
                    raise RuntimeError("legacy memory cleanup count mismatch")
                if {k: n for k, n in before.items() if k not in kinds} != after:
                    raise RuntimeError("legacy memory cleanup changed non-memory rows")
            conn.commit()
        return {
            "before_counts": {kind: before.get(kind, 0) for kind in kinds},
            "deleted_count": deleted,
            "after_counts": {kind: after.get(kind, 0) for kind in kinds},
            "retained_counts": after,
        }

    def upsert_documents(self, records: Sequence[RetrievalIndexRecord]) -> int:
        return self._upsert_documents_impl(records, require_promoted_embeddings=False)

    def _recompute_page_key(
        self, cur: Any, tenant_id: str, page_key: str
    ) -> tuple[str, str, str] | None:
        """Recompute supersession for one (tenant_id, page_key) inside an active locked transaction.

        Promotes the newest eligible capture (including a previously superseded row if the old
        winner moved to a different key or was deactivated), supersedes all other active rows
        for that key, and repoints any older superseded rows. Returns ``(tenant_id, id, search_text)``
        when the kept winner has a NULL embedding and needs embedding before commit.
        """
        params = {"tenant_id": tenant_id, "page_key": page_key}
        cur.execute(_ELIGIBLE_WINNER_SQL, params)
        winner = cur.fetchone()
        if not winner:
            cur.execute(_CLEAR_ORPHAN_SUPERSEDED_SQL, params)
            return None
        winner_id = winner["id"]
        if not winner["is_active"] or winner["superseded_by"] is not None:
            cur.execute(_PROMOTE_WINNER_SQL, {"tenant_id": tenant_id, "winner_id": winner_id})
        cur.execute(_SUPERSEDE_OTHERS_SQL, {"tenant_id": tenant_id, "page_key": page_key, "winner_id": winner_id})
        cur.execute(_REPOINT_SQL, {"tenant_id": tenant_id, "page_key": page_key, "winner_id": winner_id})
        if winner["needs_embedding"]:
            return (tenant_id, winner_id, winner["search_text"])
        return None

    def _embed_promoted_winners(
        self,
        cur: Any,
        promoted: Sequence[tuple[str, str, str]],
        *,
        require_embeddings: bool,
    ) -> None:
        """Compute and write embeddings for promoted winners that lost theirs while superseded."""
        if not promoted:
            return
        if not self.embedding_engine.is_ready():
            if require_embeddings:
                raise SearchCapabilityUnavailableError(
                    "embedding_model_unavailable: local embedding engine is not ready; promoted row not embedded"
                )
            return
        vectors = self.embedding_engine.embed_documents([text for _, _, text in promoted])
        current_tenant = None
        for (tenant_id, row_id, _), vec in zip(promoted, vectors):
            if tenant_id != current_tenant:
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant_id,))
                current_tenant = tenant_id
            cur.execute(
                "UPDATE search_retrieval_index SET embedding = %s, updated_at = NOW() "
                "WHERE tenant_id = %s AND id = %s AND is_active AND embedding IS NULL",
                (list(vec), tenant_id, row_id),
            )

    def _upsert_documents_impl(
        self,
        records: Sequence[RetrievalIndexRecord],
        *,
        require_promoted_embeddings: bool,
    ) -> int:
        if not records:
            return 0

        insert_sql = """
        INSERT INTO search_retrieval_index (
            id, record_kind, tenant_id, persona_id, workspace_id,
            environment_scope, access_scope, license_scope, role_scope,
            sensitivity, capital_pool_scope, source_type, asset_class,
            strategy_id, title, search_text, content_ref, citation_label,
            evidence_bundle_id, evidence_item_id, event_time, available_time,
            relevance_score, embedding, lexical_text, metadata, version, is_active
        ) VALUES (
            %(id)s, %(record_kind)s, %(tenant_id)s, %(persona_id)s, %(workspace_id)s,
            %(environment_scope)s, %(access_scope)s, %(license_scope)s, %(role_scope)s,
            %(sensitivity)s, %(capital_pool_scope)s, %(source_type)s, %(asset_class)s,
            %(strategy_id)s, %(title)s, %(search_text)s, %(content_ref)s, %(citation_label)s,
            %(evidence_bundle_id)s, %(evidence_item_id)s, %(event_time)s, %(available_time)s,
            %(relevance_score)s, %(embedding)s, %(lexical_text)s, %(metadata)s, %(version)s, %(is_active)s
        )
        ON CONFLICT (tenant_id, id) DO UPDATE SET
            record_kind = EXCLUDED.record_kind,
            persona_id = EXCLUDED.persona_id,
            workspace_id = EXCLUDED.workspace_id,
            environment_scope = EXCLUDED.environment_scope,
            access_scope = EXCLUDED.access_scope,
            license_scope = EXCLUDED.license_scope,
            role_scope = EXCLUDED.role_scope,
            sensitivity = EXCLUDED.sensitivity,
            capital_pool_scope = EXCLUDED.capital_pool_scope,
            source_type = EXCLUDED.source_type,
            asset_class = EXCLUDED.asset_class,
            strategy_id = EXCLUDED.strategy_id,
            title = EXCLUDED.title,
            search_text = EXCLUDED.search_text,
            lexical_text = EXCLUDED.lexical_text,
            content_ref = EXCLUDED.content_ref,
            citation_label = EXCLUDED.citation_label,
            evidence_bundle_id = EXCLUDED.evidence_bundle_id,
            evidence_item_id = EXCLUDED.evidence_item_id,
            event_time = EXCLUDED.event_time,
            available_time = EXCLUDED.available_time,
            relevance_score = EXCLUDED.relevance_score,
            embedding = COALESCE(EXCLUDED.embedding, search_retrieval_index.embedding),
            metadata = EXCLUDED.metadata,
            version = search_retrieval_index.version + 1,
            is_active = EXCLUDED.is_active,
            superseded_by = NULL,
            updated_at = NOW();
        """

        # Serialize page writers per tenant in sorted order before reading existing keys or writing
        # rows so concurrent captures and re-keys always converge on one active row per page key.
        tenants_in_batch = sorted({rec.tenant_id or "default" for rec in records})
        ids_by_tenant: dict[str, list[str]] = {}
        affected_keys: dict[str, set[str]] = {}
        for rec in records:
            rec_tenant = rec.tenant_id or "default"
            ids_by_tenant.setdefault(rec_tenant, []).append(rec.id)
            new_key = page_dedupe_key(rec)
            if new_key:
                affected_keys.setdefault(rec_tenant, set()).add(new_key)

        with self._get_connection() as conn:
            with conn.cursor() as cur:
                for tenant in tenants_in_batch:
                    cur.execute("SELECT pg_advisory_xact_lock(%s)", (_page_lock_id(tenant),))

                # Capture existing page keys before upserting so re-keyed, deactivated or re-typed
                # rows trigger supersession recomputation on their previous key as well as the new one.
                current_tenant = None
                for tenant in tenants_in_batch:
                    cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant,))
                    current_tenant = tenant
                    cur.execute(
                        f"SELECT {_PAGE_KEY_SQL} AS page_key FROM search_retrieval_index "
                        f"WHERE tenant_id = %s AND id = ANY(%s) AND source_type IN {_PAGE_TYPES_SQL} "
                        f"AND {_PAGE_KEY_SQL} IS NOT NULL",
                        (tenant, ids_by_tenant[tenant]),
                    )
                    for row in cur.fetchall():
                        if row["page_key"]:
                            affected_keys.setdefault(tenant, set()).add(row["page_key"])

                for rec in records:
                    rec_tenant = rec.tenant_id or "default"
                    if rec_tenant != current_tenant:
                        cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (rec_tenant,))
                        current_tenant = rec_tenant
                    params = {
                        "id": rec.id,
                        "record_kind": rec.record_kind,
                        "tenant_id": rec.tenant_id,
                        "persona_id": rec.persona_id,
                        "workspace_id": rec.workspace_id,
                        "environment_scope": list(rec.environment_scope),
                        "access_scope": list(rec.access_scope),
                        "license_scope": rec.license_scope,
                        "role_scope": list(rec.role_scope),
                        "sensitivity": rec.sensitivity,
                        "capital_pool_scope": list(rec.capital_pool_scope),
                        "source_type": rec.source_type,
                        "asset_class": list(rec.asset_class),
                        "strategy_id": rec.strategy_id,
                        "title": rec.title,
                        "search_text": rec.search_text,
                        "lexical_text": lexical_text(f"{rec.title} {rec.search_text}"),
                        "content_ref": rec.content_ref,
                        "citation_label": rec.citation_label,
                        "evidence_bundle_id": rec.evidence_bundle_id,
                        "evidence_item_id": rec.evidence_item_id,
                        "event_time": _parse_iso(rec.event_time),
                        "available_time": _parse_iso(rec.available_time),
                        "relevance_score": rec.relevance_score,
                        "embedding": list(rec.embedding) if rec.embedding is not None else None,
                        "metadata": json.dumps(rec.metadata),
                        "version": rec.version,
                        "is_active": rec.is_active,
                    }
                    cur.execute(insert_sql, params)

                promoted_needing_embedding: list[tuple[str, str, str]] = []
                for tenant in sorted(affected_keys):
                    if tenant != current_tenant:
                        cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant,))
                        current_tenant = tenant
                    for page_key in sorted(affected_keys[tenant]):
                        promoted = self._recompute_page_key(cur, tenant, page_key)
                        if promoted is not None:
                            promoted_needing_embedding.append(promoted)

                self._embed_promoted_winners(
                    cur,
                    promoted_needing_embedding,
                    require_embeddings=require_promoted_embeddings,
                )
            conn.commit()
        return len(records)

    def _superseded_record_ids(self, records: Sequence[RetrievalIndexRecord]) -> set[str]:
        """Ids of records that are older captures than a row already indexed (or than another
        record of the same batch) for the same page. They are not embedded."""
        # Keep the last occurrence per (tenant, id) to mirror sequential upserts.
        latest_by_id: dict[tuple[str, str], RetrievalIndexRecord] = {}
        batch_ids_by_tenant: dict[str, list[str]] = {}
        for rec in records:
            tenant = rec.tenant_id or "default"
            latest_by_id[(tenant, rec.id)] = rec
            batch_ids_by_tenant.setdefault(tenant, []).append(rec.id)

        pages: dict[tuple[str, str], list[RetrievalIndexRecord]] = {}
        for (tenant, _), rec in latest_by_id.items():
            key = page_dedupe_key(rec) if rec.is_active else None
            if key:
                pages.setdefault((tenant, key), []).append(rec)
        if not pages:
            return set()

        def order(rec: RetrievalIndexRecord) -> tuple[bool, datetime, bool, datetime, str]:
            return capture_order_key(rec.event_time, rec.available_time, rec.id)

        losers: set[str] = set()
        newest_in_batch: dict[tuple[str, str], RetrievalIndexRecord] = {}
        for page, members in pages.items():
            newest_in_batch[page] = max(members, key=order)
            losers.update(r.id for r in members if r is not newest_in_batch[page])
        by_tenant: dict[str, list[str]] = {}
        for tenant, key in pages:
            by_tenant.setdefault(tenant, []).append(key)
        with self._get_connection() as conn:
            with conn.cursor() as cur:
                for tenant, keys in by_tenant.items():
                    cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant,))
                    # Exclude rows being overwritten in this batch so a re-keyed or updated row
                    # does not falsely shadow another member of the same batch.
                    cur.execute(
                        f"SELECT DISTINCT ON ({_PAGE_KEY_SQL}) {_PAGE_KEY_SQL} AS page_key, id, "
                        "event_time, available_time FROM search_retrieval_index "
                        f"WHERE tenant_id = %s AND is_active AND source_type IN {_PAGE_TYPES_SQL} "
                        f"AND {_PAGE_KEY_SQL} = ANY(%s) "
                        "AND NOT (id = ANY(%s)) "
                        f"ORDER BY {_PAGE_KEY_SQL}, {_NEWEST_FIRST_SQL}",
                        (tenant, keys, batch_ids_by_tenant[tenant]),
                    )
                    for row in cur.fetchall():
                        candidate = newest_in_batch[(tenant, row["page_key"])]
                        if capture_order_key(row["event_time"], row["available_time"], row["id"]) > order(candidate):
                            losers.add(candidate.id)
        return losers

    def retire_superseded_duplicates(
        self, tenant_id: str = "default", limit: int = DEFAULT_RETIRE_BATCH_SIZE
    ) -> dict[str, int]:
        """Retire at most ``limit`` non-kept index rows in one bounded transaction.

        Used by the index pipeline (Phase D) to drain two backlogs in bounded batches:
        (1) older captures of news/social/paper pages that still have several active rows, and
        (2) existing ``source_type = 'market'`` rows excluded from the research search index.
        Each retired row keeps its id and content, becomes inactive and loses its embedding;
        duplicate captures record the kept row in ``superseded_by`` while retired market rows
        leave ``superseded_by = NULL``. Returns ``{"retired": n, "remaining": m}``.
        """
        tenant = tenant_id or "default"
        limit = max(0, int(limit))
        with self._get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant,))
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (_page_lock_id(tenant),))
                cur.execute(_RETIRE_SQL, {"tenant_id": tenant, "limit": limit})
                dup_row = cur.fetchone() or {}
                dup_retired = int(dup_row.get("retired") or 0)
                dup_remaining = max(0, int(dup_row.get("total_duplicates") or 0) - dup_retired)
                market_limit = max(0, limit - dup_retired)
                cur.execute(_RETIRE_MARKET_SQL, {"tenant_id": tenant, "limit": market_limit})
                mkt_row = cur.fetchone() or {}
                mkt_retired = int(mkt_row.get("retired") or 0)
                mkt_remaining = max(0, int(mkt_row.get("total_market") or 0) - mkt_retired)
            conn.commit()
        return {
            "retired": dup_retired + mkt_retired,
            "remaining": dup_remaining + mkt_remaining,
        }

    def indexed_document_page_keys(
        self, tenant_id: str, document_ids: Sequence[str]
    ) -> dict[str, str | None]:
        """Return {id: page_key_or_none} for indexed rows so the pipeline detects key re-writes."""
        tenant = tenant_id or "default"
        ids = list(document_ids)
        if not ids:
            return {}
        with self._get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant,))
                cur.execute(
                    f"SELECT id, CASE WHEN source_type IN {_PAGE_TYPES_SQL} THEN {_PAGE_KEY_SQL} "
                    "ELSE NULL END AS page_key FROM search_retrieval_index "
                    "WHERE tenant_id = %s AND id = ANY(%s)",
                    (tenant, ids),
                )
                return {row["id"]: row["page_key"] for row in cur.fetchall()}

    def indexed_document_states(self, tenant_id: str, document_ids: Sequence[str]) -> dict[str, bool]:
        """Return {id: is_active} for ids already indexed (embedded) for tenant_id (RLS-scoped).

        Inactive rows (tombstones) are reported as False so callers can tell a deliberately
        inactive canonical record apart from a missing one.
        """
        tenant = tenant_id or "default"
        ids = list(document_ids)
        if not ids:
            return {}
        with self._get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant,))
                cur.execute(
                    f"SELECT id, ({_PROJECTED_ACTIVE_SQL}) AS is_active FROM search_retrieval_index "
                    "WHERE tenant_id = %s AND (NOT is_active OR embedding IS NOT NULL) AND id = ANY(%s)",
                    (tenant, ids),
                )
                return {row["id"]: bool(row["is_active"]) for row in cur.fetchall()}

    def indexed_document_eligibility_states(
        self, tenant_id: str, document_ids: Sequence[str]
    ) -> dict[str, tuple[bool, bool, tuple[str, ...], str]]:
        """Return {id: (is_active, effective_test_origin, entitlement_tags, license_scope)}
        for ids already indexed (embedded) for tenant_id (RLS-scoped).

        Lets IncrementalIndexPipeline detect upstream EvidenceItem / EvidenceBundle
        provenance or entitlement corrections in bounded batches without full rebuilds.
        """
        tenant = tenant_id or "default"
        ids = list(document_ids)
        if not ids:
            return {}
        params: dict[str, Any] = {
            "tenant_id": tenant,
            "ids": ids,
            **_test_origin_sql_params(),
        }
        sql = f"""
            SELECT id,
                   ({_PROJECTED_ACTIVE_SQL}) AS is_active,
                   ({_test_origin_sql_predicate()}) AS effective_test_origin,
                   CASE
                       WHEN (metadata ? 'entitlement_tags')
                        AND jsonb_typeof(metadata -> 'entitlement_tags') = 'array'
                       THEN ARRAY(
                           SELECT DISTINCT btrim(v)
                           FROM jsonb_array_elements_text(metadata -> 'entitlement_tags') AS v
                           WHERE btrim(v) <> ''
                           ORDER BY 1
                       )
                       ELSE ARRAY[]::text[]
                   END AS projected_entitlement_tags,
                   license_scope
            FROM search_retrieval_index
            WHERE tenant_id = %(tenant_id)s::text
              AND (NOT is_active OR embedding IS NOT NULL)
              AND id = ANY(%(ids)s::text[])
        """
        with self._get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant,))
                cur.execute(sql, params)
                out: dict[str, tuple[bool, bool, tuple[str, ...], str]] = {}
                for row in cur.fetchall():
                    raw_tags = row["projected_entitlement_tags"] or ()
                    tags = tuple(sorted({str(v).strip() for v in raw_tags if str(v).strip()}))
                    out[row["id"]] = (
                        bool(row["is_active"]),
                        bool(row["effective_test_origin"]),
                        tags,
                        str(row["license_scope"] or "internal"),
                    )
                return out

    def delete_document(
        self,
        document_id: str,
        tenant_id: str = "default",
        hard_delete: bool = False,
        hard: bool = False,
    ) -> bool:
        is_hard = hard or hard_delete
        effective_tenant = tenant_id or "default"
        with self._get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (effective_tenant,))
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (_page_lock_id(effective_tenant),))
                cur.execute(
                    f"SELECT {_PAGE_KEY_SQL} AS page_key FROM search_retrieval_index "
                    f"WHERE id = %s AND tenant_id = %s AND source_type IN {_PAGE_TYPES_SQL} "
                    f"AND {_PAGE_KEY_SQL} IS NOT NULL",
                    (document_id, effective_tenant),
                )
                existing = cur.fetchone()
                old_page_key = existing["page_key"] if existing else None
                if is_hard:
                    cur.execute(
                        "DELETE FROM search_retrieval_index WHERE id = %s AND tenant_id = %s",
                        (document_id, effective_tenant),
                    )
                else:
                    cur.execute(
                        "UPDATE search_retrieval_index "
                        "SET is_active = FALSE, superseded_by = NULL, updated_at = NOW() "
                        "WHERE id = %s AND tenant_id = %s",
                        (document_id, effective_tenant),
                    )
                affected = cur.rowcount
                if affected > 0 and old_page_key:
                    promoted = self._recompute_page_key(cur, effective_tenant, old_page_key)
                    if promoted is not None:
                        self._embed_promoted_winners(cur, [promoted], require_embeddings=False)
            conn.commit()
        return affected > 0

    def record_query(
        self,
        *,
        context: SearchAccessContext,
        request_id: str,
        query: str,
        retrieval_mode: str,
        hits: Sequence[RetrievalHitItem],
        latency_ms: float,
        caller_decision_type: str | None = None,
        source_event_id: str | None = None,
        request: SearchRequest | None = None,
    ) -> str:
        """Record one served query. Raises on failure so a query is never served unlogged."""
        tenant = getattr(context, "tenant_id", "default") or "default"
        persona = getattr(context, "persona_id", None)
        missing = []
        if not caller_decision_type:
            missing.append("caller_decision_type")
        if not source_event_id:
            missing.append("source_event_id")
        query_log_id = str(uuid.uuid4())
        signing_key = configured_signing_key()
        replay_context_json: str | None = None
        if (
            request is not None
            and signing_key is not None
            and request.retrieval_mode != "structured_alpha"
            and request.structured_alpha is None
        ):
            if request.request_id != request_id:
                raise ReplayContextError("access_context_mismatch", "request_id")
            receipt = build_replay_context(
                request,
                context,
                query_log_id=query_log_id,
                signing_key=signing_key,
                query_text=query,
            )
            replay_context_json = json.dumps(
                receipt,
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        with self._get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant,))
                cur.execute("SELECT set_config('pantheon.current_persona', %s, true)", (persona or "",))
                # Query text and caller attribution belong to the calling persona
                # regardless of what (if anything) was returned.
                private = bool(persona)
                cur.execute(
                    """INSERT INTO retrieval_query_log
                       (query_log_id, tenant_id, persona_id, workspace_id, persona_private, request_id, query_text,
                        caller_decision_type, source_event_id, attribution_missing_reason,
                        retrieval_mode, model_name, returned_ids, returned_source_event_ids, latency_ms,
                        replay_context)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb) RETURNING query_log_id""",
                    (
                        query_log_id,
                        tenant, persona, getattr(context, "workspace_id", None), private, request_id, query,
                        caller_decision_type, source_event_id,
                        ("missing:" + ",".join(missing)) if missing else None,
                        retrieval_mode, self.embedding_engine.model_name,
                        [h.id for h in hits],
                        [str(h.metadata.get("source_event_id") or h.evidence_item_id or h.id) for h in hits],
                        float(latency_ms),
                        replay_context_json,
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        return str(row["query_log_id"])

    def list_query_log(self, context: SearchAccessContext, limit: int = 1000) -> list[dict[str, Any]]:
        """Read the log under the caller's scope; other personas' private rows are invisible."""
        tenant = getattr(context, "tenant_id", "default") or "default"
        with self._get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant,))
                cur.execute("SELECT set_config('pantheon.current_persona', %s, true)",
                            (getattr(context, "persona_id", None) or "",))
                cur.execute("SELECT * FROM retrieval_query_log ORDER BY recorded_at DESC LIMIT %s", (limit,))
                return list(cur.fetchall())

    def record_label(self, *, tenant_id: str, query_log_id: str, source_event_id: str, labelled_by: str,
                     persona_id: str | None = None) -> None:
        """Label a logged query; a persona-private query can only be labelled in that persona's scope."""
        if not (query_log_id and source_event_id and labelled_by):
            raise ValueError("label needs query_log_id, source_event_id and labelled_by")
        with self._get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant_id,))
                cur.execute("SELECT set_config('pantheon.current_persona', %s, true)", (persona_id or "",))
                cur.execute(
                    "INSERT INTO retrieval_query_labels (query_log_id, tenant_id, source_event_id, labelled_by)"
                    " VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                    (query_log_id, tenant_id, source_event_id, labelled_by),
                )
            conn.commit()

    def search(
        self,
        query: str,
        context: SearchAccessContext | None = None,
        filters: SearchFilters | None = None,
        top_k: int = 10,
        mode: str = "hybrid",
        record_kind: str | None = None,
        *,
        access_context: SearchAccessContext | None = None,
        limit: int | None = None,
        exclude_ids: Sequence[str] | None = None,
        keyword_terms: Sequence[str] | None = None,
    ) -> list[RetrievalHitItem]:
        ctx = context or access_context
        if ctx is None:
            ctx = SearchAccessContext()
        actual_top_k = limit if limit is not None else top_k

        mode = mode.lower().strip()
        if mode not in {"keyword", "full_text", "semantic", "hybrid"}:
            raise SearchPolicyError(f"Unsupported retrieval mode '{mode}'")

        now = datetime.now(timezone.utc)
        effective_now = now
        if ctx.as_of:
            ctx_as_of = _parse_iso(ctx.as_of)
            if ctx_as_of:
                effective_now = min(effective_now, ctx_as_of)
        cutoff_dt = effective_now
        if filters and filters.available_time_lte:
            user_cutoff = _parse_iso(filters.available_time_lte)
            if user_cutoff:
                cutoff_dt = min(cutoff_dt, user_cutoff)

        lex_query = _format_lexical_query(query)
        effective_tenant = getattr(ctx, "tenant_id", "default") or "default"

        # Body filters can ONLY narrow server identity context grants (ceiling)
        effective_licenses = set(ctx.license_scopes)
        if filters and filters.license_scopes:
            effective_licenses = effective_licenses.intersection(set(filters.license_scopes))
        if not effective_licenses:
            return []

        effective_sensitivities = set(ctx.sensitivity_scopes)
        if filters and filters.sensitivity:
            effective_sensitivities = effective_sensitivities.intersection(set(filters.sensitivity))
        if not effective_sensitivities:
            return []

        effective_access = set(ctx.access_scopes)
        if filters and hasattr(filters, "access_scopes") and getattr(filters, "access_scopes"):
            effective_access = effective_access.intersection(set(getattr(filters, "access_scopes")))
        if not effective_access:
            return []

        effective_pools = set(ctx.capital_pool_scopes) if ctx.capital_pool_scopes else None
        if filters and filters.capital_pool_scope:
            if effective_pools is not None:
                effective_pools = effective_pools.intersection(set(filters.capital_pool_scope))
                if not effective_pools:
                    return []
            else:
                effective_pools = set(filters.capital_pool_scope)

        excluded = [str(item).strip() for item in (exclude_ids or ()) if str(item).strip()]
        params: dict[str, Any] = {
            "query": query,
            "lexical_query": lex_query,
            "tenant_id": effective_tenant,
            "environment": ctx.environment,
            "allowed_access_scopes": list(effective_access),
            "license_scopes": list(effective_licenses),
            "entitlements": list(ctx.entitlements),
            "persona_id": ctx.persona_id,
            "workspace_id": ctx.workspace_id,
            "role_refs": list(ctx.role_refs),
            "sensitivity": list(effective_sensitivities),
            "capital_pool_scope": list(effective_pools) if effective_pools is not None else None,
            "source_types": list(filters.source_types) if (filters and filters.source_types) else None,
            "asset_class": list(filters.asset_class) if (filters and filters.asset_class) else None,
            "strategy_id": filters.strategy_id if (filters and filters.strategy_id) else None,
            "event_time_gte": _parse_iso(filters.event_time_gte) if (filters and filters.event_time_gte) else None,
            "event_time_lte": _parse_iso(filters.event_time_lte) if (filters and filters.event_time_lte) else None,
            "available_time_cutoff": cutoff_dt,
            "record_kind": record_kind,
            "exclude_ids": excluded or None,
            "include_test_origin": bool(filters and filters.include_test_origin),
            **_test_origin_sql_params(),
            "top_k": actual_top_k,
        }

        where_clause = f"""
            is_active = TRUE
            AND tenant_id = %(tenant_id)s::text
            AND (%(record_kind)s::text IS NULL OR record_kind = %(record_kind)s::text)
            AND (%(exclude_ids)s::text[] IS NULL OR NOT (id = ANY(%(exclude_ids)s::text[])))
            AND (%(environment)s::text = ANY(environment_scope) OR environment_scope = '{{}}')
            AND ('public' = ANY(access_scope) OR access_scope && %(allowed_access_scopes)s::text[])
            AND (license_scope = ANY(%(license_scopes)s::text[]))
            AND (
                NOT (metadata ? 'entitlement_tags')
                OR jsonb_typeof(metadata -> 'entitlement_tags') <> 'array'
                OR jsonb_array_length(metadata -> 'entitlement_tags') = 0
                OR (
                    ARRAY(
                        SELECT btrim(v)
                        FROM jsonb_array_elements_text(metadata -> 'entitlement_tags') AS v
                        WHERE btrim(v) <> ''
                    ) <@ %(entitlements)s::text[]
                )
            )
            AND (persona_id IS NULL OR (%(persona_id)s::text IS NOT NULL AND persona_id = %(persona_id)s::text))
            AND (workspace_id IS NULL OR (%(workspace_id)s::text IS NOT NULL AND workspace_id = %(workspace_id)s::text))
            AND (cardinality(role_scope) = 0 OR role_scope && %(role_refs)s::text[])
            AND (sensitivity = ANY(%(sensitivity)s::text[]))
            AND (%(capital_pool_scope)s::text[] IS NULL OR capital_pool_scope && %(capital_pool_scope)s::text[])
            AND (%(source_types)s::text[] IS NULL OR source_type = ANY(%(source_types)s::text[]))
            AND (%(asset_class)s::text[] IS NULL OR asset_class && %(asset_class)s::text[])
            AND (%(strategy_id)s::text IS NULL OR strategy_id = %(strategy_id)s::text)
            AND (%(event_time_gte)s::timestamptz IS NULL OR event_time >= %(event_time_gte)s::timestamptz)
            AND (%(event_time_lte)s::timestamptz IS NULL OR event_time <= %(event_time_lte)s::timestamptz)
            AND (available_time IS NULL OR available_time <= %(available_time_cutoff)s::timestamptz)
            AND (
                %(include_test_origin)s::boolean = TRUE
                OR NOT ({_test_origin_sql_predicate()})
            )
        """

        tsquery_sql = "plainto_tsquery('simple', %(lexical_query)s)"
        # keyword_terms: the keyword leg matches rows containing ANY one term. Each term is segmented
        # exactly like the index text and becomes its own plainto_tsquery (terms are bound
        # parameters, never tsquery syntax), joined with the tsquery OR operator. Terms that segment
        # to nothing are dropped; with none left the leg keeps using the query. The vector leg always
        # embeds ``query``. Without keyword_terms the SQL above is unchanged.
        term_queries = [t for t in (_format_lexical_query(term) for term in (keyword_terms or ())) if t.strip()]
        if term_queries:
            for idx, term_query in enumerate(term_queries):
                params[f"keyword_term_{idx}"] = term_query
            tsquery_sql = "(" + " || ".join(
                f"plainto_tsquery('simple', %(keyword_term_{idx})s)" for idx in range(len(term_queries))
            ) + ")"

        if mode in ("keyword", "full_text"):
            sql = f"""
            WITH raw_lex AS (
                SELECT id, record_kind, title, search_text, content_ref, citation_label,
                       evidence_bundle_id, evidence_item_id, relevance_score, metadata,
                       updated_at, tsv,
                       ts_rank_cd(tsv, {tsquery_sql}) AS lex_score
                FROM search_retrieval_index
                WHERE {where_clause}
                  AND tsv @@ {tsquery_sql}
                ORDER BY lex_score DESC, updated_at DESC
                LIMIT %(top_k)s
            )
            SELECT *,
                   ROW_NUMBER() OVER (ORDER BY lex_score DESC, updated_at DESC) AS lex_rank
            FROM raw_lex;
            """
        elif mode == "semantic":
            if not self.embedding_engine.is_ready():
                raise SearchCapabilityUnavailableError(
                    "Local embedding engine is unavailable or model integrity check failed"
                )
            query_vec = self.embedding_engine.embed_query(query)
            params["query_vector"] = query_vec
            sql = f"""
            WITH raw_sem AS (
                SELECT id, record_kind, title, search_text, content_ref, citation_label,
                       evidence_bundle_id, evidence_item_id, relevance_score, metadata,
                       updated_at, embedding,
                       (1.0 - (embedding <=> %(query_vector)s::vector)) AS sem_score
                FROM search_retrieval_index
                WHERE {where_clause}
                  AND embedding IS NOT NULL
                ORDER BY (embedding <=> %(query_vector)s::vector) ASC
                LIMIT %(top_k)s
            )
            SELECT *,
                   ROW_NUMBER() OVER (ORDER BY sem_score DESC, updated_at DESC) AS sem_rank
            FROM raw_sem
            ORDER BY sem_score DESC, updated_at DESC;
            """
        else:
            if not self.embedding_engine.is_ready():
                raise SearchCapabilityUnavailableError(
                    "Local embedding engine is unavailable for hybrid retrieval"
                )
            query_vec = self.embedding_engine.embed_query(query)
            params["query_vector"] = query_vec
            params["rrf_k"] = 60
            params["lex_weight"] = 1.0
            params["sem_weight"] = 1.0
            params["candidate_limit"] = max(60, actual_top_k * 5)
            # A broad term can match thousands of large, toasted vectors. Rank a
            # recent, deterministic window of eligible matches, oversampling the
            # RRF leg so lexical relevance can still beat recency within it.
            params["lexical_window"] = min(1000, 4 * params["candidate_limit"])
            lexical_rows = f"""search_retrieval_index
                WHERE {where_clause}
                  AND tsv @@ {tsquery_sql}"""
            # Rare terms: read the looked-up ids one by one, newest first, until the window is full.
            # OFFSET 0 keeps each read a primary-key lookup instead of a join the planner may turn
            # into a scan of every row.
            rare_lexical_rows = f"""(
                    SELECT hit.id, hit.updated_at, hit.tsv
                    FROM unnest(%(lexical_match_ids)s::text[]) WITH ORDINALITY AS match(id, position)
                    CROSS JOIN LATERAL (
                        SELECT search_retrieval_index.id, updated_at, tsv
                        FROM {lexical_rows}
                          AND search_retrieval_index.id = match.id
                        OFFSET 0
                    ) hit
                    ORDER BY match.position
                    LIMIT %(lexical_window)s
                ) matched"""
            hybrid_sql = lambda source: f"""
            WITH lexical_candidates AS MATERIALIZED (
                SELECT id, updated_at, tsv
                FROM {source}
                ORDER BY updated_at DESC, id
                LIMIT %(lexical_window)s
            ),
            lexical_raw AS (
                SELECT id, updated_at, ts_rank_cd(tsv, {tsquery_sql}) AS lex_score
                FROM lexical_candidates
                ORDER BY lex_score DESC, updated_at DESC, id
                LIMIT %(candidate_limit)s
            ),
            lexical AS (
                SELECT id, lex_score, ROW_NUMBER() OVER (ORDER BY lex_score DESC, updated_at DESC, id) AS lex_rank
                FROM lexical_raw
            ),
            semantic_raw AS (
                SELECT id,
                       (1.0 - (embedding <=> %(query_vector)s::vector)) AS sem_score
                FROM search_retrieval_index
                WHERE {where_clause}
                  AND embedding IS NOT NULL
                ORDER BY (embedding <=> %(query_vector)s::vector) ASC
                LIMIT %(candidate_limit)s
            ),
            semantic AS (
                SELECT id, sem_score, ROW_NUMBER() OVER (ORDER BY sem_score DESC) AS sem_rank
                FROM semantic_raw
            ),
            fused AS MATERIALIZED (
                SELECT COALESCE(l.id, s.id) AS id,
                       l.lex_score,
                       s.sem_score,
                       l.lex_rank,
                       s.sem_rank,
                       (COALESCE(%(lex_weight)s / (%(rrf_k)s + l.lex_rank), 0.0) +
                        COALESCE(%(sem_weight)s / (%(rrf_k)s + s.sem_rank), 0.0)) AS raw_rrf
                FROM lexical l
                FULL OUTER JOIN semantic s ON l.id = s.id
            )
            SELECT p.id, p.record_kind, p.title, p.search_text, p.content_ref,
                   p.citation_label, p.evidence_bundle_id, p.evidence_item_id,
                   p.relevance_score, p.metadata, p.updated_at,
                   f.lex_score, f.sem_score, f.lex_rank, f.sem_rank, f.raw_rrf
            FROM fused f
            CROSS JOIN LATERAL (
                -- One primary-key lookup per fused id, never a scan of the whole table. Row-level
                -- security only lets a plain column be an index condition, so fused is MATERIALIZED:
                -- inlined, f.id would be its COALESCE expression.
                SELECT * FROM search_retrieval_index r
                WHERE r.id = f.id AND r.tenant_id = %(tenant_id)s::text
                OFFSET 0
            ) p
            ORDER BY f.raw_rrf DESC, p.updated_at DESC
            LIMIT %(top_k)s;
            """

        hits: list[RetrievalHitItem] = []
        with self._get_connection() as conn:
            with conn.cursor() as cur:
                # Query reads stop below the case-file client limit; index writes keep their own.
                cur.execute(f"SET LOCAL statement_timeout = {int(QUERY_READ_STATEMENT_TIMEOUT_MS)}")
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (effective_tenant,))
                if mode == "hybrid":
                    cur.execute(f"SELECT id FROM search_lexical_match_ids({tsquery_sql}) AS id", params)
                    match_ids = [row["id"] for row in cur.fetchall()]
                    if len(match_ids) > LEXICAL_RARE_MATCH_LIMIT:
                        sql = hybrid_sql(lexical_rows)
                    else:
                        params["lexical_match_ids"] = match_ids
                        sql = hybrid_sql(rare_lexical_rows)
                if mode in ("semantic", "hybrid"):
                    # Semantic candidates order by distance alone so idx_search_retrieval_embedding
                    # (HNSW) is used. Enable pgvector >= 0.8 transaction-local iterative index scans
                    # with ef_search >= candidate_limit so filtered queries still return up to the
                    # full candidate limit of eligible rows. Because the byte-identical eligibility
                    # WHERE clause includes multiple JSONB/SubPlan predicates whose combined default
                    # selectivity makes PostgreSQL underestimate row count below LIMIT, disable
                    # sort-based full-table alternatives for this transaction (and JIT so disabled-sort
                    # cost penalties on outer sorts do not trigger LLVM compilation).
                    semantic_limit = int(params.get("candidate_limit", params["top_k"]))
                    ef_search = min(1000, max(40, semantic_limit))
                    cur.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
                    cur.execute(f"SET LOCAL hnsw.ef_search = {ef_search}")
                    cur.execute("SET LOCAL enable_sort = off")
                    cur.execute("SET LOCAL jit = off")
                cur.execute(sql, params)
                rows = cur.fetchall()

        for row in rows:
            rec_id = row["id"]
            rec_kind = row["record_kind"]
            title = row["title"]
            text = row["search_text"]
            content_ref = row["content_ref"]
            citation = row["citation_label"]
            bundle_id = row["evidence_bundle_id"]
            item_id = row["evidence_item_id"]
            meta = row["metadata"] if isinstance(row["metadata"], dict) else json.loads(row["metadata"] or "{}")
            upd = row["updated_at"].isoformat() if hasattr(row["updated_at"], "isoformat") else str(row["updated_at"] or "")

            comp_scores: dict[str, Any] = {}
            if mode in ("keyword", "full_text"):
                lex_score = float(row.get("lex_score") or 0.0)
                norm_score = round(min(0.999, max(0.01, 0.5 + lex_score * 0.1)), 4)
                comp_scores = {"full_text_score": lex_score, "rank": row.get("lex_rank")}
                ranker_ver = "postgres-fts-v1"
            elif mode == "semantic":
                sem_score = float(row.get("sem_score") or 0.0)
                norm_score = round(max(0.0, min(1.0, (sem_score + 1.0) / 2.0)), 4)
                comp_scores = {"semantic_cosine_score": sem_score, "rank": row.get("sem_rank")}
                ranker_ver = "postgres-pgvector-v1"
            else:
                raw_rrf = float(row.get("raw_rrf") or 0.0)
                max_rrf = 2.0 / 61.0
                norm_score = round(min(0.999, max(0.01, raw_rrf / max_rrf)), 4)
                comp_scores = {
                    "rrf_score": round(raw_rrf, 6),
                    "lexical_score": float(row.get("lex_score") or 0.0),
                    "semantic_score": float(row.get("sem_score") or 0.0),
                    "lexical_rank": row.get("lex_rank"),
                    "semantic_rank": row.get("sem_rank"),
                }
                ranker_ver = "postgres-hybrid-rrf-v1"

            query_tokens = [tok for tok in re.findall(r"\w+", query.lower()) if tok]
            if term_queries:
                query_tokens = list(dict.fromkeys([*query_tokens, *(str(t).strip().lower() for t in keyword_terms or () if str(t).strip())]))
            combined_text = f"{title} {text}".lower()
            matched_terms = tuple(tok for tok in query_tokens if tok in combined_text)

            hits.append(
                RetrievalHitItem(
                    id=rec_id,
                    record_kind=rec_kind,
                    score=norm_score,
                    title=title,
                    search_text=text,
                    content_ref=content_ref,
                    citation_label=citation,
                    evidence_bundle_id=bundle_id,
                    evidence_item_id=item_id,
                    component_scores=comp_scores,
                    metadata=meta,
                    updated_at=upd,
                    ranker_version=ranker_ver,
                    matched_terms=matched_terms,
                )
            )

        return hits


def rebuild_index(dsn: str | None = None, evidence_path: Path | None = None, pipeline_path: Path | None = None) -> dict[str, Any]:
    """Rebuild the retrieval index from the canonical evidence store (python -m services.search.pg_retrieval rebuild).

    Applies the idempotent schema, purges retired memory rows across all tenants,
    then force-fully re-indexes every knowledge object. The index is disposable
    derived data; the query log and labels are untouched. Fails closed if the
    model, database, or all-tenant maintenance authority is unavailable.
    """
    from .index_pipeline import IncrementalIndexPipeline, JsonlIndexPipelineStore
    from .pg_store import build_search_evidence_repository

    backend = PostgresRetrievalBackend(dsn=dsn)
    health = backend.check_health()
    if health.get("status") != "ok":
        raise RuntimeError(f"retrieval backend unavailable: {health.get('reason')}")
    backend.setup_schema()
    memory_cleanup = backend.purge_legacy_memory()
    repository = build_search_evidence_repository(
        evidence_path or Path(os.getenv("SEARCH_EVIDENCE_STORE_PATH", "/data/source-ingest/source_evidence.jsonl")))
    store = JsonlIndexPipelineStore(
        pipeline_path or Path(os.getenv("SEARCH_PIPELINE_STORE_PATH", "/data/search/search-pipeline.jsonl")))
    result = IncrementalIndexPipeline(repository, store, retrieval_backend=backend).run(
        triggered_by="rebuild_index", force_full=True).to_dict()
    result["memory_cleanup"] = memory_cleanup
    return result


if __name__ == "__main__":
    import sys
    if sys.argv[1:] != ["rebuild"]:
        raise SystemExit("usage: python -m services.search.pg_retrieval rebuild")
    try:
        print(rebuild_index())
    except Exception as exc:
        print(f"rebuild failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
