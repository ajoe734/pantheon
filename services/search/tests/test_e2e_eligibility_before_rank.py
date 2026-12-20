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

import json
import os
import time
import uuid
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
        request: Any = None,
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

    # 6. Explicit source-owner entitlement_tags are enforced uniformly across
    # all license categories (SD §8.3 / SA-16 §13.1 — no blanket non-collector
    # exemption), while classification metadata (tags, source_class,
    # official_reference_truth) without explicit entitlement_tags is not
    # conflated with an access right.
    for owned_license, owned_type, owned_right in (
        ("vendor", "news", "news-research"),
        ("community_admitted", "social", "social-research"),
        ("restricted", "alpha_db", "alpha_db-research"),
        ("official_reference", "market", "official_reference"),
    ):
        owned_ko = _seed_doc(
            repo,
            ko_id=f"owned-{owned_license}",
            bundle_id=f"b-owned-{owned_license}",
            tenant_id="tenant-a",
            source_type=owned_type,
            license_scope=owned_license,
            entitlement_tags=(owned_right,),
            bundle_metadata={"external_source_policy": "news_social_alpha_pit_v1"} if owned_type != "market" else {},
            title=f"{owned_license} owned source",
        )
        owned_item = repo.get_evidence_item(owned_ko.evidence_item_id, tenant_id="tenant-a")
        owned_bundle = repo.get_bundle(owned_ko.evidence_bundle_id, tenant_id="tenant-a")
        no_right_ctx = SearchAccessContext(
            persona_id="operator-workbench",
            workspace_id="research-workbench",
            tenant_id="tenant-a",
            access_scopes=("research",),
            license_scopes=(owned_license,),
            entitlements=(),
        )
        assert no_right_ctx.permits(owned_ko, owned_item, owned_bundle, purpose="research") == (False, "entitlement")
        granted_right_ctx = SearchAccessContext(
            persona_id="operator-workbench",
            workspace_id="research-workbench",
            tenant_id="tenant-a",
            access_scopes=("research",),
            license_scopes=(owned_license,),
            entitlements=(owned_right,),
        )
        assert granted_right_ctx.permits(owned_ko, owned_item, owned_bundle, purpose="research") == (True, None)

    # Classification tags on official_reference records (no explicit entitlement_tags)
    # remain accessible to callers holding license_scope=official_reference alone.
    official_class_ko = _seed_doc(
        repo,
        ko_id="official-class-only",
        bundle_id="b-official-class-only",
        tenant_id="tenant-a",
        source_type="market",
        license_scope="official_reference",
        entitlement_tags=(),
        ko_metadata={
            "source_class": "official_reference",
            "official_reference_truth": True,
            "license_policy": {"license_scope": "official_reference", "tags": ["taiwan", "tdcc", "official_reference"]},
        },
        bundle_metadata={"source_class": "official_reference", "official_reference_truth": True},
        title="TDCC official classification-only record",
    )
    official_ctx = SearchAccessContext(
        persona_id="operator-workbench",
        workspace_id="research-workbench",
        tenant_id="tenant-a",
        access_scopes=("research",),
        license_scopes=("official_reference",),
        entitlements=(),
    )
    assert official_ctx.permits(
        official_class_ko,
        repo.get_evidence_item(official_class_ko.evidence_item_id, tenant_id="tenant-a"),
        repo.get_bundle(official_class_ko.evidence_bundle_id, tenant_id="tenant-a"),
        purpose="research",
    ) == (True, None)

    ko_mixed = KnowledgeObject(
        knowledge_object_id="mixed-bundle-collector",
        source_id=src.source_id,
        evidence_item_id=item.evidence_item_id,
        evidence_bundle_id=bundle.evidence_bundle_id,
        title="2330",
        text=item.body,
        source_type="paper",
        license_scope="internal",
        access_scope=["research"],
        metadata={"tenant_id": "tenant-a", "attribution": "arXiv isolated local fixture"},
    )
    assert no_ent.permits(ko_mixed, item, bundle, purpose="decision_case_file") == (False, "entitlement")


def test_strict_http_enforces_explicit_source_entitlements_across_all_license_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strict JWT ranked and exact endpoints enforce explicit source-owner rights across every license scope."""
    monkeypatch.setenv("PANTHEON_SEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_SEARCH_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PANTHEON_SEARCH_BACKEND", "jsonl")

    cases = (
        ("vendor", "news", "news-research", {"external_source_policy": "news_social_alpha_pit_v1"}),
        ("community_admitted", "social", "social-research", {"external_source_policy": "news_social_alpha_pit_v1"}),
        ("restricted", "alpha_db", "alpha_db-research", {"external_source_policy": "news_social_alpha_pit_v1"}),
        ("collector_public_web", "paper", "paper-research", {}),
    )
    for license_scope, source_type, right, bmeta in cases:
        repo = InMemoryEvidenceRepository()
        ko = _seed_doc(
            repo,
            ko_id="owned-source-2330",
            bundle_id="owned-bundle",
            source_type=source_type,
            license_scope=license_scope,
            entitlement_tags=(right,),
            bundle_metadata=bmeta,
        )
        d = tmp_path / license_scope
        d.mkdir(parents=True, exist_ok=True)
        app = create_app(
            index_store_path=d / "idx.jsonl",
            evidence_store_path=d / "ev.jsonl",
            materialize_store_path=d / "mat.jsonl",
            pipeline_store_path=d / "pipe.jsonl",
            evidence_repository=repo,
        )
        with TestClient(app) as client:
            for has_right in (False, True):
                entitlements = [right] if has_right else []
                token = encode_jwt_hs256(
                    {
                        "sub": "verified-reader",
                        "roles": ["researcher"],
                        "tenant_id": "tenant-a",
                        "license_scopes": [license_scope],
                        "access_scopes": ["research"],
                        "entitlements": entitlements,
                        "exp": int(time.time()) + 600,
                    },
                    secret=JWT_SECRET,
                )
                headers = {"Authorization": f"Bearer {token}"}
                ctx = {
                    "actor_ref": "verified-reader",
                    "persona_id": "p1",
                    "workspace_id": "tenant-a",
                    "role_refs": ["researcher"],
                    "environment": "paper",
                    "access_scopes": ["research"],
                    "license_scopes": [license_scope],
                    "entitlements": entitlements,
                    "tenant_id": "tenant-a",
                }
                common = {
                    "actor_ref": "verified-reader",
                    "role_refs": ["researcher"],
                    "purpose": "decision_case_file",
                    "persona_id": "p1",
                    "workspace_id": "tenant-a",
                    "source_types": [source_type],
                    "access_context": ctx,
                }
                ranked = client.post(
                    "/api/search/v2/query",
                    json={**common, "query": "2330 momentum", "retrieval_mode": "keyword", "top_k": 1},
                    headers=headers,
                )
                exact = client.post(
                    "/api/search/v2/citations/resolve",
                    json={
                        **common,
                        "knowledge_object_id": ko.knowledge_object_id,
                        "evidence_bundle_id": ko.evidence_bundle_id,
                        "shared_visibility_only": True,
                    },
                    headers=headers,
                )
                assert ranked.status_code == 200
                assert exact.status_code == 200
                expected_ids = ["owned-source-2330"] if has_right else []
                assert [r["result_id"] for r in ranked.json().get("results", [])] == expected_ids
                assert exact.json().get("eligible") is has_right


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

    # 6. Unentitled collector_public_web news row, explicit-right vendor news row,
    # and classification-only official_reference row (no explicit entitlement_tags)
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

    ko_vendor_owned = _seed_doc(
        repo,
        ko_id="vendor-news-2330",
        bundle_id="b-vendor-news-2330",
        tenant_id=tenant,
        source_type="news",
        license_scope="vendor",
        entitlement_tags=("news-e2e-search-smoke-research",),
        bundle_metadata={"external_source_policy": "news_social_alpha_pit_v1"},
        title="2330 momentum baseline vendor feed",
        body="2330 Taiwan equities daily momentum vendor news feed.",
    )
    rec_vendor_owned = _knowledge_object_to_retrieval_record(ko_vendor_owned, repo)

    ko_official_class = _seed_doc(
        repo,
        ko_id="official-market-2330",
        bundle_id="b-official-market-2330",
        tenant_id=tenant,
        source_type="market",
        license_scope="official_reference",
        entitlement_tags=(),
        ko_metadata={"source_class": "official_reference", "official_reference_truth": True},
        title="2330 momentum baseline official shareholding",
        body="2330 Taiwan equities official reference shareholding distribution.",
    )
    rec_official_class = _knowledge_object_to_retrieval_record(ko_official_class, repo)

    assert backend.index_documents(
        [
            *legacy_records,
            rec_upstream_indexed,
            rec_upstream_legacy,
            rec_paper,
            rec_foreign,
            rec_news_unent,
            rec_vendor_owned,
            rec_official_class,
        ]
    ) == 10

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

    # Explicit source-owner entitlement_tags on vendor/news are enforced before PG ranking
    # across all 4 modes: ungranted caller gets [], granted caller gets ["vendor-news-2330"].
    vendor_ungranted = SearchAccessContext(
        persona_id="p-2330", workspace_id=tenant, tenant_id=tenant,
        access_scopes=("research",), license_scopes=("vendor",), entitlements=(),
    )
    vendor_granted = SearchAccessContext(
        persona_id="p-2330", workspace_id=tenant, tenant_id=tenant,
        access_scopes=("research",), license_scopes=("vendor",),
        entitlements=("news-e2e-search-smoke-research",),
    )
    official_class_ctx = SearchAccessContext(
        persona_id="p-2330", workspace_id=tenant, tenant_id=tenant,
        access_scopes=("research",), license_scopes=("official_reference",), entitlements=(),
    )
    for mode in ("keyword", "full_text", "semantic", "hybrid"):
        vendor_req = SearchRequest(
            query="2330 momentum baseline vendor",
            retrieval_mode=mode,
            purpose="research",
            persona_id="p-2330",
            workspace_id=tenant,
            source_types=("news",),
            top_k=3,
        )
        assert [r.result_id for r in gw.search(vendor_req, vendor_ungranted).results] == [], mode
        assert [r.result_id for r in gw.search(vendor_req, vendor_granted).results] == ["vendor-news-2330"], mode

        official_req = SearchRequest(
            query="2330 momentum baseline official shareholding",
            retrieval_mode=mode,
            purpose="research",
            persona_id="p-2330",
            workspace_id=tenant,
            source_types=("market",),
            top_k=3,
        )
        assert [r.result_id for r in gw.search(official_req, official_class_ctx).results] == ["official-market-2330"], mode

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


def test_bounded_refill_incomplete_reports_time_round_and_excluded_caps_without_false_empty():
    """Stopping refill before exhausting the backend reports results_incomplete with a fixed
    reason while preserving admissible partial results and true exhausted empty semantics."""
    repo = InMemoryEvidenceRepository()
    tenant = "tenant-incomplete"
    for idx in range(6):
        _seed_doc(
            repo,
            ko_id=f"legacy-{idx}",
            bundle_id=f"b-legacy-{idx}",
            tenant_id=tenant,
            source_type="paper",
            bundle_metadata={"data_origin": "fixture"},
            title="2330 momentum baseline",
        )
    _seed_doc(
        repo,
        ko_id="paper-good-1",
        bundle_id="b-paper-good-1",
        tenant_id=tenant,
        source_type="paper",
        title="2330 momentum baseline",
    )
    _seed_doc(
        repo,
        ko_id="paper-good-2",
        bundle_id="b-paper-good-2",
        tenant_id=tenant,
        source_type="paper",
        title="2330 momentum baseline",
    )

    class _OrderedBackend:
        def __init__(self, ordered_ids: list[str]) -> None:
            self.ordered_ids = ordered_ids

        def search(self, query, context, filters, top_k=10, mode="hybrid", record_kind=None, exclude_ids=None):
            excluded = set(exclude_ids or ())
            remaining = [doc_id for doc_id in self.ordered_ids if doc_id not in excluded][:top_k]
            return [
                RetrievalHitItem(
                    id=doc_id,
                    record_kind="knowledge_object",
                    title="2330 momentum baseline",
                    search_text="2330 momentum baseline",
                    content_ref=f"note://{doc_id}",
                    citation_label=f"cite:{doc_id}",
                    evidence_bundle_id=f"b-{doc_id}",
                    evidence_item_id=f"evi-{doc_id}",
                    score=round(1.0 - i * 0.01, 3),
                    component_scores={"rrf": round(1.0 - i * 0.01, 3)},
                    ranker_version="postgres-hybrid-v1",
                    matched_terms=["2330"],
                    metadata={},
                    updated_at="",
                )
                for i, doc_id in enumerate(remaining)
            ]

    ctx = SearchAccessContext(persona_id="p1", workspace_id=tenant, tenant_id=tenant, access_scopes=("research",))
    req1 = SearchRequest(
        query="2330 momentum", retrieval_mode="hybrid", purpose="decision_case_file",
        persona_id="p1", workspace_id=tenant, source_types=("paper",), top_k=1,
    )

    # 1. Time budget expires on slow owner read before refill can reach paper-good-1.
    class _SlowRepo(InMemoryEvidenceRepository):
        def get_knowledge_object(self, object_id, *args, **kwargs):
            if object_id == "legacy-0":
                time.sleep(0.05)
            return super().get_knowledge_object(object_id, *args, **kwargs)

    slow_repo = _SlowRepo()
    for ko in repo.list_knowledge_objects(tenant_id=tenant):
        slow_repo.add_source_record(repo.get_source_record(ko.source_id, tenant_id=tenant))
        slow_repo.add_evidence_item(repo.get_evidence_item(ko.evidence_item_id, tenant_id=tenant))
        slow_repo.add_bundle(repo.get_bundle(ko.evidence_bundle_id, tenant_id=tenant))
        slow_repo.add_knowledge_object(ko)

    gw_time = SearchGateway(slow_repo, retrieval_backend=_OrderedBackend(["legacy-0", "legacy-1", "paper-good-1"]))
    gw_time._BACKEND_REFILL_TIME_BUDGET_SECONDS = 0.02
    resp_time = gw_time.search(req1, ctx)
    assert resp_time.results == []
    assert resp_time.results_incomplete is True
    assert resp_time.incomplete_reason == "refill_time_budget_exceeded"
    assert resp_time.to_dict()["results_incomplete"] is True
    assert resp_time.to_dict()["incomplete_reason"] == "refill_time_budget_exceeded"

    # 2. Time budget expires mid-round AFTER accepting 1 admissible hit -> preserves partial hit!
    req2 = SearchRequest(
        query="2330 momentum", retrieval_mode="hybrid", purpose="decision_case_file",
        persona_id="p1", workspace_id=tenant, source_types=("paper",), top_k=2,
    )
    gw_partial = SearchGateway(
        slow_repo,
        retrieval_backend=_OrderedBackend(["paper-good-1", "legacy-0", "legacy-1", "paper-good-2"]),
    )
    gw_partial._BACKEND_REFILL_TIME_BUDGET_SECONDS = 0.02
    resp_partial = gw_partial.search(req2, ctx)
    assert [r.result_id for r in resp_partial.results] == ["paper-good-1"]
    assert resp_partial.results_incomplete is True
    assert resp_partial.incomplete_reason == "refill_time_budget_exceeded"

    # 3. Round limit cap reached before exhaustion.
    gw_rounds = SearchGateway(repo, retrieval_backend=_OrderedBackend(["legacy-0", "legacy-1", "paper-good-1"]))
    gw_rounds._MAX_BACKEND_REFILL_ROUNDS = 0
    resp_rounds = gw_rounds.search(req1, ctx)
    assert resp_rounds.results == []
    assert resp_rounds.results_incomplete is True
    assert resp_rounds.incomplete_reason == "refill_round_limit_reached"

    # 4. Excluded-ID cap reached before exhaustion.
    gw_cap = SearchGateway(repo, retrieval_backend=_OrderedBackend(["legacy-0", "legacy-1", "paper-good-1"]))
    gw_cap._MAX_BACKEND_EXCLUDED_IDS = 1
    resp_cap = gw_cap.search(req1, ctx)
    assert resp_cap.results == []
    assert resp_cap.results_incomplete is True
    assert resp_cap.incomplete_reason == "refill_excluded_id_cap_reached"

    # 5. True exhausted empty corpus -> results_incomplete=False, incomplete_reason=None.
    gw_empty = SearchGateway(repo, retrieval_backend=_OrderedBackend(["legacy-0", "legacy-1"]))
    resp_empty = gw_empty.search(req1, ctx)
    assert resp_empty.results == []
    assert resp_empty.results_incomplete is False
    assert resp_empty.incomplete_reason is None


@pytest.mark.skipif(
    not os.getenv("PANTHEON_SEARCH_POSTGRES_DSN"),
    reason="Requires real PostgreSQL + pgvector via PANTHEON_SEARCH_POSTGRES_DSN",
)
def test_pg_incremental_pipeline_refreshes_bundle_correction_and_probe_verdicts(tmp_path):
    """Real PG + IncrementalIndexPipeline + read_hosted_search_eligibility.py regression:
    1. In-place bundle provenance/entitlement corrections refresh on normal incremental pipeline.run()
       without force_full and immediately update ordinary PG pre-ranked Search.
    2. Read-only probe checks entitlements/ACL/exact-read/receipts honestly and never claims
       ok_readonly_verified from license-only cohort counts or after an exact-read rejection.
    """
    import dataclasses
    import importlib.util
    import io
    from contextlib import redirect_stdout
    from services.knowledge.evidence import JsonlEvidenceRepository
    from services.search.index_pipeline import IncrementalIndexPipeline, JsonlIndexPipelineStore
    from services.search.pg_retrieval import PostgresRetrievalBackend

    dsn = os.environ["PANTHEON_SEARCH_POSTGRES_DSN"]
    backend = PostgresRetrievalBackend(dsn=dsn)
    backend.setup_schema()

    suffix = uuid.uuid4().hex[:8]
    tenant = f"pg-corr-{suffix}"
    repo = JsonlEvidenceRepository(tmp_path / "source.jsonl")
    _seed_doc(
        repo,
        ko_id="corrected-2330",
        bundle_id="corrected-b",
        tenant_id=tenant,
        source_type="paper",
        bundle_metadata={"data_origin": "fixture"},
        title="2330 momentum corrected baseline",
        body="2330 momentum strategy note",
    )
    pipeline = IncrementalIndexPipeline(
        repo, JsonlIndexPipelineStore(tmp_path / "pipeline.jsonl"), retrieval_backend=backend
    )
    first = pipeline.run(triggered_by="initial")
    assert first.incremental_count == 1

    gw = SearchGateway(repo, retrieval_backend=backend)
    ctx = SearchAccessContext(persona_id="p1", workspace_id=tenant, tenant_id=tenant, access_scopes=("research",))
    req = SearchRequest(
        query="2330 momentum", retrieval_mode="keyword", purpose="decision_case_file",
        persona_id="p1", workspace_id=tenant, source_types=("paper",), top_k=1,
    )
    assert [r.result_id for r in gw.search(req, ctx).results] == []

    # Remove only bundle fixture marker -> normal incremental (NOT force_full) restores corrected-2330!
    bundle = repo.get_bundle("corrected-b", tenant_id=tenant)
    assert bundle is not None
    repo.add_bundle(dataclasses.replace(bundle, metadata={"tenant_id": tenant}))
    second = pipeline.run(triggered_by="bundle_corrected")
    assert second.incremental_count == 1
    assert [r.result_id for r in gw.search(req, ctx).results] == ["corrected-2330"]

    # Unchanged incremental run converges back to 0.
    assert pipeline.run(triggered_by="converged").incremental_count == 0

    # Read-only probe: licensed but unentitled collector row -> missing_accessible_positive
    unent_tenant = f"pg-unent-{suffix}"
    collector = _seed_doc(
        repo,
        ko_id="collector-only-2330",
        bundle_id="collector-only-b",
        tenant_id=unent_tenant,
        source_type="paper",
        license_scope="collector_public_web",
        entitlement_tags=("paper-research",),
        title="2330 collector paper",
        body="2330 collector paper study",
    )
    backend.index_documents([_knowledge_object_to_retrieval_record(collector, repo)])

    probe_path = (
        Path(__file__).resolve().parents[3]
        / "docs/deployment/evidence/SEARCH-E2E-ELIGIBILITY-BEFORE-RANK-20261203/read_hosted_search_eligibility.py"
    )
    spec = importlib.util.spec_from_file_location("read_hosted_search_eligibility", probe_path)
    assert spec is not None and spec.loader is not None
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)

    orig_owner = probe.search_owner_from_env
    orig_grants = probe._search_caller_grants
    orig_resolve = probe.resolve_search_citation
    try:
        # (a) collector_public_web without paper-research entitlement -> missing_accessible_positive
        probe.search_owner_from_env = lambda *a, **kw: None
        probe._search_caller_grants = lambda ep: (["operator", "research", "public"], ["internal", "open", "collector_public_web"], [])
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = probe.main(["--tenant-id", unent_tenant, "--dsn", dsn])
        report = json.loads(buf.getvalue())
        assert rc == 0
        assert report["index_candidate_non_test_row_count"] == 0
        assert report["blocked_by_entitlement_row_count"] == 1
        assert report["status"] == "missing_accessible_positive"
        assert report["missing_positive_reason"] == "reader_missing_required_entitlement"
        assert "reader_presented_grants" not in report  # redacted booleans only

        # (b) Entitled reader with 0 post-release receipts -> no_post_release_positive_evidence (NOT ok_readonly_verified!)
        from services.knowledge.case_file import OwnerEndpoint
        secret = "probe-test-secret-32-bytes-minimum-key"
        ent_tok = encode_jwt_hs256(
            {
                "sub": "probe-reader",
                "roles": ["researcher"],
                "tenant_id": unent_tenant,
                "license_scopes": ["internal", "open", "collector_public_web"],
                "entitlements": ["paper-research"],
                "exp": int(time.time()) + 300,
            },
            secret=secret,
        )
        probe.search_owner_from_env = lambda *a, **kw: OwnerEndpoint("http://search.invalid", ent_tok)
        probe._search_caller_grants = orig_grants
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = probe.main(["--tenant-id", unent_tenant, "--dsn", dsn])
        report_no_rcpt = json.loads(buf.getvalue())
        assert rc == 0
        assert report_no_rcpt["index_candidate_non_test_row_count"] == 1
        assert report_no_rcpt["status"] == "no_post_release_positive_evidence"

        # (c) Optional exact ordinary citation visibly rejects -> exact_ordinary_citation_rejected + exit 1!
        probe.resolve_search_citation = lambda *a, **kw: {"eligible": False, "reason": "search_source_not_accessible"}
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = probe.main([
                "--tenant-id", unent_tenant, "--dsn", dsn,
                "--ordinary-source-id", "collector-only-2330", "--ordinary-bundle-id", "collector-only-b",
            ])
        report_rej = json.loads(buf.getvalue())
        assert rc == 1
        assert report_rej["status"] == "exact_ordinary_citation_rejected"

        # (d) Optional exact ordinary citation succeeds -> ok_readonly_verified + exit 0
        probe.resolve_search_citation = lambda *a, **kw: {
            "eligible": True, "knowledge_object_id": "collector-only-2330",
            "evidence_bundle_id": "collector-only-b", "source_type": "paper",
        }
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = probe.main([
                "--tenant-id", unent_tenant, "--dsn", dsn,
                "--ordinary-source-id", "collector-only-2330", "--ordinary-bundle-id", "collector-only-b",
            ])
        report_ok = json.loads(buf.getvalue())
        assert rc == 0
        assert report_ok["status"] == "ok_readonly_verified"
        assert report_ok["verification_basis"] == "owner_exact_ordinary_citation"

        # (e) Real PG non-ordinary desk lookup receipt after --since -> MUST NOT credit as ok_readonly_verified
        from datetime import datetime, timedelta, timezone

        pid = "ordinary-2330"
        t_before_desk = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        hit = RetrievalHitItem(
            id="collector-only-2330", record_kind="knowledge_object", title="2330 collector paper",
            search_text="2330 collector paper study", content_ref="note://collector-only-2330",
            citation_label="cite:collector-only-2330", evidence_bundle_id="collector-only-b",
            evidence_item_id="evi-collector-only-2330", score=1.0, component_scores={"rrf": 1.0},
            ranker_version="postgres-hybrid-v1", matched_terms=["2330"], metadata={}, updated_at="",
        )
        p_ctx = SearchAccessContext(
            persona_id=pid, workspace_id=unent_tenant, tenant_id=unent_tenant,
            access_scopes=("research",), license_scopes=("internal", "open", "collector_public_web"),
            entitlements=("paper-research",),
        )
        backend.record_query(
            context=p_ctx, request_id="desk-library-only", query="Desk library inventory",
            retrieval_mode="hybrid", hits=[hit], latency_ms=2.0,
            caller_decision_type="manual_desk_research", source_event_id="desk-library-receipt",
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = probe.main(["--tenant-id", unent_tenant, "--persona-id", pid, "--dsn", dsn, "--since", t_before_desk])
        report_desk = json.loads(buf.getvalue())
        assert rc == 0
        assert report_desk["status"] == "no_post_release_positive_evidence"
        assert report_desk["no_post_release_reason"] == "only_non_ordinary_or_unbound_post_release_receipts"
        assert report_desk["postgres_readonly"]["post_release_ordinary_positive_receipts"] == 0
        assert report_desk["postgres_readonly"]["recent_query_receipts"][0]["caller_decision_type"] == "manual_desk_research"
        assert report_desk["postgres_readonly"]["recent_query_receipts"][0]["ordinary_case_file_bound"] is False

        # (f) Real PG ordinary CaseFile receipt with --since OMITTED -> unbound, NOT post-release!
        t_cutoff = datetime.now(timezone.utc).isoformat()
        backend.record_query(
            context=p_ctx, request_id="case-file-normal-original-momentum", query="2330 momentum",
            retrieval_mode="hybrid", hits=[hit], latency_ms=2.0,
            caller_decision_type="consult", source_event_id="ordinary-original-2330",
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = probe.main(["--tenant-id", unent_tenant, "--persona-id", pid, "--dsn", dsn])
        report_no_since = json.loads(buf.getvalue())
        assert rc == 0
        assert report_no_since["status"] == "no_post_release_positive_evidence"
        assert report_no_since["no_post_release_reason"] == "release_boundary_since_not_supplied"
        assert report_no_since["postgres_readonly"]["post_release_ordinary_positive_receipts"] == 0
        assert all(not r["in_post_release_window"] for r in report_no_since["postgres_readonly"]["recent_query_receipts"])

        # (g) Real PG ordinary CaseFile receipt with valid --since -> ok_readonly_verified + zero writes
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = probe.main(["--tenant-id", unent_tenant, "--persona-id", pid, "--dsn", dsn, "--since", t_cutoff])
        report_ord_ok = json.loads(buf.getvalue())
        assert rc == 0
        assert report_ord_ok["status"] == "ok_readonly_verified"
        assert report_ord_ok["verification_basis"] == "post_release_ordinary_receipts"
        assert report_ord_ok["postgres_readonly"]["post_release_ordinary_positive_receipts"] == 1
        assert report_ord_ok["postgres_readonly"]["recent_query_receipts_checked"] == 2
    finally:
        probe.search_owner_from_env = orig_owner
        probe._search_caller_grants = orig_grants
        probe.resolve_search_citation = orig_resolve


def test_read_hosted_search_eligibility_receipt_binding_and_release_boundary():
    """DEC03_8395_GENUINE_RECEIPT_WRONG_WORKFLOW unit regression:
    1. Non-ordinary receipts (manual_desk_research, non-case-file request_id, missing source_event_id,
       missing/mismatched persona_id, non-hybrid mode, mismatched workspace_id) stay informative
       without crediting post_release_ordinary_positive_receipts.
    2. Omitting --since never labels any receipt (desk or ordinary) as post-release.
    3. Authentic post-cutoff ordinary CaseFile receipts (DECISION_TYPES, case-file-<session>,
       valid source_event_id, hybrid, matching persona & workspace) credit ok_readonly_verified,
       and optional --decision-type/--source-event-id/--session-id filters narrow binding strictly.
    4. Owner-exact route remains intact with or without --since and does not falsely claim
       post-release receipts when none are bound.
    """
    import importlib.util
    import io
    from contextlib import redirect_stdout
    from datetime import datetime, timezone
    from services.knowledge.case_file import OwnerEndpoint

    probe_path = (
        Path(__file__).resolve().parents[3]
        / "docs/deployment/evidence/SEARCH-E2E-ELIGIBILITY-BEFORE-RANK-20261203/read_hosted_search_eligibility.py"
    )
    spec = importlib.util.spec_from_file_location("read_hosted_search_eligibility_unit", probe_path)
    assert spec is not None and spec.loader is not None
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)

    tenant = "isolated-case-2330"
    pid = "ordinary-2330"
    returned_status = {"paper-2330": {"is_test_origin": False, "matches_reader_index_policy": True}}
    cutoff = datetime(2026, 12, 3, 22, 0, 0, tzinfo=timezone.utc)
    after = datetime(2026, 12, 3, 22, 5, 0, tzinfo=timezone.utc)
    before = datetime(2026, 12, 3, 21, 55, 0, tzinfo=timezone.utc)

    desk_row = {
        "request_id": "desk-library-only", "persona_id": pid, "workspace_id": tenant,
        "retrieval_mode": "hybrid", "caller_decision_type": "manual_desk_research",
        "source_event_id": "desk-library-receipt", "attribution_missing_reason": None,
        "returned_ids": ["paper-2330"], "origin": "live_request", "recorded_at": after,
    }
    ordinary_row = {
        "request_id": "case-file-normal-original-momentum", "persona_id": pid, "workspace_id": tenant,
        "retrieval_mode": "hybrid", "caller_decision_type": "consult",
        "source_event_id": "ordinary-original-2330", "attribution_missing_reason": None,
        "returned_ids": ["paper-2330"], "origin": "live_request", "recorded_at": after,
    }

    # Non-ordinary desk lookup after cutoff is NOT credited, stays informative
    s_desk = probe._classify_query_receipts([desk_row], returned_status, tenant_id=tenant, persona_id=pid, since_dt=cutoff)
    assert s_desk["post_release_ordinary_positive_receipts"] == 0
    assert s_desk["post_release_non_ordinary_receipts_checked"] == 1
    assert s_desk["recent_query_receipts"][0]["in_post_release_window"] is True
    assert s_desk["recent_query_receipts"][0]["ordinary_case_file_bound"] is False
    assert set(s_desk["recent_query_receipts"][0]["ordinary_binding_issues"]) == {
        "non_ordinary_decision_type", "non_case_file_request_id",
    }

    # Unbound / malformed ordinary variants are all rejected with explicit reasons
    for bad_patch, expected_issue in [
        ({"request_id": "ad-hoc-123"}, "non_case_file_request_id"),
        ({"request_id": "case-file-"}, "non_case_file_request_id"),
        ({"source_event_id": None}, "missing_source_event_attribution"),
        ({"attribution_missing_reason": "missing:source_event_id"}, "missing_source_event_attribution"),
        ({"retrieval_mode": "keyword"}, "non_ordinary_retrieval_mode"),
        ({"persona_id": None}, "missing_persona_id"),
        ({"persona_id": "other-persona"}, "persona_mismatch"),
        ({"workspace_id": "other-tenant"}, "workspace_mismatch"),
    ]:
        bad_row = {**ordinary_row, **bad_patch}
        res = probe._classify_query_receipts([bad_row], returned_status, tenant_id=tenant, persona_id=pid, since_dt=cutoff)
        assert res["post_release_ordinary_positive_receipts"] == 0, bad_patch
        assert expected_issue in res["recent_query_receipts"][0]["ordinary_binding_issues"], bad_patch

    # Omitting --since never labels even an ordinary CaseFile receipt as post-release
    s_no_since = probe._classify_query_receipts([ordinary_row], returned_status, tenant_id=tenant, persona_id=pid, since_dt=None)
    assert s_no_since["release_boundary_supplied"] is False
    assert s_no_since["post_release_receipts_checked"] == 0
    assert s_no_since["post_release_ordinary_positive_receipts"] == 0
    assert s_no_since["unbound_release_boundary_receipts_checked"] == 1
    assert s_no_since["recent_query_receipts"][0]["in_post_release_window"] is False
    assert s_no_since["recent_query_receipts"][0]["ordinary_case_file_bound"] is True

    # Pre-cutoff ordinary receipt stays historical
    s_pre = probe._classify_query_receipts(
        [{**ordinary_row, "recorded_at": before}], returned_status, tenant_id=tenant, persona_id=pid, since_dt=cutoff,
    )
    assert s_pre["historical_receipts_checked"] == 1
    assert s_pre["post_release_ordinary_positive_receipts"] == 0

    # Authentic post-cutoff ordinary CaseFile receipt credits ok_readonly_verified via main()
    secret = "probe-unit-secret-32-bytes-minimum-key"
    ent_tok = encode_jwt_hs256(
        {
            "sub": "isolated-research", "roles": ["researcher"], "tenant_id": tenant,
            "license_scopes": ["internal", "open", "collector_public_web"],
            "entitlements": ["paper-research"], "exp": int(time.time()) + 300,
        },
        secret=secret,
    )
    cohorts = [{"source_type": "paper", "license_scope": "collector_public_web", "active_rows": 1,
                "excluded_test_origin_rows": 0, "index_candidate_non_test_rows": 1,
                "blocked_by_license_rows": 0, "blocked_by_entitlement_rows": 0, "blocked_by_other_acl_rows": 0}]

    orig_owner, orig_pg, orig_resolve = probe.search_owner_from_env, probe._inspect_postgres_readonly, probe.resolve_search_citation
    try:
        probe.search_owner_from_env = lambda *a, **kw: OwnerEndpoint("http://search.invalid", ent_tok)
        probe.resolve_search_citation = lambda *a, **kw: {
            "eligible": True, "knowledge_object_id": "paper-2330", "evidence_bundle_id": "b-2330", "source_type": "paper",
        }

        def _run_with_rows(rows_list, extra_args):
            probe._inspect_postgres_readonly = lambda *a, **kw: {
                "cohorts": cohorts,
                **probe._classify_query_receipts(
                    rows_list, returned_status, tenant_id=kw["tenant_id"], persona_id=kw["persona_id"],
                    since_dt=kw["since_dt"], decision_type=kw["decision_type"],
                    source_event_id=kw["source_event_id"], expected_request_id=kw["expected_request_id"],
                ),
            }
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = probe.main(["--tenant-id", tenant, "--persona-id", pid, "--reader", "persona_ordinary", "--dsn", "postgresql://mock", *extra_args])
            return rc, json.loads(buf.getvalue())

        rc, r_desk = _run_with_rows([desk_row], ["--since", cutoff.isoformat()])
        assert rc == 0 and r_desk["status"] == "no_post_release_positive_evidence"
        assert r_desk["no_post_release_reason"] == "only_non_ordinary_or_unbound_post_release_receipts"

        rc, r_omitted = _run_with_rows([ordinary_row], [])
        assert rc == 0 and r_omitted["status"] == "no_post_release_positive_evidence"
        assert r_omitted["no_post_release_reason"] == "release_boundary_since_not_supplied"

        rc, r_ok = _run_with_rows([ordinary_row, desk_row], ["--since", cutoff.isoformat()])
        assert rc == 0 and r_ok["status"] == "ok_readonly_verified"
        assert r_ok["verification_basis"] == "post_release_ordinary_receipts"
        assert r_ok["postgres_readonly"]["post_release_ordinary_positive_receipts"] == 1

        # Optional CLI filters narrow binding strictly
        rc, r_mismatch = _run_with_rows([ordinary_row], ["--since", cutoff.isoformat(), "--source-event-id", "other-evt"])
        assert rc == 0 and r_mismatch["status"] == "no_post_release_positive_evidence"

        rc, r_exact_filter = _run_with_rows(
            [ordinary_row],
            ["--since", cutoff.isoformat(), "--decision-type", "consult",
             "--source-event-id", "ordinary-original-2330", "--session-id", "normal-original-momentum"],
        )
        assert rc == 0 and r_exact_filter["status"] == "ok_readonly_verified"

        # Owner-exact route preserved without --since and does not falsely claim post-release receipts
        rc, r_owner_exact = _run_with_rows([desk_row], ["--ordinary-source-id", "paper-2330", "--ordinary-bundle-id", "b-2330"])
        assert rc == 0 and r_owner_exact["status"] == "ok_readonly_verified"
        assert r_owner_exact["verification_basis"] == "owner_exact_ordinary_citation"
    finally:
        probe.search_owner_from_env = orig_owner
        probe._inspect_postgres_readonly = orig_pg
        probe.resolve_search_citation = orig_resolve
