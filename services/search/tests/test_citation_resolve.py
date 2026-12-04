"""Tests for exact bounded per-tenant Search citation resolution."""
from __future__ import annotations

import copy
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from services.knowledge.evidence import (
    EvidenceBundle,
    EvidenceBundleBuilder,
    EvidenceItem,
    InMemoryEvidenceRepository,
    KnowledgeObject,
)
from services.knowledge.evidence.models import EvidenceValidationError
from services.runtime_auth_inbound import encode_jwt_hs256
from services.search.main import create_app
from services.source_ingestion.connectors import SourceRecord

JWT_SECRET = "citation-resolve-test-secret-0123456789"
SEARCH_SCOPES = ["operator", "research", "public"]


def _jwt(
    *,
    sub: str = "persona_cycle_controller",
    tenant_id: str = "tenant-a",
    roles: list[str] | None = None,
    access_scopes: list[str] | None = None,
    exp_offset: int = 600,
    secret: str = JWT_SECRET,
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": sub,
        "service": sub,
        "tenant_id": tenant_id,
        "allowed_tenants": [tenant_id],
        "roles": roles if roles is not None else ["researcher", "persona_session"],
        "iat": now,
        "exp": now + exp_offset,
    }
    if access_scopes is not None:
        claims["access_scopes"] = access_scopes
    return encode_jwt_hs256(claims, secret=secret)


class _PointReadOnlyRepository(InMemoryEvidenceRepository):
    """Mirrors PostgresStreamingEvidenceRepository: refuses whole-table lists."""

    def __init__(self) -> None:
        super().__init__()
        self.point_reads: list[tuple[str, str, Any]] = []

    def get_knowledge_object(self, knowledge_object_id: str, tenant_id: Any = None) -> KnowledgeObject | None:
        self.point_reads.append(("knowledge_object", knowledge_object_id, tenant_id))
        return super().get_knowledge_object(knowledge_object_id, tenant_id=tenant_id)

    def get_evidence_item(self, evidence_item_id: str, tenant_id: Any = None) -> EvidenceItem | None:
        self.point_reads.append(("evidence_item", evidence_item_id, tenant_id))
        return super().get_evidence_item(evidence_item_id, tenant_id=tenant_id)

    def get_bundle(self, evidence_bundle_id: str, tenant_id: Any = None) -> EvidenceBundle | None:
        self.point_reads.append(("evidence_bundle", evidence_bundle_id, tenant_id))
        return super().get_bundle(evidence_bundle_id, tenant_id=tenant_id)

    def list_knowledge_objects(self, *args: Any, **kwargs: Any):
        raise EvidenceValidationError("list_knowledge_objects forbidden on exact citation path")

    def list_evidence_items(self, *args: Any, **kwargs: Any):
        raise EvidenceValidationError("list_evidence_items forbidden on exact citation path")

    def list_bundles(self, *args: Any, **kwargs: Any):
        raise EvidenceValidationError("list_bundles forbidden on exact citation path")

    def list_source_records(self, *args: Any, **kwargs: Any):
        raise EvidenceValidationError("list_source_records forbidden on exact citation path")


class _ForbiddenRetrievalBackend:
    """Fails the test if exact citation read touches ranking or query logging."""

    def search(self, *args: Any, **kwargs: Any):
        raise AssertionError("exact citation resolution must not invoke retrieval_backend.search")

    def record_query(self, *args: Any, **kwargs: Any):
        raise AssertionError("exact citation resolution must not invoke retrieval_backend.record_query")

    def check_health(self) -> dict[str, Any]:
        return {"status": "ok", "backend": "fake"}


def _seed_record(
    repo: InMemoryEvidenceRepository,
    *,
    ko_id: str,
    bundle_id: str,
    tenant_id: str = "tenant-a",
    source_type: str = "news",
    access_scope: list[str] | None = None,
    item_access_scope: list[str] | None = None,
    bundle_access_scope: list[str] | None = None,
    license_scope: str = "internal",
    bundle_license_scope: str | None = None,
    persona_scope: tuple[str, ...] = (),
    workspace_scope: tuple[str, ...] = (),
    environment_scope: tuple[str, ...] = ("paper",),
    connector_id: str = "collector-news-rss",
    item_content_ref: str = "https://news.example/article/2330",
    title: str = "TSMC earnings momentum note",
    text: str = "Ordinary business coverage for 2330 with private_marker_never_return.",
    ko_metadata: dict[str, Any] | None = None,
    item_metadata: dict[str, Any] | None = None,
    bundle_metadata: dict[str, Any] | None = None,
    available_time: datetime | None = None,
    citation_refs: list[str] | None = None,
) -> KnowledgeObject:
    now = datetime.now(timezone.utc)
    eff_avail = available_time or (now - timedelta(hours=1))
    eff_access = access_scope if access_scope is not None else ["research"]
    src = SourceRecord(
        source_id=f"src-{ko_id}",
        connector_id=connector_id,
        source_type=source_type,
        title=title,
        content_ref=item_content_ref,
        status="normalized",
        metadata={"tenant_id": tenant_id, "license_scope": license_scope, "access_scope": eff_access},
        trace_id=f"trace-{ko_id}",
    )
    repo.add_source_record(src)
    item = EvidenceItem(
        evidence_item_id=f"evi-{ko_id}",
        source_id=src.source_id,
        item_type="text_chunk",
        content_ref=item_content_ref,
        citation_label=f"cite:{ko_id}",
        body=text,
        event_time=now - timedelta(hours=2),
        available_time=eff_avail,
        access_scope=item_access_scope if item_access_scope is not None else eff_access,
        metadata={"tenant_id": tenant_id, **(item_metadata or {})},
    )
    repo.add_evidence_item(item)
    bundle = EvidenceBundle(
        evidence_bundle_id=bundle_id,
        source_ids=[src.source_id],
        evidence_item_ids=[item.evidence_item_id],
        summary=text,
        citation_refs=citation_refs if citation_refs is not None else [item.citation_label],
        confidence=0.9,
        license_scope=bundle_license_scope or license_scope,
        access_scope=bundle_access_scope if bundle_access_scope is not None else eff_access,
        created_by="source-ingest",
        available_time=eff_avail,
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
        text=text,
        source_type=source_type,
        license_scope=license_scope,
        access_scope=eff_access,
        environment_scope=environment_scope,
        persona_scope=persona_scope,
        workspace_scope=workspace_scope,
        metadata={"tenant_id": tenant_id, **(ko_metadata or {})},
    )
    return repo.add_knowledge_object(ko)


def _body(
    ko_id: str,
    bundle_id: str,
    *,
    tenant_id: str = "tenant-a",
    persona_id: str = "persona-1",
    purpose: str = "decision_case_file",
    source_types: list[str] | None = None,
    filters: dict[str, Any] | None = None,
    access_scopes: list[str] | None = None,
    actor_ref: str = "persona_cycle_controller",
    role_refs: list[str] | None = None,
) -> dict[str, Any]:
    roles = role_refs if role_refs is not None else ["researcher", "persona_session"]
    return {
        "knowledge_object_id": ko_id,
        "evidence_bundle_id": bundle_id,
        "actor_ref": actor_ref,
        "role_refs": roles,
        "purpose": purpose,
        "persona_id": persona_id,
        "workspace_id": tenant_id,
        "source_types": (
            source_types
            if source_types is not None
            else ["news", "social", "paper", "filing", "macro", "internal_note"]
        ),
        "environment": "paper",
        "filters": filters,
        "require_citations": True,
        "shared_visibility_only": True,
        "access_context": {
            "actor_ref": actor_ref,
            "persona_id": persona_id,
            "workspace_id": tenant_id,
            "role_refs": roles,
            "environment": "paper",
            "access_scopes": access_scopes if access_scopes is not None else list(SEARCH_SCOPES),
            "license_scopes": ["internal", "open"],
            "sensitivity_scopes": ["public", "internal"],
            "tenant_id": tenant_id,
        },
    }


@pytest.fixture
def citation_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PANTHEON_SEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_SEARCH_JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("PANTHEON_SEARCH_BACKEND", "jsonl")
    repo = _PointReadOnlyRepository()
    index_path = tmp_path / "search-index.jsonl"
    app = create_app(
        index_store_path=index_path,
        evidence_store_path=tmp_path / "unused-evidence.jsonl",
        materialize_store_path=tmp_path / "materialize.jsonl",
        pipeline_store_path=tmp_path / "pipeline.jsonl",
        retrieval_backend=_ForbiddenRetrievalBackend(),
        evidence_repository=repo,
    )
    client = TestClient(app)
    token = _jwt(access_scopes=SEARCH_SCOPES)
    headers = {"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-a"}
    return client, repo, headers, index_path


def test_eligible_business_source_without_literal_public_flag_uses_three_point_reads_and_no_writes(citation_env):
    client, repo, headers, index_path = citation_env
    # Real business corpus uses access_scope=["research"], not literal "public",
    # and natural-language content resemblance must not trigger test rejection.
    _seed_record(
        repo,
        ko_id="ko-news-2330",
        bundle_id="evbundle-news-2330",
        source_type="news",
        access_scope=["research"],
        title="Deployed E2E Taiwan equity mean-reversion hypothesis discussion",
        text="Controlled research evidence for the deployed owner chain run_token=discussion-only in real news.",
    )
    repo.point_reads.clear()
    resp = client.post(
        "/api/search/v2/citations/resolve",
        json=_body("ko-news-2330", "evbundle-news-2330"),
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["eligible"] is True
    assert payload["reason"] is None
    assert payload["knowledge_object_id"] == "ko-news-2330"
    assert payload["evidence_bundle_id"] == "evbundle-news-2330"
    assert payload["source_type"] == "news"
    assert payload["shared_visibility"] is True
    # Zero raw text or URLs in receipt.
    serialized = json.dumps(payload)
    assert "Controlled research evidence" not in serialized
    assert "https://news.example" not in serialized
    assert "private_marker_never_return" not in serialized
    # Exactly 3 tenant-scoped point reads; zero snapshots emitted.
    assert repo.point_reads == [
        ("knowledge_object", "ko-news-2330", "tenant-a"),
        ("evidence_item", "evi-ko-news-2330", "tenant-a"),
        ("evidence_bundle", "evbundle-news-2330", "tenant-a"),
    ]
    assert not index_path.exists() or index_path.read_text(encoding="utf-8").strip() == ""


def test_bundle_changed_and_deleted_and_foreign_tenant(citation_env):
    client, repo, headers, _index_path = citation_env
    _seed_record(repo, ko_id="ko-shared", bundle_id="evbundle-v2", source_type="paper")
    _seed_record(repo, ko_id="ko-foreign", bundle_id="evbundle-foreign", tenant_id="tenant-b", source_type="paper")

    # Source changed (stored bundle is v2, archived citation expects v1)
    changed = client.post(
        "/api/search/v2/citations/resolve",
        json=_body("ko-shared", "evbundle-v1"),
        headers=headers,
    )
    assert changed.status_code == 200
    assert changed.json()["eligible"] is False
    assert changed.json()["reason"] == "bundle_mismatch"
    assert changed.json()["source_type"] is None

    # Deleted / nonexistent source
    deleted = client.post(
        "/api/search/v2/citations/resolve",
        json=_body("ko-deleted", "evbundle-deleted"),
        headers=headers,
    )
    assert deleted.status_code == 200
    assert deleted.json()["eligible"] is False
    assert deleted.json()["reason"] == "citation_not_accessible"

    # Foreign tenant record returns identical opaque reason (no existence leak)
    foreign = client.post(
        "/api/search/v2/citations/resolve",
        json=_body("ko-foreign", "evbundle-foreign"),
        headers=headers,
    )
    assert foreign.status_code == 200
    assert foreign.json()["eligible"] is False
    assert foreign.json()["reason"] == "citation_not_accessible"


@pytest.mark.parametrize(
    "marker_layer,kwargs",
    [
        ("ko_connector", {"ko_metadata": {"connector_id": "hosted-all12-h12-20261027-conn"}}),
        ("evidence_item_content_ref", {"item_content_ref": "urn:pantheon:l12-e2e:item-only-token"}),
        ("evidence_item_metadata", {"item_metadata": {"e2e_run_token": "item-only-run"}}),
        ("evidence_bundle_connector", {"bundle_metadata": {"connector_id": "conn-l12-e2e-bundle-only"}}),
        ("evidence_bundle_provider", {"bundle_metadata": {"provider": "L12 deployed E2E controlled source"}}),
        ("evidence_bundle_data_origin", {"bundle_metadata": {"data_origin": "fixture"}}),
    ],
)
def test_upstream_test_provenance_on_ko_item_or_bundle_rejected_and_opt_in_ignored(
    citation_env, marker_layer, kwargs
):
    client, repo, headers, _index_path = citation_env
    ko_id = f"ko-e2e-{marker_layer}"
    bundle_id = f"evbundle-{marker_layer}"
    _seed_record(repo, ko_id=ko_id, bundle_id=bundle_id, source_type="internal_note", **kwargs)

    # Even if caller attempts include_test_origin=True under decision_case_file, it is forced off.
    resp = client.post(
        "/api/search/v2/citations/resolve",
        json=_body(ko_id, bundle_id, filters={"include_test_origin": True}),
        headers=headers,
    )
    assert resp.status_code == 200
    assert resp.json()["eligible"] is False
    assert resp.json()["reason"] == "test_origin"


@pytest.mark.parametrize(
    "case_name,seed_kwargs",
    [
        ("persona_specific", {"persona_scope": ("persona-1",)}),
        ("workspace_specific", {"workspace_scope": ("tenant-a",)}),
        ("private_visibility_ko", {"ko_metadata": {"visibility": "private"}}),
        ("private_visibility_item", {"item_metadata": {"memory_layer": "persona_private"}}),
        ("private_visibility_bundle", {"bundle_metadata": {"private": True}}),
        ("restricted_access_ko", {"access_scope": ["risk-committee"]}),
        ("restricted_access_item", {"item_access_scope": ["risk-committee"]}),
        ("restricted_access_bundle", {"bundle_access_scope": ["risk-committee"]}),
        ("restricted_license_ko", {"license_scope": "vendor_restricted"}),
        ("restricted_license_bundle", {"bundle_license_scope": "vendor_restricted"}),
        ("restricted_sensitivity_item", {"item_metadata": {"sensitivity": "confidential"}}),
        ("restricted_capital_pool", {"ko_metadata": {"capital_pool_scope": ["pool-secret"]}}),
        ("future_available_time", {"available_time": datetime.now(timezone.utc) + timedelta(days=2)}),
        ("non_paper_env", {"environment_scope": ("live",)}),
    ],
)
def test_private_and_restricted_records_collapse_to_opaque_not_accessible_without_existence_oracle(
    citation_env, case_name, seed_kwargs
):
    client, repo, headers, _index_path = citation_env
    ko_id = f"ko-restricted-{case_name}"
    bundle_id = f"evbundle-restricted-{case_name}"
    _seed_record(repo, ko_id=ko_id, bundle_id=bundle_id, **seed_kwargs)

    # Both exact bundle AND wrong bundle return identical opaque reason: zero existence oracle.
    for queried_bundle in (bundle_id, "wrong-bundle-probe"):
        resp = client.post(
            "/api/search/v2/citations/resolve",
            json=_body(ko_id, queried_bundle),
            headers=headers,
        )
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["eligible"] is False
        assert payload["reason"] == "citation_not_accessible"
        assert payload["source_type"] is None


def test_credentials_and_scope_refused_and_repo_failure_does_not_leak_exception(citation_env, monkeypatch):
    client, repo, _headers, _index_path = citation_env
    _seed_record(repo, ko_id="ko-ok", bundle_id="evbundle-ok")
    body = _body("ko-ok", "evbundle-ok")

    # Missing token -> 401
    assert client.post("/api/search/v2/citations/resolve", json=body).status_code == 401
    # Expired token -> 401
    expired = _jwt(exp_offset=-60, access_scopes=SEARCH_SCOPES)
    assert client.post(
        "/api/search/v2/citations/resolve",
        json=body,
        headers={"Authorization": f"Bearer {expired}"},
    ).status_code == 401
    # Insufficient role -> 403
    viewer = _jwt(roles=["viewer"], access_scopes=SEARCH_SCOPES)
    assert client.post(
        "/api/search/v2/citations/resolve",
        json=_body("ko-ok", "evbundle-ok", role_refs=["viewer"]),
        headers={"Authorization": f"Bearer {viewer}"},
    ).status_code == 403
    # Scope escalation beyond token access_scopes -> 403
    narrow = _jwt(access_scopes=["public"])
    assert client.post(
        "/api/search/v2/citations/resolve",
        json=body,
        headers={"Authorization": f"Bearer {narrow}"},
    ).status_code == 403
    # Cross-tenant body claim -> 403
    foreign_jwt = _jwt(tenant_id="tenant-b", access_scopes=SEARCH_SCOPES)
    assert client.post(
        "/api/search/v2/citations/resolve",
        json=body,
        headers={"Authorization": f"Bearer {foreign_jwt}"},
    ).status_code == 403

    # Unexpected backend error returns fixed 503 without leaking internal DSN/secret text
    def broken(*args: Any, **kwargs: Any):
        raise RuntimeError("postgresql://secret-user:secret-pass@db/internal")

    monkeypatch.setattr(repo, "get_knowledge_object", broken)
    valid = _jwt(access_scopes=SEARCH_SCOPES)
    err = client.post(
        "/api/search/v2/citations/resolve",
        json=body,
        headers={"Authorization": f"Bearer {valid}"},
    )
    assert err.status_code == 503
    assert err.json() == {"detail": "search_evidence_repository_unavailable"}
    assert "secret-pass" not in err.text


def test_owner_read_parsing_failures_return_sanitized_503_without_leaking_private_values(
    citation_env, monkeypatch
):
    """Owner deserialization errors must never return HTTP 400 or leak stored private values."""
    client, repo, headers, _index_path = citation_env
    ko = _seed_record(
        repo,
        ko_id="ko-private-malformed",
        bundle_id="evbundle-private-malformed",
        persona_scope=("private-owner",),
        ko_metadata={"visibility": "private"},
    )
    stored_bundle = repo.get_bundle(ko.evidence_bundle_id, tenant_id="tenant-a")
    assert stored_bundle is not None

    # 1. Invalid caller request still returns HTTP 400 before touching the repository.
    repo.point_reads.clear()
    bad_req = client.post(
        "/api/search/v2/citations/resolve",
        json=_body("   ", "evbundle-private-malformed"),
        headers=headers,
    )
    assert bad_req.status_code == 400
    assert repo.point_reads == []

    # 2. Private KnowledgeObject with malformed upstream EvidenceBundle confidence:
    # EvidenceBundle.from_dict raises ValueError containing the raw stored value.
    malformed_bundle_dict = {**stored_bundle.to_dict(), "confidence": "PRIVATE_SOURCE_VALUE_REVIEW_SENTINEL"}
    monkeypatch.setattr(repo, "get_bundle", lambda *a, **k: EvidenceBundle.from_dict(malformed_bundle_dict))
    resp_bundle = client.post(
        "/api/search/v2/citations/resolve",
        json=_body("ko-private-malformed", "evbundle-private-malformed"),
        headers=headers,
    )
    assert resp_bundle.status_code == 503
    assert resp_bundle.json() == {"detail": "search_evidence_repository_unavailable"}
    assert "PRIVATE_SOURCE_VALUE_REVIEW_SENTINEL" not in resp_bundle.text
    assert "private" not in resp_bundle.text.lower()

    # 3. Repository EvidenceValidationError / ValueError on item, KO, or refresh also returns sanitized 503.
    def _bad_item(*_a: Any, **_k: Any):
        raise ValueError("PRIVATE_ITEM_VALUE_SENTINEL")

    monkeypatch.setattr(repo, "get_evidence_item", _bad_item)
    resp_item = client.post(
        "/api/search/v2/citations/resolve",
        json=_body("ko-private-malformed", "evbundle-private-malformed"),
        headers=headers,
    )
    assert resp_item.status_code == 503
    assert resp_item.json() == {"detail": "search_evidence_repository_unavailable"}
    assert "PRIVATE_ITEM_VALUE_SENTINEL" not in resp_item.text

    def _bad_ko(*_a: Any, **_k: Any):
        raise EvidenceValidationError("PRIVATE_KO_VALIDATION_SENTINEL")

    monkeypatch.setattr(repo, "get_knowledge_object", _bad_ko)
    resp_ko = client.post(
        "/api/search/v2/citations/resolve",
        json=_body("ko-private-malformed", "evbundle-private-malformed"),
        headers=headers,
    )
    assert resp_ko.status_code == 503
    assert resp_ko.json() == {"detail": "search_evidence_repository_unavailable"}
    assert "PRIVATE_KO_VALIDATION_SENTINEL" not in resp_ko.text

    def _bad_refresh(*_a: Any, **_k: Any):
        raise EvidenceValidationError("PRIVATE_REFRESH_SENTINEL")

    monkeypatch.setattr(repo, "reload", _bad_refresh)
    resp_refresh = client.post(
        "/api/search/v2/citations/resolve",
        json=_body("ko-private-malformed", "evbundle-private-malformed"),
        headers=headers,
    )
    assert resp_refresh.status_code == 503
    assert resp_refresh.json() == {"detail": "search_evidence_repository_unavailable"}
    assert "PRIVATE_REFRESH_SENTINEL" not in resp_refresh.text
