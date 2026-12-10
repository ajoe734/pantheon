"""Search request, access context, and pre-retrieval policy filtering."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence
from uuid import uuid4

from services.knowledge.evidence.models import EvidenceBundle, EvidenceItem, KnowledgeObject


class SearchPolicyError(ValueError):
    """Raised when a search request violates governed-search policy."""


class SearchCapabilityUnavailableError(SearchPolicyError):
    """Raised when a requested search retrieval mode or capability is unavailable."""


# Database statement limits (milliseconds).
#
# Query reads (the retrieval SQL of one search and the evidence point reads that validate its hits)
# are cut off at QUERY_READ_STATEMENT_TIMEOUT_MS, set with SET LOCAL inside the read transaction so
# the shared connection option is not changed. Index writes and every other statement keep the
# connection-level INDEX_WRITE_STATEMENT_TIMEOUT_MS they had before.
#
# Ordering the limit against the other budgets of one case-file Search call:
#   gateway refill budget (5 s)  <  query statement limit (6 s)  <  case-file client limit (8 s,
#   PANTHEON_CASE_FILE_SEARCH_TIMEOUT_SECONDS default; the client clamps it to 1..15 s).
# The first backend search is not bounded by the refill budget, so it may use up to this limit and
# still leave 2 s of the default client limit for the query embedding, hit validation and the
# response; the refill budget only decides whether an additional backend round is started. A
# statement that outlives its caller is cancelled by the database instead of running on for up to
# 10 s. An operator who lowers PANTHEON_CASE_FILE_SEARCH_TIMEOUT_SECONDS below 6 s must lower this
# constant with it; the contract test in test_query_path_statements.py pins the default ordering.
QUERY_READ_STATEMENT_TIMEOUT_MS = 6000
INDEX_WRITE_STATEMENT_TIMEOUT_MS = 10000

# Optional keyword leg terms of a v2 query (any one term must match).
KEYWORD_TERMS_MAX_COUNT = 16
KEYWORD_TERM_MAX_CHARS = 64

# Test-origin provenance. Records written by the L12 deployed E2E (or another
# probe connector) are not product evidence. The rule reads only provenance the
# stored rows already carry: connector id, content ref, bundle/item metadata.
E2E_CONNECTOR_ID_PREFIXES = ("conn-l12-e2e-", "hosted-all12-")
E2E_CONTENT_REF_PREFIXES = ("urn:pantheon:l12-e2e:",)
E2E_METADATA_KEYS = ("e2e_task_id", "e2e_run_token")
E2E_PROVIDER_MARKER = "l12 deployed e2e"
E2E_DATA_ORIGINS = frozenset({"test", "fixture", "synthetic"})
# Only this purpose may opt in; shared case-file composers use other purposes.
E2E_OPT_IN_PURPOSE = "l12_e2e_readback"
# Index-projection metadata key written ONLY by the Search index pipeline from
# is_test_origin_record(ko, evidence_item, bundle) so upstream-only markers on
# EvidenceItem or EvidenceBundle are also excluded in PostgreSQL before LIMIT.
INDEX_TEST_ORIGIN_METADATA_KEY = "_index_test_origin"

# Named collector license category whose source owner policy permits internal
# research/search_index/experiment only (never open/public, redistribution_allowed=False).
COLLECTOR_RESEARCH_LICENSE_SCOPE = "collector_public_web"
INTERNAL_RESEARCH_PURPOSES = frozenset({"research", "decision_case_file", "experiment"})
_EXTERNAL_AUDIENCE_ROLE_PREFIXES = ("external", "agora_external", "guest", "public")


def extract_record_entitlement_tags(
    knowledge_object: KnowledgeObject,
    evidence_item: EvidenceItem | None = None,
    bundle: EvidenceBundle | None = None,
) -> set[str]:
    """Return explicit source-owner entitlement_tags across bundle and metadata layers.

    Only explicit ``entitlement_tags`` fields are treated as access rights
    (Source SD §8.3 / SA-16 §13.1); classification/taxonomy metadata such as
    ``tags``, ``license_policy.tags``, ``source_class``, or
    ``official_reference_truth`` are not entitlement requirements.
    """
    tags: set[str] = set()
    bundle_tags = getattr(bundle, "entitlement_tags", None)
    if bundle_tags:
        tags.update(_strings(bundle_tags))
    for meta in (
        dict(knowledge_object.metadata or {}),
        dict(getattr(evidence_item, "metadata", None) or {}),
        dict(getattr(bundle, "metadata", None) or {}),
    ):
        raw = meta.get("entitlement_tags")
        if raw in (None, "", [], ()):
            continue
        if isinstance(raw, str):
            tags.update(_strings([raw]))
        elif isinstance(raw, (list, tuple, set)):
            tags.update(_strings(list(raw)))
        else:
            tags.update(_strings([str(raw)]))
    return tags


def _is_external_audience_role(role: str) -> bool:
    norm = str(role or "").strip().lower()
    if not norm:
        return False
    if norm.startswith(_EXTERNAL_AUDIENCE_ROLE_PREFIXES):
        return True
    tokens = norm.replace("-", "_").split("_")
    return "external" in tokens


def _check_source_license_policy(
    knowledge_object: KnowledgeObject,
    evidence_item: EvidenceItem | None,
    bundle: EvidenceBundle | None,
    *,
    purpose: str | None,
    role_refs: Sequence[str],
    require_citations: bool,
) -> tuple[bool, str | None]:
    """Enforce recorded source license_policy (allowed_use, redistribution, attribution, audience)."""
    layers = (
        dict(knowledge_object.metadata or {}),
        dict(getattr(evidence_item, "metadata", None) or {}),
        dict(getattr(bundle, "metadata", None) or {}),
    )
    eff_purpose = str(purpose or "research").strip().lower() or "research"

    # 1. allowed_use vs purpose
    for meta in layers:
        policy = meta.get("license_policy") if isinstance(meta.get("license_policy"), Mapping) else {}
        for raw_uses in (meta.get("allowed_use"), policy.get("allowed_use")):
            if raw_uses in (None, "", [], ()):
                continue
            uses = {
                u.lower()
                for u in _strings(raw_uses if isinstance(raw_uses, (list, tuple, set)) else [str(raw_uses)])
            }
            if not uses:
                continue
            if eff_purpose == "decision_case_file":
                allowed = "research" in uses or "decision_case_file" in uses
            else:
                allowed = eff_purpose in uses
            if not allowed:
                return False, "license_use"

    # 2. redistribution_allowed=False and collector_public_web stay internal research only
    redistribution_forbidden = any(
        meta.get("redistribution_allowed") is False
        or (
            isinstance(meta.get("license_policy"), Mapping)
            and meta["license_policy"].get("redistribution_allowed") is False
        )
        for meta in layers
    )
    is_collector_research = any(
        str(raw or "").strip() == COLLECTOR_RESEARCH_LICENSE_SCOPE
        for raw in (knowledge_object.license_scope, getattr(bundle, "license_scope", None))
    )
    if redistribution_forbidden or is_collector_research:
        if eff_purpose not in INTERNAL_RESEARCH_PURPOSES:
            return False, "redistribution_forbidden"
        if any(_is_external_audience_role(role) for role in role_refs):
            return False, "redistribution_forbidden"

    # 3. attribution_required demands citations and non-empty recorded attribution
    attribution_req = any(
        meta.get("attribution_required") is True
        or (
            isinstance(meta.get("license_policy"), Mapping)
            and meta["license_policy"].get("attribution_required") is True
        )
        for meta in layers
    )
    if attribution_req:
        if not require_citations:
            return False, "attribution_required"
        has_attribution = any(
            str(meta.get("attribution") or meta.get("attribution_text") or "").strip()
            for meta in layers
        )
        if not has_attribution:
            return False, "attribution_required"

    return True, None


def is_test_origin_record(
    knowledge_object: KnowledgeObject,
    evidence_item: EvidenceItem | None = None,
    bundle: EvidenceBundle | None = None,
) -> bool:
    """True when recorded provenance marks the record as E2E/probe written."""
    layers = [
        dict(knowledge_object.metadata or {}),
        dict(getattr(evidence_item, "metadata", None) or {}),
        dict(getattr(bundle, "metadata", None) or {}),
    ]
    for meta in layers:
        connector_id = str(meta.get("connector_id") or "").strip()
        if connector_id.startswith(E2E_CONNECTOR_ID_PREFIXES):
            return True
        for ref_key in ("content_ref", "canonical_url"):
            if str(meta.get(ref_key) or "").strip().startswith(E2E_CONTENT_REF_PREFIXES):
                return True
        if any(meta.get(key) for key in E2E_METADATA_KEYS):
            return True
        if E2E_PROVIDER_MARKER in str(meta.get("provider") or "").lower():
            return True
        if meta.get("is_test") is True or meta.get("test_only") is True:
            return True
        if str(meta.get("data_origin") or "").strip().lower() in E2E_DATA_ORIGINS:
            return True
    for ref in (getattr(evidence_item, "content_ref", None),):
        if str(ref or "").startswith(E2E_CONTENT_REF_PREFIXES):
            return True
    return False


def is_private_visibility_record(
    knowledge_object: KnowledgeObject,
    evidence_item: EvidenceItem | None = None,
    bundle: EvidenceBundle | None = None,
) -> bool:
    """True when recorded visibility metadata marks any evidence layer private."""
    layers = (
        dict(knowledge_object.metadata or {}),
        dict(getattr(evidence_item, "metadata", None) or {}),
        dict(getattr(bundle, "metadata", None) or {}),
    )
    for meta in layers:
        if (
            meta.get("private") is True
            or str(meta.get("visibility") or "").strip().lower() == "private"
            or str(meta.get("memory_layer") or "").strip().lower() == "persona_private"
            or str(meta.get("relevance_scope") or "").strip().lower() == "persona_private"
        ):
            return True
    return False


RETRIEVAL_MODES = ("keyword", "full_text", "semantic", "hybrid", "structured_alpha")


def _strings(values: Sequence[str] | None) -> tuple[str, ...]:
    return tuple(str(value).strip() for value in (values or ()) if str(value).strip())


def _parse_iso_datetime(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def _format_iso(dt: datetime | str | None) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        parsed = _parse_iso_datetime(dt)
        return parsed.replace(microsecond=0).isoformat().replace("+00:00", "Z") if parsed else dt
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class SearchFilters:
    source_types: tuple[str, ...] = field(default_factory=tuple)
    license_scopes: tuple[str, ...] = field(default_factory=tuple)
    sensitivity: tuple[str, ...] = field(default_factory=tuple)
    capital_pool_scope: tuple[str, ...] = field(default_factory=tuple)
    event_time_gte: str | None = None
    event_time_lte: str | None = None
    available_time_lte: str | None = None
    asset_class: tuple[str, ...] = field(default_factory=tuple)
    strategy_id: str | None = None
    include_test_origin: bool = False
    shared_visibility_only: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_types", _strings(self.source_types))
        object.__setattr__(self, "license_scopes", _strings(self.license_scopes))
        object.__setattr__(self, "sensitivity", _strings(self.sensitivity))
        object.__setattr__(self, "capital_pool_scope", _strings(self.capital_pool_scope))
        object.__setattr__(self, "asset_class", _strings(self.asset_class))
        if self.event_time_gte is not None:
            object.__setattr__(self, "event_time_gte", _format_iso(self.event_time_gte))
        if self.event_time_lte is not None:
            object.__setattr__(self, "event_time_lte", _format_iso(self.event_time_lte))
        if self.available_time_lte is not None:
            object.__setattr__(self, "available_time_lte", _format_iso(self.available_time_lte))
        if self.strategy_id is not None:
            object.__setattr__(self, "strategy_id", str(self.strategy_id).strip() or None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_types": list(self.source_types),
            "license_scopes": list(self.license_scopes),
            "sensitivity": list(self.sensitivity),
            "capital_pool_scope": list(self.capital_pool_scope),
            "event_time_gte": self.event_time_gte,
            "event_time_lte": self.event_time_lte,
            "available_time_lte": self.available_time_lte,
            "asset_class": list(self.asset_class),
            "strategy_id": self.strategy_id,
            "include_test_origin": bool(self.include_test_origin),
            "shared_visibility_only": bool(self.shared_visibility_only),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "SearchFilters":
        if not data:
            return cls()
        return cls(
            source_types=_strings(data.get("source_types")),
            license_scopes=_strings(data.get("license_scopes")),
            sensitivity=_strings(data.get("sensitivity")),
            capital_pool_scope=_strings(data.get("capital_pool_scope")),
            event_time_gte=data.get("event_time_gte"),
            event_time_lte=data.get("event_time_lte"),
            available_time_lte=data.get("available_time_lte"),
            asset_class=_strings(data.get("asset_class")),
            strategy_id=data.get("strategy_id"),
            include_test_origin=data.get("include_test_origin") is True,
            shared_visibility_only=data.get("shared_visibility_only") is True,
        )


@dataclass(frozen=True)
class CitationResolutionRequest:
    knowledge_object_id: str
    evidence_bundle_id: str
    request_id: str = field(default_factory=lambda: f"cite-{uuid4().hex[:12]}")
    schema_version: str = "governed_search_citation_request.v1"
    actor_ref: str | None = None
    persona_id: str | None = None
    workspace_id: str | None = None
    role_refs: Sequence[str] = field(default_factory=lambda: ("researcher",))
    environment: str = "paper"
    purpose: str = "decision_case_file"
    source_types: Sequence[str] = field(default_factory=tuple)
    filters: SearchFilters | Mapping[str, Any] | None = None
    require_citations: bool = True
    shared_visibility_only: bool = True
    trace_id: str = field(default_factory=lambda: f"trace-cite-{uuid4().hex[:12]}")

    def __post_init__(self) -> None:
        ko_id = str(self.knowledge_object_id or "").strip()
        bundle_id = str(self.evidence_bundle_id or "").strip()
        if not ko_id or len(ko_id) > 256:
            raise SearchPolicyError("knowledge_object_id must be 1..256 non-blank characters")
        if not bundle_id or len(bundle_id) > 256:
            raise SearchPolicyError("evidence_bundle_id must be 1..256 non-blank characters")
        object.__setattr__(self, "knowledge_object_id", ko_id)
        object.__setattr__(self, "evidence_bundle_id", bundle_id)
        object.__setattr__(self, "role_refs", _strings(self.role_refs) or ("researcher",))
        object.__setattr__(self, "source_types", _strings(self.source_types))

        base_filter_dict: dict[str, Any] = {}
        if isinstance(self.filters, SearchFilters):
            base_filter_dict = self.filters.to_dict()
        elif isinstance(self.filters, Mapping):
            base_filter_dict = dict(self.filters)

        if self.source_types and not base_filter_dict.get("source_types"):
            base_filter_dict["source_types"] = list(self.source_types)
        if self.shared_visibility_only:
            base_filter_dict["shared_visibility_only"] = True
        if str(self.purpose or "").strip() != E2E_OPT_IN_PURPOSE:
            base_filter_dict["include_test_origin"] = False

        resolved_filters = SearchFilters.from_dict(base_filter_dict)
        object.__setattr__(self, "filters", resolved_filters)
        if resolved_filters.source_types and not self.source_types:
            object.__setattr__(self, "source_types", resolved_filters.source_types)


def _validated_keyword_terms(terms: Sequence[str] | None) -> tuple[str, ...]:
    """Bound the optional keyword_terms list; refuse (SearchPolicyError -> HTTP 400) instead of truncating."""
    if terms is None:
        return ()
    if isinstance(terms, str) or not isinstance(terms, (list, tuple)):
        raise SearchPolicyError("keyword_terms must be a list of strings")
    if len(terms) > KEYWORD_TERMS_MAX_COUNT:
        raise SearchPolicyError(f"keyword_terms accepts at most {KEYWORD_TERMS_MAX_COUNT} terms")
    cleaned: list[str] = []
    for term in terms:
        if not isinstance(term, str):
            raise SearchPolicyError("keyword_terms must be a list of strings")
        term = term.strip()
        if len(term) > KEYWORD_TERM_MAX_CHARS:
            raise SearchPolicyError(f"keyword_terms terms are limited to {KEYWORD_TERM_MAX_CHARS} characters")
        if term and term not in cleaned:
            cleaned.append(term)
    return tuple(cleaned)


@dataclass(frozen=True)
class SearchRequest:
    query: str = ""
    request_id: str = field(default_factory=lambda: f"search-{uuid4().hex[:12]}")
    schema_version: str = "governed_search_request.v2"
    retrieval_mode: str = "keyword"
    actor_ref: str | None = None
    persona_id: str | None = None
    workspace_id: str | None = None
    role_refs: Sequence[str] = field(default_factory=lambda: ("researcher",))
    environment: str = "paper"
    purpose: str = "research"
    source_types: Sequence[str] = field(default_factory=tuple)
    time_window: Mapping[str, Any] | None = None
    filters: SearchFilters | Mapping[str, Any] | None = None
    structured_alpha: Mapping[str, Any] | None = None
    top_k: int = 10
    require_citations: bool = True
    trace_id: str = field(default_factory=lambda: f"trace-search-{uuid4().hex[:12]}")
    filters_applied: Mapping[str, Any] = field(default_factory=dict)
    # Optional: the keyword leg matches rows containing ANY one of these terms (each segmented with
    # the index segmentation); the vector leg still uses ``query``. Empty means "use query".
    keyword_terms: Sequence[str] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        mode = str(self.retrieval_mode or "keyword").strip().lower()
        if mode not in RETRIEVAL_MODES:
            raise SearchPolicyError(f"Invalid retrieval_mode '{mode}'; must be one of {RETRIEVAL_MODES}")
        object.__setattr__(self, "retrieval_mode", mode)

        if mode == "structured_alpha":
            if self.structured_alpha is None:
                raise SearchPolicyError("structured_alpha AST is required when retrieval_mode is 'structured_alpha'")
        else:
            if not str(self.query or "").strip():
                raise SearchPolicyError("query is required")

        if int(self.top_k) <= 0 or int(self.top_k) > 100:
            raise SearchPolicyError("top_k must be between 1 and 100")

        object.__setattr__(self, "keyword_terms", _validated_keyword_terms(self.keyword_terms))
        object.__setattr__(self, "query", str(self.query or "").strip())
        object.__setattr__(self, "top_k", int(self.top_k))
        object.__setattr__(self, "role_refs", _strings(self.role_refs) or ("researcher",))
        object.__setattr__(self, "source_types", _strings(self.source_types))
        object.__setattr__(self, "filters_applied", dict(self.filters_applied or {}))

        # Reconcile filters and time_window
        event_gte = None
        event_lte = None
        if self.time_window is not None:
            if not isinstance(self.time_window, Mapping):
                raise SearchPolicyError("Ambiguous or invalid time_window in search request; explicit event bounds required")
            if self.time_window:
                allowed_keys = {
                    "event_time_gte", "event_time_lte",
                    "start", "end",
                    "from", "to",
                    "gte", "lte",
                    "since", "until",
                }
                for k in self.time_window.keys():
                    if k not in allowed_keys:
                        raise SearchPolicyError(
                            f"Ambiguous or invalid time_window key '{k}' in search request; explicit event bounds required"
                        )
                raw_start = (
                    self.time_window.get("event_time_gte")
                    or self.time_window.get("start")
                    or self.time_window.get("from")
                    or self.time_window.get("gte")
                    or self.time_window.get("since")
                )
                raw_end = (
                    self.time_window.get("event_time_lte")
                    or self.time_window.get("end")
                    or self.time_window.get("to")
                    or self.time_window.get("lte")
                    or self.time_window.get("until")
                )
                if raw_start is not None:
                    parsed_start = _parse_iso_datetime(raw_start)
                    if parsed_start is None:
                        raise SearchPolicyError("Ambiguous or invalid time_window in search request; explicit event bounds required")
                    event_gte = _format_iso(parsed_start)
                if raw_end is not None:
                    parsed_end = _parse_iso_datetime(raw_end)
                    if parsed_end is None:
                        raise SearchPolicyError("Ambiguous or invalid time_window in search request; explicit event bounds required")
                    event_lte = _format_iso(parsed_end)

        base_filter_dict: dict[str, Any] = {}
        if isinstance(self.filters, SearchFilters):
            base_filter_dict = self.filters.to_dict()
        elif isinstance(self.filters, Mapping):
            base_filter_dict = dict(self.filters)

        # Merge source_types if not already in filters
        if self.source_types and not base_filter_dict.get("source_types"):
            base_filter_dict["source_types"] = list(self.source_types)

        # Override or merge event bounds from time_window translation
        if event_gte is not None:
            base_filter_dict["event_time_gte"] = event_gte
        if event_lte is not None:
            base_filter_dict["event_time_lte"] = event_lte

        # Test-origin opt-in is only honoured for the E2E readback purpose; every
        # other purpose (including decision_case_file) has it forced off.
        if str(self.purpose or "").strip() != E2E_OPT_IN_PURPOSE:
            base_filter_dict["include_test_origin"] = False

        resolved_filters = SearchFilters.from_dict(base_filter_dict)
        object.__setattr__(self, "filters", resolved_filters)
        if resolved_filters.source_types and not self.source_types:
            object.__setattr__(self, "source_types", resolved_filters.source_types)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "request_id": self.request_id,
            "query": self.query,
            "retrieval_mode": self.retrieval_mode,
            "actor_ref": self.actor_ref,
            "persona_id": self.persona_id,
            "workspace_id": self.workspace_id,
            "role_refs": list(self.role_refs),
            "environment": self.environment,
            "purpose": self.purpose,
            "source_types": list(self.source_types),
            "time_window": dict(self.time_window or {}),
            "filters": self.filters.to_dict() if isinstance(self.filters, SearchFilters) else dict(self.filters or {}),
            "structured_alpha": dict(self.structured_alpha) if self.structured_alpha is not None else None,
            "top_k": self.top_k,
            "require_citations": self.require_citations,
            "trace_id": self.trace_id,
            "filters_applied": dict(self.filters_applied),
            **({"keyword_terms": list(self.keyword_terms)} if self.keyword_terms else {}),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SearchRequest":
        filters_data = data.get("filters")
        return cls(
            schema_version=str(data.get("schema_version") or "governed_search_request.v2"),
            request_id=str(data.get("request_id") or f"search-{uuid4().hex[:12]}"),
            query=str(data.get("query") or ""),
            retrieval_mode=str(data.get("retrieval_mode") or "keyword"),
            actor_ref=data.get("actor_ref"),
            persona_id=data.get("persona_id"),
            workspace_id=data.get("workspace_id"),
            role_refs=list(data.get("role_refs") or ("researcher",)),
            environment=str(data.get("environment") or "paper"),
            purpose=str(data.get("purpose") or "research"),
            source_types=list(data.get("source_types") or ()),
            time_window=data.get("time_window"),
            filters=SearchFilters.from_dict(filters_data) if isinstance(filters_data, Mapping) else None,
            structured_alpha=data.get("structured_alpha"),
            top_k=int(data.get("top_k") or 10),
            require_citations=bool(data.get("require_citations", True)),
            trace_id=str(data.get("trace_id") or f"trace-search-{uuid4().hex[:12]}"),
            filters_applied=dict(data.get("filters_applied") or {}),
            keyword_terms=list(data.get("keyword_terms") or ()),
        )


@dataclass(frozen=True)
class SearchAccessContext:
    actor_ref: str | None = None
    persona_id: str | None = None
    workspace_id: str | None = None
    role_refs: Sequence[str] = field(default_factory=lambda: ("researcher",))
    environment: str = "paper"
    access_scopes: Sequence[str] = field(default_factory=lambda: ("public",))
    license_scopes: Sequence[str] = field(default_factory=lambda: ("internal", "open"))
    sensitivity_scopes: Sequence[str] = field(default_factory=lambda: ("public", "internal"))
    capital_pool_scopes: Sequence[str] = field(default_factory=tuple)
    entitlements: Sequence[str] = field(default_factory=tuple)
    as_of: datetime | str | None = None
    tenant_id: str = "default"

    def __post_init__(self) -> None:
        object.__setattr__(self, "environment", str(self.environment or "").strip() or "paper")
        object.__setattr__(self, "role_refs", _strings(self.role_refs) or ("researcher",))
        object.__setattr__(self, "access_scopes", _strings(self.access_scopes) or ("public",))
        object.__setattr__(self, "license_scopes", _strings(self.license_scopes) or ("internal", "open"))
        object.__setattr__(self, "sensitivity_scopes", _strings(self.sensitivity_scopes) or ("public", "internal"))
        object.__setattr__(self, "capital_pool_scopes", _strings(self.capital_pool_scopes))
        object.__setattr__(self, "entitlements", _strings(self.entitlements))
        object.__setattr__(self, "tenant_id", str(self.tenant_id or "default").strip() or "default")
        if self.as_of is not None:
            object.__setattr__(self, "as_of", _format_iso(self.as_of))

    def require_persona_workspace(self) -> None:
        if not str(self.persona_id or "").strip() or not str(self.workspace_id or "").strip():
            raise SearchPolicyError("governed search requires persona_id and workspace_id")

    def permits(
        self,
        knowledge_object: KnowledgeObject,
        evidence_item: EvidenceItem | None = None,
        bundle: EvidenceBundle | None = None,
        filters: SearchFilters | None = None,
        now: datetime | None = None,
        require_citations: bool = True,
        require_shared_visibility: bool = False,
        purpose: str | None = None,
    ) -> tuple[bool, str | None]:
        shared_only = bool(require_shared_visibility or (filters and filters.shared_visibility_only))

        # 0. Tenant scope
        metadata = dict(knowledge_object.metadata or {})
        item_metadata = dict(getattr(evidence_item, "metadata", None) or {})
        bundle_metadata = dict(getattr(bundle, "metadata", None) or {})
        layers = (metadata, item_metadata, bundle_metadata)
        for obj, meta in (
            (knowledge_object, metadata),
            (evidence_item, item_metadata),
            (bundle, bundle_metadata),
        ):
            if obj is None:
                continue
            object_tenant = getattr(obj, "tenant_id", None) or meta.get("tenant_id")
            if object_tenant and str(object_tenant).strip() != self.tenant_id:
                return False, "tenant_scope"

        # 1. Environment scope
        object_environments = set(knowledge_object.environment_scope)
        if object_environments and self.environment not in object_environments:
            return False, "environment"

        # 2. Access scope (KnowledgeObject plus upstream EvidenceItem and EvidenceBundle)
        allowed_scopes = set(self.access_scopes)
        for raw_scopes in (
            knowledge_object.access_scope or ("public",),
            getattr(evidence_item, "access_scope", None),
            getattr(bundle, "access_scope", None),
        ):
            if not raw_scopes:
                continue
            scope_set = set(raw_scopes)
            if "public" not in scope_set and scope_set.isdisjoint(allowed_scopes):
                return False, "access_scope"

        # 3. License scope (KnowledgeObject plus upstream EvidenceBundle)
        for raw_license in (
            knowledge_object.license_scope,
            getattr(bundle, "license_scope", None),
        ):
            object_license = str(raw_license or "").strip()
            if object_license:
                if object_license not in set(self.license_scopes):
                    return False, "license_scope"
                if filters and filters.license_scopes and object_license not in set(filters.license_scopes):
                    return False, "license_scope"

        # 3b. Entitlement tags (explicit source-owner rights across EvidenceBundle
        # and metadata layers; distinct from classification/taxonomy tags)
        required_entitlements = extract_record_entitlement_tags(knowledge_object, evidence_item, bundle)
        if required_entitlements and not required_entitlements.issubset(set(self.entitlements)):
            return False, "entitlement"

        # 3c. Source license policy (allowed_use, redistribution, attribution, audience)
        policy_ok, policy_reason = _check_source_license_policy(
            knowledge_object,
            evidence_item,
            bundle,
            purpose=purpose,
            role_refs=self.role_refs,
            require_citations=require_citations,
        )
        if not policy_ok:
            return False, policy_reason

        # 4. Persona scope
        if knowledge_object.persona_scope:
            if shared_only or str(self.persona_id or "") not in set(knowledge_object.persona_scope):
                return False, "persona_scope"

        # 5. Workspace scope
        if knowledge_object.workspace_scope:
            if shared_only or str(self.workspace_id or "") not in set(knowledge_object.workspace_scope):
                return False, "workspace_scope"

        # 5b. Explicit private visibility metadata on any layer
        if shared_only and is_private_visibility_record(knowledge_object, evidence_item, bundle):
            return False, "private_scope"

        # 6. Role scope
        for meta in layers:
            object_roles = meta.get("role_scope") or meta.get("allowed_roles")
            if object_roles:
                role_set = set(_strings(object_roles if isinstance(object_roles, (list, tuple, set)) else [object_roles]))
                if role_set and set(self.role_refs).isdisjoint(role_set):
                    return False, "role_scope"

        # 7. Sensitivity / Data classification (checked before origin/type to avoid existence leaks)
        for meta in layers:
            object_sensitivity = meta.get("sensitivity") or meta.get("data_classification")
            if object_sensitivity:
                sens_str = str(object_sensitivity).strip()
                if self.sensitivity_scopes and sens_str not in set(self.sensitivity_scopes):
                    return False, "sensitivity"
                if filters and filters.sensitivity and sens_str not in set(filters.sensitivity):
                    return False, "sensitivity"

        # 8. Capital pool scope
        for meta in layers:
            object_capital = meta.get("capital_pool_scope") or meta.get("capital_pools") or meta.get("capital_pool")
            if object_capital:
                cap_set = set(_strings(object_capital if isinstance(object_capital, (list, tuple, set)) else [object_capital]))
                if cap_set:
                    if shared_only and (not self.capital_pool_scopes or set(self.capital_pool_scopes).isdisjoint(cap_set)):
                        return False, "capital_pool"
                    if self.capital_pool_scopes and set(self.capital_pool_scopes).isdisjoint(cap_set):
                        return False, "capital_pool"
                    if filters and filters.capital_pool_scope and set(filters.capital_pool_scope).isdisjoint(cap_set):
                        return False, "capital_pool"

        # 9. Asset class
        object_asset = metadata.get("asset_class") or metadata.get("asset_classes")
        if object_asset and filters and filters.asset_class:
            asset_set = set(_strings(object_asset if isinstance(object_asset, (list, tuple, set)) else [object_asset]))
            if asset_set and set(filters.asset_class).isdisjoint(asset_set):
                return False, "asset_class"

        # 10. Strategy ID
        object_strategy = metadata.get("strategy_id") or metadata.get("strategy_scope")
        if object_strategy and filters and filters.strategy_id:
            strat_set = set(_strings(object_strategy if isinstance(object_strategy, (list, tuple, set)) else [object_strategy]))
            if strat_set and str(filters.strategy_id).strip() not in strat_set:
                return False, "strategy_id"

        # 11. Event time bounds
        if filters and (filters.event_time_gte or filters.event_time_lte):
            raw_event_time = (
                (evidence_item.event_time if evidence_item else None)
                or metadata.get("event_time")
            )
            if raw_event_time is None:
                return False, "event_time"
            parsed_event = _parse_iso_datetime(raw_event_time)
            if parsed_event is None:
                return False, "event_time"
            if filters.event_time_gte:
                gte_dt = _parse_iso_datetime(filters.event_time_gte)
                if gte_dt and parsed_event < gte_dt:
                    return False, "event_time"
            if filters.event_time_lte:
                lte_dt = _parse_iso_datetime(filters.event_time_lte)
                if lte_dt and parsed_event > lte_dt:
                    return False, "event_time"

        # 12. Available time (cutoff & no future leak)
        effective_now = now or datetime.now(timezone.utc)
        if self.as_of:
            as_of_dt = _parse_iso_datetime(self.as_of)
            if as_of_dt:
                effective_now = min(effective_now, as_of_dt)
        cutoff_dt = effective_now
        if filters and filters.available_time_lte:
            user_cutoff = _parse_iso_datetime(filters.available_time_lte)
            if user_cutoff:
                cutoff_dt = min(cutoff_dt, user_cutoff)

        raw_avail = (
            (evidence_item.available_time if evidence_item else None)
            or (bundle.available_time if bundle else None)
            or metadata.get("available_time")
        )
        if raw_avail not in (None, ""):
            parsed_avail = _parse_iso_datetime(raw_avail)
            if parsed_avail is not None and parsed_avail > cutoff_dt:
                return False, "available_time"

        # 13. Test-origin records (E2E / probe connectors) are not product evidence.
        # The opt-in survives only for the E2E readback purpose (see SearchRequest).
        if not (filters and filters.include_test_origin):
            if is_test_origin_record(knowledge_object, evidence_item, bundle):
                return False, "test_origin"

        # 14. Source types (from filters)
        if filters and filters.source_types:
            if knowledge_object.source_type not in set(filters.source_types):
                return False, "source_type"

        # 15. Citations / bundle check
        if require_citations:
            if bundle is None or not bundle.citation_refs:
                return False, "missing_citation"

        return True, None
