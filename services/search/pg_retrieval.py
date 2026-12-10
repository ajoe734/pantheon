"""Postgres-backed retrieval engine combining native FTS and pgvector via native SQL RRF."""

from __future__ import annotations

import json
import os
import re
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
)
from services.search.local_embeddings import LocalEmbeddingEngine
from services.search.zh_segmentation import lexical_text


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

    def setup_schema(self, schema_file: str | None = None) -> None:
        sql_path = schema_file or str(Path(__file__).parent / "sql" / "retrieval_index.sql")
        if not os.path.exists(sql_path):
            return
        with open(sql_path, "r", encoding="utf-8") as f:
            sql = f.read()
        with self._get_connection(schema_admin=True) as conn:
            with conn.cursor() as cur:
                cur.execute(sql)
                cur.execute("""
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
                """)
                cur.execute("ALTER TABLE search_retrieval_index FORCE ROW LEVEL SECURITY;")
            conn.commit()

    def index_documents(self, records: Sequence[RetrievalIndexRecord]) -> int:
        if not records:
            return 0
        texts_to_embed = [r.search_text for r in records if r.embedding is None]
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
            if rec.embedding is None:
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

        return self.upsert_documents(final_records)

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
            updated_at = NOW();
        """

        with self._get_connection() as conn:
            with conn.cursor() as cur:
                current_tenant = None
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
            conn.commit()
        return len(records)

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
                    "SELECT id, is_active FROM search_retrieval_index "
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
                   is_active,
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
                if is_hard:
                    cur.execute(
                        "DELETE FROM search_retrieval_index WHERE id = %s AND tenant_id = %s",
                        (document_id, effective_tenant),
                    )
                else:
                    cur.execute(
                        "UPDATE search_retrieval_index SET is_active = FALSE, updated_at = NOW() WHERE id = %s AND tenant_id = %s",
                        (document_id, effective_tenant),
                    )
                affected = cur.rowcount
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
    ) -> str:
        """Record one served query. Raises on failure so a query is never served unlogged."""
        tenant = getattr(context, "tenant_id", "default") or "default"
        persona = getattr(context, "persona_id", None)
        missing = []
        if not caller_decision_type:
            missing.append("caller_decision_type")
        if not source_event_id:
            missing.append("source_event_id")
        with self._get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (tenant,))
                cur.execute("SELECT set_config('pantheon.current_persona', %s, true)", (persona or "",))
                # Query text and caller attribution belong to the calling persona
                # regardless of what (if anything) was returned.
                private = bool(persona)
                cur.execute(
                    """INSERT INTO retrieval_query_log
                       (tenant_id, persona_id, workspace_id, persona_private, request_id, query_text,
                        caller_decision_type, source_event_id, attribution_missing_reason,
                        retrieval_mode, model_name, returned_ids, returned_source_event_ids, latency_ms)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING query_log_id""",
                    (
                        tenant, persona, getattr(context, "workspace_id", None), private, request_id, query,
                        caller_decision_type, source_event_id,
                        ("missing:" + ",".join(missing)) if missing else None,
                        retrieval_mode, self.embedding_engine.model_name,
                        [h.id for h in hits],
                        [str(h.metadata.get("source_event_id") or h.evidence_item_id or h.id) for h in hits],
                        float(latency_ms),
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
            sql = f"""
            WITH lexical_raw AS (
                SELECT id,
                       ts_rank_cd(tsv, {tsquery_sql}) AS lex_score
                FROM search_retrieval_index
                WHERE {where_clause}
                  AND tsv @@ {tsquery_sql}
                ORDER BY lex_score DESC, updated_at DESC
                LIMIT %(candidate_limit)s
            ),
            lexical AS (
                SELECT id, lex_score, ROW_NUMBER() OVER (ORDER BY lex_score DESC) AS lex_rank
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
            fused AS (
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
            JOIN search_retrieval_index p ON f.id = p.id AND p.tenant_id = %(tenant_id)s::text
            ORDER BY f.raw_rrf DESC, p.updated_at DESC
            LIMIT %(top_k)s;
            """

        hits: list[RetrievalHitItem] = []
        with self._get_connection() as conn:
            with conn.cursor() as cur:
                # Query reads stop below the case-file client limit; index writes keep their own.
                cur.execute(f"SET LOCAL statement_timeout = {int(QUERY_READ_STATEMENT_TIMEOUT_MS)}")
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (effective_tenant,))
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
