"""Read-only replay of one labelled query batch through the five retrieval modes.

Every mode goes through SearchGateway with no snapshot store, so nothing is
written and the query-logging HTTP path is never called. The four served modes
are the existing KeywordRetriever path and PostgresRetrievalBackend's
full_text, semantic and hybrid paths. hybrid_rerank reorders a deeper hybrid
result with FullTextRetriever's Okapi BM25.

The query log stores tenant, persona, workspace and, when signed at serving time,
the request's ``replay_context`` receipt; otherwise an external mapping of
recorded contexts may be supplied. Nothing is defaulted or inferred, and a
query without a verified receipt is not replayed.
"""
from __future__ import annotations

from collections import Counter
import contextlib
from dataclasses import asdict, replace
import time
from typing import Any, Iterator, Mapping, Sequence

from services.knowledge.evidence.repository import _UNSCOPED
from services.search.evaluation.replay_context import (
    PUBLIC_CONTEXT_DETAILS,
    SIGNING_KEY_ENV as SIGNING_KEY_ENV,
    ReplayContextError as _Unreplayable,
    recorded_context as _recorded_context,
    row_query_log_id as _row_query_log_id,
    sign_context as sign_context,
    timestamp as _timestamp,
)
from services.search.filters import (
    QUERY_READ_STATEMENT_TIMEOUT_MS,
    SearchAccessContext,
    SearchRequest,
)
from services.search.gateway import SearchGateway
from services.search.index_adapter import KeywordIndexAdapter
from services.search.pg_retrieval import PostgresRetrievalBackend
from services.search.pg_store import (
    PostgresStreamingEvidenceRepository,
    _EVIDENCE_LOADERS,
    _scoped_record_id,
)
from services.search.retriever import FullTextRetriever
from services.search.zh_segmentation import lexical_text

_PG_STREAM_CONNECT = PostgresStreamingEvidenceRepository._connect
_PG_STREAM_QUERY = PostgresStreamingEvidenceRepository._query
_PG_STREAM_FETCH = PostgresStreamingEvidenceRepository.fetch_knowledge_object_page

KEYWORD_RANKER = "keyword-v1"
RERANK_RANKER = "hybrid-bm25-rerank-v1"
RERANK_DEPTH = 50
RERANK_BM25 = {"k1": 1.2, "b": 0.75}
METRIC_DEPTH = 10
# Largest authorized candidate set one query may have. A larger scope is refused, never sampled.
MAX_CANDIDATES = 2000

# comparison mode -> (gateway retrieval_mode, ranker_version every result must carry)
_SERVED_MODES = {
    "keyword_fallback": ("keyword", KEYWORD_RANKER),
    "lexical": ("full_text", "postgres-fts-v1"),
    "dense": ("semantic", "postgres-pgvector-v1"),
    "hybrid": ("hybrid", "postgres-hybrid-rrf-v1"),
}

PUBLIC_REPLAY_DETAILS = PUBLIC_CONTEXT_DETAILS | {
    "contexts must be a mapping", "duplicate query_log_id in batch", "batch identity",
    "outer query_log_id key", "outer key does not match query_log_id",
    "invalid append_id cursor", "object does not resolve to one original under the tenant",
    f"more than {MAX_CANDIDATES}", f"more than {MAX_CANDIDATES} index rows",
    "first-stage result absent from verified candidate scope", "keyword_terms_require_postgres_retrieval",
    "refill_time_budget_exceeded", "refill_excluded_id_cap_reached", "refill_round_limit_reached",
    *(f"expected {ranker}" for _, ranker in _SERVED_MODES.values()),
}


class ReplayReadOnlyBackend(PostgresRetrievalBackend):
    """PostgresRetrievalBackend whose sessions refuse writes."""

    def _get_connection(self, *, schema_admin: bool = False):
        conn = super()._get_connection(schema_admin=schema_admin)
        conn.commit()  # keeps the session SET ROLE
        conn.read_only = True
        return conn


def _scope_of(context: SearchAccessContext, request: SearchRequest) -> tuple[Any, ...]:
    """Everything that decides which documents a request may rank; as_of is bounded separately."""
    return (replace(context, as_of=None), request.purpose, request.require_citations,
            request.filters, request.keyword_terms)


class _BoundedEvidenceView:
    """Read-only repository view containing only one query's verified authorized objects."""

    def __init__(self, tenant_id: str, records: Mapping[str, tuple[Any, Any, Any]]) -> None:
        self._tenant_id = tenant_id
        self._knowledge_objects: dict[str, Any] = {}
        self._evidence_items: dict[tuple[str | None, str], Any] = {}
        self._bundles: dict[tuple[str | None, str], Any] = {}
        for object_id, (knowledge_object, evidence_item, bundle) in records.items():
            self._knowledge_objects[object_id] = knowledge_object
            if evidence_item is not None:
                self._evidence_items[(knowledge_object.tenant_id, evidence_item.evidence_item_id)] = evidence_item
            if bundle is not None:
                self._bundles[(knowledge_object.tenant_id, bundle.evidence_bundle_id)] = bundle

    def list_knowledge_objects(self, tenant_id: Any = _UNSCOPED) -> list[Any]:
        if tenant_id is _UNSCOPED or tenant_id == self._tenant_id:
            return list(self._knowledge_objects.values())
        return []

    def get_knowledge_object(self, knowledge_object_id: str, tenant_id: Any = _UNSCOPED) -> Any | None:
        if tenant_id is not _UNSCOPED and tenant_id != self._tenant_id:
            return None
        return self._knowledge_objects.get(knowledge_object_id)

    def get_evidence_item(self, evidence_item_id: str, tenant_id: Any = _UNSCOPED) -> Any | None:
        key_tenant = self._tenant_id if tenant_id is _UNSCOPED else tenant_id
        return self._evidence_items.get((key_tenant, evidence_item_id))

    def get_bundle(self, evidence_bundle_id: str, tenant_id: Any = _UNSCOPED) -> Any | None:
        key_tenant = self._tenant_id if tenant_id is _UNSCOPED else tenant_id
        return self._bundles.get((key_tenant, evidence_bundle_id))


def _scan_upper_bound(repository: Any) -> int | None:
    """Fixed append_id scan boundary for streaming repositories, or None if unavailable."""
    table = getattr(repository, "table", None)
    query_fn = getattr(repository, "_query", None)
    if not isinstance(table, str) or not table or not callable(query_fn):
        return None
    rows = query_fn(
        f"SELECT MAX(append_id) FROM {table} WHERE record_type = 'knowledge_object'",
        (),
    )
    if not rows:
        return None
    row = rows[0]
    if isinstance(row, tuple):
        value = row[0]
    elif isinstance(row, Mapping):
        value = next(iter(row.values()), None)
    else:
        value = row
    return 0 if value is None else int(value)


class _BorrowedConnection:
    """Context manager reusing one read-only psycopg connection across _query calls."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def __enter__(self) -> Any:
        return self._conn

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is not None:
            self._conn.rollback()
        else:
            self._conn.commit()


class _ReadOnlyStreamingSession(PostgresStreamingEvidenceRepository):
    """PostgresStreamingEvidenceRepository view sharing one read-only connection."""

    def __init__(self, repository: PostgresStreamingEvidenceRepository, conn: Any) -> None:
        self.dsn = repository.dsn
        self.table = repository.table
        self.path = repository.path
        self._load_lock = repository._load_lock
        self._watermark = repository._watermark
        self._loaded_seq = repository._loaded_seq
        self._last_ko_resync = repository._last_ko_resync
        self._summary_cache = repository._summary_cache
        self._conn = conn

    def _connect(self) -> _BorrowedConnection:
        return _BorrowedConnection(self._conn)


@contextlib.contextmanager
def _streaming_session(repository: Any) -> Iterator[Any]:
    """Reuse one read-only Postgres connection across replay queries when safe."""
    if not _can_batch_pg_point_reads(repository):
        yield repository
        return
    conn = repository._connect()
    try:
        conn.commit()
        conn.read_only = True
        yield _ReadOnlyStreamingSession(repository, conn)
    finally:
        conn.close()


def _can_batch_pg_point_reads(repository: Any) -> bool:
    """True only for an unmodified PostgresStreamingEvidenceRepository (or session wrapper)."""
    if isinstance(repository, _ReadOnlyStreamingSession):
        return True
    if type(repository) is not PostgresStreamingEvidenceRepository:
        return False
    instance_vars = vars(repository)
    if any(name in instance_vars for name in (
        "get_evidence_item", "get_bundle", "get_knowledge_object",
        "fetch_knowledge_object_page", "_query", "_connect",
    )):
        return False
    return (
        PostgresStreamingEvidenceRepository._connect is _PG_STREAM_CONNECT
        and PostgresStreamingEvidenceRepository._query is _PG_STREAM_QUERY
        and PostgresStreamingEvidenceRepository.fetch_knowledge_object_page is _PG_STREAM_FETCH
    )


def _batch_read_scoped(
    repository: PostgresStreamingEvidenceRepository,
    record_type: str,
    keys: Sequence[tuple[str | None, str]],
) -> dict[tuple[str | None, str], Any]:
    """Batch-read one page of scoped records matching PostgresStreamingEvidenceRepository._read_one."""
    scoped_to_key: dict[str, tuple[str | None, str]] = {}
    for tenant_id, object_id in keys:
        if object_id:
            scoped_to_key[_scoped_record_id(tenant_id, object_id)] = (tenant_id, object_id)
    if not scoped_to_key:
        return {}
    rows = repository._query(
        f"SELECT record_id, payload FROM {repository.table} WHERE record_type = %s AND record_id = ANY(%s)",
        (record_type, list(scoped_to_key)),
        statement_timeout_ms=QUERY_READ_STATEMENT_TIMEOUT_MS,
    )
    loader = _EVIDENCE_LOADERS[record_type]
    found: dict[tuple[str | None, str], Any] = {}
    for row in rows:
        record_id = row[0] if isinstance(row, tuple) else row.get("record_id")
        payload = repository._payload_of(row)
        key = scoped_to_key.get(str(record_id))
        if key is None or not isinstance(payload, dict):
            continue
        obj = loader(payload)
        if getattr(obj, "tenant_id", None) == key[0]:
            found[key] = obj
    return found


def _iter_candidate_pages(repository: Any, tenant_id: str) -> Iterator[list[Any]]:
    """Yield pages of tenant/legacy knowledge objects using bounded cursor pagination when supported."""
    fetch_page = getattr(repository, "fetch_knowledge_object_page", None)
    if not callable(fetch_page):
        yield [
            *repository.list_knowledge_objects(tenant_id=tenant_id),
            *repository.list_knowledge_objects(tenant_id=None),
        ]
        return

    upper_bound = _scan_upper_bound(repository)
    if upper_bound == 0:
        return

    cursor = 0
    while True:
        page = fetch_page(cursor, max_append_id=upper_bound) if upper_bound is not None else fetch_page(cursor)
        if not page:
            return
        candidates: list[Any] = []
        for append_id, knowledge_object in page:
            if isinstance(append_id, bool) or not isinstance(append_id, int):
                raise _Unreplayable("candidate_scope_unavailable", "invalid append_id cursor")
            if append_id <= cursor:
                raise _Unreplayable(
                    "candidate_scope_unavailable",
                    f"non-increasing append_id cursor: {append_id} <= {cursor}",
                )
            if upper_bound is not None and append_id > upper_bound:
                raise _Unreplayable(
                    "candidate_scope_unavailable",
                    f"append_id {append_id} exceeded scan boundary {upper_bound}",
                )
            cursor = append_id
            if knowledge_object.tenant_id in (tenant_id, None):
                candidates.append(knowledge_object)
        if candidates:
            yield candidates
        if upper_bound is not None and cursor >= upper_bound:
            return


def _authorized_scope(
    repository: Any,
    backend: Any,
    context: SearchAccessContext,
    request: SearchRequest,
) -> tuple[dict[str, str], _BoundedEvidenceView]:
    """({knowledge object id: source event id}, bounded keyword view) of authorized candidates in the index.

    The keyword path reads the bounded view and the other modes read the index. They
    compare the same documents only if every authorized object is also an eligible index row.
    """
    authorized: dict[str, tuple[Any, Any, Any]] = {}
    batch_pg = _can_batch_pg_point_reads(repository)
    for page in _iter_candidate_pages(repository, context.tenant_id):
        if batch_pg:
            items_by_key = _batch_read_scoped(
                repository, "evidence_item",
                [(ko.tenant_id, ko.evidence_item_id) for ko in page if ko.evidence_item_id],
            )
            bundles_by_key = _batch_read_scoped(
                repository, "evidence_bundle",
                [(ko.tenant_id, ko.evidence_bundle_id) for ko in page if ko.evidence_bundle_id],
            )
        else:
            items_by_key = {}
            bundles_by_key = {}

        permitted_in_page: list[tuple[Any, Any, Any]] = []
        for knowledge_object in page:
            if batch_pg:
                evidence_item = items_by_key.get((knowledge_object.tenant_id, knowledge_object.evidence_item_id))
                bundle = bundles_by_key.get((knowledge_object.tenant_id, knowledge_object.evidence_bundle_id))
            else:
                evidence_item = repository.get_evidence_item(
                    knowledge_object.evidence_item_id, tenant_id=knowledge_object.tenant_id)
                bundle = repository.get_bundle(
                    knowledge_object.evidence_bundle_id, tenant_id=knowledge_object.tenant_id)
            allowed, _ = context.permits(
                knowledge_object,
                evidence_item=evidence_item,
                bundle=bundle,
                filters=request.filters, require_citations=request.require_citations,
                purpose=request.purpose,
            )
            if allowed:
                permitted_in_page.append((knowledge_object, evidence_item, bundle))

        if batch_pg and permitted_in_page:
            resolved_by_key = _batch_read_scoped(
                repository, "knowledge_object",
                [(context.tenant_id, ko.knowledge_object_id) for ko, _, _ in permitted_in_page],
            )
        else:
            resolved_by_key = {}

        for knowledge_object, evidence_item, bundle in permitted_in_page:
            object_id = knowledge_object.knowledge_object_id
            # Every mode serves a candidate through the gateway's tenant key. The candidate must
            # resolve to this very document under it; a legacy (tenant-less) twin, an id collision
            # or an unresolvable object cannot be proven the same original, so refuse to compare.
            resolved = (
                resolved_by_key.get((context.tenant_id, object_id))
                if batch_pg
                else repository.get_knowledge_object(object_id, tenant_id=context.tenant_id)
            )
            if (object_id in authorized or resolved is None
                    or resolved.tenant_id != knowledge_object.tenant_id
                    or resolved.evidence_item_id != knowledge_object.evidence_item_id
                    or resolved.evidence_bundle_id != knowledge_object.evidence_bundle_id):
                raise _Unreplayable(
                    "candidate_scope_mismatch",
                    "object does not resolve to one original under the tenant")
            authorized[object_id] = (knowledge_object, evidence_item, bundle)
            if len(authorized) > MAX_CANDIDATES:
                raise _Unreplayable("candidate_scope_exceeds_bound", f"more than {MAX_CANDIDATES}")
    if not authorized:
        raise _Unreplayable("candidate_scope_empty")
    # The backend's own eligibility SQL, asked for every eligible row.
    indexed = backend.search(
        query=request.query, context=context, filters=request.filters, mode="semantic",
        top_k=MAX_CANDIDATES + 1, record_kind="knowledge_object",
    )
    if len(indexed) > MAX_CANDIDATES:
        raise _Unreplayable("candidate_scope_exceeds_bound", f"more than {MAX_CANDIDATES} index rows")
    by_id = {hit.id: hit for hit in indexed if hit.id in authorized}
    absent = set(authorized) - set(by_id)
    if absent:
        raise _Unreplayable("candidate_scope_mismatch", f"{len(absent)} authorized objects not eligible in the index")
    from services.search.index_pipeline import _knowledge_object_to_retrieval_record

    bounded_view = _BoundedEvidenceView(context.tenant_id, authorized)
    source_events: dict[str, str] = {}
    differing = 0
    for object_id, (knowledge_object, _, _) in authorized.items():
        hit = by_id[object_id]
        # The index must hold exactly what the indexing projection yields from the authorized
        # document: same evidence item and bundle (no backfill), title and searchable text.
        projected = _knowledge_object_to_retrieval_record(knowledge_object, bounded_view)
        source = str(knowledge_object.metadata.get("source_event_id") or knowledge_object.evidence_item_id)
        indexed_source = str(hit.metadata.get("source_event_id") or hit.evidence_item_id or hit.id)
        if (hit.evidence_item_id != projected.evidence_item_id
                or hit.evidence_bundle_id != projected.evidence_bundle_id
                or hit.title != projected.title or hit.search_text != projected.search_text
                or indexed_source != source):
            differing += 1
        source_events[object_id] = source
    if differing:
        raise _Unreplayable("candidate_scope_mismatch", f"{differing} indexed documents differ from the evidence repository")
    return source_events, bounded_view


def _bm25_rerank(repository: Any, query: str, tenant_id: str, first_stage: Sequence[Any]) -> list[str]:
    """Order first-stage result ids by Okapi BM25 over segmented text; ties and non-matches keep their order."""
    ids = [result.result_id for result in first_stage]
    knowledge_objects = [repository.get_knowledge_object(i, tenant_id=tenant_id) for i in ids]
    if any(ko is None for ko in knowledge_objects):
        raise _Unreplayable("candidate_scope_mismatch", "first-stage result absent from verified candidate scope")
    documents = [
        replace(document, search_text=lexical_text(document.search_text))
        for document in KeywordIndexAdapter(repository).documents_for(knowledge_objects)
    ]
    matches = FullTextRetriever(**RERANK_BM25).retrieve(
        lexical_text(query), documents, top_k=len(documents) or 1)
    bm25 = {m.knowledge_object.knowledge_object_id: m.component_scores["bm25_raw"] for m in matches}
    return sorted(ids, key=lambda i: -bm25.get(i, 0.0))  # stable


def _rank(
    mode: str,
    repository: Any,
    backend: Any,
    context: SearchAccessContext,
    request: SearchRequest,
    *,
    keyword_repository: Any | None = None,
) -> tuple[list[str], float]:
    """(ranked knowledge object ids, latency in ms) of one mode for one query."""
    engine = backend.embedding_engine
    # Each embedding mode pays for its own query embedding, not a cached one.
    cache = getattr(engine, "_query_cache", None)
    if isinstance(cache, dict):
        cache.clear()
    rerank = mode == "hybrid_rerank"
    gateway_mode, expected_ranker = _SERVED_MODES["hybrid" if rerank else mode]
    served_by_backend = None if mode == "keyword_fallback" else backend
    bounded_repo = keyword_repository if keyword_repository is not None else repository
    gateway_repo = bounded_repo if mode == "keyword_fallback" else repository
    gateway = SearchGateway(gateway_repo, retrieval_backend=served_by_backend)
    if mode == "keyword_fallback" and request.keyword_terms:
        # Only the PostgreSQL keyword leg implements any-term matching; dropping the terms would
        # rank a different request.
        raise _Unreplayable("mode_unavailable", "keyword_terms_require_postgres_retrieval")
    request = replace(request, retrieval_mode=gateway_mode, top_k=RERANK_DEPTH if rerank else METRIC_DEPTH)
    started = time.perf_counter()
    response = gateway.search(request, context)
    if response.results_incomplete:
        raise _Unreplayable("ranking_incomplete", response.incomplete_reason or "")
    rankers = {result.ranker_version for result in response.results}
    if rankers - {expected_ranker}:
        raise _Unreplayable("unexpected_ranker", f"expected {expected_ranker}")
    if rerank:
        ids = _bm25_rerank(bounded_repo, request.query, context.tenant_id, response.results)[:METRIC_DEPTH]
    else:
        ids = [result.result_id for result in response.results]
    return ids, (time.perf_counter() - started) * 1000.0


def _refusal(exc: _Unreplayable, rows: Sequence[Mapping[str, Any]], mode: str | None = None) -> dict[str, Any]:
    return {
        "reason": exc.reason, **({"mode": mode} if mode else {}), "detail": exc.detail,
        "query_log_ids": [str(r.get("query_log_id") or "") for r in rows],
    }


def prepare(
    batch: Mapping[tuple[str, ...], Sequence[Mapping[str, Any]]],
    contexts: Mapping[str, Any] | None = None,
    signing_key: bytes | None = None,
) -> tuple[dict[tuple[str, ...], tuple[str, SearchAccessContext, SearchRequest]], list[dict[str, Any]]]:
    """Validate every recorded context without opening any document; refusals when any is unusable."""
    if contexts is not None and not isinstance(contexts, Mapping):
        all_ids = sorted({str(r.get("query_log_id") or "") for rows in batch.values() for r in rows})
        return {}, [{"reason": "access_context_invalid", "detail": "contexts must be a mapping", "query_log_ids": all_ids}]

    refusals: list[dict[str, Any]] = []
    log_id_counts: Counter[str] = Counter()
    for rows in batch.values():
        for row in rows:
            try:
                log_id_counts[_row_query_log_id(row)] += 1
            except _Unreplayable:
                pass
    dup_batch_ids = sorted(lid for lid, count in log_id_counts.items() if count > 1)
    if dup_batch_ids:
        refusals.append({
            "reason": "access_context_duplicate",
            "detail": "duplicate query_log_id in batch",
            "query_log_ids": dup_batch_ids,
        })
        return {}, refusals

    prepared: dict[tuple[str, ...], tuple[str, SearchAccessContext, SearchRequest]] = {}
    checked_outer_keys: set[str] = set()
    for identity, rows in batch.items():
        try:
            if not rows:
                raise _Unreplayable("access_context_unavailable")
            recorded = []
            for row in rows:
                log_id = _row_query_log_id(row)
                checked_outer_keys.add(log_id)
                entry = contexts.get(log_id) if contexts is not None else row.get("replay_context")
                context, request = _recorded_context(
                    row, entry, signing_key, top_k=METRIC_DEPTH, expected_query_log_id=log_id,
                )
                if identity != (context.tenant_id, context.persona_id, context.workspace_id, row["query_text"]):
                    raise _Unreplayable("access_context_mismatch", "batch identity")
                recorded.append((log_id, context, request))
            if any(_scope_of(*other[1:]) != _scope_of(*recorded[0][1:]) for other in recorded[1:]):
                raise _Unreplayable("access_context_conflict")
        except _Unreplayable as exc:
            refusals.append(_refusal(exc, rows))
            continue
        # The row whose context is used is the one reported.
        prepared[identity] = min(recorded, key=lambda item: _timestamp(item[1].as_of))

    if contexts is not None:
        for outer_key, entry in contexts.items():
            if outer_key in checked_outer_keys:
                continue
            if not isinstance(outer_key, str) or not outer_key.strip() or outer_key != outer_key.strip():
                refusals.append({
                    "reason": "access_context_invalid",
                    "detail": "outer query_log_id key",
                    "query_log_ids": [str(outer_key)],
                })
                continue
            if not isinstance(entry, Mapping):
                refusals.append({
                    "reason": "access_context_invalid",
                    "detail": "entry must be a mapping",
                    "query_log_ids": [outer_key],
                })
                continue
            inner_id = entry.get("query_log_id")
            if not isinstance(inner_id, str) or not inner_id.strip() or inner_id != inner_id.strip():
                refusals.append({
                    "reason": "access_context_invalid",
                    "detail": "query_log_id",
                    "query_log_ids": [outer_key],
                })
                continue
            if inner_id != outer_key:
                refusals.append({
                    "reason": "access_context_mismatch",
                    "detail": "outer key does not match query_log_id",
                    "query_log_ids": sorted({outer_key, inner_id}),
                })
    return ({}, refusals) if refusals else (prepared, refusals)


def replay(
    batch: Mapping[tuple[str, ...], Sequence[Mapping[str, Any]]],
    contexts: Mapping[str, Any] | None = None,
    *,
    backend: Any,
    repository: Any,
    modes: Sequence[str],
    signing_key: bytes | None = None,
) -> tuple[dict[tuple[str, ...], list[dict[str, Any]]], list[dict[str, Any]]]:
    """Rank every query of ``batch`` with every mode.

    ``batch`` maps a query identity to its logged rows; ``contexts`` (when provided) maps
    query_log_id to the recorded request context, otherwise each row's persisted
    ``replay_context`` receipt is used. Returns (rows by identity, refusals). All contexts are
    checked before anything is read, so a batch with an unusable context reads no document.
    """
    prepared, refusals = prepare(batch, contexts, signing_key)
    if refusals:
        return {}, refusals
    return _replay_prepared(batch, prepared, backend=backend, repository=repository, modes=modes)


def _replay_prepared(
    batch: Mapping[tuple[str, ...], Sequence[Mapping[str, Any]]],
    prepared: Mapping[tuple[str, ...], tuple[str, SearchAccessContext, SearchRequest]],
    *,
    backend: Any,
    repository: Any,
    modes: Sequence[str],
) -> tuple[dict[tuple[str, ...], list[dict[str, Any]]], list[dict[str, Any]]]:
    refusals: list[dict[str, Any]] = []

    def _refuse(exc: _Unreplayable, rows: Sequence[Mapping[str, Any]], mode: str | None = None) -> None:
        refusals.append(_refusal(exc, rows, mode))

    ranked: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    with _streaming_session(repository) as active_repository:
        for identity, (used_id, context, request) in prepared.items():
            rows = batch[identity]
            try:
                source_events, keyword_repository = _authorized_scope(
                    active_repository, backend, context, request)
            except _Unreplayable as exc:
                _refuse(exc, rows)
                continue
            except Exception:  # noqa: BLE001 - never report backend exception text
                _refuse(_Unreplayable("candidate_scope_unavailable"), rows)
                continue
            for mode in modes:
                try:
                    ids, latency_ms = _rank(
                        mode, active_repository, backend, context, request,
                        keyword_repository=keyword_repository,
                    )
                    returned = [source_events[i] for i in ids]
                except _Unreplayable as exc:
                    _refuse(exc, rows, mode)
                    continue
                except Exception:  # noqa: BLE001
                    _refuse(_Unreplayable("mode_unavailable"), rows, mode)
                    continue
                embedding = mode in ("dense", "hybrid", "hybrid_rerank")
                ranked.setdefault(identity, []).append({
                    "query_log_id": used_id,
                    "tenant_id": identity[0], "persona_id": identity[1], "workspace_id": identity[2],
                    "query_text": identity[3], "mode": mode, "retrieval_mode": _SERVED_MODES[
                        "hybrid" if mode == "hybrid_rerank" else mode][0],
                    "ranker_version": RERANK_RANKER if mode == "hybrid_rerank" else _SERVED_MODES[mode][1],
                    "model_name": backend.embedding_engine.model_name if embedding else "",
                    "model_revision": (getattr(backend.embedding_engine, "manifest", None) or {}).get("revision")
                    if embedding else None,
                    # Several objects may carry one source; it counts at its best rank.
                    "returned_source_event_ids": list(dict.fromkeys(returned)),
                    "candidate_count": len(source_events),
                    "latency_ms": latency_ms,
                    "as_of": context.as_of,
                    "filters": asdict(request.filters),
                })
    return ranked, refusals
