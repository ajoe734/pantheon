"""End-to-end served Search request -> signed replay_context -> read-only evaluator tests."""
from __future__ import annotations

from datetime import datetime, timezone
from itertools import permutations
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from services.knowledge.evidence import EvidenceBundleBuilder, EvidenceItem, JsonlEvidenceRepository
from services.knowledge.evidence.models import KnowledgeObject
from services.runtime_auth_inbound import encode_jwt_hs256
from services.search.evaluation import replay_context, replay_rankings, run_retrieval_eval as runner
from services.search.evaluation.replay_context import (
    MAX_REPLAY_CONTEXT_BYTES,
    SIGNING_KEY_ENV,
    ReplayContextError,
    build_replay_context,
    configured_signing_key,
    serialized_replay_context_bytes,
)
from services.search.filters import SearchAccessContext, SearchRequest
from services.search.index_pipeline import _knowledge_object_to_retrieval_record
from services.search.pg_retrieval import PostgresRetrievalBackend, RetrievalHitItem
from services.search.tests.test_index_one_active_row_per_page import dsn as pgvector_dsn  # noqa: F401 - fixture
from services.source_ingestion.connectors import SourceRecord

VOCAB = ("營收", "法說", "毛利", "訂單", "庫存", "匯率", "殖利", "擴產")
QUERIES = [" ".join(words) for words in permutations(VOCAB, 3)][:155]
TEST_KEY = "isolated-served-context-test-key"
JWT_SECRET = "served-context-jwt-test-secret"
NOW = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)


def _corpus(path: Path, tenant: str = "default") -> JsonlEvidenceRepository:
    repository = JsonlEvidenceRepository(path)
    common = " ".join(VOCAB)
    for name, text, access, persona_scope, relevance in (
        ("allowed", f"{common} 財報 法說 成長", ("research",), (), 0.5),
        ("restricted", f"{common} 機密 委員會", ("risk-committee",), (), 0.9),
        ("other-persona", f"{common} 他人 備忘", ("research",), ("other-persona",), 0.9),
    ):
        src = SourceRecord(
            source_id=f"src-{name}",
            connector_id="notes",
            source_type="internal_note",
            title=name,
            content_ref=f"note://{name}",
            metadata={"tenant_id": tenant, "access_scope": list(access)},
        )
        item = EvidenceItem(
            evidence_item_id=f"evi-{name}",
            source_id=src.source_id,
            item_type="text_chunk",
            content_ref=f"note://{name}#1",
            citation_label=f"{name}#1",
            body=text,
            access_scope=list(access),
            metadata={"tenant_id": tenant},
        )
        bundle = EvidenceBundleBuilder(repository).build_bundle(
            source_records=[src],
            evidence_items=[item],
            summary=name,
            created_by="test",
            evidence_bundle_id=f"bundle-{name}",
        )
        repository.add_knowledge_object(
            KnowledgeObject(
                knowledge_object_id=f"ko-{name}",
                source_id=src.source_id,
                evidence_item_id=item.evidence_item_id,
                evidence_bundle_id=bundle.evidence_bundle_id,
                title=name,
                text=text,
                source_type="internal_note",
                license_scope="internal",
                access_scope=list(access),
                persona_scope=list(persona_scope),
                metadata={"tenant_id": tenant, "relevance_score": relevance},
            )
        )
    return repository


def _client_with_backend(tmp_path: Path, monkeypatch, backend, repository=None) -> TestClient:
    monkeypatch.setenv("SEARCH_INDEX_STORE_BACKEND", "jsonl")
    monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "jsonl")
    from services.search.main import create_app

    return TestClient(
        create_app(
            index_store_path=tmp_path / "i.jsonl",
            evidence_store_path=tmp_path / "e.jsonl",
            materialize_store_path=tmp_path / "m.jsonl",
            pipeline_store_path=tmp_path / "p.jsonl",
            durable_index_only=True,
            retrieval_backend=backend,
            evidence_repository=repository,
        )
    )


@pytest.mark.parametrize("path", ["/api/search/query", "/api/search/v2/query"])
def test_http_query_passes_normalized_request_resolved_context_and_raw_query(tmp_path, monkeypatch, path):
    import time

    monkeypatch.setenv("PANTHEON_SEARCH_AUTH_MODE", "strict")
    monkeypatch.setenv("PANTHEON_SEARCH_JWT_SECRET", JWT_SECRET)
    token = encode_jwt_hs256(
        {
            "sub": "svc-research",
            "tenant_id": "tenant-served",
            "roles": ["researcher", "analyst"],
            "access_scopes": ["research", "public"],
            "license_scopes": ["internal", "open"],
            "sensitivity_scopes": ["public", "internal"],
            "entitlements": ["feed-a"],
            "allowed_personas": ["persona-1"],
            "allowed_workspaces": ["ws-1"],
            "exp": int(time.time()) + 600,
        },
        secret=JWT_SECRET,
    )
    backend = Mock()
    backend.check_health.return_value = {"status": "ok", "backend": "postgres_pgvector"}
    backend.search.return_value = []

    raw_query = "  台積電 法說  "
    body = {
        "query": raw_query,
        "retrieval_mode": "hybrid",
        "request_id": "req-served-1",
        "purpose": "decision_case_file",
        "source_types": [" news ", "internal_note"],
        "time_window": {"since": "2026-01-01T08:00:00+08:00", "until": "2026-01-02T00:00:00Z"},
        "filters": {"include_test_origin": True, "available_time_lte": "2026-12-01T00:00:00Z"},
        "keyword_terms": [" 2330 ", "台積電", "2330"],
        "require_citations": False,
        "caller_decision_type": "weight_change",
        "source_event_id": "ooda-persona-" + "a" * 64,
        "access_context": {
            "persona_id": "persona-1",
            "workspace_id": "ws-1",
            "tenant_id": "tenant-served",
            "role_refs": ["researcher"],
            "environment": "paper",
            "access_scopes": ["research"],
            "license_scopes": ["internal"],
            "sensitivity_scopes": ["internal"],
            "capital_pool_scopes": ["pool-a"],
            "entitlements": ["feed-a"],
            "as_of": "2026-12-10T08:00:00+08:00",
        },
    }
    with _client_with_backend(tmp_path, monkeypatch, backend) as client:
        resp = client.post(path, json=body, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert "replay_context" not in payload
    assert "signature" not in payload

    kwargs = backend.record_query.call_args.kwargs
    assert kwargs["query"] == raw_query
    req = kwargs["request"]
    ctx = kwargs["context"]
    assert isinstance(req, SearchRequest)
    assert isinstance(ctx, SearchAccessContext)
    assert req.query == raw_query.strip()
    assert req.filters.source_types == ("news", "internal_note")
    assert req.filters.event_time_gte == "2026-01-01T00:00:00Z"
    assert req.filters.event_time_lte == "2026-01-02T00:00:00Z"
    assert req.filters.include_test_origin is False
    assert req.keyword_terms == ("2330", "台積電")
    assert req.require_citations is False
    assert ctx.tenant_id == "tenant-served"
    assert ctx.role_refs == ("researcher",)
    assert ctx.entitlements == ("feed-a",)

    entry = build_replay_context(
        req,
        ctx,
        query_log_id="00000000-0000-0000-0000-000000000001",
        signing_key=TEST_KEY.encode("utf-8"),
        query_text=raw_query,
    )
    assert entry["filters"]["include_test_origin"] is False
    assert entry["keyword_terms"] == ["2330", "台積電"]
    assert entry["entitlements"] == ["feed-a"]


@pytest.mark.parametrize("raw_key", [None, "", "   \t\n  "])
def test_missing_or_blank_signing_key_serves_200_with_null_receipt_and_eval_refuses(tmp_path, monkeypatch, raw_key):
    if raw_key is None:
        monkeypatch.delenv(SIGNING_KEY_ENV, raising=False)
    else:
        monkeypatch.setenv(SIGNING_KEY_ENV, raw_key)
    assert configured_signing_key() is None

    # Exercise real PostgresRetrievalBackend.record_query transaction logic against a fake connection.
    executed: list[tuple[str, tuple]] = []

    class _FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def execute(self, sql, params=()):
            executed.append((sql, params))

        def fetchone(self):
            return {"query_log_id": executed[-1][1][0]}

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def cursor(self):
            return _FakeCursor()

        def commit(self):
            return None

    backend = PostgresRetrievalBackend(
        dsn="postgresql://unused/unused",
        embedding_engine=Mock(dimension=1024, model_name="test-model"),
    )
    backend._get_connection = lambda **kwargs: _FakeConn()  # type: ignore[method-assign]
    backend.check_health = lambda: {"status": "ok", "backend": "postgres_pgvector"}  # type: ignore[method-assign]
    backend.setup_schema = lambda *a, **k: False  # type: ignore[method-assign]
    backend.search = lambda **kwargs: []  # type: ignore[method-assign]

    with _client_with_backend(tmp_path, monkeypatch, backend) as client:
        resp = client.post(
            "/api/search/v2/query",
            json={
                "query": "台積電",
                "retrieval_mode": "hybrid",
                "request_id": "req-no-key",
                "access_context": {"persona_id": "p1", "workspace_id": "w1"},
            },
        )
    assert resp.status_code == 200, resp.text
    assert "replay_context" not in resp.text
    insert_calls = [p for sql, p in executed if "INSERT INTO retrieval_query_log" in sql]
    assert len(insert_calls) == 1
    assert insert_calls[0][-1] is None

    row = {
        "query_log_id": insert_calls[0][0],
        "tenant_id": "default",
        "persona_id": "p1",
        "workspace_id": "w1",
        "persona_private": True,
        "origin": "live_request",
        "request_id": "req-no-key",
        "query_text": "台積電",
        "recorded_at": NOW,
        "retrieval_mode": "hybrid",
        "model_name": "test-model",
        "returned_source_event_ids": ["evi-allowed"],
        "latency_ms": 1.0,
        "replay_context": None,
    }
    ranked, refusals = runner.replay_batch(
        [row],
        {row["query_log_id"]: {"evi-allowed"}},
        dsn="postgresql://unused/unused",
        contexts_path=None,
        evidence_store=None,
    )
    assert ranked == []
    assert [r["reason"] for r in refusals] == ["access_context_unavailable"]


def test_signing_or_oversize_failure_returns_501_without_leaking_secrets_or_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv(SIGNING_KEY_ENV, "super-secret-signing-key-value")

    backend = PostgresRetrievalBackend(
        dsn="postgresql://unused/unused",
        embedding_engine=Mock(dimension=1024, model_name="test-model"),
    )
    backend.check_health = lambda: {"status": "ok", "backend": "postgres_pgvector"}  # type: ignore[method-assign]
    backend.setup_schema = lambda *a, **k: False  # type: ignore[method-assign]
    backend.search = lambda **kwargs: []  # type: ignore[method-assign]
    backend._get_connection = Mock(side_effect=AssertionError("DB must not be opened if signing fails"))  # type: ignore[method-assign]

    # Force a failure during build_replay_context carrying secret/permission details in the exception message.
    def _boom(*args, **kwargs):
        raise ReplayContextError("access_context_oversized", "super-secret-signing-key-value secret-entitlement-feed")

    monkeypatch.setattr("services.search.pg_retrieval.build_replay_context", _boom)

    with _client_with_backend(tmp_path, monkeypatch, backend) as client:
        resp = client.post(
            "/api/search/v2/query",
            json={
                "query": "台積電",
                "retrieval_mode": "hybrid",
                "request_id": "req-fail",
                "access_context": {
                    "persona_id": "p1",
                    "workspace_id": "w1",
                    "entitlements": ["secret-entitlement-feed"],
                    "access_scopes": ["secret-committee-scope"],
                },
            },
        )
    assert resp.status_code == 501
    assert resp.json() == {"detail": "retrieval_query_log_unavailable"}
    assert "super-secret-signing-key-value" not in resp.text
    assert "secret-entitlement-feed" not in resp.text
    assert "secret-committee-scope" not in resp.text


def test_structured_alpha_query_with_signing_key_serves_200_with_null_receipt(monkeypatch):
    monkeypatch.setenv(SIGNING_KEY_ENV, TEST_KEY)
    executed: list[tuple[str, tuple]] = []

    class _FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def execute(self, sql, params=()):
            executed.append((sql, params))

        def fetchone(self):
            return {"query_log_id": executed[-1][1][0]}

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def cursor(self):
            return _FakeCursor()

        def commit(self):
            return None

    backend = PostgresRetrievalBackend(
        dsn="postgresql://unused/unused",
        embedding_engine=Mock(dimension=1024, model_name="test-model"),
    )
    backend._get_connection = lambda **kwargs: _FakeConn()  # type: ignore[method-assign]

    ctx = SearchAccessContext(tenant_id="default", persona_id="p1", workspace_id="w1")
    req = SearchRequest(
        request_id="req-alpha-1",
        query="",
        retrieval_mode="structured_alpha",
        structured_alpha={"dataset_ref": "ds-1", "rule": {"field": "pe", "op": "lt", "value": 20}},
        persona_id="p1",
        workspace_id="w1",
    )
    with pytest.raises(ReplayContextError, match="access_context_invalid"):
        build_replay_context(
            req,
            ctx,
            query_log_id="00000000-0000-0000-0000-000000000001",
            signing_key=TEST_KEY.encode("utf-8"),
        )

    qid = backend.record_query(
        context=ctx,
        request_id=req.request_id,
        query="",
        retrieval_mode="structured_alpha",
        hits=[],
        latency_ms=1.0,
        request=req,
    )
    assert qid
    insert_calls = [p for sql, p in executed if "INSERT INTO retrieval_query_log" in sql]
    assert len(insert_calls) == 1
    assert insert_calls[0][-1] is None


def test_replay_context_byte_bound_and_storage_manifest_registration():
    key = TEST_KEY.encode("utf-8")
    ctx = SearchAccessContext(
        tenant_id="default",
        persona_id="p1",
        workspace_id="w1",
        access_scopes=("research",),
        entitlements=("feed-a",),
    )
    req_typical = SearchRequest(
        request_id="case-file-ooda-persona-" + "a" * 64,
        query="台積電 法說 毛利",
        retrieval_mode="hybrid",
        persona_id="p1",
        workspace_id="w1",
        source_types=("news", "social", "paper"),
    )
    typical = build_replay_context(
        req_typical, ctx, query_log_id="00000000-0000-0000-0000-000000000001", signing_key=key
    )
    assert serialized_replay_context_bytes(typical) <= MAX_REPLAY_CONTEXT_BYTES

    req_max_terms = SearchRequest(
        request_id="case-file-ooda-persona-" + "b" * 64,
        query="台積電 法說 毛利",
        retrieval_mode="hybrid",
        persona_id="p1",
        workspace_id="w1",
        keyword_terms=[f"{i:02d}" + "字" * 62 for i in range(16)],
    )
    max_terms_entry = build_replay_context(
        req_max_terms, ctx, query_log_id="00000000-0000-0000-0000-000000000002", signing_key=key
    )
    assert serialized_replay_context_bytes(max_terms_entry) <= MAX_REPLAY_CONTEXT_BYTES

    ctx_huge = SearchAccessContext(
        tenant_id="default",
        persona_id="p1",
        workspace_id="w1",
        entitlements=[f"entitlement-{i:04d}-" + "x" * 64 for i in range(120)],
    )
    req_huge = SearchRequest(request_id="req-huge", query="台積電", persona_id="p1", workspace_id="w1")
    with pytest.raises(ReplayContextError, match="access_context_oversized"):
        build_replay_context(req_huge, ctx_huge, query_log_id="00000000-0000-0000-0000-000000000003", signing_key=key)

    manifest = json.loads((Path(__file__).resolve().parents[3] / "docs/operations/storage-manifest.json").read_text())
    entry = next(e for e in manifest["entries"] if e.get("name") == "retrieval_query_log")
    assert entry["owner"] == "search"
    assert entry["bound_status"] == "unreviewed"
    for field in ("cadence", "size", "count_at_hosted_scale", "growth_per_day", "cap", "cleanup", "bound_proof"):
        assert entry.get(field), f"missing {field} in retrieval_query_log manifest entry"
    assert entry["bound_proof"] == {
        "file": "services/search/evaluation/replay_context.py",
        "contains": "MAX_REPLAY_CONTEXT_BYTES = 8192",
    }


# ---- isolated PostgreSQL integration --------------------------------------


class _FixedVectors:
    dimension = 1024
    model_name = "test-vectors"
    manifest = {"revision": "test"}

    def is_ready(self):
        return True

    def embed_query(self, query):
        return [1.0] + [0.0] * 1023

    def embed_documents(self, texts):
        return [[1.0] + [0.0] * 1023 for _ in texts]


@pytest.fixture
def pg_served_env(tmp_path, monkeypatch, pgvector_dsn):
    pytest.importorskip("ranx")
    from services.search import pg_retrieval

    monkeypatch.setattr(pg_retrieval, "LocalEmbeddingEngine", _FixedVectors)
    monkeypatch.setattr(pg_retrieval, "lexical_text", str)
    monkeypatch.setattr(replay_rankings, "lexical_text", str)

    tenant = f"srv-{uuid.uuid4().hex[:10]}"
    store_path = tmp_path / "evidence.jsonl"
    repository = _corpus(store_path, tenant)
    backend = pg_retrieval.PostgresRetrievalBackend(pgvector_dsn)
    backend.setup_schema()
    records = [_knowledge_object_to_retrieval_record(ko, repository) for ko in repository.list_knowledge_objects()]
    vec = _FixedVectors().embed_documents(["x"])[0]
    assert backend.upsert_documents([r.__class__(**{**r.__dict__, "embedding": vec}) for r in records]) == len(records)

    yield SimpleNamespace(
        dsn=pgvector_dsn,
        tenant=tenant,
        store=store_path,
        repository=repository,
        backend=backend,
        tmp_path=tmp_path,
    )

    with psycopg.connect(pgvector_dsn, autocommit=True) as conn:
        conn.execute("SET row_security = off")
        conn.execute("DELETE FROM retrieval_query_labels WHERE tenant_id = %s", (tenant,))
        conn.execute("DELETE FROM retrieval_query_log WHERE tenant_id = %s", (tenant,))
    for record in records:
        backend.delete_document(record.id, tenant_id=record.tenant_id, hard=True)


def test_pg_http_served_query_persists_signed_receipt_and_replay_reads_back_readonly(pg_served_env, monkeypatch):
    monkeypatch.setenv(SIGNING_KEY_ENV, TEST_KEY)
    monkeypatch.setenv("IR_DATASETS_HOME", str(pg_served_env.tmp_path / "ir"))
    monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "jsonl")

    raw_query = "  營收 法說  "
    with _client_with_backend(pg_served_env.tmp_path, monkeypatch, pg_served_env.backend, pg_served_env.repository) as client:
        resp = client.post(
            "/api/search/v2/query",
            json={
                "query": raw_query,
                "retrieval_mode": "hybrid",
                "request_id": "srv-http-1",
                "source_types": ["internal_note"],
                "access_context": {
                    "tenant_id": pg_served_env.tenant,
                    "persona_id": "owner",
                    "workspace_id": "w1",
                    "access_scopes": ["research"],
                },
            },
        )
    assert resp.status_code == 200, resp.text
    assert [r["result_id"] for r in resp.json()["results"]] == ["ko-allowed"]
    assert "replay_context" not in resp.text

    # Unchanged grants: pantheon_retrieval has SELECT, INSERT only (no UPDATE or DELETE).
    for stmt in (
        "UPDATE retrieval_query_log SET replay_context = NULL WHERE request_id = 'srv-http-1'",
        "DELETE FROM retrieval_query_log WHERE request_id = 'srv-http-1'",
    ):
        with pg_served_env.backend._get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('pantheon.current_tenant', %s, true)", (pg_served_env.tenant,))
                cur.execute("SELECT set_config('pantheon.current_persona', %s, true)", ("owner",))
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    cur.execute(stmt)
                conn.rollback()

    # Cross-tenant and cross-persona RLS isolation via read-only evaluator cohort loader.
    rows_other_tenant, _, _ = runner.load_recorded_cohort(pg_served_env.dsn, f"{pg_served_env.tenant}-other", ["owner"])
    assert rows_other_tenant == []
    rows_other_persona, _, _ = runner.load_recorded_cohort(pg_served_env.dsn, pg_served_env.tenant, ["other-persona"])
    assert rows_other_persona == []
    rows_no_persona, _, _ = runner.load_recorded_cohort(pg_served_env.dsn, pg_served_env.tenant, [])
    assert rows_no_persona == []

    rows, db_labels, _ = runner.load_recorded_cohort(pg_served_env.dsn, pg_served_env.tenant, ["owner"])
    assert len(rows) == 1
    row = rows[0]
    assert row["query_text"] == raw_query
    assert row["replay_context"]["query_log_id"] == str(row["query_log_id"])
    assert serialized_replay_context_bytes(row["replay_context"]) <= MAX_REPLAY_CONTEXT_BYTES

    # Label and replay read-only WITHOUT --replay-contexts.
    pg_served_env.backend.record_label(
        tenant_id=pg_served_env.tenant,
        query_log_id=str(row["query_log_id"]),
        source_event_id="evi-allowed",
        labelled_by="reviewer",
        persona_id="owner",
    )
    rows, db_labels, _ = runner.load_recorded_cohort(pg_served_env.dsn, pg_served_env.tenant, ["owner"])
    ranked, refusals = runner.replay_batch(
        rows,
        db_labels,
        dsn=pg_served_env.dsn,
        contexts_path=None,
        evidence_store=pg_served_env.store,
    )
    assert refusals == []
    assert len(ranked) == 5
    for r in ranked:
        assert r["query_log_id"] == str(row["query_log_id"])
        assert r["query_text"] == raw_query
        assert r["returned_source_event_ids"] == ["evi-allowed"]


def test_pg_failed_insert_or_check_constraint_leaves_no_orphan_receipt(pg_served_env, monkeypatch):
    monkeypatch.setenv(SIGNING_KEY_ENV, TEST_KEY)
    context = SearchAccessContext(tenant_id=pg_served_env.tenant, persona_id="owner", workspace_id="w1")
    req = SearchRequest(request_id="rb-1", query="營收", retrieval_mode="hybrid", persona_id="owner", workspace_id="w1")

    # 1. Oversized receipt fails before commit -> 0 rows inserted.
    bad_ctx = SearchAccessContext(
        tenant_id=pg_served_env.tenant,
        persona_id="owner",
        workspace_id="w1",
        entitlements=[f"entitlement-{i:04d}-" + "x" * 64 for i in range(120)],
    )
    with pytest.raises(ReplayContextError, match="access_context_oversized"):
        pg_served_env.backend.record_query(
            context=bad_ctx, request_id="rb-1", query="營收", retrieval_mode="hybrid", hits=[], latency_ms=1.0, request=req
        )
    assert pg_served_env.backend.list_query_log(context) == []

    # 2. SQL CHECK constraint enforces 1:1 query_log_id binding, object type, and <= 8192 bytes even on raw SQL.
    with psycopg.connect(pg_served_env.dsn) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO retrieval_query_log "
                "(query_log_id, tenant_id, request_id, query_text, retrieval_mode, model_name, latency_ms, replay_context) "
                "VALUES (%s, %s, 'rb-2', '營收', 'hybrid', 'm', 1.0, %s::jsonb)",
                (str(uuid.uuid4()), pg_served_env.tenant, json.dumps({"query_log_id": str(uuid.uuid4())})),
            )
        conn.rollback()
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO retrieval_query_log "
                "(query_log_id, tenant_id, request_id, query_text, retrieval_mode, model_name, latency_ms, replay_context) "
                "VALUES (%s, %s, 'rb-3', '營收', 'hybrid', 'm', 1.0, '[]'::jsonb)",
                (str(uuid.uuid4()), pg_served_env.tenant),
            )
        conn.rollback()
        oversized_qid = str(uuid.uuid4())
        oversized_payload = json.dumps({"query_log_id": oversized_qid, "pad": "x" * 8200})
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO retrieval_query_log "
                "(query_log_id, tenant_id, request_id, query_text, retrieval_mode, model_name, latency_ms, replay_context) "
                "VALUES (%s::uuid, %s, 'rb-4', '營收', 'hybrid', 'm', 1.0, %s::jsonb)",
                (oversized_qid, pg_served_env.tenant, oversized_payload),
            )
        conn.rollback()
    assert pg_served_env.backend.list_query_log(context) == []

    # 3. Real CJK + max keyword_terms receipt: Postgres octet_length(replay_context::text) <= Python upper bound <= 8192.
    cjk_req = SearchRequest(
        request_id="rb-cjk",
        query="台積電 法說 毛利",
        retrieval_mode="hybrid",
        persona_id="owner",
        workspace_id="w1",
        keyword_terms=[f"{i:02d}" + "字" * 62 for i in range(16)],
    )
    cjk_qid = pg_served_env.backend.record_query(
        context=context,
        request_id="rb-cjk",
        query="台積電 法說 毛利",
        retrieval_mode="hybrid",
        hits=[],
        latency_ms=1.0,
        request=cjk_req,
    )
    with psycopg.connect(pg_served_env.dsn) as conn:
        row_info = conn.execute(
            "SELECT replay_context, octet_length(replay_context::text) AS pg_bytes "
            "FROM retrieval_query_log WHERE query_log_id = %s::uuid",
            (cjk_qid,),
        ).fetchone()
    assert row_info is not None
    pg_bytes = int(row_info[1])
    py_bytes = serialized_replay_context_bytes(row_info[0])
    assert pg_bytes <= py_bytes <= MAX_REPLAY_CONTEXT_BYTES


def test_pg_tampered_persisted_receipt_and_historical_null_rows_are_refused(pg_served_env, monkeypatch):
    monkeypatch.setenv("IR_DATASETS_HOME", str(pg_served_env.tmp_path / "ir"))
    monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "jsonl")
    context = SearchAccessContext(
        tenant_id=pg_served_env.tenant, persona_id="owner", workspace_id="w1", access_scopes=("research",)
    )
    hit = RetrievalHitItem(
        id="ko-allowed",
        record_kind="knowledge_object",
        score=0.9,
        title="allowed",
        search_text="營收",
        content_ref=None,
        citation_label=None,
        evidence_bundle_id="bundle-allowed",
        evidence_item_id="evi-allowed",
        component_scores={},
        metadata={},
        updated_at=None,
        ranker_version="postgres-hybrid-rrf-v1",
    )

    # 1. Historical row written without signing key -> replay_context IS NULL.
    monkeypatch.delenv(SIGNING_KEY_ENV, raising=False)
    qid_hist = pg_served_env.backend.record_query(
        context=context,
        request_id="hist-1",
        query=QUERIES[0],
        retrieval_mode="hybrid",
        hits=[hit],
        latency_ms=1.0,
        request=SearchRequest(
            request_id="hist-1", query=QUERIES[0], retrieval_mode="hybrid", persona_id="owner", workspace_id="w1"
        ),
    )
    pg_served_env.backend.record_label(
        tenant_id=pg_served_env.tenant,
        query_log_id=qid_hist,
        source_event_id="evi-allowed",
        labelled_by="reviewer",
        persona_id="owner",
    )

    # 2. Signed row written when key is configured.
    monkeypatch.setenv(SIGNING_KEY_ENV, TEST_KEY)
    req_signed = SearchRequest(
        request_id="signed-1", query=QUERIES[1], retrieval_mode="hybrid", persona_id="owner", workspace_id="w1"
    )
    qid_signed = pg_served_env.backend.record_query(
        context=context,
        request_id="signed-1",
        query=QUERIES[1],
        retrieval_mode="hybrid",
        hits=[hit],
        latency_ms=1.0,
        request=req_signed,
    )
    pg_served_env.backend.record_label(
        tenant_id=pg_served_env.tenant,
        query_log_id=qid_signed,
        source_event_id="evi-allowed",
        labelled_by="reviewer",
        persona_id="owner",
    )

    # Even with a valid key now, historical row is refused as access_context_unavailable (never inferred/backfilled).
    rows, db_labels, _ = runner.load_recorded_cohort(pg_served_env.dsn, pg_served_env.tenant, ["owner"])
    ranked, refusals = runner.replay_batch(
        rows, db_labels, dsn=pg_served_env.dsn, contexts_path=None, evidence_store=pg_served_env.store
    )
    assert ranked == []
    assert [(r["reason"], r["query_log_ids"]) for r in refusals] == [("access_context_unavailable", [qid_hist])]

    # Remove historical row and tamper the signed row's persisted replay_context -> refused as untraceable.
    with psycopg.connect(pg_served_env.dsn, autocommit=True) as conn:
        conn.execute("SET row_security = off")
        conn.execute("DELETE FROM retrieval_query_labels WHERE query_log_id = %s::uuid", (qid_hist,))
        conn.execute("DELETE FROM retrieval_query_log WHERE query_log_id = %s::uuid", (qid_hist,))
        conn.execute(
            "UPDATE retrieval_query_log "
            "SET replay_context = jsonb_set(replay_context, '{access_scopes}', '[\"research\",\"risk-committee\"]'::jsonb) "
            "WHERE query_log_id = %s::uuid",
            (qid_signed,),
        )

    rows_tampered, labels_tampered, _ = runner.load_recorded_cohort(pg_served_env.dsn, pg_served_env.tenant, ["owner"])
    ranked_t, refusals_t = runner.replay_batch(
        rows_tampered,
        labels_tampered,
        dsn=pg_served_env.dsn,
        contexts_path=None,
        evidence_store=pg_served_env.store,
    )
    assert ranked_t == []
    assert [(r["reason"], r["query_log_ids"]) for r in refusals_t] == [("access_context_untraceable", [qid_signed])]

    # Tampering persona_id or tenant_id in persisted replay_context triggers access_context_mismatch.
    for field, wrong_val in (("persona_id", "other-persona"), ("tenant_id", "other-tenant")):
        with psycopg.connect(pg_served_env.dsn, autocommit=True) as conn:
            conn.execute("SET row_security = off")
            conn.execute(
                "UPDATE retrieval_query_log "
                "SET replay_context = jsonb_set(replay_context, %s, %s::jsonb) "
                "WHERE query_log_id = %s::uuid",
                ([field], json.dumps(wrong_val), qid_signed),
            )
        rows_mis, labels_mis, _ = runner.load_recorded_cohort(pg_served_env.dsn, pg_served_env.tenant, ["owner"])
        ranked_m, refusals_m = runner.replay_batch(
            rows_mis,
            labels_mis,
            dsn=pg_served_env.dsn,
            contexts_path=None,
            evidence_store=pg_served_env.store,
        )
        assert ranked_m == []
        assert [(r["reason"], r["query_log_ids"]) for r in refusals_m] == [("access_context_mismatch", [qid_signed])]
        with psycopg.connect(pg_served_env.dsn, autocommit=True) as conn:
            conn.execute("SET row_security = off")
            conn.execute(
                "UPDATE retrieval_query_log "
                "SET replay_context = jsonb_set(replay_context, %s, %s::jsonb) "
                "WHERE query_log_id = %s::uuid",
                ([field], json.dumps("owner" if field == "persona_id" else pg_served_env.tenant), qid_signed),
            )


def test_pg_149_vs_150_persisted_receipt_boundary_without_cli_contexts_file(pg_served_env, monkeypatch):
    monkeypatch.setenv(SIGNING_KEY_ENV, TEST_KEY)
    monkeypatch.setenv("IR_DATASETS_HOME", str(pg_served_env.tmp_path / "ir"))
    monkeypatch.setenv("SEARCH_EVIDENCE_BACKEND", "jsonl")
    context = SearchAccessContext(
        tenant_id=pg_served_env.tenant, persona_id="owner", workspace_id="w1", access_scopes=("research",)
    )
    hit = RetrievalHitItem(
        id="ko-allowed",
        record_kind="knowledge_object",
        score=0.9,
        title="allowed",
        search_text="營收",
        content_ref=None,
        citation_label=None,
        evidence_bundle_id="bundle-allowed",
        evidence_item_id="evi-allowed",
        component_scores={},
        metadata={},
        updated_at=None,
        ranker_version="postgres-hybrid-rrf-v1",
    )

    def _insert_one(idx: int) -> None:
        req = SearchRequest(
            request_id=f"bound-{idx}",
            query=QUERIES[idx],
            retrieval_mode="hybrid",
            persona_id="owner",
            workspace_id="w1",
        )
        qid = pg_served_env.backend.record_query(
            context=context,
            request_id=req.request_id,
            query=QUERIES[idx],
            retrieval_mode="hybrid",
            hits=[hit],
            latency_ms=2.0,
            request=req,
        )
        pg_served_env.backend.record_label(
            tenant_id=pg_served_env.tenant,
            query_log_id=qid,
            source_event_id="evi-allowed",
            labelled_by="reviewer",
            persona_id="owner",
        )

    for i in range(149):
        _insert_one(i)

    # 149 persisted receipts: pre-replay gate halts before replay_batch with exit 2.
    replay_calls = 0
    orig_replay_batch = runner.replay_batch

    def _counting_replay(*args, **kwargs):
        nonlocal replay_calls
        replay_calls += 1
        return orig_replay_batch(*args, **kwargs)

    monkeypatch.setattr(runner, "replay_batch", _counting_replay)
    report_149_path = pg_served_env.tmp_path / "report_149.json"
    code_149 = runner.main([
        "--dsn", pg_served_env.dsn,
        "--tenant", pg_served_env.tenant,
        "--persona", "owner",
        "--evidence-store", str(pg_served_env.store),
        "--report", str(report_149_path),
    ])
    assert code_149 == 2
    assert replay_calls == 0
    rep_149 = json.loads(report_149_path.read_text(encoding="utf-8"))
    assert rep_149["status"] == "unavailable"
    assert rep_149["replay"] == []
    assert rep_149["comparison"]["batch_queries"] == 149

    # Add 150th query: read-only CLI replays all 5 modes from persisted DB receipts without --replay-contexts.
    _insert_one(149)
    report_150_path = pg_served_env.tmp_path / "report_150.json"
    code_150 = runner.main([
        "--dsn", pg_served_env.dsn,
        "--tenant", pg_served_env.tenant,
        "--persona", "owner",
        "--evidence-store", str(pg_served_env.store),
        "--report", str(report_150_path),
    ])
    assert code_150 == 0
    assert replay_calls == 1
    rep_150 = json.loads(report_150_path.read_text(encoding="utf-8"))
    assert rep_150["status"] == "comparison_complete_pending_independent_review"
    assert rep_150["comparison"]["status"] == "complete"
    assert rep_150["comparison"]["batch_queries"] == 150
    assert [m["mode"] for m in rep_150["comparison"]["metrics"]] == list(runner.COMPARISON_MODES)
    assert len(rep_150["replay"]) == 750
    assert len(pg_served_env.backend.list_query_log(context)) == 150
