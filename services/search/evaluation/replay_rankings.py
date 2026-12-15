"""Read-only replay of one labelled query batch through the five retrieval modes.

Every mode goes through SearchGateway with no snapshot store, so nothing is
written and the query-logging HTTP path is never called. The four served modes
are the existing KeywordRetriever path and PostgresRetrievalBackend's
full_text, semantic and hybrid paths. hybrid_rerank reorders a deeper hybrid
result with FullTextRetriever's Okapi BM25.

The query log keeps tenant, persona and workspace but not the rest of a
request's access context or filters. Replay therefore needs the recorded
context of each request, stated field by field; nothing is defaulted or
inferred, and a query without it is not replayed.
"""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime
import hashlib
import hmac
import json
import time
from typing import Any, Mapping, Sequence

from services.search.filters import SearchAccessContext, SearchFilters, SearchRequest
from services.search.gateway import SearchGateway
from services.search.index_adapter import KeywordIndexAdapter
from services.search.pg_retrieval import PostgresRetrievalBackend
from services.search.retriever import FullTextRetriever
from services.search.zh_segmentation import lexical_text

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

_LIST_FIELDS = (
    "role_refs", "access_scopes", "license_scopes", "sensitivity_scopes",
    "capital_pool_scopes", "entitlements",
)
# An empty list would be replaced by SearchAccessContext's own default, so it is refused.
_NON_EMPTY_FIELDS = ("role_refs", "access_scopes", "license_scopes", "sensitivity_scopes")
_CONTEXT_FIELDS = frozenset({
    "request_id", "tenant_id", "persona_id", "workspace_id", "environment", "purpose",
    "require_citations", "as_of", "filters", "keyword_terms", "signature", *_LIST_FIELDS,
})
SIGNING_KEY_ENV = "PANTHEON_REPLAY_CONTEXT_KEY"
_TIME_FILTERS = ("event_time_gte", "event_time_lte", "available_time_lte")


def sign_context(key: bytes, query_text: str, entry: Mapping[str, Any]) -> str:
    """HMAC-SHA256 over the query text and every other context field.

    The signer is whoever held the request at serving time; replay cannot recreate a context
    value it was not given, so a value that is edited, moved to another query or unsigned is refused.
    """
    body = {k: v for k, v in entry.items() if k != "signature"}
    raw = json.dumps([query_text, body], sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hmac.new(key, raw.encode("utf-8"), hashlib.sha256).hexdigest()


class ReplayReadOnlyBackend(PostgresRetrievalBackend):
    """PostgresRetrievalBackend whose sessions refuse writes."""

    def _get_connection(self, *, schema_admin: bool = False):
        conn = super()._get_connection(schema_admin=schema_admin)
        conn.commit()  # keeps the session SET ROLE
        conn.read_only = True
        return conn


class _Unreplayable(Exception):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _timestamp(value: Any) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp without a timezone")
    return parsed


def _recorded_context(
    row: Mapping[str, Any], entry: Any, signing_key: bytes | None = None,
) -> tuple[SearchAccessContext, SearchRequest]:
    """The access context and request of one logged row, or a refusal."""
    if not isinstance(entry, Mapping):
        raise _Unreplayable("access_context_unavailable")
    if set(entry) != _CONTEXT_FIELDS:
        raise _Unreplayable("access_context_invalid", "fields: " + ",".join(sorted(set(entry) ^ _CONTEXT_FIELDS)))
    for key in ("request_id", "tenant_id", "persona_id", "workspace_id"):
        if str(entry[key] or "") != str(row.get(key) or ""):
            raise _Unreplayable("access_context_mismatch", key)
    for key in (*_LIST_FIELDS, "keyword_terms"):
        value = entry[key]
        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
            raise _Unreplayable("access_context_invalid", key)
        if key in _NON_EMPTY_FIELDS and not value:
            raise _Unreplayable("access_context_invalid", key)
    for key in ("environment", "purpose"):
        if not isinstance(entry[key], str) or not entry[key].strip():
            raise _Unreplayable("access_context_invalid", key)
    if not isinstance(entry["require_citations"], bool) or not isinstance(entry["filters"], Mapping):
        raise _Unreplayable("access_context_invalid", "require_citations/filters")
    unknown = set(entry["filters"]) - set(SearchFilters().to_dict())
    if unknown:  # a filter that would be silently ignored widens the candidate set
        raise _Unreplayable("access_context_invalid", "filters: " + ",".join(sorted(unknown)))
    for key in _TIME_FILTERS:  # an unparsable bound would be ignored and widen the candidate set
        if entry["filters"].get(key) is not None:
            try:
                _timestamp(entry["filters"][key])
            except (TypeError, ValueError):
                raise _Unreplayable("access_context_invalid", f"filters.{key}") from None
    if not signing_key:
        raise _Unreplayable("access_context_untraceable", "no signing key configured")
    signature = entry["signature"]
    if not isinstance(signature, str) or not hmac.compare_digest(
            signature, sign_context(signing_key, str(row.get("query_text") or ""), entry)):
        raise _Unreplayable("access_context_untraceable", "signature does not match the request")
    try:
        # Time boundary: nothing that became available after the request was served.
        as_of = _timestamp(row.get("recorded_at"))
        if entry["as_of"] is not None:
            as_of = min(as_of, _timestamp(entry["as_of"]))
        filters = SearchFilters.from_dict(entry["filters"])
    except (TypeError, ValueError) as exc:
        raise _Unreplayable("access_context_invalid", str(exc)) from None
    context = SearchAccessContext(
        persona_id=row.get("persona_id"), workspace_id=row.get("workspace_id"),
        tenant_id=str(row.get("tenant_id")), environment=entry["environment"], as_of=as_of,
        **{key: tuple(entry[key]) for key in _LIST_FIELDS},
    )
    request = SearchRequest(
        query=str(row.get("query_text") or ""), request_id=str(row.get("request_id")),
        persona_id=context.persona_id, workspace_id=context.workspace_id, role_refs=context.role_refs,
        environment=context.environment, purpose=entry["purpose"], filters=filters,
        require_citations=entry["require_citations"], keyword_terms=tuple(entry["keyword_terms"]),
        top_k=METRIC_DEPTH,
    )
    return context, request


def _scope_of(context: SearchAccessContext, request: SearchRequest) -> tuple[Any, ...]:
    """Everything that decides which documents a request may rank; as_of is bounded separately."""
    return (replace(context, as_of=None), request.purpose, request.require_citations,
            request.filters, request.keyword_terms)


def _authorized_scope(
    repository: Any,
    backend: Any,
    context: SearchAccessContext,
    request: SearchRequest,
) -> dict[str, str]:
    """{knowledge object id: source event id} of every authorized candidate, all present in the index.

    The keyword path reads the evidence repository and the other modes read the index. They
    compare the same documents only if every authorized object is also an eligible index row.
    """
    authorized: dict[str, Any] = {}
    for knowledge_object in (*repository.list_knowledge_objects(tenant_id=context.tenant_id),
                             *repository.list_knowledge_objects(tenant_id=None)):
        allowed, _ = context.permits(
            knowledge_object,
            evidence_item=repository.get_evidence_item(
                knowledge_object.evidence_item_id, tenant_id=knowledge_object.tenant_id),
            bundle=repository.get_bundle(
                knowledge_object.evidence_bundle_id, tenant_id=knowledge_object.tenant_id),
            filters=request.filters, require_citations=request.require_citations,
            purpose=request.purpose,
        )
        if allowed:
            object_id = knowledge_object.knowledge_object_id
            # Every mode serves a candidate through the gateway's tenant key. The candidate must
            # resolve to this very document under it; a legacy (tenant-less) twin, an id collision
            # or an unresolvable object cannot be proven the same original, so refuse to compare.
            resolved = repository.get_knowledge_object(object_id, tenant_id=context.tenant_id)
            if (object_id in authorized or resolved is None
                    or resolved.tenant_id != knowledge_object.tenant_id
                    or resolved.evidence_item_id != knowledge_object.evidence_item_id
                    or resolved.evidence_bundle_id != knowledge_object.evidence_bundle_id):
                raise _Unreplayable(
                    "candidate_scope_mismatch",
                    f"{object_id} does not resolve to one original under tenant {context.tenant_id}")
            authorized[object_id] = knowledge_object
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

    source_events: dict[str, str] = {}
    differing = 0
    for object_id, knowledge_object in authorized.items():
        hit = by_id[object_id]
        # The index must hold exactly what the indexing projection yields from the authorized
        # document: same evidence item and bundle (no backfill), title and searchable text.
        projected = _knowledge_object_to_retrieval_record(knowledge_object, repository)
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
    return source_events


def _bm25_rerank(repository: Any, query: str, tenant_id: str, first_stage: Sequence[Any]) -> list[str]:
    """Order first-stage result ids by Okapi BM25 over segmented text; ties and non-matches keep their order."""
    ids = [result.result_id for result in first_stage]
    knowledge_objects = [repository.get_knowledge_object(i, tenant_id=tenant_id) for i in ids]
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
    gateway = SearchGateway(repository, retrieval_backend=served_by_backend)
    if mode == "keyword_fallback" and request.keyword_terms:
        # Only the PostgreSQL keyword leg implements any-term matching; dropping the terms would
        # rank a different request.
        raise _Unreplayable("mode_unavailable", "keyword_terms_require_postgres_retrieval")
    request = replace(request, retrieval_mode=gateway_mode, top_k=RERANK_DEPTH if rerank else METRIC_DEPTH)
    started = time.perf_counter()
    response = gateway.search(request, context)
    if response.results_incomplete:
        raise _Unreplayable("ranking_incomplete", str(response.incomplete_reason))
    rankers = {result.ranker_version for result in response.results}
    if rankers - {expected_ranker}:
        raise _Unreplayable("unexpected_ranker", ",".join(sorted(rankers)))
    if rerank:
        ids = _bm25_rerank(repository, request.query, context.tenant_id, response.results)[:METRIC_DEPTH]
    else:
        ids = [result.result_id for result in response.results]
    return ids, (time.perf_counter() - started) * 1000.0


def _refusal(exc: _Unreplayable, rows: Sequence[Mapping[str, Any]], mode: str | None = None) -> dict[str, Any]:
    return {
        "reason": exc.reason, **({"mode": mode} if mode else {}), "detail": exc.detail,
        "query_log_ids": [str(r["query_log_id"]) for r in rows],
    }


def prepare(
    batch: Mapping[tuple[str, ...], Sequence[Mapping[str, Any]]],
    contexts: Mapping[str, Any],
    signing_key: bytes | None = None,
) -> tuple[dict[tuple[str, ...], tuple[str, SearchAccessContext, SearchRequest]], list[dict[str, Any]]]:
    """Validate every recorded context without opening any document; refusals when any is unusable."""
    refusals: list[dict[str, Any]] = []
    prepared: dict[tuple[str, ...], tuple[str, SearchAccessContext, SearchRequest]] = {}
    for identity, rows in batch.items():
        try:
            recorded = [
                (str(row["query_log_id"]), *_recorded_context(row, contexts.get(str(row["query_log_id"])), signing_key))
                for row in rows
            ]
            if any(_scope_of(*other[1:]) != _scope_of(*recorded[0][1:]) for other in recorded[1:]):
                raise _Unreplayable("access_context_conflict")
        except _Unreplayable as exc:
            refusals.append(_refusal(exc, rows))
            continue
        # The row whose context is used is the one reported.
        prepared[identity] = min(recorded, key=lambda item: _timestamp(item[1].as_of))
    return ({}, refusals) if refusals else (prepared, refusals)


def replay(
    batch: Mapping[tuple[str, ...], Sequence[Mapping[str, Any]]],
    contexts: Mapping[str, Any],
    *,
    backend: Any,
    repository: Any,
    modes: Sequence[str],
    signing_key: bytes | None = None,
) -> tuple[dict[tuple[str, ...], list[dict[str, Any]]], list[dict[str, Any]]]:
    """Rank every query of ``batch`` with every mode.

    ``batch`` maps a query identity to its logged rows; ``contexts`` maps query_log_id to the
    recorded request context. Returns (rows by identity, refusals). All contexts are checked
    before anything is read, so a batch with an unusable context reads no document.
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
    for identity, (used_id, context, request) in prepared.items():
        rows = batch[identity]
        try:
            source_events = _authorized_scope(repository, backend, context, request)
        except _Unreplayable as exc:
            _refuse(exc, rows)
            continue
        except Exception as exc:  # noqa: BLE001 - reported, never a silent pass
            _refuse(_Unreplayable("candidate_scope_unavailable", f"{type(exc).__name__}: {exc}"), rows)
            continue
        for mode in modes:
            try:
                ids, latency_ms = _rank(mode, repository, backend, context, request)
                returned = [source_events[i] for i in ids]
            except _Unreplayable as exc:
                _refuse(exc, rows, mode)
                continue
            except Exception as exc:  # noqa: BLE001
                _refuse(_Unreplayable("mode_unavailable", f"{type(exc).__name__}: {exc}"), rows, mode)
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
