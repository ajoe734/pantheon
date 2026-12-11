"""Governed evidence-backed search gateway supporting keyword, full-text, semantic, hybrid, and structured-alpha modes."""

from __future__ import annotations

import hashlib
import inspect
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence

from services.knowledge.evidence.repository import InMemoryEvidenceRepository

from .filters import (
    CitationResolutionRequest,
    SearchAccessContext,
    SearchCapabilityUnavailableError,
    SearchFilters,
    SearchPolicyError,
    SearchRequest,
)
from .hybrid_retriever import HybridRetriever
from .index_adapter import KeywordIndexAdapter
from .index_store import JsonlSearchIndexStore, SearchIndexSnapshot
from .retriever import FullTextRetriever, KeywordRetriever, SemanticRetriever
from .structured_alpha import StructuredAlphaEngine, StructuredAlphaQuery


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class RetrievalResult:
    result_id: str
    request_id: str
    evidence_bundle_id: str
    matched_items: list[dict[str, Any]]
    answer_context: str
    citations: list[str]
    filters_applied: Mapping[str, Any]
    rejected_items_count: int
    relevance_score: float
    created_at: str
    component_scores: Mapping[str, Any] = field(default_factory=dict)
    ranker_version: str = "keyword-v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "result_id": self.result_id,
            "request_id": self.request_id,
            "evidence_bundle_id": self.evidence_bundle_id,
            "matched_items": list(self.matched_items),
            "answer_context": self.answer_context,
            "citations": list(self.citations),
            "filters_applied": dict(self.filters_applied),
            "rejected_items_count": self.rejected_items_count,
            "relevance_score": self.relevance_score,
            "component_scores": dict(self.component_scores),
            "ranker_version": self.ranker_version,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class GovernedSearchResponse:
    request_id: str
    trace_id: str
    results: list[RetrievalResult]
    rejected_items_count: int
    filters_applied: Mapping[str, Any]
    created_at: str
    retrieval_mode: str = "keyword"
    rejected_by_reason: Mapping[str, int] = field(default_factory=dict)
    capabilities: Mapping[str, Any] = field(default_factory=dict)
    fingerprints: Mapping[str, Any] = field(default_factory=dict)
    results_incomplete: bool = False
    incomplete_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "trace_id": self.trace_id,
            "retrieval_mode": self.retrieval_mode,
            "results": [result.to_dict() for result in self.results],
            "rejected_items_count": self.rejected_items_count,
            "rejected_by_reason": dict(self.rejected_by_reason),
            "filters_applied": dict(self.filters_applied),
            "capabilities": dict(self.capabilities),
            "fingerprints": dict(self.fingerprints),
            "results_incomplete": bool(self.results_incomplete),
            "incomplete_reason": self.incomplete_reason,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class CitationResolutionResult:
    request_id: str
    trace_id: str
    knowledge_object_id: str
    evidence_bundle_id: str
    eligible: bool
    reason: str | None
    source_type: str | None
    shared_visibility: bool
    checked_at: str
    schema_version: str = "governed_search_citation_resolution.v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "request_id": self.request_id,
            "trace_id": self.trace_id,
            "knowledge_object_id": self.knowledge_object_id,
            "evidence_bundle_id": self.evidence_bundle_id,
            "eligible": bool(self.eligible),
            "reason": self.reason,
            "source_type": self.source_type,
            "shared_visibility": bool(self.shared_visibility),
            "checked_at": self.checked_at,
        }


_SHARED_CITATION_DISCLOSED_REASONS = frozenset({"test_origin", "source_type", "missing_citation"})


def _backend_supports_exclude_ids(backend: Any) -> bool:
    target = getattr(backend, "_inner", backend)
    search_fn = getattr(target, "search", None)
    if search_fn is None:
        return False
    try:
        params = inspect.signature(search_fn).parameters
    except (TypeError, ValueError):
        return False
    if "exclude_ids" in params:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


class SearchGateway:
    """Applies pre-retrieval ACL/license/time filters before ranking evidence-backed objects."""

    _MAX_BACKEND_REFILL_ROUNDS = 8
    _MAX_BACKEND_EXCLUDED_IDS = 512
    # Bounds ADDITIONAL backend rounds (and the validation inside them) only. Every hit of the first
    # round is always validated, however long the first backend search took: dropping hits there
    # served 1-2 rows of top_k 8 for rows that the access check had accepted (2026-12-10).
    # Ordering against the database limit and the case-file client limit: see
    # filters.QUERY_READ_STATEMENT_TIMEOUT_MS.
    _BACKEND_REFILL_TIME_BUDGET_SECONDS = 5.0

    def __init__(
        self,
        repository: InMemoryEvidenceRepository,
        retriever: KeywordRetriever | None = None,
        full_text_retriever: FullTextRetriever | None = None,
        semantic_retriever: SemanticRetriever | None = None,
        hybrid_retriever: HybridRetriever | None = None,
        alpha_engine: StructuredAlphaEngine | None = None,
        index_store: JsonlSearchIndexStore | None = None,
        index_adapter: KeywordIndexAdapter | None = None,
        retrieval_backend: Any | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._clock = clock or time.monotonic
        self.repository = repository
        self.retriever = retriever or KeywordRetriever()
        self.full_text_retriever = full_text_retriever or FullTextRetriever()
        self.semantic_retriever = semantic_retriever or SemanticRetriever(embedding_backend=None)
        self.hybrid_retriever = hybrid_retriever or HybridRetriever(
            lexical_retriever=self.full_text_retriever,
            semantic_retriever=self.semantic_retriever,
        )
        self.alpha_engine = alpha_engine or StructuredAlphaEngine()
        self.index_store = index_store
        self.index_adapter = index_adapter or KeywordIndexAdapter(repository)
        self.retrieval_backend = retrieval_backend

    def get_capabilities(self) -> dict[str, Any]:
        """Report retrieval capability matrix honestly."""
        return {
            "keyword": {
                "available": self.retriever.is_available(),
                "ranker_version": self.retriever.ranker_version,
            },
            "full_text": {
                "available": self.full_text_retriever.is_available(),
                "ranker_version": self.full_text_retriever.ranker_version,
            },
            "semantic": {
                "available": self.semantic_retriever.is_available(),
                "ranker_version": self.semantic_retriever.ranker_version if self.semantic_retriever.is_available() else None,
                "model_name": self.semantic_retriever.model_name if self.semantic_retriever.is_available() else None,
            },
            "hybrid": {
                "available": self.hybrid_retriever.is_available(),
                "ranker_version": self.hybrid_retriever.ranker_version if self.hybrid_retriever.is_available() else None,
                "calibration_method": self.hybrid_retriever.calibration_method if self.hybrid_retriever.is_available() else None,
            },
            "structured_alpha": {
                "available": True,
                "engine_version": "structured_alpha.v1",
                "registered_datasets": list(self.alpha_engine.schemas.keys()),
            },
        }

    def resolve_citation(
        self,
        request: CitationResolutionRequest,
        context: SearchAccessContext,
    ) -> CitationResolutionResult:
        """Exact per-tenant point-read verification of one stored citation.

        Uses at most three indexed point reads (KnowledgeObject, EvidenceItem,
        EvidenceBundle), never scans/ranks corpora, never emits snapshots or
        query logs, and collapses unauthorized/private/foreign/missing states
        into ``citation_not_accessible`` to avoid leaking private existence.
        """
        now = datetime.now(timezone.utc)
        checked_at = _now_iso()
        filters: SearchFilters = (
            request.filters
            if isinstance(request.filters, SearchFilters)
            else SearchFilters.from_dict(request.filters)
        )

        def _ineligible(reason: str) -> CitationResolutionResult:
            return CitationResolutionResult(
                request_id=request.request_id,
                trace_id=request.trace_id,
                knowledge_object_id=request.knowledge_object_id,
                evidence_bundle_id=request.evidence_bundle_id,
                eligible=False,
                reason=reason,
                source_type=None,
                shared_visibility=bool(request.shared_visibility_only),
                checked_at=checked_at,
            )

        ko = self.repository.get_knowledge_object(request.knowledge_object_id, tenant_id=context.tenant_id)
        if ko is None or ko.knowledge_object_id != request.knowledge_object_id or ko.tenant_id != context.tenant_id:
            return _ineligible("citation_not_accessible")

        evidence_item = self.repository.get_evidence_item(ko.evidence_item_id, tenant_id=context.tenant_id)
        bundle = self.repository.get_bundle(ko.evidence_bundle_id, tenant_id=context.tenant_id)
        if (
            evidence_item is None
            or bundle is None
            or evidence_item.evidence_item_id != ko.evidence_item_id
            or bundle.evidence_bundle_id != ko.evidence_bundle_id
            or evidence_item.tenant_id != context.tenant_id
            or bundle.tenant_id != context.tenant_id
        ):
            return _ineligible("citation_not_accessible")

        allowed, reason = context.permits(
            ko,
            evidence_item=evidence_item,
            bundle=bundle,
            filters=filters,
            now=now,
            require_citations=request.require_citations,
            require_shared_visibility=request.shared_visibility_only,
            purpose=request.purpose,
        )
        if not allowed:
            if reason in _SHARED_CITATION_DISCLOSED_REASONS:
                return _ineligible(reason)
            return _ineligible("citation_not_accessible")

        if ko.evidence_bundle_id != request.evidence_bundle_id or bundle.evidence_bundle_id != request.evidence_bundle_id:
            return _ineligible("bundle_mismatch")

        return CitationResolutionResult(
            request_id=request.request_id,
            trace_id=request.trace_id,
            knowledge_object_id=ko.knowledge_object_id,
            evidence_bundle_id=bundle.evidence_bundle_id,
            eligible=True,
            reason=None,
            source_type=ko.source_type,
            shared_visibility=bool(request.shared_visibility_only),
            checked_at=checked_at,
        )

    def search(self, request: SearchRequest, context: SearchAccessContext) -> GovernedSearchResponse:
        now = datetime.now(timezone.utc)
        created_at = _now_iso()
        capabilities = self.get_capabilities()

        # Route structured-alpha queries
        if request.retrieval_mode == "structured_alpha" or request.structured_alpha is not None:
            return self._execute_structured_alpha(request, context, now=now, created_at=created_at, capabilities=capabilities)

        # Pre-retrieval filter plan for document retrieval
        filters: SearchFilters = (
            request.filters
            if isinstance(request.filters, SearchFilters)
            else SearchFilters.from_dict(request.filters)
        )

        mode = request.retrieval_mode
        if self.retrieval_backend is not None and mode in ("keyword", "full_text", "semantic", "hybrid"):
            filters_applied = {
                **dict(request.filters_applied),
                "source_types": list(filters.source_types),
                "environment": context.environment,
                "access_scopes": list(context.access_scopes),
                "license_scopes": list(context.license_scopes),
                "pre_ranking_filter": "acl_license_workspace_environment",
                "available_time": "not_future",
            }
            if filters.event_time_gte:
                filters_applied["event_time_gte"] = filters.event_time_gte
            if filters.event_time_lte:
                filters_applied["event_time_lte"] = filters.event_time_lte
            if filters.available_time_lte:
                filters_applied["available_time_lte"] = filters.available_time_lte
            if filters.sensitivity:
                filters_applied["sensitivity"] = list(filters.sensitivity)
            if filters.capital_pool_scope:
                filters_applied["capital_pool_scope"] = list(filters.capital_pool_scope)
            if filters.asset_class:
                filters_applied["asset_class"] = list(filters.asset_class)
            if filters.strategy_id:
                filters_applied["strategy_id"] = filters.strategy_id
            if request.keyword_terms:
                filters_applied["keyword_terms"] = list(request.keyword_terms)

            query_fp = hashlib.sha256(f"{request.query}:{mode}:{sorted(filters_applied.items())}".encode("utf-8")).hexdigest()[:16]

            supports_exclude_ids = _backend_supports_exclude_ids(self.retrieval_backend)
            rejected_ids: set[str] = set()
            backend_rejected_by_reason: dict[str, int] = {}
            validated_cache: dict[str, tuple[bool, str | None, tuple[Any, Any, Any] | None]] = {}
            refill_deadline = self._clock() + self._BACKEND_REFILL_TIME_BUDGET_SECONDS

            def _validate_hit(hit_id: str) -> tuple[bool, str | None, tuple[Any, Any, Any] | None]:
                cached = validated_cache.get(hit_id)
                if cached is not None:
                    return cached
                ko = self.repository.get_knowledge_object(hit_id, tenant_id=context.tenant_id)
                if ko is None:
                    outcome: tuple[bool, str | None, tuple[Any, Any, Any] | None] = (False, "missing_owner", None)
                else:
                    evidence_item = self.repository.get_evidence_item(ko.evidence_item_id, tenant_id=ko.tenant_id)
                    bundle = self.repository.get_bundle(ko.evidence_bundle_id, tenant_id=ko.tenant_id)
                    if evidence_item is None or bundle is None:
                        outcome = (False, "missing_evidence", None)
                    else:
                        allowed, reason = context.permits(
                            ko,
                            evidence_item=evidence_item,
                            bundle=bundle,
                            filters=filters,
                            now=now,
                            require_citations=request.require_citations,
                            purpose=request.purpose,
                        )
                        outcome = (
                            (True, None, (ko, evidence_item, bundle))
                            if allowed
                            else (False, reason or "access_scope", None)
                        )
                validated_cache[hit_id] = outcome
                return outcome

            accepted_pairs: list[tuple[Any, Any, Any, Any]] = []
            ranker_ver = f"postgres-{mode}-v1"
            fetch_k = request.top_k
            discovery_step = 0
            results_incomplete = False
            incomplete_reason: str | None = None

            for round_idx in range(self._MAX_BACKEND_REFILL_ROUNDS + 1):
                search_kwargs: dict[str, Any] = {
                    "query": request.query,
                    "context": context,
                    "filters": filters,
                    "top_k": fetch_k,
                    "mode": mode,
                    "record_kind": "knowledge_object",
                }
                if supports_exclude_ids and rejected_ids:
                    search_kwargs["exclude_ids"] = sorted(rejected_ids)
                if request.keyword_terms:
                    search_kwargs["keyword_terms"] = list(request.keyword_terms)

                hits = self.retrieval_backend.search(**search_kwargs)
                if hits:
                    ranker_ver = hits[0].ranker_version

                round_accepted: list[tuple[Any, Any, Any, Any]] = []
                round_new_rejections = 0
                round_hit_deadline = False
                for hit_idx, hit in enumerate(hits):
                    # The refill budget never cuts the first round: all of its hits are validated.
                    if round_idx > 0 and hit_idx > 0 and self._clock() >= refill_deadline:
                        round_hit_deadline = True
                        break
                    allowed, reason, records = _validate_hit(hit.id)
                    if not allowed:
                        if hit.id not in rejected_ids:
                            rejected_ids.add(hit.id)
                            r_key = reason or "access_scope"
                            backend_rejected_by_reason[r_key] = backend_rejected_by_reason.get(r_key, 0) + 1
                            round_new_rejections += 1
                        continue
                    assert records is not None
                    ko, evidence_item, bundle = records
                    round_accepted.append((hit, ko, evidence_item, bundle))
                    if len(round_accepted) >= request.top_k:
                        break

                if not round_hit_deadline or len(round_accepted) >= len(accepted_pairs):
                    accepted_pairs = round_accepted
                exhausted = (not round_hit_deadline) and (len(hits) < fetch_k)

                if round_hit_deadline:
                    if len(accepted_pairs) < request.top_k:
                        results_incomplete = True
                        incomplete_reason = "refill_time_budget_exceeded"
                    break
                if not supports_exclude_ids:
                    break
                if round_new_rejections == 0:
                    if (
                        mode == "hybrid"
                        and fetch_k != request.top_k
                        and max(60, fetch_k * 5) != max(60, request.top_k * 5)
                        and accepted_pairs
                        and round_idx < self._MAX_BACKEND_REFILL_ROUNDS
                        and len(rejected_ids) < self._MAX_BACKEND_EXCLUDED_IDS
                        and self._clock() < refill_deadline
                    ):
                        fetch_k = request.top_k
                        continue
                    break
                if not accepted_pairs and exhausted:
                    break
                if self._clock() >= refill_deadline:
                    if not exhausted and len(accepted_pairs) < request.top_k:
                        results_incomplete = True
                        incomplete_reason = "refill_time_budget_exceeded"
                    break
                if len(rejected_ids) >= self._MAX_BACKEND_EXCLUDED_IDS:
                    if not exhausted and len(accepted_pairs) < request.top_k:
                        results_incomplete = True
                        incomplete_reason = "refill_excluded_id_cap_reached"
                    break
                if round_idx >= self._MAX_BACKEND_REFILL_ROUNDS:
                    if not exhausted and len(accepted_pairs) < request.top_k:
                        results_incomplete = True
                        incomplete_reason = "refill_round_limit_reached"
                    break

                if len(accepted_pairs) >= request.top_k or exhausted:
                    fetch_k = request.top_k
                else:
                    discovery_step += 1
                    fetch_k = min(100, max(request.top_k, 12 * (2 ** (discovery_step - 1))))

            backend_rejected = len(rejected_ids)
            results: list[RetrievalResult] = []
            for hit, ko, evidence_item, bundle in accepted_pairs[: request.top_k]:
                results.append(
                    RetrievalResult(
                        result_id=ko.knowledge_object_id,
                        request_id=request.request_id,
                        evidence_bundle_id=bundle.evidence_bundle_id,
                        matched_items=[
                            {
                                "knowledge_object_id": ko.knowledge_object_id,
                                "source_id": ko.source_id,
                                "evidence_item_id": evidence_item.evidence_item_id,
                                "content_ref": evidence_item.content_ref,
                                "citation_label": evidence_item.citation_label,
                                "matched_terms": list(hit.matched_terms),
                            }
                        ],
                        answer_context=ko.text,
                        citations=[evidence_item.citation_label],
                        filters_applied=filters_applied,
                        rejected_items_count=backend_rejected,
                        relevance_score=hit.score,
                        component_scores=dict(hit.component_scores),
                        ranker_version=hit.ranker_version,
                        created_at=created_at,
                    )
                )

            response = GovernedSearchResponse(
                request_id=request.request_id,
                trace_id=request.trace_id,
                retrieval_mode=mode,
                results=results,
                rejected_items_count=backend_rejected,
                rejected_by_reason={k: v for k, v in backend_rejected_by_reason.items() if v > 0},
                filters_applied=filters_applied,
                capabilities=capabilities,
                fingerprints={
                    "query_fingerprint": query_fp,
                    "ranker_fingerprint": ranker_ver,
                },
                results_incomplete=results_incomplete,
                incomplete_reason=incomplete_reason,
                created_at=created_at,
            )
            if self.index_store is not None:
                self.index_store.append_snapshot(SearchIndexSnapshot.from_response(response))
            return response

        if request.keyword_terms:
            # No silent downgrade: only the PostgreSQL keyword leg implements any-term matching.
            raise SearchCapabilityUnavailableError("keyword_terms_require_postgres_retrieval")

        filtered = []
        rejected = 0
        rejected_by_reason: dict[str, int] = {
            "source_type": 0,
            "environment": 0,
            "access_scope": 0,
            "license_scope": 0,
            "persona_scope": 0,
            "workspace_scope": 0,
            "role_scope": 0,
            "sensitivity": 0,
            "capital_pool": 0,
            "asset_class": 0,
            "strategy_id": 0,
            "event_time": 0,
            "available_time": 0,
            "missing_citation": 0,
        }

        # Legacy records keep their existing access policy. Tenant records are
        # selected before ranking/counting; same-named IDs never use the global map.
        candidates = [
            *self.repository.list_knowledge_objects(tenant_id=context.tenant_id),
            *self.repository.list_knowledge_objects(tenant_id=None),
        ]
        for knowledge_object in candidates:
            evidence_item = self.repository.get_evidence_item(knowledge_object.evidence_item_id, tenant_id=knowledge_object.tenant_id)
            bundle = self.repository.get_bundle(knowledge_object.evidence_bundle_id, tenant_id=knowledge_object.tenant_id)

            allowed, reason = context.permits(
                knowledge_object,
                evidence_item=evidence_item,
                bundle=bundle,
                filters=filters,
                now=now,
                require_citations=request.require_citations,
                purpose=request.purpose,
            )
            if not allowed:
                rejected += 1
                r_key = reason or "access_scope"
                rejected_by_reason[r_key] = rejected_by_reason.get(r_key, 0) + 1
                continue

            filtered.append(knowledge_object)

        # Restrict index documents strictly to already authorized candidate IDs
        index_documents = self.index_adapter.documents_for(filtered)

        # Select retriever based on retrieval_mode
        mode = request.retrieval_mode
        if mode == "keyword":
            matches = self.retriever.retrieve(request.query, index_documents, top_k=request.top_k)
        elif mode == "full_text":
            matches = self.full_text_retriever.retrieve(request.query, index_documents, top_k=request.top_k)
        elif mode == "semantic":
            matches = self.semantic_retriever.retrieve(request.query, index_documents, top_k=request.top_k)
        elif mode == "hybrid":
            matches = self.hybrid_retriever.retrieve(request.query, index_documents, top_k=request.top_k)
        else:
            raise SearchPolicyError(f"Unsupported retrieval_mode '{mode}'")

        results: list[RetrievalResult] = []
        filters_applied = {
            **dict(request.filters_applied),
            "source_types": list(filters.source_types),
            "environment": context.environment,
            "access_scopes": list(context.access_scopes),
            "license_scopes": list(context.license_scopes),
            "pre_ranking_filter": "acl_license_workspace_environment",
            "available_time": "not_future",
        }
        if filters.event_time_gte:
            filters_applied["event_time_gte"] = filters.event_time_gte
        if filters.event_time_lte:
            filters_applied["event_time_lte"] = filters.event_time_lte
        if filters.available_time_lte:
            filters_applied["available_time_lte"] = filters.available_time_lte
        if filters.sensitivity:
            filters_applied["sensitivity"] = list(filters.sensitivity)
        if filters.capital_pool_scope:
            filters_applied["capital_pool_scope"] = list(filters.capital_pool_scope)
        if filters.asset_class:
            filters_applied["asset_class"] = list(filters.asset_class)
        if filters.strategy_id:
            filters_applied["strategy_id"] = filters.strategy_id

        query_fp = hashlib.sha256(f"{request.query}:{mode}:{sorted(filters_applied.items())}".encode("utf-8")).hexdigest()[:16]
        ranker_ver = matches[0].ranker_version if matches else f"{mode}-v1"

        for match in matches:
            knowledge_object = match.knowledge_object
            evidence_item = self.repository.get_evidence_item(knowledge_object.evidence_item_id, tenant_id=knowledge_object.tenant_id)
            bundle = self.repository.get_bundle(knowledge_object.evidence_bundle_id, tenant_id=knowledge_object.tenant_id)
            if bundle is None or evidence_item is None:
                raise SearchPolicyError("search index references missing governed evidence")

            results.append(
                RetrievalResult(
                    result_id=knowledge_object.knowledge_object_id,
                    request_id=request.request_id,
                    evidence_bundle_id=bundle.evidence_bundle_id,
                    matched_items=[
                        {
                            "knowledge_object_id": knowledge_object.knowledge_object_id,
                            "source_id": knowledge_object.source_id,
                            "evidence_item_id": evidence_item.evidence_item_id,
                            "content_ref": evidence_item.content_ref,
                            "citation_label": evidence_item.citation_label,
                            "matched_terms": list(match.matched_terms),
                        }
                    ],
                    answer_context=knowledge_object.text,
                    citations=[evidence_item.citation_label],
                    filters_applied=filters_applied,
                    rejected_items_count=rejected,
                    relevance_score=match.score,
                    component_scores=dict(match.component_scores),
                    ranker_version=match.ranker_version,
                    created_at=created_at,
                )
            )

        response = GovernedSearchResponse(
            request_id=request.request_id,
            trace_id=request.trace_id,
            retrieval_mode=mode,
            results=results,
            rejected_items_count=rejected,
            rejected_by_reason={k: v for k, v in rejected_by_reason.items() if v > 0},
            filters_applied=filters_applied,
            capabilities=capabilities,
            fingerprints={
                "query_fingerprint": query_fp,
                "ranker_fingerprint": ranker_ver,
            },
            created_at=created_at,
        )

        if self.index_store is not None:
            self.index_store.append_snapshot(SearchIndexSnapshot.from_response(response))

        return response

    def _execute_structured_alpha(
        self,
        request: SearchRequest,
        context: SearchAccessContext,
        now: datetime,
        created_at: str,
        capabilities: dict[str, Any],
    ) -> GovernedSearchResponse:
        alpha_payload = request.structured_alpha or {}
        alpha_query = StructuredAlphaQuery.from_dict(alpha_payload)
        snapshot = self.alpha_engine.execute(alpha_query, context)

        filters_applied = {
            **dict(request.filters_applied),
            "schema_version": request.schema_version,
            "retrieval_mode": "structured_alpha",
            "dataset_ref": alpha_query.dataset_ref,
            "universe": list(alpha_query.universe),
            "as_of": snapshot.cutoff,
            "license_scope": snapshot.license_scope,
        }

        results: list[RetrievalResult] = []
        for idx, rec in enumerate(snapshot.matched_records):
            entity_id = rec.get("entity_id") or f"entity-{idx}"
            results.append(
                RetrievalResult(
                    result_id=f"alpha:{alpha_query.dataset_ref}:{entity_id}",
                    request_id=request.request_id,
                    evidence_bundle_id=f"bundle-alpha-{alpha_query.dataset_ref}",
                    matched_items=[
                        {
                            "entity_id": entity_id,
                            "dataset_ref": alpha_query.dataset_ref,
                            "values": rec.get("values", {}),
                            "event_time": rec.get("event_time"),
                            "available_time": rec.get("available_time"),
                            "ranker_version": snapshot.ranker_fingerprint,
                        }
                    ],
                    answer_context=json.dumps(rec.get("values", {})),
                    citations=snapshot.citations,
                    filters_applied=filters_applied,
                    rejected_items_count=0,
                    relevance_score=round(1.0 - (idx * 0.01), 3),
                    component_scores={"rank_index": idx + 1},
                    ranker_version=snapshot.ranker_fingerprint,
                    created_at=created_at,
                )
            )

        response = GovernedSearchResponse(
            request_id=request.request_id,
            trace_id=request.trace_id,
            retrieval_mode="structured_alpha",
            results=results,
            rejected_items_count=0,
            rejected_by_reason={},
            filters_applied=filters_applied,
            capabilities=capabilities,
            fingerprints={
                "query_fingerprint": snapshot.query_fingerprint,
                "dataset_fingerprint": snapshot.dataset_fingerprint,
                "ranker_fingerprint": snapshot.ranker_fingerprint,
                "quota_receipt": snapshot.quota_receipt,
                "cost_receipt": snapshot.cost_receipt,
            },
            created_at=created_at,
        )

        if self.index_store is not None:
            self.index_store.append_snapshot(SearchIndexSnapshot.from_response(response))

        return response
