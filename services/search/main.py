"""Deployable HTTP wrapper for governed search and structured alpha queries."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from fastapi import Body, FastAPI, Header, HTTPException, Response
from fastapi.responses import JSONResponse
from psycopg.errors import QueryCanceled
from pydantic import BaseModel, Field, model_validator

from services.runtime_auth_inbound import AuthContext, AuthError, validate_request_auth

from services.foundation.health import register_fastapi_health_routes
from services.knowledge.evidence import (
    EvidenceBundle,
    EvidenceItem,
    InMemoryEvidenceRepository,
    KnowledgeObject,
)
from services.knowledge.evidence.models import EvidenceValidationError
from services.source_ingestion.connectors import SourceRecord
from services.source_search_posture import require_source_search_posture

from .filters import (
    CitationResolutionRequest,
    SearchAccessContext,
    SearchCapabilityUnavailableError,
    SearchFilters,
    SearchPolicyError,
    SearchRequest,
)
from .gateway import SearchGateway
from .hybrid_retriever import HybridRetriever
from .index_adapter import KeywordIndexAdapter, recorded_index_adapter_view
from .index_pipeline import IncrementalIndexPipeline, JsonlIndexPipelineStore
from .index_store import JsonlSearchIndexStore
from .pg_store import build_search_evidence_repository, build_search_index_store
from .retriever import (
    FullTextRetriever,
    KeywordRetriever,
    SemanticRetriever,
)
from .structured_alpha import StructuredAlphaEngine, StructuredAlphaQuery


def _resolve_data_dir() -> Path:
    data_dir = Path(os.getenv("SEARCH_DATA_DIR", "/tmp/pantheon/search"))
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


DATA_DIR = _resolve_data_dir()
INDEX_STORE_PATH = Path(os.getenv("SEARCH_INDEX_STORE_PATH", str(DATA_DIR / "search-index.jsonl")))
MATERIALIZE_STORE_PATH = Path(os.getenv("SEARCH_MATERIALIZE_STORE_PATH", str(DATA_DIR / "search-materialize.jsonl")))
PIPELINE_STORE_PATH = Path(os.getenv("SEARCH_PIPELINE_STORE_PATH", str(DATA_DIR / "search-pipeline.jsonl")))
EVIDENCE_STORE_PATH = Path(
    os.getenv(
        "SEARCH_EVIDENCE_STORE_PATH",
        os.getenv("SOURCE_INGEST_EVIDENCE_STORE_PATH", str(DATA_DIR / "source_evidence.jsonl")),
    )
)
FRESHNESS_SLA_SECONDS = max(1, int(os.getenv("SEARCH_FRESHNESS_SLA_SECONDS", "3600")))
PIPELINE_RETENTION_RUNS = max(1, int(os.getenv("SEARCH_PIPELINE_RETENTION_RUNS", "500")))
DURABLE_INDEX_ONLY = os.getenv("SEARCH_DURABLE_INDEX_ONLY", "false").strip().lower() in ("1", "true", "yes")
VECTOR_EMBEDDING_ENABLED = os.getenv("SEARCH_VECTOR_EMBEDDING_ENABLED", "false").strip().lower() in ("1", "true", "yes")
SCHEMA_RETRY_INTERVAL_SECONDS = 5.0
PRODUCTION_POSTURE = require_source_search_posture("search")


class JsonlMaterializedIndexStore:
    """Append/replay store for materialized search index state snapshots."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._last: dict[str, Any] | None = None
        self.reload()

    def reload(self) -> None:
        # Built aside and swapped in with one assignment: a query reading get_last() concurrently
        # never sees a transient "nothing recorded".
        last_entry: dict[str, Any] | None = None
        if not self.path.exists():
            self._last = None
            return
        for line in self.path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped:
                try:
                    last_entry = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
        self._last = last_entry

    def record_materialize(self, state: dict[str, Any]) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        entry: dict[str, Any] = {
            "schema_version": "search_materialize_store.v1",
            "record_type": "materialized_index",
            "payload": state,
        }
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n")
        self._last = entry
        return state

    def get_last(self) -> dict[str, Any] | None:
        if self._last is None:
            return None
        return self._last.get("payload")


class SearchDocumentBody(BaseModel):
    result_id: str
    match_type: str = "document"
    title: str
    excerpt: str = ""
    search_text: str = ""
    source_id: str | None = None
    source_type: str = "internal_note"
    content_ref: str | None = None
    citation_label: str | None = None
    evidence_bundle_id: str | None = None
    evidence_item_id: str | None = None
    linked_ticket_id: str | None = None
    links: dict[str, Any] = Field(default_factory=dict)
    relevance_score: float = 0.0
    confidence: float = 1.0
    license_scope: str = "internal"
    access_scope: list[str] = Field(default_factory=lambda: ["operator", "research"])
    environment_scope: list[str] = Field(default_factory=lambda: ["paper"])
    keywords: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    trace_id: str = ""
    updated_at: str | None = None
    created_at: str | None = None


class AccessContextBody(BaseModel):
    actor_ref: str | None = None
    persona_id: str | None = None
    workspace_id: str | None = None
    role_refs: list[str] = Field(default_factory=lambda: ["researcher"])
    environment: str = "paper"
    access_scopes: list[str] = Field(default_factory=lambda: ["operator", "research", "public"])
    license_scopes: list[str] = Field(default_factory=lambda: ["internal", "open"])
    sensitivity_scopes: list[str] = Field(default_factory=lambda: ["public", "internal"])
    capital_pool_scopes: list[str] = Field(default_factory=list)
    entitlements: list[str] = Field(default_factory=list)
    as_of: str | None = None
    tenant_id: str | None = None

    def to_domain(self) -> SearchAccessContext:
        return SearchAccessContext(
            actor_ref=self.actor_ref,
            persona_id=self.persona_id,
            workspace_id=self.workspace_id,
            role_refs=self.role_refs,
            environment=self.environment,
            access_scopes=self.access_scopes,
            license_scopes=self.license_scopes,
            sensitivity_scopes=self.sensitivity_scopes,
            capital_pool_scopes=self.capital_pool_scopes,
            entitlements=self.entitlements,
            as_of=self.as_of,
            tenant_id=self.tenant_id or "default",
        )


# case_file_search_reader: read-only research demand case-file principal (dev, operator decision 2026-12-08);
# deliberately absent from _SEARCH_ADMIN_ROLES and from every memory/Agora/owner write role list.
_SEARCH_READ_ROLES = ("researcher", "operator", "admin", "system", "analyst", "case_file_search_reader")
_SEARCH_ADMIN_ROLES = ("operator", "admin", "system", "ingest-writer")
_REQUIRED_JWT_CLAIMS = ("sub", "exp")
_TENANT_CLAIM_NAMES = ("tenant", "tenant_id")


def _search_auth_env() -> dict[str, str]:
    return {
        "PANTHEON_RUNTIME_AUTH_MODE": (
            os.getenv("PANTHEON_SEARCH_AUTH_MODE")
            or os.getenv("PANTHEON_RUNTIME_AUTH_MODE")
            or "permissive"
        ),
        "PANTHEON_RUNTIME_JWT_SECRET": (
            os.getenv("PANTHEON_SEARCH_JWT_SECRET")
            or os.getenv("PANTHEON_RUNTIME_JWT_SECRET", "")
        ),
        "PANTHEON_RUNTIME_JWT_ISSUER": (
            os.getenv("PANTHEON_SEARCH_JWT_ISSUER")
            or os.getenv("PANTHEON_RUNTIME_JWT_ISSUER", "")
        ),
        "PANTHEON_RUNTIME_JWT_AUDIENCE": (
            os.getenv("PANTHEON_SEARCH_JWT_AUDIENCE")
            or os.getenv("PANTHEON_RUNTIME_JWT_AUDIENCE", "")
        ),
        "PANTHEON_RUNTIME_DEFAULT_ROLE": (
            os.getenv("PANTHEON_SEARCH_DEFAULT_ROLE")
            or os.getenv("PANTHEON_RUNTIME_DEFAULT_ROLE", "researcher")
        ),
        "PANTHEON_RUNTIME_MFA_REQUIRED": (
            os.getenv("PANTHEON_SEARCH_MFA_REQUIRED")
            or os.getenv("PANTHEON_RUNTIME_MFA_REQUIRED", "false")
        ),
        "PANTHEON_RUNTIME_ROLE_CLAIMS": (
            os.getenv("PANTHEON_SEARCH_ROLE_CLAIMS")
            or os.getenv("PANTHEON_RUNTIME_ROLE_CLAIMS", "")
        ),
        "PANTHEON_RUNTIME_MFA_CLAIMS": (
            os.getenv("PANTHEON_SEARCH_MFA_CLAIMS")
            or os.getenv("PANTHEON_RUNTIME_MFA_CLAIMS", "")
        ),
        "PANTHEON_RUNTIME_MFA_VALUES": (
            os.getenv("PANTHEON_SEARCH_MFA_VALUES")
            or os.getenv("PANTHEON_RUNTIME_MFA_VALUES", "")
        ),
    }


def _require_verified_identity(ctx: AuthContext) -> None:
    if ctx.token_kind != "jwt":
        return
    missing = [claim for claim in _REQUIRED_JWT_CLAIMS if not ctx.claims.get(claim)]
    if not any(str(ctx.claims.get(name) or "").strip() for name in _TENANT_CLAIM_NAMES):
        missing.append("tenant")
    if not (ctx.claims.get("roles") or ctx.claims.get("role")):
        missing.append("role")
    if missing:
        raise HTTPException(
            status_code=403,
            detail=f"Verified JWT is missing required identity claims: {sorted(set(missing))}",
        )


def _reject_malformed_identity_claims(ctx: AuthContext) -> None:
    if ctx.token_kind != "jwt":
        return
    sub = ctx.claims.get("sub")
    if sub is not None and not str(sub).strip():
        raise HTTPException(
            status_code=403,
            detail="Verified JWT 'sub' claim is present but blank/whitespace-only.",
        )
    for name in _TENANT_CLAIM_NAMES:
        tenant = ctx.claims.get(name)
        if tenant is not None and not str(tenant).strip():
            raise HTTPException(
                status_code=403,
                detail=f"Verified JWT {name!r} claim is present but blank/whitespace-only.",
            )


def _authenticate_search_request(
    authorization: str | None,
    *,
    required_roles: Sequence[str] | None = None,
) -> AuthContext | None:
    env = _search_auth_env()
    mode = env.get("PANTHEON_RUNTIME_AUTH_MODE", "permissive").strip().lower()
    if not authorization or not authorization.strip():
        if mode == "strict":
            raise HTTPException(status_code=401, detail="Unauthorized: missing Bearer token")
        return None
    try:
        ctx = validate_request_auth(
            authorization=authorization,
            required_roles=required_roles,
            env=env,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    _reject_malformed_identity_claims(ctx)
    _require_verified_identity(ctx)
    return ctx


def _resolve_search_access_context(
    body: SearchQueryBody | StructuredAlphaQueryBody | CitationResolveBody,
    auth_ctx: AuthContext | None,
) -> SearchAccessContext:
    if auth_ctx is None:
        context = body.access_context.to_domain()
        if not context.persona_id and getattr(body, "persona_id", None):
            context = SearchAccessContext(
                actor_ref=context.actor_ref or getattr(body, "actor_ref", None),
                persona_id=getattr(body, "persona_id", None),
                workspace_id=context.workspace_id or getattr(body, "workspace_id", None),
                role_refs=context.role_refs,
                environment=context.environment,
                access_scopes=context.access_scopes,
                license_scopes=context.license_scopes,
                sensitivity_scopes=context.sensitivity_scopes,
                capital_pool_scopes=context.capital_pool_scopes,
                entitlements=context.entitlements,
                as_of=context.as_of,
                tenant_id=context.tenant_id,
            )
        context.require_persona_workspace()
        return context

    actor_ref = auth_ctx.actor_id
    if body.access_context.actor_ref and body.access_context.actor_ref != actor_ref:
        raise HTTPException(
            status_code=403,
            detail="actor_ref in access_context does not match verified token identity",
        )
    if getattr(body, "actor_ref", None) and getattr(body, "actor_ref") != actor_ref:
        raise HTTPException(
            status_code=403,
            detail="actor_ref does not match verified token identity",
        )

    token_tenant = (
        auth_ctx.claims.get("tenant_id")
        or auth_ctx.claims.get("tenant")
        or "default"
    )
    body_tenant = getattr(body.access_context, "tenant_id", None)
    if body_tenant and token_tenant != "*" and body_tenant != token_tenant:
        raise HTTPException(
            status_code=403,
            detail=f"Requested tenant '{body_tenant}' is outside the verified caller scope '{token_tenant}'",
        )
    effective_tenant = token_tenant if token_tenant != "*" else (body_tenant or "default")

    server_roles = auth_ctx.roles
    all_requested = set(body.access_context.role_refs or ())
    if getattr(body, "role_refs", None):
        all_requested.update(body.role_refs)
    if all_requested:
        invalid_roles = all_requested - server_roles
        if invalid_roles:
            raise HTTPException(
                status_code=403,
                detail=f"Requested roles {sorted(invalid_roles)} exceed verified token roles {sorted(server_roles)}",
            )
        preferred = getattr(body, "role_refs", None) or body.access_context.role_refs
        effective_roles = tuple(r for r in preferred if r in server_roles)
    else:
        effective_roles = tuple(server_roles)

    token_access = auth_ctx.claims.get("access_scopes") or auth_ctx.claims.get("scope")
    if token_access:
        if isinstance(token_access, str):
            token_access = [s.strip() for s in token_access.split(",") if s.strip()]
        token_access_set = set(token_access)
        req_access_set = set(body.access_context.access_scopes)
        if not req_access_set.issubset(token_access_set):
            raise HTTPException(
                status_code=403,
                detail=f"Requested access scopes {sorted(req_access_set - token_access_set)} exceed verified token scopes",
            )
        effective_access = tuple(body.access_context.access_scopes)
    else:
        effective_access = tuple(body.access_context.access_scopes)

    token_licenses = auth_ctx.claims.get("license_scopes")
    if token_licenses is not None:
        if isinstance(token_licenses, str):
            token_licenses = [s.strip() for s in token_licenses.split(",") if s.strip()]
        token_license_set = {str(s).strip() for s in token_licenses if str(s).strip()}
    else:
        # Verified tokens without an explicit license_scopes claim stay bounded
        # to the baseline internal/open ceiling; caller bodies may never widen it.
        token_license_set = {"internal", "open"}
    req_license_set = {str(s).strip() for s in body.access_context.license_scopes if str(s).strip()}
    if not req_license_set.issubset(token_license_set):
        raise HTTPException(
            status_code=403,
            detail=f"Requested license scopes {sorted(req_license_set - token_license_set)} exceed verified token licenses",
        )
    effective_licenses = tuple(body.access_context.license_scopes)

    token_entitlements = auth_ctx.claims.get("entitlements")
    if token_entitlements is not None:
        if isinstance(token_entitlements, str):
            token_entitlements = [s.strip() for s in token_entitlements.split(",") if s.strip()]
        token_entitlement_set = {str(s).strip() for s in token_entitlements if str(s).strip()}
    else:
        token_entitlement_set = set()
    req_entitlements = tuple(str(s).strip() for s in (body.access_context.entitlements or ()) if str(s).strip())
    if req_entitlements and not set(req_entitlements).issubset(token_entitlement_set):
        raise HTTPException(
            status_code=403,
            detail=f"Requested entitlements {sorted(set(req_entitlements) - token_entitlement_set)} exceed verified token entitlements",
        )
    effective_entitlements = req_entitlements

    token_sens = auth_ctx.claims.get("sensitivity_scopes") or auth_ctx.claims.get("sensitivity")
    if token_sens:
        if isinstance(token_sens, str):
            token_sens = [s.strip() for s in token_sens.split(",") if s.strip()]
        token_sens_set = set(token_sens)
        req_sens_set = set(body.access_context.sensitivity_scopes)
        if not req_sens_set.issubset(token_sens_set):
            raise HTTPException(
                status_code=403,
                detail=f"Requested sensitivity scopes {sorted(req_sens_set - token_sens_set)} exceed verified token sensitivity",
            )
        effective_sens = tuple(body.access_context.sensitivity_scopes)
    else:
        effective_sens = tuple(body.access_context.sensitivity_scopes)

    persona_id = body.access_context.persona_id or getattr(body, "persona_id", None)
    workspace_id = body.access_context.workspace_id or getattr(body, "workspace_id", None)

    token_personas = auth_ctx.claims.get("allowed_personas") or auth_ctx.claims.get("personas")
    if token_personas:
        if isinstance(token_personas, str):
            token_personas = [p.strip() for p in token_personas.split(",") if p.strip()]
        if persona_id and persona_id not in token_personas and "*" not in token_personas:
            raise HTTPException(
                status_code=403,
                detail=f"Requested persona '{persona_id}' is not permitted by verified token",
            )

    token_workspaces = auth_ctx.claims.get("allowed_workspaces") or auth_ctx.claims.get("workspaces")
    if token_workspaces:
        if isinstance(token_workspaces, str):
            token_workspaces = [w.strip() for w in token_workspaces.split(",") if w.strip()]
        if workspace_id and workspace_id not in token_workspaces and "*" not in token_workspaces:
            raise HTTPException(
                status_code=403,
                detail=f"Requested workspace '{workspace_id}' is not permitted by verified token",
            )

    context = SearchAccessContext(
        actor_ref=actor_ref,
        persona_id=persona_id,
        workspace_id=workspace_id,
        role_refs=effective_roles,
        environment=body.access_context.environment,
        access_scopes=effective_access,
        license_scopes=effective_licenses,
        sensitivity_scopes=effective_sens,
        capital_pool_scopes=tuple(body.access_context.capital_pool_scopes),
        entitlements=effective_entitlements,
        as_of=body.access_context.as_of,
        tenant_id=effective_tenant,
    )
    context.require_persona_workspace()
    return context


class KnowledgeSearchBody(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def reject_memory_projection(cls, value: Any) -> Any:
        # Reject even null/empty legacy fields instead of silently ignoring extras.
        if isinstance(value, dict):
            removed = sorted({"memory_entries", "memory_record_kind"}.intersection(value))
            if removed:
                raise ValueError(
                    "memory_search_projection_removed: " + ", ".join(removed)
                    + "; use the canonical memory service and its Hindsight index"
                )
        return value


class SearchQueryBody(KnowledgeSearchBody):
    query: str = ""
    schema_version: str = "governed_search_request.v2"
    retrieval_mode: str | None = None
    actor_ref: str | None = None
    role_refs: list[str] = Field(default_factory=lambda: ["researcher"])
    purpose: str = "research"
    documents: list[SearchDocumentBody] = Field(default_factory=list)
    allow_request_documents_compat: bool = False
    request_id: str = "search-service-query"
    trace_id: str = "trace-search-service-query"
    persona_id: str | None = None
    workspace_id: str | None = None
    source_types: list[str] = Field(default_factory=lambda: ["internal_note"])
    environment: str = "paper"
    time_window: dict[str, Any] | None = None
    filters: dict[str, Any] | None = None
    structured_alpha: dict[str, Any] | None = None
    top_k: int = 10
    require_citations: bool = True
    filters_applied: dict[str, Any] = Field(default_factory=dict)
    access_context: AccessContextBody = Field(default_factory=AccessContextBody)
    caller_decision_type: str | None = None
    source_event_id: str | None = None
    # Optional keyword leg terms: any one term matches. The count/length bounds are enforced by
    # SearchRequest and answered with HTTP 400 (not a schema 422).
    keyword_terms: list[Any] | None = None


class StructuredAlphaQueryBody(KnowledgeSearchBody):
    schema_version: str = "alpha_rule_query.v1"
    dataset_ref: str
    universe: list[str] = Field(default_factory=lambda: ["US_EQUITY"])
    as_of: str | None = None
    rule: dict[str, Any]
    sort: list[dict[str, Any]] = Field(default_factory=list)
    limit: int = 50
    request_id: str = "alpha-service-query"
    trace_id: str = "trace-alpha-query"
    access_context: AccessContextBody = Field(default_factory=AccessContextBody)


class CitationResolveBody(KnowledgeSearchBody):
    schema_version: str = "governed_search_citation_request.v1"
    request_id: str = "search-citation-resolve"
    trace_id: str = "trace-search-citation-resolve"
    knowledge_object_id: str
    evidence_bundle_id: str
    actor_ref: str | None = None
    role_refs: list[str] = Field(default_factory=lambda: ["researcher"])
    purpose: str = "decision_case_file"
    persona_id: str | None = None
    workspace_id: str | None = None
    source_types: list[str] = Field(default_factory=list)
    environment: str = "paper"
    filters: dict[str, Any] | None = None
    require_citations: bool = True
    shared_visibility_only: bool = True
    access_context: AccessContextBody = Field(default_factory=AccessContextBody)


class IndexRefreshBody(KnowledgeSearchBody):
    triggered_by: str = "manual"
    trigger_ref: str | None = None
    force_full: bool = False


class SourceCompletionBody(KnowledgeSearchBody):
    ingest_run_id: str
    connector_id: str | None = None
    source_type: str | None = None
    trace_id: str | None = None
    normalized_count: int = 0
    source_ids: list[str] = Field(default_factory=list)
    evidence_bundle_id: str | None = None
    knowledge_object_ids: list[str] = Field(default_factory=list)
    force_full: bool = False
    materialize: bool = True


def _result_detail(document: SearchDocumentBody) -> str:
    if document.content_ref:
        return document.content_ref
    if document.links.get("result_detail"):
        return str(document.links["result_detail"])
    if document.match_type == "ticket":
        return f"/research/tickets/{document.result_id}"
    return f"/research/{document.match_type}s/{document.result_id}"


def _repository_from_documents(documents: list[SearchDocumentBody]) -> InMemoryEvidenceRepository:
    repository = InMemoryEvidenceRepository()
    for document in documents:
        result_id = document.result_id.strip()
        if not result_id:
            continue
        match_type = document.match_type.strip().lower() or "document"
        result_detail = _result_detail(document)
        source_id = document.source_id or f"src-search-{result_id}"
        evidence_item_id = document.evidence_item_id or f"evi-search-{result_id}"
        evidence_bundle_id = document.evidence_bundle_id or f"evbundle-search-{result_id}"
        citation_label = document.citation_label or f"{match_type}:{result_id}"
        metadata = {
            **document.metadata,
            "result_id": result_id,
            "match_type": match_type,
            "linked_ticket_id": document.linked_ticket_id,
            "result_detail": result_detail,
            "search_text": document.search_text,
            "relevance_score": document.relevance_score,
            "updated_at": document.updated_at,
            "created_at": document.created_at,
            "links": document.links,
        }
        source = SourceRecord(
            source_id=source_id,
            connector_id="pantheon-search-service",
            source_type=document.source_type,
            title=document.title,
            content_ref=result_detail,
            metadata={
                "provider": "pantheon-search-service",
                "raw_uri": result_detail,
                "license_scope": document.license_scope,
                "access_scope": document.access_scope,
                "match_type": match_type,
            },
            trace_id=document.trace_id or f"trace-search-{result_id}",
        )
        item = EvidenceItem(
            evidence_item_id=evidence_item_id,
            source_id=source.source_id,
            item_type="text_chunk",
            content_ref=f"{result_detail}#search-index",
            citation_label=citation_label,
            body=document.excerpt or document.search_text or document.title,
            confidence=document.confidence,
            access_scope=document.access_scope,
            trace_refs=[source.trace_id],
            metadata={"linked_ticket_id": document.linked_ticket_id},
        )
        bundle = EvidenceBundle(
            evidence_bundle_id=evidence_bundle_id,
            source_ids=[source.source_id],
            evidence_item_ids=[item.evidence_item_id],
            summary=document.excerpt or document.title,
            citation_refs=[citation_label],
            confidence=document.confidence,
            license_scope=document.license_scope,
            access_scope=document.access_scope,
            created_by="pantheon-search-service",
            trace_refs=[source.trace_id],
            metadata={
                "result_id": result_id,
                "match_type": match_type,
                "linked_ticket_id": document.linked_ticket_id,
                "result_detail": result_detail,
            },
        )
        knowledge_object = KnowledgeObject(
            knowledge_object_id=result_id,
            source_id=source.source_id,
            evidence_item_id=item.evidence_item_id,
            evidence_bundle_id=bundle.evidence_bundle_id,
            title=document.title,
            text=document.excerpt or document.search_text or document.title,
            source_type=document.source_type,
            license_scope=document.license_scope,
            access_scope=document.access_scope,
            environment_scope=document.environment_scope,
            keywords=document.keywords or [match_type, str(document.linked_ticket_id or "")],
            metadata=metadata,
        )
        repository.add_source_record(source)
        repository.add_evidence_item(item)
        repository.add_bundle(bundle)
        repository.add_knowledge_object(knowledge_object)
    return repository


def _indexed_object_count(repository: InMemoryEvidenceRepository) -> int | None:
    counter = getattr(repository, "knowledge_object_count", None)
    if counter is None:
        return len(repository.list_knowledge_objects())
    try:  # aggregate read; a database blip must not fail /health
        return int(counter())
    except Exception:  # noqa: BLE001
        return None


def _source_watermarks(repository: InMemoryEvidenceRepository) -> dict[str, str | None]:
    pushed_down = getattr(repository, "source_watermarks", None)
    if pushed_down is not None:
        return dict(pushed_down())
    watermarks: dict[str, str | None] = {}
    for source in repository.list_source_records():
        source_type = source.source_type.value if hasattr(source.source_type, "value") else str(source.source_type)
        created_at = str(source.created_at or "")
        if source_type not in watermarks or created_at > str(watermarks[source_type] or ""):
            watermarks[source_type] = created_at or None
    return watermarks


class _CapturingBackend:
    """Proxy that remembers backend candidates; they are logged only after gateway validation."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._candidates_by_id: dict[str, Any] = {}

    @property
    def candidates(self) -> list[Any]:
        return list(self._candidates_by_id.values())

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def search(self, *args: Any, **kwargs: Any) -> Any:
        hits = self._inner.search(*args, **kwargs)
        for hit in hits:
            self._candidates_by_id[hit.id] = hit
        return hits


def _record_served_query(backend: Any, capture: _CapturingBackend, request: SearchRequest, response: Any,
                         context: Any, body: Any, latency_ms: float) -> None:
    """Log what was actually served (gateway-validated, served order); a failed write fails the query."""
    by_id = {hit.id: hit for hit in capture.candidates}
    served = [by_id[r.result_id] for r in response.results if r.result_id in by_id]
    try:
        backend.record_query(
            context=context, request_id=body.request_id, query=body.query,
            retrieval_mode=response.retrieval_mode, hits=served, latency_ms=latency_ms,
            caller_decision_type=body.caller_decision_type, source_event_id=body.source_event_id,
            request=request,
        )
    except SearchCapabilityUnavailableError:
        raise
    except Exception as exc:
        raise SearchCapabilityUnavailableError("retrieval_query_log_unavailable") from exc


def create_app(
    index_store_path: Path | None = None,
    evidence_store_path: Path | None = None,
    materialize_store_path: Path | None = None,
    pipeline_store_path: Path | None = None,
    freshness_sla_seconds: int | None = None,
    pipeline_retention_runs: int | None = None,
    durable_index_only: bool | None = None,
    vector_embedding_backend: Any | None = None,
    alpha_engine: StructuredAlphaEngine | None = None,
    retrieval_backend: Any | None = None,
    evidence_repository: InMemoryEvidenceRepository | None = None,
    clock: Callable[[], float] | None = None,
) -> FastAPI:
    app = FastAPI(title="Pantheon Search Service", version="0.2.0")
    # Source of the logged query latency (seconds). Injectable so a test can prove which work it covers.
    _clock = clock or time.perf_counter
    store = build_search_index_store(index_store_path or INDEX_STORE_PATH)
    durable_repository = (
        evidence_repository
        if evidence_repository is not None
        else build_search_evidence_repository(evidence_store_path or EVIDENCE_STORE_PATH)
    )
    def _refresh_evidence() -> None:
        """Incremental, single-flight evidence load; never a whole-table re-read."""
        refresh = getattr(durable_repository, "refresh", None)
        (refresh or durable_repository.reload)()

    materialize_store = JsonlMaterializedIndexStore(materialize_store_path or MATERIALIZE_STORE_PATH)
    durable_only = durable_index_only if durable_index_only is not None else DURABLE_INDEX_ONLY
    dsn = os.getenv("PANTHEON_SEARCH_POSTGRES_DSN") or os.getenv("SEARCH_POSTGRES_DSN")
    backend_mode = os.getenv("PANTHEON_SEARCH_BACKEND") or "postgres_pgvector"
    activation_error = None
    if retrieval_backend is None and backend_mode == "postgres_pgvector":
        contract_path = Path(__file__).parent / "backend-contract.json"
        if contract_path.exists():
            try:
                contract = json.loads(contract_path.read_text(encoding="utf-8"))
                if contract.get("accepted") and contract.get("activation_allowed"):
                    if dsn:
                        from .pg_retrieval import PostgresRetrievalBackend
                        retrieval_backend = PostgresRetrievalBackend(dsn=dsn)
                    else:
                        activation_error = "retrieval_dsn_missing"
                else:
                    activation_error = "retrieval_contract_unaccepted"
            except Exception:
                activation_error = "retrieval_initialization_failed"
        else:
            activation_error = "retrieval_contract_missing"
    elif retrieval_backend is None and backend_mode != "jsonl":
        activation_error = "retrieval_backend_unknown"

    # The retrieval schema is applied by the service itself before it serves any index or search
    # route (initdb only covers a fresh volume). The first pass runs here, at start; if it fails the
    # service reports not ready with the exact error and keeps /api/search/* closed. A failed step
    # is retried from the readiness probes (no thread, no job) until it succeeds once.
    schema_log = logging.getLogger("uvicorn.error")
    schema_setup = getattr(retrieval_backend, "setup_schema", None) if retrieval_backend is not None else None
    schema_state: dict[str, Any] = {"ready": schema_setup is None, "error": None, "last_attempt": None}
    schema_attempt_lock = threading.Lock()

    def _describe_error(exc: BaseException) -> str:
        parts: list[str] = []
        current: BaseException | None = exc
        while current is not None and len(parts) < 4:
            parts.append(f"{type(current).__name__}: {current}")
            current = current.__cause__ or current.__context__
        return " <- ".join(parts)

    def _apply_retrieval_schema() -> None:
        if schema_setup is None or schema_state["ready"]:
            return
        if not schema_attempt_lock.acquire(blocking=False):
            return  # another probe is already running the step
        try:
            if schema_state["ready"]:
                return
            last = schema_state["last_attempt"]
            if last is not None and time.monotonic() - last < SCHEMA_RETRY_INTERVAL_SECONDS:
                return
            started = time.monotonic()
            try:
                applied = schema_setup(skip_if_current=True)
            except Exception as exc:  # noqa: BLE001 - reported verbatim through readiness and the gate
                schema_state["error"] = _describe_error(exc)
                schema_log.error("search retrieval schema step failed: %s", schema_state["error"])
            else:
                schema_state["ready"] = True
                schema_state["error"] = None
                schema_log.info(
                    "search retrieval schema step completed: %s in %.3fs",
                    "applied" if applied else "already current (no DDL)",
                    time.monotonic() - started,
                )
            finally:
                schema_state["last_attempt"] = time.monotonic()
        finally:
            schema_attempt_lock.release()

    _apply_retrieval_schema()

    def retrieval_status() -> dict[str, Any]:
        if activation_error:
            return {"status": "unavailable", "backend": backend_mode, "reason": activation_error}
        if retrieval_backend is not None:
            _apply_retrieval_schema()
            if not schema_state["ready"]:
                return {
                    "status": "unavailable",
                    "backend": "postgres_pgvector",
                    "reason": "retrieval_schema_unavailable",
                    "error": schema_state["error"],
                }
            return retrieval_backend.check_health()
        return {"status": "ok", "backend": "jsonl", "reason": "explicit_jsonl_fallback"}

    @app.middleware("http")
    async def close_routes_until_schema_ready(request, call_next):
        path = request.url.path
        if (
            not schema_state["ready"]
            and path.startswith("/api/search/")
            and path != "/api/search/capabilities"
        ):
            return JSONResponse(
                status_code=503,
                content={"detail": {"reason": "retrieval_schema_unavailable", "error": schema_state["error"]}},
            )
        return await call_next(request)

    @app.middleware("http")
    async def report_retrieval_mode(request, call_next):
        response = await call_next(request)
        response.headers["X-Retrieval-Backend"] = "postgres_pgvector" if retrieval_backend is not None else backend_mode
        if retrieval_backend is None:
            response.headers["X-Retrieval-Reason"] = activation_error or "explicit_jsonl_fallback"
        return response

    retention_runs = pipeline_retention_runs if pipeline_retention_runs is not None else PIPELINE_RETENTION_RUNS
    pipeline_store = JsonlIndexPipelineStore(pipeline_store_path or PIPELINE_STORE_PATH, max_retention=retention_runs)
    sla_seconds = freshness_sla_seconds if freshness_sla_seconds is not None else FRESHNESS_SLA_SECONDS
    pipeline = IncrementalIndexPipeline(
        durable_repository,
        pipeline_store,
        freshness_sla_seconds=sla_seconds,
        retrieval_backend=retrieval_backend,
    )

    # Local CPU embedding costs seconds per document, so one refresh can outlive a caller's 30s
    # request boundary while the server thread keeps running. Without single-flight, every caller
    # retry (scheduler restart, ingest completion) starts another run over the same unrecorded
    # objects and re-embeds them concurrently. Serialize runs: a later caller waits, then sees the
    # recorded checkpoint instead of redoing the work. Timeouts and the checkpoint rule are unchanged.
    pipeline_run_lock = threading.Lock()

    def _run_pipeline(**kwargs: Any) -> Any:
        with pipeline_run_lock:
            return pipeline.run(**kwargs)

    # Initialize retrievers
    kw_retriever = KeywordRetriever()
    ft_retriever = FullTextRetriever()
    embedding_backend = vector_embedding_backend
    if embedding_backend is None and VECTOR_EMBEDDING_ENABLED and retrieval_backend is None:
        from .local_embeddings import LocalEmbeddingEngine
        embedding_backend = LocalEmbeddingEngine()
    sem_retriever = SemanticRetriever(embedding_backend=embedding_backend)
    hyb_retriever = HybridRetriever(lexical_retriever=ft_retriever, semantic_retriever=sem_retriever)
    alpha_eng = alpha_engine or StructuredAlphaEngine()

    def _build_gateway(
        repository: InMemoryEvidenceRepository,
        adapter: KeywordIndexAdapter | None = None,
        query_body: "SearchQueryBody | None" = None,
    ) -> SearchGateway:
        served_backend = retrieval_backend
        if retrieval_backend is not None and query_body is not None:
            served_backend = _CapturingBackend(retrieval_backend)
        return SearchGateway(
            repository=repository,
            retriever=kw_retriever,
            full_text_retriever=ft_retriever,
            semantic_retriever=sem_retriever,
            hybrid_retriever=hyb_retriever,
            alpha_engine=alpha_eng,
            index_store=store,
            index_adapter=adapter,
            retrieval_backend=served_backend,
        )

    def capabilities() -> dict[str, Any]:
        result = _build_gateway(durable_repository).get_capabilities()
        if backend_mode == "postgres_pgvector" or retrieval_backend is not None:
            status = retrieval_status()
            available = status.get("status") == "ok"
            for mode in ("keyword", "full_text", "semantic", "hybrid"):
                result[mode] = {
                    "available": available,
                    "ranker_version": f"postgres-{mode}-v1" if available else None,
                }
        return result

    def _materialize_index_state(
        *,
        triggered_by: str = "manual_materialize",
        trigger_ref: str | None = None,
        source_completion: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        _refresh_evidence()
        adapter = KeywordIndexAdapter(
            durable_repository,
            source_watermarks=_source_watermarks(durable_repository),
            adapter_state="materialized",
        )
        state: dict[str, Any] = {
            "materialized_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "triggered_by": triggered_by,
            "trigger_ref": trigger_ref,
            "indexed_object_count": _indexed_object_count(durable_repository),
            "index": adapter.snapshot().to_dict(),
            "evidence_store_path": str(durable_repository.path),
        }
        if source_completion is not None:
            state["source_completion"] = dict(source_completion)
        materialize_store.record_materialize(state)
        return state

    def _source_completion_truth(ingest_run_id: str) -> dict[str, Any]:
        pipeline_store.reload()
        materialize_store.reload()
        runs = [
            run
            for run in pipeline_store.list_runs(limit=pipeline_store.max_retention)
            if run.trigger_ref == ingest_run_id
        ]
        latest = runs[-1] if runs else None
        materialized = materialize_store.get_last()
        materialized_trigger_ref = materialized.get("trigger_ref") if materialized else None
        freshness = pipeline.freshness_status()
        index_refreshed = latest is not None
        materialized_matches_completion = bool(materialized and materialized_trigger_ref == ingest_run_id)
        return {
            "schema_version": "source_search_completion_truth.v1",
            "ingest_run_id": ingest_run_id,
            "status": "refreshed" if index_refreshed else "missing_refresh",
            "index_refreshed": index_refreshed,
            "pipeline_run_id": latest.pipeline_run_id if latest else None,
            "pipeline_triggered_by": latest.triggered_by if latest else None,
            "pipeline_indexed_at": latest.indexed_at if latest else None,
            "pipeline_indexed_count": latest.indexed_count if latest else None,
            "freshness_status": freshness.get("status"),
            "freshness_within_sla": bool(freshness.get("within_sla")),
            "materialized": bool(materialized),
            "materialized_at": materialized.get("materialized_at") if materialized else None,
            "materialized_trigger_ref": materialized_trigger_ref,
            "materialized_matches_completion": materialized_matches_completion,
        }

    register_fastapi_health_routes(
        app,
        "pantheon-search",
        dependencies=lambda: {
            "source_search_posture": PRODUCTION_POSTURE.to_dict(),
            "retrieval": retrieval_status(),
        },
        metrics=lambda: {
            "snapshot_count": len(store.list_snapshots()),
            "indexed_object_count": _indexed_object_count(durable_repository),
            "pipeline_run_count": pipeline_store.count_runs(),
            "posture_alert_count": PRODUCTION_POSTURE.alert_count(),
        },
        details=lambda: {
            "index_store_path": str(store.path),
            "evidence_store_path": str(durable_repository.path),
            "pipeline_store_path": str(pipeline_store.path),
            "pipeline_retention_runs": pipeline_store.max_retention,
            "freshness_sla_seconds": sla_seconds,
            "source_search_posture": PRODUCTION_POSTURE.to_dict(),
        },
    )

    @app.get("/health")
    def health() -> dict[str, Any]:
        # Never loads: reports what is already in memory.
        return {
            "status": retrieval_status()["status"],
            "service": "pantheon-search",
            "index_store_path": str(store.path),
            "evidence_store_path": str(durable_repository.path),
            "snapshot_count": len(store.list_snapshots()),
            "indexed_object_count": _indexed_object_count(durable_repository),
            "pipeline_run_count": pipeline_store.count_runs(),
            "pipeline_retention_runs": pipeline_store.max_retention,
            "freshness_sla_seconds": sla_seconds,
            "durable_index_only": durable_only,
            "retrieval": retrieval_status(),
            "capabilities": capabilities(),
            "source_search_posture": PRODUCTION_POSTURE.to_dict(),
            "posture_alert_count": PRODUCTION_POSTURE.alert_count(),
        }

    @app.get("/api/search/capabilities")
    def search_capabilities() -> dict[str, Any]:
        """Report retrieval mode capabilities honestly."""
        return capabilities()

    @app.post("/api/search/index/refresh")
    def refresh_index(
        body: IndexRefreshBody | None = Body(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Trigger incremental (or full) index refresh from current evidence repository."""
        _authenticate_search_request(authorization, required_roles=_SEARCH_ADMIN_ROLES)
        try:
            triggered_by = (body.triggered_by if body else "manual").strip() or "manual"
            trigger_ref = body.trigger_ref if body else None
            force_full = body.force_full if body else False
            if not pipeline_run_lock.acquire(blocking=False):
                # Single-flight: never start (or queue) a second run; report promptly instead.
                latest = pipeline_store.get_latest()
                return {
                    "status": "in_progress",
                    "detail": "an index refresh is already running; this call did not start another",
                    "pipeline_snapshot": latest.to_dict() if latest else None,
                }
            try:
                snapshot = pipeline.run(
                    triggered_by=triggered_by,
                    trigger_ref=trigger_ref,
                    force_full=force_full,
                )
            finally:
                pipeline_run_lock.release()
            return {"status": "completed", "pipeline_snapshot": snapshot.to_dict()}
        except EvidenceValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except SearchCapabilityUnavailableError as exc:
            # Observable failed tick: no checkpoint was recorded; the scheduler sees HTTP 503 + reason.
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/search/index/freshness")
    def index_freshness() -> dict[str, Any]:
        """Query index freshness SLA status."""
        pipeline_store.reload()
        return pipeline.freshness_status()

    @app.get("/api/search/index/pipeline-runs")
    def list_pipeline_runs(limit: int = 50) -> dict[str, Any]:
        """List recent pipeline run snapshots."""
        pipeline_store.reload()
        runs = pipeline_store.list_runs(limit=min(max(limit, 1), 200))
        return {
            "runs": [r.to_dict() for r in reversed(runs)],
            "total": pipeline_store.count_runs(),
            "retention_runs": pipeline_store.max_retention,
        }

    @app.post("/api/search/index/source-completions")
    def record_source_completion(
        body: SourceCompletionBody,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Record source ingest completion and reconcile search freshness/materialization truth."""
        _authenticate_search_request(authorization, required_roles=_SEARCH_ADMIN_ROLES)
        ingest_run_id = body.ingest_run_id.strip()
        if not ingest_run_id:
            raise HTTPException(status_code=400, detail="ingest_run_id is required")
        completion = {
            "schema_version": "source_ingest_completion.v1",
            "ingest_run_id": ingest_run_id,
            "connector_id": body.connector_id,
            "source_type": body.source_type,
            "trace_id": body.trace_id,
            "normalized_count": body.normalized_count,
            "source_ids": list(body.source_ids),
            "evidence_bundle_id": body.evidence_bundle_id,
            "knowledge_object_ids": list(body.knowledge_object_ids),
        }
        try:
            snapshot = _run_pipeline(
                triggered_by="ingest_completion",
                trigger_ref=ingest_run_id,
                force_full=body.force_full,
            )
            freshness = pipeline.freshness_status()
            materialized = (
                _materialize_index_state(
                    triggered_by="ingest_completion",
                    trigger_ref=ingest_run_id,
                    source_completion=completion,
                )
                if body.materialize
                else None
            )
            return {
                "schema_version": "source_search_completion_refresh.v1",
                "completion": completion,
                "pipeline_snapshot": snapshot.to_dict(),
                "freshness": freshness,
                "materialized_index": materialized,
                "truth": _source_completion_truth(ingest_run_id),
            }
        except EvidenceValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except SearchCapabilityUnavailableError as exc:
            # Reason-preserving failure; pipeline records no checkpoint when indexing fails.
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/search/index/source-completions/{ingest_run_id}")
    def get_source_completion_truth(ingest_run_id: str) -> dict[str, Any]:
        """Replay source-to-search refresh truth for a completed ingest run."""
        ingest_run_id = ingest_run_id.strip()
        if not ingest_run_id:
            raise HTTPException(status_code=400, detail="ingest_run_id is required")
        return {"truth": _source_completion_truth(ingest_run_id)}

    @app.post("/api/search/index/reload")
    def reload_index(
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _authenticate_search_request(authorization, required_roles=_SEARCH_ADMIN_ROLES)
        try:
            durable_repository.reload()
            adapter = KeywordIndexAdapter(
                durable_repository,
                source_watermarks=_source_watermarks(durable_repository),
                adapter_state="durable",
            )
            return {
                "index": adapter.snapshot().to_dict(),
                "evidence_store_path": str(durable_repository.path),
                "indexed_object_count": _indexed_object_count(durable_repository),
            }
        except EvidenceValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/search/index/status")
    def index_status() -> dict[str, Any]:
        try:
            # status never triggers a table load; it reports the in-memory view
            adapter = KeywordIndexAdapter(
                durable_repository,
                source_watermarks=_source_watermarks(durable_repository),
                adapter_state="durable",
            )
            return {
                "index": adapter.snapshot().to_dict(),
                "evidence_store_path": str(durable_repository.path),
                "indexed_object_count": _indexed_object_count(durable_repository),
            }
        except EvidenceValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _query_search(
        body: SearchQueryBody,
        *,
        allow_request_documents_compat: bool = False,
        auth_ctx: AuthContext | None = None,
        started: float | None = None,
    ) -> dict[str, Any]:
        # ``started`` is taken by the route before authentication so the logged latency covers the
        # request from authentication to the finished response body (everything but the log write).
        if started is None:
            started = _clock()
        try:
            if activation_error:
                raise SearchCapabilityUnavailableError(activation_error)
            if body.documents:
                if durable_only:
                    raise ValueError(
                        "request documents are not allowed in durable-index-only mode; "
                        "staging and production paths must use the durable evidence index"
                    )
                if not (allow_request_documents_compat or body.allow_request_documents_compat):
                    raise ValueError(
                        "request documents are compatibility-only; use "
                        "allow_request_documents_compat=true or /api/search/query/request-documents-compat"
                    )
                repository = _repository_from_documents(body.documents)
                # The request's own in-memory documents: a bounded, local summary (no database).
                index_adapter: KeywordIndexAdapter | None = KeywordIndexAdapter(
                    repository,
                    source_watermarks=_source_watermarks(repository),
                    adapter_state="request_documents_compat",
                )
            else:
                _refresh_evidence()
                repository = durable_repository
                # No whole-table summary on the query path: the diagnostic field is read from the
                # last recorded materialize snapshot below.
                index_adapter = None
            context = _resolve_search_access_context(body, auth_ctx)

            request = SearchRequest(
                schema_version=body.schema_version,
                request_id=body.request_id,
                query=body.query,
                retrieval_mode=body.retrieval_mode or ("hybrid" if retrieval_backend is not None else "keyword"),
                actor_ref=context.actor_ref,
                persona_id=context.persona_id,
                workspace_id=context.workspace_id,
                role_refs=context.role_refs,
                source_types=body.source_types,
                environment=context.environment,
                purpose=body.purpose,
                time_window=body.time_window,
                filters=body.filters,
                structured_alpha=body.structured_alpha,
                top_k=body.top_k,
                require_citations=body.require_citations,
                trace_id=body.trace_id,
                filters_applied=body.filters_applied,
                keyword_terms=body.keyword_terms or (),
            )

            gateway = _build_gateway(repository, adapter=index_adapter, query_body=body)
            response = gateway.search(request, context)
            snapshot = store.get_snapshot(response.request_id)
            payload = {
                **response.to_dict(),
                "retrieval_backend": "postgres_pgvector" if retrieval_backend is not None else "jsonl",
                "capabilities": capabilities(),
                "index_adapter": (
                    index_adapter.snapshot().to_dict()
                    if index_adapter is not None
                    else recorded_index_adapter_view(materialize_store.get_last(), adapter_state="durable")
                ),
                "index_snapshot": snapshot.to_dict() if snapshot else None,
            }
            if isinstance(gateway.retrieval_backend, _CapturingBackend):
                # The body is finished: the log write is the only work left out of the latency.
                _record_served_query(retrieval_backend, gateway.retrieval_backend, request, response, context, body,
                                     (_clock() - started) * 1000.0)
            return payload
        except QueryCanceled as exc:
            # Both retrieval and the evidence point reads use the same read budget.
            raise HTTPException(status_code=504, detail="search_timeout") from exc
        except SearchCapabilityUnavailableError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except (EvidenceValidationError, SearchPolicyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/search/query")
    def query_search(
        body: SearchQueryBody,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        started = _clock()
        auth_ctx = _authenticate_search_request(authorization, required_roles=_SEARCH_READ_ROLES)
        return _query_search(body, auth_ctx=auth_ctx, started=started)

    @app.post("/api/search/v2/query")
    def query_search_v2(
        body: SearchQueryBody,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        started = _clock()
        auth_ctx = _authenticate_search_request(authorization, required_roles=_SEARCH_READ_ROLES)
        return _query_search(body, auth_ctx=auth_ctx, started=started)

    @app.post("/api/search/v2/citations/resolve")
    def resolve_citation(
        body: CitationResolveBody,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Exact bounded per-tenant citation eligibility check without ranking or logging."""
        auth_ctx = _authenticate_search_request(authorization, required_roles=_SEARCH_READ_ROLES)
        # Validate caller request/policy before touching the evidence repository so
        # owner-read parsing errors can never be echoed as HTTP 400 details.
        try:
            context = _resolve_search_access_context(body, auth_ctx)
            request = CitationResolutionRequest(
                schema_version=body.schema_version,
                request_id=body.request_id,
                trace_id=body.trace_id,
                knowledge_object_id=body.knowledge_object_id,
                evidence_bundle_id=body.evidence_bundle_id,
                actor_ref=context.actor_ref,
                persona_id=context.persona_id,
                workspace_id=context.workspace_id,
                role_refs=context.role_refs,
                environment=context.environment,
                purpose=body.purpose,
                source_types=body.source_types,
                filters=body.filters,
                require_citations=body.require_citations,
                shared_visibility_only=body.shared_visibility_only,
            )
        except HTTPException:
            raise
        except (SearchPolicyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            _refresh_evidence()
            gateway = _build_gateway(durable_repository)
            return gateway.resolve_citation(request, context).to_dict()
        except QueryCanceled as exc:
            raise HTTPException(status_code=504, detail="search_timeout") from exc
        except Exception as exc:
            raise HTTPException(status_code=503, detail="search_evidence_repository_unavailable") from exc

    @app.post("/api/search/v2/alpha-query")
    def query_structured_alpha(
        body: StructuredAlphaQueryBody,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Execute a constrained structured alpha rule query."""
        auth_ctx = _authenticate_search_request(authorization, required_roles=_SEARCH_READ_ROLES)
        try:
            alpha_query = StructuredAlphaQuery(
                schema_version=body.schema_version,
                dataset_ref=body.dataset_ref,
                universe=body.universe,
                as_of=body.as_of,
                rule=body.rule,
                sort=body.sort,
                limit=body.limit,
            )
            context = _resolve_search_access_context(body, auth_ctx)

            request = SearchRequest(
                schema_version="governed_search_request.v2",
                request_id=body.request_id,
                query="",
                retrieval_mode="structured_alpha",
                actor_ref=context.actor_ref,
                persona_id=context.persona_id,
                workspace_id=context.workspace_id,
                role_refs=context.role_refs,
                environment=context.environment,
                structured_alpha=alpha_query.to_dict(),
                top_k=body.limit,
                trace_id=body.trace_id,
            )
            gateway = _build_gateway(durable_repository)
            response = gateway.search(request, context)
            snapshot = store.get_snapshot(response.request_id)
            return {
                **response.to_dict(),
                "index_snapshot": snapshot.to_dict() if snapshot else None,
            }
        except SearchCapabilityUnavailableError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except (EvidenceValidationError, SearchPolicyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/search/query/request-documents-compat")
    def query_search_request_documents_compat(
        body: SearchQueryBody,
        response: Response,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        started = _clock()
        auth_ctx = _authenticate_search_request(authorization, required_roles=_SEARCH_READ_ROLES)
        response.headers["Deprecation"] = "true"
        response.headers["X-Search-Path"] = "request_documents_compat"
        return _query_search(body, allow_request_documents_compat=True, auth_ctx=auth_ctx, started=started)

    @app.get("/api/search/snapshots/{request_id}")
    def get_snapshot(request_id: str) -> dict[str, Any]:
        store.reload()
        snapshot = store.get_snapshot(request_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="search snapshot not found")
        return {"snapshot": snapshot.to_dict()}

    @app.post("/api/search/index/materialize")
    def materialize_index(
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _authenticate_search_request(authorization, required_roles=_SEARCH_ADMIN_ROLES)
        try:
            return _materialize_index_state()
        except EvidenceValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/search/index/materialize")
    def get_materialized_index() -> dict[str, Any]:
        materialize_store.reload()
        state = materialize_store.get_last()
        if state is None:
            raise HTTPException(status_code=404, detail="no materialized index found")
        return state

    return app


class _LazyApp:
    def __init__(self) -> None:
        self._app: FastAPI | None = None

    def _get_app(self) -> FastAPI:
        if self._app is None:
            self._app = create_app()
        return self._app

    def __getattr__(self, name: str) -> Any:
        return getattr(self._get_app(), name)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> Any:
        return await self._get_app()(scope, receive, send)


app = _LazyApp()
