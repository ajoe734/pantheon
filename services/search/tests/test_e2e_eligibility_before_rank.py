"""Tests for E2E pre-ranking eligibility, bounded refill, and source license/entitlement policy.

Covers:
- Pre-ranking exclusion of known E2E test-origin records across all ordinary retrieval modes
- Compatibility with previously indexed records (legacy rows without _index_test_origin)
- Upstream-only test provenance on EvidenceItem / EvidenceBundle and bounded SearchGateway refill
- Newly disallowed and newly corrected legacy sources with final per-source permits() enforced
- Meaningful wording resembling test content without test provenance preserved
- Single query receipt preservation across multi-round refill (_CapturingBackend)
- Verified JWT ceiling on license_scopes and entitlements (never trusts caller-supplied grants)
- Source license_policy enforcement: entitlement_tags, allowed_use, redistribution_allowed=False,
  attribution_required, and external audience denial
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

import pytest
from fastapi.testclient import TestClient

from services.knowledge.evidence import (
    EvidenceBundle,
    EvidenceBundleBuilder,
    EvidenceItem,
    InMemoryEvidenceRepository,
    KnowledgeObject,
)
from services.runtime_auth_inbound import encode_jwt_hs256
from services.search.filters import (
    E2E_OPT_IN_PURPOSE,
    INDEX_TEST_ORIGIN_METADATA_KEY,
    SearchAccessContext,
    SearchFilters,
    SearchRequest,
)
from services.search.gateway import SearchGateway
from services.search.index_pipeline import _knowledge_object_to_retrieval_record
from services.search.main import create_app
from services.search.pg_retrieval import PostgresRetrievalBackend, RetrievalHitItem
from services.source_ingestion.connectors import SourceRecord
from services.source_ingestion.connectors.collector_bundle import CollectorBundleAdapter

JWT_SECRET = "search-eligibility-before-rank-test-secret-0123456789"


def _seed_doc(
    repo: InMemoryEvidenceRepository,
    *,
    ko_id: str,
    bundle_id: str,
    tenant_id: str = "tenant-a",
    source_type: str = "paper",
    connector_id: str = "conn-research-notes",
    content_ref: str = "note://research/real",
    title: str = "2330 momentum baseline",
    body: str = "2330 Taiwan equities daily momentum research note.",
    license_scope: str = "internal",
    access_scope: Sequence[str] = ("research",),
    persona_scope: Sequence[str] = (),
    entitlement_tags: Sequence[str] = (),
    ko_metadata: dict[str, Any] | None = None,
    item_metadata: dict[str, Any] | None = None,
    bundle_metadata: dict[str, Any] | None = None,
) -> KnowledgeObject:
    now = datetime.now(timezone.utc)
    src = SourceRecord(
        source_id=f"src-{ko_id}",
        connector_id=connector_id,
        source_type=source_type,
        title=title,
        content_ref=content_ref,
        metadata={
            "tenant_id": tenant_id,
            "license_scope": license_scope,
            "access_scope": list(access_scope),
            **({"entitlement_tags": list(entitlement_tags)} if entitlement_tags else {}),
        },
        trace_id=f"trace-{ko_id}",
    )
    repo.add_source_record(src)
    item = EvidenceItem(
        evidence_item_id=f"evi-{ko_id}",
        source_id=src.source_id,
        item_type="text_chunk",
        content_ref=content_ref,
        citation_label=f"cite:{ko_id}",
        body=body,
        event_time=now - timedelta(days=2),
        available_time=now - timedelta(days=1),
        access_scope=list(access_scope),
        metadata={"tenant_id": tenant_id, **(item_metadata or {})},
    )
    repo.add_evidence_item(item)
    bundle = EvidenceBundle(
        evidence_bundle_id=bundle_id,
        source_ids=[src.source_id],
        evidence_item_ids=[item.evidence_item_id],
        summary=title,
        citation_refs=[item.citation_label],
        confidence=0.95,
        license_scope=license_scope,
        access_scope=list(access_scope),
        created_by="test-fixture",
        available_time=now - timedelta(days=1),
        entitlement_tags=list(entitlement_tags),
        trace_refs=[src.trace_id],
        metadata={"tenant_id": tenant_id, **(bundle_metadata or {})},
    )
    repo.add_bundle(bundle)
    ko = KnowledgeObject(
        knowledge_object_id=ko_id,
        source_id=src.source_id,
        evidence_item_id=item.evidence_item_id,
        evidence_bundle_id=bundle.evidence_bundle_id,
        title=title,
        text=body,
        source_type=source_type,
        license_scope=license_scope,
        access_scope=list(access_scope),
        environment_scope=["paper"],
        persona_scope=list(persona_scope),
        metadata={"tenant_id": tenant_id, **(ko_metadata or {})},
    )
    return repo.add_knowledge_object(ko)


class _RankedStubBackend:
    """In-memory stand-in for PostgresRetrievalBackend supporting exclude_ids and query logging."""

    def __init__(self, ordered_ids: list[str], *, tenant_id: str = "tenant-a") -> None:
        self.ordered_ids = list(ordered_ids)
        self.tenant_id = tenant_id
        self.calls: list[dict[str, Any]] = []
        self.recorded_queries: list[dict[str, Any]] = []

    def check_health(self) -> dict[str, Any]:
        return {"status": "ok", "backend": "stub_pgvector"}

    def search(
        self,
        query: str,
        context: SearchAccessContext | None = None,
        filters: SearchFilters | None = None,
        top_k: int = 10,
        mode: str = "hybrid",
        record_kind: str | None = None,
        *,
        exclude_ids: Sequence[str] | None = None,
    ) -> list[RetrievalHitItem]:
        excluded = set(exclude_ids or ())
        self.calls.append({"top_k": top_k, "mode": mode, "exclude_ids": sorted(excluded)})
        remaining = [doc_id for doc_id in self.ordered_ids if doc_id not in excluded]
        hits: list[RetrievalHitItem] = []
        for rank, doc_id in enumerate(remaining[:top_k], start=1):
            hits.append(
                RetrievalHitItem(
                    id=doc_id,
                    record_kind=record_kind or "knowledge_object",
                    score=round(1.0 / (1.0 + rank * 0.1), 4),
                    title=doc_id,
                    search_text=query,
                    content_ref=f"note://stub/{doc_id}",
                    citation_label=f"cite:{doc_id}",
                    evidence_bundle_id=f"bundle-{doc_id}",
                    evidence_item_id=f"evi-{doc_id}",
                    component_scores={"rank": rank},
                    metadata={"tenant_id": self.tenant_id},
                    updated_at="2026-12-03T00:00:00Z",
                    ranker_version=f"postgres-{mode}-v1",
                    matched_terms=("momentum",),
                )
            )
        return hits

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
        self.recorded_queries.append(
            {
                "request_id": request_id,
                "query": query,
                "retrieval_mode": retrieval_mode,
                "returned_ids": [h.id for h in hits],
                "caller_decision_type": caller_decision_type,
                "source_event_id": source_event_id,
            }
        )
        return f"qlog-{len(self.recorded_queries)}"


@pytest.mark.parametrize("mode", ["keyword", "full_text", "semantic", "hybrid"])
@pytest.mark.parametrize("top_k", [1, 3, 8])
def test_gateway_refills_legacy_upstream_e2e_across_modes_and_preserves_single_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, top_k: int
) -> None:
    """Even if legacy indexed rows hide upstream-only E2E markers from PG, bounded refill recovers paper-2330."""
    monkeypatch.setenv("PANTHEON_SEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_SEARCH_JWT_SECRET", JWT_SECRET)

    repo = InMemoryEvidenceRepository()
    e2e_ids = [f"legacy-e2e-{i}" for i in range(8)]
    for i, eid in enumerate(e2e_ids):
        # Upstream-only markers (clean KO metadata, marker ONLY on EvidenceItem or EvidenceBundle)
        kwargs = (
            {"item_metadata": {"e2e_run_token": f"tok-{i}"}}
            if i % 2 == 0
            else {"bundle_metadata": {"connector_id": f"hosted-all12-legacy-{i}"}}
        )
        _seed_doc(
            repo,
            ko_id=eid,
            bundle_id=f"bundle-{eid}",
            source_type="internal_note",
            title="Deployed E2E Taiwan equity mean-reversion hypothesis",
            body="Controlled research evidence for the deployed owner chain.",
            **kwargs,
        )
    _seed_doc(
        repo,
        ko_id="paper-2330",
        bundle_id="bundle-paper-2330",
        source_type="paper",
        title="Deployed E2E Taiwan equity mean-reversion hypothesis discussion for 2330",
        body="Controlled research evidence wording in a real 2330 momentum paper without test provenance.",
    )

    backend = _RankedStubBackend([*e2e_ids, "paper-2330"])
    app = create_app(
        index_store_path=tmp_path / "idx.jsonl",
        evidence_store_path=tmp_path / "ev.jsonl",
        materialize_store_path=tmp_path / "mat.jsonl",
        pipeline_store_path=tmp_path / "pipe.jsonl",
        durable_index_only=True,
        retrieval_backend=backend,
        evidence_repository=repo,
    )
    client = TestClient(app)
    token = encode_jwt_hs256(
        {"sub": "reader-1", "roles": ["researcher"], "tenant_id": "tenant-a", "exp": int(time.time()) + 600},
        secret=JWT_SECRET,
    )
    resp = client.post(
        "/api/search/v2/query",
        json={
            "request_id": f"req-{mode}-{top_k}",
            "query": "2330 momentum baseline",
            "retrieval_mode": mode,
            "purpose": "decision_case_file",
            "persona_id": "persona-qinghe",
            "workspace_id": "tenant-a",
            "source_types": ["news", "social", "paper", "filing", "macro", "internal_note"],
            "top_k": top_k,
            "caller_decision_type": "consult",
            "source_event_id": "mtg-b6daec0bc86b1651",
            "access_context": {
                "actor_ref": "reader-1",
                "persona_id": "persona-qinghe",
                "workspace_id": "tenant-a",
                "role_refs": ["researcher"],
                "access_scopes": ["research"],
                "license_scopes": ["internal", "open"],
                "tenant_id": "tenant-a",
            },
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert [r["result_id"] for r in payload["results"]] == ["paper-2330"]
    assert payload["rejected_items_count"] == 8
    assert payload["rejected_by_reason"] == {"test_origin": 8}
    # Clean re-rank excluded all 8 E2E rows so paper-2330 receives rank 1 score identical to eligible-only control.
    assert payload["results"][0]["component_scores"] == {"rank": 1}
    # Exactly ONE query receipt containing the exact served ID.
    assert len(backend.recorded_queries) == 1
    assert backend.recorded_queries[0]["returned_ids"] == ["paper-2330"]
    assert backend.recorded_queries[0]["caller_decision_type"] == "consult"
    assert backend.recorded_queries[0]["source_event_id"] == "mtg-b6daec0bc86b1651"


def test_gateway_refill_handles_newly_disallowed_and_newly_corrected_legacy_source() -> None:
    repo = InMemoryEvidenceRepository()
    _seed_doc(repo, ko_id="doc-1", bundle_id="b-1", title="2330 note A", body="2330 momentum A")
    _seed_doc(repo, ko_id="doc-2", bundle_id="b-2", title="2330 note B", body="2330 momentum B")

    backend = _RankedStubBackend(["doc-1", "doc-2"])
    gw = SearchGateway(repo, retrieval_backend=backend)
    ctx = SearchAccessContext(
        persona_id="p1", workspace_id="tenant-a", tenant_id="tenant-a", access_scopes=("research",)
    )
    req = SearchRequest(
        query="2330 momentum", retrieval_mode="hybrid", purpose="decision_case_file",
        persona_id="p1", workspace_id="tenant-a", top_k=1,
    )

    # Initially doc-1 is eligible and ranked first.
    res1 = gw.search(req, ctx)
    assert [r.result_id for r in res1.results] == ["doc-1"]

    # Newly disallowed in canonical repository (upstream bundle marked fixture) BEFORE re-indexing PG.
    _seed_doc(
        repo, ko_id="doc-1", bundle_id="b-1", title="2330 note A", body="2330 momentum A",
        bundle_metadata={"data_origin": "fixture"},
    )
    res2 = gw.search(req, ctx)
    assert [r.result_id for r in res2.results] == ["doc-2"]
    assert res2.rejected_by_reason == {"test_origin": 1}

    # Newly corrected in canonical repository (fixture provenance removed).
    _seed_doc(repo, ko_id="doc-1", bundle_id="b-1", title="2330 note A", body="2330 momentum A")
    res3 = gw.search(req, ctx)
    assert [r.result_id for r in res3.results] == ["doc-1"]
    assert res3.rejected_items_count == 0


def test_gateway_refill_is_bounded_for_test_only_corpus() -> None:
    repo = InMemoryEvidenceRepository()
    test_ids = [f"e2e-{i}" for i in range(600)]
    for eid in test_ids:
        _seed_doc(
            repo, ko_id=eid, bundle_id=f"b-{eid}", source_type="internal_note",
            bundle_metadata={"is_test": True},
        )
    backend = _RankedStubBackend(test_ids)
    gw = SearchGateway(repo, retrieval_backend=backend)
    ctx = SearchAccessContext(
        persona_id="p1", workspace_id="tenant-a", tenant_id="tenant-a", access_scopes=("research",)
    )
    req = SearchRequest(
        query="momentum", retrieval_mode="hybrid", purpose="decision_case_file",
        persona_id="p1", workspace_id="tenant-a", top_k=3,
    )
    res = gw.search(req, ctx)
    assert res.results == []
    assert len(backend.calls) <= gw._MAX_BACKEND_REFILL_ROUNDS + 1
    assert res.rejected_items_count <= gw._MAX_BACKEND_EXCLUDED_IDS + 100


def test_source_license_policy_entitlement_redistribution_attribution_and_audience() -> None:
    repo = InMemoryEvidenceRepository()
    builder = EvidenceBundleBuilder(repo)
    connector = CollectorBundleAdapter(
        connector_id="isolated-collector",
        source_id="isolated-paper",
        source_type="paper",
        attribution_required=True,
    ).connector()
    now = datetime.now(timezone.utc)
    meta = {
        **connector.metadata,
        "license_scope": connector.license_policy.license_scope,
        "tenant_id": "tenant-a",
        "license_policy": connector.license_policy.to_dict(),
        "attribution": "arXiv isolated local fixture",
    }
    src = SourceRecord(
        source_id="src-paper-2330",
        connector_id=connector.connector_id,
        source_type="paper",
        title="2330 momentum baseline",
        content_ref="note://isolated/2330",
        metadata=meta,
        trace_id="trace-2330",
    )
    item = EvidenceItem(
        evidence_item_id="ei-2330",
        source_id=src.source_id,
        item_type="text_chunk",
        content_ref=src.content_ref,
        citation_label="2330 paper",
        body="2330 Taiwan momentum evaluation.",
        event_time=now - timedelta(days=2),
        available_time=now - timedelta(days=1),
        access_scope=["research"],
        metadata={"tenant_id": "tenant-a"},
    )
    bundle = builder.build_bundle(
        source_records=[src], evidence_items=[item], summary="2330 paper",
        created_by="isolated-owner", evidence_bundle_id="b-2330", metadata=meta,
    )
    ko = builder.build_knowledge_object(
        knowledge_object_id="paper-2330", source_record=src, evidence_item=item,
        evidence_bundle=bundle, title="2330 paper", text=item.body, metadata=meta,
    )

    granted = SearchAccessContext(
        persona_id="p1", workspace_id="tenant-a", tenant_id="tenant-a",
        role_refs=("researcher",), access_scopes=("research",),
        license_scopes=("internal", "open", "collector_public_web"),
        entitlements=("paper-research",),
    )
    # 1. Authorized internal research case -> allowed
    assert granted.permits(ko, item, bundle, purpose="decision_case_file") == (True, None)
    assert granted.permits(ko, item, bundle, purpose="research") == (True, None)

    # 2. Legacy internal/open context -> denied (collector_public_web is NEVER open)
    legacy = SearchAccessContext(
        persona_id="p1", workspace_id="tenant-a", tenant_id="tenant-a",
        role_refs=("researcher",), access_scopes=("research",),
        license_scopes=("internal", "open"), entitlements=("paper-research",),
    )
    assert legacy.permits(ko, item, bundle, purpose="decision_case_file") == (False, "license_scope")

    # 3. Missing or wrong entitlement -> denied
    no_ent = SearchAccessContext(
        persona_id="p1", workspace_id="tenant-a", tenant_id="tenant-a",
        role_refs=("researcher",), access_scopes=("research",),
        license_scopes=("internal", "open", "collector_public_web"), entitlements=(),
    )
    assert no_ent.permits(ko, item, bundle, purpose="decision_case_file") == (False, "entitlement")
    wrong_ent = SearchAccessContext(
        persona_id="p1", workspace_id="tenant-a", tenant_id="tenant-a",
        role_refs=("researcher",), access_scopes=("research",),
        license_scopes=("internal", "open", "collector_public_web"), entitlements=("news-research",),
    )
    assert wrong_ent.permits(ko, item, bundle, purpose="decision_case_file") == (False, "entitlement")

    # 4. External meeting participant or redistribution purpose -> denied
    ext_role = SearchAccessContext(
        persona_id="p1", workspace_id="tenant-a", tenant_id="tenant-a",
        role_refs=("external_participant",), access_scopes=("research",),
        license_scopes=("internal", "open", "collector_public_web"), entitlements=("paper-research",),
    )
    assert ext_role.permits(ko, item, bundle, purpose="decision_case_file") == (False, "redistribution_forbidden")
    assert granted.permits(ko, item, bundle, purpose="external_meeting") == (False, "license_use")
    assert granted.permits(ko, item, bundle, purpose="redistribution") == (False, "license_use")

    # 5. Attribution required forbids require_citations=False or stripped attribution
    assert granted.permits(ko, item, bundle, purpose="decision_case_file", require_citations=False) == (
        False, "attribution_required",
    )
    ko_no_attr = KnowledgeObject(
        knowledge_object_id="paper-no-attr", source_id=src.source_id,
        evidence_item_id=item.evidence_item_id, evidence_bundle_id=bundle.evidence_bundle_id,
        title="2330", text=item.body, source_type="paper",
        license_scope="collector_public_web", access_scope=["research"],
        metadata={k: v for k, v in meta.items() if k != "attribution"},
    )
    bundle_no_attr = EvidenceBundle(
        evidence_bundle_id="b-no-attr", source_ids=[src.source_id], evidence_item_ids=[item.evidence_item_id],
        summary="2330", citation_refs=[item.citation_label], confidence=0.9,
        license_scope="collector_public_web", access_scope=["research"], created_by="owner",
        entitlement_tags=["paper-research"],
        metadata={k: v for k, v in meta.items() if k != "attribution"},
    )
    assert granted.permits(ko_no_attr, item, bundle_no_attr, purpose="decision_case_file") == (
        False, "attribution_required",
    )


def test_strict_http_rejects_forged_license_and_entitlement_and_honors_verified_jwt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PANTHEON_SEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_SEARCH_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PANTHEON_SEARCH_BACKEND", "jsonl")

    repo = InMemoryEvidenceRepository()
    _seed_doc(
        repo,
        ko_id="paper-2330",
        bundle_id="b-2330",
        source_type="paper",
        license_scope="collector_public_web",
        entitlement_tags=("paper-research",),
        ko_metadata={"redistribution_allowed": False, "attribution_required": True, "attribution": "arXiv fixture"},
        bundle_metadata={"redistribution_allowed": False, "attribution_required": True, "attribution": "arXiv fixture"},
    )
    app = create_app(
        index_store_path=tmp_path / "idx.jsonl",
        evidence_store_path=tmp_path / "ev.jsonl",
        materialize_store_path=tmp_path / "mat.jsonl",
        pipeline_store_path=tmp_path / "pipe.jsonl",
        evidence_repository=repo,
    )
    client = TestClient(app)

    ungranted_jwt = encode_jwt_hs256(
        {"sub": "reader", "roles": ["researcher"], "tenant_id": "tenant-a", "exp": int(time.time()) + 600},
        secret=JWT_SECRET,
    )
    forged_license_body = {
        "query": "2330 momentum",
        "purpose": "decision_case_file",
        "persona_id": "p1",
        "workspace_id": "tenant-a",
        "source_types": ["paper"],
        "access_context": {
            "actor_ref": "reader",
            "persona_id": "p1",
            "workspace_id": "tenant-a",
            "role_refs": ["researcher"],
            "access_scopes": ["research"],
            "license_scopes": ["internal", "open", "collector_public_web"],
            "entitlements": [],
            "tenant_id": "tenant-a",
        },
    }
    resp_lic = client.post(
        "/api/search/v2/query",
        json=forged_license_body,
        headers={"Authorization": f"Bearer {ungranted_jwt}"},
    )
    assert resp_lic.status_code == 403
    assert "exceed verified token licenses" in resp_lic.text

    forged_ent_body = {
        **forged_license_body,
        "access_context": {
            **forged_license_body["access_context"],
            "license_scopes": ["internal", "open"],
            "entitlements": ["paper-research"],
        },
    }
    resp_ent = client.post(
        "/api/search/v2/query",
        json=forged_ent_body,
        headers={"Authorization": f"Bearer {ungranted_jwt}"},
    )
    assert resp_ent.status_code == 403
    assert "exceed verified token entitlements" in resp_ent.text

    # Verified JWT with both collector_public_web AND paper-research succeeds on query AND exact citation resolve.
    granted_jwt = encode_jwt_hs256(
        {
            "sub": "reader",
            "roles": ["researcher"],
            "tenant_id": "tenant-a",
            "license_scopes": ["internal", "open", "collector_public_web"],
            "entitlements": ["paper-research"],
            "exp": int(time.time()) + 600,
        },
        secret=JWT_SECRET,
    )
    granted_body = {
        **forged_license_body,
        "access_context": {
            **forged_license_body["access_context"],
            "entitlements": ["paper-research"],
        },
    }
    resp_ok = client.post(
        "/api/search/v2/query",
        json=granted_body,
        headers={"Authorization": f"Bearer {granted_jwt}"},
    )
    assert resp_ok.status_code == 200, resp_ok.text
    assert [r["result_id"] for r in resp_ok.json()["results"]] == ["paper-2330"]

    cite_ok = client.post(
        "/api/search/v2/citations/resolve",
        json={
            "knowledge_object_id": "paper-2330",
            "evidence_bundle_id": "b-2330",
            "actor_ref": "reader",
            "role_refs": ["researcher"],
            "purpose": "decision_case_file",
            "persona_id": "p1",
            "workspace_id": "tenant-a",
            "source_types": ["paper"],
            "shared_visibility_only": True,
            "access_context": granted_body["access_context"],
        },
        headers={"Authorization": f"Bearer {granted_jwt}"},
    )
    assert cite_ok.status_code == 200, cite_ok.text
    assert cite_ok.json()["eligible"] is True

    # Granted collector_public_web WITHOUT paper-research -> rejected cleanly.
    lic_only_jwt = encode_jwt_hs256(
        {
            "sub": "reader",
            "roles": ["researcher"],
            "tenant_id": "tenant-a",
            "license_scopes": ["internal", "open", "collector_public_web"],
            "entitlements": [],
            "exp": int(time.time()) + 600,
        },
        secret=JWT_SECRET,
    )
    resp_no_ent = client.post(
        "/api/search/v2/query",
        json=forged_license_body,
        headers={"Authorization": f"Bearer {lic_only_jwt}"},
    )
    assert resp_no_ent.status_code == 200, resp_no_ent.text
    assert resp_no_ent.json()["results"] == []
    assert resp_no_ent.json()["rejected_by_reason"] == {"entitlement": 1}

    cite_no_ent = client.post(
        "/api/search/v2/citations/resolve",
        json={
            "knowledge_object_id": "paper-2330",
            "evidence_bundle_id": "b-2330",
            "actor_ref": "reader",
            "role_refs": ["researcher"],
            "purpose": "decision_case_file",
            "persona_id": "p1",
            "workspace_id": "tenant-a",
            "source_types": ["paper"],
            "shared_visibility_only": True,
            "access_context": forged_license_body["access_context"],
        },
        headers={"Authorization": f"Bearer {lic_only_jwt}"},
    )
    assert cite_no_ent.status_code == 200, cite_no_ent.text
    assert cite_no_ent.json()["eligible"] is False
    assert cite_no_ent.json()["reason"] == "citation_not_accessible"


def test_pg_pre_ranking_excludes_legacy_and_upstream_e2e_across_all_modes() -> None:
    """Real PostgreSQL/pgvector integration across keyword, full_text, semantic, and hybrid modes."""
    dsn = os.getenv("PANTHEON_SEARCH_POSTGRES_DSN")
    if not dsn:
        pytest.skip("PANTHEON_SEARCH_POSTGRES_DSN not set")
    backend = PostgresRetrievalBackend(dsn=dsn)
    health = backend.check_health()
    if health.get("status") != "ok":
        pytest.skip(f"PostgreSQL retrieval backend unavailable: {health}")
    backend.setup_schema()

    tenant = f"test-pre-rank-{int(time.time() * 1000)}"
    other_tenant = f"test-other-{int(time.time() * 1000)}"
    repo = InMemoryEvidenceRepository()

    # 1. Three legacy E2E rows indexed WITHOUT _index_test_origin (simulating already-indexed hosted rows)
    legacy_records = []
    for i in range(3):
        ko = _seed_doc(
            repo,
            ko_id=f"pg-legacy-e2e-{i}",
            bundle_id=f"b-legacy-e2e-{i}",
            tenant_id=tenant,
            source_type="internal_note",
            connector_id=f"hosted-all12-chain-conn-h12-{i}",
            content_ref=f"urn:pantheon:l12-e2e:h12-{i}",
            title="Deployed E2E Taiwan equity mean-reversion hypothesis",
            body="Controlled research evidence for 2330 momentum baseline run_token=h12",
            ko_metadata={"connector_id": f"hosted-all12-chain-conn-h12-{i}", "content_ref": f"urn:pantheon:l12-e2e:h12-{i}"},
        )
        rec = _knowledge_object_to_retrieval_record(ko, repo)
        # Strip _index_test_origin to prove SQL works on pre-existing hosted rows without reindex!
        rec.metadata.pop(INDEX_TEST_ORIGIN_METADATA_KEY, None)
        legacy_records.append(rec)

    # 2. Upstream-only E2E row (marker ONLY on EvidenceBundle) indexed by updated pipeline -> _index_test_origin=True
    ko_upstream_indexed = _seed_doc(
        repo,
        ko_id="pg-upstream-indexed-e2e",
        bundle_id="b-upstream-indexed-e2e",
        tenant_id=tenant,
        source_type="internal_note",
        title="2330 momentum baseline upstream indexed",
        body="2330 momentum baseline research note",
        bundle_metadata={"provider": "L12 deployed E2E controlled source"},
    )
    rec_upstream_indexed = _knowledge_object_to_retrieval_record(ko_upstream_indexed, repo)
    assert rec_upstream_indexed.metadata.get(INDEX_TEST_ORIGIN_METADATA_KEY) is True

    # 3. Legacy upstream-only E2E row (marker ONLY on EvidenceItem, NOT in PG row metadata) -> exercises Gateway refill!
    ko_upstream_legacy = _seed_doc(
        repo,
        ko_id="pg-upstream-legacy-e2e",
        bundle_id="b-upstream-legacy-e2e",
        tenant_id=tenant,
        source_type="internal_note",
        title="2330 momentum baseline upstream legacy",
        body="2330 momentum baseline research note",
        item_metadata={"e2e_task_id": "L12-LEGACY"},
    )
    rec_upstream_legacy = _knowledge_object_to_retrieval_record(ko_upstream_legacy, repo)
    rec_upstream_legacy.metadata.pop(INDEX_TEST_ORIGIN_METADATA_KEY, None)

    # 4. Eligible paper whose text resembles E2E wording WITHOUT test provenance
    ko_paper = _seed_doc(
        repo,
        ko_id="paper-2330",
        bundle_id="b-paper-2330",
        tenant_id=tenant,
        source_type="paper",
        title="2330 momentum baseline and Deployed E2E wording discussion",
        body="2330 Taiwan equities daily momentum research note mentioning run_token and fixture as prose.",
    )
    rec_paper = _knowledge_object_to_retrieval_record(ko_paper, repo)
    assert INDEX_TEST_ORIGIN_METADATA_KEY not in rec_paper.metadata

    # 5. Foreign-tenant negative
    ko_foreign = _seed_doc(
        repo,
        ko_id="foreign-2330",
        bundle_id="b-foreign-2330",
        tenant_id=other_tenant,
        source_type="paper",
        title="2330 momentum baseline foreign",
        body="2330 Taiwan equities daily momentum research note.",
    )
    rec_foreign = _knowledge_object_to_retrieval_record(ko_foreign, repo)

    # 6. Unentitled collector_public_web news row vs entitled collector_public_web paper row
    ko_news_unent = _seed_doc(
        repo,
        ko_id="collector-news-2330",
        bundle_id="b-collector-news-2330",
        tenant_id=tenant,
        source_type="news",
        license_scope="collector_public_web",
        entitlement_tags=("news-research",),
        title="2330 momentum baseline news",
        body="2330 Taiwan equities daily momentum news note.",
    )
    rec_news_unent = _knowledge_object_to_retrieval_record(ko_news_unent, repo)

    assert backend.index_documents(
        [*legacy_records, rec_upstream_indexed, rec_upstream_legacy, rec_paper, rec_foreign, rec_news_unent]
    ) == 8

    gw = SearchGateway(repo, retrieval_backend=backend)
    ctx = SearchAccessContext(
        persona_id="p-2330", workspace_id=tenant, tenant_id=tenant,
        access_scopes=("research",), license_scopes=("internal", "open", "collector_public_web"),
        entitlements=("paper-research",),
    )

    for mode in ("keyword", "full_text", "semantic", "hybrid"):
        for top_k in (1, 3, 8):
            req = SearchRequest(
                query="2330 momentum baseline",
                retrieval_mode=mode,
                purpose="decision_case_file",
                persona_id="p-2330",
                workspace_id=tenant,
                source_types=("news", "social", "paper", "filing", "macro", "internal_note"),
                top_k=top_k,
            )
            resp = gw.search(req, ctx)
            assert [r.result_id for r in resp.results] == ["paper-2330"], (mode, top_k, resp.results)

    # Restricted l12_e2e_readback with explicit opt-in includes E2E rows; without opt-in still excludes them.
    opt_in_req = SearchRequest(
        query="2330 momentum baseline",
        retrieval_mode="hybrid",
        purpose=E2E_OPT_IN_PURPOSE,
        filters={"include_test_origin": True},
        persona_id="p-2330",
        workspace_id=tenant,
        source_types=("internal_note", "paper"),
        top_k=10,
    )
    opt_in_resp = gw.search(opt_in_req, ctx)
    opt_in_ids = {r.result_id for r in opt_in_resp.results}
    assert "pg-legacy-e2e-0" in opt_in_ids
    assert "pg-upstream-indexed-e2e" in opt_in_ids
    assert "paper-2330" in opt_in_ids
    assert "foreign-2330" not in opt_in_ids

    no_flag_req = SearchRequest(
        query="2330 momentum baseline",
        retrieval_mode="hybrid",
        purpose=E2E_OPT_IN_PURPOSE,
        persona_id="p-2330",
        workspace_id=tenant,
        source_types=("internal_note", "paper"),
        top_k=10,
    )
    assert [r.result_id for r in gw.search(no_flag_req, ctx).results] == ["paper-2330"]
